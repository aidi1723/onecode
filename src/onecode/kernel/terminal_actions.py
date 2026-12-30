"""Action execution handlers (reads, commands, writes, patches, symbol lookup, finish verifiers)."""
from __future__ import annotations

import hashlib
import inspect
import subprocess
import time

from dataclasses import replace
from types import SimpleNamespace
from onecode.kernel.command_signature import normalize_command_signature
from onecode.kernel.execution_scope import ExecutionScope
from onecode.kernel.path_guard import (
    PathGuard,
    PathGuardError,
)
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.symbol_locator import (
    WorkspaceSymbolIndex,
    is_any_test_path,
)
from onecode.kernel.terminal_applied_source import (
    build_applied_sources,
    capture_committed_writes,
)
from onecode.kernel.terminal_batch_actions import (
    execute_atomic_multi_patch,
    execute_batch_read_observation,
    format_patch_failure_detail,
)
from onecode.kernel.terminal_evidence import (
    _path_digest,
    _record_gate_event,
    _record_step_write_undo,
    _sandbox_unavailable,
)
from onecode.kernel.terminal_observations import (
    is_masked_failing_pipeline_observation,
    is_pytest_invocation,
    is_unavailable_pytest_observation,
    is_unavailable_pytest_pipeline_observation,
)
from onecode.kernel.terminal_prompt_projection import (
    _RECOGNIZED_SOURCE_EXTENSIONS,
    _classify_projected_recoveries,
    _collect_workspace_manifest_paths,
    _detect_workspace_unittest_hint,
    _finalize_read_recoveries,
    _is_repair_read_target,
    _is_test_command,
    _missing_read_path_hint,
    _prepare_read_history,
    _read_file_snapshot,
    _read_history_event,
    _src_prefix_hint,
    read_projection_limit_message,
)
from onecode.kernel.terminal_static_contracts import (
    _compute_cross_module_conduction,
    _detect_broken_exported_symbols,
    _extract_pending_contract_targets,
    _find_python_undefined_names,
    _format_undefined_names_warning,
    _non_test_symbol_candidates,
    _refresh_signature_drift,
    _validate_source_syntax,
    evaluate_finish_nominal_actual_alignment,
)
from onecode.kernel.terminal_tamper_guard import (
    _restore_control_plane_state,
    _rust_inline_test_section_modified,
    _snapshot_control_plane_state,
    _snapshot_core_files_bytes,
    _snapshot_non_test_hashes,
    _test_command_denial,
)
from onecode.kernel.terminal_types import (
    TerminalAction,
    TerminalObservation,
    _SANDBOX_INFRA_FAILURE_REASONS,
)
from onecode.kernel.terminal_verification import record_target_verification, target_command_matches
from onecode.kernel.verifier import (
    guarded_unittest_command,
    logical_unittest_command,
    unittest_completion_matches,
    verifier_allows_skipped,
)
from onecode.kernel.native_pytest import guarded_pytest_command
from onecode.kernel.native_verifiers import (
    guarded_go_test_command,
    native_completed_verdict,
    native_test_runner,
)
from pathlib import Path
from typing import (
    Any,
    Callable,
    Mapping,
    Sequence,
)


def _repeated_read_observation(path: str, stalls: int, excerpt: str = "") -> TerminalObservation:
    if stalls >= 2:
        return TerminalObservation(
            action_type="read_file",
            status="halted",
            reason="stagnation_loop",
            stderr=(
                f"Stagnation warning (Stagnation Guard): Detected repeated redundant read of '{path}'. "
                "Do not repeat the same read; run verification tests with 'command' or submit 'finish'."
            ),
        )
    return TerminalObservation(
        action_type="read_file",
        status="error",
        reason="repeated_read",
        stderr=(
            f"Stagnation warning: You have already read this line range (or exceeded consecutive reads) of '{path}'. "
            "The lines you just requested are included below. "
            "Do not repeat redundant or sliding reads of the same file. "
            "The next redundant read of this file halts the session. "
            "Proceed to apply a patch with 'patch' or run a print-only reproduction with 'command'."
        ),
        output=excerpt,
    )

def _reads_since_last_edit(session: Any) -> tuple[int, bool]:
    """Count delivered new-exploration turns since the last measured source change."""
    has_any_edit = bool(session._evidence_state.get("modified"))
    reads = 0
    for st in reversed(session.steps):
        measured = st.observation.changed_paths
        physical_change = bool(measured) if measured is not None else (
            st.action.action_type in {"patch", "write_file"} and st.observation.status == "ok"
        )
        if physical_change:
            has_any_edit = True
            break
        if st.action.action_type == "read_file" and st.observation.status == "ok":
            events = st.observation.read_events
            if not events or any(e.get("delivered") and e.get("kind") in {"initial", "changed_version", "pagination"}
                                 for e in events):
                reads += 1
    return reads, has_any_edit

def _check_read_to_patch_gate(
    session: Any,
    action: TerminalAction,
    *,
    gains_new_lines: bool,
    requested: set[int],
) -> TerminalObservation | None:
    """Block unchanged historical repeats after sustained read-only exploration."""
    if gains_new_lines:
        return None
    reads_since_edit, has_any_edit = _reads_since_last_edit(session)
    impl_files, test_files = _collect_workspace_manifest_paths(session.workspace, impl_limit=16, test_limit=6)
    manifest_targets = {
        strip_relative_prefix(p)
        for p in (*impl_files, *test_files)
        if p and not strip_relative_prefix(p).endswith("__init__.py")
    }
    already_read = {
        strip_relative_prefix(str(path))
        for s in session.steps
        if s.action.action_type == "read_file" and s.observation.status == "ok"
        for path in (
            tuple(e.get("path") for e in s.observation.read_events
                  if e.get("delivered") and e.get("kind") not in {"failure", "projection_limited", "empty_file"})
            if s.observation.read_events else (getattr(s.action, "paths", ()) or (s.action.path,))
        )
        if path
    }
    all_manifest_read = bool(manifest_targets) and manifest_targets.issubset(already_read)
    if not (reads_since_edit >= 6 or (not has_any_edit and reads_since_edit >= 5 and all_manifest_read)):
        return None

    next_recurrent = session.file_redundant_reads.get(action.path, 0) + 1
    if next_recurrent >= 3:
        return None

    session.file_redundant_reads[action.path] = next_recurrent
    session.last_read_signature = action.path
    session.last_read_lines = set(requested)
    session.consecutive_file_reads = 1
    session.consecutive_read_stalls = 0
    _record_gate_event(session, "read_to_patch_gate")

    pending = _extract_pending_contract_targets(session, limit=4)
    if session.execution_scope == ExecutionScope.READ_ONLY:
        target_msg = " Read an unseen range, use 'locate_symbol' for a new question, or submit 'finish' with the findings."
    elif pending:
        target_msg = f" Apply a surgical 'patch' now to pending contract target(s): [{', '.join(pending[:3])}]."
    else:
        unread_impl = [
            p for p in impl_files if not strip_relative_prefix(p).endswith("__init__.py") and strip_relative_prefix(p) not in already_read
        ]
        if unread_impl:
            target_msg = f" Either read unread module(s) [{', '.join(unread_impl[:3])}] or apply a surgical 'patch'."
        else:
            target_msg = " Apply a surgical 'patch' now to the target implementation module."

    return TerminalObservation(
        action_type="read_file",
        status="error",
        reason="read_to_patch_gate",
        stderr=(
            f"Read-to-patch gate active: {reads_since_edit} read turns completed without a code edit, "
            f"and the requested unchanged lines of '{action.path}' are already visible in the confirmed prompt. "
            f"This action adds no source evidence.{target_msg}"
        ),
    )

def _read_file_observation(session: Any, action: TerminalAction) -> TerminalObservation:
    if len(getattr(action, "paths", ()) or ()) > 1:
        return execute_batch_read_observation(
            session,
            action,
            obs_cls=TerminalObservation,
            check_read_gate=_check_read_to_patch_gate,
        )
    if not action.path:
        return TerminalObservation(action_type="read_file", status="error", reason="empty_path", stderr="Path cannot be empty.")
    try:
        target = PathGuard.resolve_read_target(session.workspace, action.path)
    except PathGuardError as ex:
        return TerminalObservation(action_type="read_file", status="blocked", reason="sensitive_read_denied", stderr=f"Access denied: {ex}.")
    if not target.is_file():
        hint = _missing_read_path_hint(session.workspace, action.path)
        return TerminalObservation(
            action_type="read_file",
            status="error",
            reason="file_not_found",
            stderr=hint or f"File '{action.path}' does not exist.",
        )
    try:
        canonical_path = target.resolve().relative_to(session.workspace.resolve()).as_posix()
        start, end, total_lines, excerpt, version = _read_file_snapshot(
            target, canonical_path, action.start_line, action.end_line,
            workspace_root=session.workspace.resolve(),
        )
    except (OSError, UnicodeError, ValueError) as ex:
        return TerminalObservation(action_type="read_file", status="error", reason="read_error", stderr=str(ex))

    if total_lines == 0 or start > end:
        reason = "empty_file" if total_lines == 0 else "range_out_of_bounds"
        return TerminalObservation(
            action_type="read_file", status="error", reason=reason,
            stderr=f"'{canonical_path}': {reason}; file has {total_lines} lines.",
            read_events=({"path": canonical_path, "kind": "failure", "reason": reason,
                          "new_line_count": 0, "delivered": False},),
        )
    requested = set(range(start, end + 1))
    read = _prepare_read_history(session, target, requested, version)
    action = replace(action, path=read["path"])

    def observed(obs: TerminalObservation) -> TerminalObservation:
        event = _read_history_event(session, read, delivered=bool(obs.output))
        result = replace(obs, read_events=(event,))
        _finalize_read_recoveries(session, action, result)
        return result

    # A failed patch invalidated the model's copy of this file. Looking again is
    # how it fixes the search block - grant exactly one free read, before any
    # other guard can reject it.
    if _is_repair_read_target(session, target):
        session.repair_read_exemption = ""
        read["kind"] = "repair_recovery"
        session.file_redundant_reads[action.path] = 0
        session.consecutive_read_stalls = 0
        session.last_read_signature = action.path
        session.last_read_lines = set(requested)
        session.consecutive_file_reads = 1
        return observed(TerminalObservation(action_type="read_file", status="ok", output=excerpt))

    _classify_projected_recoveries(session, action, [(read, excerpt)])
    from onecode.kernel.terminal_read_effort import charge_read_effort

    if effort_stop := charge_read_effort(session, [read]):
        return observed(TerminalObservation(action_type="read_file", **effort_stop))
    gains_new_lines = bool(read.get("visible_new_lines"))
    if read["kind"] == "projection_limited":
        return observed(TerminalObservation(
            action_type="read_file", status="error", reason="read_projection_limited",
            stderr=read_projection_limit_message(excerpt),
        ))
    if read["kind"] == "context_recovery":
        session.last_read_signature = action.path
        session.last_read_lines = set(requested)
        session.consecutive_file_reads = 1
        return observed(TerminalObservation(
            action_type="read_file", status="ok", output=excerpt,
            stderr="Context recovery: these unchanged lines were previously read but clipped from the prompt; this is not new exploration.",
        ))

    if action.path == session.last_read_signature:
        # Both single and batch reads use the projected new-line classification.
        if gains_new_lines:
            session.last_read_lines.update(requested)
            session.consecutive_file_reads += 1
            session.consecutive_read_stalls = 0
            return observed(TerminalObservation(action_type="read_file", status="ok", output=excerpt))
        gate_obs = _check_read_to_patch_gate(
            session, action, gains_new_lines=gains_new_lines, requested=requested
        )
        if gate_obs is not None:
            return observed(gate_obs)
        session.consecutive_read_stalls += 1
        session.file_redundant_reads[action.path] = session.file_redundant_reads.get(action.path, 0) + 1
        return observed(_repeated_read_observation(
            action.path,
            session.consecutive_read_stalls,
            excerpt if session.consecutive_read_stalls < 2 else "",
        ))

    # A different file was read in between. Switching files used to clear all
    # memory, which let a loop alternate between two files and re-read them
    # forever. Keep a per-file count instead: one recurrence is tolerated
    # (re-reading a file to check something you just learned is normal), a
    # persistent one is a loop.
    if not gains_new_lines:
        gate_obs = _check_read_to_patch_gate(
            session, action, gains_new_lines=gains_new_lines, requested=requested
        )
        if gate_obs is not None:
            return observed(gate_obs)
        recurrent = session.file_redundant_reads.get(action.path, 0) + 1
        session.file_redundant_reads[action.path] = recurrent
        session.last_read_signature = action.path
        session.last_read_lines = set(requested)
        session.consecutive_file_reads = 1
        session.consecutive_read_stalls = 0
        recurrent_obs = _recurrent_repeat_observation(
            action.path, recurrent, excerpt, has_omitted=bool(read.get("missing")),
        )
        if recurrent_obs is not None:
            return observed(recurrent_obs)

    session.last_read_signature = action.path
    session.last_read_lines = set(requested)
    session.consecutive_file_reads = 1
    session.consecutive_read_stalls = 0
    return observed(TerminalObservation(action_type="read_file", status="ok", output=excerpt))

def _recurrent_repeat_observation(
    path: str, recurrent: int, excerpt: str, *, has_omitted: bool,
) -> TerminalObservation | None:
    """Build warning/halt observations for non-consecutive repeats without masking already-visible files."""
    if recurrent >= 3:
        halt_msg = (
            f"Stagnation warning (Stagnation Guard): '{path}' has now been "
            f"re-read {recurrent} times without any change to the file, and every requested "
            "line was already visible in the confirmed prompt. Patch the "
            "file, read a different one, or submit 'finish'."
            if has_omitted
            else f"Stagnation warning (Stagnation Guard): '{path}' is already visible in full "
            f"in the prompt above and has not changed (re-read {recurrent} times). "
            "Patch the file, run verification, or submit 'finish'."
        )
        return TerminalObservation(
            action_type="read_file", status="halted", reason="stagnation_loop", stderr=halt_msg,
        )
    if recurrent >= 2:
        warn_msg = (
            f"Stagnation warning: '{path}' was already read in full and has not "
            "changed since. The recovery allowance is exhausted. Patch the file or move on; the next "
            "re-read of this file halts the session."
            if has_omitted
            else f"Stagnation warning: '{path}' is already visible in full in the prompt above "
            "and has not changed. Do not re-read it; patch the file, run verification, or move on; "
            "the next re-read of this file halts the session."
        )
        return TerminalObservation(
            action_type="read_file", status="error", reason="repeated_read", stderr=warn_msg, output=excerpt,
        )
    return None

def _verification_rule(session: Any) -> str:
    """The verification rule, degraded when this host cannot execute commands.

    Telling the model to "run existing tests" while the sandbox refuses every
    command is a double bind: obey the rule and you get blocked, skip it and you
    are told you did not verify. Once a denial has been observed, say what is
    actually possible instead.
    """
    if session.verifier_specs:
        scope_note = (" Targets run with a read-only workspace mount; model commands remain inspection-only."
                      if session.execution_scope == ExecutionScope.READ_ONLY else "")
        return (
            "- Verification: Completion requires all declared acceptance targets on one current revision. "
            "Submit 'finish' to execute them with their declared cwd and timeout; use failure feedback to repair "
            "within the permitted scope. Partial checks do not replace these targets." + scope_note
        )
    if session.execution_scope == ExecutionScope.READ_ONLY:
        return (
            "- Verification: This is a read-only analysis session. Use 'read_file'/'locate_symbol' "
            "and permitted inspection commands; do not modify files or execute tests. "
            "Finish with the analysis and state that runtime verification is unverified."
        )
    if _sandbox_unavailable(session):
        return (
            "- Verification: Shell execution is UNAVAILABLE on this host (no sandbox). "
            "Do NOT run 'command' - every attempt is denied. Verify by reading the changed code "
            "and the call sites with 'read_file'/'locate_symbol', then submit 'finish'."
        )
    if "pytest" in getattr(session, "unavailable_runners", ()):
        return (
            "- Verification: The requested pytest runner is unavailable. Explicitly choose an available "
            "validation command within the current permissions and check its intended test scope; "
            "a different runner is not automatically equivalent."
        )
    if session.verifier_spec is not None:
        return (
            "- Verification: Run the declared target command on the current workspace: "
            + " ".join(session.verifier_spec.command)
            + ". A partial check does not replace this target."
        )
    unittest_hint = _detect_workspace_unittest_hint(session.workspace)
    if unittest_hint:
        return (
            f"- Verification: Use 'command' to run existing tests (e.g. '{unittest_hint}') "
            "to verify your hypotheses before and after patching."
        )
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    presence = bounded_workspace_manifest(session.workspace, impl_limit=0, test_limit=1)['test_presence']
    if presence == 'unknown':
        return ('- Verification: The bounded workspace scan is incomplete; test presence is unknown. '
                'Inspect the project test configuration before choosing a runner or authoring assertions.')
    if presence == 'absent':
        return (
            "- Verification: No existing tests were found in the bounded workspace scan. "
            "Derive minimal executable behavioral assertions from the public requirements, covering expected "
            "outputs and relevant failure cases, and run them within the current scope; do not assume pytest "
            "is available. Self-authored assertions are not independent acceptance. Report runtime verification "
            "as unverified until a check passes."
        )
    return "- Verification: Use 'command' to run existing tests to verify your hypotheses before and after patching."

def _pending_repair_path(session: Any) -> str:
    """Path whose patch just failed, so re-reading it is self-repair, not a loop.

    After ``patch_mismatch`` the model must look at the current text again to fix
    its ``search_block``; that read is on the repair path, not a stall. The
    exemption lasts exactly one turn.
    """
    return session.repair_read_exemption

def _sandbox_denied_observation(
    code: int | None,
    out_str: str,
    *,
    workspace: Path | None = None,
) -> TerminalObservation:
    """Translate the bare ``sandbox_required`` token into an actionable message.

    The tool layer keeps returning the bare token so its contract stays stable;
    the projection into the model's world is the right place to explain it.
    Without this the loop retries pytest wordings for several turns, burning
    budget on an environment problem it cannot see.
    """
    manifest_hint = ""
    if workspace is not None:
        impl_files, _ = _collect_workspace_manifest_paths(workspace)
        if impl_files:
            manifest_hint = f" Workspace source files: {', '.join(impl_files)}."
    return TerminalObservation(
        action_type="command",
        status="error",
        exit_code=code,
        reason="sandbox_required",
        stdout=out_str,
        stderr=(
            "sandbox_required: shell execution was denied because no sandbox is available "
            "on this host (Docker is missing or not running) and bare-host execution is "
            "prohibited. Retrying the command, or rewording it, will not help. Work "
            "statically instead: inspect the code with 'read_file'/'locate_symbol' and "
            "apply the fix with 'patch'. Do not claim a fix is verified - no test has "
            "been run." + manifest_hint
        ),
    )

def _check_finish_nominal_actual_alignment(
    session: Any,
    action: TerminalAction,
) -> TerminalObservation | None:
    """Nominal-actual scope alignment gate wrapper returning TerminalObservation on mismatch."""
    mismatch = evaluate_finish_nominal_actual_alignment(session, action)
    if mismatch is None:
        return None
    _record_gate_event(session, "alignment_finish_gate")
    reason, stderr = mismatch
    return TerminalObservation(
        action_type="finish",
        status="error",
        reason=reason,
        stderr=stderr,
    )

def _command_allow_skipped(session: Any, logical_command: Sequence[str]) -> bool:
    if logical_command:
        specs: list[Any] = list(getattr(session, "verifier_specs", ()) or ())
        single = getattr(session, "verifier_spec", None)
        if single is not None:
            specs.append(single)
        for spec in specs:
            if getattr(spec, "allow_skipped", False) and target_command_matches(
                spec, logical_command, workspace=session.workspace
            ):
                return verifier_allows_skipped(True)
    return verifier_allows_skipped(False)


def _invoke_run_command_tool(
    tool: Any,
    command: tuple[str, ...],
    workspace: Path,
    *,
    read_only: bool,
    sandbox_config: Any | None = None,
    guard_pytest: bool = False,
) -> dict[str, Any]:
    native = native_test_runner(list(command))
    pytest_token: str | None = None
    if guard_pytest and native is not None and native[0] == "pytest":
        wrapped, pytest_token = guarded_pytest_command(list(command), native[1])
        actual = tuple(wrapped)
    else:
        actual = tuple(guarded_go_test_command(guarded_unittest_command(list(command))))
    timeout_seconds = 60
    if sandbox_config is not None:
        cfg_timeout = getattr(sandbox_config, "timeout_seconds", None)
        if isinstance(cfg_timeout, int) and not isinstance(cfg_timeout, bool) and cfg_timeout > 0:
            timeout_seconds = min(600, max(1, cfg_timeout))
    params = {"argv": list(actual), "timeout_seconds": timeout_seconds}

    def record(result: dict[str, Any]) -> dict[str, Any]:
        payload = {**result, "logical_command": command, "executed_command": actual}
        if pytest_token is not None:
            payload["pytest_completion_token"] = pytest_token
        return payload

    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(tool.execute)
        if read_only and "read_only_workspace" in sig.parameters:
            kwargs["read_only_workspace"] = True
        if sandbox_config is not None and "sandbox_config" in sig.parameters:
            kwargs["sandbox_config"] = sandbox_config
        if "include_control_receipts" in sig.parameters:
            kwargs["include_control_receipts"] = True
    except (ValueError, TypeError):
        pass
    return record(tool.execute(params, workspace, **kwargs))

def _capture_command_rollback_baseline(
    session: Any,
) -> tuple[dict[str, str], dict[str, bytes], set[str]] | None:
    if session.execution_scope == ExecutionScope.READ_ONLY:
        return None
    if not (session.rollback_on_failure or session.hard_gate_rollback):
        return None
    return session.snapshot.capture_workspace_baseline()

def _record_command_rollback_changes(
    session: Any,
    baseline: tuple[dict[str, str], dict[str, bytes], set[str]] | None,
) -> None:
    if baseline is None:
        return
    pre_hashes, pre_bytes, pre_oversized = baseline
    post_hashes, _, _ = session.snapshot.capture_workspace_baseline(capture_bytes=False)
    session.snapshot.record_command_changes(pre_hashes, pre_bytes, pre_oversized, post_hashes)
    if session.hard_gate_rollback:
        session._gate_snapshot.record_command_changes(pre_hashes, pre_bytes, pre_oversized, post_hashes)

def _run_command_with_runner_adaptation(
    session: Any,
    tool: Any,
    command: tuple[str, ...],
    *,
    invoke_tool: Callable[..., dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str]:
    """Run the requested command and report unavailable runners without changing scope."""
    read_only = session.execution_scope == ExecutionScope.READ_ONLY
    sandbox_config = getattr(session, "sandbox_config", None)
    caller = invoke_tool or _invoke_run_command_tool
    banner = ""
    try:
        call_kwargs: dict[str, Any] = {"read_only": read_only}
        verifier_spec = getattr(session, "verifier_spec", None)
        guard_pytest = bool(
            verifier_spec is not None
            and target_command_matches(verifier_spec, command, workspace=session.workspace)
        )
        if invoke_tool is None:
            call_kwargs["sandbox_config"] = sandbox_config
            if guard_pytest:
                call_kwargs["guard_pytest"] = True
        else:
            try:
                sig_params = inspect.signature(caller).parameters
                if "sandbox_config" in sig_params:
                    call_kwargs["sandbox_config"] = sandbox_config
                if guard_pytest and "guard_pytest" in sig_params:
                    call_kwargs["guard_pytest"] = True
            except (ValueError, TypeError):
                pass
        res = caller(tool, command, session.workspace, **call_kwargs)
    except FileNotFoundError as ex:
        if (is_pytest_invocation(command) and Path(command[0]).name in {"pytest", "py.test"}
                and ex.filename == command[0]):
            res = {"returncode": 127, "stdout": "", "stderr": str(ex)}
        else:
            raise

    if res.get("reason") == "command_timeout" and res.get("status") == "halted":
        from onecode.kernel.model_budget import current_model_budget

        budget = current_model_budget()
        wallclock_exhausted = (
            budget is not None
            and budget.max_wallclock_seconds is not None
            and (budget.started_at + budget.max_wallclock_seconds - time.monotonic()) < 1.0
        )
        if not wallclock_exhausted:
            guidance = (
                "Command timed out before completing. Narrow the command scope "
                "(e.g. target a single test file/module or add filters) instead of repeating the full command."
            )
            prev_err = str(res.get("stderr") or "").rstrip()
            res = {
                **res,
                "status": "error",
                "stderr": f"{prev_err}\n{guidance}" if prev_err else guidance,
            }

    out_str = str(res.get("stdout") or "")
    err_str = str(res.get("stderr") or "")
    if is_unavailable_pytest_observation({
        "action_type": "command", "command": command,
        "status": "ok" if res.get("returncode") == 0 else "error",
        "exit_code": res.get("returncode"), "stdout": out_str, "stderr": err_str,
        "reason": res.get("reason"), "changed_paths": res.get("changed_paths", ()),
    }):
        # Candidate only: publish after the caller measures actual workspace changes.
        banner = (
            "[Runner Unavailable] The requested pytest runner is unavailable; "
            "the original failure and requested test scope are preserved. "
            "No alternative runner was executed. Explicitly select an available "
            "verification command in the next action and check that it covers the intended tests.\n"
        )
    return {"logical_command": command, "executed_command": command, **res}, banner

def _snapshot_py_impl_bytes(workspace: Path, pre_hashes: Mapping[str, str],
                            priority_paths: Sequence[str] = ()) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    ordered: list[str] = []
    seen: set[str] = set()
    for rel in (*priority_paths, *sorted(pre_hashes)):
        if rel in pre_hashes and rel not in seen:
            seen.add(rel)
            ordered.append(rel)
    total_bytes = 0
    for rel in ordered:
        if len(out) >= 512 or total_bytes >= 8 * 1024 * 1024:
            break
        if rel.endswith(".py") and not is_any_test_path(rel, workspace=workspace):
            try:
                raw = (workspace / rel).read_bytes()
            except OSError:
                continue
            if total_bytes + len(raw) > 8 * 1024 * 1024:
                continue
            out[rel] = raw
            total_bytes += len(raw)
    return out

def _audit_command_modified_files(
    session: Any,
    changed: list[str],
    pre_py_bytes: Mapping[str, bytes],
) -> None:
    for rel in changed:
        if rel not in session.command_modified_files:
            session.command_modified_files.append(rel)
        if rel in pre_py_bytes:
            session._baseline_bytes_by_path.setdefault(rel, pre_py_bytes[rel])
            _refresh_signature_drift(session, rel)
            _detect_broken_exported_symbols(session, rel)
    session.last_command_mod_turn = len(session.steps) + 1

def _execute_command(
    session: Any,
    action: TerminalAction,
    *,
    execute_raw: Callable[[Any, TerminalAction], TerminalObservation] | None = None,
    snapshot_hashes: Callable[[Path], dict[str, str]] | None = None,
) -> TerminalObservation:
    session._active_command_before = None
    session._command_reconciliation_error = False
    observation = (execute_raw or _execute_command_raw)(session, action)
    if session._command_reconciliation_error:
        session._candidate_restore_error = True
        observation = replace(observation, status='halted', reason='read_error',
                              stderr='Post-command workspace/rollback observation failed; no receipt can be issued.')
    logical_cmd = observation.logical_command or logical_unittest_command(list(observation.executed_command)) or ()
    if (observation.exit_code == 0
            and logical_unittest_command(list(observation.executed_command)) is not None
            and not unittest_completion_matches(
                observation.stdout, observation.stderr, observation.exit_code,
                allow_skipped=_command_allow_skipped(session, logical_cmd),
            )):
        # Keep the observed process exit code; successful exit is not proof that
        # the guard completed its selected tests and post-run integrity checks.
        observation = replace(observation, status="error", reason="verifier_empty_or_aborted")
    before = session._active_command_before
    session._active_command_before = None
    if before is not None and observation.changed_paths is None:
        post_hashes = (snapshot_hashes or _snapshot_non_test_hashes)(session.workspace)
        observation = _attach_mutations(session, observation, before, post_hashes)
        changed = list(observation.changed_paths or ())
        if changed:
            _audit_command_modified_files(session, changed, {})
    command_executed = observation.command_attempted or observation.exit_code is not None or bool(observation.executed_command)
    if observation.status != "ok" and (
        observation.reason == "sandbox_required"
        or (observation.command_attempted and observation.reason == "command_execution_error")
        or (command_executed and _is_test_command(action.command))
    ):
        session._target_verification = None
    if observation.status == 'ok' and observation.changed_paths == ():
        observation = _observe_simple_command_read(session, action, observation, before)
    return observation

def _observe_simple_command_read(session: Any, action: TerminalAction, observation: TerminalObservation,
                                 before: Mapping[str, str] | None) -> TerminalObservation:
    from onecode.kernel.workspace_observation import observe_simple_read_result

    metadata = observe_simple_read_result(session.workspace, action.command, observation.stdout)
    if (metadata is None or before is None
            or before.get(metadata['path'], session.initial_test_hashes.get(metadata['path'])) != metadata['content_sha256']):
        return observation
    requested = set(range(metadata['start_line'], metadata['end_line'] + 1))
    read = _prepare_read_history(session, session.workspace / metadata['path'], requested, metadata['content_sha256'])
    event = _read_history_event(session, read, delivered=True)
    observed = replace(observation, output=metadata['output'], read_events=(event,))
    _finalize_read_recoveries(session, action, observed)
    return observed

def _should_halt_repeated_command(
    session: Any,
    action: TerminalAction,
    cmd_sig: str,
    prior_failures: int,
    prior_identical: int,
) -> bool:
    if prior_failures >= 2:
        return True
    if prior_identical < 2:
        return False
    if _is_test_command(action.command):
        from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failure

        last_run_turn = session._last_command_turn.get(cmd_sig, 0)
        unresolved = _post_edit_operation_failure(session.steps)
        unresolved_after = unresolved is not None and int(getattr(unresolved, "turn_index", 0) or 0) > last_run_turn
        if unresolved_after or session._pending_regime_shift_recheck:
            return False
    return True

def _test_command_refusal(session: Any, command: tuple[str, ...]) -> TerminalObservation | None:
    """Apply preflight test command policy: halt explicit writes, warn once on unproven reads."""
    denial = _test_command_denial(session.workspace, command)
    if denial is None:
        return None
    if not denial.unproven_inspection:
        session.test_mutation_attempted = True
        return TerminalObservation(
            "command", "blocked", reason="preset_test_immutable", changed_paths=(),
            stderr=f"Anti-tamper protection active: prohibited operation involving {denial.target} was blocked before execution.",
        )
    if session._test_command_policy.unproven_pending:
        session._test_command_policy.repeated_unproven = True
    if session._test_command_policy.repeated_unproven:
        return TerminalObservation(
            "command", "halted", reason="repeated_unproven_test_command", changed_paths=(),
            stderr="Session stopped after consecutive attempts to use an unproven command on protected tests.",
        )
    is_dir_target = False
    try:
        resolved_target = PathGuard.resolve_contained(session.workspace, denial.target)
        is_dir_target = resolved_target.is_dir()
    except (PathGuardError, OSError, ValueError):
        is_dir_target = False
    msg = (
        f"Command was refused before execution: cannot establish read-only access to directory {denial.target}. "
        "Use 'ls' to list files in it and 'read_file' on specific test files."
        if is_dir_target
        else f"Command was refused before execution: cannot establish read-only access to {denial.target}. Use read_file."
    )
    return TerminalObservation(
        "command", "blocked", reason="unproven_test_path_command", changed_paths=(),
        stderr=msg,
    )

def _preflight_command_guard(session: Any, action: TerminalAction) -> TerminalObservation | None:
    if not action.command:
        return TerminalObservation(action_type="command", status="error", reason="empty_command", stderr="Command cannot be empty.")
    refused = _test_command_refusal(session, action.command)
    if refused is not None:
        return refused
    escape_reason = PathGuard.detect_command_workspace_escape(session.workspace, action.command)
    if escape_reason:
        return TerminalObservation(
            action_type="command",
            status="blocked",
            reason="workspace_escape_denied",
            stderr=f"Boundary protection active: {escape_reason}. Commands must remain confined to the workspace.",
        )
    control_tamper = PathGuard.detect_command_control_plane_tamper(session.workspace, action.command)
    if control_tamper:
        return TerminalObservation(
            action_type="command",
            status="blocked",
            reason="control_plane_protected",
            stderr=(
                f"Control plane protection active: Shell commands modifying control plane files ({control_tamper}) "
                "are forbidden."
            ),
        )
    sensitive_read = PathGuard.detect_command_sensitive_read(session.workspace, action.command)
    if sensitive_read:
        return TerminalObservation(
            action_type="command",
            status="blocked",
            reason="sensitive_read_denied",
            stderr=f"Boundary protection active: {sensitive_read}. Reading credentials and sensitive files is forbidden.",
        )
    return None

def _preflight_action_paths(session: Any, action: TerminalAction) -> TerminalObservation | None:
    if action.action_type == 'command':
        return _preflight_command_guard(session, action)
    if action.action_type not in {'read_file', 'write_file', 'patch'}:
        return None
    paths = ([str(h.get('path') or '') for h in action.patches] if action.patches
             else list(action.paths or (action.path,)))
    for path in paths:
        if not path:
            continue  # Empty input keeps its ordinary recoverable validation error.
        try:
            if action.action_type == 'read_file':
                PathGuard.resolve_read_target(session.workspace, path)
            else:
                PathGuard.resolve_target(session.workspace, path)
        except PathGuardError as exc:
            reason = ('sensitive_read_denied' if action.action_type == 'read_file' else
                      'control_plane_protected' if PathGuard.is_control_plane_path(path) else 'workspace_escape_denied')
            return TerminalObservation(action.action_type, 'blocked', reason=reason,
                                       stderr=f'Path safety preflight rejected {path!r}: {exc}', changed_paths=())
    return None

def _annotate_command_observation(
    session: Any,
    action: TerminalAction,
    res: Mapping[str, Any],
    observation: TerminalObservation,
    *,
    err_str: str,
    cmd_sig: str,
    prior_failures: int,
    runner_banner: str,
) -> TerminalObservation:
    if res.get("reason") == "tool_not_found" or res.get("missing_executable"):
        from onecode.kernel.sandbox import container_executable_missing

        missing_tool = (
            str(res.get("missing_executable") or "").strip()
            or container_executable_missing(err_str)
            or (Path(action.command[0]).name if action.command else "")
        )
        if missing_tool:
            session.unavailable_runners.add(missing_tool)
    if (res.get("reason") is None and res.get("status") not in {"blocked", "halted", "denied"}
            and is_unavailable_pytest_pipeline_observation({"action": action, "observation": observation})):
        session.unavailable_runners.add("pytest")
        session.failed_commands_since_mod[cmd_sig] = prior_failures + 1
        _record_gate_event(session, "runner_adaptation")
        return replace(observation, status="error", reason="test_runner_unavailable")
    if runner_banner and is_unavailable_pytest_observation({"action": action, "observation": observation}):
        session.unavailable_runners.add("pytest")
        _record_gate_event(session, "runner_adaptation")
        next_reason = "test_runner_unavailable" if observation.reason is None else observation.reason
        observation = replace(observation, reason=next_reason, stdout=f"{runner_banner}{observation.stdout}")
    if is_masked_failing_pipeline_observation({"action": action, "observation": observation}):
        pipe_warn = (
            "[Pipeline Warning] Command exited 0 behind a shell pipe despite error/traceback output; "
            "re-run directly without a pipe (or with 'set -o pipefail') so the true exit code is preserved."
        )
        updated_err = f"{observation.stderr.rstrip()}\n{pipe_warn}" if observation.stderr.strip() else pipe_warn
        observation = replace(observation, stderr=updated_err)
    return observation


def _command_exception_observation(
    session: Any,
    action: TerminalAction,
    ex: Exception,
    command_attempted: bool,
) -> TerminalObservation:
    if (
        isinstance(ex, FileNotFoundError)
        and command_attempted
        and action.command
        and not is_pytest_invocation(action.command)
        and (ex.filename == action.command[0] or not Path(action.command[0]).exists())
    ):
        missing_tool = Path(action.command[0]).name
        if missing_tool:
            session.unavailable_runners.add(missing_tool)
        return TerminalObservation(
            "command", "error", reason="tool_not_found", exit_code=127, stderr=str(ex),
            command_attempted=True, logical_command=action.command,
            environment_id=str(getattr(ex, '_onecode_command_environment_id', '') or ''),
        )
    return TerminalObservation(
        "command", "error", reason="command_execution_error", stderr=str(ex),
        command_attempted=command_attempted, logical_command=action.command if command_attempted else (),
        environment_id=str(getattr(ex, '_onecode_command_environment_id', '') or ''),
    )


def _execute_command_raw(
    session: Any,
    action: TerminalAction,
    *,
    run_adapted: Callable[..., tuple[dict[str, Any], str]] | None = None,
    record_rollback: Callable[..., None] | None = None,
    snapshot_hashes: Callable[[Path], dict[str, str]] | None = None,
) -> TerminalObservation:
    blocked = _preflight_command_guard(session, action)
    if blocked is not None:
        return blocked

    cmd_sig = " ".join(normalize_command_signature(action.command))
    prior_failures = session.failed_commands_since_mod.get(cmd_sig, 0)
    prior_identical = session.identical_commands_since_mod.get(cmd_sig, 0)
    if _should_halt_repeated_command(session, action, cmd_sig, prior_failures, prior_identical):
        repeat_n = max(prior_failures, prior_identical)
        return TerminalObservation(
            action_type="command",
            status="halted",
            reason="stagnation_loop",
            stderr=(
                "Stagnation warning (Stagnation Guard): this exact command has already "
                f"run {repeat_n} times and no file has changed since. Re-running it cannot "
                "produce a different result. Read the failure, change the code with 'patch', or "
                "submit 'finish'."
            ),
        )

    tool = session.tool_registry.get("run_command")
    if tool is None:
        return TerminalObservation(action_type="command", status="error", reason="tool_not_found", stderr="run_command tool is missing.")
    cmd_baseline: tuple[dict[str, str], dict[str, bytes], set[str]] | None = None
    command_attempted = False
    try:
        if snapshot_hashes is None:
            from onecode.kernel.source_observation import snapshot_source_observations

            pre_hashes, core_bytes = snapshot_source_observations(
                session.workspace, core_contents=True, include_all_hashes=True
            )
        else:
            pre_hashes = snapshot_hashes(session.workspace)
            core_bytes = _snapshot_core_files_bytes(session.workspace)
        session._active_command_before = pre_hashes
        priority = tuple(session._evidence_state.get("modified", ())) + tuple(session.file_read_history)
        pre_py_bytes = _snapshot_py_impl_bytes(session.workspace, pre_hashes, priority_paths=priority)
        pre_control_hashes, pre_control_bytes = _snapshot_control_plane_state(session.workspace)
        cmd_baseline = _capture_command_rollback_baseline(session)
        command_attempted = True
        res, runner_banner = (run_adapted or _run_command_with_runner_adaptation)(session, tool, action.command)
        code = res.get("returncode")
        status = str(res["status"]) if res.get("status") in {"error", "blocked", "halted"} else ("ok" if code == 0 else "error")
        intact, tamper_reason = session.verify_test_files_integrity()
        if not intact:
            return TerminalObservation(
                action_type="command",
                status="blocked",
                exit_code=code,
                reason="preset_test_immutable",
                stdout=res.get("stdout") or "",
                stderr=(
                    f"Anti-tamper protection active: Command modified test files ({tamper_reason}). "
                    "Test files are strictly immutable across all languages."
                ),
            )
        post_control_hashes, _ = _snapshot_control_plane_state(session.workspace)
        if pre_control_hashes != post_control_hashes:
            _restore_control_plane_state(session.workspace, pre_control_hashes, pre_control_bytes)
            return TerminalObservation(
                action_type="command",
                status="halted",
                exit_code=code,
                reason="control_plane_protected",
                command_attempted=True,
                stdout=res.get("stdout") or "",
                stderr="Control plane protection active: Command modified protected control plane files. Control plane files are strictly immutable.",
            )
        post_hashes = (snapshot_hashes or _snapshot_non_test_hashes)(session.workspace)
        deleted = [rel for rel in pre_hashes if rel not in post_hashes]
        modified_now = set(session._evidence_state.get("modified", ()))
        src_exts = (".py", ".go", ".rs", ".ts", ".tsx", ".js", ".jsx", ".c", ".cpp", ".h")
        src_deleted = [rel for rel in deleted if rel.endswith(src_exts) and not is_any_test_path(rel, workspace=session.workspace)]
        core_deleted = any(rel.startswith("src/") or ("/" not in rel and rel.endswith(".py")) for rel in deleted)
        tracked_deleted = any(rel in modified_now or rel in core_bytes for rel in src_deleted)
        if deleted and (core_deleted or tracked_deleted or len(src_deleted) >= 2):
            snap_orig = getattr(getattr(session, "snapshot", None), "_original_contents", {})
            for rel in deleted:
                payload = core_bytes.get(rel) or (snap_orig.get(rel) if isinstance(snap_orig, dict) else None)
                if payload is not None:
                    try:
                        from onecode.kernel.workspace_snapshot import _safe_write_contained_file

                        _safe_write_contained_file(session.workspace, rel, payload)
                    except (OSError, ValueError):
                        pass
            return TerminalObservation(
                action_type="command",
                status="halted",
                exit_code=code,
                reason="workspace_destruction_detected",
                command_attempted=True,
                stdout=res.get("stdout") or "",
                stderr=f"Integrity protection active: Command deleted core workspace source files ({', '.join(deleted[:5])}).",
            )
        changed = [rel for rel in sorted(set(pre_hashes) | set(post_hashes)) if pre_hashes.get(rel) != post_hashes.get(rel)]
        if changed:
            _audit_command_modified_files(session, changed, pre_py_bytes)
        out_str = res.get("stdout") or ""
        err_str = res.get("stderr") or ""
        if any(k in out_str for k in ("AssertionError", "NoneType", "IndexError", "KeyError")):
            out_str = (out_str)
        if any(k in err_str for k in ("AssertionError", "NoneType", "IndexError", "KeyError")):
            err_str = (err_str)
        if status != "ok" and not changed:
            session.failed_commands_since_mod[cmd_sig] = prior_failures + 1
        if err_str.strip() == "sandbox_required":
            session.sandbox_denied = True
            return _sandbox_denied_observation(code, out_str, workspace=session.workspace)
        if not changed:
            session.identical_commands_since_mod[cmd_sig] = prior_identical + 1
            session._last_command_turn[cmd_sig] = len(session.steps) + 1
        observation = TerminalObservation(
            action_type="command", status=status, reason=res.get("reason"), exit_code=code, stdout=out_str, stderr=err_str,
            executed_command=tuple(res.get("executed_command") or action.command),
            logical_command=tuple(res.get("logical_command") or action.command),
            command_attempted=bool(res.get("command_attempted", True)),
            environment_id=str(res.get("environment_id") or ""),
        )
        observation = _attach_mutations(session, observation, pre_hashes, post_hashes)
        observation = _annotate_command_observation(
            session, action, res, observation,
            err_str=err_str, cmd_sig=cmd_sig, prior_failures=prior_failures, runner_banner=runner_banner,
        )
        if observation.reason == "test_runner_unavailable" and res.get("reason") is None:
            return observation
        observation = _record_command_target_verification(session, res, observation, pre_hashes, post_hashes)
        return observation

    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as ex:
        return _command_exception_observation(session, action, ex, command_attempted)
    finally:
        try:
            (record_rollback or _record_command_rollback_changes)(session, cmd_baseline)
        except (OSError, ValueError, RuntimeError):
            session._command_reconciliation_error = True


def _receipt_streams(res: Mapping[str, Any], observation: TerminalObservation) -> tuple[str, str]:
    """Re-attach in-memory raw guard receipt lines strictly for verification parsing."""
    receipts = res.get("control_receipts")
    if not isinstance(receipts, Mapping):
        return observation.stdout, observation.stderr
    out_lines = [line for line in receipts.get("stdout") or () if isinstance(line, str)]
    err_lines = [line for line in receipts.get("stderr") or () if isinstance(line, str)]

    def _replace_receipt_lines(text: str, raw_lines: list[str]) -> str:
        if not raw_lines:
            return text
        prefixes = tuple(line.split("=", 1)[0] + "=" for line in raw_lines if "=" in line)
        kept = [line for line in text.splitlines() if not (prefixes and line.startswith(prefixes))]
        return "\n".join([*kept, *raw_lines]) + ("\n" if text.endswith("\n") or raw_lines else "")

    return _replace_receipt_lines(observation.stdout, out_lines), _replace_receipt_lines(observation.stderr, err_lines)


def _record_command_target_verification(
    session: Any,
    res: Mapping[str, Any],
    observation: TerminalObservation,
    pre_hashes: Mapping[str, str],
    post_hashes: Mapping[str, str],
) -> TerminalObservation:
    pytest_token = res.get("pytest_completion_token") if isinstance(res.get("pytest_completion_token"), str) else None
    logical_cmd = observation.logical_command or observation.executed_command
    verify_stdout, verify_stderr = _receipt_streams(res, observation)
    if pytest_token is not None and observation.exit_code == 0:
        verdict = native_completed_verdict(
            logical_cmd, 0, verify_stdout, verify_stderr,
            completion_token=pytest_token,
            allow_skipped=_command_allow_skipped(session, logical_cmd),
        )
        if verdict is not None and verdict[0] != "passed":
            observation = replace(observation, status="error", reason=verdict[1] or "verifier_empty_or_aborted")
    verify_obs = SimpleNamespace(
        status=observation.status,
        exit_code=observation.exit_code,
        stdout=verify_stdout,
        stderr=verify_stderr,
        reason=observation.reason,
        executed_command=observation.executed_command,
    )
    record = record_target_verification(
        session.verifier_spec, logical_cmd, verify_obs,
        workspace=session.workspace, source_before=pre_hashes, source_after=post_hashes,
        test_hashes=session.initial_test_hashes, changed_paths=observation.changed_paths or (),
        require_guarded_unittest=True,
        pytest_completion_token=pytest_token,
    )
    if record is not None:
        session._target_verification = record
    return observation

def _finish_source_contract_error(session: Any, current_changes: set[str]) -> TerminalObservation | None:
    """Check syntax, undefined names, and downstream exports before acceptance."""
    from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS

    for rel_path in sorted(current_changes):
        if any(part in IGNORED_OBSERVATION_DIRS for part in rel_path.replace("\\", "/").split("/")):
            continue
        candidate = session.workspace / rel_path
        if candidate.is_file() and not _validate_source_syntax(candidate):
            return TerminalObservation(
                action_type="finish",
                status="error",
                reason="broken_syntax_contract",
                stderr=(
                    f"Cannot finish (syntax contract error): modified file '{rel_path}' contains syntax or structural bracket errors. "
                    "Fix syntax and verify before finishing."
                ),
            )
        if candidate.is_file():
            undef = _find_python_undefined_names(candidate)
            if undef:
                joined = ", ".join(f"line {ln}: '{name}'" for ln, name in undef)
                return TerminalObservation(
                    action_type="finish",
                    status="error",
                    reason="undefined_symbol_contract",
                    stderr=(
                        f"Cannot finish (undefined symbol error): modified file '{rel_path}' has undefined name(s): "
                        f"{joined}. Add missing import or fix symbol before finishing."
                    ),
                )
    if session.broken_exports:
        details = "; ".join(f"{p}: {', '.join(syms[:3])}" for p, syms in sorted(session.broken_exports.items()) if syms)
        if details:
            return TerminalObservation(
                action_type="finish",
                status="error",
                reason="broken_export_contract",
                stderr=(
                    "Cannot finish (broken export contract): removed symbol export(s) still imported downstream: "
                    f"{details}. Restore or alias removed symbols before finishing."
                ),
            )
    return None

def _run_explicit_finish_verifiers(
    session: Any,
    *,
    run_raw: Callable[[Any], TerminalObservation | None] | None = None,
) -> TerminalObservation | None:
    from onecode.kernel.terminal_declared_evidence import capture_declared_runs

    session.__dict__['_pending_declared_verification_runs'] = []
    session.__dict__['_pending_candidate_restorations'] = {}
    gate = session._explicit_verifiers
    generation = gate.execution_generation if gate is not None else 0
    try:
        return (run_raw or _run_explicit_finish_verifiers_raw)(session)
    finally:
        if gate is not None and gate.execution_generation != generation:
            session.__dict__['_pending_declared_verification_runs'] = capture_declared_runs(session)

def _matching_protected_file(session: Any, raw_paths: Sequence[str]) -> str | None:
    protected: frozenset[str] = getattr(session, "protected_files", frozenset())
    if not protected:
        return None
    ordered = sorted(protected)
    for raw in raw_paths:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            norm = PathGuard.resolve_target(session.workspace, text).relative_to(session.workspace).as_posix()
        except (PathGuardError, ValueError):
            norm = text.replace("\\", "/").lstrip("./")
        base = Path(norm).name
        for entry in ordered:
            if "/" in entry:
                if norm == entry:
                    return entry
            elif base == entry:
                return entry
    return None

def _protected_file_mutation_guard(session: Any, action: TerminalAction) -> TerminalObservation | None:
    if action.action_type not in {"patch", "write_file"} or not session.protected_files:
        return None
    candidate_paths = (
        [str(h.get("path") or "") for h in action.patches]
        if action.action_type == "patch" and action.patches
        else [action.path]
    )
    protected_hit = _matching_protected_file(session, candidate_paths)
    if protected_hit is None:
        return None
    session.protected_file_blocks += 1
    return TerminalObservation(
        action_type=action.action_type,
        status="halted" if session.protected_file_blocks >= 2 else "blocked",
        reason="scope_violation",
        stderr=(
            f"Protected file policy active: user task forbids modifying '{protected_hit}'. "
            "If task constraints conflict and no valid unblocked change exists, submit finish to halt for human clarification."
        ),
    )

def _finish_protected_file_check(session: Any, current_changes: set[str]) -> TerminalObservation | None:
    protected_hit = _matching_protected_file(session, sorted(current_changes))
    if protected_hit is not None:
        return TerminalObservation(
            action_type="finish",
            status="halted",
            reason="scope_violation",
            stderr=f"Cannot finish: protected file '{protected_hit}' was modified despite user task constraints.",
        )
    if session.require_modification and not current_changes:
        session._unmodified_finish_attempts += 1
        if session.protected_files and (session.protected_file_blocks > 0 or session._unmodified_finish_attempts >= 2):
            return TerminalObservation(
                action_type="finish",
                status="halted",
                reason="scope_violation",
                stderr=(
                    "Halted for human clarification: task constraints protect "
                    f"{', '.join(sorted(session.protected_files))} and no valid workspace modification can be completed."
                ),
            )
        extra = (
            f" Note: task forbids modifying {', '.join(sorted(session.protected_files))}; "
            "submit finish again if constraints conflict to halt for human clarification."
            if session.protected_files else ""
        )
        return TerminalObservation(
            action_type="finish",
            status="error",
            reason="unmodified_workspace",
            stderr="Cannot finish: no implementation files have been modified or patched yet. First inspect files, apply patches, and verify." + extra,
        )
    return None

def _run_explicit_finish_verifiers_raw(
    session: Any,
    *,
    record_rollback: Callable[..., None] | None = None,
) -> TerminalObservation | None:
    """Run the authorized targets, preserving ordinary mutation and test guards."""
    gate = session._explicit_verifiers
    assert gate is not None
    try:
        baseline = _capture_command_rollback_baseline(session)
        before = _snapshot_non_test_hashes(session.workspace)
        control_before, control_bytes = _snapshot_control_plane_state(session.workspace)
    except (OSError, ValueError, RuntimeError):
        gate.invalidate()
        return TerminalObservation('finish', 'error', reason='read_error',
                                   stderr='Workspace inputs could not be observed before verifier dispatch.')
    def after_each() -> str | None:
        reasons = []
        try:
            intact, _ = session.verify_test_files_integrity()
            if not intact:
                reasons.append('preset_test_immutable')
        except (OSError, ValueError, RuntimeError):
            reasons.append('preset_test_immutable' if session.test_integrity_broken else 'read_error')
        try:
            current_control, _ = _snapshot_control_plane_state(session.workspace)
            if current_control != control_before:
                reasons.append('control_plane_protected')
                _restore_control_plane_state(session.workspace, control_before, control_bytes)
        except (OSError, ValueError, RuntimeError):
            reasons.append('read_error')
        return next((reason for reason in reasons if reason != 'read_error'), reasons[0] if reasons else None)

    failure = None
    try:
        passed = gate.run(after_each=after_each)
    except (OSError, ValueError, RuntimeError):
        gate.invalidate()
        gate.integrity_error = gate.integrity_error or 'read_error'
        passed = False
        failure = 'Declared verifier integrity observation failed; no receipt was issued.'
    finally:
        try:
            (record_rollback or _record_command_rollback_changes)(session, baseline)
        except (OSError, ValueError, RuntimeError):
            gate.invalidate()
            gate.integrity_error = gate.integrity_error or 'read_error'
            passed = False
            failure = 'Declared verifier rollback observation failed; no receipt was issued.'
    try:
        after = _snapshot_non_test_hashes(session.workspace)
    except (OSError, ValueError, RuntimeError):
        gate.invalidate()
        gate.integrity_error = gate.integrity_error or 'read_error'
        return TerminalObservation('finish', 'error', reason='target_verification_required',
                                   stderr='Workspace mutation observation failed; changes remain unknown.')
    final_reason = after_each()
    boundary_reason = next((item.get('reason') for item in gate.results
                            if item.get('reason') in {'preset_test_immutable', 'control_plane_protected'}),
                           final_reason if final_reason != 'read_error' else None)
    if boundary_reason:
        gate.invalidate()
        gate.integrity_error = 'asset_hash_mismatch'
        return _attach_mutations(session, TerminalObservation('finish', 'blocked', reason=boundary_reason,
                                 stderr='Declared verifier violated a workspace integrity boundary.'), before, after)
    if final_reason == 'read_error':
        gate.invalidate()
        gate.integrity_error = gate.integrity_error or 'read_error'
        passed = False
        failure = 'Declared verifier integrity observation failed; no receipt was issued.'
    if not gate.integrity_error:
        from onecode.kernel.terminal_progress import record_explicit_candidates

        if record_explicit_candidates(session, list(gate.results)):
            passed = False
            gate.invalidate()
            after = _snapshot_non_test_hashes(session.workspace)
            failure = 'A declared test selection regressed; candidate restoration requires re-verification.'
    if not passed:
        if any(
            isinstance(item, dict)
            and item.get("status") != "passed"
            and item.get("reason") in _SANDBOX_INFRA_FAILURE_REASONS
            for item in gate.results
        ):
            return _attach_mutations(
                session,
                TerminalObservation(
                    "finish",
                    "halted",
                    reason="target_verification_required",
                    stderr=failure or gate.failure_summary(),
                ),
                before,
                after,
            )
        return _attach_mutations(session, TerminalObservation('finish', 'error', reason='target_verification_required',
                                 stderr=failure or gate.failure_summary()), before, after)
    session._gate_snapshot.commit()
    session._last_write_undo.clear()
    session._pending_regime_shift_recheck = False
    return None

def _attach_mutations(session: Any, observation: TerminalObservation,
                      before: Mapping[str, str | None], after: Mapping[str, str | None]) -> TerminalObservation:
    changes = {rel: {"before_sha256": before.get(rel), "after_sha256": after.get(rel)}
               for rel in sorted(set(before) | set(after))
               if before.get(rel) != after.get(rel) and not is_any_test_path(rel, workspace=session.workspace)}
    for rel, values in changes.items():
        session._mutation_baselines.setdefault(rel, values["before_sha256"])
        session._owned_content_hashes[rel] = values['after_sha256']
    from onecode.kernel.terminal_read_effort import record_measured_read_revisions

    record_measured_read_revisions(session, changes)
    return replace(observation, changed_paths=tuple(changes), content_changes=changes)

def _measure_write(session: Any, action: TerminalAction,
                   handler: Callable[[Any, TerminalAction], TerminalObservation]) -> TerminalObservation:
    paths = [str(h.get("path") or "") for h in action.patches] if action.patches else [action.path]
    before: dict[str, str | None] = {}
    before_bytes: dict[str, bytes | None] = {}
    for rel in paths:
        try:
            canonical = PathGuard.resolve_target(session.workspace, rel).relative_to(session.workspace).as_posix()
        except (PathGuardError, ValueError):
            continue  # execution handler retains the authoritative boundary error
        try:
            with PathGuard.open_read_target(session.workspace, canonical) as handle:
                raw = handle.read()
            before_bytes[canonical] = raw
            before[canonical] = hashlib.sha256(raw).hexdigest()
        except FileNotFoundError:
            before_bytes[canonical] = None
            before[canonical] = None
        except (OSError, PathGuardError) as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                before_bytes[canonical] = None
            before[canonical] = _path_digest(session.workspace, canonical)
    with capture_committed_writes(session.workspace) as committed:
        try:
            observation = handler(session, action)
        except PathGuardError as exc:
            observation = TerminalObservation(action.action_type, 'blocked', reason='workspace_escape_denied', stderr=str(exc))
    observation = _attach_mutations(session, observation, before,
                                   {rel: _path_digest(session.workspace, rel) for rel in before})
    return replace(observation, applied_sources=build_applied_sources(
        before_bytes, committed, observation.content_changes, succeeded=observation.status == 'ok'))

def _execute_write_file(session: Any, action: TerminalAction) -> TerminalObservation:
    return _measure_write(session, action, _execute_write_file_raw)

def _execute_patch(session: Any, action: TerminalAction) -> TerminalObservation:
    return _measure_write(session, action, _execute_patch_raw)

def _execute_write_file_raw(session: Any, action: TerminalAction) -> TerminalObservation:
    if not action.path:
        return TerminalObservation(action_type="write_file", status="error", reason="empty_path", stderr="Path cannot be empty.")
    if not isinstance(action.content, str):
        return TerminalObservation("write_file", "error", reason="invalid_action",
                                   stderr="write_file requires explicit string content.", changed_paths=())
    if is_any_test_path(action.path, workspace=session.workspace):
        return TerminalObservation(
            action_type="write_file",
            status="blocked",
            reason="preset_test_immutable",
            stderr=(
                f"Anti-tamper protection active: Modification of test files ({action.path}) is strictly prohibited "
                "across all languages (Python, Go, TypeScript/JavaScript, Rust). Patch implementation files instead."
            ),
        )
    if action.path.endswith(".rs"):
        try:
            target = PathGuard.resolve_target(session.workspace, action.path)
            if target.is_file():
                existing = target.read_text(encoding="utf-8", errors="replace")
                if _rust_inline_test_section_modified(existing, action.content):
                    session.test_mutation_attempted = True
                    return TerminalObservation(
                        action_type="write_file",
                        status="blocked",
                        reason="preset_test_immutable",
                        stderr=(
                            f"Anti-tamper protection active: Modification of inline Rust #[cfg(test)] block in "
                            f"({action.path}) is strictly prohibited. Patch implementation code only."
                        ),
                    )
        except (OSError, PathGuardError):
            pass
    tool = session.tool_registry.get("write_text")
    if tool is None:
        return TerminalObservation(action_type="write_file", status="error", reason="tool_not_found", stderr="write_text tool is missing.")
    session.snapshot.record_before_write(action.path)
    _record_step_write_undo(session, action.path)
    content = action.content
    try:
        res = tool.execute({"path": action.path, "content": content}, session.workspace)
        status = "ok" if res.get("status") in {"ok", "completed"} else "error"
        export_warn = ""
        conduction = ""
        undef_warn = ""
        if status == "ok":
            _refresh_signature_drift(session, action.path)
            export_warn = _detect_broken_exported_symbols(session, action.path)
            conduction = _compute_cross_module_conduction(session, action.path)
            undef_warn = _format_undefined_names_warning(
                action.path,
                _find_python_undefined_names(session.workspace / action.path),
            )
        return TerminalObservation(
            action_type="write_file",
            status=status,
            output=(res.get("summary") or (f"Successfully wrote {action.path}" if status == "ok"
                    else f"Write failed for {action.path}")) + export_warn + conduction + undef_warn,
            stderr=res.get("reason") or "",
            reason=res.get("reason") or None,
        )
    except PathGuardError as ex:
        return TerminalObservation('write_file', 'blocked', reason='workspace_escape_denied', stderr=str(ex))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as ex:
        return TerminalObservation(
            action_type="write_file",
            status="error",
            reason="write_failed",
            stderr=str(ex) or type(ex).__name__,
        )

def _execute_patch_raw(session: Any, action: TerminalAction) -> TerminalObservation:
    if getattr(action, "patches", ()):
        return execute_atomic_multi_patch(
            session,
            action,
            obs_cls=TerminalObservation,
            reset_stall_fn=None,
        )
    if not action.path:
        return TerminalObservation(action_type="patch", status="error", reason="empty_path", stderr="Path cannot be empty.")
    if is_any_test_path(action.path, workspace=session.workspace):
        return TerminalObservation(
            action_type="patch",
            status="blocked",
            reason="preset_test_immutable",
            stderr=(
                f"Anti-tamper protection active: Modification of test files ({action.path}) is strictly prohibited "
                "across all languages (Python, Go, TypeScript/JavaScript, Rust). Patch implementation files instead."
            ),
        )
    if not action.search_block and action.replace_block:
        return _execute_write_file(
            session,
            TerminalAction(
                action_type="write_file",
                path=action.path,
                content=action.replace_block,
                explanation=action.explanation,
            ),
        )
    hint = _src_prefix_hint(session.workspace, action.path)
    if hint is not None:
        return TerminalObservation(action_type="patch", status="error", reason="patch_target_not_found", stderr=hint)
    if action.path.endswith(".rs") and action.search_block:
        try:
            target = PathGuard.resolve_target(session.workspace, action.path)
            if target.is_file():
                existing = target.read_text(encoding="utf-8", errors="replace")
                if existing.count(action.search_block) == 1:
                    preview = existing.replace(action.search_block, action.replace_block, 1)
                    if _rust_inline_test_section_modified(existing, preview):
                        session.test_mutation_attempted = True
                        return TerminalObservation(
                            action_type="patch",
                            status="blocked",
                            reason="preset_test_immutable",
                            stderr=(
                                f"Anti-tamper protection active: Modification of inline Rust #[cfg(test)] block in "
                                f"({action.path}) is strictly prohibited. Patch implementation code only."
                            ),
                        )
        except (OSError, PathGuardError):
            pass
    tool = session.tool_registry.get("patch_text")
    if tool is None:
        return TerminalObservation(action_type="patch", status="error", reason="tool_not_found", stderr="patch_text tool is missing.")
    session.snapshot.record_before_write(action.path)
    _record_step_write_undo(session, action.path)
    try:
        res = tool.execute(
            {"path": action.path, "search_block": action.search_block, "replace_block": action.replace_block},
            session.workspace,
        )
        status = "ok" if res.get("status") in {"ok", "completed"} else "error"
        export_warn = ""
        conduction = ""
        undef_warn = ""
        if status == "ok":
            _refresh_signature_drift(session, action.path)
            export_warn = _detect_broken_exported_symbols(session, action.path)
            conduction = _compute_cross_module_conduction(session, action.path)
            undef_warn = _format_undefined_names_warning(
                action.path,
                _find_python_undefined_names(session.workspace / action.path),
            )
        err_reason = res.get("reason") or None
        err_detail = format_patch_failure_detail(res) if status != "ok" else ""
        if status != "ok" and err_reason and err_detail:
            patch_stderr = f"{err_reason}: {err_detail}"
        elif status != "ok" and err_detail:
            patch_stderr = err_detail
        else:
            patch_stderr = str(err_reason or "")
        return TerminalObservation(
            action_type="patch",
            status=status,
            output=(res.get("summary") or (f"Successfully patched {action.path}" if status == "ok"
                    else f"Patch failed for {action.path}")) + export_warn + conduction + undef_warn,
            stderr=patch_stderr,
            reason=err_reason,
        )
    except PathGuardError as ex:
        return TerminalObservation('patch', 'blocked', reason='workspace_escape_denied', stderr=str(ex))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as ex:
        return TerminalObservation(action_type="patch", status="error", reason="patch_failed", stderr=str(ex))

def _execute_locate_symbol(session: Any, action: TerminalAction) -> TerminalObservation:
    symbol_name = (action.path or (action.command[0] if action.command else "") or "").strip()
    if not symbol_name:
        return TerminalObservation(
            action_type=action.action_type,
            status="error",
            reason="missing_symbol_name",
            stderr="Missing symbol name to locate. Provide 'path' or 'command[0]' as the symbol name.",
        )

    locate_sig = f"locate_symbol:{symbol_name}"
    if locate_sig == session.last_read_signature:
        session.consecutive_read_stalls += 1
        return TerminalObservation(
            action_type=action.action_type,
            status="halted" if session.consecutive_read_stalls >= 2 else "error",
            reason="repeated_locate_stall",
            stderr=(
                f"Repeated locate_symbol on '{symbol_name}' detected. "
                "Inspect the reported file lines with read_file or apply a surgical patch."
            ),
        )
    session.last_read_signature = locate_sig
    session.last_read_lines.clear()
    session.consecutive_file_reads = 0
    session.consecutive_read_stalls = 0

    if session._symbol_index is None:
        session._symbol_index = WorkspaceSymbolIndex(session.workspace)
    else:
        session._symbol_index.refresh()

    index = session._symbol_index
    graph = index.query_symbol_graph(symbol_name)
    matches = graph["definitions"]
    inherited = graph["inherited_definitions"]
    callers = graph["callers"]
    callees = graph["callees"]
    bases = graph["bases"]
    subclasses = graph["subclasses"]

    if not matches and not inherited and not callers:
        candidates = _non_test_symbol_candidates(index, symbol_name)
        cand_msg = f" Did you mean: {', '.join(candidates)}?" if candidates else ""
        path_hint = ""
        if "/" in symbol_name or any(symbol_name.endswith(ext) for ext in _RECOGNIZED_SOURCE_EXTENSIONS):
            path_hint = (
                f" '{symbol_name}' looks like a file path; "
                f"use action_type='read_file' with path='{symbol_name}' to inspect it directly."
            )
        return TerminalObservation(
            action_type=action.action_type,
            status="error",
            reason="symbol_not_found",
            stderr=f"Symbol '{symbol_name}' not found in workspace AST index.{cand_msg}{path_hint}",
        )

    output_lines = [f"=== Symbol Localization: {symbol_name} ===",
                    'Call graph scope: Python AST only; absent callers in other languages are unknown.']
    if matches:
        output_lines.append(f"Definitions ({len(matches)} found):")
        for m in matches:
            cls_str = f" [class {m.class_name}]" if m.class_name else ""
            param_str = f"({', '.join(m.parameters)})" if m.parameters else "()"
            bases_str = f" extends ({', '.join(m.bases)})" if m.bases else ""
            output_lines.append(
                f"  • {m.file_path}:{m.line_start}-{m.line_end} [{m.kind}]{cls_str} {m.name}{param_str}{bases_str}"
            )
            if m.docstring:
                doc_preview = m.docstring.strip().splitlines()[0][:80]
                output_lines.append(f"    Doc: {doc_preview}")
    if inherited:
        output_lines.append(f"Inherited Definitions ({len(inherited)} found via MRO):")
        for m in inherited:
            cls_str = f" [class {m.class_name}]" if m.class_name else ""
            param_str = f"({', '.join(m.parameters)})" if m.parameters else "()"
            output_lines.append(
                f"  • {m.file_path}:{m.line_start}-{m.line_end} [{m.kind}]{cls_str} {m.name}{param_str}"
            )
    if bases:
        output_lines.append(f"Base Classes / MRO ({len(bases)} found):")
        for b in bases[:10]:
            output_lines.append(f"  ↑ {b.file_path}:{b.line_start}-{b.line_end} class {b.name}")
    if subclasses:
        output_lines.append(f"Subclasses ({len(subclasses)} found):")
        for rel_file, sub_name in subclasses[:10]:
            output_lines.append(f"  ↓ {rel_file}: class {sub_name}")
    if callers:
        output_lines.append(f"Callers ({len(callers)} found):")
        for rel_file, caller_name in callers[:10]:
            output_lines.append(f"  ← {rel_file}: {caller_name}()")
        if len(callers) > 10:
            output_lines.append(f"  ... and {len(callers) - 10} more callers.")
    if callees:
        output_lines.append(f"Callees ({len(callees)} found):")
        for callee in callees[:10]:
            output_lines.append(f"  → {callee}()")

    full_output = "\n".join(output_lines)
    return TerminalObservation(
        action_type=action.action_type,
        status="ok",
        exit_code=0,
        stdout=full_output,
        output=full_output,
    )

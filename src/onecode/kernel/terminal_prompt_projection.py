"""Prompt projection, read-window folding, file-change manifest, and advisory filtering."""
from __future__ import annotations

import os
import re
import subprocess

from collections.abc import (
    Mapping,
    Sequence,
)
from onecode.kernel.path_guard import PathGuard
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.terminal_governance_hook import compute_terminal_workload_envelope
from onecode.kernel.terminal_observations import (
    effective_history_fields,
    effective_mutation_paths,
    get_governance_mode,
    is_governance_enabled,
    is_inspection_command as _is_inspection_command,
    is_masked_failing_pipeline_observation,
    is_preflight_denial_observation,
    is_substantive_execution_failure,
    is_unavailable_pytest_observation,
    iter_workspace_impl_files,
    observed_mutation_paths,
)
from onecode.kernel.terminal_progress_advisories import progress_signals
from onecode.kernel.terminal_read_projection import (
    _NUMBERED_LINE_RE,
    _is_internal_evidence_path,
    _observed_read_paths,
    _split_batch_read_sections,
)
from onecode.kernel.terminal_restoration_view import (
    RestorationView,
    restoration_directive,
)
from pathlib import Path
from typing import Any

from onecode.kernel.terminal_read_projection import (  # noqa: F401
    ReadProjectionReceipt,
    _BATCH_READ_HEADER_RE,
    _GLOBAL_READ_PROMPT_BUDGET,
    _IGNORED_ARTIFACT_DIRS,
    _RECENT_HISTORY_WINDOW,
    _SINGLE_SLICE_FULL_CAP,
    _STEP_EXCERPT_RANGE_RE,
    _STEP_EXCERPT_TOTAL_RE,
    _STRUCTURAL_SIG_LINE_RE,
    _build_merged_read_projection,
    _classify_projected_recoveries,
    _classify_read_window_slots,
    _clip_assembled_excerpt,
    _current_read_versions,
    _finalize_read_recoveries,
    _format_merged_file_excerpt,
    _is_repair_read_target,
    _is_valid_read_pagination,
    _line_ranges,
    _missing_read_path_hint,
    _parse_numbered_excerpt,
    _prepare_read_history,
    _project_pending_read_lines,
    _ranges_mostly_disjoint,
    _read_file_excerpt,
    _read_file_snapshot,
    _read_history_event,
    _read_history_summary,
    _read_truncation_notice,
    _record_projected_read_delivery,
    _render_read_slot_content,
    _render_structural_read_overview,
    _resolved_line_range,
    _src_prefix_hint,
    _step_read_line_range,
    _sync_visible_read_lines,
    _verified_projected_read_lines,
    _version_read_history,
    bind_prompt_delivery,
    build_truncation_record,
    commit_prompt_delivery as _commit_prompt_delivery_impl,
    confirmed_prompt_delivery,
    read_projection_limit_message,
    refresh_read_versions,
    render_read_slot_with_metadata,
)


def commit_prompt_delivery(*args: Any, **kwargs: Any) -> Any:
    """Delegate with live module globals so tests can patch refresh_read_versions."""
    kwargs.setdefault("refresh_versions", refresh_read_versions)
    return _commit_prompt_delivery_impl(*args, **kwargs)


_COLLECTION_RETURN = re.compile(r"return\s+(?:\{|\[|set\(|list\()")

_SCALAR_RETURN = re.compile(r"""return\s+(?:'[^']*'|"[^"]*"|None|True|False|[A-Za-z_][A-Za-z0-9_]*)""")

def _patch_widens_return_to_collection(action: Any) -> bool:
    search = action.search_block
    replace = action.replace_block
    if not _COLLECTION_RETURN.search(replace) or _COLLECTION_RETURN.search(search):
        return False
    return _SCALAR_RETURN.search(search) is not None

def _patch_replaces_equality_with_membership(action: Any) -> bool:
    return "==" in action.search_block and " in " in action.replace_block

def _command_reports_missing_test(observation: Any) -> bool:
    if observation.exit_code == 4:
        return True
    text = f"{observation.stdout}\n{observation.stderr}".lower()
    return "no tests ran" in text

def _git_status_lines(workspace: Path) -> frozenset[str]:
    try:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "status",
                "--porcelain",
                "--no-optional-locks",
            ],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return frozenset(line for line in proc.stdout.splitlines() if line.strip())
    except Exception:
        pass
    return frozenset()

def _session_has_modifications(
    workspace: Path,
    steps: Sequence[Any],
    initial_git_status: frozenset[str] | None = None,
) -> bool:
    if any(effective_mutation_paths(s) for s in effective_history_fields(steps)):
        return True
    baseline = initial_git_status or frozenset()
    for line in _git_status_lines(workspace):
        if line in baseline:
            continue
        target_rel = line[3:].strip()
        if " -> " in target_rel:
            target_rel = target_rel.split(" -> ", 1)[1].strip()
        if _is_internal_evidence_path(target_rel) or is_any_test_path(target_rel, workspace=workspace):
            continue
        return True
    return False

_RECOGNIZED_SOURCE_EXTENSIONS = (
    ".py", ".go", ".rs", ".ts", ".js", ".json", ".c", ".cpp", ".h"
)

def _collect_workspace_manifest_paths(
    workspace: Path,
    *,
    impl_limit: int = 16,
    test_limit: int = 6,
    scan_limit: int = 400,
) -> tuple[list[str], list[str]]:
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    manifest = bounded_workspace_manifest(workspace, impl_limit=impl_limit, test_limit=test_limit, scan_limit=scan_limit)
    return manifest["implementation"], manifest["tests"]

def _workspace_file_manifest(
    workspace: Path,
    modified_files: tuple[str, ...] | set[str] | list[str] = (),
) -> str:
    """Format a compact read-only workspace file manifest."""
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    manifest = bounded_workspace_manifest(workspace)
    impl_files, test_files = manifest["implementation"], manifest["tests"]
    if not impl_files and not test_files and not manifest["scan_truncated"]:
        return ""
    details = manifest["file_details"]

    def _fmt(relative: str) -> str:
        info = details.get(relative)
        if not info:
            return relative
        count = str(info["lines"]) + ("+" if info["lines_truncated"] else "")
        return f"{relative}({count}L/{info['bytes']}B)"

    parts = [f"impl=[{', '.join(_fmt(p) for p in impl_files) or 'none'}]"]
    if test_files:
        parts.append(f"tests=[{', '.join(_fmt(p) for p in test_files)}]")
    if manifest["scan_truncated"]:
        parts.append("scan truncated; unlisted files and tests may exist")
    elif manifest["listing_truncated"]:
        parts.append("listing truncated")
    mod_sorted = sorted({strip_relative_prefix(str(p)) for p in modified_files if p})
    if mod_sorted:
        parts.append(f"modified=[{', '.join(mod_sorted)}]")
    heading = "Workspace Files"
    return f"{heading}: {'; '.join(parts)}"

def _detect_workspace_unittest_hint(workspace: Path) -> str:
    """Infer unittest only from explicit TestCase inheritance, never mock imports."""
    import ast

    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    manifest = bounded_workspace_manifest(workspace, impl_limit=400, test_limit=16)
    if manifest['scan_truncated'] or manifest['listing_truncated']:
        return ""
    test_files = manifest['tests']
    saw_unittest = False
    for rel in test_files:
        if not rel.endswith(".py"):
            continue
        try:
            with PathGuard.open_read_target(workspace, rel) as handle:
                raw = handle.read(131073)
            if len(raw) > 131072:
                return ""
            tree = ast.parse(raw.decode("utf-8"))
        except (OSError, ValueError, UnicodeError, SyntaxError):
            return ""
        if any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
               for node in tree.body):
            return ""
        modules: set[str] = {"unittest"}
        bases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "pytest":
                        return ""
                    if alias.name == "unittest":
                        modules.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module == "pytest":
                    return ""
                if node.module == "unittest":
                    bases.update(alias.asname or alias.name for alias in node.names if alias.name == "TestCase")
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and any(
                isinstance(base, ast.Name) and base.id in bases or
                isinstance(base, ast.Attribute) and base.attr == "TestCase" and
                isinstance(base.value, ast.Name) and base.value.id in modules for base in node.bases
            ):
                saw_unittest = True
    if not saw_unittest:
        return ""
    return "python3 -m unittest discover -s tests" if (workspace / "tests").is_dir() else "python3 -m unittest discover"

def _last_applied_write_from_steps(steps: Sequence[Any]) -> Any | None:
    """Most recent write that landed, from a plain step list."""
    for step, fields in reversed(list(zip(steps, effective_history_fields(steps)))):
        if effective_mutation_paths(fields):
            return step
    return None

_TEST_CONTRACT_LINE_RE = re.compile(
    r"^\s*(?:assert\b|assert(?:_[A-Za-z_]\w*)?!?\s*\(|"
    r"(?:self\.|assert\.)assert\w*\s*\(|self\.fail\s*\(|"
    r"(?:with\s+)?pytest\.(?:raises|warns|fail)\s*\(|"
    r"(?:await\s+)?expect\s*\(|assert\.\w+\s*\(|"
    r"(?:t|b)\.(?:Errorf?|Fatalf?|FailNow|Fail)\s*\()"
)

def _has_verified_test_contract(
    steps: Sequence[Any],
    *,
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None = None,
) -> bool:
    """Whether limited test-contract evidence was delivered; never an acceptance verdict."""
    delivered_history = delivered_lines_by_version or {}
    # Keep current versions even when their delivery sets are empty: they
    # invalidate earlier content without rewriting per-action read events.
    latest_versions: dict[str, Any] = {path: version for path, version in delivered_history}
    for step in reversed(steps):
        observation = step.observation
        if step.action.action_type == "command":
            executed = tuple(getattr(observation, "executed_command", ()) or ())
            logical = tuple(getattr(observation, "logical_command", ()) or executed or step.action.command)
            if (
                observation.status in {"ok", "error"}
                and observation.exit_code is not None
                and not observation.reason
                and executed
                and _test_command_runner(logical) is not None
                and (observation.stdout.strip() or observation.stderr.strip())
                and not observation.stderr.strip().startswith("sandbox_required")
            ):
                counts = _parse_test_assertion_counts(
                    logical, observation.stdout, observation.stderr, observation.exit_code,
                )
                if counts is not None and counts[1] > 0:
                    return True
        if step.action.action_type != "read_file" and not getattr(step.observation, "read_events", ()):
            continue
        sections = dict(_split_batch_read_sections(observation.output or ""))
        for event in getattr(observation, "read_events", ()) or ():
            path = str(event.get("path") or "").removeprefix("./")
            if not is_any_test_path(path):
                continue
            version = event.get("content_sha256")
            latest_versions.setdefault(path, version)
            if version != latest_versions[path] or observation.status != "ok":
                continue
            delivered_lines = set(event.get("delivered_lines") or ()) if event.get("delivered") else set()
            delivered_lines.update(delivered_history.get((path, version), ()))
            for line in sections.get(path, "").splitlines():
                match = _NUMBERED_LINE_RE.match(line)
                if match and int(match.group(1)) in delivered_lines:
                    if _TEST_CONTRACT_LINE_RE.match(line[match.end():]):
                        return True
    return False

def _verified_finish_directive(steps: Sequence[Any], max_turns: int | None) -> str:
    final = max_turns is not None and len(steps) + 1 >= max_turns
    return ("Status Directive: " + (f"CRITICAL FINAL TURN (Turn {len(steps) + 1} of {max_turns}). " if final else "")
            + "Current-version target verification passed. Submit 'finish'" + (" NOW" if final else "")
            + " with the verified changes and any remaining limitations.")

def _broad_read_eviction_hint(steps: Sequence[Any]) -> str:
    if not steps:
        return ""
    latest = steps[-1]
    if getattr(latest.action, "action_type", None) != "read_file":
        return ""
    if getattr(latest.observation, "status", None) != "ok":
        return ""
    events = getattr(latest.observation, "read_events", ()) or ()
    pairs: list[tuple[Any, Any]] = [(ev.get("start_line"), ev.get("end_line")) for ev in events]
    if not pairs:
        pairs = [(getattr(latest.action, "start_line", None), getattr(latest.action, "end_line", None))]
    spans = [hi - lo + 1 for lo, hi in pairs if type(lo) is int and type(hi) is int and hi >= lo]
    if not spans:
        return ""
    if max(spans) > 32 or (len(spans) >= 2 and sum(spans) > 64):
        return (
            f" Your last read requested wide spans (up to {max(spans)} lines across {len(spans)} file(s)), "
            "which evicts earlier code and disqualifies <=32-line local retention. "
            "Inspect ONE target file in a <=32-line slice, then apply a targeted 'patch' immediately."
        )
    return ""

_ABA_RECOVERY_LOOP_WARNING = (
    " Repeated context-recovery reads are evicting each other in a loop and will exhaust read budget. "
    "Stop re-reading whole files: apply a targeted 'patch' now, or read ONLY ONE narrow <=32-line slice of a single file."
)


def _trailing_context_recovery_count(steps: Sequence[Any], stop_at: Any = None) -> int:
    streak = 0
    for step in reversed(steps):
        if step is stop_at or getattr(step.action, "action_type", None) != "read_file":
            break
        events = getattr(step.observation, "read_events", ()) or ()
        if any(ev.get("kind") == "context_recovery" for ev in events):
            streak += 1
        else:
            break
    return streak


def _post_failure_convergence_hint(steps: Sequence[Any], failure: Any, max_turns: int | None) -> str:
    trailing_reads = 0
    for step in reversed(steps):
        if step is failure or getattr(step.action, "action_type", None) != "read_file":
            break
        trailing_reads += 1
    remaining_turns = (max_turns - len(steps)) if max_turns is not None else None
    if remaining_turns is not None and remaining_turns <= 1:
        return (" Do not spend the final turn re-reading files: apply your targeted 'patch' now "
                "or report remaining failures honestly with 'finish'.")
    recovery_streak = _trailing_context_recovery_count(steps, stop_at=failure)
    aba_hint = _ABA_RECOVERY_LOOP_WARNING if recovery_streak >= 2 else ""
    if trailing_reads >= 2 and remaining_turns is not None and remaining_turns <= 3:
        return (f" You have spent {trailing_reads} consecutive turns reading without patching, "
                f"and only {remaining_turns} turns remain. Stop re-reading files already in view: "
                f"apply a targeted 'patch' now and reserve at least 1 turn to re-run verification.{aba_hint}")
    if trailing_reads >= 2:
        return (f" You have spent {trailing_reads} consecutive turns reading since the failure without patching. "
                f"Stop re-reading files already in view and apply a targeted 'patch' next.{aba_hint}")
    if remaining_turns is not None and remaining_turns <= 3:
        return (f" Only {remaining_turns} turns remain: apply a targeted 'patch' immediately "
                "and reserve at least 1 turn to re-run verification.")
    return ""

def _post_edit_command_directive(latest_cmd: Any, unavailable_runners: frozenset[str] | set[str]) -> str | None:
    if latest_cmd.observation.exit_code == 0 and not _command_reports_missing_test(latest_cmd.observation):
        if is_masked_failing_pipeline_observation(latest_cmd):
            return (
                "Status Directive: The latest piped shell command exited 0, but its output contains failure or "
                "traceback markers masked by the pipe. Do not treat this as passing verification; re-run the "
                "command directly without shell pipes (or with 'set -o pipefail') to observe the true exit code."
            )
        if _is_inspection_command(latest_cmd.action.command):
            runner_ex = (
                "an explicitly selected available runner or permitted reproduction command"
                if "pytest" in unavailable_runners
                else "pytest, python -c"
            )
            return (
                "Status Directive: Inspection command completed (exit code 0). "
                "If you need to make further adjustments, apply them with 'patch' or 'write_file'. "
                "Once changes are complete, run a verification test or reproduction command "
                f"(e.g. {runner_ex}) to verify your fix before submitting 'finish'."
            )
        return (
            "Status Directive: Your latest command succeeded (exit code 0) after your changes. "
            "Confirm the declared acceptance checks passed on the current source version before submitting 'finish'. "
            "A successful command alone does not establish complete acceptance."
        )
    if is_unavailable_pytest_observation(latest_cmd):
        return (
            "Status Directive: The requested pytest runner is unavailable. No tests were verified. "
            "Keep the original diagnostic and explicitly choose an available validation method "
            "for the intended scope; a different runner is not automatically equivalent."
        )
    if latest_cmd.observation.exit_code is not None and latest_cmd.observation.exit_code != 0:
        return (
            f"Status Directive: Your latest command exited with code {latest_cmd.observation.exit_code}. "
            "Inspect the failure output, adjust the implementation with 'patch' for targeted fixes. "
            "Do not rewrite the entire file with 'write_file' if only a small targeted fix is needed. "
            "Then run verification tests to confirm your fix."
        )
    return None


def _status_directive_post_edit(
    steps: Sequence[Any],
    *,
    max_turns: int | None,
    last_mod_idx: int,
    command_modified_files: list[str] | None,
    sandbox_denied: bool,
    pending_targets: Sequence[str],
    unavailable_runners: frozenset[str] | set[str],
    verification_current: bool = False,
    target_declared: bool = True,
    finish_runs_verifiers: bool = False,
    execution_scope: Any = "full_terminal",
    broad_read_eviction_risk: bool = True,
    milestone_intermediate: bool = False,
) -> str:
    """Compute Status Directive after implementation edits have landed."""
    if milestone_intermediate:
        return (
            "Status Directive: Intermediate milestone edits are in place. Submit 'finish' now to hand off "
            "cleanly to the next milestone (full verification runs on the final milestone)."
        )
    steps_after = steps[last_mod_idx + 1 :] if last_mod_idx >= 0 else []
    final_turn = max_turns is not None and len(steps) + 1 >= max_turns
    final_note = f"CRITICAL FINAL TURN (Turn {len(steps) + 1} of {max_turns}). " if final_turn else ""
    if verification_current:
        return _verified_finish_directive(steps, max_turns)
    # A failed operation may itself be the last physical mutation. Include that
    # boundary when checking failures rather than losing it in steps_after.
    failure = _post_edit_operation_failure(steps[max(0, last_mod_idx):])
    if failure is not None:
        obs = failure.observation
        if failure.action.action_type == "command" and obs.exit_code not in (None, 0):
            latest_cmd = next((s for s in reversed(steps_after) if s.action.action_type == "command"), None)
            if latest_cmd is None or latest_cmd is failure:
                detail = f"Your latest command exited with code {obs.exit_code}. "
            else:
                detail = f"An earlier post-edit command (Turn {failure.turn_index}) exited with code {obs.exit_code}. "
        else:
            detail = "The latest operation failed; its result does not establish acceptance. "
        convergence_hint = _post_failure_convergence_hint(steps, failure, max_turns)
        # A repair/closure directive owns the next action. Read-first advice is
        # useful during inspection but contradicts an immediate patch/finish.
        broad_hint = "" if (convergence_hint or not broad_read_eviction_risk) else _broad_read_eviction_hint(steps)
        return (
            f"Status Directive: {final_note}{detail}Latest verification command failed or an operation remains unresolved. "
            "Inspect the failure output, adjust the implementation with 'patch' for targeted fixes. "
            "Then run verification tests on the current source version before finishing. "
            f"If the remaining budget cannot cover this, report the task as incomplete.{convergence_hint}{broad_hint}"
        )
    target_note = (
        f" Remaining pending contract targets: [{', '.join(pending_targets[:3])}]."
        if pending_targets
        else ""
    )

    eff_sandbox_denied = sandbox_denied or any(
        s.action.action_type == "command"
        and (s.observation.reason == "sandbox_required" or s.observation.stderr.strip().startswith("sandbox_required"))
        for s in steps
    )
    cmds_after = [s for s in steps_after if s.action.action_type == "command"]
    denied_after = [
        s
        for s in cmds_after
        if s.observation.reason == "sandbox_required" or s.observation.stderr.strip().startswith("sandbox_required")
    ]
    if (denied_after and len(denied_after) == len(cmds_after)) or (eff_sandbox_denied and not cmds_after):
        changed = _last_applied_write_from_steps(steps)
        target = changed.action.path if changed is not None else "the implementation file"
        mod_set = {path for s in effective_history_fields(steps) for path in effective_mutation_paths(s)}
        if command_modified_files:
            mod_set.update(strip_relative_prefix(p) for p in command_modified_files if p)
        inspected_unmod = sorted({
            strip_relative_prefix(path)
            for s in steps
            if s.action.action_type == "read_file" and s.observation.status == "ok"
            for path in _observed_read_paths(s)
            if not is_any_test_path(path) and strip_relative_prefix(path) not in mod_set
        })
        scope_note = ""
        if inspected_unmod:
            scope_note = (
                f" (modified so far: [{', '.join(sorted(mod_set))}]; "
                f"inspected but unmodified: [{', '.join(inspected_unmod[:6])}]; "
                "patch any remaining buggy modules before finishing)"
            )
        return (
            f"Status Directive: Your change to '{target}' has landed.{scope_note} Automated verification is "
            "impossible on this host (no sandbox), so no test result is available - that is an "
            "environment limit, not a failure of your patch. Do not retry 'command' and do not re-read "
            f"files you already patched cleanly.{target_note} Once all remaining targets are fixed, submit 'finish' now; "
            "the run will be recorded as completed but unverified."
        )

    if final_turn:
        if not target_declared:
            return (
                f"Status Directive: {final_note}No acceptance target was declared. "
                "Report the checks actually run and remaining limitations; any 'finish' remains unverified. "
                "Do not claim complete acceptance from a successful local command."
            )
        if finish_runs_verifiers:
            return (f"Status Directive: {final_note}Submit 'finish' to execute all declared acceptance verifiers "
                    "on the current revision. Any failure keeps the task incomplete.")
        return (
            f"Status Directive: {final_note}Current-version acceptance has not been established. "
            "Run the required verification if the remaining budget allows it. "
            "Otherwise report the task as incomplete; the turn budget does not establish acceptance."
        )

    if finish_runs_verifiers:
        return ("Status Directive: Submit 'finish' to execute all declared acceptance verifiers on the current revision. "
                "If a verifier fails, inspect its feedback and repair within the remaining budget.")
    if cmds_after:
        latest_cmd = cmds_after[-1]
        if (cmd_dir := _post_edit_command_directive(latest_cmd, unavailable_runners)) is not None:
            return cmd_dir
    verify_phrase = (
        "with an explicitly selected available runner or permitted reproduction command"
        if "pytest" in unavailable_runners
        else "with 'command'"
    )
    late_note = ""
    if max_turns is not None and 2 <= max_turns - len(steps) <= 3:
        late_note = f" Only {max_turns - len(steps)} turns remain; run verification now."
    return (
        "Status Directive: You have already applied a code change. "
        f"Avoid redundant re-reading of the same file.{target_note} "
        f"Proceed to run verification tests {verify_phrase} on the current source version before finishing.{late_note}"
    )

def _post_edit_operation_failures(steps: Sequence[Any]) -> list[Any]:
    """Resolve only matching current-revision failures; mutation starts a new revision."""
    from onecode.kernel.verification_failure import (
        step_verification_run, success_resolves_failure, successful_restoration_boundary, valid_complete_run,
    )

    successful_commands: list[Any] = []
    unresolved: list[Any] = []
    for step, fields in reversed(list(zip(steps, effective_history_fields(steps)))):
        if step.action.action_type not in {"command", "patch", "write_file"}:
            continue
        obs = step.observation
        logical = tuple(getattr(obs, "logical_command", ()) or step.action.command)
        unknown_execution = obs.reason == "command_execution_error" and getattr(obs, "command_attempted", False)
        if step.action.action_type == "command" and _is_inspection_command(step.action.command) and not unknown_execution:
            if obs.status == "ok" and obs.exit_code == 0:
                successful_commands.append(step)
            continue
        unavailable = (is_preflight_denial_observation(step)
                       or obs.reason in {"sandbox_required", "tool_not_found"}
                       or (obs.reason == "command_execution_error" and not getattr(obs, "command_attempted", False))
                       or obs.stderr.strip().startswith("sandbox_required")
                       or (obs.exit_code in {4, 5} and _test_command_runner(logical) is not None))
        if (unavailable or is_unavailable_pytest_observation(step)) and not observed_mutation_paths(fields):
            continue
        if successful_restoration_boundary(step):
            break  # Regression alerts separately require the restored selection to be re-executed.
        if is_substantive_execution_failure(step):
            if step.action.action_type == "command" and any(success_resolves_failure(step, later) for later in successful_commands):
                continue
            if (
                step.action.action_type == "command"
                and not observed_mutation_paths(fields)
                and _is_clearable_inline_python_probe_error(step, logical, successful_commands)
            ):
                continue
            unresolved.append(step)
            if effective_mutation_paths(fields):
                break
            continue
        if effective_mutation_paths(fields):
            break
        if step.action.action_type == "command" and obs.status == "ok" and obs.exit_code == 0:
            if is_masked_failing_pipeline_observation(step):
                continue
            evidence = getattr(step, 'evidence', None) or {}
            run = step_verification_run(step)
            if 'verification_run' in evidence:
                if run is None or not valid_complete_run(run) or run.passed_ids != frozenset(run.collected_ids):
                    continue
            elif _test_command_runner(logical) is not None:
                counts = _parse_test_assertion_counts(logical, obs.stdout, obs.stderr, obs.exit_code)
                if not counts or counts[1] <= 0 or counts[0] != counts[1]:
                    continue
            successful_commands.append(step)
    return unresolved

def _post_edit_operation_failure(steps: Sequence[Any]) -> Any | None:
    """Preserve the acceptance gate's latest unresolved failure selection."""
    unresolved = _post_edit_operation_failures(steps)
    return unresolved[0] if unresolved else None

def _status_current_verification(session: Any) -> bool:
    """Project current verification facts; this helper never grants completion."""
    return session.goal_acceptance_passed()

def _collection_advice_reviewed(steps: Sequence[Any], index: int, action: Any,
                               delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None = None) -> bool:
    """A semantic hint expires after relevant review; it never requires syntax edits."""
    names = set(re.findall(r"\b(?:def|class)\s+(\w+)", action.search_block + "\n" + action.replace_block))
    module = Path(action.path).stem
    for step in steps[index + 1:]:
        obs = step.observation
        if obs.status != "ok":
            continue
        if step.action.action_type == "read_file" and action.path not in _observed_read_paths(step):
            # A bounded consumer excerpt is sufficient to discharge advice, not acceptance.
            sections = dict(_split_batch_read_sections(obs.output or ""))
            visible = []
            for event in obs.read_events:
                path, version = event.get('path', ''), event.get('content_sha256', '')
                lines = set(event.get('delivered_lines', ())) if event.get('delivered') else set()
                lines.update((delivered_lines_by_version or {}).get((path, version), ()))
                for line in sections.get(path, '').splitlines():
                    match = _NUMBERED_LINE_RE.match(line)
                    if match and int(match.group(1)) in lines:
                        visible.append(line[match.end():])
            text = '\n'.join(visible)
            if any(re.search(r"\b" + re.escape(name) + r"\b", text) for name in names | {module}):
                return True
        if step.action.action_type == "command" and obs.exit_code == 0 and obs.command_attempted:
            logical = obs.logical_command or step.action.command
            counts = _parse_test_assertion_counts(logical, obs.stdout, obs.stderr, obs.exit_code)
            mentions_affected = any(re.search(r"\b" + re.escape(name) + r"\b", ' '.join(logical))
                                    for name in names | {module})
            if mentions_affected and counts is not None and counts[1] > 0 and counts[0] == counts[1]:
                return True
    return False

def _pre_edit_urgency_note(reads_without_edit: int, step_count: int, max_turns: int | None) -> str:
    note = " Fix one file/failure at a time rather than holding all files in view at once."
    if reads_without_edit >= 6:
        note += " Continuing to read without patching risks hitting exploration_budget_exhausted."
    if max_turns is not None:
        rem = max_turns - step_count
        if rem <= 1:
            note += " CRITICAL FINAL TURN: do not re-read; apply a targeted 'patch' now or submit 'finish' honestly."
        elif rem <= 3:
            note += f" Only {rem} turns remain: apply a targeted 'patch' now and reserve at least 1 turn to verify."
        else:
            note += f" ({rem} turns remaining; patch first, then verify.)"
    return note

def _status_directive_pre_edit(
    steps: Sequence[Any],
    workspace: Path | None,
    *,
    pending_targets: Sequence[str],
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None = None,
    max_turns: int | None = None,
    broad_read_eviction_risk: bool = True,
) -> str:
    """Advise from delivered reads since mutation, independently of exploration gates."""
    def delivered_read(s: Any) -> bool:
        if (s.action.action_type != "read_file" and not getattr(s.observation, "read_events", ())) or s.observation.status != "ok":
            return False
        events = getattr(s.observation, "read_events", ()) or ()
        if not events:
            return True  # Legacy observations have no read provenance.
        return any(
            event.get("delivered")
            and event.get("kind") in {
                "initial", "pagination", "changed_version", "context_recovery", "repair_recovery", "same_version_repeat",
            }
            and ("delivered_lines" not in event or bool(event["delivered_lines"]))
            for event in events
        )

    since_mutation: list[Any] = []
    for step in reversed(steps):
        measured = getattr(step.observation, "changed_paths", None)
        physical_change = bool(measured) if measured is not None else bool(effective_mutation_paths(step))
        if physical_change:
            break
        since_mutation.append(step)
    reads_without_edit = sum(1 for step in since_mutation if delivered_read(step))
    inspect_count = reads_without_edit + sum(
        1 for step in since_mutation
        if step.action.action_type == "command"
        and step.observation.status in {"ok", "error"}
        and bool(getattr(step.observation, "executed_command", ()))
    )
    if inspect_count < 2:
        return ""
    has_contract = _has_verified_test_contract(steps, delivered_lines_by_version=delivered_lines_by_version)
    if workspace is not None and not has_contract:
        _, test_files = _collect_workspace_manifest_paths(workspace, impl_limit=1, test_limit=6)
        if test_files:
            return (
                "Status Directive: Before editing implementation code, read the workspace test contract ("
                + ", ".join(test_files[:2])
                + ") with 'read_file' to obtain the relevant assertions, or run the tests for usable results. "
                "A requested path or an import/header alone does not establish the relevant constraints. "
                "If runner output cannot confirm them, inspect only the missing relevant test lines; "
                "this advisory does not change tool permissions."
            )
    target_note = (
        f" Next target file(s) to patch per test contracts: [{', '.join(pending_targets[:3])}]."
        if pending_targets
        else ""
    )
    aba_hint = _ABA_RECOVERY_LOOP_WARNING if (reads_without_edit >= 2 and _trailing_context_recovery_count(steps) >= 2) else ""
    if reads_without_edit >= 3:
        focus_target = pending_targets[0] if pending_targets else ""
        focus_note = (
            f" Lock onto single target '{focus_target}' now: patch its current implementation lines directly and run targeted verification."
            if focus_target
            else " Lock onto a single implementation target now: patch its current implementation lines and run targeted verification."
        )
        evidence_note = (
            "Test-contract evidence is available; check any remaining relevant constraints."
            if has_contract
            else "Usable test-contract evidence is not established; use the task requirements and verify explicitly."
        )
        urgency = _pre_edit_urgency_note(reads_without_edit, len(steps), max_turns)
        return (
            f"Status Directive: ACTION REQUIRED — {reads_without_edit} successful read/recovery turns "
            f"since the last source mutation. {evidence_note}"
            f"{focus_note} Stop scanning unrelated files.{urgency}{aba_hint}{target_note}"
        )
    broad_hint = _broad_read_eviction_hint(steps) if broad_read_eviction_risk else ""
    return (
        "Status Directive: "
        + ("Test-contract evidence is available. " if has_contract else "Initial inspection is underway. ")
        + "Check any remaining relevant constraints and current implementation lines, then apply a targeted 'patch'. "
        + f"Avoid redundant inspection.{aba_hint}{broad_hint}{target_note}"
    )

def _completion_horizon_facts(
    steps: Sequence[Any], *, unavailable_runners: frozenset[str] | set[str],
    restoration_view: RestorationView | None,
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None,
) -> str:
    """Preserve diagnostic authority while selecting a shorter feasible action chain."""
    facts: list[str] = []
    boundary = -1
    if restoration_view is not None:
        for row in restoration_view.rows[:2]:
            facts.append(row.context() if row.restored else 'Restoration/current-revision relation is not established.')
        if restoration_view.rows:
            facts.append(f'{len(restoration_view.rows)} open regression identities remain in the regression block. '
                         'Reverification requires the same selection, cwd and environment; '
                         'all case IDs and reasons remain authoritative there. Restoration is not acceptance.')
        if restoration_view.restored_rows:
            boundary = max(row.restoration_index for row in restoration_view.restored_rows)
        if restoration_view.current_declared_failures:
            facts.append(f'Current declared verification failed for {len(restoration_view.current_declared_failures)} '
                         'verifier(s); retain their diagnostics and identities in the verification evidence.')
    failures = _post_edit_operation_failures(steps[boundary + 1:])
    for failure in failures[:1]:
        obs = failure.observation
        if failure.action.action_type == 'command' and obs.exit_code is not None:
            latest_command = next((s for s in reversed(steps) if s.action.action_type == 'command'), None)
            detail = (f'Your latest command exited with code {obs.exit_code}. ' if latest_command is failure else
                      f'An earlier post-edit command (Turn {failure.turn_index}) exited with code {obs.exit_code}. ')
            facts.append(detail + 'Its failure or incomplete evidence remains unresolved.')
        else:
            facts.append(f'Operation at Turn {failure.turn_index} remains unresolved: '
                         f'{failure.action.action_type}, reason={obs.reason or obs.status}.')
    if failures:
        facts.append(f'{len(failures)} unresolved operation(s); their bound diagnostics and verification identities '
                     'remain in the obligations/history blocks.')
        trailing_reads = 0
        for step in reversed(steps):
            if step is failures[0] or step.action.action_type != 'read_file':
                break
            trailing_reads += 1
        if trailing_reads >= 2:
            facts.append(f'{trailing_reads} consecutive turns reading have followed the unresolved failure without repair.')
    if unavailable_runners:
        facts.append('Unavailable runner(s): ' + ', '.join(sorted(unavailable_runners))
                     + '. Do not retry unavailable runners; a different check is not automatically equivalent.')
    if steps and steps[-1].action.action_type == 'command':
        last = steps[-1]
        logical = tuple(last.observation.logical_command or last.action.command)
        runner = _test_command_runner(logical)
        output = f'{last.observation.stdout}\n{last.observation.stderr}'.lower()
        if is_unavailable_pytest_observation(last):
            facts.append('The requested pytest runner is unavailable. No tests were verified.')
        elif runner is not None and ('no tests ran' in output
                or (runner in {'pytest', 'py.test'} and last.observation.exit_code == 5)
                or (runner == 'unittest' and 'ran 0 tests' in output)):
            facts.append('The latest test command produced no usable test results (zero collection); '
                         'this is not evidence of an implementation defect.')
        elif runner in {'pytest', 'py.test'} and last.observation.exit_code == 4:
            facts.append('The pytest invocation failed with exit code 4 before usable verification; '
                         'the invocation diagnostic does not establish a code defect.')
    if steps and steps[-1].observation.status in {'blocked', 'halted'}:
        facts.append(f'The latest action was {steps[-1].observation.status}: '
                     f'{steps[-1].observation.reason or "permission or execution restriction"}. '
                     'Existing scope, approval and action permissions remain binding; this advice grants no permission.')
    if not _has_verified_test_contract(steps, delivered_lines_by_version=delivered_lines_by_version):
        facts.append('Usable test-contract evidence is not established; do not guess a repair.')
    return ' '.join(facts)

def _completion_horizon_directive(
    steps: Sequence[Any], *, max_turns: int | None, verification_current: bool,
    target_declared: bool, finish_runs_verifiers: bool, execution_scope: Any,
    sandbox_denied: bool, unavailable_runners: frozenset[str] | set[str],
    current_modified_paths: Sequence[str] | None,
    restoration_view: RestorationView | None,
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None,
) -> str | None:
    """Advice only: command verification needs a later explicit finish action."""
    if max_turns is None or max_turns - len(steps) > 3:
        return None
    remaining = max_turns - len(steps)
    prefix = ('Status Directive: ' + (f'CRITICAL FINAL TURN (Turn {len(steps) + 1} of {max_turns}). '
              if remaining <= 1 else f'Only {remaining} turns remain. '))
    if getattr(execution_scope, 'value', execution_scope) == 'read_only':
        if remaining > 1:
            return None
        return (prefix + "Submit 'finish' with findings and remaining uncertainty. "
                'Do not modify files or run execution commands. Finishing does not certify unexecuted checks.')
    if verification_current:
        return _verified_finish_directive(steps, max_turns)
    facts = _completion_horizon_facts(steps, unavailable_runners=unavailable_runners,
        restoration_view=restoration_view, delivered_lines_by_version=delivered_lines_by_version)
    current_paths = None if current_modified_paths is None else set(current_modified_paths)
    last_mutation = max((i for i, fields in enumerate(effective_history_fields(steps))
        if observed_mutation_paths(fields) and (current_paths is None
            or current_paths.intersection(observed_mutation_paths(fields)))), default=-1)
    commands_after = [s for s in steps[last_mutation + 1:] if s.action.action_type == 'command']
    denied = lambda s: (s.observation.reason == 'sandbox_required'
                        or s.observation.stderr.strip().startswith('sandbox_required'))
    no_sandbox = (bool(commands_after) and all(denied(s) for s in commands_after)) or (
        not commands_after and (sandbox_denied or any(denied(s) for s in steps if s.action.action_type == 'command')))
    restored = bool(restoration_view and restoration_view.restored_rows)
    restoration_boundary = max((row.restoration_index for row in restoration_view.restored_rows), default=-1) if restoration_view else -1
    restoration_first = restored and not (restoration_view and restoration_view.current_declared_failures) and not (
        _post_edit_operation_failures(steps[restoration_boundary + 1:]))
    if no_sandbox:
        facts += ' Automated verification is unavailable on this host (no sandbox); do not retry commands. '
    if not target_declared:
        facts += (" No acceptance target was declared; any 'finish' remains unverified. "
                  'Successful local checks do not establish complete acceptance. ')
    if remaining <= 1:
        closure = ('There is no subsequent model turn to consume another read or verification result. '
                   'Do not spend the final turn re-reading files or starting a repair/verify sequence. ')
        if finish_runs_verifiers and not no_sandbox:
            closure += ("Submit 'finish' to execute all declared acceptance verifiers on the current revision; "
                        'any failure keeps the task incomplete. Report actual evidence, including unresolved obligations.')
        else:
            closure += ("Submit 'finish' with an honest incomplete/unverified report and remaining failures. "
                        'This is an explicit closeout attempt, not acceptance; existing finish checks may reject it.')
    elif no_sandbox:
        closure = ("Submit 'finish' with actual evidence and incomplete/unverified limitations; "
                   'do not claim success or invent an acceptance check to consume the remaining budget.')
    elif restoration_first:
        closure = (("Submit 'finish' to execute all declared acceptance verifiers" if finish_runs_verifiers
                    else "Run verification with 'command', then submit 'finish' after consuming its result")
                   + ' before making further repairs. Reverify the original identity with the same selection, cwd '
                     'and environment; restoration does not establish acceptance. '
                     'If this cannot fit, report incomplete work and preserve the open obligations.')
    elif not target_declared:
        repair = ("If a targeted repair is supported by the user requirements and available source, apply one 'patch' "
                  'and reserve two actions: ' if remaining == 3 else 'Reserve the remaining two actions: ')
        closure = (repair + "a permitted limited behavioral check, then submit 'finish' with the actual evidence "
                   'and unverified acceptance limitations. Do not invent an official acceptance target or guess '
                   'missing requirements. If the sequence cannot fit, report incomplete work.')
    elif finish_runs_verifiers:
        closure = ("If a targeted repair is already supported by available evidence, apply one 'patch', "
                   "then submit 'finish' to execute all declared acceptance verifiers. Otherwise submit 'finish' "
                   'on the current revision with actual limitations. Any failure keeps the task incomplete.')
    else:
        repair = ("If a targeted repair is already supported by available evidence, apply one 'patch' now and "
                  'reserve two actions: ' if remaining == 3 else 'The remaining two actions are: ')
        closure = (repair + "verification with 'command' on the current revision, then submit 'finish' "
                   'after consuming its result. If repair or missing evidence cannot fit this sequence, '
                   "submit 'finish' reporting incomplete work; do not assume acceptance. "
                   'Use the declared available verification and preserve original selection/identity requirements.')
    return (prefix + facts + ' ' + closure
            + ' Avoid redundant re-reading. The remaining budget and all action permissions are unchanged.')

def _status_directive(
    steps: Sequence[Any],
    workspace: Path | None = None,
    max_turns: int | None = None,
    *,
    command_modified_files: list[str] | None = None,
    last_command_mod_turn: int | None = None,
    initial_git_status: frozenset[str] | None = None,
    sandbox_denied: bool = False,
    pending_targets: Sequence[str] = (),
    unavailable_runners: frozenset[str] | set[str] = frozenset(),
    current_modified_paths: Sequence[str] | None = None,
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None = None,
    verification_current: bool = False,
    target_declared: bool = True,
    finish_runs_verifiers: bool = False,
    execution_scope: Any = "full_terminal",
    restoration_view: RestorationView | None = None,
    broad_read_eviction_risk: bool = True,
    milestone_intermediate: bool = False,
) -> str:
    horizon = _completion_horizon_directive(steps, max_turns=max_turns,
        verification_current=verification_current, target_declared=target_declared,
        finish_runs_verifiers=finish_runs_verifiers, execution_scope=execution_scope,
        sandbox_denied=sandbox_denied, unavailable_runners=unavailable_runners,
        current_modified_paths=current_modified_paths,
        restoration_view=restoration_view, delivered_lines_by_version=delivered_lines_by_version)
    if milestone_intermediate and current_modified_paths:
        return (
            "Status Directive: Intermediate milestone edits are in place. Submit 'finish' now to hand off "
            "cleanly to the next milestone (full verification runs on the final milestone)."
        )
    if horizon is not None:
        return horizon
    if getattr(execution_scope, "value", execution_scope) == "read_only":
        return ("Status Directive: Continue read-only inspection of relevant evidence, or submit 'finish' "
                "with findings and remaining uncertainty. Do not modify files or run execution commands.")
    if verification_current:
        return _verified_finish_directive(steps, max_turns)
    pending_membership = False
    applied_patch = False
    last_mod_idx = -1
    current_paths = None if current_modified_paths is None else set(current_modified_paths)
    for i, (step, fields) in enumerate(zip(steps, effective_history_fields(steps))):
        action = step.action
        physical_paths = set(observed_mutation_paths(fields))
        if not physical_paths or (current_paths is not None and not physical_paths.intersection(current_paths)):
            continue
        applied_patch = True
        last_mod_idx = i
        if effective_mutation_paths(fields) and _patch_widens_return_to_collection(action):
            pending_membership = not _collection_advice_reviewed(steps, i, action, delivered_lines_by_version)
        elif effective_mutation_paths(fields):
            pending_membership = False  # A later revision expires this old, advisory-only observation.
    if not applied_patch and workspace is not None:
        has_modifications = bool(current_paths) if current_paths is not None else bool(
            command_modified_files or _session_has_modifications(workspace, steps, initial_git_status)
        )
        if has_modifications:
            applied_patch = True
            for i, step in enumerate(steps):
                if last_command_mod_turn is not None and step.turn_index == last_command_mod_turn:
                    last_mod_idx = max(last_mod_idx, i)
                elif last_command_mod_turn is None and step.action.action_type == "command" and step.observation.status == "ok":
                    last_mod_idx = max(last_mod_idx, i)
    latest = steps[-1] if steps else None
    if latest is not None and latest.action.action_type == "command" and not observed_mutation_paths(latest):
        logical = tuple(getattr(latest.observation, "logical_command", ()) or latest.action.command)
        runner = _test_command_runner(logical)
        output = f"{latest.observation.stdout}\n{latest.observation.stderr}".lower()
        if is_unavailable_pytest_observation(latest):
            return (
                "Status Directive: The requested pytest runner is unavailable. No tests were verified. "
                "Keep the original diagnostic and explicitly choose an available validation method "
                "for the intended scope; a different runner is not automatically equivalent. "
                "Within current tool permissions, derive a minimal executable behavioral assertion "
                "from the public task requirements using an available tool; exercise the affected "
                "behavior against an explicit expected result. An import-only check is not behavioral "
                "validation. For each expected result, cite a short exact excerpt and its source "
                "from the public requirements or contract, and state the applicable boundary; "
                "do not invent a quote or treat a citation alone as proof. If the contract is unclear, "
                "report the uncertainty rather than enforce a guessed expectation. "
                "If a check fails, compare its expected result, setup and actual result with that "
                "contract before editing. Briefly identify whether the expectation, check setup, "
                "implementation, or an unresolved issue explains the failure. Change only the side "
                "supported by that evidence, then rerun the same contract check; change an expected "
                "result in your own unprotected check only when the public contract contradicts "
                "that expectation. "
                "Report the actual result and limited coverage. Do not change protected tests, "
                "force code to fit an unsupported expectation, or treat a self-authored check "
                "as the official acceptance test."
            )
        zero_collection = (
            "no tests ran" in output
            or (runner in {"pytest", "py.test"} and latest.observation.exit_code == 5)
            or (runner == "unittest" and "ran 0 tests" in output)
        )
        if runner is not None and zero_collection:
            return (
                "Status Directive: That test command produced no usable test results (zero collection). "
                "Check the requested test selection and available validation methods. "
                "This does not establish implementation correctness or a specific code defect; "
                "choose an explicit check within the current tool permissions."
            )
        if runner in {"pytest", "py.test"} and latest.observation.exit_code == 4:
            return (
                "Status Directive: The pytest invocation failed with exit code 4 before usable verification. "
                "Inspect the original diagnostic and correct the arguments or test selection as indicated; "
                "this result does not establish a code defect."
            )
    if restoration_view is not None and restoration_view.restored_rows and not sandbox_denied:
        boundary = max(row.restoration_index for row in restoration_view.restored_rows)
        # This boundary only scopes advice. Historical obligations and acceptance
        # still use their unchanged authority, including failures before a finish restore.
        if not _post_edit_operation_failures(steps[boundary + 1:]):
            return restoration_directive(restoration_view, steps=steps, max_turns=max_turns,
                                         finish_runs_verifiers=finish_runs_verifiers)
    if pending_membership and not verification_current and (max_turns is None or len(steps) < max_turns - 1) and _post_edit_operation_failure(steps) is None:
        return (
            "Status Directive: The applied patch changes a return expression to collection syntax. "
            "Check affected consumers against their required return contract before verification. "
            "Collection equality and element membership are not interchangeable; preserve the intended semantics."
        )
    if applied_patch:
        return _status_directive_post_edit(
            steps,
            max_turns=max_turns,
            last_mod_idx=last_mod_idx,
            command_modified_files=sorted(current_paths) if current_paths is not None else command_modified_files,
            sandbox_denied=sandbox_denied,
            pending_targets=pending_targets,
            unavailable_runners=unavailable_runners,
            verification_current=verification_current,
            target_declared=target_declared,
            finish_runs_verifiers=finish_runs_verifiers,
            broad_read_eviction_risk=broad_read_eviction_risk,
            milestone_intermediate=milestone_intermediate,
        )
    return _status_directive_pre_edit(
        steps, workspace, pending_targets=pending_targets,
        delivered_lines_by_version=delivered_lines_by_version,
        max_turns=max_turns,
        broad_read_eviction_risk=broad_read_eviction_risk,
    )

def _last_applied_write(session: Any) -> Any | None:
    """The most recent write that actually landed."""
    return _last_applied_write_from_steps(session.steps)

def _modified_paths_set(session: Any) -> set[str]:
    if hasattr(session, "_mutation_baselines"):
        return {strip_relative_prefix(p) for p in session._evidence_state.get("modified", set()) if p}
    return (
        {strip_relative_prefix(p) for p in session._evidence_state.get("modified", set()) if p}
        | {strip_relative_prefix(p) for p in session.command_modified_files if p}
        | {path for step in effective_history_fields(session.steps) for path in effective_mutation_paths(step)}
    )

_PYTEST_PASSED_RE = re.compile(r"\b(\d+)\s+passed\b")

_PYTEST_FAILED_RE = re.compile(r"\b(\d+)\s+(?:failed|errors?)\b")

_UNITTEST_BAD_RE = re.compile(r"\b(?:failures|errors)=(\d+)")

_PYTEST_COUNTS_RE = re.compile(r"\b(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b")

_UNITTEST_RAN_RE = re.compile(r"^\s*Ran\s+(\d+)\s+tests?\b", re.MULTILINE)

_UNITTEST_SUMMARY_RE = re.compile(r"^\s*(OK|FAILED)(?:\s*\(([^\n]*)\))?\s*$", re.MULTILINE)

_UNITTEST_NONPASS_RE = re.compile(r"(?:failures|errors|skipped|expected failures|unexpected successes)=(\d+)")

_TEST_RUNNER_TOKENS = frozenset({"pytest", "py.test", "unittest", "nosetests", "jest", "vitest"})

_DIM_ADVISORY_NAMES = (
    "AST syntax validity (q0)",
    "test assertions (q1)",
    "patch locality (q2)",
    "turn budget headroom (q3)",
    "sandbox boundary (q4)",
    "goal completion (q5)",
)

def _test_command_runner(command: tuple[str, ...]) -> str | None:
    """Recognize runner argv positions, never words embedded in script strings."""
    if not command:
        return None
    head = Path(command[0]).name.lower()
    if head in _TEST_RUNNER_TOKENS:
        return head
    if head in {"go", "cargo", "npm"} and command[1:2] == ("test",):
        return head
    if head == "node" and command[1:2] == ("--test",):
        return "node"
    if not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", head):
        return None
    args = list(command[1:])
    while args and args[0] in {"-B", "-I", "-P", "-u"}:
        args.pop(0)
    if len(args) >= 2 and args[0] == "-m" and args[1] in _TEST_RUNNER_TOKENS:
        return args[1]
    return None

_CONSTANT_CALL_BUILTINS = frozenset({
    "bool", "int", "float", "str", "len", "list", "tuple", "set", "dict", "abs", "min", "max", "sum",
})

def _is_constant_ast_expr(expr: Any, *, bound_constants: frozenset[str] = frozenset()) -> bool:
    """Return True if expr is constructed solely from literals, bound constants, and pure operators."""
    import ast

    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.Name):
        return expr.id in bound_constants
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant_ast_expr(elt, bound_constants=bound_constants) for elt in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(
            k is not None
            and _is_constant_ast_expr(k, bound_constants=bound_constants)
            and _is_constant_ast_expr(v, bound_constants=bound_constants)
            for k, v in zip(expr.keys, expr.values, strict=True)
        )
    if isinstance(expr, ast.UnaryOp):
        return _is_constant_ast_expr(expr.operand, bound_constants=bound_constants)
    if isinstance(expr, ast.BinOp):
        return (
            _is_constant_ast_expr(expr.left, bound_constants=bound_constants)
            and _is_constant_ast_expr(expr.right, bound_constants=bound_constants)
        )
    if isinstance(expr, ast.BoolOp):
        return all(_is_constant_ast_expr(val, bound_constants=bound_constants) for val in expr.values)
    if isinstance(expr, ast.Compare):
        return (
            _is_constant_ast_expr(expr.left, bound_constants=bound_constants)
            and all(_is_constant_ast_expr(comp, bound_constants=bound_constants) for comp in expr.comparators)
        )
    if isinstance(expr, ast.IfExp):
        return (
            _is_constant_ast_expr(expr.test, bound_constants=bound_constants)
            and _is_constant_ast_expr(expr.body, bound_constants=bound_constants)
            and _is_constant_ast_expr(expr.orelse, bound_constants=bound_constants)
        )
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in _CONSTANT_CALL_BUILTINS:
        return (
            all(_is_constant_ast_expr(arg, bound_constants=bound_constants) for arg in expr.args)
            and all(kw.arg is not None and _is_constant_ast_expr(kw.value, bound_constants=bound_constants) for kw in expr.keywords)
        )
    return False

def _is_tautological_assert_node(node: Any, *, bound_constants: frozenset[str] = frozenset()) -> bool:
    """Return True when an ast.Assert checks only truthy constants, containers, reflexive names, or constant ops."""
    import ast

    test = node.test
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, (ast.Tuple, ast.List, ast.Set)):
        return len(test.elts) > 0
    if isinstance(test, ast.Dict):
        return len(test.keys) > 0
    if (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and len(test.ops) == 1
        and isinstance(test.ops[0], (ast.Eq, ast.Is, ast.LtE, ast.GtE))
        and isinstance(test.comparators[0], ast.Name)
        and test.left.id == test.comparators[0].id
    ):
        return True
    return _is_constant_ast_expr(test, bound_constants=bound_constants)

def _is_clearable_inline_python_probe_error(
    step: Any,
    logical: tuple[str, ...],
    successful_commands: Sequence[Any],
) -> bool:
    """Clear only narrow ad-hoc `python -c` probe self-errors after a real test run passes.

    Assertions, TypeErrors (which can indicate broken signatures), and exceptions
    raised inside workspace source modules remain blocking.
    """
    if not successful_commands:
        return False
    if _is_inline_python_syntax_error(step, logical):
        return True
    if not logical or not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?", Path(logical[0]).name.lower()):
        return False
    args = list(logical[1:])
    while args and args[0] in {"-B", "-I", "-P", "-u"}:
        args.pop(0)
    if len(args) < 2 or args[0] != "-c":
        return False
    guard_markers = (
        "ONECODE_PYTEST_COMPLETION",
        "ONECODE_UNITTEST_COMPLETE",
        "ONECODE_UNITTEST_EXTERNAL_SKIP",
        "ONECODE_UNITTEST_CASES",
    )
    if any(marker in arg for arg in args[1:] for marker in guard_markers):
        return False
    obs = step.observation
    if getattr(obs, "exit_code", None) != 1:
        return False
    has_passing_real_test = False
    for later in successful_commands:
        later_obs = later.observation
        later_cmd = tuple(getattr(later_obs, "logical_command", ()) or later.action.command)
        if _test_command_runner(later_cmd) is not None or _is_project_test_script_command(later_cmd):
            has_passing_real_test = True
            break
    if not has_passing_real_test:
        return False
    stderr = str(getattr(obs, "stderr", "") or "")
    if (
        "During handling of the above exception" in stderr
        or "The above exception was the direct cause" in stderr
        or re.search(r"(?m)^AssertionError(?::|\s|$)", stderr)
    ):
        return False
    file_refs = re.findall(r'File "([^"]+)"', stderr)
    if not file_refs:
        return False
    if (
        file_refs[0] == "<string>"
        and "django.core.exceptions.ImproperlyConfigured:" in stderr
        and "DJANGO_SETTINGS_MODULE" in stderr
    ):
        return True
    last_line = next((ln.strip() for ln in reversed(stderr.splitlines()) if ln.strip()), "")
    if file_refs[-1] == "<string>" and re.match(r"^(?:NameError|ModuleNotFoundError):", last_line):
        return True
    return False


def _is_inline_python_syntax_error(step: Any, logical: tuple[str, ...]) -> bool:
    """True only for unexecuted compile-time SyntaxError/IndentationError in `python -c`."""
    if not logical or not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?", Path(logical[0]).name.lower()):
        return False
    args = list(logical[1:])
    while args and args[0] in {"-B", "-I", "-P", "-u"}:
        args.pop(0)
    if len(args) < 2 or args[0] != "-c":
        return False
    obs = step.observation
    if getattr(obs, "exit_code", None) != 1:
        return False
    stderr = str(getattr(obs, "stderr", "") or "")
    if 'File "<string>", line ' not in stderr:
        return False
    if "Traceback (most recent call last):" in stderr:
        return False
    if not re.search(r"^(?:SyntaxError|IndentationError):", stderr, re.MULTILINE):
        return False
    file_refs = re.findall(r'File "([^"]+)"', stderr)
    return bool(file_refs) and all(ref == "<string>" for ref in file_refs)


_PROJECT_TEST_SCRIPTS = frozenset({"bin/test", "tests/runtests.py", "runtests.py"})
_PROJECT_TEST_MULTIWORD = (
    ("make", "test"),
    ("pnpm", "test"),
    ("yarn", "test"),
    ("bun", "test"),
    ("deno", "test"),
    ("rake", "test"),
    ("mvn", "test"),
    ("./gradlew", "test"),
    ("gradlew", "test"),
)


def _is_project_test_script_command(command: tuple[str, ...]) -> bool:
    """Recognize common repository test script entrypoints without shell parsing."""
    if not command:
        return False
    head = Path(command[0]).name.lower()
    raw_head = command[0].replace("\\", "/").lstrip("./").lower()
    if raw_head in _PROJECT_TEST_SCRIPTS:
        return True
    if head in {"ctest", "tox", "nox", "rspec"}:
        return True
    if head == "bundle" and tuple(str(x).lower() for x in command[1:3]) == ("exec", "rspec"):
        return True
    if len(command) >= 2 and (head, str(command[1]).lower()) in _PROJECT_TEST_MULTIWORD:
        return True
    if len(command) >= 2 and (raw_head, str(command[1]).lower()) in _PROJECT_TEST_MULTIWORD:
        return True
    if not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?", head):
        return False
    args = list(command[1:])
    while args and args[0] in {"-B", "-I", "-P", "-u"}:
        args.pop(0)
    if not args or args[0] == "-c":
        return False
    if args[0] == "-m" and len(args) >= 2:
        return args[1] in {"doctest", "tox", "nox"}
    script = args[0].replace("\\", "/").lstrip("./")
    if script in _PROJECT_TEST_SCRIPTS:
        return True
    if script in {"manage.py", "setup.py"} and len(args) >= 2 and args[1] == "test":
        return True
    parts = script.split("/")
    base = parts[-1].lower()
    return base.endswith(".py") and (base.startswith("test_") or "tests" in parts[:-1])


def _is_guarded_assertion_raise(tree: Any) -> bool:
    import ast

    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.Try, ast.For, ast.AsyncFor, ast.While)):
            for child in ast.walk(node):
                if isinstance(child, ast.Raise) and child.exc is not None:
                    exc = child.exc.func if isinstance(child.exc, ast.Call) else child.exc
                    if isinstance(exc, ast.Name) and exc.id == "AssertionError":
                        return True
    return False


def _has_inline_python_assert(command: tuple[str, ...]) -> bool:
    import ast

    if not command or not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", Path(command[0]).name.lower()):
        return False
    args = list(command[1:])
    while args and args[0] in {"-B", "-I", "-P", "-u"}:
        args.pop(0)
    if len(args) != 2 or args[0] != "-c":
        return False
    try:
        tree = ast.parse(args[1])
    except SyntaxError:
        return False
    bound_constants: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target_name = stmt.targets[0].id
            if _is_constant_ast_expr(stmt.value, bound_constants=frozenset(bound_constants)):
                bound_constants.add(target_name)
            else:
                bound_constants.discard(target_name)
    frozen_bounds = frozenset(bound_constants)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert) and not _is_tautological_assert_node(node, bound_constants=frozen_bounds):
            return True
    return _is_guarded_assertion_raise(tree)


def _is_test_command(command: tuple[str, ...]) -> bool:
    """Recognize a runner invocation, project test script, or inline Python assertion."""
    return (
        _test_command_runner(command) is not None
        or _has_inline_python_assert(command)
        or _is_project_test_script_command(command)
    )


def _parse_project_script_counts(stdout: str, stderr: str, exit_code: int) -> tuple[int, int] | None:
    text = f"{stdout}\n{stderr}"
    lowered = text.lower()
    if exit_code == 0 and re.search(
        r"(?:^\s*(?:FAIL:|ERROR:|FAILED\s*\(|Traceback \(most recent call last\):)|\b(?:ran 0 tests|0 passed|no tests ran|collected 0 items)\b)",
        text,
        re.MULTILINE | re.IGNORECASE,
    ):
        return None
    sympy_match = re.search(
        r"tests finished:\s*(\d+)\s+passed(?:,\s*(\d+)\s+failed)?(?:,\s*(\d+)\s+exceptions?)?",
        lowered,
    )
    if sympy_match:
        passed = int(sympy_match.group(1))
        failed = int(sympy_match.group(2) or 0) + int(sympy_match.group(3) or 0)
        total = passed + failed
        if total <= 0 or (exit_code == 0 and failed > 0) or (exit_code != 0 and failed == 0):
            return None
        return passed, total
    from onecode.kernel.verifier import parse_unittest_assertion_counts

    ut_counts = parse_unittest_assertion_counts(stdout, stderr, exit_code)
    if ut_counts is not None:
        return ut_counts
    return (1, 1) if exit_code == 0 else (0, 1)


def _parse_test_assertion_counts(
    command: tuple[str, ...],
    stdout: str,
    stderr: str,
    exit_code: int | None,
) -> tuple[int, int] | None:
    """Return observed pass/total counts, preserving zero and unknown outcomes."""
    if exit_code is None or not _is_test_command(command):
        return None
    runner = _test_command_runner(command)
    if runner is None:
        if _is_project_test_script_command(command):
            return _parse_project_script_counts(stdout, stderr, exit_code)
        return (1, 1) if exit_code == 0 else (0, 1)
    text = f"{stdout}\n{stderr}"
    if runner == "unittest":
        if exit_code == 0 and re.search(r"^\s*(?:FAIL:|ERROR:|FAILED\s|ERROR\s)", text, re.MULTILINE):
            return None
        from onecode.kernel.verifier import parse_unittest_assertion_counts

        return parse_unittest_assertion_counts(stdout, stderr, exit_code)
    if runner in {"cargo", "go", "npm", "node"}:
        if runner == "node" and exit_code == 0 and re.search(
            r"^\s*(?:FAIL:|ERROR:|FAILED\s|ERROR\s)", text, re.MULTILINE
        ):
            return None
        from onecode.kernel.runner_counts import parse_native_test_counts

        return parse_native_test_counts(runner, stdout, stderr, exit_code)
    if exit_code == 0 and re.search(r"^\s*(?:FAIL:|ERROR:|FAILED\s|ERROR\s)", text, re.MULTILINE):
        return None
    if runner in {"pytest", "py.test"}:
        summaries = [line for line in text.splitlines()
                     if re.match(r"^\s*=*\s*\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b", line)]
        if len(summaries) != 1:
            return None
        counts = _PYTEST_COUNTS_RE.findall(summaries[0])
        passed = sum(int(n) for n, status in counts if status == "passed")
        total = sum(int(n) for n, status in counts if status != "deselected")
        failed = sum(int(n) for n, status in counts if status in {"failed", "error", "errors", "xpassed"})
        if (exit_code != 0 and failed == 0) or (exit_code == 0 and failed > 0):
            return None
        return passed, total
    return None

_DEDUP_SINGLETON_FAMILIES = frozenset({
    "Oscillation Alert",
    "Degenerate Loop Rejection",
    "Deterministic Causality Enforcement",
    "Stagnation",
    "Cross-Module Coupling Alert",
    "Public Contract Alert",
    "Phase Alignment Drift Alert",
    "Causal Origin",
})

def _deduplicate_advisories(advisories: Sequence[str]) -> list[str]:
    """Deduplicate identical and redundant singleton-family advisories preserving first-seen order."""
    out: list[str] = []
    seen_exact: set[str] = set()
    seen_families: set[str] = set()
    for raw in advisories:
        norm = " ".join(str(raw).split())
        if not norm or norm in seen_exact:
            continue
        family = norm.split("(", 1)[0].split(":", 1)[0].strip()
        if family in _DEDUP_SINGLETON_FAMILIES:
            if family in seen_families:
                continue
            seen_families.add(family)
        seen_exact.add(norm)
        out.append(str(raw).strip())
    return out

_RULE_TELEMETRY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("Stagnation", "stagnation"),
    ("Oscillation", "oscillation"),
    ("Degenerate Loop Rejection", "degenerate_loop_rejection"),
    ("Deterministic Causality Enforcement", "degenerate_loop_rejection"),
    ("Cross-Module Coupling Alert", "cross_module_coupling"),
    ("Public Contract Alert", "public_contract_alert"),
    ("Phase Alignment Drift Alert", "phase_alignment_drift"),
    ("Overwrite Alert", "overwrite_guard"),
    ("Line Dynamics (", "line_dynamics"),
    ("Pattern Breaking", "pattern_breaking"),
    ("Relief", "relief"),
    ("Topology ", "topology_fallback"),
    ("Hard Gate", "hard_gate"),
    ("Repeated-Edit", "repeated_edit"),
    ("Causal Origin", "causal_origin"),
    ("Post-Initial Focus", "phase_focus"),
    ("Dual Alert", "dual_alert"),
)

def _classify_advisory_rule_keys(advisories: Sequence[str], directive: str = "") -> list[str]:
    """Map emitted prompt advisories and directives to canonical telemetry rule keys."""
    keys: list[str] = []
    seen: set[str] = set()
    for adv in advisories:
        for marker, rule_key in _RULE_TELEMETRY_PATTERNS:
            if marker in adv and rule_key not in seen:
                seen.add(rule_key)
                keys.append(rule_key)
    if directive:
        if (
            "Next target file(s) to patch" in directive
            or "Remaining pending contract targets" in directive
        ) and "contract_next_target" not in seen:
            seen.add("contract_next_target")
            keys.append("contract_next_target")
        if "ACTION REQUIRED" in directive and "read_to_patch_nudge" not in seen:
            seen.add("read_to_patch_nudge")
            keys.append("read_to_patch_nudge")
        if "read the workspace test contract" in directive and "test_contract_first" not in seen:
            seen.add("test_contract_first")
            keys.append("test_contract_first")
    return keys

def resolve_adaptive_turn_budget(
    workspace: Path,
    requested_max_turns: int,
    *,
    auto_expand: bool | None = None,
) -> int:
    """Scale initial turns only under explicit caller or environment opt-in."""
    base = max(1, int(requested_max_turns))
    if auto_expand is None and base < 10:
        return base
    expand = (
        os.environ.get("ONECODE_ADAPTIVE_TURN_BUDGET", "0").strip() == "1"
        if auto_expand is None
        else bool(auto_expand)
    )
    if not expand:
        return base
    env = compute_terminal_workload_envelope(workspace)
    rec = int(env.get("recommended_min_turns", base))
    return max(base, min(24, rec))

_L2_ADVISORY_SPLIT_RE = re.compile(r"$^")

_L2_FLAVOR_PREFIXES: tuple[str, ...] = ()

_MINIMAL_L1_KEEP_MARKERS: tuple[str, ...] = ()

def _filter_comp_directive_for_prompt(
    directive: str,
    *,
    substantive_error: bool,
    density: str,
    has_behavioral_hazard: bool | None = None,
) -> str:
    """Filter L2 auxiliary advisory clauses out of prompt directives when density != 'full'."""
    text = directive.strip()
    if not text or density == "full":
        return text
    beh = substantive_error if has_behavioral_hazard is None else bool(has_behavioral_hazard)
    clauses = [c.strip() for c in _L2_ADVISORY_SPLIT_RE.split(text) if c.strip()]
    kept: list[str] = []
    for clause in clauses:
        if any(clause.startswith(pfx) for pfx in _L2_FLAVOR_PREFIXES):
            if density == "compact" and substantive_error:
                kept.append(clause)
            continue
        if clause.startswith("State Transition ") and (not substantive_error or density == "minimal"):
            continue
        if (clause.startswith("Pattern Breaking ") or clause.startswith("Relief ")) and not beh:
            continue
        kept.append(clause)
    return " ".join(kept)

def _collect_operation_facts(latest: dict[str, Any], latest_step: Any | None) -> list[str]:
    """Physical failures and executed rollback remain visible in every projection mode."""
    parts: list[str] = []
    if latest_step is not None:
        obs = latest_step.observation
        if obs.status != "ok":
            reason = str(obs.reason or obs.stderr or obs.status).splitlines()[0][:240]
            parts.append(
                f"Operation Error ({latest_step.action.action_type} · {reason}): "
                "Inspect the operation result before retrying."
            )
    rollback = latest.get("hard_gate_rollback")
    if isinstance(rollback, dict) and rollback.get("triggered"):
        reverted = [*(rollback.get("restored_files") or ()), *(rollback.get("removed_files") or ())]
        parts.append(
            f"Rollback Executed: reverted [{', '.join(map(str, reverted)) or 'none'}]; "
            "previous verification evidence for these files no longer applies."
        )
    return parts

def _collect_evidence_advisories(session: Any, latest_step: Any | None) -> list[str]:
    """Render observed rule results as structured engineering advisories.

    These are projections of the existing predicates, not a second decision
    surface: permissions, state transitions and execution remain unchanged.
    """
    parts: list[str] = []
    if latest_step is not None:
        signals = progress_signals(
            session.steps[:-1], latest_step.action.action_type,
            current_step=latest_step, current_command=latest_step.action.command,
            current_path=latest_step.action.path, sandbox_denied=session.sandbox_denied,
        )
        if signals.verification_needed:
            parts.append(
                f"Verification Needed: {signals.consecutive_mutations} consecutive observed "
                "workspace mutations without intervening verification. Inspect changed contracts "
                "if execution is unavailable; otherwise verify before further edits."
            )
        if signals.identical_commands or signals.repeated_reads:
            parts.append(
                "Repeated Inspection: the existing repetition rule detected unchanged work. "
                "Use the operation result and currently visible source to choose a targeted next step; "
                "obtain missing necessary text before editing."
            )
    if session.signature_drifts:
        summary = "; ".join(f"{path} [{', '.join(changes)}]" for path, changes in sorted(session.signature_drifts.items()))
        parts.append(f"Public Contract Changed: {summary}. Check callers and restore unintended signature changes.")
    broken = getattr(session, "broken_exports", {})
    if isinstance(broken, dict):
        missing = [f"{path}: {', '.join(names[:2])}" for path, names in sorted(broken.items()) if names]
        if missing:
            parts.append(f"Missing Exports: {'; '.join(missing[:3])}. Restore or alias required exports before finishing.")
    return parts

def _collect_execution_advisories(
    session: Any,
    latest: dict[str, Any],
    latest_step: Any | None,
    *,
    pending_targets: Sequence[str] = (),
) -> list[str]:
    """Collect neutral execution advisories in deterministic order."""
    del pending_targets
    facts = _collect_operation_facts(latest, latest_step)
    mode = get_governance_mode()
    if mode == "off":
        return facts
    parts: list[str] = [*facts, *_collect_evidence_advisories(session, latest_step)]
    if mode == "full":
        if (
            latest_step is not None
            and latest_step.action.action_type == "write_file"
            and latest_step.observation.status == "ok"
            and (latest_step.action.path or "") in session.existed_before_write
        ):
            parts.append(
                f"Overwrite Alert: Full-file 'write_file' overwrote existing file "
                f"'{latest_step.action.path}'. Prefer targeted 'patch' to preserve invariants."
            )
        ld = latest.get("line_dynamics") if isinstance(latest, dict) else None
        if session._pending_regime_shift_recheck and not session.sandbox_denied:
            parts.append("State Transition Check: k >= 4 changed bits detected; run verification before finishing.")
        elif isinstance(ld, dict) and ld.get("effective_escalation") == "conservative_inspect":
            parts.append("State Alignment Check: inspect modified diff and verify before finishing.")
    return _deduplicate_advisories(parts)

def _spatial_dynamics_directive(session: Any) -> str:
    """Generate a gated closed-loop spatial advisory from 6D/12D task potential dynamics and Cl(6,0) spinors."""
    if not is_governance_enabled():
        return ""
    from onecode.kernel.clifford_algebra import (
        compute_trivector_entanglement,
        synthesize_spinor_decoupling_rotor,
    )
    from onecode.kernel.hypercube_vector import StateVector6D, is_high_dim_enabled

    if not is_high_dim_enabled() or not session.spatial_trajectory:
        return ""

    latest = session.spatial_trajectory[-1]
    coords = latest["coords"]

    # Spatial counts describe local progress; completion requires the current declared target.
    latest_step = session.steps[-1] if session.steps else None
    has_modified = not session.require_modification or bool(_modified_paths_set(session))
    if latest_step and latest_step.observation.status == "ok" and has_modified:
        act = latest_step.action
        if (act.action_type == "command" and latest_step.observation.exit_code == 0
                and coords[1] >= 1.0 and coords[0] >= 0.0):
            target_passed = getattr(session, "target_verification_passed", None)
            if callable(target_passed) and target_passed():
                return (
                    "Spatial Dynamics Advisory: The declared target verification passed on the current source version "
                    "with valid syntax. Submit the result and converge immediately with action_type='finish'."
                )

    vec = StateVector6D(
        coords[0],
        coords[1],
        coords[2],
        coords[3],
        coords[4],
        coords[5],
        confidence=latest.get("confidence", (1.0, 1.0, 1.0, 1.0, 1.0, 1.0)),
    )
    grad = vec.task_gradient()
    dims: tuple[int, ...] = (0, 2, 3, 4, 5) if session.sandbox_denied else (0, 1, 2, 3, 4, 5)
    best_dim = max(dims, key=lambda i: -grad[i])

    # 2. Phase-space angular momentum, 2D precession oscillation & Cl(6,0) Grade-3 trivector entanglement
    parts: list[str] = []
    if len(session.spatial_trajectory) >= 3:
        c_now = session.spatial_trajectory[-1]["coords"]
        c_prev = session.spatial_trajectory[-2]["coords"]
        c_prev2 = session.spatial_trajectory[-3]["coords"]
        p_now = [(c_now[k] - c_prev[k]) for k in range(6)]
        p_prev = [(c_prev[k] - c_prev2[k]) for k in range(6)]
        for (i, j) in ((0, 1), (1, 2)):
            l_ij = c_now[i] * p_now[j] - c_now[j] * p_now[i]
            reversal = (p_now[i] * p_prev[i] < -0.05) or (p_now[j] * p_prev[j] < -0.05)
            if abs(l_ij) > 0.35 and reversal:
                parts.append(
                    f"Spatial Dynamics Advisory: Precessional oscillation detected between {_DIM_ADVISORY_NAMES[i]} "
                    f"and {_DIM_ADVISORY_NAMES[j]} (|L_{{{i}{j}}}|={abs(l_ij):.2f}). Apply orthogonal damping: "
                    f"freeze edits on {_DIM_ADVISORY_NAMES[j]} and focus strictly on resolving {_DIM_ADVISORY_NAMES[i]}."
                )
                break

        tri = compute_trivector_entanglement(c_now, p_now, p_prev)
        if tri["is_entangled"]:
            dom_dims = tri["dominant_dims"]
            worst_axis = max(dom_dims, key=lambda idx: 1.0 - c_now[idx])
            cand_dims = [d for d in dom_dims if not session.sandbox_denied or d != 1] or list(dom_dims)
            best_axis = max(cand_dims, key=lambda idx: -grad[idx])
            if best_axis == worst_axis:
                best_axis = best_dim if best_dim != worst_axis else (worst_axis + 1) % 6
            rotor_info = synthesize_spinor_decoupling_rotor(c_now, best_axis=best_axis, worst_axis=worst_axis)
            parts.append(str(rotor_info["advisory"]))

        has_orbital_alert = bool(parts)
    else:
        has_orbital_alert = False

    if not has_orbital_alert:
        energies = [entry["task_energy"] for entry in session.spatial_trajectory[-3:]]
        plateaued = len(energies) >= 2 and energies[-1] >= energies[-2]
        low_headroom = coords[3] <= -0.5

        # -grad[i] is steepest descent direction toward goal vertex (+1,...,+1)
        if plateaued:
            parts.append(
                f"Spatial Dynamics Advisory: Task potential stalled across the last {len(energies)} turns "
                f"(V_task={energies[-1]:.2f}). Highest-leverage improvement axis: {_DIM_ADVISORY_NAMES[best_dim]}."
            )
        if low_headroom:
            if session.sandbox_denied:
                parts.append(
                    "Budget headroom is below 25%; prioritize reviewing current edits statically and converging to 'finish'."
                )
            else:
                parts.append(
                    "Budget headroom is below 25%; prioritize verifying current edits and converging to 'finish'."
                )

    return " ".join(parts)

def _count_workspace_impl_files_bounded(workspace: Path, limit: int = 2000) -> int:
    """Count non-test implementation files in workspace up to a bounded cap."""
    return len(iter_workspace_impl_files(workspace, limit=limit))

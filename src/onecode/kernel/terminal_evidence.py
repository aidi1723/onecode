"""Step evidence, rollback accounting, outcome classification, and prompt history helpers."""
from __future__ import annotations

import hashlib
import json
import logging
import sys
import time

from dataclasses import replace
from onecode.kernel.execution_scope import ExecutionScope
from onecode.kernel.execution_state_policy import (
    STEP_RECOVERABLE_TOOL_REASONS,
    classify_outcome_checked,
    transition_for_state,
)
from onecode.kernel.model_provider import ModelOutputError
from onecode.kernel.path_guard import (
    PathGuard,
    PathGuardError,
)
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.symbol_locator import (
    SymbolLocator,
    WorkspaceSymbolIndex,
    is_any_test_path,
)
from onecode.kernel.terminal_declared_evidence import append_declared_evidence
from onecode.kernel.terminal_governance_hook import compute_terminal_workload_envelope
from onecode.kernel.terminal_observations import (
    GUARD_AND_ENV_DENIAL_REASONS,
    is_governance_enabled,
)
from onecode.kernel.terminal_prompt_projection import (
    _RECOGNIZED_SOURCE_EXTENSIONS,
    _build_merged_read_projection,
    _collect_workspace_manifest_paths,
    _count_workspace_impl_files_bounded,
    _detect_workspace_unittest_hint,
    _is_test_command,
    _parse_test_assertion_counts,
    _test_command_runner,
)
from onecode.kernel.terminal_static_contracts import (
    _detect_broken_exported_symbols,
    _refresh_signature_drift,
    _validate_source_syntax,
)
from onecode.kernel.terminal_tamper_guard import _snapshot_non_test_hashes
from onecode.kernel.terminal_types import (
    TerminalAction,
    TerminalObservation,
    TerminalStep,
)
from onecode.kernel.terminal_verification import (
    format_failure_output,
    target_verification_is_current,
)
from onecode.kernel.verification_evidence import VerificationRun
from onecode.kernel.verifier import (
    guarded_unittest_command,
    guarded_unittest_progress,
    logical_unittest_command,
)
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot
from pathlib import Path
from typing import (
    Any,
    Callable,
    Mapping,
    Sequence,
)


_logger = logging.getLogger(__name__)

def _classify_terminal_outcome_fail_closed(status: str, reason: str | None) -> dict[str, Any]:
    """Classify a terminal outcome and halt for unmapped reasons."""
    code, is_known = classify_outcome_checked(status, reason)
    if reason and not is_known:
        _logger.warning("unmapped_outcome_reason status=%s reason=%s", status, reason)
        return {
            "outcome_status_code": code,
            "outcome_action": "halt",
            "unmapped_reason": True,
            "reason": reason,
            "step_recoverable": False,
            "session_action": "halt",
        }
    transition = transition_for_state(code)
    recoverable = status != "halted" and reason in STEP_RECOVERABLE_TOOL_REASONS
    return {
        "outcome_status_code": code,
        "outcome_action": transition.action,
        "unmapped_reason": False,
        "reason": reason,
        "step_recoverable": recoverable,
        # The fixed state classification describes an outcome; the terminal
        # policy decides whether that outcome ends this multi-turn session.
        "session_action": (
            "halt"
            if status == "halted" or reason in {"preset_test_immutable", "workspace_destruction_detected"}
            else "continue"
        ),
    }


def _sticky_security_breach_observation(session: Any) -> TerminalObservation | None:
    """Keep finish blocked after any post-execution control-plane or source-deletion breach."""
    for step in session.steps:
        obs = step.observation
        if (
            getattr(obs, "command_attempted", False)
            and obs.reason in {"control_plane_protected", "workspace_destruction_detected"}
        ):
            return TerminalObservation(
                action_type="finish",
                status="halted",
                reason=obs.reason,
                stderr=f"Cannot finish: a prior executed command violated workspace integrity ({obs.reason}).",
            )
    return None

def _apply_fail_closed_outcome(res: dict[str, Any]) -> dict[str, Any]:
    """Enforce fail-closed halted status when an outcome carries an unmapped reason."""
    verdict = _classify_terminal_outcome_fail_closed(
        str(res.get("status", "halted")),
        res.get("reason") if isinstance(res.get("reason"), str) else None,
    )
    res["outcome_classification"] = verdict
    if verdict["unmapped_reason"]:
        res["status"] = "halted"
        res["fail_closed_triggered"] = True
    return res

def _session_result_payload(
    session: Any,
    status: str,
    reason: str,
    **extra: Any,
) -> dict[str, Any]:
    """Construct the base session return dictionary consistently across exits."""
    payload: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "turns_completed": len(session.steps),
        "steps": [s.to_dict() for s in session.steps],
        "approval_mode": session.approval_mode,
        "auto_approved_for_eval": session.auto_approved_for_eval,
        "approved_actions_count": session.approved_actions_count,
        "blocked_approvals_count": session.blocked_approvals_count,
        "execution_scope": session.execution_scope.value,
    }
    payload.update(extra)
    return payload

def _record_gate_event(session: Any, gate_key: str) -> None:
    """Record activation of a runtime convergence or runner-adaptation gate."""
    telemetry = getattr(session, "rule_telemetry", None)
    if isinstance(telemetry, dict):
        bucket = telemetry.setdefault(gate_key, {"triggers": 0})
        bucket["triggers"] = int(bucket.get("triggers", 0)) + 1

def _record_prompt_rule_triggers(session: Any, rule_keys: list[str]) -> None:
    """Record prompt-emitted rule keys and arm next-step transition attribution."""
    telemetry = getattr(session, "rule_telemetry", None)
    if isinstance(telemetry, dict):
        for key in rule_keys:
            bucket = telemetry.setdefault(key, {"triggers": 0})
            bucket["triggers"] = int(bucket.get("triggers", 0)) + 1
    session._last_prompt_rule_keys = list(rule_keys)

def _attribute_step_to_prior_rules(
    session: Any,
    action: TerminalAction,
    observation: TerminalObservation,
) -> None:
    """Attribute the executed step outcome back to rules active on the prompt for that turn."""
    prior = getattr(session, "_last_prompt_rule_keys", ())
    if not prior:
        return
    telemetry = getattr(session, "rule_telemetry", None)
    if not isinstance(telemetry, dict):
        session._last_prompt_rule_keys = []
        return
    if action.action_type in {"patch", "write_file"} and observation.status == "ok" and observation.changed_paths != ():
        outcome = "next_patch"
    elif action.action_type == "command" and observation.status == "ok" and observation.exit_code == 0 and _is_test_command(observation.logical_command or observation.executed_command or action.command):
        outcome = "next_verify"
    elif action.action_type == "finish" and observation.status == "ok":
        outcome = "next_finish"
    elif action.action_type == "read_file" and observation.status == "ok":
        outcome = "next_read"
    elif observation.status != "ok":
        outcome = "next_error"
    else:
        outcome = "next_other"
    for key in prior:
        bucket = telemetry.setdefault(key, {"triggers": 0})
        bucket[outcome] = int(bucket.get(outcome, 0)) + 1
    session._last_prompt_rule_keys = []

def _sandbox_unavailable(session: Any) -> bool:
    """True once the session has evidence that no sandbox can run commands.

    Reads the capability flag rather than rescanning history: the environment
    cannot become available because the agent edited a file, so this is a
    session-level fact, not a per-turn observation.
    """
    return session.sandbox_denied

def _reset_stall_memory(session: Any, *, modified_path: str = "") -> None:
    """Forget stall evidence after the workspace changed.

    When ``modified_path`` is known, only clear per-file read memory for that
    modified file so untouched files do not lose their read history.
    """
    session.failed_commands_since_mod.clear()
    session.identical_commands_since_mod.clear()
    session._last_command_turn.clear()
    norm_mod = strip_relative_prefix(modified_path)
    if norm_mod:
        for key in (modified_path, norm_mod, f"./{norm_mod}"):
            session.file_read_lines.pop(key, None)
            session.file_redundant_reads.pop(key, None)
    else:
        session.file_read_lines.clear()
        session.file_redundant_reads.clear()
    session.repair_read_exemption = ""
    session.last_command_signature = ""
    session.consecutive_stalls = 0
    session.last_read_signature = ""
    session.last_read_lines.clear()
    session.consecutive_file_reads = 0
    session.consecutive_read_stalls = 0
    session._nominal_alignment_warned = False

_OUTPUT_ERROR_LIMIT = 3

def _output_recovery_guidance(boundary: str | None) -> str:
    if boundary == "output_truncated":
        return (
            "The previous response exhausted its output length and produced no action JSON. "
            "Return a single action JSON object directly; keep it compact and omit reasoning."
        )
    if boundary == "output_missing_content":
        return (
            "The previous response had no action content. Reasoning is not an executable action. "
            "Return a single action JSON object directly in the response content."
        )
    return (
        "The previous response was incomplete and no action was executed. "
        "Return a single action JSON object directly in a complete response."
    )

def _record_model_output_error(session: Any, error: ModelOutputError) -> tuple[TerminalAction, TerminalObservation]:
    """Record provider feedback without dispatch, workspace governance, or rollback effects."""
    state = session.output_recovery_state
    state.consecutive_errors += 1
    state.last_boundary = error.output_boundary
    action = TerminalAction("model_output_error")
    observation = TerminalObservation(
        "model_output_error", "error", reason=error.output_boundary, changed_paths=(),
        stderr=_output_recovery_guidance(error.output_boundary),
    )
    metadata: dict[str, Any] = {
        "boundary": error.output_boundary,
        "consecutive_errors": state.consecutive_errors,
        "limit": _OUTPUT_ERROR_LIMIT,
    }
    if error.finish_reason is not None:
        metadata["finish_reason"] = error.finish_reason[:100]
    if error.response_id is not None:
        metadata["response_id"] = error.response_id[:256]
    _attribute_step_to_prior_rules(session, action, observation)
    session.steps.append(TerminalStep(
        turn_index=len(session.steps) + 1, action=action, observation=observation,
        state_code=39, timestamp_ns=time.time_ns(), evidence={
            "model_output": metadata,
            "outcome_classification": _classify_terminal_outcome_fail_closed("error", error.output_boundary),
        },
    ))
    return action, observation

def _path_digest(workspace: Path, rel: str) -> str | None:
    try:
        path = PathGuard.resolve_read_target(workspace, rel)
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    except (OSError, PathGuardError):
        return None

def _target_verification_passed(session: Any) -> bool:
    if session._explicit_verifiers is not None:
        return bool(session._explicit_verifiers.is_certifying_pass() and not session.test_integrity_broken
                    and not session.test_mutation_attempted and not session._test_file_tamper_reason())
    if session._target_verification is None:
        return False
    return target_verification_is_current(
        session._target_verification, session.verifier_spec, workspace=session.workspace,
        source_hashes=_snapshot_non_test_hashes(session.workspace),
        test_hashes=session.initial_test_hashes,
        test_integrity_ok=(not session.test_integrity_broken and not session.test_mutation_attempted
                           and not session._test_file_tamper_reason()),
    )

def _goal_acceptance_passed(
    session: Any,
    current_step: TerminalStep | None = None,
    *,
    target_passed: Callable[[Any], bool] | None = None,
) -> bool:
    from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failure

    if (session._candidate_restore_error or session._evidence_state.get('regression_alerts')
            or not (target_passed or _target_verification_passed)(session)):
        return False
    steps = session.steps if current_step is None else [*session.steps, current_step]
    unresolved = [step for step in steps if not _explicit_verifiers_resolve_failure(session, step)]
    return _post_edit_operation_failure(unresolved) is None

def _explicit_verifiers_resolve_failure(session: Any, step: TerminalStep) -> bool:
    """Only comparable covering evidence can retire an earlier executed failure."""
    from onecode.kernel.verification_evidence import VerificationRun
    from onecode.kernel.verification_failure import passing_run_covers_failure, step_verification_run

    if session._explicit_verifiers is None or not session._explicit_verifiers.current():
        return False
    observation = step.observation
    if (step.action.action_type != 'command' or observation.reason == 'command_execution_error'
            or observation.status == 'ok' or observation.exit_code is None):
        return False
    previous = step_verification_run(step)
    if previous is None:
        return False
    for row in session._explicit_verifiers.results:
        raw = row.get('verification_run')
        if row.get('status') != 'passed' or not isinstance(raw, dict):
            continue
        try:
            current = VerificationRun.from_dict(raw)
        except (ValueError, TypeError, KeyError):
            continue
        if passing_run_covers_failure(previous, current):
            return True
    return False

def _net_modified_paths(session: Any) -> set[str]:
    return {rel for rel, before in session._mutation_baselines.items()
            if _path_digest(session.workspace, rel) != before and not is_any_test_path(rel, workspace=session.workspace)}

def _record_step_write_undo(session: Any, relative_path: str) -> None:
    """Capture pre-step bytes for single-step hard-gate undo and baseline checkpoint rollback."""
    session._gate_snapshot.record_before_write(relative_path)
    resolved = (session.workspace / relative_path).resolve()
    try:
        rel = resolved.relative_to(session.workspace).as_posix()
    except ValueError:
        return
    try:
        raw = resolved.read_bytes() if resolved.is_file() else None
        session._last_write_undo = {rel: raw}
        if rel not in session._baseline_bytes_by_path and raw is not None:
            session._baseline_bytes_by_path[rel] = raw
            session.existed_before_write.add(rel)
    except OSError:
        session._last_write_undo = {}

def _undo_single_step_writes(session: Any) -> tuple[list[str], list[str]]:
    from onecode.kernel.workspace_snapshot import _safe_write_contained_file

    restored: list[str] = []
    removed: list[str] = []
    for rel, raw_bytes in session._last_write_undo.items():
        try:
            if raw_bytes is None:
                target = PathGuard.resolve_contained(session.workspace, rel)
                if target.is_file() or target.is_symlink():
                    target.unlink()
                    removed.append(rel)
            else:
                _safe_write_contained_file(session.workspace, rel, raw_bytes)
                restored.append(rel)
        except (OSError, ValueError, PathGuardError):
            pass
    session._last_write_undo.clear()
    return sorted(restored), sorted(removed)

def _apply_hard_gate_rollback(
    session: Any,
    action: TerminalAction,
    observation: TerminalObservation,
    comp_zw: Mapping[str, Any] | None = None,
    stability_state: str = "neutral",
    *,
    ast_valid: bool,
    verifier_passed: bool | None = None,
) -> dict[str, Any] | None:
    """Compatibility arguments have no authority over rollback or verified checkpoints."""
    if action.action_type == "command" and observation.status == "ok" and _target_verification_passed(session):
        session._gate_snapshot.commit()
        session._last_write_undo.clear()
        return None
    syntax_regression = action.action_type in {"patch", "write_file"} and not ast_valid and bool(observation.changed_paths)
    if not syntax_regression or not session.hard_gate_rollback:
        return None
    has_dirty_files = bool(
        session._last_write_undo
        or session._gate_snapshot._original_contents
        or session._gate_snapshot._created_files
    )
    if not has_dirty_files:
        return None
    if session._last_write_undo:
        restored, removed = _undo_single_step_writes(session)
        scope = "single_step"
    else:
        rb = session._gate_snapshot.rollback()
        session._gate_snapshot = WorkspaceSnapshot(session.workspace)
        session._last_write_undo.clear()
        restored = list(rb.get("restored_files") or [])
        removed = list(rb.get("removed_files") or [])
        scope = "checkpoint"
    if not restored and not removed:
        return None
    session.active_posture = "micro"
    record: dict[str, Any] = {
        "triggered": True,
        "reason": "syntax_regression_forces_single_step_rollback",
        "scope": scope,
        "restored_files": restored,
        "removed_files": removed,
        "target_posture": session.active_posture,
    }
    session.hard_gate_rollbacks.append(record)
    return record

def _update_line_dynamics_state(
    session: Any,
    action: TerminalAction,
    observation: TerminalObservation,
    discrete_code: int,
    *,
    classical_line_code: int | None = None,
) -> dict[str, object]:
    from onecode.kernel.line_dynamics import centrality_assessment, line_dynamics_profile

    prev_code = (
        int(session.spatial_trajectory[-1]["discrete_status_code"])
        if session.spatial_trajectory
        else None
    )
    base_out = "refuse" if observation.status in {"blocked", "error"} else "write"
    ld_profile = line_dynamics_profile(
        discrete_code,
        previous_status_code=prev_code,
        base_outcome=base_out,
    )
    if classical_line_code is not None:
        classical_cent = centrality_assessment(classical_line_code)
        ld_profile["centrality"] = classical_cent
        ld_profile["classical_line_code"] = int(classical_line_code) & 0b111111
        moving_info = ld_profile.get("moving")
        moving_esc = moving_info.get("escalation_level") if isinstance(moving_info, dict) else "none"
        if ld_profile.get("effective_escalation") not in {"hard_boundary_preserved", "verifier_recheck"}:
            if classical_cent["centrality_tier"] == "misaligned":
                ld_profile["effective_escalation"] = "conservative_inspect"
            elif moving_esc == "advisory" or classical_cent["centrality_tier"] == "partial":
                ld_profile["effective_escalation"] = "advisory"
            else:
                ld_profile["effective_escalation"] = "standard"
    unverified_command_ok = (
        session.verifier_spec is None
        and not session.sandbox_denied
        and action.action_type == "command"
        and observation.status == "ok"
        and observation.exit_code == 0
        and _is_test_command(observation.logical_command or observation.executed_command or action.command)
    )
    if (
        action.action_type == "command"
        and observation.status == "ok"
        and observation.exit_code == 0
        and _target_verification_passed(session)
    ) or unverified_command_ok or (
        session.sandbox_denied
        and action.action_type == "read_file"
        and observation.status == "ok"
        and bool(session._evidence_state.get("modified"))
    ):
        session._pending_regime_shift_recheck = False
    elif action.action_type != "finish" and session.execution_scope != ExecutionScope.READ_ONLY:
        moving = ld_profile.get("moving")
        if isinstance(moving, dict) and bool(moving.get("requires_verifier_recheck")):
            session._pending_regime_shift_recheck = True
    return ld_profile

def _step_momentum(session: Any, vec: Any) -> float:
    from onecode.kernel.hypercube_vector import DEFAULT_DIAGONAL_MASS, PhaseSpaceState12D

    momentum: tuple[float, float, float, float, float, float] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    if session.spatial_trajectory:
        previous = session.spatial_trajectory[-1]["coords"]
        momentum = tuple(round(mass * (vec.coords[idx] - previous[idx]), 4) for idx, mass in enumerate(DEFAULT_DIAGONAL_MASS))  # type: ignore[assignment]
    phase = PhaseSpaceState12D.from_vectors(vec, momentum)
    return max(map(abs, phase.angular_momentum_bivector().to_bivector_15d_tuple()), default=0.0)

def _reconcile_post_rollback_state(
    session: Any,
    action: TerminalAction,
    observation: TerminalObservation,
    evidence: dict[str, Any],
    gate_rb: Mapping[str, Any],
) -> tuple[Any, int, int]:
    """Synchronize modified sets, static contracts, and 6D state vector after a Hard Gate disk rollback."""
    from onecode.kernel.hypercube_vector import StateVector6D

    session._evidence_state["modified"] = _net_modified_paths(session)
    session._evidence_state["passed"] = session._evidence_state["total"] = 0
    session._evidence_state["latest_verification_run"] = None
    session._evidence_state["latest_verification_comparison"] = None
    session._target_verification = None
    if session._explicit_verifiers is not None:
        session._explicit_verifiers.invalidate()
    evidence["passed_assertions"] = evidence["total_assertions"] = 0
    modified: set[str] = session._evidence_state["modified"]
    removed_files = [str(p) for p in (gate_rb.get("removed_files") or [])]
    restored_files = [str(p) for p in (gate_rb.get("restored_files") or [])]

    def _drop_path_variants(rel: str) -> None:
        norm = strip_relative_prefix(rel)
        for cand in {rel, norm, f"./{norm}"}:
            modified.discard(cand)
            session.broken_exports.pop(cand, None)
            session.signature_drifts.pop(cand, None)
            session._coupling_conduction_peers.pop(cand, None)

    for rel in removed_files:
        _drop_path_variants(rel)
        session._evidence_state["ws_count"] = None

    snap_orig = getattr(session.snapshot, "_original_contents", {})
    for rel in restored_files:
        norm = strip_relative_prefix(rel)
        target = session.workspace / norm
        baseline = session._baseline_bytes_by_path.get(norm)
        if baseline is None and isinstance(snap_orig, dict):
            baseline = snap_orig.get(norm)
        current_bytes: bytes | None = None
        if target.is_file():
            try:
                current_bytes = target.read_bytes()
            except OSError:
                current_bytes = None
        if current_bytes is None or (baseline is not None and current_bytes == baseline):
            _drop_path_variants(rel)
        elif target.is_file():
            _refresh_signature_drift(session, norm)
            _detect_broken_exported_symbols(session, norm)

    if session._symbol_index is not None:
        session._symbol_index.refresh()

    reconciled_ev = _collect_step_evidence(session, action, observation)
    for k in (
        "ast_valid_files",
        "total_files",
        "diff_files",
        "workspace_files",
        "goal_progress",
    ):
        evidence[k] = reconciled_ev[k]
    vec = StateVector6D.from_evidence(evidence)
    discrete_code = vec.to_discrete_status_code()
    classical_line_code = vec.to_classical_line_code()
    evidence["discrete_status_code"] = discrete_code
    evidence["post_rollback_reconciled"] = True
    return vec, discrete_code, classical_line_code

def _evidence_step_governance(
    session: Any,
    steps: list[TerminalStep],
    vec: Any,
    evidence: dict[str, Any],
) -> str:
    from onecode.kernel.terminal_runtime_policy import edit_progress, next_posture, phase_factor, sampling_policy

    progress = edit_progress(steps, sandbox_denied=session.sandbox_denied)
    turn = steps[-1].turn_index
    failures = max(session.failed_commands_since_mod.values(), default=0)
    attempts = max(1, failures + int(progress == "stalled"))
    evidence["edit_progress"] = progress
    evidence["kinetic_sampling"] = sampling_policy(
        vec.task_energy(), _step_momentum(session, vec), turn, attempts,
        progress in {"repeated_edit", "stalled"}, phase_factor(steps, turn, session.max_turns, session.sandbox_denied),
    )
    return next_posture(steps, progress, session.active_posture)

def _build_and_track_step(
    session: Any,
    action: TerminalAction,
    observation: TerminalObservation,
    state_code: int,
    *,
    reset_stall_memory: Callable[..., None] | None = None,
) -> TerminalStep:
    from onecode.kernel.hypercube_vector import StateVector6D

    evidence = _update_session_evidence_state(session, action, observation)
    append_declared_evidence(session, action, evidence)
    vec = StateVector6D.from_evidence(evidence)
    discrete_code = vec.to_discrete_status_code()
    classical_line_code = vec.to_classical_line_code()
    evidence["discrete_status_code"] = discrete_code
    turn_idx = len(session.steps) + 1
    ast_ok = int(evidence.get("ast_valid_files") or 0) >= int(evidence.get("total_files") or 0)
    current_step = TerminalStep(turn_index=turn_idx, action=action, observation=observation,
                                state_code=state_code, timestamp_ns=0)
    steps = [*session.steps, current_step]
    posture = _evidence_step_governance(session, steps, vec, evidence)
    gate_rb = _apply_hard_gate_rollback(
        session,
        action,
        observation,
        ast_valid=ast_ok,
    )
    if gate_rb is not None:
        evidence["hard_gate_rollback"] = gate_rb
        vec, discrete_code, classical_line_code = _reconcile_post_rollback_state(
            session,
            action,
            observation,
            evidence,
            gate_rb,
        )
        observation = replace(observation, applied_sources=())
    if observation.changed_paths and gate_rb is None:
        for rel in observation.changed_paths:
            (reset_stall_memory or _reset_stall_memory)(session, modified_path=rel)
    ld_profile = _update_line_dynamics_state(
        session,
        action,
        observation,
        discrete_code,
        classical_line_code=classical_line_code,
    )
    evidence["line_dynamics"] = ld_profile
    if is_governance_enabled():
        from onecode.kernel.projection_diagnostics import evidence_remediation_step

        evidence["remediation_step"] = {**evidence_remediation_step(
            discrete_code & 63, evidence, verifier_available=not session.sandbox_denied,
        ), "authority": "advisory_only"}
    evidence['projection_diagnostics'] = vec.diagnostic_projection(evidence)
    if observation.reason or observation.status in {"blocked", "halted"}:
        evidence["outcome_classification"] = _classify_terminal_outcome_fail_closed(observation.status, observation.reason)
    if is_governance_enabled() and posture and gate_rb is None:
        session.active_posture = posture
    extra: dict[str, Any] = {}
    session.spatial_trajectory.append(
        {
            "turn_index": turn_idx,
            "coords": vec.coords,
            "confidence": vec.confidence,
            "task_energy": vec.task_energy(),
            "discrete_status_code": discrete_code,
            **extra,
            "line_dynamics": ld_profile,
            **({"hard_gate_rollback": gate_rb} if gate_rb is not None else {}),
        }
    )
    return TerminalStep(
        turn_index=turn_idx,
        action=action,
        observation=observation,
        state_code=state_code,
        timestamp_ns=time.time_ns(),
        evidence=evidence,
    )

def _collect_step_evidence(
    session: Any,
    action: TerminalAction,
    observation: TerminalObservation,
    observed_verification_run: VerificationRun | None = None,
) -> dict[str, Any]:
    """Assemble verified execution evidence for StateVector6D.from_evidence."""
    state = session._evidence_state
    modified: set[str] = state["modified"]
    src_targets = [
        rel for rel in sorted(modified)
        if any(rel.endswith(ext) for ext in _RECOGNIZED_SOURCE_EXTENSIONS)
    ]
    if (
        not src_targets
        and action.path
        and any(action.path.endswith(ext) for ext in _RECOGNIZED_SOURCE_EXTENSIONS)
        and not is_any_test_path(action.path, workspace=session.workspace)
    ):
        candidate = session.workspace / action.path
        if candidate.is_file():
            src_targets = [action.path]

    ast_valid = 0
    ast_total = 0
    for rel in src_targets:
        target = session.workspace / rel
        if not target.is_file():
            continue
        ast_total += 1
        if _validate_source_syntax(target):
            ast_valid += 1

    if state["ws_count"] is None:
        state["ws_count"] = _count_workspace_impl_files_bounded(session.workspace)
    if state["workload_envelope"] is None:
        state["workload_envelope"] = compute_terminal_workload_envelope(session.workspace)

    diff_files = len(modified)
    workspace_files = max(diff_files, state["ws_count"])
    total_assert = state["total"]
    passed_assert = state["passed"]

    session_completed = bool(session.is_finished and observation.status == "ok")
    current_evidence = ({'verification_run': observed_verification_run.to_dict(),
                         'verification_run_current': state.get('latest_verification_run') is observed_verification_run}
                        if observed_verification_run is not None else {})
    current_step = TerminalStep(len(session.steps) + 1, action, observation, evidence=current_evidence)
    verification_certified = _goal_acceptance_passed(session, current_step)
    local_verification_passed = total_assert > 0 and passed_assert == total_assert
    if session_completed:
        goal_progress: float | None = 1.0 if verification_certified else None
    elif modified:
        if total_assert > 0:
            goal_progress = 0.85 if passed_assert == total_assert else 0.4
        else:
            goal_progress = 0.5
    elif session.steps or observation.status == "ok":
        goal_progress = 0.15
    else:
        goal_progress = 0.0

    collected: dict[str, Any] = {
        "ast_valid_files": ast_valid,
        "total_files": ast_total,
        "passed_assertions": passed_assert,
        "total_assertions": total_assert,
        "diff_files": diff_files,
        "workspace_files": workspace_files,
        "turns_used": len(session.steps) + 1,
        "max_turns": session.max_turns,
        "boundary_breaches": state["breaches"],
        "boundary_breach_history_count": int(state.get("breaches_total", state["breaches"])),
        "session_completed": session_completed,
        "verification_certified": verification_certified,
        "local_verification_passed": local_verification_passed,
        "goal_progress": goal_progress,
    }
    collected["workload_tier"] = state["workload_envelope"]["complexity_tier"]
    latest_cmp = state.get("latest_verification_comparison")
    if isinstance(latest_cmp, dict):
        collected["verification_comparison"] = dict(latest_cmp)
    return collected

def _record_terminal_unittest_run(
    session: Any,
    state: dict[str, Any],
    logical: Sequence[str],
    observation: TerminalObservation,
) -> Any:
    from onecode.kernel.repair_comparison import guarded_unittest_verification_run
    from onecode.kernel.terminal_progress import record_terminal_candidate

    run = guarded_unittest_verification_run(
        command=logical,
        cwd=".",
        stdout=observation.stdout,
        stderr=observation.stderr,
        exit_code=observation.exit_code,
        source_hashes=_snapshot_non_test_hashes(session.workspace),
        test_hashes=session.initial_test_hashes,
        environment_id=(observation.environment_id if observation.environment_id is not None
                        else f"terminal:{sys.version_info[:3]}"),
    )
    if run is None:
        return
    if not run.environment_id:
        state["latest_verification_run"] = None
        state["latest_verification_comparison"] = None
        return run  # Custom transports without identity cannot seed comparable candidates.
    state["latest_verification_run"] = run
    state["latest_verification_comparison"] = record_terminal_candidate(session, run)
    state['modified'] = _net_modified_paths(session)
    return run

def _update_session_evidence_state(
    session: Any,
    action: TerminalAction,
    observation: TerminalObservation,
) -> dict[str, Any]:
    """Update session-level evidence accumulators and return step evidence."""
    state = session._evidence_state
    modified: set[str] = state["modified"]
    observed_verification_run = None

    sticky_tamper = bool(
        session.test_integrity_broken
        or session.test_mutation_attempted
        or (session._explicit_verifiers is not None and session._explicit_verifiers.integrity_error)
    )
    if (observation.status == "blocked" and observation.reason != "unproven_test_path_command") or session.test_integrity_broken:
        state["breaches"] += 1
        state["breaches_total"] = int(state.get("breaches_total", 0)) + 1
    elif observation.status == "ok" and not sticky_tamper:
        state["breaches"] = 0

    measured = observation.changed_paths
    modified_now = bool(measured)
    if measured is None:  # Compatibility for externally constructed historical observations.
        modified_now = action.action_type in {"patch", "write_file"} and observation.status == "ok"
        if modified_now and action.path and not is_any_test_path(action.path, workspace=session.workspace):
            modified.add(action.path)
    else:
        state["modified"] = _net_modified_paths(session)
        if any(change.get("before_sha256") is None or change.get("after_sha256") is None
               for change in observation.content_changes.values()):
            state["ws_count"] = None

    if modified_now:
        # Prior assertion results are stale once implementation code changes
        state["passed"] = 0
        state["total"] = 0
        state["latest_verification_run"] = None
        state["latest_verification_comparison"] = None
        session._target_verification = None
        if session._explicit_verifiers is not None:
            session._explicit_verifiers.invalidate()
    elif action.action_type == "command":
        if observation.command_attempted and observation.reason == "command_execution_error":
            state["passed"] = state["total"] = 0
            state["latest_verification_run"] = None
            state["latest_verification_comparison"] = None
            session._target_verification = None
            if session._explicit_verifiers is not None:
                session._explicit_verifiers.invalidate()
        command_executed = observation.command_attempted or observation.exit_code is not None or bool(observation.executed_command)
        if (
            command_executed
            and observation.reason not in GUARD_AND_ENV_DENIAL_REASONS
            and not observation.stderr.strip().startswith("sandbox_required")
        ):
            command = observation.logical_command or observation.executed_command or action.command
            guarded_command = logical_unittest_command(list(observation.executed_command))
            has_provenance = (
                bool(observation.logical_command)
                or bool(observation.executed_command)
                or "ONECODE_UNITTEST_COMPLETE=" in f"{observation.stdout}\n{observation.stderr}"
            )
            used_guarded = False
            if guarded_command is not None or (has_provenance and _test_command_runner(command) == "unittest"):
                counts = None
                logical = observation.logical_command or action.command
                if (
                    guarded_command is not None
                    and tuple(guarded_unittest_command(list(logical))) == observation.executed_command
                ):
                    counts = guarded_unittest_progress(observation.stdout, observation.stderr, observation.exit_code)
                    used_guarded = counts is not None
            else:
                counts = _parse_test_assertion_counts(
                    command,
                    observation.stdout,
                    observation.stderr,
                    observation.exit_code,
                )
            if counts is not None:
                state["passed"], state["total"] = counts
                state["max_passed"] = max(int(state.get("max_passed", 0)), int(counts[0]))
                if used_guarded:
                    observed_verification_run = _record_terminal_unittest_run(session, state, logical, observation)
            elif _is_test_command(observation.logical_command or observation.executed_command or action.command):
                state["passed"] = state["total"] = 0
                state["latest_verification_run"] = None
                state["latest_verification_comparison"] = None
                session._target_verification = None

    evidence = _collect_step_evidence(session, action, observation, observed_verification_run)
    if observed_verification_run is not None:
        evidence['verification_run'] = observed_verification_run.to_dict()
        evidence['verification_run_current'] = state.get('latest_verification_run') is observed_verification_run
    return evidence

def _compact_read_failure_summary(observation: Any) -> str:
    """Retain unsuccessful batch items without treating pending delivery as failure."""
    facts: dict[str, Any] = {}
    for event in observation.read_events:
        kind = event.get('kind')
        group = ('failed_items' if kind == 'failure' else
                 'projection_limited_items' if kind == 'projection_limited' else
                 'withheld_items' if event.get('projection_eligible') is False else None)
        if group is None:
            continue
        item = {key: event[key] for key in (
            'path', 'kind', 'reason', 'content_sha256', 'start_line', 'end_line') if key in event}
        effort = event.get('read_effort')
        if isinstance(effort, dict) and effort.get('reason'):
            item['read_effort_reason'] = effort['reason']
        facts.setdefault(group, []).append(item)
    if not facts:
        return ''
    # Batch size is at most four. Retain the associated diagnostic rather than
    # clipping away the only reason for one of those unavailable evidence items.
    detail = '\n  Read diagnostics: ' + observation.stderr if observation.stderr else ''
    return json.dumps(facts, ensure_ascii=False, sort_keys=True) + detail

def _append_execution_history(
    sections: list[str], recent_steps: list[TerminalStep], *, merged_reads: dict[int, str] | None = None,
    compact_history: bool = True, compact_auxiliary: bool = False,
    build_merged_read: Callable[..., dict[int, str]] | None = None,
) -> None:
    """Append rendered recent execution history with per-file merged read projections."""
    from onecode.kernel.terminal_history import compact_verification_history, patch_change_summary

    compacted = compact_verification_history(recent_steps) if compact_history else {}
    sections.append("")
    sections.append("Execution History:")
    if compacted:
        sections.append("Historical verification summaries grant no acceptance or failure resolution; full records remain in the audit log.")
    if merged_reads is None:
        merged_reads = (build_merged_read or _build_merged_read_projection)(recent_steps)
    for i, s in enumerate(recent_steps):
        is_latest = i == len(recent_steps) - 1
        act = s.action
        obs = s.observation
        if compact_auxiliary and act.action_type == "read_file" and obs.status == "ok":
            if partial_read := _compact_read_failure_summary(obs):
                sections.append(f"  Partial read results for Turn {s.turn_index}: {partial_read}")
        if compact_auxiliary and act.action_type == "read_file" and obs.status == "ok" and not merged_reads.get(i, '').strip():
            sections.append(f"Turn {s.turn_index}: read fetched; see versioned read views/history for current visibility.")
            continue
        sections.append(f"Turn {s.turn_index}: Action={act.action_type} Status={obs.status}")
        if obs.reason:
            sections.append(f"  Reason: {obs.reason}")
        if act.action_type == "command":
            sections.append(f"  Command: {' '.join(act.command)} (exit_code={obs.exit_code})")
            original_feedback = (merged_reads.get(i, '') if obs.read_events else
                                 format_failure_output(obs.stdout, obs.stderr, max_chars=2400))
            summary = compacted.get(i)
            feedback = summary if summary is not None else original_feedback
            if feedback:
                sections.append("  Command output:\n" + feedback)
        elif act.action_type in {"patch", "write_file"}:
            output = obs.output or obs.stderr
            if "Cross-Module Coupling Alert" in output:
                output = "[Historical conditional suggestion; follow the current Status Directive.] " + output
            sections.append(f"  {act.action_type.capitalize()} path={act.path} result={output}")
            if obs.status != "ok":
                sections.append(f"  Failure reason={obs.reason or obs.status}: {obs.stderr[-1200:].strip()}")
            if obs.changed_paths is not None:
                sections.append("  Observed file changes: " + (", ".join(obs.changed_paths) or "none"))
            if compact_history and is_latest and (patch_summary := patch_change_summary(s)):
                sections.append(patch_summary)
        elif act.action_type == "read_file":
            sections.append(f"  Read {act.path}")
            if obs.stderr and not (compact_auxiliary and obs.status == "ok"):
                sections.append(f"  Stderr: {obs.stderr[-1200:].strip()}")
            if i in merged_reads:
                sections.append(f"  Content:\n{merged_reads[i]}")
        elif act.action_type == "locate_symbol":
            sym = act.path or (act.command[0] if act.command else "")
            sections.append(f"  LocateSymbol {sym}")
            if obs.stderr:
                sections.append(f"  Stderr: {obs.stderr[-1200:].strip()}")
            if obs.output:
                preview_limit = 4000 if is_latest else 600
                sections.append(f"  Result:\n{obs.output[:preview_limit]}")
        else:
            feedback = format_failure_output(obs.stdout or obs.output, obs.stderr, max_chars=2400)
            if feedback:
                sections.append("  Feedback:\n" + feedback)

def _append_fault_localization_hints(session: Any, sections: list[str]) -> None:
    """Append bounded AST symbol localization hints for recent stderr/stdout."""
    import re

    recent_errs = "\n".join(
        s.observation.stderr + "\n" + s.observation.stdout
        for s in session.steps[-3:]
    )
    if not recent_errs:
        return
    if not re.search(
        r'Traceback|File "|Error:|Exception:|AssertionError|\bFAILED\b|\bFAIL:|panic:|error\[E\d+\]|:\d+:',
        recent_errs,
    ):
        return
    if session._symbol_index is None:
        session._symbol_index = WorkspaceSymbolIndex(session.workspace)
    else:
        session._symbol_index.refresh()
    locator = SymbolLocator(session.workspace, index=session._symbol_index)
    locs = locator.locate_fault(recent_errs, max_candidates=3)
    if not locs:
        return
    sections.append("")
    sections.append("Fault Localization Hints (AST Symbol Locator):")
    for loc in locs:
        if not loc.is_test_file:
            sections.append(
                f"- Recommended target: '{loc.file_path}', symbol '{loc.symbol_name}' "
                f"(lines {loc.line_start}-{loc.line_end}, confidence {loc.confidence:.2f}). Reason: {loc.reason}"
            )

def _has_pytest_config(workspace: Path) -> bool:
    if any((workspace / rel).is_file() for rel in ("pytest.ini", "conftest.py", "tests/conftest.py")):
        return True
    for cfg in ("pyproject.toml", "setup.cfg", "tox.ini"):
        path = workspace / cfg
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")[:65536].lower()
        except OSError:
            continue
        if "[tool.pytest" in text or "[pytest]" in text:
            return True
    return False


def _prompt_command_example(session: Any) -> str:
    """Choose an example that reflects the scope and declared contracts."""
    read_only = session.execution_scope == ExecutionScope.READ_ONLY
    unittest_hint = _detect_workspace_unittest_hint(session.workspace)
    _, discovered_tests = _collect_workspace_manifest_paths(session.workspace, impl_limit=0, test_limit=1)
    use_unittest_cmd = not _sandbox_unavailable(session) and bool(unittest_hint)
    if read_only:
        cmd_example = '["ls"]'
    elif session.verifier_specs:
        cmd_example = json.dumps(list(session.verifier_specs[0].command))
    elif session.verifier_spec is not None:
        cmd_example = json.dumps(list(session.verifier_spec.command))
    elif use_unittest_cmd:
        cmd_example = '["python3", "-m", "unittest", "discover", "-s", "tests"]'
    elif "pytest" in session.unavailable_runners or not discovered_tests or not _has_pytest_config(session.workspace):
        cmd_example = '["<available validation command>", "<explicit scope arguments>"]'
    else:
        cmd_example = '["pytest", "-k", "..."]'
    return cmd_example

def _append_target_prompt_facts(session: Any, sections: list[str]) -> None:
    from onecode.kernel.terminal_progress import baseline_prompt_summary

    if session.verifier_spec is not None:
        sections.append("- Declared target verification: " + " ".join(session.verifier_spec.command)
                        + ". Partial tests are local evidence; completion requires current target verification.")
    if summary := baseline_prompt_summary(session):
        sections.extend(('', summary))

def _append_unresolved_prompt_obligations(session: Any, sections: list[str]) -> None:
    """Keep every unresolved identity visible even outside the recent trace window."""
    from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failures
    from onecode.kernel.verification_failure import step_verification_run

    if session.broken_exports:
        sections.append("Observed broken exports (required interface repair): " + json.dumps(session.broken_exports, ensure_ascii=False))
    if session.signature_drifts:
        sections.append("Observed public signature changes (review compatibility): " + json.dumps(session.signature_drifts, ensure_ascii=False))
    failures = _post_edit_operation_failures([
        step for step in session.steps if not _explicit_verifiers_resolve_failure(session, step)])
    if not failures:
        return
    sections.append("Unresolved execution obligations (same authority as the finish gate):")
    for step in failures:
        run = step_verification_run(step)
        if run is not None:
            identities = [item.test_id for item in run.outcomes if item.status != 'passed']
            sections.append(f"- T{step.turn_index} run={run.run_id}: " + json.dumps({
                'command': list(run.command), 'cwd': run.cwd, 'environment': run.environment_id,
                'not_passed': identities, 'complete': run.completed, 'errors': list(run.errors)}, ensure_ascii=False))
        else:
            obs = step.observation
            detail = format_failure_output(obs.stdout or obs.output, obs.stderr, max_chars=600)
            sections.append(f"- T{step.turn_index} {step.action.action_type} " + json.dumps({
                'command': list(step.action.command), 'path': step.action.path,
                'reason': obs.reason, 'exit_code': obs.exit_code,
                'detail': detail}, ensure_ascii=False))

def _append_regression_alerts(session: Any, sections: list[str], *,
                              restoration_view: Any = None) -> None:
    from onecode.kernel.terminal_restoration_view import build_restoration_view, regression_messages

    if restoration_view is None:
        restoration_view = build_restoration_view(session.steps, session._evidence_state, None)
    sections.extend(regression_messages(restoration_view))

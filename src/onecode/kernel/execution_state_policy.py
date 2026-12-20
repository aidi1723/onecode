"""Domain-neutral deterministic execution-state and outcome policy."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import math


@dataclass(frozen=True)
class ExecutionTransition:
    source_state: int
    target_state: int
    action: str
    reason_id: str | None


_ROWS = (
    (0, "discover", "evidence_gap"),
    (1, "checkpoint", "verification_required"),
    (2, "throttle", "resource_throttle"),
    (3, "accelerate", "normal_progress"),
    (4, "activate", "activation_required"),
    (5, "recover", "recovery_progress"),
    (6, "checkpoint", "verification_required"),
    (7, "accelerate", "normal_progress"),
    (8, "activate", "stalled_resource_activation"),
    (9, "activate", "activation_required"),
    (10, "recover", "recovery_progress"),
    (11, "checkpoint", "verification_required"),
    (12, "activate", "stalled_resource_activation"),
    (13, "accelerate", "normal_progress"),
    (14, "continue", None),
    (15, "checkpoint", "verification_required"),
    (16, "checkpoint", "verification_required"),
    (17, "checkpoint", "resumable_checkpoint"),
    (18, "activate", "activation_required"),
    (19, "recover", "recovery_progress"),
    (20, "checkpoint", "verification_required"),
    (21, "halt", "boundary_conflict"),
    (22, "checkpoint", "resumable_checkpoint"),
    (23, "recover", "recovery_progress"),
    (24, "recover", "recovery_progress"),
    (25, "prune", "scope_reduction"),
    (26, "accelerate", "normal_progress"),
    (27, "continue", None),
    (28, "recover", "recovery_progress"),
    (29, "checkpoint", "verification_required"),
    (30, "prune", "scope_reduction"),
    (39, "cooldown", "capacity_cooldown"),
    (32, "checkpoint", "executor_fault_checkpoint"),
    (33, "checkpoint", "verification_required"),
    (34, "throttle", "resource_throttle"),
    (35, "accelerate", "normal_progress"),
    (36, "activate", "activation_required"),
    (37, "recover", "recovery_progress"),
    (38, "checkpoint", "verification_required"),
    (39, "accelerate", "normal_progress"),
    (40, "halt", "safety_boundary"),
    (41, "halt", "safety_boundary"),
    (42, "halt", "safety_boundary"),
    (40, "halt", "safety_policy_halt"),
    (44, "halt", "safety_boundary"),
    (45, "halt", "safety_boundary"),
    (46, "halt", "safety_boundary"),
    (40, "halt", "safety_policy_halt"),
    (48, "activate", "stalled_resource_activation"),
    (49, "continue", None),
    (50, "recover", "recovery_progress"),
    (51, "checkpoint", "verification_required"),
    (52, "activate", "stalled_resource_activation"),
    (53, "accelerate", "normal_progress"),
    (54, "continue", None),
    (39, "cooldown", "capacity_cooldown"),
    (56, "recover", "recovery_progress"),
    (57, "prune", "scope_reduction"),
    (58, "accelerate", "normal_progress"),
    (35, "cooldown", "capacity_cooldown"),
    (60, "recover", "recovery_progress"),
    (37, "cooldown", "capacity_cooldown"),
    (38, "cooldown", "capacity_cooldown"),
    (39, "cooldown", "capacity_cooldown"),
)

STATE_COUNT = 64
FAIL_CLOSED_STATE = 40
COMPLETION_STATE = 63
SKIPPED_STATE = 59
SOFT_MISS_STATE = 0
TIMEOUT_STATE = 17
EXECUTION_FAULT_STATE = 32
RECOVERABLE_ACTIONS = frozenset({"halt", "checkpoint", "discover"})
LOW_CAPACITY_STATES = frozenset({5, 8, 10, 12, 19, 21, 23, 25, 30, 37, 43, 47, 48, 50, 52, 57, 62})
OBSERVATION_ACTIONS = frozenset({
    "read_text", "list_files", "search_text", "glob_files", "git_status", "git_diff", "outline",
})
RESTRICTED_ACTIONS = frozenset({"throttle", "prune", "halt", "checkpoint", "cooldown", "discover"})
VALID_ACTIONS = frozenset({
    "continue", "accelerate", "recover", "activate", "cooldown",
    "throttle", "prune", "checkpoint", "discover", "halt",
})
KNOWN_ACTIONS = VALID_ACTIONS

REASON_LABELS = {
    "evidence_gap": "evidence_gap",
    "verification_required": "verification_required",
    "resource_throttle": "resource_throttle",
    "normal_progress": "normal_progress",
    "activation_required": "activation_required",
    "recovery_progress": "recovery_progress",
    "stalled_resource_activation": "stalled_resource_activation",
    "resumable_checkpoint": "resumable_checkpoint",
    "boundary_conflict": "boundary_conflict",
    "scope_reduction": "scope_reduction",
    "executor_fault_checkpoint": "executor_fault_checkpoint",
    "capacity_cooldown": "capacity_cooldown",
    "safety_boundary": "safety_boundary",
    "safety_policy_halt": "safety_policy_halt",
}

LEGACY_REASON_BY_ID = REASON_LABELS

SOVEREIGNTY_REASONS = frozenset({
    "sovereignty_breach", "permission_denied", "preset_test_immutable",
    "workspace_escape_denied", "control_plane_protected", "sensitive_read_denied",
    "workspace_destruction_detected", "sys_path_hijack_detected",
    "catastrophic_command_denied", "destructive_command_denied", "scope_violation",
    "invalid_execution_scope", "image_identity_drift",
})
POLICY_HALT_REASONS = frozenset({
    "malformed_input", "oversized_input", "resource_budget_exceeded", "time_budget_exceeded",
    "repeated_action", "repeated_unproven_test_command", "approval_required", "approval_rejected",
    "approval_denied", "user_rejected_diff", "no_progress", "no_actionable_plan",
    "dependencies_not_met", "stagnation_loop", "exploration_budget_exhausted", "stagnation_halt",
    "turn_limit_exhausted", "context_limit_exceeded", "regime_shift_recheck_required",
    "repeated_read", "repeated_locate_stall", "read_to_patch_gate", "read_projection_limited",
    "target_verification_required", "unmodified_workspace", "failing_verification_tests",
    "verifier_empty_or_aborted", "execution_bandwidth_zero", "sha256_mismatch",
})
TIMEOUT_REASONS = frozenset({
    "http_timeout", "verifier_timeout", "model_provider_timeout", "image_platform_mismatch",
})
SOFT_MISS_REASONS = frozenset({
    "search_miss", "path_not_found", "read_target_not_file", "list_target_not_found", "safe_read_skip",
})
EXECUTION_FAULT_REASONS = frozenset({
    "command_timeout", "command_execution_error", "action_exception", "run_exception", "tool_not_found",
    "tool_failed", "sandbox_required", "docker_not_found", "docker_daemon_unavailable",
    "interpreter_not_found", "test_runner_unavailable", "provider_error", "protocol_error", "read_error",
    "write_failed", "patch_failed", "patch_mismatch", "patch_compile_error", "patch_search_not_found",
    "patch_search_ambiguous", "empty_file", "range_out_of_bounds", "file_not_found", "symbol_not_found",
    "patch_target_not_found", "broken_syntax_contract", "broken_export_contract", "undefined_symbol_contract",
    "syntax_regression_forces_single_step_rollback", "host_verifier_not_found",
})
INVALID_PLAN_REASONS = frozenset({
    "invalid_intent", "invalid_model_plan", "model_provider_error", "repair_plan_must_use_patches_only",
    "verifier_failed", "verifier_incomplete_tests", "unittest_guard_unsupported", "parse_failure",
    "output_truncated", "output_missing_content", "output_incomplete", "invalid_action",
    "unknown_action_type", "empty_command", "empty_path", "empty_patch", "missing_symbol_name",
    "nominal_actual_alignment_mismatch", "unproven_test_path_command",
})
COMPLETION_REASONS = frozenset({"agent_finished"})
SELF_AUDIT_REASONS = frozenset({"self_audit_check_failed"})
SCHEDULED_OUTCOME_STATES = {
    "evidence_gap": 0,
    "resource_throttle": 2,
    "verification_required": 1,
    "capacity_cooldown": 63,
    "safety_policy_halt": 47,
    "safety_boundary": 40,
    "boundary_conflict": 21,
    "scope_reduction": 25,
    "resumable_checkpoint": 17,
    "executor_fault_checkpoint": 32,
    "stalled_resource_activation": 12,
    "normal_progress": 3,
    "recovery_progress": 5,
    "activation_required": 4,
}
STEP_RECOVERABLE_TOOL_REASONS = frozenset({
    "test_runner_unavailable", "unproven_test_path_command", "patch_compile_error", "patch_mismatch",
    "patch_failed", "patch_target_not_found", "patch_search_not_found", "patch_search_ambiguous",
    "empty_file", "range_out_of_bounds", "empty_path", "empty_patch", "empty_command", "missing_symbol_name",
    "file_not_found", "symbol_not_found", "read_error", "write_failed", "command_execution_error",
    "command_timeout", "tool_not_found", "tool_failed", "invalid_action", "unknown_action_type",
    "parse_failure", "output_truncated", "output_missing_content", "output_incomplete", "broken_syntax_contract",
    "broken_export_contract", "undefined_symbol_contract", "syntax_regression_forces_single_step_rollback",
    "nominal_actual_alignment_mismatch", "search_miss", "path_not_found", "read_target_not_file",
    "list_target_not_found", "safe_read_skip",
})

ENTROPY_THRESHOLD = 0.5
ROLLBACK_STATE = 0b010001
_STATE_ENERGY = (
    1.85, 1.416666666667, 1.116666666667, 0.433333333333, 0.866666666667, 1.333333333333, 1.083333333333, 0.1,
    1.866666666667, 0.533333333333, 1.333333333333, 0.75, 1.533333333333, 0.1, 0.0, 1.083333333333,
    1.416666666667, 1.083333333333, 0.533333333333, 1.0, 1.083333333333, 2.0, 0.75, 1.333333333333,
    0.333333333333, 1.55, 0.1, 0.333333333333, 0.0, 1.083333333333, 1.883333333333, 1.016666666667,
    1.416666666667, 1.083333333333, 0.783333333333, 0.1, 0.533333333333, 1.0, 0.75, 0.433333333333,
    1.333333333333, 1.0, 1.0, 2.333333333333, 1.0, 1.333333333333, 1.333333333333, 2.666666666667,
    1.533333333333, 0.0, 1.0, 1.083333333333, 1.2, 0.433333333333, 0.333333333333, 1.016666666667,
    0.0, 1.883333333333, 0.433333333333, 1.016666666667, 0.333333333333, 1.016666666667, 2.016666666667, 1.35,
)


def state_energy(status_code: int) -> float:
    return _STATE_ENERGY[status_code & 0b111111]


def transition_for_state(state: int) -> ExecutionTransition:
    if isinstance(state, bool) or not isinstance(state, int) or not 0 <= state < STATE_COUNT:
        raise ValueError(f"invalid execution state: {state!r}")
    target, action, reason_id = _ROWS[state]
    return ExecutionTransition(state, target, action, reason_id)


def transition_table_digest() -> str:
    rows = "\n".join(
        f"{source}:{source}:{target}:{action}:{action_reason(reason_id) or ''}"
        for source, (target, action, reason_id) in enumerate(_ROWS)
    )
    return hashlib.sha256(rows.encode("utf-8")).hexdigest()


def table_validation_errors() -> list[str]:
    errors: list[str] = []
    if len(_ROWS) != STATE_COUNT:
        errors.append(f"expected {STATE_COUNT} transition rows, got {len(_ROWS)}")
    for source, row in enumerate(_ROWS):
        if len(row) != 3:
            errors.append(f"row {source} must contain target, action, reason")
            continue
        target, action, reason_id = row
        if not isinstance(target, int) or isinstance(target, bool) or not 0 <= target < STATE_COUNT:
            errors.append(f"row {source} has invalid target {target!r}")
        if action not in VALID_ACTIONS:
            errors.append(f"row {source} has invalid action {action!r}")
        if reason_id is not None and reason_id not in REASON_LABELS:
            errors.append(f"row {source} has unknown reason id {reason_id!r}")
    return errors


def known_outcome_reasons() -> frozenset[str]:
    return frozenset().union(
        SOVEREIGNTY_REASONS, POLICY_HALT_REASONS, TIMEOUT_REASONS, SOFT_MISS_REASONS,
        EXECUTION_FAULT_REASONS, INVALID_PLAN_REASONS, COMPLETION_REASONS, SELF_AUDIT_REASONS,
        frozenset(SCHEDULED_OUTCOME_STATES),
    )


def unclassified_outcome_reasons(reasons: Iterable[object]) -> list[str]:
    known = known_outcome_reasons()
    return sorted({reason for reason in reasons if isinstance(reason, str) and reason not in known})


def classify_outcome(status: str, reason: str | None) -> int:
    if reason in SOVEREIGNTY_REASONS or reason in POLICY_HALT_REASONS:
        return FAIL_CLOSED_STATE
    if reason in TIMEOUT_REASONS:
        return TIMEOUT_STATE
    if reason in SOFT_MISS_REASONS:
        return SOFT_MISS_STATE
    if reason in EXECUTION_FAULT_REASONS:
        return EXECUTION_FAULT_STATE
    if reason in INVALID_PLAN_REASONS or reason in SELF_AUDIT_REASONS:
        return FAIL_CLOSED_STATE
    if reason in COMPLETION_REASONS:
        return COMPLETION_STATE
    if reason in SCHEDULED_OUTCOME_STATES:
        return SCHEDULED_OUTCOME_STATES[reason]
    if status == "skipped":
        return SKIPPED_STATE
    if status == "completed":
        return COMPLETION_STATE
    return FAIL_CLOSED_STATE


def classify_outcome_checked(status: str, reason: str | None) -> tuple[int, bool]:
    if reason is not None and reason not in known_outcome_reasons():
        return FAIL_CLOSED_STATE, False
    return classify_outcome(status, reason), True


def classify_resume_audit(status: str, reason: str | None) -> int:
    if status == "ready":
        return SKIPPED_STATE
    if reason == "path_outside_workspace":
        return FAIL_CLOSED_STATE
    if reason in {"malformed_manifest", "invalid_checkpoint_evidence", "checkpoint_sha_mismatch"}:
        return FAIL_CLOSED_STATE
    if reason in {"missing_file", "sha256_mismatch"}:
        return TIMEOUT_STATE
    return FAIL_CLOSED_STATE


def classify_skill_context(status: str, reason: str | None) -> int:
    if status == "blocked" or reason in {"unsafe_executable_skill", "outside_project"}:
        return FAIL_CLOSED_STATE
    if status == "warning" or reason in {"invalid_manifest", "duplicate_name"}:
        return 20
    if status == "ok":
        return TIMEOUT_STATE
    return FAIL_CLOSED_STATE


def dispatch_decision(action: str) -> str:
    return "stop" if action in RECOVERABLE_ACTIONS else "continue"


def process_exit_code(status: str, reason: str | None) -> int:
    if status in {"halted", "denied"}:
        return 1
    transition = transition_for_state(classify_outcome(status, reason))
    return 1 if dispatch_decision(transition.action) == "stop" else 0


def aggregate_state(states: list[int]) -> int:
    if not states:
        return 0
    outer = 0
    inner = 0b111
    for state in states:
        normalized = state & 0b111111
        outer |= (normalized >> 3) & 0b111
        inner &= normalized & 0b111
    return (outer << 3) | inner


def entropy_regulated_state(states: list[int]) -> dict[str, float | int | str]:
    if not states:
        entropy = 0.0
        polarity = -1.0
    else:
        total_bits = 6 * len(states)
        active_count = sum((state & 0b111111).bit_count() for state in states)
        p1 = active_count / total_bits
        p0 = 1.0 - p1
        entropy = sum(-probability * math.log2(probability) for probability in (p0, p1) if probability > 0.0)
        polarity = (active_count - (total_bits / 2)) / (total_bits / 2)
    if entropy < ENTROPY_THRESHOLD and polarity <= 0:
        return {
            "status_code": ROLLBACK_STATE,
            "decision": "rollback_negative_polarity",
            "reason": "entropy_negative_polarity_rollback",
            "entropy": entropy,
            "threshold": ENTROPY_THRESHOLD,
        }
    return {
        "status_code": aggregate_state(states),
        "decision": "accept_positive_polarity" if entropy < ENTROPY_THRESHOLD else "accept",
        "entropy": entropy,
        "threshold": ENTROPY_THRESHOLD,
    }


def is_degraded_state(state: int) -> bool:
    normalized = int(state) & 0b111111
    return normalized in {0, 32} or (normalized & 0b000111) != 0 or _STATE_ENERGY[normalized] > 1.60


def action_ruling(state: int, action_type: str) -> dict[str, int | str | None]:
    transition = transition_for_state(state)
    progress_action = transition.action in {"accelerate", "recover", "activate", "continue"}
    if transition.action in RESTRICTED_ACTIONS:
        outcome = "refuse"
        reason_id = transition.reason_id or transition.action
    elif state in LOW_CAPACITY_STATES and not progress_action:
        outcome = "refuse"
        reason_id = "zero_execution_capacity"
    else:
        outcome = "write"
        reason_id = None

    if action_type in OBSERVATION_ACTIONS and (
        outcome == "write" or transition.action in {"discover", "cooldown"}
    ):
        outcome = "allow"
        reason_id = None
    elif outcome == "refuse":
        pass
    elif action_type in OBSERVATION_ACTIONS:
        outcome = "allow"
        reason_id = None

    return {
        "state": state,
        "action_type": action_type,
        "transition_action": transition.action,
        "transition_reason_id": transition.reason_id,
        "execution_capacity": 0 if state in LOW_CAPACITY_STATES else 1,
        "outcome": outcome,
        "reason_id": reason_id,
    }


def action_reason(reason_id: str | None) -> str | None:
    if reason_id is None:
        return None
    if reason_id == "zero_execution_capacity":
        return "execution_bandwidth_zero"
    return REASON_LABELS.get(reason_id, reason_id)


def legacy_action_reason(reason_id: str | None) -> str | None:
    return action_reason(reason_id)


def is_valid_state_code(value: str) -> bool:
    return len(value) == 6 and all(char in "01" for char in value)

"""Neutral test adapter delegating to execution_state_policy and state_evidence."""
from __future__ import annotations

from onecode.kernel import execution_state_policy as _esp
from onecode.kernel import line_dynamics as _ld
from onecode.kernel import outcome_policy as _op
from onecode.kernel import state_evidence as _se


class StatePolicy:
    """Thin neutral namespace for tests exercising the 64-state Q6 policy."""

    P000 = 0
    P001 = 1
    P010 = 2
    P011 = 3
    P100 = 4
    P101 = 5
    P110 = 6
    P111 = 7

    ENTROPY_THRESHOLD = _esp.ENTROPY_THRESHOLD
    SOVEREIGNTY_REASONS = _esp.SOVEREIGNTY_REASONS
    POLICY_HALT_REASONS = _esp.POLICY_HALT_REASONS
    TIMEOUT_REASONS = _esp.TIMEOUT_REASONS
    SOFT_MISS_REASONS = _esp.SOFT_MISS_REASONS
    EXECUTION_FAULT_REASONS = _esp.EXECUTION_FAULT_REASONS
    INVALID_PLAN_REASONS = _esp.INVALID_PLAN_REASONS
    COMPLETION_REASONS = _esp.COMPLETION_REASONS
    SELF_AUDIT_REASONS = _esp.SELF_AUDIT_REASONS
    STEP_RECOVERABLE_TOOL_REASONS = _esp.STEP_RECOVERABLE_TOOL_REASONS

    @staticmethod
    def compute_status(outer: int, inner: int) -> int:
        return ((outer & 7) << 3) | (inner & 7)

    @staticmethod
    def transition(status_code: int):
        return _op.transition_for_code(status_code)

    @staticmethod
    def classify_outcome(status: str | None, reason: str | None = None) -> int:
        return _esp.classify_outcome(status or "", reason)

    @staticmethod
    def classify_resume_audit(audit_status: str | None, reason: str | None = None) -> int:
        return _esp.classify_resume_audit(audit_status or "", reason)

    @staticmethod
    def aggregate_status(statuses: list[int] | tuple[int, ...]) -> int:
        return _esp.aggregate_state(list(statuses))

    @staticmethod
    def action_ruling(status_code: int, action_type: str = "write_text"):
        ruling = dict(_esp.action_ruling(status_code, action_type))
        ruling["reason"] = _esp.action_reason(ruling.get("reason_id"))  # type: ignore[arg-type]
        return ruling

    @staticmethod
    def balance_mutation_evidence(before: int, after: int):
        return _se.mutation_evidence(before, after)

    @staticmethod
    def transition_table_digest() -> str:
        return _esp.transition_table_digest()

    @staticmethod
    def transition_invariant_violations() -> list[str]:
        return _esp.table_validation_errors()

    @staticmethod
    def known_outcome_reasons() -> frozenset[str]:
        return _esp.known_outcome_reasons()

    @staticmethod
    def unclassified_outcome_reasons(reasons):
        return _esp.unclassified_outcome_reasons(reasons)

    @staticmethod
    def entropy_regulated_status(scores):
        return _esp.entropy_regulated_state(scores)

    @staticmethod
    def lyapunov_energy(status_code: int) -> float:
        return _esp.state_energy(status_code)

    @staticmethod
    def line_dynamics(status_code: int, previous_status_code: int | None = None):
        return _ld.state_dynamics_profile(status_code, previous_status_code=previous_status_code)

    @staticmethod
    def next_remediation_step(status_code: int, *, confidence=None, evidence=None, verifier_available: bool = True):
        from onecode.kernel.projection_diagnostics import evidence_remediation_step

        del confidence
        return evidence_remediation_step(status_code, evidence or {}, verifier_available=verifier_available)

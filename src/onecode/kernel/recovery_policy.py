from __future__ import annotations

from dataclasses import dataclass, field

from onecode.kernel.execution_state_policy import (
    dispatch_decision,
    action_reason,
    transition_for_state,
)
from onecode.kernel.runtime_telemetry import compute_damping_factor


SCENARIO_ACTIONS = {
    "trace_flush_failure": "repair",
    "verifier_failure": "repair",
    "resume_conflict": "inspect",
    "sandbox_failure": "reconfigure",
    "provider_failure": "retry_once",
    "config_partial_invalid": "inspect",
    "project_context_invalid": "inspect",
}

MAX_ATTEMPTS = 2


@dataclass
class RecoveryContext:
    attempts: dict[str, int] = field(default_factory=dict)

    def record_attempt(self, scenario: str, *, success: bool, status_code: int | None = None) -> dict:
        attempt_count = self.attempts.get(scenario, 0) + 1
        self.attempts[scenario] = attempt_count

        if success:
            state = "succeeded"
            recommended_action = "inspect"
        elif attempt_count >= MAX_ATTEMPTS:
            state = "exhausted"
            recommended_action = "halt"
        else:
            state = "failed"
            recommended_action = None

        return recovery_status(
            scenario,
            attempted=True,
            attempt_count=attempt_count,
            state=state,
            recommended_action=recommended_action,
            status_code=status_code,
        )


def recovery_status(
    scenario: str,
    *,
    attempted: bool = False,
    attempt_count: int = 0,
    state: str = "queued",
    recommended_action: str | None = None,
    turn_number: int = 1,
    status_code: int | None = None,
) -> dict:
    resolved_action = recommended_action or SCENARIO_ACTIONS.get(scenario, "inspect")
    resolved_status_code = status_code if status_code is not None else _status_code(state, resolved_action)
    transition = transition_for_state(resolved_status_code)
    transition_reason = action_reason(transition.reason_id)
    damping_factor = compute_damping_factor(attempt_count)

    payload = {
        "scenario": scenario,
        "status": "advisory_only",
        "attempted": attempted,
        "attempt_count": attempt_count,
        "attempts_remaining": max(MAX_ATTEMPTS - attempt_count, 0),
        "retry_limit": MAX_ATTEMPTS,
        "state": state,
        "recommended_action": resolved_action,
        "damping_factor": damping_factor,
        "relief_effective": True,
        "domain_class": "safety",
        "load_balance_state": _balance_pressure(resolved_status_code),
        "status_code": resolved_status_code,
        "transition_action": transition.action,
        "transition_reason": transition_reason,
        "dispatch_decision": dispatch_decision(transition.action),
    }
    return payload


def _status_code(state: str, recommended_action: str) -> int:
    if state == "exhausted" or recommended_action == "halt":
        return 0b101000
    if state == "succeeded":
        return 0b101100
    return 0b101010


def _balance_pressure(status_code: int) -> str:
    yang_count = (status_code & 0b111111).bit_count()
    if yang_count >= 5:
        return "cooldown"
    if yang_count <= 2:
        return "activate"
    return "stable"

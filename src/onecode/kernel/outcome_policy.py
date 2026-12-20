"""Runtime decisions used by the runner."""

from onecode.kernel.core_state_policy import StateTransition
from onecode.kernel import execution_state_policy


def ready_asset_should_skip() -> bool:
    ready_state = execution_state_policy.classify_outcome("skipped", None)
    inner_state = ready_state & 0b111
    outer_state = (ready_state >> 3) & 0b111
    return inner_state == 0b011 and outer_state != 0b101


def transition_for_result(status: str, reason: str | None) -> StateTransition:
    return transition_for_code(execution_state_policy.classify_outcome(status, reason))


def transition_for_code(status_code: int) -> StateTransition:
    decision = execution_state_policy.transition_for_state(status_code & 0b111111)
    return StateTransition(
        status_code=decision.target_state,
        action=decision.action,
        reason=execution_state_policy.action_reason(decision.reason_id),
        source_status_code=decision.source_state,
    )


_BALANCE_BY_ACTIVE_BITS = ("all_low", "low_biased", "low_biased", "balanced", "balanced", "high_biased", "all_high")
_PHASE_BY_GROUP = (0, 3, 2, 1, 0, 4, 3, 1)
_RELATION_BY_OFFSET = ("same", "generates", "controls", "controlled_by", "generated_by")


def _schedule_telemetry(status_code: int) -> dict[str, object]:
    """Retain P6 schedule labels without importing the optional presentation layer."""
    state = status_code & 63
    source = _PHASE_BY_GROUP[state >> 3]
    target = _PHASE_BY_GROUP[state & 7]
    return {
        "balance": _BALANCE_BY_ACTIVE_BITS[state.bit_count()],
        "cross_relation": _RELATION_BY_OFFSET[(target - source) % 5],
    }


def agent_cycle_decision(status: str, reason: str | None) -> dict[str, object]:
    """Interpret one tool outcome for the multi-turn agent cycle.

    The state and dispatch values stay on the single-run rules. ``cycle``
    is the shell reading of that same transition: discover continues with
    read-only tools instead of ending the turn.
    """
    transition = transition_for_result(status, reason)
    dispatch = execution_state_policy.dispatch_decision(transition.action)
    if transition.action in {"halt", "throttle", "prune"}:
        cycle = "stop"
    elif transition.action == "checkpoint":
        cycle = "verify"
    elif transition.action == "discover":
        cycle = "read_only_continue"
    elif dispatch == "continue":
        cycle = "model_continue"
    else:
        cycle = "stop"
    schedule_telemetry = _schedule_telemetry(transition.decision_status_code)
    return {
        "status_code": transition.decision_status_code,
        "next_status_code": transition.status_code,
        "transition_action": transition.action,
        "transition_reason": transition.reason,
        "dispatch": dispatch,
        "cycle": cycle,
        "balance": schedule_telemetry["balance"],
        "cross_relation": schedule_telemetry["cross_relation"],
        "schedule_action": transition.action,
        "schedule_reason": transition.reason,
    }


def agent_cycle_decision_for_tool(status: str, reason: str | None, *, retryable: bool = False) -> dict[str, object]:
    """Tool-level 429 and 503 stay on the observation. They are not a run timeout."""
    if retryable:
        return agent_cycle_decision("completed", None)
    return agent_cycle_decision(status, reason)

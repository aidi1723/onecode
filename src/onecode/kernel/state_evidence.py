"""Domain-neutral execution state evidence and bit-level mutation records."""
from typing import Any

from onecode.kernel.execution_state_policy import (
    COMPLETION_STATE,
    EXECUTION_FAULT_STATE,
    FAIL_CLOSED_STATE,
    SKIPPED_STATE,
    SOFT_MISS_STATE,
    TIMEOUT_STATE,
    dispatch_decision,
)
from onecode.kernel.outcome_policy import transition_for_code
from onecode.kernel.rule_schema import ACTIVE_RULE_SCHEMA


_EVENT_TARGETS = {
    "completed": COMPLETION_STATE,
    "write_completed": COMPLETION_STATE,
    "patch_completed": COMPLETION_STATE,
    "skipped": SKIPPED_STATE,
    "resumed_asset_ready": SKIPPED_STATE,
    "http_timeout": TIMEOUT_STATE,
    "network_timeout": TIMEOUT_STATE,
    "action_exception": EXECUTION_FAULT_STATE,
    "run_exception": EXECUTION_FAULT_STATE,
    "local_executor_fault": EXECUTION_FAULT_STATE,
    "sovereignty_breach": FAIL_CLOSED_STATE,
    "permission_denied": FAIL_CLOSED_STATE,
    "invalid_intent": FAIL_CLOSED_STATE,
}


def balance_mask(status_code: int) -> int:
    state = status_code & 63
    active = state.bit_count()
    if active > 4:
        return 1 << (state.bit_length() - 1)
    if active < 2:
        inactive = state ^ 63
        return inactive & -inactive
    return 0


def balanced_event(status_code: int, event: str) -> int:
    return _EVENT_TARGETS.get(event, SOFT_MISS_STATE) ^ balance_mask(status_code)


def adjacency_balance(status_code: int) -> dict[str, Any]:
    pairs = [(status_code >> offset) & 3 for offset in range(5)]
    if pairs.count(3) > pairs.count(1) + pairs.count(2):
        return {"decision": "overflow", "change_mask": 32, "reason": "high_pair_density_overflow"}
    return {"decision": "stable", "change_mask": 0, "reason": None}


def _state_snapshot(status_code: int) -> dict[str, Any]:
    transition = transition_for_code(status_code)
    return {
        "status_code": transition.decision_status_code,
        "binary": format(transition.decision_status_code, "06b"),
        "transition": {
            "status_code": transition.status_code,
            "action": transition.action,
            "reason": transition.reason,
        },
        "dispatch_decision": dispatch_decision(transition.action),
    }


def execution_profile(status_code: int) -> dict[str, Any]:
    return {"profile_format": "execution_v2", "rule_schema": ACTIVE_RULE_SCHEMA, **_state_snapshot(status_code)}


def changed_bits(previous: int | None, current: int) -> list[int]:
    if previous is None:
        return []
    return [offset for offset in range(6) if (previous ^ current) & (1 << offset)]


def changed_bands(changed: list[int]) -> list[str]:
    return [name for index, name in enumerate(("low", "mid", "high")) if any(bit // 2 == index for bit in changed)]


def mutation_evidence(before: int, after: int) -> dict[str, Any]:
    changed = changed_bits(before, after)
    return {
        "evidence_version": 2,
        "rule_schema": ACTIVE_RULE_SCHEMA,
        "mutation": {
            "before": before & 63,
            "after": after & 63,
            "changed_bits": changed,
            "change_count": len(changed),
            "changed_bands": changed_bands(changed),
        },
        "before": _state_snapshot(before),
        "after": _state_snapshot(after),
    }

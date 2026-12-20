from __future__ import annotations

from pathlib import Path
from typing import Any

from onecode.kernel.checkpoint import write_checkpoint, write_ledger
from onecode.kernel.context import create_context
from onecode.kernel.core_state_policy import COMPLETE
from onecode.kernel.execution_state_policy import classify_outcome, entropy_regulated_state
from onecode.kernel.outcome_policy import transition_for_code
from onecode.kernel import state_evidence
from onecode.kernel.rule_schema import ACTIVE_RULE_SCHEMA
from onecode.kernel.state_records import public_state_record
from onecode.kernel.trace import TraceEvent, write_trace_event


def single_balance_mutation_summary(balance_mutation: dict[str, object]) -> dict[str, object]:
    mutation = balance_mutation["mutation"]
    return {
        "asset_count": 1,
        "changed_asset_count": 1 if mutation["change_count"] > 0 else 0,  # type: ignore
        "total_changed_line_count": mutation["change_count"],  # type: ignore
        "changed_bands": mutation["changed_bands"],  # type: ignore
        "latest_before_status_code": mutation["before"],  # type: ignore
        "latest_after_status_code": mutation["after"],  # type: ignore
    }


def _single_asset_evidence(
    *,
    status: str,
    partial: bool,
    reason: str | None,
    decision: str,
    intent_type: str,
    raw_status_code: int,
    balanced_status_code: int,
    balance_mask: int,
    balanced_transition: Any,
    balance_mutation: dict[str, Any],
    four_symbol_balance: dict[str, Any],
    payload: dict[str, Any],
    state_transition: Any,
    state_profile: dict[str, Any],
) -> dict[str, Any]:
    reason_value = four_symbol_balance.get("reason")
    return {
        "index": 1,
        "rule_schema": ACTIVE_RULE_SCHEMA,
        "status": status,
        "partial": partial,
        "reason": reason,
        "decision": decision,
        "intent_type": intent_type,
        "duration_ms": 0,
        "raw_status_code": raw_status_code,
        "balanced_status_code": balanced_status_code,
        "balance_mask": balance_mask,
        "balance_action": balanced_transition.action,
        "balance_mutation": balance_mutation,
        "four_symbol_decision": str(four_symbol_balance["decision"]),
        "four_symbol_change_mask": int(four_symbol_balance["change_mask"]),
        "four_symbol_reason": reason_value if isinstance(reason_value, str) else None,
        "payload": payload,
        "raw_payload": payload,
        "resumed": False,
        "status_code": state_transition.decision_status_code,
        "next_status_code": state_transition.status_code,
        "transition_action": state_transition.action,
        "transition_reason": state_transition.reason,
        "state_profile": state_profile,
    }


def finalize_run_event(
    task: str,
    workspace: Path,
    run_id: str,
    intent_type: str,
    status: str,
    payload: dict[str, Any] | None = None,
    partial: bool = False,
    reason: str | None = None,
    decision: str = "allowed",
    http_timeout_seconds: float = 60,
) -> dict[str, Any]:
    context = create_context(
        workspace_root=workspace,
        http_timeout_seconds=http_timeout_seconds,
        run_id=run_id,
        new_run=True,
    )
    trace_path = context.evidence_root / "trace.jsonl"
    event_payload = payload or {}
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=context.run_id,
            run_id=context.run_id,
            span_id="run",
            parent_span_id=None,
            event_type="run_started",
            status="started",
            payload={"task": task, "intent_type": intent_type},
        ),
    )

    raw_status_code = classify_outcome(status, reason)
    state_transition = transition_for_code(raw_status_code)
    decision_code = state_transition.decision_status_code
    carried_code = state_transition.status_code
    state_profile = state_evidence.execution_profile(decision_code)
    balanced_status_code = state_evidence.balanced_event(raw_status_code, reason or status)
    balance_mask = state_evidence.balance_mask(raw_status_code)
    balanced_transition = transition_for_code(balanced_status_code)
    balance_mutation = state_evidence.mutation_evidence(raw_status_code, balanced_status_code)
    mutation_summary = single_balance_mutation_summary(balance_mutation)
    four_symbol_balance = state_evidence.adjacency_balance(raw_status_code)
    run_control = entropy_regulated_state([raw_status_code])
    global_status_code = int(run_control["status_code"])
    global_transition = transition_for_code(global_status_code)
    run_control_payload = {
        "global_status_code": global_status_code,
        "global_transition_action": global_transition.action,
        "global_transition_reason": global_transition.reason,
        "global_entropy": run_control["entropy"],
        "global_entropy_decision": run_control["decision"],
        "global_entropy_reason": run_control.get("reason"),
    }
    write_checkpoint(
        context=context,
        payload=event_payload,
        next_state=COMPLETE,
        status=status,
        partial=partial,
        reason=reason,
        intent_type=intent_type,
        decision=decision,
        status_code=decision_code,
        next_status_code=carried_code,
        transition_action=state_transition.action,
        transition_reason=state_transition.reason,
        state_profile=state_profile,
        run_control=run_control_payload,
        balance_mutation_summary=mutation_summary,
    )
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=context.run_id,
            run_id=context.run_id,
            span_id="checkpoint-1",
            parent_span_id="run",
            event_type="checkpoint_written",
            status=status,
            payload={"intent_type": intent_type, "status": status},
        ),
    )
    completed_count = 1 if status == "completed" else 0
    skipped_count = 1 if status == "skipped" else 0
    failed_count = 1 if status in {"denied", "halted"} else 0
    result = {
        "run_id": context.run_id,
        "rule_schema": ACTIVE_RULE_SCHEMA,
        "status": status,
        "state": str(COMPLETE),
        "manifest_path": str(context.manifest_path),
        "ledger_path": str(context.evidence_root / "ledger.json"),
        "trace_id": context.run_id,
        "trace_path": str(trace_path),
        "partial": partial,
        "reason": reason,
        "decision": decision,
        "intent_type": intent_type,
        "payload": event_payload,
        "assets": [
            _single_asset_evidence(
                status=status,
                partial=partial,
                reason=reason,
                decision=decision,
                intent_type=intent_type,
                raw_status_code=raw_status_code,
                balanced_status_code=balanced_status_code,
                balance_mask=balance_mask,
                balanced_transition=balanced_transition,
                balance_mutation=balance_mutation,
                four_symbol_balance=four_symbol_balance,
                payload=event_payload,
                state_transition=state_transition,
                state_profile=state_profile,
            )
        ],
        "balance_mutation_summary": mutation_summary,
        "requested_count": 1,
        "completed_count": completed_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "global_status_code": global_status_code,
        "global_transition_action": global_transition.action,
        "global_transition_reason": global_transition.reason,
        "global_entropy": run_control["entropy"],
        "global_entropy_decision": run_control["decision"],
        "global_entropy_reason": run_control.get("reason"),
        "status_code": decision_code,
        "next_status_code": carried_code,
        "transition_action": state_transition.action,
        "transition_reason": state_transition.reason,
        "state_profile": state_profile,
    }
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=context.run_id,
            run_id=context.run_id,
            span_id="run",
            parent_span_id=None,
            event_type="run_completed",
            status=status,
            payload={
                "reason": reason,
                "requested_count": 1,
                "completed_count": completed_count,
                "skipped_count": skipped_count,
                "failed_count": failed_count,
            },
        ),
    )
    write_ledger(context, result)
    return public_state_record(result)

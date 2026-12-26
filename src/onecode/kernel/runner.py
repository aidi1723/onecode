import time
import hashlib
from pathlib import Path
from typing import Any

from onecode.kernel.action_intent import ActionIntent, ActionType
from onecode.kernel.checkpoint import atomic_write_json, utc_now_iso, validate_skill_selection, write_checkpoint, write_global_wal, write_ledger
from onecode.kernel.context import create_context
from onecode.kernel.core_state_policy import COMPLETE, StateTransition as StateTransition, delivery_decision
from onecode.kernel.execution_state_policy import classify_outcome, dispatch_decision, entropy_regulated_state
from onecode.kernel.outcome_policy import ready_asset_should_skip, transition_for_code, transition_for_result
from onecode.kernel import state_evidence
from onecode.kernel.rule_schema import ACTIVE_RULE_SCHEMA
from onecode.kernel.state_records import public_state_record
from onecode.kernel.logos_gate import LogosGate
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.patching import PatchIntent, commit_patch
from onecode.kernel.permission_matrix import Decision
from onecode.kernel.resumption import ReadyAsset, ResumeEvidenceError, normalize_asset_path
from onecode.kernel.skill_context import select_skill_evidence
from onecode.kernel.trace import TraceAggregator, TraceEvent, trace_evidence_metrics, write_trace_event
from onecode.kernel.wal import global_wal_evidence_metrics


RULE_DRIVEN_RESULT_FIELDS = {
    "assets",
    "balance_mutation_summary",
    "completed_count",
    "decision",
    "failed_count",
    "global_entropy",
    "global_entropy_decision",
    "global_entropy_reason",
    "global_status_code",
    "global_transition_action",
    "global_transition_reason",
    "state_profile",
    "next_status_code",
    "status_code",
    "next_status_code",
    "transition_action",
    "transition_reason",
    "state_profile",
    "state_schema_version",
    "intent_type",
    "ledger_path",
    "manifest_path",
    "partial",
    "payload",
    "reason",
    "rule_schema",
    "requested_count",
    "resumed",
    "resumed_from",
    "run_id",
    "sha256",
    "skill_selection",
    "skipped_count",
    "state",
    "status",
}
DEFAULT_MAX_TASK_CHARS = 100_000
DEFAULT_MAX_WRITE_BYTES = 5_000_000
DEFAULT_MAX_ACTIONS = 100
DEFAULT_MAX_TRACE_BYTES = 5_000_000
DEFAULT_MAX_RUN_SECONDS = 600.0
ERROR_MESSAGE_TAIL_LIMIT = 1024


def __getattr__(name: str) -> Any:
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def remove_empty_evidence_root(context: Any) -> None:
    checkpoints_root = context.evidence_root / "checkpoints"
    try:
        if checkpoints_root.exists():
            checkpoints_root.rmdir()
        context.evidence_root.rmdir()
    except OSError:
        return


def error_payload(exc: Exception) -> dict[str, str]:
    return {
        "error_type": type(exc).__name__,
        "error_message_tail": str(exc)[-ERROR_MESSAGE_TAIL_LIMIT:],
    }


def select_validated_skill_evidence(workspace: Path, task: str) -> dict[str, Any] | None:
    try:
        return validate_skill_selection(select_skill_evidence(workspace, task))
    except ValueError as exc:
        raise RuntimeError(f"invalid_skill_selection_evidence:{exc}") from exc


def halted_result(
    context: Any,
    *,
    reason: str,
    payload: dict[str, Any],
    trace_id: str | None = None,
    checkpoint_intent_type: str | None = None,
    write_checkpoint_evidence: bool = False,
    skill_selection: dict[str, Any] | None = None,
    resume_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ledger_path = context.evidence_root / "ledger.json"
    resolved_trace_id = trace_id or context.run_id
    trace_path = context.evidence_root / "trace.jsonl"
    status_code = classify_outcome("halted", reason)
    transition = transition_for_code(status_code)
    profile = state_evidence.execution_profile(status_code)
    if write_checkpoint_evidence:
        try:
            write_checkpoint(
                context=context,
                payload=payload,
                next_state=COMPLETE,
                status="halted",
                partial=True,
                reason=reason,
                intent_type=checkpoint_intent_type,
                decision="halted",
                status_code=status_code,
                transition_action=transition.action,
                transition_reason=transition.reason,
                state_profile=profile,
                skill_selection=skill_selection,
            )
        except OSError as checkpoint_exc:
            payload = {
                **payload,
                "checkpoint_write_error": error_payload(checkpoint_exc),
            }
    if not context.manifest_path.exists():
        delivery = delivery_decision(
            "halted",
            1 if write_checkpoint_evidence else 0,
            0,
            0,
            1,
        )
        manifest = {
            "manifest_schema_version": 1,
            "rule_schema": ACTIVE_RULE_SCHEMA,
            "run_id": context.run_id,
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "workspace_root": str(context.workspace_root),
            "current_state": str(COMPLETE),
            "status": "halted",
            "partial": True,
            "reason": reason,
            "delivery_status": delivery["delivery_status"],
            "next_action": delivery["next_action"],
            "resumed_from": context.resume_from_run_id,
            "checkpoints": [],
        }
        try:
            atomic_write_json(context.manifest_path, public_state_record(manifest))
        except OSError:
            pass
    else:
        delivery = delivery_decision(
            "halted",
            1 if write_checkpoint_evidence else 0,
            0,
            0,
            1,
        )
    result = {
        "run_id": context.run_id,
        "status": "halted",
        "delivery_status": delivery["delivery_status"],
        "next_action": delivery["next_action"],
        "rule_schema": ACTIVE_RULE_SCHEMA,
        "state": str(COMPLETE),
        "manifest_path": str(context.manifest_path),
        "ledger_path": str(ledger_path),
        "trace_id": resolved_trace_id,
        "trace_path": str(trace_path),
        "partial": True,
        "reason": reason,
        "decision": "halted",
        "intent_type": checkpoint_intent_type,
        "payload": payload,
        "resumed_from": context.resume_from_run_id,
        "resumed": False,
        "assets": [],
        "requested_count": 1 if write_checkpoint_evidence else 0,
        "completed_count": 0,
        "skipped_count": 0,
        "failed_count": 1 if write_checkpoint_evidence else 0,
        "global_status_code": status_code,
        "global_transition_action": transition.action,
        "global_transition_reason": transition.reason,
        "global_entropy": 0.0,
        "global_entropy_decision": "halt",
        "global_entropy_reason": reason,
        "status_code": status_code,
        "transition_action": transition.action,
        "transition_reason": transition.reason,
        "state_profile": profile,
        "dispatch_decision": dispatch_decision(transition.action),
        **(resume_evidence or {}),
    }
    if skill_selection is not None:
        result["skill_selection"] = skill_selection
    try:
        write_trace_event(
            trace_path,
            TraceEvent(
                trace_id=resolved_trace_id,
                run_id=context.run_id,
                span_id="run",
                parent_span_id=None,
                event_type="run_completed",
                status="halted",
                payload={
                    "reason": reason,
                    "requested_count": 1 if write_checkpoint_evidence else 0,
                    "completed_count": 0,
                    "skipped_count": 0,
                    "failed_count": 1 if write_checkpoint_evidence else 0,
                },
            ),
        )
    except OSError as trace_exc:
        result["trace_write_error"] = error_payload(trace_exc)
    try:
        write_ledger(context, result)
    except OSError as ledger_exc:
        result["ledger_write_error"] = error_payload(ledger_exc)
    return result


def validate_resource_budget(
    task: str,
    intents: list[ActionIntent],
    *,
    max_task_chars: int,
    max_write_bytes: int,
    max_actions: int,
    max_trace_bytes: int = DEFAULT_MAX_TRACE_BYTES,
) -> dict[str, Any] | None:
    if isinstance(max_task_chars, bool) or not isinstance(max_task_chars, int) or max_task_chars <= 0:
        raise ValueError("max_task_chars must be positive")
    if isinstance(max_write_bytes, bool) or not isinstance(max_write_bytes, int) or max_write_bytes <= 0:
        raise ValueError("max_write_bytes must be positive")
    if isinstance(max_actions, bool) or not isinstance(max_actions, int) or max_actions <= 0:
        raise ValueError("max_actions must be positive")
    if isinstance(max_trace_bytes, bool) or not isinstance(max_trace_bytes, int) or max_trace_bytes <= 0:
        raise ValueError("max_trace_bytes must be positive")
    if not isinstance(task, str):
        raise ValueError("task must be a string")
    if "\x00" in task:
        raise ValueError("task contains a null byte")
    if len(task) > max_task_chars:
        return {
            "budget": "max_task_chars",
            "actual": len(task),
            "limit": max_task_chars,
        }
    if len(intents) > max_actions:
        return {
            "budget": "max_actions",
            "actual": len(intents),
            "limit": max_actions,
        }
    for index, intent in enumerate(intents, start=1):
        content = intent.payload.get("content") if intent.action_type == ActionType.WRITE_TEXT else None
        if isinstance(content, str):
            content_bytes = len(content.encode("utf-8"))
            if content_bytes > max_write_bytes:
                return {
                    "budget": "max_write_bytes",
                    "actual": content_bytes,
                    "limit": max_write_bytes,
                    "index": index,
                    "path": intent.payload.get("path"),
                }
    return None


def trace_budget_breach(trace_path: Path, max_trace_bytes: int) -> dict[str, Any] | None:
    if isinstance(max_trace_bytes, bool) or not isinstance(max_trace_bytes, int) or max_trace_bytes <= 0:
        raise ValueError("max_trace_bytes must be positive")
    if not trace_path.exists():
        return None
    actual = trace_path.stat().st_size
    if actual <= max_trace_bytes:
        return None
    return {
        "budget": "max_trace_bytes",
        "actual": actual,
        "limit": max_trace_bytes,
    }


def run_deadline_breach(started_at: float, max_run_seconds: float) -> dict[str, Any] | None:
    if isinstance(max_run_seconds, bool) or not isinstance(max_run_seconds, (int, float)) or max_run_seconds <= 0:
        raise ValueError("max_run_seconds must be positive")
    elapsed = time.monotonic() - started_at
    if elapsed <= max_run_seconds:
        return None
    return {
        "budget": "max_run_seconds",
        "actual": elapsed,
        "limit": max_run_seconds,
    }


def safe_run_metadata(run_metadata: dict[str, Any] | None) -> dict[str, Any]:
    if run_metadata is None:
        return {}
    return {
        key: value
        for key, value in run_metadata.items()
        if key not in RULE_DRIVEN_RESULT_FIELDS
    }


def build_intent(
    intent_type: str,
    write_path: str | None,
    write_content: str | None,
    command: str | None,
    patch_path: str | None = None,
    search_block: str | None = None,
    replace_block: str | None = None,
) -> ActionIntent:
    if intent_type == "patch_text" or patch_path is not None or search_block is not None or replace_block is not None:
        if patch_path is None or search_block is None or replace_block is None:
            return ActionIntent.invalid_intent("patch_text")
        return ActionIntent.patch_text(patch_path, search_block, replace_block)
    if write_path is not None or write_content is not None:
        if write_path is None or write_content is None:
            return ActionIntent.invalid_intent("write_text")
        return ActionIntent.write_text(write_path or "", write_content or "")
    if intent_type == "bash_execution":
        return ActionIntent.bash_execution(command or "")
    if intent_type == "execute_pytest":
        return ActionIntent.execute_pytest(command or "tests")
    if intent_type == "noop":
        return ActionIntent.noop()
    return ActionIntent.invalid_intent(intent_type)


def parse_write_text(value: str) -> tuple[str, str]:
    path, separator, content = value.partition("=")
    if separator == "" or path == "":
        raise ValueError("--write-text must use PATH=CONTENT with a non-empty path")
    return path, content


def build_intents_from_plan_actions(plan_actions: list[dict[str, Any]]) -> list[ActionIntent]:
    intents = []
    for index, action in enumerate(plan_actions, start=1):
        if not isinstance(action, dict):
            raise ValueError(f"plan action {index} must be an object")
        action_type = action.get("action_type")
        if action_type == "write_text":
            intents.append(ActionIntent.write_text(action.get("path", ""), action.get("content", "")))
        elif action_type == "patch_text":
            path = action.get("path", "")
            search_block = action.get("search_block", "")
            replace_block = action.get("replace_block", "")
            if not all(isinstance(value, str) and value != "" for value in (path, search_block, replace_block)):
                intents.append(ActionIntent.invalid_intent("patch_text"))
            else:
                intents.append(ActionIntent.patch_text(path, search_block, replace_block))
        else:
            intents.append(ActionIntent.invalid_intent(str(action_type)))
    return intents


def build_intents(
    intent_type: str,
    write_path: str | None,
    write_content: str | None,
    command: str | None,
    write_texts: list[str] | None,
    patch_path: str | None = None,
    search_block: str | None = None,
    replace_block: str | None = None,
    plan_actions: list[dict[str, Any]] | None = None,
) -> list[ActionIntent]:
    if plan_actions is not None:
        return build_intents_from_plan_actions(plan_actions)
    if write_texts is not None:
        return [ActionIntent.write_text(*parse_write_text(write_text)) for write_text in write_texts]
    return [build_intent(intent_type, write_path, write_content, command, patch_path, search_block, replace_block)]


def ready_asset_for_intent(context: Any, intent: ActionIntent) -> ReadyAsset | None:
    if intent.action_type.value not in {"write_text", "patch_text"}:
        return None
    if context.resume_state is None:
        return None
    relative_path = normalize_asset_path(context.workspace_root, intent.payload["path"])
    ready_asset = context.resume_state.ready_assets.get(relative_path)
    if ready_asset is None:
        return None
    if ready_asset.intent_type != intent.action_type.value:
        return None
    if intent.action_type == ActionType.WRITE_TEXT:
        if hashlib.sha256(intent.payload["content"].encode("utf-8")).hexdigest() != ready_asset.sha256:
            return None
    else:
        if (hashlib.sha256(intent.payload["search_block"].encode("utf-8")).hexdigest() != ready_asset.search_block_sha256
                or hashlib.sha256(intent.payload["replace_block"].encode("utf-8")).hexdigest() != ready_asset.replace_block_sha256):
            return None
    try:
        # Resume state was loaded earlier. Bind reuse to bytes still present at
        # dispatch, through the same contained-read guard used by other tools.
        with PathGuard.open_read_target(context.workspace_root, intent.payload["path"]) as handle:
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
            current_sha256 = digest.hexdigest()
    except (OSError, ValueError, PathGuardError):
        return None
    if current_sha256 != ready_asset.sha256:
        return None
    return ready_asset


def should_skip_ready_asset(ready_asset: ReadyAsset | None, preflight: Any) -> bool:
    if ready_asset is None:
        return False
    if preflight.decision != Decision.ALLOWED:
        return False
    return ready_asset_should_skip()


def state_transition_for_result(gate_result: dict[str, Any]) -> StateTransition:
    return transition_for_result(gate_result["status"], gate_result["reason"])


def state_status_for_result(gate_result: dict[str, Any]) -> int:
    return state_transition_for_result(gate_result).status_code


def run_intent(
    task: str,
    context: Any,
    gate: LogosGate,
    intent: ActionIntent,
    simulated_action_seconds: float,
) -> tuple[dict[str, Any], Any]:
    preflight = gate.preflight(context, intent)
    ready_asset = ready_asset_for_intent(context, intent)

    if preflight.decision == Decision.DENIED:
        return {
            "status": "denied",
            "partial": False,
            "reason": preflight.reason,
            "payload": preflight.to_dict(),
        }, preflight
    if preflight.decision == Decision.HALTED:
        return {
            "status": "halted",
            "partial": True,
            "reason": preflight.reason,
            "payload": preflight.to_dict(),
        }, preflight
    if should_skip_ready_asset(ready_asset, preflight):
        return {
            "status": "skipped",
            "partial": False,
            "reason": "resumed_asset_ready",
            "payload": {
                "path": ready_asset.path,  # type: ignore
                "sha256": ready_asset.sha256,  # type: ignore
                "source_run_id": ready_asset.source_run_id,  # type: ignore
                "source_turn_index": ready_asset.source_turn_index,  # type: ignore
                **({
                    "post_sha256": ready_asset.sha256,
                    "search_block_sha256": ready_asset.search_block_sha256,
                    "replace_block_sha256": ready_asset.replace_block_sha256,
                } if ready_asset is not None and ready_asset.intent_type == "patch_text" else {}),
            },
        }, preflight
    if simulated_action_seconds > gate.http_timeout_seconds:
        time.sleep(gate.http_timeout_seconds)
        return {
            "status": "halted",
            "partial": True,
            "reason": "http_timeout",
            "payload": {},
        }, preflight

    def action() -> dict[str, Any]:
        if simulated_action_seconds > 0:
            time.sleep(simulated_action_seconds)
        if intent.action_type == ActionType.WRITE_TEXT:
            return PathGuard.write_text(context.workspace_root, intent.payload["path"], intent.payload["content"])
        if intent.action_type == ActionType.PATCH_TEXT:
            return commit_patch(
                context.workspace_root,
                PatchIntent(
                    path=intent.payload["path"],
                    search_block=intent.payload["search_block"],
                    replace_block=intent.payload["replace_block"],
                ),
            )
        return {
            "task": task,
            "run_id": context.run_id,
            "turn_index": context.turn_index + 1,
        }

    gate_result = gate.run_bounded_action(action)
    if intent.action_type == ActionType.PATCH_TEXT and gate_result["status"] == "completed":
        patch_result = gate_result["payload"]
        patch_payload = {
            key: value
            for key, value in patch_result.items()
            if key not in {"status", "partial", "reason"}
        }
        if "path" in patch_payload:
            patch_payload["path"] = intent.payload["path"]
        return {
            "status": patch_result.get("status", "completed"),
            "partial": patch_result.get("partial", False),
            "reason": patch_result.get("reason"),
            "payload": patch_payload,
        }, preflight
    return gate_result, preflight


def asset_entry(
    index: int,
    gate_result: dict[str, Any],
    preflight_decision: Any,
    intent_type: str,
    state_transition: StateTransition,
    state_profile: dict[str, Any],
    duration_ms: int,
    raw_status_code: int,
    balanced_status_code: int,
    balance_mask: int,
    balance_action: str,
    four_symbol_decision: str,
    four_symbol_change_mask: int,
    four_symbol_reason: str | None,
    balance_mutation: dict[str, object],
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry = {
        "index": index,
        "rule_schema": ACTIVE_RULE_SCHEMA,
        "status": gate_result["status"],
        "partial": gate_result["partial"],
        "reason": gate_result["reason"],
        "decision": preflight_decision.decision.value,
        "intent_type": intent_type,
        "duration_ms": duration_ms,
        "raw_status_code": raw_status_code,
        "balanced_status_code": balanced_status_code,
        "balance_mask": balance_mask,
        "balance_action": balance_action,
        "balance_mutation": balance_mutation,
        "four_symbol_decision": four_symbol_decision,
        "four_symbol_change_mask": four_symbol_change_mask,
        "four_symbol_reason": four_symbol_reason,
        "payload": payload if payload is not None else gate_result["payload"],
        "raw_payload": gate_result["payload"],
        "resumed": gate_result["status"] == "skipped",
        "status_code": state_transition.decision_status_code,
        "next_status_code": state_transition.status_code,
        "transition_action": state_transition.action,
        "transition_reason": state_transition.reason,
        "state_profile": state_profile,
    }
    if "sha256" in gate_result["payload"]:
        entry["sha256"] = gate_result["payload"]["sha256"]
    return entry


def balance_mutation_summary(assets: list[dict[str, Any]]) -> dict[str, Any]:
    mutations = [asset.get("balance_mutation") for asset in assets if isinstance(asset, dict)]
    mutation_records = [mutation for mutation in mutations if isinstance(mutation, dict)]
    changed_records = [
        mutation
        for mutation in mutation_records
        if isinstance(mutation.get("mutation"), dict) and mutation["mutation"].get("change_count", 0) > 0
    ]
    changed_bands = sorted(
        {
            band
            for mutation in changed_records
            for band in mutation["mutation"].get("changed_bands", [])
            if isinstance(band, str)
        },
        key=("low", "mid", "high").index,
    )
    latest = mutation_records[-1] if mutation_records else {}
    latest_mutation = latest.get("mutation") if isinstance(latest.get("mutation"), dict) else {}
    return {
        "asset_count": len(assets),
        "changed_asset_count": len(changed_records),
        "total_changed_line_count": sum(int(mutation["mutation"]["change_count"]) for mutation in changed_records),
        "changed_bands": changed_bands,
        "latest_before_status_code": latest_mutation.get("before"),  # type: ignore
        "latest_after_status_code": latest_mutation.get("after"),  # type: ignore
    }


def run_task(
    task: str,
    workspace: Path,
    http_timeout_seconds: float = 60,
    run_id: str | None = None,
    simulated_action_seconds: float = 0,
    write_path: str | None = None,
    write_content: str | None = None,
    intent_type: str = "noop",
    command: str | None = None,
    resume_from_run_id: str | None = None,
    write_texts: list[str] | None = None,
    run_metadata: dict[str, Any] | None = None,
    patch_path: str | None = None,
    search_block: str | None = None,
    replace_block: str | None = None,
    plan_actions: list[dict[str, Any]] | None = None,
    max_task_chars: int = DEFAULT_MAX_TASK_CHARS,
    max_write_bytes: int = DEFAULT_MAX_WRITE_BYTES,
    max_actions: int = DEFAULT_MAX_ACTIONS,
    max_trace_bytes: int = DEFAULT_MAX_TRACE_BYTES,
    max_run_seconds: float = DEFAULT_MAX_RUN_SECONDS,
    completed_evidence_mode: str = "full",
    evidence_durability: str = "strict",
    *,
    _continue_run: bool = False,
) -> dict[str, Any]:
    if completed_evidence_mode not in {"full", "wal"}:
        raise ValueError("completed_evidence_mode must be 'full' or 'wal'")
    if evidence_durability not in {"strict", "relaxed"}:
        raise ValueError("evidence_durability must be 'strict' or 'relaxed'")
    defer_completed_evidence = completed_evidence_mode == "wal" and write_texts is None and plan_actions is None
    from onecode.kernel.workspace_lock import workspace_execution_lock

    with workspace_execution_lock(workspace):
        try:
            context = create_context(
                workspace_root=workspace,
                http_timeout_seconds=http_timeout_seconds,
                run_id=run_id,
                resume_from_run_id=resume_from_run_id,
                create_evidence_dirs=not defer_completed_evidence,
                new_run=not _continue_run,
            )
        except ResumeEvidenceError as exc:
            context = create_context(
                workspace_root=workspace,
                http_timeout_seconds=http_timeout_seconds,
                run_id=run_id,
                resume_from_run_id=resume_from_run_id,
                load_resume=False,
            )
            result = halted_result(
                context,
                reason="source_evidence_corrupt",
                payload={
                    **error_payload(exc),
                    "source_run_id": exc.source_run_id,
                    "corrupt_path": exc.corrupt_path,
                    "corrupt_reason": exc.corrupt_reason,
                },
                write_checkpoint_evidence=True,
            )
            return public_state_record(result)
        try:
            result = _run_task_with_context(
                task=task,
                context=context,
                http_timeout_seconds=http_timeout_seconds,
                simulated_action_seconds=simulated_action_seconds,
                write_path=write_path,
                write_content=write_content,
                intent_type=intent_type,
                command=command,
                write_texts=write_texts,
                run_metadata=run_metadata,
                patch_path=patch_path,
                search_block=search_block,
                replace_block=replace_block,
                plan_actions=plan_actions,
                max_task_chars=max_task_chars,
                max_write_bytes=max_write_bytes,
                max_actions=max_actions,
                max_trace_bytes=max_trace_bytes,
                max_run_seconds=max_run_seconds,
                completed_evidence_mode=completed_evidence_mode,
                evidence_durability=evidence_durability,
            )
        except ValueError:
            raise
        except Exception as exc:
            result = halted_result(context, reason="run_exception", payload=error_payload(exc), trace_id=context.run_id)
        return public_state_record(result)


class _DeferredEvidence:
    def __init__(
        self,
        context: Any,
        trace_id: str,
        trace_aggregator: TraceAggregator,
        defer_completed_evidence: bool,
        skill_selection: Any,
    ) -> None:
        self.context = context
        self.trace_id = trace_id
        self.trace_aggregator = trace_aggregator
        self.defer_completed_evidence = defer_completed_evidence
        self.skill_selection = skill_selection
        self.pending_trace_events: list[TraceEvent] = []
        self.pending_checkpoints: list[dict[str, Any]] = []

    def record_trace(
        self,
        span_id: str,
        event_type: str,
        status: str,
        payload: dict[str, Any] | None = None,
        parent_span_id: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        event = TraceEvent(
            trace_id=self.trace_id,
            run_id=self.context.run_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            event_type=event_type,
            status=status,
            payload=payload or {},
            duration_ms=duration_ms,
        )
        if self.defer_completed_evidence:
            self.pending_trace_events.append(event)
        else:
            self.trace_aggregator.record(event)

    def flush_trace(self) -> None:
        for event in self.pending_trace_events:
            self.trace_aggregator.record(event)
        self.pending_trace_events.clear()
        self.trace_aggregator.flush()

    def record_checkpoint(
        self,
        *,
        payload: dict[str, Any],
        status: str,
        partial: bool,
        reason: str | None,
        intent_type: str,
        decision: str,
        state_transition: StateTransition,
        state_profile: dict[str, Any],
        duration_ms: int,
        run_control: dict[str, Any],
        balance_mutation_summary: dict[str, Any],
    ) -> None:
        checkpoint = {
            "payload": payload,
            "status": status,
            "partial": partial,
            "reason": reason,
            "intent_type": intent_type,
            "decision": decision,
            "state_transition": state_transition,
            "state_profile": state_profile,
            "duration_ms": duration_ms,
            "run_control": run_control,
            "balance_mutation_summary": balance_mutation_summary,
        }
        force_sync = (
            (isinstance(run_control, dict) and run_control.get("force_wal_checkpoint_sync"))
            or (isinstance(payload, dict) and payload.get("force_wal_checkpoint_sync"))
        )
        if self.defer_completed_evidence and not force_sync:
            self.pending_checkpoints.append(checkpoint)
            return
        if force_sync and self.pending_checkpoints:
            self.flush_checkpoints()
        write_checkpoint(
            context=self.context,
            payload=payload,
            next_state=COMPLETE,
            status=status,
            partial=partial,
            reason=reason,
            intent_type=intent_type,
            decision=decision,
            status_code=state_transition.decision_status_code,
            next_status_code=state_transition.status_code,
            transition_action=state_transition.action,
            transition_reason=state_transition.reason,
            state_profile=state_profile,
            duration_ms=duration_ms,
            run_control=run_control,
            skill_selection=self.skill_selection,
            balance_mutation_summary=balance_mutation_summary,
        )

    def flush_checkpoints(self) -> None:
        for checkpoint in self.pending_checkpoints:
            transition = checkpoint["state_transition"]
            write_checkpoint(
                context=self.context,
                payload=checkpoint["payload"],
                next_state=COMPLETE,
                status=checkpoint["status"],
                partial=checkpoint["partial"],
                reason=checkpoint["reason"],
                intent_type=checkpoint["intent_type"],
                decision=checkpoint["decision"],
                status_code=transition.decision_status_code,
                next_status_code=transition.status_code,
                transition_action=transition.action,
                transition_reason=transition.reason,
                state_profile=checkpoint["state_profile"],
                duration_ms=checkpoint["duration_ms"],
                run_control=checkpoint["run_control"],
                skill_selection=self.skill_selection,
                balance_mutation_summary=checkpoint["balance_mutation_summary"],
            )
        self.pending_checkpoints.clear()

def _halt_for_execution_budget(
    context: Any,
    evidence: _DeferredEvidence,
    assets: list[dict[str, Any]],
    intents: list[Any],
    budget_breach: dict[str, Any],
    trace_id: str,
    skill_selection: Any,
) -> dict[str, Any]:
    # Persist observed actions before the separate resource-budget checkpoint.
    evidence.flush_trace()
    evidence.flush_checkpoints()
    result = halted_result(
        context,
        reason="resource_budget_exceeded",
        payload=budget_breach,
        trace_id=trace_id,
        checkpoint_intent_type="resource_budget",
        write_checkpoint_evidence=True,
        skill_selection=skill_selection,
    )
    result.update(
        assets=assets,
        planned_action_count=len(intents),
        unstarted_action_count=len(intents) - len(assets),
        requested_count=len(assets) + 1,
        completed_count=sum(asset["status"] == "completed" for asset in assets),
        skipped_count=sum(asset["status"] == "skipped" for asset in assets),
        failed_count=1 + sum(asset["status"] in {"denied", "halted"} for asset in assets),
        balance_mutation_summary=balance_mutation_summary(assets),
    )
    from onecode.kernel.run_inspection import append_final_trace_status, sync_manifest_final_status
    sync_manifest_final_status(context, result)
    append_final_trace_status(context, result, [])
    write_ledger(context, result)
    return result


def _observe_intents(
    task: str,
    context: Any,
    gate: Any,
    intents: list[Any],
    assets: list[dict[str, Any]],
    observed_status_codes: list[int],
    simulated_action_seconds: float,
    evidence: _DeferredEvidence,
    run_started_at: float,
    max_trace_bytes: int,
    max_run_seconds: float,
    trace_path: Path,
    skill_selection: Any,
    trace_id: str,
) -> dict[str, Any] | None:
    for index, intent in enumerate(intents, start=1):
        budget_breach = run_deadline_breach(run_started_at, max_run_seconds)
        if budget_breach is None:
            budget_breach = trace_budget_breach(trace_path, max_trace_bytes)
        if budget_breach is not None:
            return _halt_for_execution_budget(context, evidence, assets, intents, budget_breach, trace_id, skill_selection)
        intent_started_at = time.monotonic()
        tool_span_id = f"tool-{index}"
        evidence.record_trace(
            tool_span_id,
            "tool_call_started",
            "started",
            {"tool": intent.action_type.value, "index": index},
            parent_span_id="run",
        )
        gate_result, preflight = run_intent(task, context, gate, intent, simulated_action_seconds)
        duration_ms = int((time.monotonic() - intent_started_at) * 1000)
        evidence.record_trace(
            tool_span_id,
            "tool_call_completed",
            gate_result["status"],
            {
                "tool": intent.action_type.value,
                "index": index,
                "reason": gate_result["reason"],
                "decision": preflight.decision.value,
            },
            parent_span_id="run",
            duration_ms=duration_ms,
        )
        state_transition = state_transition_for_result(gate_result)
        raw_status_code = state_transition.decision_status_code
        state_profile = state_evidence.execution_profile(raw_status_code)
        observed_status_codes.append(raw_status_code)
        balanced_status_code = state_evidence.balanced_event(raw_status_code, gate_result["reason"] or gate_result["status"])
        balance_mask = state_evidence.balance_mask(raw_status_code)
        balanced_transition = transition_for_code(balanced_status_code)
        four_symbol_balance = state_evidence.adjacency_balance(raw_status_code)
        run_control = entropy_regulated_state(observed_status_codes)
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
        balance_mutation = state_evidence.mutation_evidence(raw_status_code, balanced_status_code)
        checkpoint_mutation_summary = balance_mutation_summary([{"balance_mutation": balance_mutation}])
        checkpoint_payload = gate_result["payload"]
        entry_payload = checkpoint_payload
        if intent.action_type == ActionType.WRITE_TEXT and "sha256" in checkpoint_payload:
            checkpoint_payload = {**checkpoint_payload, "path": intent.payload["path"]}
            entry_payload = checkpoint_payload
        if intent.action_type == ActionType.PATCH_TEXT and "sha256" in checkpoint_payload:
            checkpoint_payload = {
                **checkpoint_payload,
                "search_block": intent.payload["search_block"],
                "replace_block": intent.payload["replace_block"],
            }
            entry_payload = {
                **checkpoint_payload,
                "path": intent.payload["path"],
            }

        evidence.record_checkpoint(
            payload=checkpoint_payload,
            status=gate_result["status"],
            partial=gate_result["partial"],
            reason=gate_result["reason"],
            intent_type=intent.action_type.value,
            decision=preflight.decision.value,
            state_transition=state_transition,
            state_profile=state_profile,
            duration_ms=duration_ms,
            run_control=run_control_payload,
            balance_mutation_summary=checkpoint_mutation_summary,
        )
        evidence.record_trace(
            f"checkpoint-{index}",
            "checkpoint_written",
            gate_result["status"],
            {
                "index": index,
                "intent_type": intent.action_type.value,
                "status": gate_result["status"],
            },
            parent_span_id=tool_span_id,
            duration_ms=duration_ms,
        )
        evidence.record_trace(
            f"progress-{index}",
            "progress_tick",
            "observed",
            {
                "index": index,
                "requested_count": len(intents),
                "completed_count": sum(asset["status"] == "completed" for asset in assets) + (1 if gate_result["status"] == "completed" else 0),
                "skipped_count": sum(asset["status"] == "skipped" for asset in assets) + (1 if gate_result["status"] == "skipped" else 0),
                "failed_count": sum(asset["status"] in {"denied", "halted"} for asset in assets) + (1 if gate_result["status"] in {"denied", "halted"} else 0),
            },
            parent_span_id="run",
        )
        assets.append(
            asset_entry(
                index,
                gate_result,
                preflight,
                intent.action_type.value,
                state_transition,
                state_profile,
                duration_ms,
                raw_status_code,
                balanced_status_code,
                balance_mask,
                balanced_transition.action,
                str(four_symbol_balance["decision"]),
                int(four_symbol_balance["change_mask"]),  # type: ignore
                four_symbol_balance["reason"] if isinstance(four_symbol_balance["reason"], str) else None,
                balance_mutation,
                entry_payload,
            )
        )
        budget_breach = run_deadline_breach(run_started_at, max_run_seconds)
        if budget_breach is None:
            budget_breach = trace_budget_breach(trace_path, max_trace_bytes)
        if budget_breach is not None:
            return _halt_for_execution_budget(context, evidence, assets, intents, budget_breach, trace_id, skill_selection)
        if state_transition.action == "cooldown" and simulated_action_seconds <= 0:
            time.sleep(0.01)
        if dispatch_decision(state_transition.action) == "stop":
            break


    return None

def _finish_task_run(
    context: Any,
    assets: list[dict[str, Any]],
    intents: list[Any],
    write_texts: list[str] | None,
    plan_actions: list[dict[str, Any]] | None,
    evidence: _DeferredEvidence,
    trace_id: str,
    trace_path: Path,
    skill_selection: Any,
    run_metadata: dict[str, Any] | None,
    completed_evidence_mode: str,
    evidence_durability: str,
    trace_aggregator: TraceAggregator,
) -> dict[str, Any]:
    ledger_path = context.evidence_root / "ledger.json"
    if not assets and not intents:
        evidence.flush_trace()
        return halted_result(context, reason="no_actionable_plan", payload={"detail": "No executable actions were supplied."},
                             trace_id=trace_id, skill_selection=skill_selection)
    last_asset = assets[-1]
    completed_count = sum(asset["status"] == "completed" for asset in assets)
    skipped_count = sum(asset["status"] == "skipped" for asset in assets)
    failed_count = sum(asset["status"] in {"denied", "halted"} for asset in assets)
    is_multi_action_run = write_texts is not None or plan_actions is not None
    incomplete = len(assets) != len(intents)
    aggregate_success = is_multi_action_run and failed_count == 0 and not incomplete
    result_payload = last_asset["payload"] if is_multi_action_run else last_asset["raw_payload"]
    entropy_regulated = entropy_regulated_state([asset["raw_status_code"] for asset in assets])
    global_status_code = int(entropy_regulated["status_code"])
    global_transition = transition_for_code(global_status_code)
    result = {
        "run_id": context.run_id,
        "rule_schema": ACTIVE_RULE_SCHEMA,
        "status": "halted" if incomplete else "completed" if aggregate_success else last_asset["status"],
        "state": str(COMPLETE),
        "manifest_path": str(context.manifest_path),
        "ledger_path": str(ledger_path),
        "trace_id": trace_id,
        "trace_path": str(trace_path),
        "partial": incomplete or last_asset["partial"],
        "reason": (last_asset["reason"] or "execution_stopped") if incomplete else None if aggregate_success else last_asset["reason"],
        "decision": "halted" if incomplete else last_asset["decision"],
        "intent_type": last_asset["intent_type"],
        "payload": result_payload,
        "resumed_from": context.resume_from_run_id,
        "resumed": last_asset["resumed"],
        "assets": assets,
        "balance_mutation_summary": balance_mutation_summary(assets),
        "requested_count": len(intents),
        "completed_count": completed_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "global_status_code": global_status_code,
        "global_transition_action": global_transition.action,
        "global_transition_reason": global_transition.reason,
        "global_entropy": entropy_regulated["entropy"],
        "global_entropy_decision": entropy_regulated["decision"],
        "global_entropy_reason": entropy_regulated.get("reason"),
        "status_code": last_asset["status_code"],
        "next_status_code": last_asset.get("next_status_code"),
        "transition_action": last_asset["transition_action"],
        "transition_reason": last_asset["transition_reason"],
        "state_profile": last_asset["state_profile"],
        "skill_selection": skill_selection,
    }
    if "sha256" in last_asset:
        result["sha256"] = last_asset["sha256"]
    result = result | safe_run_metadata(run_metadata)
    wal_only_completed = (
        completed_evidence_mode == "wal"
        and not is_multi_action_run
        and result["status"] == "completed"
        and result["partial"] is not True
        and result["reason"] is None
        and failed_count == 0
    )
    trace_aggregator.flush()
    evidence.record_trace(
        "run",
        "run_completed",
        result["status"],
        {
            "reason": result["reason"],
            "requested_count": result["requested_count"],
            "completed_count": result["completed_count"],
            "skipped_count": result["skipped_count"],
            "failed_count": result["failed_count"],
        },
    )
    if wal_only_completed:
        result["evidence_mode"] = "wal"
        wal_path = write_global_wal(context, result, fsync=evidence_durability == "strict")
        result["evidence_metrics"] = {"global_wal": global_wal_evidence_metrics(context.workspace_root)}
        result["wal_path"] = str(wal_path)
        result["manifest_path"] = None
        result["ledger_path"] = None
        result["trace_path"] = None
        remove_empty_evidence_root(context)
    else:
        result["evidence_mode"] = "full"
        evidence.flush_trace()
        evidence.flush_checkpoints()
        result["evidence_metrics"] = {"trace": trace_evidence_metrics(trace_path)}
        from onecode.kernel.run_inspection import sync_manifest_final_status
        sync_manifest_final_status(context, result)
        write_ledger(context, result)
    return result

def _run_task_with_context(
    task: str,
    context: Any,
    http_timeout_seconds: float,
    simulated_action_seconds: float,
    write_path: str | None,
    write_content: str | None,
    intent_type: str,
    command: str | None,
    write_texts: list[str] | None,
    run_metadata: dict[str, Any] | None,
    patch_path: str | None,
    search_block: str | None,
    replace_block: str | None,
    plan_actions: list[dict[str, Any]] | None,
    max_task_chars: int,
    max_write_bytes: int,
    max_actions: int,
    max_trace_bytes: int,
    max_run_seconds: float,
    completed_evidence_mode: str,
    evidence_durability: str,
) -> dict[str, Any]:
    if completed_evidence_mode not in {"full", "wal"}:
        raise ValueError("completed_evidence_mode must be 'full' or 'wal'")
    if evidence_durability not in {"strict", "relaxed"}:
        raise ValueError("evidence_durability must be 'strict' or 'relaxed'")
    run_started_at = time.monotonic()
    trace_id = context.run_id
    trace_path = context.evidence_root / "trace.jsonl"
    trace_aggregator = TraceAggregator(trace_path)
    defer_completed_evidence = completed_evidence_mode == "wal" and write_texts is None and plan_actions is None
    skill_selection = select_validated_skill_evidence(context.workspace_root, task)
    evidence = _DeferredEvidence(
        context=context,
        trace_id=trace_id,
        trace_aggregator=trace_aggregator,
        defer_completed_evidence=defer_completed_evidence,
        skill_selection=skill_selection,
    )

    evidence.record_trace(
        "run",
        "run_started",
        "started",
        {"task": task, "resume_from_run_id": context.resume_from_run_id, "skill_selection": skill_selection},
    )
    with LogosGate(http_timeout_seconds=http_timeout_seconds) as gate:
        intents = build_intents(
            intent_type,
            write_path,
            write_content,
            command,
            write_texts,
            patch_path,
            search_block,
            replace_block,
            plan_actions,
        )
        budget_breach = validate_resource_budget(
            task,
            intents,
            max_task_chars=max_task_chars,
            max_write_bytes=max_write_bytes,
            max_actions=max_actions,
            max_trace_bytes=max_trace_bytes,
        )
        if budget_breach is not None:
            evidence.flush_trace()
            evidence.flush_checkpoints()
            return halted_result(
                context,
                reason="resource_budget_exceeded",
                payload=budget_breach,
                trace_id=trace_id,
                checkpoint_intent_type="resource_budget",
                write_checkpoint_evidence=True,
                skill_selection=skill_selection,
            )
        assets = []  # type: ignore
        observed_status_codes: list[int] = []

        halted = _observe_intents(
            task,
            context,
            gate,
            intents,
            assets,
            observed_status_codes,
            simulated_action_seconds,
            evidence,
            run_started_at,
            max_trace_bytes,
            max_run_seconds,
            trace_path,
            skill_selection,
            trace_id,
        )
        if halted is not None:
            return halted

    budget_breach = run_deadline_breach(run_started_at, max_run_seconds)
    if budget_breach is not None:
        return _halt_for_execution_budget(context, evidence, assets, intents, budget_breach, trace_id, skill_selection)
    return _finish_task_run(
        context,
        assets,
        intents,
        write_texts,
        plan_actions,
        evidence,
        trace_id,
        trace_path,
        skill_selection,
        run_metadata,
        completed_evidence_mode,
        evidence_durability,
        trace_aggregator,
    )

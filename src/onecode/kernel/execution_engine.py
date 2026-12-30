from collections.abc import Callable
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
import subprocess
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from onecode.kernel.execution_contracts import (
    ApprovalCallback,
    ExecutionPlan,
    ExecutionStep,
    ExecutionTrace,
    GuardrailConfig,
    StepResult,
    ToolResult,
)
from onecode.kernel.execution_guardrails import (
    should_require_approval,
    time_budget_exceeded,
    validate_plan,
)
from onecode.kernel.execution_tools import RunCommandTool, ToolRegistry, default_tool_registry, redact_sensitive_text
from onecode.kernel.mcp_client import load_mcp_servers
from onecode.kernel.execution_state_policy import (
    action_ruling,
    aggregate_state,
    classify_outcome,
    entropy_regulated_state,
    action_reason,
    transition_for_state,
)
from onecode.kernel.runtime_telemetry import is_degraded_status
from onecode.kernel.checkpoint import write_ledger
from onecode.kernel.context import create_context
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.execution_resume import ExecutionJournal, ExecutionResumeError, execution_lease
from onecode.kernel.run_id import RunIdConflict, reserve_run_id
from onecode.kernel.workspace_lock import mark_plan_owned_workspace_lock, workspace_execution_lock
from onecode.kernel.outcome_policy import transition_for_code


SAFETY_BREAK_REASONS = {"sovereignty_breach", "permission_denied", "action_exception", "time_budget_exceeded"}
DEFAULT_MAX_RUN_SECONDS = 600.0


def __getattr__(name: str) -> Any:
    if name == "run_task":
        from onecode.kernel.runner import run_task

        return run_task
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def run_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
    from onecode.kernel.runner import run_task as run
    from onecode.kernel.state_records import public_state_record

    return public_state_record(run(*args, _continue_run=True, **kwargs))


def _reconcile_execution_plan_evidence(
    context: Any,
    trace: ExecutionTrace,
    result: dict[str, Any],
) -> None:
    from onecode.kernel.checkpoint import (
        atomic_write_json,
        read_manifest,
        utc_now_iso,
        write_checkpoint,
    )
    from onecode.kernel.core_state_policy import COMPLETE
    from onecode.kernel.rule_schema import ACTIVE_RULE_SCHEMA
    from onecode.kernel.run_inspection import append_final_trace_status, sync_manifest_final_status

    if not context.manifest_path.exists():
        initial_manifest = {
            "manifest_schema_version": 1,
            "rule_schema": ACTIVE_RULE_SCHEMA,
            "run_id": context.run_id,
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "workspace_root": str(context.workspace_root),
            "current_state": "000000",
            "status": result.get("status", "completed"),
            "partial": result.get("partial", False),
            "reason": result.get("reason"),
            "checkpoints": [],
        }
        atomic_write_json(context.manifest_path, initial_manifest)

    existing_manifest = read_manifest(context.manifest_path)
    carried_mutation_summary = (
        existing_manifest.get("balance_mutation_summary")
        if isinstance(existing_manifest, dict)
        else None
    )
    for step in trace.step_results:
        for tr in step.tool_results:
            if isinstance(tr.output, dict) and isinstance(tr.output.get("manifest_path"), str):
                continue
            ckpt_status = (
                "completed"
                if tr.success
                else ("skipped" if step.status == "skipped" else "halted")
            )
            write_checkpoint(
                context=context,
                payload={
                    "step_id": step.step_id,
                    "tool_name": tr.tool_name,
                    "tool_output": tr.output,
                    "reason": tr.reason or step.reason,
                },
                next_state=COMPLETE,
                status=ckpt_status,
                partial=(ckpt_status != "completed"),
                reason=tr.reason or step.reason,
                intent_type=tr.tool_name,
                decision=("allowed" if ckpt_status in {"completed", "skipped"} else "halted"),
                status_code=step.status_code,
                duration_ms=step.duration_ms,
                balance_mutation_summary=carried_mutation_summary,
            )
    sync_manifest_final_status(context, result)
    append_final_trace_status(context, result, [])


def write_execution_plan_ledger(
    plan: ExecutionPlan,
    workspace: Path,
    run_id: str | None,
    resume_from_run_id: str | None,
    trace: ExecutionTrace,
    journal: ExecutionJournal | None = None,
) -> None:
    if run_id is None:
        return
    last_result = trace.runner_results[-1] if trace.runner_results else {}
    status = "completed" if trace.success else "halted"
    completed_count = sum(step.status == "completed" for step in trace.step_results)
    skipped_count = sum(step.status == "skipped" for step in trace.step_results)
    failed_count = sum(step.status == "failed" for step in trace.step_results)
    # The run-level outcome is classified from the plan result, while
    # ``global_status_code`` stays the aggregate of the individual step tags.
    # Mixing the two made a completed plan report a different action than a
    # completed model run for the same status.
    outcome_code = classify_outcome(status, trace.reason)
    transition = transition_for_state(outcome_code)
    transition_reason = action_reason(transition.reason_id)
    context = create_context(
        workspace,
        run_id=run_id,
        resume_from_run_id=resume_from_run_id,
        load_resume=False,
    )
    result = {
        "run_id": run_id,
        "status": status,
        "state": last_result.get("state", "000000"),
        "manifest_path": str(context.manifest_path),
        "ledger_path": str(context.evidence_root / "ledger.json"),
        "trace_id": run_id,
        "trace_path": str(context.evidence_root / "trace.jsonl"),
        "partial": not trace.success,
        "reason": trace.reason,
        "decision": "allowed" if trace.success else "halted",
        "intent_type": "execution_plan",
        "payload": {
            "task": plan.task,
            "step_count": len(plan.steps),
            "runner_result_count": len(trace.runner_results),
        },
        "resumed_from": resume_from_run_id,
        "resumed": resume_from_run_id is not None,
        "assets": [
            asset
            for runner_result in trace.runner_results
            for asset in runner_result.get("assets", [])
            if isinstance(runner_result.get("assets"), list)
        ],
        "requested_count": len(plan.steps),
        "completed_count": completed_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "global_status_code": trace.global_status_code,
        "global_transition_action": transition.action,
        "global_transition_reason": transition_reason,
        "global_entropy": trace.global_entropy,
        "global_entropy_decision": trace.global_entropy_decision,
        "global_entropy_reason": trace.global_entropy_reason,
        "status_code": transition.source_state,
        "next_status_code": transition.target_state,
        "transition_action": transition.action,
        "transition_reason": transition_reason,
        "execution_plan": {
            "task": plan.task,
            "steps": [
                {
                    "id": step.id,
                    "description": step.description,
                    "depends_on": step.depends_on,
                    "mode": step.mode,
                    "tool_count": len(step.tool_calls),
                }
                for step in plan.steps
            ],
        },
        "execution_step_results": [
            {
                "step_id": step.step_id,
                "status": step.status,
                "reason": step.reason,
                "duration_ms": step.duration_ms,
                "error": step.error,
                "tool_results": [
                    {
                        "tool_name": tool.tool_name,
                        "success": tool.success,
                        "reason": tool.reason,
                    }
                    for tool in step.tool_results
                ],
            }
            for step in trace.step_results
        ],
    }
    if journal is not None:
        result['assets'] = journal.effective_assets()
        result['final_artifact_receipts'] = bool(result['assets'])
    _reconcile_execution_plan_evidence(context, trace, result)
    from onecode.kernel.run_inspection import align_counts_with_manifest
    result = align_counts_with_manifest(context.workspace_root, result)
    write_ledger(context, result)


def ready_layer(plan: ExecutionPlan, completed_step_ids: set[str], processed_step_ids: set[str]) -> list[ExecutionStep]:
    return [
        step
        for step in plan.steps
        if step.id not in processed_step_ids and all(dependency in completed_step_ids for dependency in step.depends_on)
    ]


def blocked_steps(plan: ExecutionPlan, processed_step_ids: set[str]) -> list[ExecutionStep]:
    return [step for step in plan.steps if step.id not in processed_step_ids]


def step_has_path_breach(step: ExecutionStep, workspace: Path, registry: ToolRegistry) -> bool:
    for tool_call in step.tool_calls:
        tool = registry.get(tool_call.tool_name)
        if tool is None:
            continue
        action = tool.plan_action(tool_call.params)
        if action.get("action_type") not in {"write_text", "patch_text"}:
            continue
        path = action.get("path")
        if not isinstance(path, str):
            continue
        try:
            PathGuard.resolve_target(workspace, path)
        except PathGuardError:
            return True
    return False


def _recorded_status_code(step: StepResult) -> int:
    if isinstance(step.status_code, int):
        return step.status_code
    state = "completed" if step.status == "completed" else "halted" if step.status == "failed" else "skipped"
    return classify_outcome(state, step.reason)


def _tagged_status_code(step: ExecutionStep, registry: ToolRegistry) -> int | None:
    for tool_call in step.tool_calls:
        tool = registry.get(tool_call.tool_name)
        if tool is None:
            continue
        action = tool.plan_action(tool_call.params)
        status_code = action.get("status_code")
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            return status_code
    return None


def step_restrained_by_relation(step: ExecutionStep, registry: ToolRegistry) -> str | None:
    for tool_call in step.tool_calls:
        tool = registry.get(tool_call.tool_name)
        if tool is None:
            continue
        action = tool.plan_action(tool_call.params)
        status_code = action.get("status_code")
        if not isinstance(status_code, int) or isinstance(status_code, bool):
            continue
        ruling = action_ruling(status_code & 0b111111, str(action.get("action_type") or ""))
        reason = action_reason(
            str(ruling["reason_id"]) if ruling["reason_id"] is not None else None
        )
        if ruling["outcome"] == "refuse" and reason != "execution_bandwidth_zero":
            return reason if isinstance(reason, str) else None
    return None


def _drop_restrained_steps(
    layer: list[ExecutionStep],
    registry: ToolRegistry,
    step_results: list[StepResult],
    processed_step_ids: set[str],
) -> tuple[list[ExecutionStep], bool]:
    remaining: list[ExecutionStep] = []
    restrained = False
    for step in layer:
        reason = step_restrained_by_relation(step, registry)
        if reason is None:
            remaining.append(step)
            continue
        step_results.append(
            StepResult(
                step_id=step.id,
                status="failed",
                reason=reason,
                status_code=_tagged_status_code(step, registry),
            )
        )
        processed_step_ids.add(step.id)
        restrained = True
    return remaining, restrained


def step_blocked_by_bandwidth(step: ExecutionStep, registry: ToolRegistry) -> bool:
    for tool_call in step.tool_calls:
        tool = registry.get(tool_call.tool_name)
        if tool is None:
            continue
        action = tool.plan_action(tool_call.params)
        status_code = action.get("status_code")
        if not isinstance(status_code, int) or isinstance(status_code, bool):
            continue
        ruling = action_ruling(status_code & 0b111111, str(action.get("action_type") or ""))
        reason = action_reason(
            str(ruling["reason_id"]) if ruling["reason_id"] is not None else None
        )
        if reason == "execution_bandwidth_zero":
            return True
    return False


def execute_step(
    step: ExecutionStep,
    plan: ExecutionPlan,
    workspace: Path,
    run_id: str | None,
    resume_from_run_id: str | None,
    registry: ToolRegistry,
    deadline: float | None = None,
    journal: ExecutionJournal | None = None,
) -> tuple[StepResult, list[dict]]:
    tool_results: list[ToolResult] = []
    runner_results: list[dict] = []
    step_failed_reason: str | None = None
    started_at = time.monotonic()
    step_error = None
    status_code = None

    for call_index, tool_call in enumerate(step.tool_calls):
        if deadline is not None and time.monotonic() >= deadline:
            step_failed_reason = "time_budget_exceeded"
            break
        tool = registry.get(tool_call.tool_name)
        if tool is None:
            step_failed_reason = "tool_not_found"
            tool_results.append(
                ToolResult(tool_name=tool_call.tool_name, success=False, output=None, reason=step_failed_reason)
            )
            break

        if journal is not None:
            reused = journal.reuse(step, call_index, tool_call)
            if reused is not None:
                runner_results.append(reused)
                tool_results.append(ToolResult(tool_call.tool_name, True, reused, reused['reason']))
                continue

        if tool_call.tool_name == "write_text":
            path_val = tool_call.params.get("path")
            if isinstance(path_val, str):
                try:
                    target = PathGuard.resolve_target(workspace, path_val)
                    if target.is_file() and target.stat().st_size > 0:
                        status_code = _tagged_status_code(step, registry)
                        if status_code is not None and is_degraded_status(status_code):
                            step_failed_reason = "degraded_mode_disallows_full_file_rewrite"
                            tool_results.append(
                                ToolResult(
                                    tool_name=tool_call.tool_name,
                                    success=False,
                                    output={"status": "halted", "reason": step_failed_reason, "governance_mode": "degraded"},
                                    reason=step_failed_reason,
                                )
                            )
                            break
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    pass

        try:
            action = tool.plan_action(tool_call.params)
            if status_code is None and isinstance(action.get("status_code"), int) and not isinstance(action["status_code"], bool):
                status_code = action["status_code"]
            remaining_seconds = None if deadline is None else deadline - time.monotonic()
            if remaining_seconds is not None and remaining_seconds <= 0:
                step_failed_reason = "time_budget_exceeded"
                break
            if journal is not None:
                journal.start(step, call_index, tool_call)
            if tool.runner_managed:
                result = run_task(
                    plan.task,
                    workspace=workspace,
                    run_id=run_id,
                    resume_from_run_id=None if journal is not None else resume_from_run_id,
                    plan_actions=[action],
                    max_run_seconds=remaining_seconds if remaining_seconds is not None else DEFAULT_MAX_RUN_SECONDS,
                )
            else:
                if isinstance(tool, RunCommandTool):
                    output = tool.execute(tool_call.params, workspace, deadline=deadline)
                else:
                    output = tool.execute(tool_call.params, workspace)
                if isinstance(output, dict) and "control_receipts" in output:
                    output = {k: v for k, v in output.items() if k != "control_receipts"}
                status = "completed"
                reason = None
                if isinstance(output, dict):
                    if output.get("status") == "halted" or output.get("returncode") not in {None, 0}:
                        status = "halted"
                        reason = output.get("reason") or "action_exception"
                result = {
                    "status": status,
                    "reason": reason,
                    "intent_type": tool.name,
                    "payload": output,
                    "assets": [],
                }
        except PathGuardError:
            result = {"status": "halted", "reason": "sovereignty_breach", "payload": {}, "assets": []}
        except FileNotFoundError:
            result = {"status": "halted", "reason": "action_exception", "payload": {}, "assets": []}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result = {
                "status": "halted",
                "reason": str(exc) or "tool_failed",
                "payload": {},
                "assets": [],
            }
        except Exception as exc:
            step_error = {"error_type": type(exc).__name__, "error_message_tail": redact_sensitive_text(str(exc))[-1024:]}
            result = {"status": "halted", "reason": "action_exception", "payload": step_error, "assets": []}
        if journal is not None:
            journal.finish(step, call_index, tool_call, result)
        runner_results.append(result)
        success = result["status"] in {"completed", "skipped"}
        reason = result.get("reason")
        tool_results.append(
            ToolResult(
                tool_name=tool_call.tool_name,
                success=success,
                output=result,
                reason=reason,
            )
        )
        if not success:
            step_failed_reason = reason or "tool_failed"
            break
        if deadline is not None and time.monotonic() >= deadline:
            step_failed_reason = "time_budget_exceeded"
            break

    step_status = "failed" if step_failed_reason is not None else "completed"
    if step_failed_reason == "time_budget_exceeded" and not tool_results:
        step_status = "skipped"
    duration_ms = int((time.monotonic() - started_at) * 1000)
    return (
        StepResult(
            step_id=step.id,
            status=step_status,  # type: ignore
            tool_results=tool_results,
            reason=step_failed_reason,
            duration_ms=duration_ms,
            status_code=status_code,
            error=step_error,
        ),
        runner_results,
    )


def _partition_non_conflicting_steps(steps: list[ExecutionStep], registry: ToolRegistry) -> list[ExecutionStep]:
    chosen: list[ExecutionStep] = []
    seen_write_paths: set[str] = set()
    seen_all_paths: set[str] = set()
    for step in steps:
        step_paths: set[str] = set()
        step_writes: set[str] = set()
        for tc in step.tool_calls:
            tool = registry.get(tc.tool_name)
            if tool:
                action = tool.plan_action(tc.params)
                p = action.get("path")
                if isinstance(p, str):
                    norm_p = p.replace("\\", "/").casefold()
                    step_paths.add(norm_p)
                    if action.get("action_type") in {"write_text", "patch_text"}:
                        step_writes.add(norm_p)
        if (step_writes & seen_all_paths) or (step_paths & seen_write_paths):
            continue
        seen_write_paths.update(step_writes)
        seen_all_paths.update(step_paths)
        chosen.append(step)
    return chosen or steps[:1]


def _build_execution_trace(
    plan: ExecutionPlan,
    workspace: Path,
    run_id: str | None,
    resume_from_run_id: str | None,
    step_results: list[StepResult],
    runner_results: list[dict],
    journal: ExecutionJournal | None = None,
) -> ExecutionTrace:
    success = bool(step_results) and len(step_results) == len(plan.steps) and all(
        result.status == "completed" for result in step_results
    )
    reason = None if success else next((result.reason for result in step_results if result.reason), None)
    status_codes = [_recorded_status_code(step) for step in step_results]
    entropy_regulated = entropy_regulated_state(status_codes)
    global_status_code = (
        aggregate_state(status_codes) if status_codes else int(entropy_regulated["status_code"])
    )
    trace = ExecutionTrace(
        task=plan.task,
        success=success,
        step_results=step_results,
        runner_results=runner_results,
        reason=reason,
        global_status_code=global_status_code,
        global_transition=transition_for_code(global_status_code),
        global_entropy=float(entropy_regulated["entropy"]),
        global_entropy_decision=str(entropy_regulated["decision"]),
        global_entropy_reason=(
            str(entropy_regulated["reason"])
            if isinstance(entropy_regulated.get("reason"), str)
            else None
        ),
        run_id=run_id,
    )
    write_execution_plan_ledger(plan, workspace, run_id, resume_from_run_id, trace, journal)
    return trace


def _prepare_layer(
    layer: list[ExecutionStep],
    config: GuardrailConfig,
    registry: ToolRegistry,
    workspace: Path,
    approval_callback: ApprovalCallback | None,
    require_explicit_approval: bool,
    step_results: list[StepResult],
    processed_step_ids: set[str],
) -> tuple[list[ExecutionStep], bool]:
    approved_layer: list[ExecutionStep] = []
    for step in layer:
        try:
            if should_require_approval(step, config):
                has_mcp = any(tc.tool_name.startswith("mcp.") for tc in step.tool_calls)
                if approval_callback is None and (require_explicit_approval or has_mcp):
                    step_results.append(StepResult(step_id=step.id, status="failed", reason="approval_required"))
                    processed_step_ids.add(step.id)
                    continue
                if approval_callback is not None and not approval_callback(step):
                    step_results.append(StepResult(step_id=step.id, status="skipped", reason="approval_rejected"))
                    processed_step_ids.add(step.id)
                    continue
            if step_blocked_by_bandwidth(step, registry):
                step_results.append(StepResult(
                    step_id=step.id, status="failed", reason="execution_bandwidth_zero",
                    status_code=_tagged_status_code(step, registry),
                ))
                processed_step_ids.add(step.id)
                continue
            allowed, _ = _drop_restrained_steps([step], registry, step_results, processed_step_ids)
            approved_layer.extend(allowed)
        except Exception as exc:
            step_results.append(StepResult(
                step_id=step.id, status="failed", reason="action_exception",
                error={"error_type": type(exc).__name__, "error_message_tail": redact_sensitive_text(str(exc))[-1024:]},
            ))
            processed_step_ids.add(step.id)
            return [], True
    for step in approved_layer:
        try:
            if step_has_path_breach(step, workspace, registry):
                return [step], False
        except Exception as exc:
            step_results.append(StepResult(
                step_id=step.id, status="failed", reason="action_exception",
                error={"error_type": type(exc).__name__, "error_message_tail": redact_sensitive_text(str(exc))[-1024:]},
            ))
            processed_step_ids.add(step.id)
            return [], True
    if not approved_layer:
        return [], False
    try:
        return _partition_non_conflicting_steps(approved_layer, registry), False
    except Exception as exc:
        # Planning failed before submission; do not manufacture tool execution evidence.
        step_results.append(StepResult(
            step_id=approved_layer[0].id, status="failed", reason="action_exception",
            error={"error_type": type(exc).__name__, "error_message_tail": redact_sensitive_text(str(exc))[-1024:]},
        ))
        processed_step_ids.add(approved_layer[0].id)
        return [], True


def execute_plan(
    plan: ExecutionPlan,
    workspace: Path,
    run_id: str | None = None,
    resume_from_run_id: str | None = None,
    tool_registry: ToolRegistry | None = None,
    guardrails: GuardrailConfig | None = None,
    approval_callback: ApprovalCallback | None = None,
    require_explicit_approval: bool = True,
    on_turn: Callable[[dict[str, Any]], None] | None = None,
    *,
    _continue_run: bool = False,
) -> ExecutionTrace:
    run_id = run_id or uuid4().hex
    with workspace_execution_lock(workspace):
        if not _continue_run:
            try:
                reserve_run_id(workspace, run_id)
            except RunIdConflict:
                if not (workspace / '.onecode' / 'runs' / run_id / 'execution-operations.json').is_file():
                    return ExecutionTrace(plan.task, False, [], [], reason='run_id_already_used', run_id=run_id)
        try:
            with ExitStack() as leases:
                if resume_from_run_id is not None:
                    leases.enter_context(execution_lease(workspace, resume_from_run_id, create=False))
                if run_id is not None:
                    leases.enter_context(execution_lease(workspace, run_id))
                journal = ExecutionJournal(workspace, run_id, plan, resume_from_run_id) if run_id is not None else None
                if resume_from_run_id is not None and journal is None:
                    raise ExecutionResumeError('source_evidence_corrupt', 'resumption requires a destination run ID')
                trace = _execute_plan(
                    plan, workspace, run_id, resume_from_run_id, tool_registry, guardrails,
                    approval_callback, require_explicit_approval, on_turn, journal,
                )
                if journal is not None:
                    journal.finalize()
                return replace(trace, run_id=run_id)
        except ExecutionResumeError as exc:
            if exc.reason in {'source_run_active', 'unsafe_evidence_path', 'run_id_already_used'} or resume_from_run_id == run_id:
                return ExecutionTrace(plan.task, False, [], [], reason=exc.reason, run_id=run_id)
            failed = [StepResult(step.id, 'failed' if index == 0 else 'skipped', reason=exc.reason)
                      for index, step in enumerate(plan.steps)]
            return _build_execution_trace(plan, workspace, run_id, resume_from_run_id, failed, [])


def _execute_plan(
    plan: ExecutionPlan,
    workspace: Path,
    run_id: str | None,
    resume_from_run_id: str | None,
    tool_registry: ToolRegistry | None,
    guardrails: GuardrailConfig | None,
    approval_callback: ApprovalCallback | None,
    require_explicit_approval: bool,
    on_turn: Callable[[dict[str, Any]], None] | None,
    journal: ExecutionJournal | None,
) -> ExecutionTrace:
    config = guardrails or GuardrailConfig()
    registry = tool_registry or default_tool_registry()
    load_mcp_servers(registry, workspace)
    validation = validate_plan(plan, config)
    if not validation.valid:
        return ExecutionTrace(
            task=plan.task,
            success=False,
            step_results=[],
            runner_results=[],
            reason=validation.reason,
        )

    started_at = time.monotonic()
    step_results: list[StepResult] = []
    runner_results: list[dict] = []
    consecutive_failures = 0
    completed_step_ids: set[str] = set()
    processed_step_ids: set[str] = set()
    deadline = started_at + config.max_duration_ms / 1000
    stop_reason = "dependencies_not_met"

    while len(processed_step_ids) < len(plan.steps):
        if time_budget_exceeded(started_at, config):
            stop_reason = "time_budget_exceeded"
            break

        layer = ready_layer(plan, completed_step_ids, processed_step_ids)
        if not layer:
            for step in blocked_steps(plan, processed_step_ids):
                step_results.append(StepResult(step_id=step.id, status="skipped", reason="dependencies_not_met"))
                processed_step_ids.add(step.id)
            break

        approved_layer, preparation_failed = _prepare_layer(
            layer, config, registry, workspace, approval_callback, require_explicit_approval,
            step_results, processed_step_ids,
        )
        if preparation_failed:
            stop_reason = "action_exception"
            break
        if not approved_layer:
            continue

        def _run_step_under_plan_lock(target_step: ExecutionStep) -> tuple[StepResult, list[dict]]:
            with mark_plan_owned_workspace_lock(workspace):
                return execute_step(
                    target_step,
                    plan,
                    workspace,
                    run_id,
                    resume_from_run_id,
                    registry,
                    deadline,
                    journal,
                )

        layer_results: dict[str, tuple[StepResult, list[dict]]] = {}
        with ThreadPoolExecutor(max_workers=len(approved_layer)) as executor:
            futures = {
                executor.submit(_run_step_under_plan_lock, step): step
                for step in approved_layer
            }
            for future in as_completed(futures):
                step = futures[future]
                try:
                    layer_results[step.id] = future.result()
                except Exception as exc:
                    layer_results[step.id] = (
                        StepResult(
                            step_id=step.id, status="failed", reason="action_exception",
                            error={"error_type": type(exc).__name__, "error_message_tail": redact_sensitive_text(str(exc))[-1024:]},
                        ),
                        [],
                    )

        safety_break = False
        for step in approved_layer:
            step_result, step_runner_results = layer_results[step.id]
            step_results.append(step_result)
            runner_results.extend(step_runner_results)
            processed_step_ids.add(step.id)
            if on_turn is not None:
                try:
                    on_turn(
                        {
                            "step_id": step.id,
                            "status": step_result.status,
                            "reason": step_result.reason,
                            "tool_names": [tool_call.tool_name for tool_call in step.tool_calls],
                        }
                    )
                except Exception as exc:
                    step_result = replace(
                        step_result, status="failed", reason="action_exception",
                        error={"error_type": type(exc).__name__, "error_message_tail": redact_sensitive_text(str(exc))[-1024:]},
                    )
                    step_results[-1] = step_result
                    layer_results[step.id] = (step_result, step_runner_results)
                    # Stop notifying a broken consumer, but retain every completed future.
                    on_turn = None
            if step_result.status == "completed":
                completed_step_ids.add(step.id)
                consecutive_failures = 0
                continue

            if step_result.reason in SAFETY_BREAK_REASONS:
                safety_break = True
                continue
            consecutive_failures += 1
            if consecutive_failures >= config.max_consecutive_failures:
                safety_break = True

        if time_budget_exceeded(started_at, config):
            stop_reason = "time_budget_exceeded"
            # A deadline crossed during the last layer must not become a successful run.
            if all(result.status == "completed" for result in step_results):
                step_results[-1] = replace(step_results[-1], status="failed", reason=stop_reason)
            break
        if safety_break:
            stop_reason = next((result.reason for result, _ in layer_results.values() if result.reason), "execution_stopped")
            break

    for step in blocked_steps(plan, processed_step_ids):
        step_results.append(StepResult(step_id=step.id, status="skipped", reason=stop_reason))

    if journal is not None:
        try:
            journal.validate_artifacts()
        except ExecutionResumeError as exc:
            if step_results:
                step_results[-1] = replace(step_results[-1], status='failed', reason=exc.reason)
    return _build_execution_trace(plan, workspace, run_id, resume_from_run_id, step_results, runner_results, journal)

"""Model plan construction, approval, and execution."""
from __future__ import annotations

import difflib
import hashlib
import inspect
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable

from onecode.kernel.model_provider import (
    MissingModelApiKey,
    ModelExecutionStep,
    ModelOutputError,
    ModelOutputTruncated,
    ModelPlan,
    ModelProviderError,
    ModelProviderTimeout,
    ModelResourceBudgetExceeded,
    OpenAIChatCompletionsProvider,
    OpenAIResponsesProvider,
    api_key_from_env,
    build_provider_config,
    workspace_python_modules,
)
from onecode.kernel.model_runtime_context import _record_kernel_fault
from onecode.kernel.model_shared import _execution_rule_fields, _same_step_retry
from onecode.kernel.runtime_telemetry import resolve_state_governance_mode
from onecode.kernel.execution_contracts import ExecutionPlan, ExecutionStep, ToolCallSpec
from onecode.kernel.execution_engine import execute_plan
from onecode.kernel.execution_tools import redact_sensitive_text
from onecode.kernel.execution_plan_loader import execution_trace_to_dict
from onecode.kernel.core_state_policy import COMPLETE
from onecode.kernel.checkpoint import write_checkpoint, write_ledger
from onecode.kernel.context import create_context
from onecode.kernel.trace import TraceEvent, write_trace_event
from onecode.kernel.safe_agent_router import SafeAgentRoute, route_safe_agent_task
from onecode.kernel.approval_plans import model_plan_requires_approval, persist_approval_plan
from onecode.kernel.patching import PatchIntent, PatchRejected, apply_patch_preview
from onecode.kernel.path_guard import PathGuard, PathGuardError

_MUTATING_MODEL_TOOLS = frozenset({"write_text", "patch_text", "run_command", "git_commit"})


def write_texts_from_plan(plan: ModelPlan) -> list[str]:
    return [f"{asset.path}={asset.content}" for asset in plan.assets]


def plan_actions_from_plan(plan: ModelPlan) -> list[dict[str, str]]:
    actions = [
        {"action_type": "write_text", "path": asset.path, "content": asset.content}
        for asset in plan.assets
    ]
    actions.extend(
        {
            "action_type": "patch_text",
            "path": patch.path,
            "search_block": patch.search_block,
            "replace_block": patch.replace_block,
        }
        for patch in plan.patches
    )
    return actions


def _execution_steps_mutate(steps: list[ModelExecutionStep]) -> bool:
    return any(tool.tool_name in _MUTATING_MODEL_TOOLS for step in steps for tool in step.tool_calls)


def _declared_execution_steps(plan: ModelPlan) -> list[ExecutionStep]:
    return [
        ExecutionStep(
            id=step.id,
            description=step.description,
            depends_on=list(step.depends_on),
            mode=step.mode,  # type: ignore
            tool_calls=[
                ToolCallSpec(
                    tool_name=tool.tool_name,
                    description=tool.description,
                    params=dict(tool.params),
                )
                for tool in step.tool_calls
            ],
        )
        for step in plan.execution_steps
    ]


def _assert_acyclic_steps(steps: list[ExecutionStep]) -> None:
    step_ids = {step.id for step in steps}
    deps_by_id = {step.id: [dep for dep in step.depends_on if dep in step_ids] for step in steps}
    indegree = {step_id: len(deps) for step_id, deps in deps_by_id.items()}
    children: dict[str, list[str]] = {step_id: [] for step_id in step_ids}
    for step_id, deps in deps_by_id.items():
        for dep in deps:
            children[dep].append(step_id)
    queue = [step_id for step_id, deg in indegree.items() if deg == 0]
    visited = 0
    while queue:
        current = queue.pop()
        visited += 1
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if visited != len(step_ids):
        raise ValueError("execution_plan contains dependency cycle")


def _tool_op_fingerprint(tool_name: str, params: dict[str, Any]) -> tuple[str, ...]:
    path = str(params.get("path") or "")
    if tool_name == "write_text":
        return (tool_name, path, str(params.get("content") or ""))
    if tool_name == "patch_text":
        return (
            tool_name,
            path,
            str(params.get("search_block") or ""),
            str(params.get("replace_block") or ""),
        )
    return (tool_name, path)


def execution_plan_from_model_plan(plan: ModelPlan) -> ExecutionPlan:
    declared = _declared_execution_steps(plan) if plan.execution_steps else []
    if not plan.assets and not plan.patches:
        _assert_acyclic_steps(declared)
        return ExecutionPlan(task=plan.task, steps=declared)

    declared_ids = {step.id for step in declared}
    existing_ops: set[tuple[str, ...]] = {
        _tool_op_fingerprint(tool.tool_name, tool.params)
        for step in declared
        for tool in step.tool_calls
        if tool.tool_name in {"write_text", "patch_text"}
    }
    mutating_declared = [
        step for step in declared
        if any(tool.tool_name in _MUTATING_MODEL_TOOLS for tool in step.tool_calls)
    ]
    dependents: dict[str, set[str]] = {}
    for step in declared:
        for dep in step.depends_on:
            dependents.setdefault(dep, set()).add(step.id)
    post_mutation_ids = {step.id for step in mutating_declared}
    frontier = list(post_mutation_ids)
    while frontier:
        cur = frontier.pop()
        for nxt in dependents.get(cur, ()):
            if nxt not in post_mutation_ids:
                post_mutation_ids.add(nxt)
                frontier.append(nxt)
    readonly_declared = [step for step in declared if step.id not in post_mutation_ids]
    post_declared = [step for step in declared if step.id in post_mutation_ids]
    prior_ids = [step.id for step in readonly_declared]

    def _unique_id(prefix: str, index: int) -> str:
        candidate = f"{prefix}-{index}"
        if candidate not in declared_ids:
            declared_ids.add(candidate)
            return candidate
        alt = f"plan-{prefix}-{index}"
        suffix = index
        while alt in declared_ids:
            suffix += 1
            alt = f"plan-{prefix}-{suffix}"
        declared_ids.add(alt)
        return alt

    asset_steps: list[ExecutionStep] = []
    for index, asset in enumerate(plan.assets, start=1):
        fp: tuple[str, ...] = ("write_text", asset.path, asset.content)
        if fp in existing_ops:
            continue
        existing_ops.add(fp)
        asset_steps.append(
            ExecutionStep(
                id=_unique_id("asset", index),
                description=f"write {asset.path}",
                depends_on=list(prior_ids),
                tool_calls=[
                    ToolCallSpec(
                        tool_name="write_text",
                        params={"path": asset.path, "content": asset.content},
                    )
                ],
            )
        )
    asset_step_ids = [step.id for step in asset_steps]

    patch_steps: list[ExecutionStep] = []
    for index, patch in enumerate(plan.patches, start=1):
        fp = ("patch_text", patch.path, patch.search_block, patch.replace_block)
        if fp in existing_ops:
            continue
        existing_ops.add(fp)
        patch_steps.append(
            ExecutionStep(
                id=_unique_id("patch", index),
                description=f"patch {patch.path}",
                depends_on=[*prior_ids, *asset_step_ids],
                tool_calls=[
                    ToolCallSpec(
                        tool_name="patch_text",
                        params={
                            "path": patch.path,
                            "search_block": patch.search_block,
                            "replace_block": patch.replace_block,
                        },
                    )
                ],
            )
        )
    patch_step_ids = [step.id for step in patch_steps]
    mutation_deps = [*asset_step_ids, *patch_step_ids]
    mutating_ids = {step.id for step in mutating_declared}
    wired_post = [
        ExecutionStep(
            id=step.id,
            description=step.description,
            depends_on=(
                list(dict.fromkeys([*step.depends_on, *mutation_deps]))
                if step.id in mutating_ids
                else list(step.depends_on)
            ),
            mode=step.mode,
            tool_calls=list(step.tool_calls),
        )
        for step in post_declared
    ]
    all_steps = [*readonly_declared, *asset_steps, *patch_steps, *wired_post]
    _assert_acyclic_steps(all_steps)
    return ExecutionPlan(task=plan.task, steps=all_steps)


def asset_patch_steps_approved(plan: ModelPlan, approval_callback: Callable[[ExecutionStep], bool]) -> bool:
    approved = True
    for step in execution_plan_from_model_plan(plan).steps:
        if not approval_callback(step):
            approved = False
    return approved


def build_provider(
    api_key: str,
    provider_kind: str,
    endpoint: str | None,
    model: str | None = None,
) -> Any:
    config = build_provider_config(provider_kind, endpoint=endpoint, model=model)
    if config.provider_kind == "responses":
        return OpenAIResponsesProvider(api_key, endpoint=config.endpoint)
    return OpenAIChatCompletionsProvider(api_key, endpoint=config.endpoint, env_key=config.env_key)


def _plan_has_existing_file_rewrite(plan: ModelPlan, workspace: Path) -> bool:
    """Return True if plan attempts to fully rewrite an existing file with write_text/asset."""
    for asset in plan.assets:
        try:
            target = PathGuard.resolve_target(workspace, asset.path)
            if target.is_file() and target.stat().st_size > 0:
                return True
        except (OSError, PathGuardError) as ex:
            _record_kernel_fault("rewrite_probe", ex)
            continue
    for step in plan.execution_steps:
        for tool_call in step.tool_calls:
            if tool_call.tool_name == "write_text":
                path_val = tool_call.params.get("path")
                if isinstance(path_val, str):
                    try:
                        target = PathGuard.resolve_target(workspace, path_val)
                        if target.is_file() and target.stat().st_size > 0:
                            return True
                    except (OSError, PathGuardError) as ex:
                        _record_kernel_fault("rewrite_probe", ex)
                        continue
    return False


def _resolve_governance_mode(run_metadata: dict[str, Any]) -> str:
    """Resolve execution posture independently of prompt-governance verbosity.

    Existing state/metadata precedence remains; only known posture values may
    override a state-derived decision. ONECODE_GOVERNANCE_MODE belongs to the
    off/evidence/full presentation domain and cannot select an execution mode.
    """
    modes = {"autonomous", "guarded", "degraded"}
    mode = run_metadata.get("governance_mode")
    if isinstance(mode, str) and mode.strip().lower() in modes:
        return mode.strip().lower()
    profile = run_metadata.get("runtime_profile")
    profile_mode = profile.get("governance_mode") if isinstance(profile, dict) else None
    if isinstance(profile_mode, str) and profile_mode.strip().lower() in modes:
        return profile_mode.strip().lower()
    raw_status = run_metadata.get("status_code")
    if raw_status is None:
        raw_status = run_metadata.get("task_status_code")
    if raw_status is not None:
        try:
            status_int = int(raw_status)
            return resolve_state_governance_mode(status_int)
        except (TypeError, ValueError, KeyError) as ex:
            _record_kernel_fault("governance_mode", ex)
    configured = os.environ.get("ONECODE_PLANNING_MODE", "autonomous").strip().lower()
    return configured if configured in modes else "autonomous"


def execute_model_plan(
    plan: ModelPlan,
    workspace: Path,
    http_timeout_seconds: float,
    run_id: str | None,
    resume_from_run_id: str | None,
    run_metadata: dict[str, Any],
    require_explicit_approval: bool = True,
    approval_callback: Callable[[ExecutionStep], bool] | None = None,
    on_turn: Callable[[dict[str, Any]], None] | None = None,
    *,
    _continue_run: bool = False,
) -> dict[str, Any]:
    from onecode.kernel.workspace_lock import workspace_execution_lock

    with workspace_execution_lock(workspace):
        return _execute_model_plan_locked(
            plan,
            workspace,
            http_timeout_seconds,
            run_id,
            resume_from_run_id,
            run_metadata,
            require_explicit_approval=require_explicit_approval,
            approval_callback=approval_callback,
            on_turn=on_turn,
            _continue_run=_continue_run,
        )


def _execute_model_plan_locked(
    plan: ModelPlan,
    workspace: Path,
    http_timeout_seconds: float,
    run_id: str | None,
    resume_from_run_id: str | None,
    run_metadata: dict[str, Any],
    require_explicit_approval: bool = True,
    approval_callback: Callable[[ExecutionStep], bool] | None = None,
    on_turn: Callable[[dict[str, Any]], None] | None = None,
    *,
    _continue_run: bool = False,
) -> dict[str, Any]:
    governance_mode = _resolve_governance_mode(run_metadata)
    if governance_mode == "degraded" and _plan_has_existing_file_rewrite(plan, workspace):
        total_items = len(plan.assets) + len(plan.patches) + len(plan.execution_steps)
        return {
            "run_id": run_id,
            "status": "halted",
            "reason": "degraded_mode_disallows_full_file_rewrite",
            "partial": True,
            "governance_mode": "degraded",
            "permitted_actions": ["read", "diagnose", "minimal_patch"],
            "requested_count": total_items,
            "completed_count": 0,
            "skipped_count": total_items,
            "failed_count": 0,
            "assets": [],
        } | run_metadata
    if plan.execution_steps:
        context = create_context(workspace_root=workspace, run_id=run_id, resume_from_run_id=resume_from_run_id,
                                 new_run=not _continue_run)
        compiled_plan = execution_plan_from_model_plan(plan)
        trace = execute_plan(
            compiled_plan,
            workspace=workspace,
            run_id=context.run_id,
            resume_from_run_id=resume_from_run_id,
            approval_callback=approval_callback,
            require_explicit_approval=require_explicit_approval,
            on_turn=on_turn,
            _continue_run=True,
        )
        trace_dict = execution_trace_to_dict(trace)
        requested_count = len(compiled_plan.steps)
        completed_count = sum(step.status == "completed" for step in trace.step_results)
        skipped_count = sum(step.status == "skipped" for step in trace.step_results)
        failed_count = sum(step.status == "failed" for step in trace.step_results)
        status = "completed" if trace.success else "halted"
        rule_fields = _execution_rule_fields(
            trace,
            status=status,
            requested_count=requested_count,
            completed_count=completed_count,
            skipped_count=skipped_count,
            failed_count=failed_count,
        )
        result = {
            "run_id": context.run_id,
            "status": status,
            "reason": trace.reason,
            "partial": not trace.success,
            "intent_type": "execution_plan",
            "manifest_path": str(context.manifest_path),
            "ledger_path": str(context.evidence_root / "ledger.json"),
            "requested_count": requested_count,
            "completed_count": completed_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "assets": [],
            "execution_trace": trace_dict,
            **rule_fields,
        } | run_metadata
        write_checkpoint(
            context=context,
            payload={"execution_trace": trace_dict},
            next_state=COMPLETE,
            status=result["status"],
            partial=result["partial"],
            reason=result["reason"],
            intent_type="execution_plan",
            decision="allowed",
            status_code=rule_fields.get("status_code", trace.global_status_code),
            transition_action=rule_fields.get("transition_action"),
            transition_reason=rule_fields.get("transition_reason"),
            duration_ms=0,
            run_control={
                "global_status_code": trace.global_status_code,
                "global_transition_action": trace.global_transition.action if trace.global_transition else None,
                "global_transition_reason": trace.global_transition.reason if trace.global_transition else None,
                "global_entropy": trace.global_entropy,
                "global_entropy_decision": trace.global_entropy_decision,
                "global_entropy_reason": trace.global_entropy_reason,
            },
        )
        write_ledger(context, result)
        return result
    if require_explicit_approval and approval_callback is None:
        return {
            "run_id": run_id,
            "status": "halted",
            "reason": "approval_required",
            "partial": True,
            "requested_count": len(plan.assets) + len(plan.patches),
            "completed_count": 0,
            "skipped_count": len(plan.assets) + len(plan.patches),
            "failed_count": 0,
            "assets": [],
        } | run_metadata
    if approval_callback is not None and not asset_patch_steps_approved(plan, approval_callback):
        return {
            "run_id": run_id,
            "status": "halted",
            "reason": "approval_rejected",
            "partial": True,
            "requested_count": len(plan.assets) + len(plan.patches),
            "completed_count": 0,
            "skipped_count": len(plan.assets) + len(plan.patches),
            "failed_count": 0,
            "assets": [],
        } | run_metadata
    from onecode.kernel.runner import run_task
    from onecode.kernel.state_records import public_state_record

    result = run_task(
        plan.task,
        workspace=workspace,
        http_timeout_seconds=http_timeout_seconds,
        run_id=run_id,
        resume_from_run_id=resume_from_run_id,
        plan_actions=plan_actions_from_plan(plan),
        run_metadata=run_metadata,
        _continue_run=_continue_run,
    )
    return public_state_record(result)


def resolve_safe_agent_planning_context(
    task: str,
    task_mode: str | None,
    safe_agent_route: SafeAgentRoute | None,
) -> tuple[SafeAgentRoute | None, dict[str, Any]]:
    route = safe_agent_route
    if task_mode is not None and route is None:
        route = route_safe_agent_task(task)
    safe_agent_context = (
        route.to_planning_context()
        if route is not None
        else {"status": "not_requested", "safety_boundary": "method_only"}
    )
    return route, {"task_mode": task_mode, "safe_agent": safe_agent_context}


def invalid_safe_agent_result(model_context: Any, trace_path: Path, route: SafeAgentRoute) -> dict[str, Any]:
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=model_context.run_id,
            run_id=model_context.run_id,
            span_id="safe-agent-route",
            parent_span_id="run",
            event_type="safe_agent_route_rejected",
            status="halted",
            payload=route.to_planning_context(),
        ),
    )
    return {
        "run_id": model_context.run_id,
        "status": "halted",
        "reason": "safe_agent_router_invalid",
        "partial": True,
        "intent_type": "safe_agent_route",
        "trace_id": model_context.run_id,
        "trace_path": str(trace_path),
        "manifest_path": None,
        "ledger_path": None,
        "requested_count": 0,
        "completed_count": 0,
        "skipped_count": 0,
        "failed_count": 1,
        "assets": [],
        "safe_agent": route.to_planning_context(),
    }


def no_action_result(
    *,
    model_context: Any,
    trace_path: Path,
    plan: ModelPlan,
    provider_config: Any,
    resolved_model: str,
    safe_agent_context: object,
) -> dict[str, Any]:
    return {
        "run_id": model_context.run_id,
        "status": "halted",
        "reason": "no_actionable_plan",
        "detail": plan.no_action_reason,
        "partial": True,
        "intent_type": "no_action",
        "trace_id": model_context.run_id,
        "trace_path": str(trace_path),
        "manifest_path": None,
        "ledger_path": None,
        "requested_count": 0,
        "completed_count": 0,
        "skipped_count": 0,
        "failed_count": 1,
        "assets": [],
        "model_provider": "openai" if provider_config.env_key == "OPENAI_API_KEY" else provider_config.provider_kind,
        "model": resolved_model,
        "safe_agent": safe_agent_context,
    }


def pending_approval_result(
    *,
    workspace: Path,
    model_context: Any,
    trace_path: Path,
    plan: ModelPlan,
    provider_config: Any,
    resolved_model: str,
    safe_agent_context: object,
    user_task: str = "",
) -> dict[str, Any]:
    model_provider = "openai" if provider_config.env_key == "OPENAI_API_KEY" else provider_config.provider_kind
    stored = persist_approval_plan(
        workspace,
        plan,
        model_metadata={
            "model": resolved_model,
            "model_provider": model_provider,
            "safe_agent": safe_agent_context,
            "user_task": user_task[:4000],
        },
    )
    compiled_plan = execution_plan_from_model_plan(plan)
    tool_names = [tool.tool_name for step in compiled_plan.steps for tool in step.tool_calls]
    return {
        "run_id": model_context.run_id,
        "status": "halted",
        "reason": "approval_required",
        "partial": False,
        "intent_type": "execution_plan",
        "trace_id": model_context.run_id,
        "trace_path": str(trace_path),
        "manifest_path": None,
        "ledger_path": None,
        "requested_count": len(compiled_plan.steps),
        "completed_count": 0,
        "skipped_count": 0,
        "failed_count": 0,
        "assets": [],
        "plan_id": stored.plan_id,
        "plan_sha256": stored.plan_sha256,
        "plan_summary": {
            "task": plan.task,
            "step_count": len(compiled_plan.steps),
            "asset_count": len(plan.assets),
            "patch_count": len(plan.patches),
            "tool_names": tool_names,
            "actions": approval_action_summaries(plan, workspace),
        },
        "model_provider": model_provider,
        "model": resolved_model,
        "safe_agent": safe_agent_context,
    }


def approval_action_summaries(plan: ModelPlan, workspace: Path) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for step in execution_plan_from_model_plan(plan).steps:
        for tool_call in step.tool_calls:
            params = tool_call.params
            if tool_call.tool_name == "write_text":
                actions.append(
                    _with_change_diff(
                        workspace,
                        tool_call.tool_name,
                        params,
                        _write_approval_summary(
                            "write_text",
                            params.get("path"),
                            params.get("content"),
                        ),
                    )
                )
            elif tool_call.tool_name == "patch_text":
                actions.append(
                    _with_change_diff(
                        workspace,
                        tool_call.tool_name,
                        params,
                        _patch_approval_summary(
                            params.get("path"),
                            params.get("search_block"),
                            params.get("replace_block"),
                        ),
                    )
                )
            elif tool_call.tool_name == "run_command":
                argv = params.get("argv")
                actions.append(
                    {
                        "tool": "run_command",
                        "argv": [redact_sensitive_text(item) for item in argv] if isinstance(argv, list) else [],
                        "timeout_seconds": params.get("timeout_seconds", 60),
                    }
                )
            elif tool_call.tool_name == "git_commit":
                actions.append(_with_change_diff(workspace, tool_call.tool_name, params, {"tool": "git_commit"}))
            elif tool_call.tool_name.startswith("mcp."):
                from onecode.kernel.execution_tools import default_tool_registry
                from onecode.kernel.mcp_client import load_mcp_servers

                registry = default_tool_registry()
                load_mcp_servers(registry, workspace)
                tool = registry.get(tool_call.tool_name)
                command = list(tool.command) if tool is not None and hasattr(tool, "command") else []
                from onecode.kernel.mcp_client import _mcp_host_execution

                actions.append(
                    {
                        "tool": tool_call.tool_name,
                        "command": command,
                        "arguments": params.get("arguments", {}),
                        "host_execution": _mcp_host_execution(),
                    }
                )
            else:
                summary: dict[str, Any] = {"tool": tool_call.tool_name}
                for key in ("path", "query", "max_entries", "max_matches"):
                    value = params.get(key)
                    if isinstance(value, (str, int)) and not isinstance(value, bool):
                        summary[key] = redact_sensitive_text(value) if isinstance(value, str) else value
                actions.append(summary)
    return actions


def _with_change_diff(workspace: Path, tool_name: str, params: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    summary["diff"] = _change_diff(workspace, tool_name, params)
    return summary


def _change_diff(workspace: Path, tool_name: str, params: dict[str, Any]) -> str:
    if tool_name == "write_text" and isinstance(params.get("path"), str):
        content = params.get("content") if isinstance(params.get("content"), str) else ""
        return _unified_diff(params["path"], _preview_text(workspace, params["path"]), content)  # type: ignore
    if tool_name == "patch_text":
        path = params.get("path") if isinstance(params.get("path"), str) else ""
        search = params.get("search_block") if isinstance(params.get("search_block"), str) else ""
        replace = params.get("replace_block") if isinstance(params.get("replace_block"), str) else ""
        try:
            preview = apply_patch_preview(workspace, PatchIntent(path=path, search_block=search, replace_block=replace))  # type: ignore
        except (PatchRejected, PathGuardError, OSError, ValueError):
            return ""
        return preview.diff[:100_000]
    if tool_name == "git_commit" and isinstance(params.get("paths"), list):
        parts = []
        for path in params["paths"]:
            if isinstance(path, str):
                parts.append(_unified_diff(path, _git_head_text(workspace, path), _preview_text(workspace, path)))
        return "".join(parts)[:100_000]
    return ""


def _preview_text(workspace: Path, relative_path: str) -> str:
    try:
        target = PathGuard.resolve_target(workspace, relative_path)
    except PathGuardError:
        return ""
    if not target.is_file():
        return ""
    return target.read_text(encoding="utf-8")


def _git_head_text(workspace: Path, relative_path: str) -> str:
    completed = subprocess.run(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "show",
            f"HEAD:{relative_path}",
        ],
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if completed.returncode != 0:
        return ""
    return completed.stdout


def _unified_diff(path: str, before: str, after: str) -> str:
    diff = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )
    return diff[:100_000]


def _write_approval_summary(tool: str, path: Any, content: Any) -> dict[str, Any]:
    text = content if isinstance(content, str) else ""
    return {
        "tool": tool,
        "path": path if isinstance(path, str) else "",
        "content_bytes": len(text.encode("utf-8")),
        "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "content_preview": redact_sensitive_text(text[:500]),
        "content_truncated": len(text) > 500,
    }


def _patch_approval_summary(path: Any, search_block: Any, replace_block: Any) -> dict[str, Any]:
    search = search_block if isinstance(search_block, str) else ""
    replace = replace_block if isinstance(replace_block, str) else ""
    return {
        "tool": "patch_text",
        "path": path if isinstance(path, str) else "",
        "search_preview": redact_sensitive_text(search[:500]),
        "replace_preview": redact_sensitive_text(replace[:500]),
        "search_sha256": hashlib.sha256(search.encode("utf-8")).hexdigest(),
        "replace_sha256": hashlib.sha256(replace.encode("utf-8")).hexdigest(),
        "truncated": len(search) > 500 or len(replace) > 500,
    }


def maybe_pending_approval_result(
    required: bool,
    workspace: Path,
    model_context: Any,
    trace_path: Path,
    plan: ModelPlan,
    provider_config: Any,
    resolved_model: str,
    planning_context: dict[str, Any],
    user_task: str = "",
    approval_mode: str = "strict",
) -> dict[str, Any] | None:
    if not required or not model_plan_requires_approval(plan, mode=approval_mode):
        return None
    return pending_approval_result(
        workspace=workspace,
        model_context=model_context,
        trace_path=trace_path,
        plan=plan,
        provider_config=provider_config,
        resolved_model=resolved_model,
        safe_agent_context=planning_context["safe_agent"],
        user_task=user_task,
    )


def early_model_plan_result(
    *,
    require_explicit_approval: bool,
    workspace: Path,
    model_context: Any,
    trace_path: Path,
    plan: ModelPlan,
    provider_config: Any,
    resolved_model: str,
    planning_context: dict[str, Any],
    user_task: str = "",
    approval_mode: str = "strict",
) -> dict[str, Any] | None:
    if plan.no_action_reason is not None:
        return no_action_result(
            model_context=model_context,
            trace_path=trace_path,
            plan=plan,
            provider_config=provider_config,
            resolved_model=resolved_model,
            safe_agent_context=planning_context["safe_agent"],
        )
    return maybe_pending_approval_result(
        require_explicit_approval,
        workspace,
        model_context,
        trace_path,
        plan,
        provider_config,
        resolved_model,
        planning_context,
        user_task=user_task,
        approval_mode=approval_mode,
    )


def resolve_model_runtime(
    provider_kind: str,
    endpoint: str | None,
    model: str | None,
    api_key: str | None,
) -> tuple[Any, str, str]:
    provider_config = build_provider_config(provider_kind, endpoint=endpoint, model=model)
    resolved_api_key = api_key if api_key is not None else api_key_from_env(
        provider_kind=provider_config.provider_kind, endpoint=endpoint, model=model
    )
    if resolved_api_key is None:
        raise MissingModelApiKey(f"{provider_config.env_key} is required for model-backed runs")
    return provider_config, provider_config.model, resolved_api_key


def validate_model_task_limits(http_timeout_seconds: float, max_repair_attempts: int) -> None:
    if isinstance(http_timeout_seconds, bool) or not isinstance(http_timeout_seconds, (int, float)) or http_timeout_seconds <= 0:
        raise ValueError("http_timeout_seconds must be greater than zero")
    if isinstance(max_repair_attempts, bool) or not isinstance(max_repair_attempts, int) or max_repair_attempts < 0:
        raise ValueError("max_repair_attempts must be a non-negative integer")


def traced_provider_plan(
    *,
    provider: Any,
    task: str,
    model_context: Any,
    trace_path: Path,
    provider_config: Any,
    resolved_model: str,
    http_timeout_seconds: float,
    planning_context: dict[str, Any],
    span_id: str,
) -> tuple[ModelPlan | None, dict[str, Any] | None]:
    started_at = time.monotonic()
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=model_context.run_id,
            run_id=model_context.run_id,
            span_id=span_id,
            parent_span_id="run",
            event_type="model_call_started",
            status="started",
            payload={
                "provider": provider_config.provider_kind,
                "model": resolved_model,
            },
        ),
    )
    try:
        from onecode.kernel.model_budget import begin_model_turn, budget_provider_call

        with begin_model_turn():
            plan = budget_provider_call(provider, task, lambda: _create_provider_plan(
                provider, task, model=resolved_model, http_timeout_seconds=http_timeout_seconds,
                planning_context=planning_context,
                known_modules=workspace_python_modules(Path(model_context.workspace_root)),
                workspace_root=Path(model_context.workspace_root),
            ))
    except (ModelProviderError, ValueError) as exc:
        if isinstance(exc, ModelResourceBudgetExceeded):
            reason = "resource_budget_exceeded"
        elif isinstance(exc, ModelProviderTimeout):
            reason = "model_provider_timeout"
        elif isinstance(exc, ModelProviderError):
            reason = "model_provider_error"
        elif str(exc) == "plan must include at least one asset":
            reason = "no_actionable_plan"
        elif isinstance(exc, ModelOutputTruncated) or str(exc) == "model response was truncated":
            reason = "resource_budget_exceeded"
        else:
            reason = "invalid_model_plan"
        status_code = getattr(exc, "status_code", None)
        response_text = getattr(exc, "response_text", None)
        elapsed_ms = max(0, int((time.monotonic() - started_at) * 1000))
        failure = {
            "provider": provider_config.provider_kind,
            "model": resolved_model,
            "task_sha256": hashlib.sha256(task.encode("utf-8")).hexdigest(),
            "failure_kind": reason,
            "detail": str(exc)[:500],
            "elapsed_ms": elapsed_ms,
            "retryable": False,
            "safe_agent": planning_context["safe_agent"],
        }
        if status_code is not None:
            failure["status_code"] = status_code
        if response_text is not None:
            failure["response_text"] = response_text[:500]
        budget_state = getattr(exc, "budget_state", None)
        if isinstance(budget_state, dict):
            failure["budget_state"] = dict(budget_state)
        if isinstance(exc, ModelOutputError):
            failure["output_boundary"] = exc.output_boundary
            if exc.finish_reason is not None:
                failure["finish_reason"] = exc.finish_reason[:100]
            if exc.response_id is not None:
                failure["response_id"] = exc.response_id[:256]
        if isinstance(exc, ModelResourceBudgetExceeded):
            failure["local_budget_exhausted"] = True
        write_trace_event(
            trace_path,
            TraceEvent(
                trace_id=model_context.run_id,
                run_id=model_context.run_id,
                span_id=span_id,
                parent_span_id="run",
                event_type="model_call_failed",
                status="halted",
                duration_ms=elapsed_ms,
                payload=failure,
            ),
        )
        return None, failure
    elapsed_ms = max(0, int((time.monotonic() - started_at) * 1000))
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=model_context.run_id,
            run_id=model_context.run_id,
            span_id=span_id,
            parent_span_id="run",
            event_type="model_call_completed",
            status="completed",
            duration_ms=elapsed_ms,
            payload={
                "provider": provider_config.provider_kind,
                "model": resolved_model,
                "asset_count": len(plan.assets),
                "patch_count": len(plan.patches),
                "execution_step_count": len(plan.execution_steps),
                "no_action": plan.no_action_reason is not None,
            },
        ),
    )
    return plan, None


def traced_provider_plan_retrying(**kwargs: Any) -> tuple[ModelPlan | None, dict[str, Any] | None]:
    from onecode.kernel.model_budget import begin_model_turn

    with begin_model_turn():
        plan, failure = traced_provider_plan(**kwargs)
        if not _same_step_retry(failure):
            return plan, failure
        retry_kwargs = dict(kwargs)
        retry_kwargs["span_id"] = f"{kwargs['span_id']}-retry"
        return traced_provider_plan(**retry_kwargs)


def failed_model_result(
    model_context: Any, failure: dict[str, Any]
) -> dict[str, Any]:
    from onecode.kernel.runner import halted_result

    res = halted_result(
        model_context,
        reason=str(failure.get("failure_kind") or failure.get("reason") or "model_failed"),
        payload=failure,
        trace_id=model_context.run_id,
        checkpoint_intent_type="model_plan",
        write_checkpoint_evidence=True,
    )
    res["failure_kind"] = failure.get("failure_kind")
    res["detail"] = failure.get("detail") or failure.get("reason") or ""
    if "status_code" in failure:
        res["status_code"] = failure["status_code"]
    if "response_text" in failure:
        res["response_text"] = failure["response_text"]
    return res


def _initial_model_plan(
    *,
    task: str,
    max_repair_attempts: int,
    provider: Any,
    model_context: Any,
    trace_path: Path,
    provider_config: Any,
    resolved_model: str,
    http_timeout_seconds: float,
    planning_context: dict[str, Any],
) -> tuple[ModelPlan | None, dict[str, Any] | None, bool]:
    from onecode.kernel.model_guidance import narrow_plan_prompt
    plan, failure = traced_provider_plan_retrying(
        provider=provider,
        task=task,
        model_context=model_context,
        trace_path=trace_path,
        provider_config=provider_config,
        resolved_model=resolved_model,
        http_timeout_seconds=http_timeout_seconds,
        planning_context=planning_context,
        span_id="model-call",
    )
    narrowed = False
    if failure is not None and max_repair_attempts > 0 and not failure.get("local_budget_exhausted"):
        kind = failure.get("failure_kind")
        if kind in {"resource_budget_exceeded", "invalid_model_plan"}:
            narrowed = True
            plan, failure = traced_provider_plan_retrying(
                provider=provider,
                task=narrow_plan_prompt(task, failure),
                model_context=model_context,
                trace_path=trace_path,
                provider_config=provider_config,
                resolved_model=resolved_model,
                http_timeout_seconds=http_timeout_seconds,
                planning_context=planning_context,
                span_id="model-narrow-1",
            )
        elif kind in {"http_timeout", "provider_failure", "model_provider_timeout", "model_provider_error"} and http_timeout_seconds > 0.05:
            probe_prompt = f"Simplified instruction: {task.strip()[:1000]}\nProvide minimal valid JSON model plan."
            plan, failure = traced_provider_plan_retrying(
                provider=provider,
                task=probe_prompt,
                model_context=model_context,
                trace_path=trace_path,
                provider_config=provider_config,
                resolved_model=resolved_model,
                http_timeout_seconds=min(http_timeout_seconds, 30.0),
                planning_context=planning_context,
                span_id="model-call-probe-1",
            )
    return plan, failure, narrowed


def _run_plan_metadata(provider_config: Any, resolved_model: str, plan: ModelPlan, safe_agent: Any) -> dict[str, Any]:
    return {
        "model_provider": "openai" if provider_config.env_key == "OPENAI_API_KEY" else provider_config.provider_kind,
        "model": resolved_model,
        "model_plan_task": plan.task,
        "model_plan_asset_count": len(plan.assets),
        "model_plan_patch_count": len(plan.patches),
        "model_plan_execution_step_count": len(plan.execution_steps),
        "safe_agent": safe_agent,
    }


def _create_provider_plan(
    provider: Any,
    task: str,
    *,
    model: str,
    http_timeout_seconds: float,
    planning_context: dict[str, Any],
    known_modules: set[str] | None = None,
    workspace_root: Path | None = None,
) -> ModelPlan:
    parameters = inspect.signature(provider.create_plan).parameters
    kwargs: dict[str, Any] = {
        "model": model,
        "http_timeout_seconds": http_timeout_seconds,
    }
    if "planning_context" in parameters:
        kwargs["planning_context"] = planning_context
    if "known_modules" in parameters:
        kwargs["known_modules"] = known_modules
    if "existing_preset_tests" in parameters and workspace_root is not None:
        from onecode.kernel.preset_tests import preset_test_hashes

        kwargs["existing_preset_tests"] = set(preset_test_hashes(workspace_root))
    return provider.create_plan(task, **kwargs)



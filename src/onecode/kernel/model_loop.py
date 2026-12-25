import os
from pathlib import Path
from typing import Any

from onecode.kernel.model_provider import (
    ModelPlan as ModelPlan,
)
from onecode.kernel.model_runtime_context import (
    _KERNEL_WARNINGS,
    ModelTaskRequest as ModelTaskRequest,
    ModelTaskRuntimeContext,
    _merge_kernel_warnings,
    _record_kernel_fault as _record_kernel_fault,
)
from onecode.kernel.execution_contracts import ExecutionStep as ExecutionStep
from onecode.kernel.context import create_context
from onecode.kernel.safe_agent_router import SafeAgentRoute as SafeAgentRoute
from onecode.kernel.read_preface import with_preface

from onecode.kernel.model_guidance import (  # noqa: F401
    _accepted_relative_python,
    _cached_workspace_scale_stats,
    _contract_spec_snippet,
    _extract_targeted_assertions,
    _format_repair_guidance,
    _required_files_landed,
    _stagnation_alert,
    _structural_alerts,
    data_contract_guidance,
    file_write_slots,
    format_repair_diagnostics,
    format_verifier_diagnostics,
    initial_asset_prompt,
    missing_required_files,
    named_python_files,
    narrow_plan_prompt,
    protected_python_files,
    repair_prompt,
    required_python_files,
    resolve_task_envelope,
    workspace_scale_stats,
)
from onecode.kernel.model_planning import (  # noqa: F401
    _change_diff,
    _create_provider_plan,
    _declared_execution_steps,
    _execution_steps_mutate,
    _git_head_text,
    _initial_model_plan,
    _patch_approval_summary,
    _preview_text,
    _run_plan_metadata,
    _unified_diff,
    _with_change_diff,
    _write_approval_summary,
    approval_action_summaries,
    asset_patch_steps_approved,
    build_provider,
    early_model_plan_result,
    execute_model_plan,
    execution_plan_from_model_plan,
    failed_model_result,
    invalid_safe_agent_result,
    maybe_pending_approval_result,
    no_action_result,
    pending_approval_result,
    plan_actions_from_plan,
    resolve_model_runtime,
    resolve_safe_agent_planning_context,
    traced_provider_plan,
    traced_provider_plan_retrying,
    validate_model_task_limits,
    write_texts_from_plan,
)
from onecode.kernel.model_repair import (  # noqa: F401
    _build_repair_metadata,
    _build_repair_prompt_context,
    _close_narrow_sequence,
    _compute_repair_cooldown,
    _detail_mentions_tests,
    _drop_protected_changes,
    _enrich_workload_metadata,
    _enrich_failed_model_with_repair_state,
    _execution_rule_fields,
    _finish_verified_task,
    _generate_missing_artifacts,
    _is_test_path,
    _merge_narrow_results,
    _modified_paths_from_result,
    _plan_has_existing_file_rewrite,
    _plan_user_rejected_result,
    _repair_diff_blocks,
    _repair_roots,
    _repair_source_block,
    _repair_touches_tests,
    _resolve_governance_mode,
    _resolve_host_verifier_path,
    _restore_workspace_snapshot,
    _run_model_task_repair_loop,
    _same_step_retry,
    _snapshot_workspace_files,
    _src_files_for_repair,
    _validate_repair_plan_safety,
    _with_sandbox_tests,
    _write_following_narrow_files,
    is_patch_only_repair_plan,
    ledger_fields_for_state,
    merge_repair_result,
    repair_rejected_result,
    synthesize_single_asset_repair,
)
from onecode.kernel.model_terminal import (  # noqa: F401
    _run_terminal_model_task,
    public_terminal_result,
)
from onecode.kernel.state_records import public_state_record

def run_model_task(
    task: str | ModelTaskRequest,
    workspace: Path | None = None,
    *legacy_args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    from onecode.kernel.model_provider import begin_model_usage, finish_model_usage
    from onecode.kernel.workspace_lock import workspace_execution_lock

    request = ModelTaskRequest.from_call(task, workspace, *legacy_args, **kwargs)
    from onecode.kernel.model_budget import model_budget_scope
    effective_scope = (request.execution_scope or os.environ.get("ONECODE_EXECUTION_SCOPE") or "full_terminal").strip().lower()
    bucket: list[str] = []
    token = _KERNEL_WARNINGS.set(bucket)
    usage_token: Any = begin_model_usage()
    try:
        with workspace_execution_lock(request.workspace, read_only=(effective_scope == "read_only")):
            with model_budget_scope(request.runtime_budget, default_requests=3 * (request.max_turns or 40)) as budget:
                result = _execute_model_task(request)
                result["model_budget"] = budget.snapshot()
            usage = finish_model_usage(usage_token)
            usage_token = None
            if isinstance(result, dict):
                result["model_usage"] = usage
                if result.get("run_id") and (result.get("evidence_mode") == "wal" or result.get("ledger_path")):
                    from onecode.kernel.run_inspection import write_result_ledger

                    # An earlier finalization failure is an unresolved persistence event.
                    # Do not silently retry it through a different writer while attaching usage.
                    if result.get('wal_write_status') != 'failed':
                        write_result_ledger(request.workspace, result)
    finally:
        if usage_token is not None:
            usage = finish_model_usage(usage_token)
        _KERNEL_WARNINGS.reset(token)
    return public_state_record(public_terminal_result(_merge_kernel_warnings(result, bucket)))


def _execute_model_task(
    request: ModelTaskRequest | str,
    workspace: Path | None = None,
    *legacy_args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    req = ModelTaskRequest.from_call(request, workspace, *legacy_args, **kwargs)
    if req.verifier_specs is not None:
        from dataclasses import replace
        from onecode.kernel.verifier_targets import normalize_verifier_specs

        req = replace(req, verifier_specs=normalize_verifier_specs(req.workspace, req.verifier_specs))
        if req.sandbox_config is not None and req.sandbox_config.workspace.resolve() != req.workspace.resolve():
            raise ValueError("verifier sandbox workspace mismatch")
    task = with_preface(req.task, req.preface)
    validate_model_task_limits(req.http_timeout_seconds, req.max_repair_attempts)
    if req.provider is None:
        provider_config, resolved_model, resolved_api_key = resolve_model_runtime(
            req.provider_kind, req.endpoint, req.model, req.api_key
        )
        active_provider = build_provider(
            resolved_api_key, provider_config.provider_kind, req.endpoint, model=req.model
        )
        from onecode.kernel.effective_model_config import resolve_fallback_endpoints
        from onecode.kernel.model_config import read_model_config

        try:
            stored_cfg = read_model_config(include_secret=True)
        except (OSError, ValueError):
            stored_cfg = {}
        fb_configs = resolve_fallback_endpoints(
            os.environ,
            stored_cfg,
            primary_endpoint=provider_config.endpoint,
            default_provider=provider_config.provider_kind,
            default_model=resolved_model,
        )
        fallback_providers = tuple(
            (
                build_provider(fb.api_key, fb.provider, fb.endpoint, model=fb.model or resolved_model),
                fb.model or resolved_model,
            )
            for fb in fb_configs
        )
        if fallback_providers:
            if hasattr(active_provider, "turn_wire_max_attempts"):
                active_provider.turn_wire_max_attempts = 1
            for fb_provider, _ in fallback_providers:
                if hasattr(fb_provider, "turn_wire_max_attempts"):
                    fb_provider.turn_wire_max_attempts = 1
    else:
        # An explicitly injected provider (normally a local test/provider adapter)
        # owns authentication itself. Do not require or consult process-global API
        # credentials before dispatching it. Resolve only the public route/model
        # metadata needed for evidence and prompts; production-built providers keep
        # the fail-closed key requirement above.
        from onecode.kernel.model_provider import build_provider_config

        provider_config = build_provider_config(req.provider_kind, endpoint=req.endpoint, model=req.model)
        resolved_model = provider_config.model
        active_provider = req.provider
        fallback_providers = ()
    route, planning_context = resolve_safe_agent_planning_context(task, req.task_mode, req.safe_agent_route)
    if req.verifier_specs is not None:
        planning_context = {**planning_context, "verifier_targets": [
            {"id": spec.id, "command": list(spec.command), "cwd": spec.cwd, "timeout_ms": spec.timeout_ms}
            for spec in req.verifier_specs
        ]}
    model_context = create_context(
        workspace_root=req.workspace,
        run_id=req.run_id,
        resume_from_run_id=req.resume_from_run_id,
        new_run=True,
    )
    trace_path = model_context.evidence_root / "trace.jsonl"
    from onecode.kernel.run_inspection import ledger_matches_workspace
    ledger_mismatch = ledger_matches_workspace(req.workspace)
    if ledger_mismatch is not None:
        return failed_model_result(model_context, {"failure_kind": ledger_mismatch, "reason": ledger_mismatch})
    if route is not None and route.status == "invalid":
        return invalid_safe_agent_result(model_context, trace_path, route)

    effective_agent_mode = (req.agent_mode or os.environ.get("ONECODE_AGENT_MODE") or "classic").strip().lower()
    effective_scope = (req.execution_scope or os.environ.get("ONECODE_EXECUTION_SCOPE") or "full_terminal").strip().lower()
    is_phased = req.phased or (effective_agent_mode in {"phased", "phased_terminal"}) or (os.environ.get("ONECODE_PHASED_SESSION", "").lower() in {"1", "true", "yes"})
    runtime_ctx = ModelTaskRuntimeContext(
        task=task,
        workspace=req.workspace,
        max_repair_attempts=req.max_repair_attempts,
        active_provider=active_provider,
        model_context=model_context,
        trace_path=trace_path,
        provider_config=provider_config,
        resolved_model=resolved_model,
        http_timeout_seconds=req.http_timeout_seconds,
        planning_context=planning_context,
        run_id=model_context.run_id,
        resume_from_run_id=req.resume_from_run_id,
        require_explicit_approval=req.require_explicit_approval,
        approval_mode=req.approval_mode,
        execution_approval=req.execution_approval,
        on_turn=req.on_turn,
        sandbox_config=req.sandbox_config,
        plan_approval=req.plan_approval,
        max_turns=req.max_turns,
        phased=is_phased,
        execution_scope=effective_scope,
        rollback_on_failure=req.rollback_on_failure,
        verifier_specs=req.verifier_specs,
        require_modification=req.require_modification,
        runtime_budget=req.runtime_budget,
        fallback_providers=fallback_providers,
    )
    if effective_agent_mode in {"terminal", "phased", "phased_terminal"} or is_phased:
        return _run_terminal_model_task(runtime_ctx)
    plan, failure, narrowed = _initial_model_plan(**runtime_ctx.plan_kwargs())
    if failure is not None or plan is None:
        return failed_model_result(model_context, failure if isinstance(failure, dict) else {"failure_kind": "invalid_model_plan"})
    plan = _drop_protected_changes(plan, task)
    if plan.no_action_reason is not None or req.execution_approval is None:
        early_result = early_model_plan_result(**runtime_ctx.early_plan_kwargs(plan))
        if early_result is not None:
            return early_result
    if req.plan_approval is not None and not req.plan_approval(plan):
        return _plan_user_rejected_result(plan, req.run_id, provider_config, resolved_model)
    run_metadata = _run_plan_metadata(provider_config, resolved_model, plan, planning_context["safe_agent"])
    if req.host_verifier_path:
        run_metadata["host_verifier_path"] = str(req.host_verifier_path)
    _enrich_workload_metadata(req.workspace, run_metadata)
    effective_require_explicit = req.require_explicit_approval if req.approval_mode != "scoped_auto" else False
    callback = req.execution_approval
    if callback is None and req.approval_mode == "scoped_auto":
        from onecode.kernel.approval_plans import is_scoped_auto_approved_tool

        callback = lambda step: getattr(step, "mode", "auto") != "manual" and all(
            is_scoped_auto_approved_tool(tc.tool_name, tc.params) for tc in step.tool_calls
        )
    runtime_ctx = runtime_ctx.with_execution_state(
        run_metadata=run_metadata,
        require_explicit_approval=effective_require_explicit,
        execution_approval=callback,
    )
    result = execute_model_plan(plan, **runtime_ctx.execute_plan_kwargs())
    if narrowed and file_write_slots(task, req.max_repair_attempts) > 1 and result["status"] == "completed":
        result = _write_following_narrow_files(plan, result, runtime_ctx)
    if narrowed or result["status"] == "completed" or req.max_repair_attempts <= 0:
        return _finish_verified_task(result, runtime_ctx)

    return _run_model_task_repair_loop(result, runtime_ctx)



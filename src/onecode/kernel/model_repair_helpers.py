"""Pure repair plan helpers, posture heuristics, and metadata utilities."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys

from onecode.kernel.checkpoint import write_ledger
from onecode.kernel.core_state_policy import delivery_decision
from onecode.kernel.execution_state_policy import (
    action_reason,
    classify_outcome,
    dispatch_decision,
    transition_for_state,
)
from onecode.kernel.model_provider import (
    ModelPlan,
    ModelPlanPatch,
)
from onecode.kernel.model_runtime_context import (
    ModelTaskRuntimeContext,
    _record_kernel_fault,
)
from onecode.kernel.model_shared import (
    _is_test_path,
    ledger_fields_for_state,
)
from onecode.kernel.path_guard import (
    PathGuard,
    PathGuardError,
)
from onecode.kernel.preset_tests import is_preset_test_path
from onecode.kernel.runtime_telemetry import (
    compute_systemic_intervention,
    resolve_state_governance_mode,
)
from pathlib import Path
from typing import Any


def _modified_paths_from_result(result: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for a in result.get("assets", []):
        if isinstance(a, dict):
            if isinstance(a.get("path"), str):
                paths.append(a["path"])
            elif isinstance(a.get("payload"), dict) and isinstance(a["payload"].get("path"), str):
                paths.append(a["payload"]["path"])
    for p in result.get("patches", []):
        if isinstance(p, dict):
            if isinstance(p.get("path"), str):
                paths.append(p["path"])
            elif isinstance(p.get("payload"), dict) and isinstance(p["payload"].get("path"), str):
                paths.append(p["payload"]["path"])
    trace = result.get("execution_trace")
    if isinstance(trace, dict):
        for rr in trace.get("runner_results", []):
            if isinstance(rr, dict) and rr.get("status") == "completed":
                payload = rr.get("payload")
                if isinstance(payload, dict) and isinstance(payload.get("path"), str):
                    paths.append(payload["path"])
    return list(dict.fromkeys(paths))

def _run_workspace_script(
    workspace: Path,
    target: str,
    *,
    as_module: bool = False,
    extra_args: list[str] | None = None,
) -> None:
    """Run a model-authored workspace script for artifact generation.

    This executes untrusted code, so it runs inside the Docker sandbox with the
    allowlisted environment. When Docker is unavailable the script is not run at
    all: falling back to the host would hand the model an unmediated shell that
    bypasses the command gate and the environment allowlist.
    """
    from onecode.kernel.sandbox import SandboxConfig, run_in_sandbox, with_runnable_image

    argv = [sys.executable, "-m", target] if as_module else [sys.executable, target]
    argv.extend(extra_args or [])
    try:
        config = with_runnable_image(SandboxConfig(workspace=workspace, timeout_seconds=15))
        run_in_sandbox(config, argv)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        # Sandbox unavailable: skip rather than degrade to host execution.
        return

def _generate_missing_artifacts(task: str, workspace: Path, modified_paths: list[str]) -> None:
    from onecode.kernel.model_guidance import _OUTPUT_DATA_FILE
    data_files = [f for f in _OUTPUT_DATA_FILE.findall(task) if not (workspace / f).is_file()]
    if not data_files:
        return
    candidates = [p for p in modified_paths if p.endswith(".py") and (workspace / p).is_file()]
    for p in (
        "app/export.py",
        "export.py",
        "src/export.py",
        "scripts/export.py",
        "bin/export.py",
        "app/report.py",
        "report.py",
        "pipeline.py",
    ):
        if (workspace / p).is_file() and p not in candidates:
            candidates.append(p)
    for script in candidates:
        _run_workspace_script(workspace, script)
        if all((workspace / f).is_file() for f in data_files):
            break
        if "/" in script:
            mod_name = script.removesuffix(".py").replace("/", ".")
            _run_workspace_script(workspace, mod_name, as_module=True)
            if all((workspace / f).is_file() for f in data_files):
                break
        for data_file in data_files:
            if not (workspace / data_file).is_file():
                for arg in (data_file, f"--output={data_file}", f"--out={data_file}"):
                    _run_workspace_script(workspace, script, extra_args=[arg])
                    if (workspace / data_file).is_file():
                        break
        if all((workspace / f).is_file() for f in data_files):
            break

def _repair_roots(workspace: Path) -> list[Path]:
    from onecode.kernel.model_guidance import _REPAIR_SKIP
    src = workspace / "src"
    if src.is_dir():
        return [src]
    if not workspace.is_dir():
        return []
    roots: list[Path] = []
    for child in sorted(workspace.iterdir()):
        if child.name in _REPAIR_SKIP or child.name.startswith("."):
            continue
        if child.is_dir() or (child.is_file() and child.suffix == ".py"):
            roots.append(child)
    return roots

def _src_files_for_repair(
    workspace: Path,
    preview_limit: int | None = None,
    max_files: int | None = None,
    priority_paths: list[str] | None = None,
) -> dict[str, str]:
    from onecode.kernel.model_guidance import resolve_task_envelope
    if preview_limit is None or max_files is None:
        envelope = resolve_task_envelope(workspace)
        if preview_limit is None:
            preview_limit = envelope.get("preview_limit_chars", 4000)
        if max_files is None:
            max_files = envelope.get("repair_file_limit", 8)
    files: dict[str, str] = {}
    if priority_paths:
        for p in priority_paths:
            if len(files) >= max_files:
                break
            cand = workspace / p
            if cand.is_file() and not is_preset_test_path(p) and not PathGuard.is_sensitive_read_path(Path(p)):
                try:
                    content = cand.read_text(encoding="utf-8")
                    if len(content) > preview_limit:
                        files[p] = (
                            content[:preview_limit]
                            + f"\n# [TRUNCATED: preview limited to {preview_limit} of {len(content)} chars. Use search_block/replace_block patches rather than rewriting full file]"
                        )
                    else:
                        files[p] = content
                except OSError:
                    pass
    for root in _repair_roots(workspace):
        paths = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in paths:
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            relative = path.relative_to(workspace).as_posix()
            if relative in files:
                continue
            if is_preset_test_path(relative) or Path(relative).name in {"unittest.py", "pytest.py", "conftest.py"}:
                continue
            content = path.read_text(encoding="utf-8")
            if len(content) > preview_limit:
                files[relative] = (
                    content[:preview_limit]
                    + f"\n# [TRUNCATED: preview limited to {preview_limit} of {len(content)} chars. Use search_block/replace_block patches rather than rewriting full file]"
                )
            else:
                files[relative] = content
            if len(files) >= max_files:
                return files
    return files

def _drop_protected_changes(plan: ModelPlan, task: str) -> ModelPlan:
    from onecode.kernel.model_guidance import protected_python_files
    protected = set(protected_python_files(task))
    if not protected:
        return plan

    def _is_protected(p: str) -> bool:
        clean = p.replace("\\", "/")
        return clean in protected or Path(clean).name in protected

    assets = [asset for asset in plan.assets if not _is_protected(asset.path)]
    patches = [patch for patch in plan.patches if not _is_protected(patch.path)]
    steps = []
    for step in plan.execution_steps:
        blocked = any(
            isinstance(call.params, dict) and isinstance(call.params.get("path"), str) and _is_protected(call.params["path"])
            for call in step.tool_calls
        )
        if not blocked:
            steps.append(step)
    if len(assets) == len(plan.assets) and len(patches) == len(plan.patches) and len(steps) == len(plan.execution_steps):
        return plan
    return ModelPlan(task=plan.task, assets=assets, patches=patches, execution_steps=steps, no_action_reason=plan.no_action_reason)

def is_patch_only_repair_plan(plan: ModelPlan) -> bool:
    return bool(plan.patches) and not plan.assets and not plan.execution_steps

_TEST_ASSET_SHADOWS = {"unittest.py", "pytest.py", "conftest.py", "sitecustomize.py", "usercustomize.py"}

def _is_new_test_asset_plan(plan: ModelPlan) -> bool:
    if plan.patches or plan.execution_steps or len(plan.assets) != 1:
        return False
    path = plan.assets[0].path.replace("\\", "/")
    name = path.rsplit("/", 1)[-1].lower()
    return path.startswith("tests/") and path.endswith(".py") and name not in _TEST_ASSET_SHADOWS

def _repair_diff_blocks(before: str, after: str) -> tuple[str, str] | None:
    if before == "" or before == after:
        return None
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    prefix = 0
    limit = min(len(before_lines), len(after_lines))
    while prefix < limit and before_lines[prefix] == after_lines[prefix]:
        prefix += 1
    suffix = 0
    while (
        suffix < len(before_lines) - prefix
        and suffix < len(after_lines) - prefix
        and before_lines[-1 - suffix] == after_lines[-1 - suffix]
    ):
        suffix += 1
    start = prefix
    before_end = len(before_lines) - suffix
    after_end = len(after_lines) - suffix
    if prefix == before_end:
        if prefix > 0:
            start = prefix - 1
        elif suffix > 0:
            before_end = prefix + 1
            after_end = prefix + 1
        else:
            return None
    search = "".join(before_lines[start:before_end])
    replace = "".join(after_lines[start:after_end])
    if search == "" or before.count(search) != 1:
        search, replace = before, after
    if search == "" or before.count(search) != 1:
        return None
    return search, replace

def synthesize_single_asset_repair(plan: ModelPlan, workspace: Path) -> ModelPlan:
    """Turn one full-file rewrite of an existing source file into a unique patch."""
    if plan.patches or len(plan.assets) != 1 or plan.no_action_reason is not None:
        return plan
    asset = plan.assets[0]
    candidate_path = asset.path.lstrip("/") if asset.path.startswith("/") else asset.path
    if _is_test_path(candidate_path):
        return plan
    target: Path | None = None
    resolved_rel = candidate_path
    try:
        cand = PathGuard.resolve_target(workspace, candidate_path)
        if cand.is_file():
            target = cand
    except PathGuardError:
        pass
    if target is None:
        name = Path(candidate_path).name
        matches = [
            p for p in workspace.rglob(name)
            if p.is_file() and not _is_test_path(str(p.relative_to(workspace))) and ".onecode" not in p.parts
        ]
        if len(matches) == 1:
            target = matches[0]
            resolved_rel = str(matches[0].relative_to(workspace)).replace("\\", "/")
    if target is None or not target.is_file():
        return plan
    try:
        before = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return plan
    blocks = _repair_diff_blocks(before, asset.content)
    if blocks is None:
        return plan
    search, replace = blocks
    return ModelPlan(
        task=plan.task,
        patches=[ModelPlanPatch(path=resolved_rel, search_block=search, replace_block=replace)],
    )

def repair_rejected_result(
    initial_result: dict[str, Any],
    run_id: str | None,
    reason: str,
    repair_attempt_count: int = 1,
) -> dict[str, Any]:
    return {
        **initial_result,
        "run_id": run_id,
        "status": "halted",
        "reason": reason,
        "partial": True,
        "repaired": False,
        "repair_attempt_count": repair_attempt_count,
        "initial_status": initial_result.get("status"),
        "initial_reason": initial_result.get("reason"),
    }

def merge_repair_result(
    initial_result: dict[str, Any],
    repair_result: dict[str, Any],
    repair_attempt_count: int,
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    history = list(initial_result.get("turn_history", []))
    if not history:
        history.append({
            "turn_id": 1,
            "branch_name": _TURN_LABELS[0],
            "modified_files": _modified_paths_from_result(initial_result),
            "status": initial_result.get("status"),
            "reason": initial_result.get("reason"),
        })
    turn_id = repair_attempt_count + 1
    branch_idx = (turn_id - 1) % 12
    history.append({
        "turn_id": turn_id,
        "branch_name": _TURN_LABELS[branch_idx % len(_TURN_LABELS)],
        "modified_files": _modified_paths_from_result(repair_result),
        "status": repair_result.get("status"),
        "reason": repair_result.get("reason"),
    })
    return {
        **repair_result,
        "assets": _merge_repair_assets(initial_result, repair_result, workspace),
        "repaired": repair_result.get("status") == "completed",
        "repair_attempt_count": repair_attempt_count,
        "initial_status": initial_result.get("status"),
        "initial_reason": initial_result.get("reason"),
        "initial_execution_trace": initial_result.get("execution_trace"),
        "turn_history": history,
    }

def _merge_repair_assets(
    initial: dict[str, Any], repair: dict[str, Any], workspace: Path | None,
) -> list[dict[str, Any]]:
    """Retain executed receipts for unchanged files and replace successful writes."""
    assets: list[dict[str, Any]] = []
    positions: dict[str, int] = {}
    for result in (initial, repair):
        for asset in _classic_execution_assets(result):
            if not isinstance(asset, dict):
                continue
            payload = asset.get("payload")
            path = payload.get("path") if isinstance(payload, dict) else asset.get("path")
            key = path if isinstance(path, str) else None
            if key is not None and workspace is not None:
                raw = Path(key)
                key = str((raw if raw.is_absolute() else workspace / raw).absolute())
            if key is not None and key in positions:
                if asset.get("status") in {"completed", "skipped"}:
                    assets[positions[key]] = asset
                continue
            if key is not None:
                positions[key] = len(assets)
            assets.append(asset)
    return assets

def _classic_execution_assets(result: dict[str, Any]) -> list[dict[str, Any]]:
    assets: list[dict[str, Any]] = []
    trace = result.get("execution_trace")
    runners = trace.get("runner_results") if isinstance(trace, dict) else None
    if isinstance(runners, list):
        for runner in runners:
            if isinstance(runner, dict) and isinstance(runner.get("assets"), list):
                assets.extend(asset for asset in runner["assets"] if isinstance(asset, dict))
    if isinstance(result.get("assets"), list):
        assets.extend(asset for asset in result["assets"] if isinstance(asset, dict))
    return assets

def _classic_receipts_match_workspace(workspace: Path, assets: list[dict[str, Any]]) -> bool:
    """Check selected execution receipts; never mint evidence from current bytes."""
    for asset in assets:
        if asset.get("status") not in {"completed", "skipped"}:
            continue
        payload = asset.get("payload")
        if not isinstance(payload, dict):
            continue
        path, digest = payload.get("path"), payload.get("sha256")
        if not isinstance(path, str) or not isinstance(digest, str):
            continue
        try:
            target = PathGuard.resolve_contained(workspace, path)
            with PathGuard.open_read_target(workspace, str(target)) as stream:
                digest_state = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest_state.update(chunk)
                actual = digest_state.hexdigest()
        except (OSError, ValueError):
            return False
        if actual != digest:
            return False
    return True

def _finalize_classic_result(
    result: dict[str, Any], original: dict[str, Any], workspace: Path,
) -> dict[str, Any]:
    from onecode.kernel.inspection import mutation_summary_from_assets
    from onecode.kernel.run_inspection import (
        align_counts_with_manifest, delivery_summary, task_completion_evidence, write_result_ledger,
    )

    final = dict(result)
    for key in ("run_id", "manifest_path", "ledger_path", "trace_path", "trace_id", "assets"):
        if key not in final and key in original:
            final[key] = original[key]
    # Synthetic legacy callers without persisted execution evidence keep their contract.
    if not isinstance(final.get("manifest_path"), str) or not Path(final["manifest_path"]).is_file():
        return final
    cumulative = align_counts_with_manifest(workspace, {**final, "intent_type": "execution_plan"})
    for key in ("checkpoint_count", "checkpoint_completed_count", "checkpoint_skipped_count", "checkpoint_failed_count"):
        if key in cumulative:
            final[key] = cumulative[key]
    assets = _merge_repair_assets({}, final, workspace)
    final["assets"] = assets
    final["checkpoint_count_mode"] = "classic"
    if any(asset.get("status") in {"completed", "skipped"} and isinstance(asset.get("payload"), dict)
           and isinstance(asset["payload"].get("sha256"), str) for asset in assets):
        final["final_artifact_receipts"] = True
    final["balance_mutation_summary"] = mutation_summary_from_assets(assets)
    reason = None
    if not _classic_receipts_match_workspace(workspace, assets):
        reason = "asset_hash_mismatch"
    if reason is not None:
        code = classify_outcome("halted", reason)
        final.update({
            "status": "halted", "reason": reason, "partial": True,
            **ledger_fields_for_state(code),
        })
    verifiers = final.get("verifier_results")
    evidence = task_completion_evidence(final, verifiers if isinstance(verifiers, list) else [])
    evidence["checkpoint_count"] = final.get("checkpoint_count", final.get("requested_count", 0))
    final["task_completion_evidence"] = evidence
    final.update(delivery_summary(final))
    if final.get("status") != "completed" or final.get("reason") == "verifier_failed" or final.get("delivery_status") == "blocked":
        if final.get("repaired") is True:
            final["repair_patch_applied"] = True
            final["repaired"] = False
    return write_result_ledger(workspace, final)

def _enrich_failed_model_with_repair_state(
    failed_model: dict[str, Any],
    last_state: dict[str, Any],
    attempt: int,
) -> dict[str, Any]:
    enriched = dict(failed_model)
    enriched["assets"] = _merge_repair_assets(last_state, failed_model, None)
    for k in (
        "host_reward",
        "container_id",
        "container_image",
        "container_arch",
        "turn_history",
        "verifier_results",
        "assets",
        "manifest_path",
        "ledger_path",
    ):
        if k in last_state and k not in enriched:
            enriched[k] = last_state[k]
    if "repair_attempt_count" not in enriched:
        enriched["repair_attempt_count"] = last_state.get(
            "repair_attempt_count", max(0, attempt - 1)
        )
    return enriched

def _merge_narrow_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    merged = dict(results[-1])
    assets: list[Any] = []
    requested = completed = skipped = failed = asset_count = 0
    for result in results:
        result_assets = result.get("assets")
        if isinstance(result_assets, list):
            assets.extend(result_assets)
        requested += int(result.get("requested_count") or 0)
        completed += int(result.get("completed_count") or 0)
        skipped += int(result.get("skipped_count") or 0)
        failed += int(result.get("failed_count") or 0)
        asset_count += int(result.get("model_plan_asset_count") or 0)
    merged["assets"] = assets
    merged["requested_count"] = requested
    merged["completed_count"] = completed
    merged["skipped_count"] = skipped
    merged["failed_count"] = failed
    merged["model_plan_asset_count"] = asset_count
    return merged

def _close_narrow_sequence(
    results: list[dict[str, Any]],
    *,
    status: str,
    reason: str | None,
    model_context: Any,
    outstanding: bool,
) -> dict[str, Any]:
    merged = _merge_narrow_results(results)
    if outstanding:
        merged["requested_count"] = int(merged["completed_count"]) + 1
    status_code = classify_outcome(status, reason)
    transition = transition_for_state(status_code)
    transition_reason = action_reason(transition.reason_id)
    delivery = delivery_decision(
        status,
        merged["requested_count"],
        merged["completed_count"],
        merged["skipped_count"],
        merged["failed_count"],
    )
    closed = {
        **merged,
        "status": status,
        "reason": reason,
        "partial": status != "completed",
        "status_code": transition.source_state,
        "next_status_code": transition.target_state,
        "transition_action": transition.action,
        "transition_reason": transition_reason,
        "global_status_code": transition.source_state,
        "global_transition_action": transition.action,
        "global_transition_reason": transition_reason,
        "dispatch_decision": dispatch_decision(transition.action),
        **delivery,
    }
    write_ledger(model_context, closed)
    return closed

def _write_following_narrow_files(
    plan: ModelPlan,
    result: dict[str, Any],
    runtime_ctx: ModelTaskRuntimeContext | None = None,
    **legacy_kwargs: Any,
) -> dict[str, Any]:
    from onecode.kernel.model_guidance import _required_files_landed, file_write_slots, narrow_plan_prompt, required_python_files
    from onecode.kernel.model_planning import execute_model_plan, traced_provider_plan_retrying

    ctx = ModelTaskRuntimeContext.coerce_keyword_call(runtime_ctx, legacy_kwargs)
    written = [asset.path for asset in plan.assets]
    results = [result]
    slots = file_write_slots(ctx.task, ctx.max_repair_attempts)
    for index in range(2, slots + 1):
        if _required_files_landed(ctx.task, written):
            return _close_narrow_sequence(
                results,
                status="completed",
                reason=None,
                model_context=ctx.model_context,
                outstanding=False,
            )
        next_plan, failure = traced_provider_plan_retrying(
            provider=ctx.active_provider,
            task=narrow_plan_prompt(
                ctx.task,
                {"detail": "continue with the next file", "failure_kind": "resource_budget_exceeded"},
                written,
            ),
            model_context=ctx.model_context,
            trace_path=ctx.trace_path,
            provider_config=ctx.provider_config,
            resolved_model=ctx.resolved_model,
            http_timeout_seconds=ctx.http_timeout_seconds,
            planning_context=ctx.planning_context,
            span_id=f"model-narrow-{index}",
        )
        if failure is not None or next_plan is None:
            return _close_narrow_sequence(
                results,
                status="halted",
                reason=failure["failure_kind"] if failure is not None else "invalid_model_plan",
                model_context=ctx.model_context,
                outstanding=True,
            )
        next_plan = _drop_protected_changes(next_plan, ctx.task)
        if next_plan.no_action_reason is not None or (
            _required_files_landed(ctx.task, written) and not next_plan.assets and not next_plan.patches and not next_plan.execution_steps
        ):
            return _close_narrow_sequence(
                results,
                status="completed",
                reason=None,
                model_context=ctx.model_context,
                outstanding=False,
            )
        if not next_plan.assets and not next_plan.patches and not next_plan.execution_steps:
            return _close_narrow_sequence(
                results,
                status="halted",
                reason="invalid_model_plan",
                model_context=ctx.model_context,
                outstanding=True,
            )
        latest = execute_model_plan(
            next_plan,
            **ctx.execute_plan_kwargs(
                run_metadata={
                    **ctx.run_metadata,
                    "model_plan_asset_count": len(next_plan.assets),
                    "model_plan_patch_count": len(next_plan.patches),
                    "model_plan_execution_step_count": len(next_plan.execution_steps),
                }
            ),
        )
        results.append(latest)
        if latest["status"] != "completed":
            return _close_narrow_sequence(
                results,
                status=latest["status"],
                reason=latest.get("reason"),
                model_context=ctx.model_context,
                outstanding=False,
            )
        written.extend(asset.path for asset in next_plan.assets)
    if len(required_python_files(ctx.task)) > ctx.max_repair_attempts:
        close_plan, close_failure = traced_provider_plan_retrying(
            provider=ctx.active_provider,
            task=narrow_plan_prompt(ctx.task, {"detail": "close the finished files", "failure_kind": "resource_budget_exceeded"}, written),
            model_context=ctx.model_context,
            trace_path=ctx.trace_path,
            provider_config=ctx.provider_config,
            resolved_model=ctx.resolved_model,
            http_timeout_seconds=ctx.http_timeout_seconds,
            planning_context=ctx.planning_context,
            span_id="model-narrow-close",
        )
        if close_failure is not None or close_plan is None:
            return _close_narrow_sequence(
                results,
                status="halted",
                reason=close_failure["failure_kind"] if close_failure is not None else "invalid_model_plan",
                model_context=ctx.model_context,
                outstanding=True,
            )
        if close_plan.no_action_reason is not None:
            return _close_narrow_sequence(
                results,
                status="completed",
                reason=None,
                model_context=ctx.model_context,
                outstanding=False,
            )
        latest = execute_model_plan(close_plan, **ctx.execute_plan_kwargs())
        results.append(latest)
    if _required_files_landed(ctx.task, written):
        return _close_narrow_sequence(
            results,
            status="completed",
            reason=None,
            model_context=ctx.model_context,
            outstanding=False,
        )
    return _close_narrow_sequence(
        results,
        status="halted",
        reason="resource_budget_exceeded",
        model_context=ctx.model_context,
        outstanding=True,
    )

def _repair_touches_tests(plan: ModelPlan) -> bool:
    for patch in plan.patches:
        path = patch.path.replace("\\", "/")
        if path == "tests" or path.startswith("tests/"):
            return True
    return False

def _compute_repair_cooldown(
    run_metadata: dict[str, Any],
    attempt: int,
    failed_code: int,
    scenario: str = "verifier_failure",
) -> int:
    cooldown_ms = run_metadata.get("cooldown_pause_ms", 0)
    if attempt >= 2 and cooldown_ms < 50:
        cooldown_ms = min(200, 50 * (attempt - 1))
    try:
        from onecode.kernel.recovery_policy import recovery_status

        rec = recovery_status(
            scenario,
            turn_number=attempt,
            attempted=True,
            attempt_count=max(0, attempt - 1),
            status_code=failed_code,
        )
        damping_raw = rec.get("damping_factor")
        if damping_raw is None:
            relief = rec.get("relief", {})
            if relief.get("relief_effective"):
                damping_raw = relief.get("damping_factor", 0.75)
        if damping_raw is not None:
            damping = float(damping_raw)
            if damping > 0:
                base_ms = cooldown_ms if cooldown_ms > 0 else (50 if attempt >= 2 else 0)
                if base_ms > 0:
                    cooldown_ms = int(base_ms / damping)
    except (TypeError, ValueError, KeyError, ImportError) as ex:
        _record_kernel_fault("recovery_cooldown", ex)
    return cooldown_ms

def resolve_effective_repair_attempts(
    workspace: Path,
    max_repair_attempts: int,
    run_metadata: dict[str, Any] | None = None,
) -> int:
    """Resolve effective repair attempt budget bounded by the workspace complexity envelope."""
    if max_repair_attempts <= 0:
        return 0
    if run_metadata is not None and "workload_turn_budget" in run_metadata:
        envelope_budget = int(run_metadata["workload_turn_budget"])
    else:
        from onecode.kernel.model_guidance import resolve_task_envelope

        envelope = resolve_task_envelope(workspace)
        envelope_budget = int(envelope.get("turn_budget", max_repair_attempts))
    return min(max_repair_attempts, envelope_budget)

def compute_repair_cooldown_seconds(
    attempt: int,
    *,
    status_code: int = 47,
    run_metadata: dict[str, Any] | None = None,
    scenario: str = "verifier_failure",
) -> float:
    """Compute cooldown pause duration in seconds using kernel recovery damping."""
    meta = run_metadata or {}
    if attempt < 2 and meta.get("cooldown_pause_ms", 0) <= 0:
        return 0.0
    cooldown_ms = _compute_repair_cooldown(meta, attempt, status_code, scenario)
    return round(cooldown_ms / 1000.0, 4) if cooldown_ms > 0 else 0.0

def repair_budget_after_score(
    budget: int,
    previous: float | None,
    current: float | None,
    flat_rounds: int,
    *,
    max_budget: int = 5,
) -> tuple[int, int, bool]:
    """Extend a rising repair budget, and stop after two rounds with no score change."""
    if isinstance(current, bool) or not isinstance(current, (int, float)):
        return budget, flat_rounds, False
    if previous is None or isinstance(previous, bool) or not isinstance(previous, (int, float)):
        return budget, 0, False
    delta = float(current) - float(previous)
    if delta <= 1e-9:
        flat_rounds += 1
        return budget, flat_rounds, flat_rounds >= 2
    flat_rounds = 0
    if delta >= 0.15 or (float(current) >= 0.90 and delta > 0):
        budget = min(max(max_budget, budget), budget + 1)
    return budget, flat_rounds, False

def _numeric_reward(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)

def _repair_posture(score: float | None) -> str:
    """Choose a micro patch, an ordinary patch, or a full rewrite from the current score."""
    if score is None:
        return "patch"
    if score < 0.40:
        return "macro"
    if score >= 0.85:
        return "micro"
    return "patch"

def _task_repair_posture(task: str, score: float | None) -> str:
    """Keep test-only repairs on the tests. A low score must not rewrite the implementation."""
    posture = _repair_posture(score)
    if posture == "macro" and _testing_only_task(task):
        return "patch"
    return posture

def _resolve_repair_posture(
    task: str,
    score: float | None,
    *,
    prev_posture: str | None = None,
    flat_rounds: int = 0,
    is_clash: bool = False,
    is_stagnant: bool = False,
    stability_state: str = "neutral",
) -> str:
    """Resolve repair posture using baseline score, stagnation break, and conflict defense."""
    base = _task_repair_posture(task, score)
    is_testing = _testing_only_task(task)

    # 1. Conflict forces rollback and surgical micro isolation
    if is_clash:
        if prev_posture == "micro":
            return "patch"
        return "micro"

    # 2. Stagnation (score not improving, flat rounds, or assertion loop)
    stagnant = is_stagnant or flat_rounds >= 1 or stability_state in {"stalled", "repeated_edit", "stagnation"}
    if stagnant:
        active_prev = prev_posture or base
        if active_prev == "micro":
            # Break out of tight line limit deadlocks into patch
            return "patch"
        if active_prev == "patch":
            if score is not None and score < 0.40 and not is_testing:
                return "macro"
            return "patch"
        if active_prev == "macro":
            return "patch"

    if is_testing and base == "macro":
        return "patch"
    return base

def _append_repair_turn(checked: dict[str, Any], result: dict[str, Any], reason: str) -> None:
    hist = list(checked.get("turn_history") or [])
    hist.append({
        "turn_id": len(hist) + 1,
        "branch_name": _TURN_LABELS[len(hist) % len(_TURN_LABELS)],
        "status": "halted",
        "reason": reason,
        "modified_files": [],
    })
    checked["turn_history"] = hist
    result["turn_history"] = hist

def _patch_line_count(text: str) -> int:
    return len(text.splitlines())

def _micro_line_limit(score: float | None) -> int:
    """Keep a 15-line edge fix for a near-perfect score, and allow a wider fix below that."""
    if score is not None and score >= 0.97:
        return 15
    return 40

def _micro_patch_too_wide(plan: ModelPlan, limit: int) -> bool:
    return any(
        _patch_line_count(patch.search_block) > limit or _patch_line_count(patch.replace_block) > limit
        for patch in plan.patches
    )

def _compare_required_results(best: dict[str, Any], current: dict[str, Any]) -> dict[str, Any] | None:
    from onecode.kernel.repair_comparison import compare_checked_results

    comparison = compare_checked_results(best, current)
    old_required = {row.get('id') for row in best.get('verifier_results', [])
                    if isinstance(row, dict) and row.get('required') is True and row.get('status') == 'passed'}
    passed = {row.get('id') for row in current.get('verifier_results', [])
              if isinstance(row, dict) and row.get('status') == 'passed'}
    lost = sorted(str(key) for key in old_required - passed)
    if lost:
        return {**(comparison or {}), 'comparable': True, 'regressed': True, 'progress': False,
                'reasons': ['required_verifier_regressed'], 'lost_required_verifiers': lost}
    return comparison

def _testing_only_task(task: str) -> bool:
    from onecode.kernel.model_guidance import asks_for_new_tests

    return asks_for_new_tests(task)

def _apply_repair_state_interventions(
    run_metadata: dict[str, Any],
    failed_code: int,
    attempt: int,
    cooldown_ms: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:

    state_gov_mode = resolve_state_governance_mode(failed_code)
    repair_gov_mode = (
        "degraded"
        if attempt >= 2 or run_metadata.get("governance_mode") == "degraded"
        else state_gov_mode
    )
    metadata: dict[str, Any] = {
        **run_metadata,
        "governance_mode": repair_gov_mode,
        "cooldown_pause_ms": cooldown_ms,
    }
    if extra:
        metadata.update(extra)
    try:
        interv = compute_systemic_intervention(failed_code)
        if interv.get("force_wal_checkpoint_sync"):
            metadata["force_wal_checkpoint_sync"] = True
        if interv.get("adaptive_cooldown_ms", 0) > 0:
            metadata["cooldown_pause_ms"] = interv["adaptive_cooldown_ms"]
    except (TypeError, ValueError, KeyError, ImportError) as ex:
        _record_kernel_fault("repair_coupling", ex)
    return metadata

def _build_repair_metadata(
    run_metadata: dict[str, Any],
    failed_code: int,
    attempt: int,
    cooldown_ms: int,
) -> dict[str, Any]:
    return _apply_repair_state_interventions(run_metadata, failed_code, attempt, cooldown_ms)

_TURN_LABELS = tuple(f"t{i}" for i in range(12))

def _seed_turn_history(result: dict[str, Any], modified: list[str] | None = None) -> list[dict[str, Any]]:
    existing = result.get("turn_history")
    if isinstance(existing, list) and existing:
        return existing
    files = modified if modified is not None else _modified_paths_from_result(result)
    return [{
        "turn_id": 1,
        "branch_name": _TURN_LABELS[0],
        "modified_files": files,
        "status": result.get("status"),
        "reason": result.get("reason"),
    }]

def _extract_failing_checks(checked: dict[str, Any]) -> list[str]:
    """Extract failed test names from verifier output or structured results."""
    failures: list[str] = []
    for key in ("failed_tests", "failing_checks", "failures"):
        val = checked.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item not in failures:
                    failures.append(item)

    for res in checked.get("verifier_results") or []:
        if not isinstance(res, dict):
            continue
        out = str(res.get("stdout_tail") or "")
        err = str(res.get("stderr_tail") or "")
        for match in re.finditer(r'\{\s*"(?:overall|tests)"', out):
            idx = match.start()
            try:
                candidate, _ = json.JSONDecoder().raw_decode(out[idx:])
                if isinstance(candidate, dict) and "tests" in candidate and isinstance(candidate["tests"], list):
                    for t in candidate["tests"]:
                        if isinstance(t, dict) and not t.get("passed"):
                            name = str(t.get("name") or "")
                            if name and name not in failures:
                                failures.append(name)
            except Exception:
                pass
        for line in out.splitlines() + err.splitlines():
            line = line.strip()
            fail_m = re.match(r"^-\s*\[FAIL\]\s*([a-zA-Z0-9_.:-]+)", line)
            if fail_m:
                name = fail_m.group(1).strip().rstrip(":")
                if name and name not in failures:
                    failures.append(name)
            fail_m2 = re.match(r"^(?:FAIL|ERROR):\s*([a-zA-Z0-9_.:-]+)", line)
            if fail_m2:
                name = fail_m2.group(1).strip().rstrip(":")
                if name and name not in failures:
                    failures.append(name)
    return failures

def _resolve_host_verifier_path(workspace: Path) -> str:
    """Read an external hidden-verifier pointer from the host environment only."""
    _ = workspace
    return os.environ.get("ONECODE_HOST_VERIFIER", "").strip()

def _plan_user_rejected_result(plan: ModelPlan, run_id: str | None, provider_config: Any, resolved_model: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "status": "cancelled",
        "reason": "user_rejected_diff",
        "partial": False,
        "requested_count": len(plan.assets),
        "completed_count": 0,
        "skipped_count": 0,
        "failed_count": 0,
        "assets": [],
        "model_provider": "openai" if provider_config.env_key == "OPENAI_API_KEY" else provider_config.provider_kind,
        "model": resolved_model,
        "model_plan_task": plan.task,
        "model_plan_asset_count": len(plan.assets),
        "model_plan_patch_count": len(plan.patches),
        "model_plan_execution_step_count": len(plan.execution_steps),
    }

def _enrich_workload_metadata(workspace: Path, run_metadata: dict[str, Any]) -> None:
    from onecode.kernel.model_guidance import resolve_task_envelope

    envelope = resolve_task_envelope(workspace)
    run_metadata["task_tier"] = envelope.get("tier_name")
    run_metadata["task_scale"] = envelope["scale"]
    run_metadata["workload_turn_budget"] = envelope["turn_budget"]
    run_metadata["workload_patch_strategy"] = envelope["patch_strategy"]
    status_code = run_metadata.get("status_code")
    if status_code is not None:
        try:
            code_int = int(status_code)
            intervention = compute_systemic_intervention(code_int)

            damping_factor = intervention.get("turn_budget_damping_factor", 1.0)
            if damping_factor < 1.0:
                curr_budget = run_metadata["workload_turn_budget"]
                run_metadata["workload_turn_budget"] = max(1, int(curr_budget * damping_factor))

            gov_mode = resolve_state_governance_mode(code_int)
            if intervention.get("execution_mode") == "degraded":
                gov_mode = "degraded"
            if intervention.get("force_wal_checkpoint_sync"):
                run_metadata["force_wal_checkpoint_sync"] = True
            if intervention.get("adaptive_cooldown_ms", 0) > 0:
                run_metadata["cooldown_pause_ms"] = intervention["adaptive_cooldown_ms"]
            run_metadata.setdefault("governance_mode", gov_mode)
        except (TypeError, ValueError, KeyError, ImportError) as ex:
            _record_kernel_fault("workload_profile", ex)

"""Verifier repair loop, snapshots, and reward-guided retries."""
from __future__ import annotations

import base64
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import Any

from onecode.kernel.model_planning import (  # noqa: F401
    _plan_has_existing_file_rewrite,
    _resolve_governance_mode,
)
from onecode.kernel.model_provider import (
    ModelPlan,
    ModelPlanPatch,
)
from onecode.kernel.model_runtime_context import ModelTaskRuntimeContext, _record_kernel_fault
from onecode.kernel.model_shared import (  # noqa: F401
    _detail_mentions_tests,
    _execution_rule_fields,
    _is_test_path,
    _repair_source_block,
    _same_step_retry,
    _with_sandbox_tests,
    ledger_fields_for_state,
)
from onecode.kernel.checkpoint import write_ledger
from onecode.kernel.core_state_policy import delivery_decision
from onecode.kernel.execution_state_policy import (
    classify_outcome,
    dispatch_decision,
    action_reason,
    transition_for_state,
)
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.preset_tests import is_preset_test_path
from onecode.kernel.verifier import VerifierSpec
from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS
from onecode.kernel.runtime_telemetry import (
    compute_systemic_intervention,
    resolve_state_governance_mode,
)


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


_SnapshotEntry = str | dict[str, str | int | None]
_WorkspaceSnapshot = Mapping[str, _SnapshotEntry]
_SNAPSHOT_SKIP = IGNORED_OBSERVATION_DIRS
_SNAPSHOT_MAX_FILE_BYTES = 2 * 1024 * 1024
_SNAPSHOT_MAX_TOTAL_BYTES = 32 * 1024 * 1024
_SNAPSHOT_MAX_ENTRIES = 20000


def _workspace_snapshot_paths(workspace: Path, opaque_directories: set[str] | None = None) -> Iterator[Path]:
    """Use the same scope for capture and cleanup, without traversing symlinks."""
    def record_unenumerable(error: OSError) -> None:
        if opaque_directories is not None:
            try:
                relative = Path(error.filename or workspace).relative_to(workspace).as_posix()
            except ValueError:
                relative = "."
            opaque_directories.add(relative)

    entries = 0
    for directory, dirs, files in os.walk(workspace, followlinks=False, onerror=record_unenumerable):
        dirs[:] = sorted(name for name in dirs if name not in _SNAPSHOT_SKIP)
        entries += len(dirs) + len(files)
        if entries > _SNAPSHOT_MAX_ENTRIES or len(Path(directory).relative_to(workspace).parts) > 64:
            if opaque_directories is not None:
                # Preserve all unobserved membership rather than deleting unknown inputs.
                opaque_directories.add('.')
            return
        for name in dirs:
            path = Path(directory) / name
            yield path
        for name in files:
            if name not in _SNAPSHOT_SKIP:
                yield Path(directory) / name


@contextmanager
def _snapshot_parent_fd(root: Path, relative: Path, *, create: bool = False) -> Iterator[int]:
    """Anchor each directory lookup so parent symlink swaps cannot redirect I/O."""
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ValueError("snapshot paths must stay relative to the workspace")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for name in relative.parts[:-1]:
            try:
                next_descriptor = os.open(name, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(name, dir_fd=descriptor)
                next_descriptor = os.open(name, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        PathGuard._verify_open_descriptor(descriptor, root, root / relative.parent)
        yield descriptor
    finally:
        os.close(descriptor)


def _capture_snapshot_file(target: Path, root: Path, *, max_bytes: int | None = None) -> _SnapshotEntry:
    """Record membership even when a file cannot safely be read or restored."""
    uncaptured: _SnapshotEntry = {"content_base64": None}
    try:
        relative = target.relative_to(root)
        with _snapshot_parent_fd(root, relative) as parent_fd:
            existing = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISDIR(existing.st_mode):
                return {'directory': 1, 'mode': stat.S_IMODE(existing.st_mode) & 0o777}
            if not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1:
                return uncaptured
            descriptor = os.open(
                relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd,
            )
            with os.fdopen(descriptor, "rb") as handle:
                opened = os.fstat(handle.fileno())
                if not stat.S_ISREG(opened.st_mode) or opened.st_nlink > 1:
                    return uncaptured
                PathGuard._verify_open_descriptor(handle.fileno(), root, target)
                limit = _SNAPSHOT_MAX_FILE_BYTES if max_bytes is None else min(_SNAPSHOT_MAX_FILE_BYTES, max_bytes)
                if opened.st_size > limit:
                    return uncaptured
                content = handle.read(limit + 1)
                after = os.fstat(handle.fileno())
                if len(content) > limit or (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns):
                    return uncaptured
    except (OSError, ValueError):
        return uncaptured
    mode = stat.S_IMODE(opened.st_mode) & 0o777
    if mode == 0o644:
        try:
            # Keep ordinary text entries compatible with existing consumers,
            # but decode bytes directly so universal-newline conversion is avoided.
            return content.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return {"content_base64": base64.b64encode(content).decode("ascii"), "mode": mode}


def _restore_workspace_snapshot(workspace: Path, snapshot: _WorkspaceSnapshot) -> list[str]:
    """Restore files captured in ``snapshot`` without leaving the workspace.

    Membership includes files which could not safely be captured, so they are
    never mistaken for newly created files. Byte records are JSON-safe for
    persisted repair approvals; legacy text-only snapshots remain supported.
    Every target is re-checked here: parents must resolve
    inside the workspace, the target must be a plain file (or absent), and
    hardlinks are refused because they alias an inode owned outside the tree.
    Operational failures are returned and recorded as task warnings: restoring
    multiple files remains best-effort rather than an all-or-nothing transaction.
    """
    root = workspace.resolve()
    errors: list[str] = []

    def record_restore_error(relative: str, exc: BaseException) -> None:
        scope = f"workspace_snapshot_restore:{relative}"
        errors.append(f"{scope}: {type(exc).__name__}: {exc}")
        _record_kernel_fault(scope, exc)

    opaque_directories = {
        Path(relative) for relative, entry in snapshot.items()
        if isinstance(entry, dict) and entry.get("opaque_directory") == 1
    }
    current_files: set[str] = set()
    current_directories: set[str] = set()
    incomplete_scan: set[str] = set()
    for p in _workspace_snapshot_paths(root, incomplete_scan):
        if p.is_dir() and not p.is_symlink():
            current_directories.add(p.relative_to(root).as_posix())
        if p.is_symlink() or not p.is_file():
            continue
        try:
            current_files.add(p.relative_to(root).as_posix())
        except ValueError:
            pass
    for directory in incomplete_scan | {str(path) for path in opaque_directories}:
        record_restore_error(directory, OSError('snapshot membership was not completely observed'))
    for rel_path in current_files - snapshot.keys():
        relative = Path(rel_path)
        if any(relative.is_relative_to(directory) for directory in opaque_directories):
            continue
        try:
            with _snapshot_parent_fd(root, relative) as parent_fd:
                current = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                if stat.S_ISREG(current.st_mode):
                    os.unlink(relative.name, dir_fd=parent_fd)
        except (OSError, ValueError) as exc:
            record_restore_error(rel_path, exc)
    for rel_path, entry in snapshot.items():
        relative = Path(rel_path)
        if relative.is_absolute() or ".." in relative.parts or any(part in _SNAPSHOT_SKIP for part in relative.parts):
            continue
        if isinstance(entry, str):
            content = entry.encode("utf-8")
            mode = 0o644
        elif isinstance(entry, dict):
            if entry.get('directory') == 1:
                try:
                    with _snapshot_parent_fd(root, relative, create=True) as parent_fd:
                        try:
                            os.mkdir(relative.name, int(entry.get('mode') or 0o755), dir_fd=parent_fd)
                        except FileExistsError:
                            current = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                            if not stat.S_ISDIR(current.st_mode):
                                raise OSError('original directory replaced by non-directory')
                except (OSError, ValueError) as exc:
                    record_restore_error(rel_path, exc)
                continue
            encoded = entry.get("content_base64")
            saved_mode = entry.get("mode")
            if not isinstance(encoded, str) or not isinstance(saved_mode, int):
                if entry.get('opaque_directory') != 1:
                    record_restore_error(rel_path, OSError('original bytes were not captured'))
                continue
            try:
                content = base64.b64decode(encoded, validate=True)
            except ValueError:
                continue
            mode = saved_mode & 0o777
        else:
            continue
        try:
            with _snapshot_parent_fd(root, relative, create=True) as parent_fd:
                try:
                    existing = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1):
                    raise OSError('restore target is not a private regular file')
                temporary = f".onecode-restore-{os.urandom(16).hex()}"
                descriptor = os.open(
                    temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                    dir_fd=parent_fd,
                )
                try:
                    with os.fdopen(descriptor, "w+b") as handle:
                        opened = os.fstat(handle.fileno())
                        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                            raise OSError("snapshot staging target is not a private regular file")
                        PathGuard._verify_open_descriptor(handle.fileno(), root, root / relative.parent / temporary)
                        handle.write(content)
                        handle.flush()
                        os.fchmod(handle.fileno(), mode)
                        os.fsync(handle.fileno())
                        handle.seek(0)
                        if handle.read(len(content) + 1) != content:
                            raise OSError("snapshot staging contents changed before publication")
                        PathGuard._verify_open_descriptor(parent_fd, root, root / relative.parent)
                        staged = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
                        if ((staged.st_dev, staged.st_ino) != (opened.st_dev, opened.st_ino)
                                or not stat.S_ISREG(staged.st_mode) or staged.st_nlink != 1):
                            raise OSError("snapshot staging target changed before publication")
                        current_target: os.stat_result | None
                        try:
                            current_target = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            current_target = None
                        if current_target is not None and (
                            not stat.S_ISREG(current_target.st_mode) or current_target.st_nlink > 1
                        ):
                            raise OSError('restore target changed to an unsafe file')
                        os.replace(temporary, relative.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                        temporary = ""
                finally:
                    if temporary:
                        try:
                            os.unlink(temporary, dir_fd=parent_fd)
                        except FileNotFoundError:
                            pass
        except (OSError, ValueError) as exc:
            record_restore_error(rel_path, exc)
    for relative_text in sorted(current_directories - snapshot.keys(), key=lambda name: (name.count('/'), name), reverse=True):
        relative = Path(relative_text)
        if any(relative.is_relative_to(directory) for directory in opaque_directories):
            continue
        try:
            with _snapshot_parent_fd(root, relative) as parent_fd:
                os.rmdir(relative.name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            record_restore_error(relative_text, exc)
    return errors


def _snapshot_workspace_files(workspace: Path) -> dict[str, _SnapshotEntry]:
    """Capture original membership and safe regular-file bytes, regardless of encoding."""
    snapshot: dict[str, _SnapshotEntry] = {}
    root = workspace.resolve()
    opaque_directories: set[str] = set()
    remaining = _SNAPSHOT_MAX_TOTAL_BYTES
    for target in _workspace_snapshot_paths(root, opaque_directories):
        entry = _capture_snapshot_file(target, root, max_bytes=remaining)
        snapshot[target.relative_to(root).as_posix()] = entry
        if isinstance(entry, str):
            remaining -= len(entry.encode('utf-8'))
        elif isinstance(entry.get('content_base64'), str):
            remaining -= len(base64.b64decode(str(entry['content_base64'])))
    for relative in opaque_directories:
        snapshot[relative] = {"opaque_directory": 1}
    return snapshot


def _update_workspace_snapshot(
    workspace: Path,
    base_snapshot: _WorkspaceSnapshot,
    modified_paths: list[str] | None = None,
) -> dict[str, _SnapshotEntry]:
    """Incrementally update snapshot for modified paths, falling back to full scan when empty."""
    if not modified_paths:
        return _snapshot_workspace_files(workspace)
    updated = dict(base_snapshot)
    root = workspace.resolve()
    for rel in modified_paths:
        if not isinstance(rel, str) or not rel:
            continue
        if any(part in _SNAPSHOT_SKIP for part in Path(rel).parts):
            continue
        try:
            target = PathGuard.resolve_target(workspace, rel)
            rel_key = target.relative_to(root).as_posix()
        except (PathGuardError, OSError, ValueError):
            continue
        if not target.exists() and not target.is_symlink():
            updated.pop(rel_key, None)
            continue
        if target.is_dir() and not target.is_symlink():
            # A path-only update cannot establish the contents of a directory
            # omitted by the baseline scan. Retain its conservative boundary.
            entry = updated.get(rel_key)
            if not (isinstance(entry, dict) and entry.get("opaque_directory") == 1):
                updated[rel_key] = _capture_snapshot_file(target, root)
            continue
        occupied = sum(len(value.encode('utf-8')) if isinstance(value, str)
                       else len(base64.b64decode(str(value['content_base64'])))
                       if isinstance(value.get('content_base64'), str) else 0
                       for key, value in updated.items() if key != rel_key)
        updated[rel_key] = _capture_snapshot_file(target, root, max_bytes=max(0, _SNAPSHOT_MAX_TOTAL_BYTES - occupied))
    return updated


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


def _verifier_progress_score(checked: dict[str, Any]) -> float | None:
    """Return [0.0, 1.0] progress score from host_reward or graded verifier test counts."""
    host_rew = _numeric_reward(checked.get("host_reward"))
    if host_rew is not None:
        return host_rew
    results = checked.get("verifier_results")
    if not isinstance(results, list) or not results:
        return None
    from onecode.kernel.run_inspection import is_ungraded_verifier_result

    graded = [v for v in results if isinstance(v, dict) and not is_ungraded_verifier_result(v)]
    if not graded:
        return None
    required = [v for v in results if isinstance(v, dict) and v.get("required") is True]
    if len(required) > 1:
        if any(is_ungraded_verifier_result(v) for v in required):
            return None
        scores = []
        for verifier in required:
            score = _verifier_progress_score({"verifier_results": [verifier]})
            scores.append(score if score is not None else float(verifier.get("status") == "passed"))
        return round(sum(scores) / len(scores), 6)
    for v in graded:
        combined = f"{v.get('stdout_tail') or ''}\n{v.get('stderr_tail') or ''}"
        m_ran = re.search(r"\bRan ([1-9]\d*) tests?\b", combined)
        if m_ran:
            total = int(m_ran.group(1))
            if v.get("status") == "passed":
                return 1.0
            failed_count = 0
            m_fail = re.search(r"FAILED\s*\(([^)]+)\)", combined)
            if m_fail:
                details = m_fail.group(1)
                for kind in ("failures", "errors"):
                    km = re.search(rf"{kind}=(\d+)", details)
                    if km:
                        failed_count += int(km.group(1))
            if failed_count == 0:
                failed_count = max(1, len(_extract_failing_checks(checked)))
            return round(max(0.0, float(total - min(total, failed_count)) / float(total)), 6)
        passed = sum(int(m.group(1)) for m in re.finditer(r"\b(\d+)\s+passed\b", combined))
        failed = sum(int(m.group(1)) for m in re.finditer(r"\b(\d+)\s+failed\b", combined))
        errors = sum(int(m.group(1)) for m in re.finditer(r"\b(\d+)\s+errors?\b", combined))
        total_pytest = passed + failed + errors
        if total_pytest > 0:
            return round(float(passed) / float(total_pytest), 6)
    return None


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


def _restore_best_candidate(
    workspace: Path,
    current: dict[str, Any],
    best_checked: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
    comparison: dict[str, Any] | None = None,
) -> dict[str, Any]:
    errors = _restore_workspace_snapshot(workspace, best_snapshot)
    restored = dict(best_checked)
    if current.get("turn_history") is not None:
        restored["turn_history"] = current.get("turn_history")
    if current.get("repair_attempt_count") is not None:
        restored["repair_attempt_count"] = current.get("repair_attempt_count")
    if comparison is not None:
        restored["verification_comparison"] = comparison
    if errors:
        return _snapshot_restore_failed(restored, errors)
    return restored


def _snapshot_restore_failed(result: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    return {**result, 'status': 'halted', 'reason': 'read_error', 'partial': True,
            'verifier_integrity_error': 'read_error', 'verifier_passed': False,
            'delivery_status': 'blocked', 'rollback': {'rolled_back': False, 'errors': errors,
                                                      'restored_files': [], 'removed_files': []}}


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


def _apply_scored_repair(
    workspace: Path,
    tested: dict[str, Any],
    best_checked: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
    prev_reward: float | None,
    flat_rounds: int,
    effective_attempts: int,
    *,
    max_budget: int = 5,
) -> tuple[dict[str, Any], dict[str, Any], _WorkspaceSnapshot, float | None, int, int, bool]:
    """Keep the highest-scoring files without losing previously passing cases."""
    cur_rew = _verifier_progress_score(tested)
    comparison = _compare_required_results(best_checked, tested)
    if comparison is not None:
        tested["verification_comparison"] = comparison
        if comparison["regressed"] or not comparison["comparable"]:
            flat_rounds += 1
            stop = flat_rounds >= 2
            best_rew = _verifier_progress_score(best_checked)
            restored = _restore_best_candidate(workspace, tested, best_checked, best_snapshot, comparison)
            stop = stop or bool(restored.get('verifier_integrity_error'))
            return restored, best_checked, best_snapshot, best_rew, flat_rounds, effective_attempts, stop
        if comparison["progress"]:
            effective_attempts, flat_rounds, stop = repair_budget_after_score(
                effective_attempts, prev_reward, cur_rew, flat_rounds, max_budget=max_budget,
            )
            new_snapshot = _update_workspace_snapshot(
                workspace, best_snapshot, _modified_paths_from_result(tested),
            )
            return tested, dict(tested), new_snapshot, cur_rew, flat_rounds, effective_attempts, stop

    if cur_rew is None:
        return tested, best_checked, best_snapshot, prev_reward, flat_rounds, effective_attempts, False
    effective_attempts, flat_rounds, stop = repair_budget_after_score(
        effective_attempts, prev_reward, cur_rew, flat_rounds, max_budget=max_budget,
    )
    best_rew = _verifier_progress_score(best_checked)
    if best_rew is None or cur_rew > best_rew:
        new_snapshot = _update_workspace_snapshot(
            workspace, best_snapshot, _modified_paths_from_result(tested),
        )
        return tested, dict(tested), new_snapshot, cur_rew, flat_rounds, effective_attempts, stop
    has_host_reward = _numeric_reward(tested.get("host_reward")) is not None
    cur_snapshot = _snapshot_workspace_files(workspace)
    should_rollback = (cur_rew < best_rew) or has_host_reward or (cur_snapshot != best_snapshot)
    if should_rollback:
        restored = _restore_best_candidate(workspace, tested, best_checked, best_snapshot, comparison)
        stop = stop or bool(restored.get('verifier_integrity_error'))
        return restored, best_checked, best_snapshot, best_rew, flat_rounds, effective_attempts, stop
    return tested, best_checked, best_snapshot, best_rew, flat_rounds, effective_attempts, stop


def _testing_only_task(task: str) -> bool:
    from onecode.kernel.model_guidance import asks_for_new_tests

    return asks_for_new_tests(task)


def _deliver_best_repair(
    workspace: Path,
    current: dict[str, Any],
    best_checked: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
) -> dict[str, Any]:
    """Return the higher score without accepting per-case regression, and restore that snapshot."""
    if current.get('verifier_integrity_error'):
        return current
    delivered = dict(current)
    comparison = _compare_required_results(best_checked, current)
    if comparison is not None and (comparison["regressed"] or not comparison["comparable"]):
        delivered = _restore_best_candidate(workspace, current, best_checked, best_snapshot, comparison)
    else:
        best_reward = best_checked.get("host_reward")
        current_reward = current.get("host_reward")
        if isinstance(best_reward, (int, float)) and not isinstance(best_reward, bool):
            worse = (
                not isinstance(current_reward, (int, float))
                or isinstance(current_reward, bool)
                or float(best_reward) > float(current_reward)
            )
            if worse:
                delivered = _restore_best_candidate(workspace, current, best_checked, best_snapshot)
                delivered["host_reward"] = float(best_reward)
        else:
            best_eff = _verifier_progress_score(best_checked)
            cur_eff = _verifier_progress_score(current)
            if best_eff is not None and cur_eff is not None:
                if best_eff > cur_eff or (best_eff == cur_eff and _snapshot_workspace_files(workspace) != best_snapshot):
                    delivered = _restore_best_candidate(workspace, current, best_checked, best_snapshot)
    if delivered.get('verifier_integrity_error') or any(
        isinstance(row, dict) and row.get('required') is True and row.get('status') != 'passed'
        for row in delivered.get('verifier_results', [])
    ):
        return delivered
    reward = delivered.get("host_reward")
    if isinstance(reward, (int, float)) and not isinstance(reward, bool) and float(reward) >= 1.0 - 1e-9:
        delivered["status"] = "completed"
        delivered["reason"] = None
        delivered["partial"] = False
        return delivered
    if isinstance(reward, (int, float)) and not isinstance(reward, bool):
        delivered["status"] = "completed"
        delivered["partial"] = True
        delivered["verifier_status"] = "partial"
        if not delivered.get("reason"):
            delivered["reason"] = "verifier_failed"
        return delivered
    return delivered


def _build_repair_prompt_context(
    task: str,
    workspace: Path,
    current_checked: dict[str, Any],
    attempt: int,
    run_metadata: dict[str, Any],
    format_error_guidance: str | None,
    stalled_progress: bool,
    posture: str = "patch",
    is_clash: bool = False,
    is_stagnant: bool = False,
) -> tuple[str, str, int, int]:
    from onecode.kernel.model_guidance import format_verifier_diagnostics, repair_prompt
    failed_status = current_checked.get("status_code") or current_checked.get("task_status_code")
    failed_code = int(failed_status) if failed_status is not None else 32
    if attempt >= 2:
        failed_code = 47
    cooldown_ms = _compute_repair_cooldown(run_metadata, attempt, failed_code, "verifier_failure")
    if cooldown_ms > 0:
        time.sleep(cooldown_ms / 1000.0)
    tails: list[str] = []
    comparison = current_checked.get("verification_comparison")
    comparison_note = ""
    if isinstance(comparison, dict) and (
        comparison.get("lost_passed")
        or comparison.get("unknown_previous_passes")
        or comparison.get("comparable") is False
    ):
        parts: list[str] = ["Per-case comparison rejected candidate regression:"]
        if comparison.get("lost_passed"):
            parts.append("lost_passed=" + ", ".join(str(tid) for tid in comparison["lost_passed"][:6]))
        if comparison.get("unknown_previous_passes"):
            parts.append("not_rerun=" + ", ".join(str(tid) for tid in comparison["unknown_previous_passes"][:6]))
        if comparison.get("reasons"):
            parts.append("reasons=" + ", ".join(str(r) for r in comparison["reasons"][:4]))
        comparison_note = " ".join(parts)
    for item in (current_checked.get("verifier_results") or []):
        if not isinstance(item, dict):
            continue
        err = str(item.get("stderr_tail") or "").strip()
        out = str(item.get("stdout_tail") or "").strip()
        diag = format_verifier_diagnostics(out, err)
        if diag:
            tails.append(diag)
        else:
            if err:
                tails.append(err[-600:])
            if out:
                tails.append(out[-600:])
    preview_limit = 20000 if posture == "macro" else None
    prompt = repair_prompt(
        task,
        {**current_checked, "workspace_files": _src_files_for_repair(workspace, preview_limit=preview_limit)},
        workspace=workspace,
    )
    if _testing_only_task(task):
        prompt = prompt.replace(
            "Do not patch any path under tests/.",
            "STRICT: Do NOT touch application source code. Modify tests only.",
        )
        prompt = prompt.replace(
            "Return JSON with patches only. Do not return assets, execution_plan, or no_action. ",
            "Return one new test asset, or patches to that new test file. Do not return execution_plan or no_action. ",
        )
        from onecode.kernel.model_guidance import protected_python_files

        protected = protected_python_files(task)
        if protected:
            prompt += "\nForbidden files: " + ", ".join(protected) + "."
    else:
        prompt += "\nDo not patch any path under tests/. Change the implementation so the existing tests pass."
    if tails and all(t not in prompt for t in tails):
        prompt += "\nVerifier output:\n" + "\n".join(tails)
    if comparison_note and comparison_note not in prompt:
        prompt += "\n" + comparison_note
    if format_error_guidance:
        prompt += f"\n\nCRITICAL FIX FROM PREVIOUS TURN FORMAT ERROR:\n{format_error_guidance}\nYou must output valid JSON with a 'patches' list only."
    if is_clash:
        prompt += (
            "\n\nCRITICAL HARD GATE - CONFLICT DETECTED (ROLLBACK REQUIRED):\n"
            "Conflicting edits caused contradictory failures or cross-module regression.\n"
            "The workspace has been rolled back to the best verified checkpoint.\n"
            "Pivot execution posture and apply isolated, defensive adjustments only."
        )
    elif is_stagnant:
        prompt += (
            "\n\nCRITICAL HARD GATE - STAGNATION DETECTED:\n"
            "Verification stagnated with identical failure. Execution posture has been pivoted.\n"
            "Do NOT repeat previous logic. Expand or refocus your search to root callers."
        )
    if stalled_progress and posture == "micro":
        prompt += (
            "\n\nNOTICE - STALLED MICRO PATCH:\n"
            "The previous repair did not raise the score. "
            "Stay inside the line limit and inspect a different edge: 0, None, empty collections, case, or int versus str."
        )
    elif stalled_progress and posture != "macro":
        prompt += (
            "\n\nNOTICE - STALLED PROGRESS MUTATION DIRECTIVE:\n"
            "The previous repair attempt made NO score progress and failed the exact same checks.\n"
            "Do NOT repeat minor variations of the same logic. Pivot and rethink core assumptions:\n"
            "1. Check scalar and object types: are numbers parsed as int/float instead of strings? Are structured sub-objects preserved as dicts instead of flattened?\n"
            "2. Check duplicate handling: are duplicate records being counted twice or merged incorrectly?\n"
            "3. Check default parameter values, missing edge-case returns, and error type constants.\n"
            "4. Check if a related helper function in another workspace file needs the fix instead."
        )
    if posture == "micro":
        limit = _micro_line_limit(_verifier_progress_score(current_checked))
        prompt += (
            "\n\nMICRO-PATCH ONLY: the current score is at least 0.85. "
            f"Keep every search_block and replace_block within {limit} lines. "
            "Focus on edges: 0, None, empty lists, case folding, and int versus str. "
            "Leave passing behavior in place."
        )
    elif posture == "macro":
        prompt += (
            "\n\nMACRO-REPLAN: the current score is below 0.40. "
            "Replace the whole implementation in one patch. "
            "search_block must be the complete current file and replace_block the rewritten file. "
            "Keep the public function names. Do not edit tests or protected files."
        )
    if _testing_only_task(task):
        prompt += (
            "\n\nCRITICAL: Do not modify implementation files. "
            "Every new assertion must pass against the current implementation. "
            "If the new test fails on unchanged code, fix the test.\n"
            "If the new test file does not exist, return one JSON asset under tests/. "
            'Format: {"task":"modify tests only","assets":[{"path":"tests/<new_test>.py","content":"<complete unittest file>"}]}. '
            "If that file already exists, return patches only for it."
        )
    else:
        prompt += (
            "\n\nCRITICAL: Return valid JSON with patches only. Do NOT include execution_plan or assets.\n"
            "If multiple modifications are needed in the same file, combine them into ONE single patch for that file to prevent patch offset conflicts.\n"
            'Format: {"task":"repair verifier failure","patches":[{"path":"<file>","search_block":"<exact lines>","replace_block":"<fixed lines>"}]}'
        )
    span_id = "model-repair-after-check" if attempt == 1 else f"model-repair-after-check-{attempt}"
    resolved_file = workspace / ".onecode" / "resolved_approvals.json"
    if resolved_file.is_file():
        try:
            resolved_data = json.loads(resolved_file.read_text(encoding="utf-8"))
            for entry in resolved_data:
                res_val = entry.get("resolution")
                if res_val:
                    prompt += f"\n\nEngineer specification resolution: {res_val}."
        except Exception:
            pass
    return prompt, span_id, cooldown_ms, failed_code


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


def _host_detail_from_stdout(stdout: str) -> dict:
    decoder = json.JSONDecoder()
    for index, char in enumerate(stdout):
        if char != "{":
            continue
        try:
            parsed, _ = decoder.raw_decode(stdout[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("tests"), list):
            return parsed
    return {}


def apply_sanitized_host_grade(result: dict[str, Any], reward: object, detail: dict) -> dict[str, Any]:
    """Record an external host score without placing the verifier or its expected answers in the workspace."""
    from onecode.kernel.model_guidance import sanitize_host_failure_summary

    updated = dict(result)
    if result.get("verifier_integrity_error"):
        updated.update(status="halted", reason=result["verifier_integrity_error"], delivery_status="blocked", partial=True)
        return updated
    if isinstance(reward, bool) or not isinstance(reward, (int, float)):
        return updated
    score = float(reward)
    updated["host_reward"] = score
    required = [item for item in result.get("verifier_results", [])
                if isinstance(item, dict) and item.get("required") is True]
    if score >= 1.0 - 1e-9:
        if not required or all(item.get("status") == "passed" for item in required):
            updated["status"] = "completed"
            updated["reason"] = None
        return updated
    summary = sanitize_host_failure_summary(detail if isinstance(detail, dict) else {})
    updated["status"] = "halted"
    updated["reason"] = "verifier_failed"
    updated["verifier_results"] = [*required,
        {
            "id": "host-verifier",
            "status": "failed",
            "reason": "verifier_failed",
            "stdout_tail": summary,
            "stderr_tail": "",
        }
    ]
    return updated


def _apply_external_host_grade(
    result: dict[str, Any],
    workspace: Path,
    run_metadata: dict[str, Any],
    *,
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    raw = str(run_metadata.get("host_verifier_path") or "").strip()
    if not raw:
        return result
    path = Path(raw).expanduser()
    try:
        resolved = path.resolve()
        root = workspace.resolve()
    except OSError:
        return result
    if not resolved.is_file() or resolved.is_relative_to(root):
        return result
    effective_sandbox = sandbox_config if sandbox_config is not None else run_metadata.get("sandbox_config")
    from onecode.kernel.verifier import run_host_verifier

    checked, reward = run_host_verifier(workspace, resolved, sandbox_config=effective_sandbox)
    detail = _host_detail_from_stdout(checked.stdout_tail)
    graded = apply_sanitized_host_grade(result, reward, detail)
    if checked.container_id:
        graded["container_id"] = checked.container_id
        graded["container_image"] = checked.container_image
        graded["container_arch"] = checked.container_arch
    return graded


def _contract_has_reason_enum(workspace: Path) -> bool:
    """Check if visible contract documents explicitly enumerate allowed reason slugs."""
    from onecode.kernel.model_guidance import _iter_contract_docs

    docs = _iter_contract_docs(workspace)
    if not docs:
        return False
    combined = "\n\n".join(doc.read_text(encoding="utf-8", errors="ignore") for doc in docs if doc.is_file())
    if not combined:
        return False
    lowered = combined.lower()
    if "reason" not in lowered and "decision" not in lowered:
        return True

    if re.search(r"(?i)(?:allowed|valid|possible|return|reject)?\s*reasons?[:\s]+(?:\n\s*[-*+]\s+[`'\"]?[a-z0-9_-]+[`'\"]?)+", combined):
        return True
    if re.search(r"(?i)\|\s*(?:reason|reason_code|code)\s*\|[^\n]+\|\n\|[-:\s|]+\|\n(?:\|\s*[`'\"]?[a-z0-9_-]+[`'\"]?\s*\|[^\n]+\|\n?)+", combined):
        return True
    if re.search(r"(?i)class\s+\w*Reason\w*\s*\(\s*(?:str,\s*)?Enum\s*\):", combined):
        return True
    if re.search(r"(?i)Literal\[(?:\s*['\"][a-z0-9_-]+['\"]\s*,?)+\]", combined):
        return True
    if re.search(r"(?i)reasons?\s+(?:are|can be|must be|include|one of)[:\s]+(?:\s*[`'\"][a-z0-9_-]+[`'\"]\s*,?)+", combined):
        return True

    return False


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


def _extract_emitted_reasons(workspace: Path, tested: dict[str, Any] | None = None) -> list[str]:
    """Extract model-emitted reason strings from decisions.json, python files, or verifier output."""
    emitted: list[str] = []
    decisions_candidates = [workspace / "decisions.json"]
    for p in sorted(workspace.glob("**/decisions.json")):
        if p not in decisions_candidates:
            decisions_candidates.append(p)
    for path in decisions_candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                items = data if isinstance(data, list) else data.get("decisions") or data.get("results") or [data]
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict):
                            r = it.get("reason")
                            if isinstance(r, str) and r and r not in emitted:
                                emitted.append(r)
            except Exception:
                pass

    skip_dirs = {".git", ".onecode", "__pycache__", ".venv", "tests"}
    for py_file in sorted(workspace.rglob("*.py")):
        if any(part in skip_dirs for part in py_file.relative_to(workspace).parts):
            continue
        try:
            content = py_file.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r'["\']reason["\']\s*:\s*["\']([a-z0-9_]+)["\']', content):
                val = m.group(1).strip()
                if val and val not in {"none", "unknown", "error", "reason", "null"} and val not in emitted:
                    emitted.append(val)
            for m in re.finditer(r'\breason\s*=\s*["\']([a-z0-9_]+)["\']', content):
                val = m.group(1).strip()
                if val and val not in {"none", "unknown", "error", "reason", "null"} and val not in emitted:
                    emitted.append(val)
        except Exception:
            pass

    if tested:
        for res in tested.get("verifier_results") or []:
            if isinstance(res, dict):
                text = str(res.get("stdout_tail") or "") + "\n" + str(res.get("stderr_tail") or "")
                for m in re.finditer(r"AssertionError:\s*['\"]([a-z0-9_]+)['\"]\s*!=", text):
                    val = m.group(1).strip()
                    if val and val not in emitted:
                        emitted.append(val)
    return emitted


def _maybe_open_reason_clarification_approval(
    workspace: Path,
    task: str,
    tested: dict[str, Any],
    current_checked: dict[str, Any],
    best_checked: dict[str, Any],
    attempt: int = 1,
    best_snapshot: _WorkspaceSnapshot | None = None,
    run_metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """When visible contract lacks reason enum and repair stagnates, open a pending approval."""
    if _contract_has_reason_enum(workspace):
        return None

    failing_checks = _extract_failing_checks(tested) or _extract_failing_checks(current_checked)
    emitted_reasons = _extract_emitted_reasons(workspace, tested)

    lowered_task = task.lower()
    policy_keywords = ("reason", "policy", "eligibility", "eligible", "refund", "coupon", "deny", "decision")
    is_policy_context = (
        any(k in lowered_task for k in policy_keywords)
        or any(any(k in check.lower() for k in policy_keywords) for check in failing_checks)
        or bool(emitted_reasons)
        or (workspace / "decisions.json").is_file()
    )
    if not is_policy_context:
        return None

    from onecode.kernel.cycle_approvals import persist_pending_approval

    best_rew = _numeric_reward(best_checked.get("host_reward"))
    tool_name = "clarify_decision_reason"
    params = {
        "task": task,
        "failing_checks": failing_checks or ["policy_decision_check"],
        "emitted_reasons": emitted_reasons,
        "stalled_reward": best_rew,
        "best_snapshot": best_snapshot or _snapshot_workspace_files(workspace),
        "run_metadata": run_metadata or {},
        "question": "Specification does not enumerate allowed reason codes. Select or specify the expected short code before continuing.",
    }
    return persist_pending_approval(workspace, tool_name, params)


def _handle_repair_budget_stop(
    workspace: Path,
    task: str,
    tested: dict[str, Any],
    current_checked: dict[str, Any],
    best_checked: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
    attempt: int,
    run_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    delivered = _deliver_best_repair(workspace, current_checked, best_checked, best_snapshot)
    delivered["repair_attempt_count"] = attempt
    approval = _maybe_open_reason_clarification_approval(
        workspace=workspace,
        task=task,
        tested=tested,
        current_checked=current_checked,
        best_checked=best_checked,
        attempt=attempt,
        best_snapshot=best_snapshot,
        run_metadata=run_metadata,
    )
    if approval is not None:
        delivered["status"] = "halted"
        delivered["reason"] = "approval_required"
        delivered["pending_approval_id"] = approval.get("id")
        delivered["pending"] = {"tool_name": approval.get("tool_name"), "params": approval.get("params")}
        delivered["approval_status"] = approval.get("status", "PENDING_APPROVAL")
        _append_repair_turn(delivered, delivered, "approval_required")
    return delivered


def _select_target_slugs_to_replace(
    emitted_reasons: list[str],
    selected_slug: str,
    failing_checks: list[str] | None = None,
    explicit_target: str | None = None,
) -> list[str]:
    """Select the specific candidate reason slug(s) to replace rather than replacing all."""
    if explicit_target and explicit_target in emitted_reasons:
        return [explicit_target]
    if explicit_target:
        return [explicit_target]
    if not emitted_reasons:
        return []
    if len(emitted_reasons) == 1:
        return list(emitted_reasons)

    def _tokens(s: str) -> set[str]:
        return {w.lower() for w in re.findall(r"[a-zA-Z0-9]+", s)}

    slug_tokens = _tokens(selected_slug)
    check_tokens: set[str] = set()
    for c in (failing_checks or []):
        check_tokens.update(_tokens(c))

    scored: list[tuple[int, str]] = []
    for cand in emitted_reasons:
        cand_tokens = _tokens(cand)
        score = len(cand_tokens & slug_tokens) * 3 + len(cand_tokens & check_tokens) * 2
        scored.append((score, cand))

    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_cand = scored[0]
    if best_score > 0:
        return [best_cand]
    return list(emitted_reasons)


def apply_approved_slug_repair(
    workspace: Path,
    approval_params: dict[str, Any],
    selected_slug: str,
) -> dict[str, Any]:
    """Resume from highest-scoring snapshot, apply engineer-provided reason short code, and re-grade."""
    if not selected_slug:
        return {"status": "unchanged", "reason": "no_slug_provided"}

    best_snapshot = approval_params.get("best_snapshot")
    if isinstance(best_snapshot, dict) and best_snapshot:
        errors = _restore_workspace_snapshot(workspace, best_snapshot)
        if errors:
            return _snapshot_restore_failed({}, errors)

    emitted_reasons = approval_params.get("emitted_reasons") or _extract_emitted_reasons(workspace)
    explicit_target = approval_params.get("target_slug") or approval_params.get("replace_slug")
    failing_checks = approval_params.get("failing_checks") or []
    targets_to_replace = _select_target_slugs_to_replace(
        emitted_reasons,
        selected_slug,
        failing_checks=failing_checks,
        explicit_target=explicit_target,
    )
    skip_dirs = {".git", ".onecode", "__pycache__", ".venv", "tests"}
    modified_paths: list[str] = []

    for py_file in sorted(workspace.rglob("*.py")):
        if any(part in skip_dirs for part in py_file.relative_to(workspace).parts):
            continue
        try:
            content = py_file.read_text(encoding="utf-8")
            orig = content
            for old_reason in targets_to_replace:
                if old_reason and old_reason in content:
                    content = re.sub(
                        r"([\'\"])" + re.escape(old_reason) + r"\1",
                        r"\g<1>" + selected_slug + r"\g<1>",
                        content,
                    )
            if content != orig:
                py_file.write_text(content, encoding="utf-8")
                modified_paths.append(py_file.relative_to(workspace).as_posix())
        except (OSError, UnicodeDecodeError):
            pass

    for json_file in sorted(workspace.glob("**/decisions.json")):
        try:
            content = json_file.read_text(encoding="utf-8")
            orig = content
            for old_reason in targets_to_replace:
                if old_reason and old_reason in content:
                    content = re.sub(
                        r"([\'\"])" + re.escape(old_reason) + r"\1",
                        r"\g<1>" + selected_slug + r"\g<1>",
                        content,
                    )
            if content != orig:
                json_file.write_text(content, encoding="utf-8")
                modified_paths.append(json_file.relative_to(workspace).as_posix())
        except (OSError, UnicodeDecodeError):
            pass

    run_metadata = dict(approval_params.get("run_metadata") or {})
    if not run_metadata.get("host_verifier_path"):
        raw_verifier = run_metadata.get("host_verifier") or _resolve_host_verifier_path(workspace)
        if raw_verifier:
            run_metadata["host_verifier_path"] = str(raw_verifier)

    base_result: dict[str, Any] = {
        "status": "completed",
        "reason": None,
        "host_reward": approval_params.get("stalled_reward", 0.0),
        "modified_paths": modified_paths,
    }
    regraded = _with_sandbox_tests(base_result, workspace, run_metadata.get("sandbox_config"))
    regraded = _apply_external_host_grade(
        regraded, workspace, run_metadata, sandbox_config=run_metadata.get("sandbox_config")
    )
    new_reward = _numeric_reward(regraded.get("host_reward"))
    if new_reward is not None and new_reward >= 1.0 - 1e-9:
        regraded["status"] = "completed"
        regraded["reason"] = None
        regraded["partial"] = False
    elif new_reward is not None:
        regraded["status"] = "completed"
        regraded["partial"] = True
        regraded["reason"] = "verifier_failed" if new_reward < 1.0 else None

    return regraded


def _reset_macro_posture_if_needed(
    task: str,
    workspace: Path,
    current_checked: dict[str, Any],
    initial_snapshot: _WorkspaceSnapshot,
    run_metadata: dict[str, Any],
) -> tuple[dict[str, Any], str, bool]:
    if _snapshot_workspace_files(workspace) != initial_snapshot:
        errors = _restore_workspace_snapshot(workspace, initial_snapshot)
        if errors:
            return _snapshot_restore_failed(current_checked, errors), '', True
        regraded = _apply_external_host_grade(
            dict(current_checked),
            workspace,
            run_metadata,
            sandbox_config=run_metadata.get("sandbox_config"),
        )
        regraded["turn_history"] = current_checked.get("turn_history")
        if regraded.get("reason") != "verifier_failed":
            return regraded, "", True
        posture = _task_repair_posture(task, _numeric_reward(regraded.get("host_reward")))
        return regraded, posture, False
    return current_checked, "macro", False


def _guard_vacuous_repair_result(
    workspace: Path,
    tested: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
) -> dict[str, Any]:
    verifiers = tested.get("verifier_results") or []
    if any(isinstance(v, dict) and v.get("reason") == "no_unittest_collected" for v in verifiers):
        errors = _restore_workspace_snapshot(workspace, best_snapshot)
        if errors:
            return _snapshot_restore_failed(tested, errors)
        guarded = dict(tested)
        guarded["status"] = "halted"
        guarded["reason"] = "verifier_failed"
        guarded["delivery_status"] = "unverified"
        return guarded
    return tested


def _obtain_validated_repair_plan(
    prompt: str,
    span_id: str,
    posture: str,
    score: float | None,
    runtime_ctx: ModelTaskRuntimeContext | None = None,
    **legacy_kwargs: Any,
) -> tuple[ModelPlan | None, dict[str, Any] | None, str | None, str | None]:
    from onecode.kernel.model_planning import traced_provider_plan_retrying

    ctx = ModelTaskRuntimeContext.coerce_keyword_call(runtime_ctx, legacy_kwargs)
    plan, failure = traced_provider_plan_retrying(
        provider=ctx.active_provider,
        task=prompt,
        model_context=ctx.model_context,
        trace_path=ctx.trace_path,
        provider_config=ctx.provider_config,
        resolved_model=ctx.resolved_model,
        http_timeout_seconds=ctx.http_timeout_seconds,
        planning_context=ctx.planning_context,
        span_id=span_id,
    )
    if failure is not None:
        failure_kind = failure.get("failure_kind")
        if failure_kind in {"invalid_model_plan", "no_actionable_plan"}:
            fmt = f"Previous turn failed with format error ({failure_kind}): {failure.get('detail') or 'Output was not a valid patch plan'}."
            return None, None, fmt, str(failure_kind)
        return None, failure, None, None
    if plan is None:
        return None, {"failure_kind": "no_actionable_plan"}, None, None

    plan = synthesize_single_asset_repair(plan, ctx.workspace)
    if plan.patches and plan.execution_steps:
        plan = ModelPlan(task=plan.task, patches=plan.patches, no_action_reason=plan.no_action_reason)
    limit = _micro_line_limit(score)
    safety_err, guidance = _validate_repair_plan_safety(plan, ctx.task, micro_patch=posture == "micro", micro_line_limit=limit)
    if safety_err is not None:
        return None, None, guidance, safety_err
    return plan, None, None, None


def _evaluate_turn_repair_governance(
    task: str,
    current_checked: dict[str, Any],
    posture: str,
    flat_rounds: int,
    is_clash: bool,
    score: float | None = None,
) -> tuple[str, bool, bool, str]:
    from onecode.kernel.terminal_runtime_policy import edit_progress

    current_score = score if score is not None else _verifier_progress_score(current_checked)
    norm_history = list(current_checked.get("turn_history") or [])
    progress = edit_progress(norm_history)
    gate_clash = is_clash and progress != "repeated_edit"
    gate_stagnant = progress == "stalled" or (flat_rounds >= 1 and not gate_clash)
    new_posture = _resolve_repair_posture(
        task,
        current_score,
        prev_posture=posture,
        flat_rounds=flat_rounds,
        is_clash=gate_clash,
        is_stagnant=gate_stagnant,
        stability_state=progress,
    )
    return new_posture, gate_clash, gate_stagnant, progress


def _init_repair_loop_state(
    result: dict[str, Any],
    task: str,
    workspace: Path,
    sandbox_config: Any | None,
    run_metadata: dict[str, Any],
    max_repair_attempts: int,
    verifier_specs: tuple[VerifierSpec, ...] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any], dict[str, Any], _WorkspaceSnapshot, _WorkspaceSnapshot, int, float | None]:
    modified = _modified_paths_from_result(result)
    _generate_missing_artifacts(task, workspace, modified)
    checked = _with_sandbox_tests(result, workspace, sandbox_config, verifier_specs=verifier_specs)
    checked = _apply_external_host_grade(checked, workspace, run_metadata, sandbox_config=sandbox_config)
    has_testable_verifier = sandbox_config is not None or bool(str(run_metadata.get("host_verifier_path") or "").strip())
    if checked.get("reason") != "verifier_failed" or max_repair_attempts <= 0 or not has_testable_verifier:
        return checked, {}, {}, {}, {}, 0, None
    current_checked = dict(checked)
    current_result = dict(result)
    best_snapshot = _snapshot_workspace_files(workspace)
    initial_snapshot = dict(best_snapshot)
    initial_history = _seed_turn_history(checked, modified)
    current_checked["turn_history"] = initial_history
    current_result["turn_history"] = initial_history
    effective_attempts = resolve_effective_repair_attempts(workspace, max_repair_attempts, run_metadata)
    prev_reward = _verifier_progress_score(checked)
    return None, current_checked, current_result, best_snapshot, initial_snapshot, effective_attempts, prev_reward


def _finish_verified_task(
    result: dict[str, Any],
    runtime_ctx: Any = None,
    *legacy_args: Any,
    **legacy_kwargs: Any,
) -> dict[str, Any]:
    ctx = ModelTaskRuntimeContext.coerce_finish_call(runtime_ctx, legacy_args, legacy_kwargs)
    finished = _finish_verified_task_impl(result, ctx)
    return _finalize_classic_result(finished, result, ctx.workspace)


def _finish_verified_task_impl(
    result: dict[str, Any], ctx: ModelTaskRuntimeContext,
) -> dict[str, Any]:
    from onecode.kernel.model_planning import execute_model_plan, failed_model_result
    from onecode.kernel.terminal_runtime_policy import edit_progress

    early, current_checked, current_result, best_snapshot, initial_snapshot, effective_attempts, prev_reward = (
        _init_repair_loop_state(
            result, ctx.task, ctx.workspace, ctx.sandbox_config, ctx.run_metadata, ctx.max_repair_attempts, ctx.verifier_specs
        )
    )
    if early is not None:
        return early
    best_checked = dict(current_checked)
    format_error_guidance: str | None = None
    flat_rounds = 0
    macro_done = False
    is_clash = False
    posture = _resolve_repair_posture(ctx.task, prev_reward)

    attempt = 1
    while attempt <= effective_attempts:
        current_score = _verifier_progress_score(current_checked)
        posture, gate_clash, gate_stagnant, _ = _evaluate_turn_repair_governance(
            task=ctx.task,
            current_checked=current_checked,
            posture=posture,
            flat_rounds=flat_rounds,
            is_clash=is_clash,
            score=current_score,
        )
        if posture == "macro" and not macro_done:
            current_checked, posture, early_exit = _reset_macro_posture_if_needed(
                ctx.task, ctx.workspace, current_checked, initial_snapshot, ctx.run_metadata
            )
            if early_exit:
                return current_checked
            current_result = dict(current_checked)
            macro_done = True
        prompt, span_id, cooldown_ms, failed_code = _build_repair_prompt_context(
            task=ctx.task,
            workspace=ctx.workspace,
            current_checked=current_checked,
            attempt=attempt,
            run_metadata=ctx.run_metadata,
            format_error_guidance=format_error_guidance,
            stalled_progress=flat_rounds >= 1,
            posture=posture,
            is_clash=gate_clash,
            is_stagnant=gate_stagnant,
        )
        plan, failure, plan_guidance, plan_err = _obtain_validated_repair_plan(
            prompt,
            span_id,
            posture,
            current_score,
            ctx,
        )
        if plan_err is not None:
            if attempt < effective_attempts:
                format_error_guidance = plan_guidance
                _append_repair_turn(current_checked, current_result, plan_err)
                attempt += 1
                continue
            final_err = "repair_plan_must_use_patches_only" if plan_err == "repair_plan_cannot_modify_tests" else plan_err
            rejected = repair_rejected_result(current_checked, ctx.run_id, final_err, repair_attempt_count=attempt)
            return _deliver_best_repair(ctx.workspace, rejected, best_checked, best_snapshot)
        if failure is not None:
            failed_model = _enrich_failed_model_with_repair_state(
                failed_model_result(ctx.model_context, failure),
                current_checked,
                attempt,
            )
            best_reward = _verifier_progress_score(best_checked)
            failed_reward = _verifier_progress_score(failed_model)
            if best_reward is not None and (failed_reward is None or best_reward > failed_reward):
                return _deliver_best_repair(ctx.workspace, failed_model, best_checked, best_snapshot)
            return failed_model
        assert plan is not None
        repair_metadata = _build_repair_metadata(ctx.run_metadata, failed_code, attempt, cooldown_ms)
        repaired = execute_model_plan(plan, **ctx.execute_plan_kwargs(run_metadata=repair_metadata))
        merged = merge_repair_result(current_result, repaired, repair_attempt_count=attempt, workspace=ctx.workspace)
        if repaired.get("status") != "completed":
            errors = _restore_workspace_snapshot(ctx.workspace, best_snapshot)
            if errors:
                return _snapshot_restore_failed(merged, errors)
            _append_repair_turn(current_checked, current_result, str(repaired.get("reason") or "repair_execution_failed"))
            attempt += 1
            continue
        tested = _with_sandbox_tests(merged, ctx.workspace, ctx.sandbox_config, verifier_specs=ctx.verifier_specs)
        tested = _apply_external_host_grade(
            tested, ctx.workspace, ctx.run_metadata, sandbox_config=ctx.sandbox_config
        )
        tested = _guard_vacuous_repair_result(ctx.workspace, tested, best_snapshot)
        if tested.get("reason") != "verifier_failed":
            return tested
        (
            current_checked,
            best_checked,
            best_snapshot,
            prev_reward,
            flat_rounds,
            effective_attempts,
            stop,
        ) = _apply_scored_repair(
            ctx.workspace,
            tested,
            best_checked,
            best_snapshot,
            prev_reward,
            flat_rounds,
            effective_attempts,
            max_budget=ctx.max_repair_attempts,
        )
        cur_history = list(current_checked.get("turn_history") or [])
        new_state = edit_progress(cur_history)
        tested_rew = _verifier_progress_score(tested)
        best_rew = _verifier_progress_score(best_checked)
        regressed_cmp = isinstance(tested.get("verification_comparison"), dict) and bool(tested["verification_comparison"].get("regressed"))
        is_clash = bool(tested_rew is not None and best_rew is not None and tested_rew < best_rew) or (new_state == "repeated_edit") or regressed_cmp
        current_result = dict(current_checked)
        if stop:
            return _handle_repair_budget_stop(
                ctx.workspace, ctx.task, tested, current_checked, best_checked, best_snapshot, attempt, ctx.run_metadata
            )
        attempt += 1
    delivered = _deliver_best_repair(ctx.workspace, current_checked, best_checked, best_snapshot)
    delivered["repair_attempt_count"] = max(int(delivered.get("repair_attempt_count") or 0), attempt - 1)
    return delivered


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


def _validate_repair_plan_safety(
    repair_plan: ModelPlan,
    task: str,
    *,
    micro_patch: bool = False,
    micro_line_limit: int = 40,
) -> tuple[str | None, str | None]:
    from onecode.kernel.model_guidance import asks_for_new_tests, protected_python_files, required_python_files
    is_testing_task = asks_for_new_tests(task) or any(_is_test_path(p) for p in required_python_files(task))
    if is_testing_task and _is_new_test_asset_plan(repair_plan):
        return None, None
    if not is_patch_only_repair_plan(repair_plan):
        return (
            "repair_plan_must_use_patches_only",
            "repair_plan_must_use_patches_only: return valid JSON containing 'patches' only (do NOT return assets or execution_plan).",
        )
    if micro_patch and _micro_patch_too_wide(repair_plan, micro_line_limit):
        return (
            "repair_plan_exceeds_micro_patch",
            f"repair_plan_exceeds_micro_patch: the score is already high. Keep every patch within {micro_line_limit} lines.",
        )
    if not is_testing_task and any(_is_test_path(p.path) for p in repair_plan.patches):
        return (
            "repair_plan_cannot_modify_tests",
            "repair_plan_cannot_modify_tests: modifying paths under tests/ is forbidden. Patch implementation files only.",
        )
    protected_files = set(protected_python_files(task))
    if any(
        (p.path in protected_files or Path(p.path).name in protected_files)
        for p in repair_plan.patches
    ):
        return (
            "repair_plan_cannot_modify_protected_files",
            f"repair_plan_cannot_modify_protected_files: modifying protected files ({', '.join(protected_files)}) is forbidden.",
        )
    return None, None


def _run_model_task_repair_loop(
    result: dict[str, Any],
    runtime_ctx: Any = None,
    *legacy_args: Any,
    **legacy_kwargs: Any,
) -> dict[str, Any]:
    ctx = ModelTaskRuntimeContext.coerce_repair_loop_call(runtime_ctx, legacy_args, legacy_kwargs)
    finished = _run_model_task_repair_loop_impl(result, ctx)
    return _finalize_classic_result(finished, result, ctx.workspace)


def _run_model_task_repair_loop_impl(
    result: dict[str, Any], ctx: ModelTaskRuntimeContext,
) -> dict[str, Any]:
    from onecode.kernel.model_guidance import repair_prompt
    from onecode.kernel.model_planning import execute_model_plan, failed_model_result, traced_provider_plan

    failed_result = dict(result)
    failed_result["turn_history"] = _seed_turn_history(failed_result)
    effective_attempts = resolve_effective_repair_attempts(
        ctx.workspace, ctx.max_repair_attempts, ctx.run_metadata
    )
    format_error_guidance: str | None = None
    for attempt in range(1, effective_attempts + 1):
        failed_status = failed_result.get("status_code") or failed_result.get("task_status_code")
        failed_code = int(failed_status) if failed_status is not None else 32
        if attempt >= 2:
            failed_code = 47
        scenario = "verifier_failure" if failed_result.get("status") == "verifier_failed" else "provider_failure"
        cooldown_ms = _compute_repair_cooldown(ctx.run_metadata, attempt, failed_code, scenario)
        if cooldown_ms > 0:
            time.sleep(cooldown_ms / 1000.0)
        repair_task_prompt = repair_prompt(
            ctx.task,
            {**failed_result, "workspace_files": _src_files_for_repair(ctx.workspace)},
            workspace=ctx.workspace,
        )
        if format_error_guidance:
            repair_task_prompt += f"\n\nCRITICAL FIX FROM PREVIOUS TURN FORMAT ERROR:\n{format_error_guidance}\nYou must output valid JSON with a 'patches' list only."
        repair_plan, failure = traced_provider_plan(
            provider=ctx.active_provider,
            task=repair_task_prompt,
            model_context=ctx.model_context,
            trace_path=ctx.trace_path,
            provider_config=ctx.provider_config,
            resolved_model=ctx.resolved_model,
            http_timeout_seconds=ctx.http_timeout_seconds,
            planning_context=ctx.planning_context,
            span_id=f"model-repair-{attempt}",
        )
        if failure is not None:
            failure_kind = failure.get("failure_kind")
            if attempt < effective_attempts and failure_kind in {"invalid_model_plan", "no_actionable_plan"}:
                format_error_guidance = f"Previous turn failed with format error ({failure_kind}): {failure.get('detail') or 'Output was not a valid patch plan'}."
                hist = list(failed_result.get("turn_history") or [])
                hist.append({
                    "turn_id": len(hist) + 1,
                    "branch_name": _TURN_LABELS[len(hist) % len(_TURN_LABELS)],
                    "status": "halted",
                    "reason": failure_kind,
                    "modified_files": [],
                })
                failed_result = dict(failed_result)
                failed_result["turn_history"] = hist
                continue
            failed_model = failed_model_result(ctx.model_context, failure)
            return _enrich_failed_model_with_repair_state(failed_model, failed_result, attempt)
        assert repair_plan is not None
        repair_plan = synthesize_single_asset_repair(repair_plan, ctx.workspace)
        safety_err, guidance = _validate_repair_plan_safety(repair_plan, ctx.task)
        if safety_err is not None:
            if attempt < effective_attempts:
                format_error_guidance = guidance
                hist = list(failed_result.get("turn_history") or [])
                hist.append({
                    "turn_id": len(hist) + 1,
                    "branch_name": _TURN_LABELS[len(hist) % len(_TURN_LABELS)],
                    "status": "halted",
                    "reason": safety_err,
                    "modified_files": [],
                })
                failed_result = dict(failed_result)
                failed_result["turn_history"] = hist
                continue
            return repair_rejected_result(
                failed_result,
                ctx.run_id,
                safety_err,
                repair_attempt_count=attempt,
            )
        repair_metadata = _apply_repair_state_interventions(
            ctx.run_metadata,
            failed_code,
            attempt,
            cooldown_ms,
            extra={
                "model_plan_task": repair_plan.task,
                "model_plan_asset_count": len(repair_plan.assets),
                "model_plan_patch_count": len(repair_plan.patches),
                "model_plan_execution_step_count": len(repair_plan.execution_steps),
                "repair_of_run_id": ctx.run_id,
            },
        )
        repair_result = execute_model_plan(
            repair_plan,
            **ctx.execute_plan_kwargs(run_metadata=repair_metadata),
        )
        merged = merge_repair_result(failed_result, repair_result, repair_attempt_count=attempt, workspace=ctx.workspace)
        if repair_result.get("status") == "completed":
            return _with_sandbox_tests(merged, ctx.workspace, ctx.sandbox_config, verifier_specs=ctx.verifier_specs)
        has_testable_verifier = ctx.sandbox_config is not None
        if has_testable_verifier and (repair_result.get("completed_count", 0) > 0 or _modified_paths_from_result(repair_result)):
            provisional = dict(merged)
            provisional["status"] = "completed"
            provisional["reason"] = None
            verified = _with_sandbox_tests(provisional, ctx.workspace, ctx.sandbox_config, verifier_specs=ctx.verifier_specs)
            if verified.get("status") == "completed" and verified.get("reason") is None:
                verified["repaired"] = True
                return verified
        failed_result = merged
    has_testable_verifier = ctx.sandbox_config is not None
    if has_testable_verifier and failed_result.get("status") != "completed":
        provisional = dict(failed_result)
        provisional["status"] = "completed"
        provisional["reason"] = None
        verified = _with_sandbox_tests(provisional, ctx.workspace, ctx.sandbox_config, verifier_specs=ctx.verifier_specs)
        if verified.get("status") == "completed" and verified.get("reason") is None:
            verified["repaired"] = True
            return verified
        for key in ("host_reward", "container_id", "container_image", "container_arch"):
            if key in verified and key not in failed_result:
                failed_result[key] = verified[key]
    return failed_result



import hashlib
from pathlib import Path
from typing import Any

from onecode.kernel.checkpoint import (
    atomic_write_json,
    manifest_size_metrics,
    run_evidence_write_lock,
    utc_now_iso,
    validate_manifest_metrics,
    validate_skill_selection,
    write_global_wal,
    write_ledger,
)
from onecode.kernel.context import create_context
from onecode.kernel.execution_state_policy import (
    classify_outcome,
    dispatch_decision,
    entropy_regulated_state,
    action_reason,
    transition_for_state,
)
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.inspection import (
    LEDGER_COUNT_FIELDS,
    read_json,
    validate_manifest_checkpoint_evidence,
    validate_balance_mutation_evidence,
    validate_evidence_chain,
    validate_ledger_counts,
    validate_status_document,
    validate_trace_completion,
    mutation_summary_from_assets,
)
from onecode.kernel.run_id import validate_run_id
from onecode.kernel.core_state_policy import delivery_decision
from onecode.kernel.state_evidence import execution_profile
from onecode.kernel.state_records import public_state_record
from onecode.kernel.trace import TraceEvent, trace_evidence_metrics, write_trace_event
from onecode.kernel.wal import (
    decode_balance_mutation_tuple,
    global_wal_evidence_metrics,
    global_wal_paths,
    read_validated_global_wal_segment,
)


def _is_non_certifying_verifier_result(verifier: dict) -> bool:
    """Syntax-only checks can block delivery on failure, never certify it."""
    if verifier.get("evidence_origin") == "syntax_check_only":
        return True
    if verifier.get("id") == "python-compileall":
        return True
    command = verifier.get("command")
    if isinstance(command, list):
        return any(command[i : i + 2] == ["-m", "compileall"] for i in range(1, len(command) - 1))
    return False


def verification_state(ledger: dict) -> bool | None:
    """Read whether an executed verification gate passed.

    ``None`` means no verifier ran. Counts can complete a run but cannot
    certify it, so the delivery decision must distinguish the two.
    """
    results = ledger.get("verifier_results")
    if not isinstance(results, list) or not results:
        return None
    dicts = [item for item in results if isinstance(item, dict)]
    if not dicts:
        return None
    graded = [item for item in dicts if not is_ungraded_verifier_result(item)]
    if not graded:
        return None
    if any(item.get("status") == "failed" for item in graded):
        return False
    required = [item for item in dicts if item.get("required") is True]
    if required:
        if any(item.get("status") == "failed" and not is_ungraded_verifier_result(item) for item in required):
            return False
        if all(item.get("status") == "passed" and not is_ungraded_verifier_result(item) for item in required):
            return True if any(not _is_non_certifying_verifier_result(item) for item in required) else None
        return None
    # Only an actual pass from a test verifier is certifying evidence.
    if any(item.get("status") == "passed" and not _is_non_certifying_verifier_result(item) for item in graded):
        return True
    return None


def delivery_summary(ledger: dict) -> dict[str, int | str]:
    return delivery_decision(
        status=ledger.get("status"),
        requested_count=ledger.get("requested_count"),
        completed_count=ledger.get("completed_count"),
        skipped_count=ledger.get("skipped_count"),
        failed_count=ledger.get("failed_count"),
        verified=verification_state(ledger),
    )


def ledger_history_present(ledger_path: str | None) -> bool:
    if not isinstance(ledger_path, str):
        return False
    return Path(ledger_path).with_suffix(".jsonl").exists()


def task_completion_evidence(result: dict, verifier_results: list[dict]) -> dict:
    manifest_path = result.get("manifest_path")
    ledger_path = result.get("ledger_path")
    is_terminal = result.get("agent_mode") in {"terminal", "phased_terminal"}
    if is_terminal:
        assets_complete = result.get("status") == "completed" and (result.get("failed_count") or 0) == 0
    else:
        assets_complete = (
            result.get("status") == "completed"
            and result.get("failed_count") == 0
            and result.get("requested_count")
            == result.get("completed_count", 0) + result.get("skipped_count", 0)
        )
    verifiers_passed = (
        all(verifier.get("status") in {"passed", "skipped"} for verifier in verifier_results)
        and not any(verifier.get("status") == "failed" for verifier in verifier_results)
    ) if verifier_results else True
    if any(verifier.get("required") is True for verifier in verifier_results):
        verifiers_passed = verification_state({"verifier_results": verifier_results}) is True
    return {
        "assets_complete": assets_complete,
        "verifiers_passed": verifiers_passed,
        "ledger_present": isinstance(ledger_path, str) and Path(ledger_path).exists(),
        "ledger_history_present": ledger_history_present(ledger_path),
        "manifest_present": isinstance(manifest_path, str) and Path(manifest_path).exists(),
        "checkpoint_count": result.get("checkpoint_count", len(result.get("assets", [])) if isinstance(result.get("assets"), list) else 0),
    }


def apply_verifier_evidence(
    result: dict, workspace: Path, verifier_results: list, *, required: bool = False,
) -> dict:
    verifier_dicts = [verifier.to_dict() for verifier in verifier_results]
    if required:
        # Automatic checks remain visible, but cannot substitute for selected gates.
        previous = result.get("verifier_results")
        verifier_dicts = [item for item in previous if isinstance(item, dict)] if isinstance(previous, list) else []
        verifier_dicts += [{**verifier.to_dict(), "required": True} for verifier in verifier_results]
    return apply_verifier_evidence_from_dicts(result, workspace, verifier_dicts)


# Verifier outcomes that carry no information about the code under test.
#
# ``sandbox_required`` and friends mean the verifier never started, so the run is
# unverified - not blocked. ``no_unittest_collected`` is the vacuous-pass hole
# ("Ran 0 tests" exits 0): it is also no evidence, but for a different reason.
UNGRADED_VERIFIER_REASONS = frozenset({
    "sandbox_required",
    "interpreter_not_found",
    "image_platform_mismatch",
    "docker_not_found",
    "docker_daemon_unavailable",
    "host_verifier_not_found",
    "no_unittest_collected",
})


def is_ungraded_verifier_result(verifier: dict) -> bool:
    """True when a verifier result says nothing about the code under test.

    Covers both shapes: a *failed* verifier whose reason is environmental, and a
    *skipped* verifier that collected zero tests.
    """
    if verifier.get("reason") not in UNGRADED_VERIFIER_REASONS:
        return False
    return verifier.get("status") in {"failed", "skipped"}


def apply_verifier_evidence_from_dicts(result: dict, workspace: Path, verifier_dicts: list[dict]) -> dict:
    result = public_state_record(result)
    # Only a verifier that actually ran the code can fail it.
    first_failure = next(
        (
            verifier
            for verifier in verifier_dicts
            if verifier.get("status") == "failed" and not is_ungraded_verifier_result(verifier)
        ),
        None,
    )
    verified = verification_state({"verifier_results": verifier_dicts})
    evidence = task_completion_evidence(result, verifier_dicts)
    task_status = task_status_from_verifier_dicts(result, verifier_dicts)
    is_blocked = result.get("delivery_status") == "blocked" or result.get("status") == "halted"
    terminal_code = task_status.get("task_status_code")
    next_code = transition_for_state(int(terminal_code)).target_state if isinstance(terminal_code, int) else None
    enhanced = {
        **result,
        **({"next_status_code": next_code} if next_code is not None and "next_status_code" not in result else {}),
        "verifier_results": verifier_dicts,
        "task_completion_evidence": evidence,
        # Three states, no fourth:
        #   blocked     - a verifier ran and failed, or the run itself stopped
        #   deliverable - a verifier ran and passed, and nothing else failed
        #   unverified  - nothing was actually graded (no verifier, or only
        #                 environmental / zero-test outcomes)
        "delivery_status": (
            "blocked"
            if is_blocked or first_failure is not None or not evidence["assets_complete"]
            else ("deliverable" if verified is True else "unverified")
        ),
        **task_status,
    }
    if is_blocked:
        enhanced = {
            **enhanced,
            "status": "halted",
            "reason": result.get("reason", "verifier_failed"),
            "partial": True,
            **_verifier_halt_fields(str(result.get("reason", "verifier_failed"))),
        }
    elif first_failure is not None:
        enhanced = {
            **enhanced,
            "status": "halted",
            "reason": first_failure["reason"],
            "partial": True,
            **_verifier_halt_fields(str(first_failure["reason"])),
        }
    return public_state_record(write_result_ledger(workspace, enhanced))


def _verifier_halt_fields(reason: str) -> dict[str, Any]:
    return _outcome_fields(classify_outcome("halted", reason))


def _outcome_fields(classified: int) -> dict[str, Any]:
    transition = transition_for_state(classified)
    transition_reason = action_reason(transition.reason_id)
    dispatch = dispatch_decision(transition.action)
    return {
        "status_code": transition.source_state,
        "next_status_code": transition.target_state,
        "transition_action": transition.action,
        "transition_reason": transition_reason,
        "state_profile": execution_profile(transition.source_state),
        "global_status_code": classified,
        "global_transition_action": transition.action,
        "global_transition_reason": transition_reason,
        "dispatch_decision": dispatch,
        "task_status_code": transition.target_state,
        "task_transition_action": transition.action,
        "task_transition_reason": transition_reason,
        "task_dispatch_decision": dispatch,
    }


def repair_outcome(result: dict, repair: dict) -> dict:
    repaired = public_state_record(repair)
    status = "completed" if repaired.get("status") == "completed" else "halted"
    reason = None if status == "completed" else repaired.get("reason") or "repair_incomplete"
    return {
        **public_state_record(result),
        **_outcome_fields(classify_outcome(status, reason)),
        "status": status,
        "reason": reason,
        "partial": status != "completed",
        "delivery_status": "unverified" if status == "completed" else "blocked",
    }


def sync_manifest_final_status(context: Any, result: dict) -> None:
    manifest, _, _ = read_json(context.manifest_path)
    if manifest is None:
        return
    manifest = {
        **manifest,
        "updated_at": utc_now_iso(),
        "status": result.get("status"),
        "partial": result.get("partial"),
        "reason": result.get("reason"),
    }
    if isinstance(result.get("state"), str):
        manifest["current_state"] = result["state"]
    metrics = manifest_size_metrics(manifest)
    validate_manifest_metrics(metrics)
    manifest["manifest_metrics"] = metrics
    with run_evidence_write_lock(context.evidence_root):
        atomic_write_json(context.manifest_path, manifest)


def append_final_trace_status(context: Any, result: dict, verifier_dicts: list[dict]) -> None:
    trace_path_value = result.get("trace_path")
    if not isinstance(trace_path_value, str):
        return
    try:
        trace_path = PathGuard.resolve_contained(context.evidence_root, trace_path_value)
    except PathGuardError:
        return
    if not trace_path.exists():
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        trace_path.touch()
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=str(result.get("trace_id") or context.run_id),
            run_id=context.run_id,
            span_id="run-verifier-final",
            parent_span_id="run",
            event_type="run_completed",
            status=str(result.get("status")),
            payload={
                "reason": result.get("reason"),
                "delivery_status": result.get("delivery_status"),
                "verifier_count": len(verifier_dicts),
            },
        ),
    )


def task_status_from_verifier_dicts(result: dict, verifier_dicts: list[dict]) -> dict:
    status_codes: list[int] = []
    for asset in result.get("assets", []):
        code = asset.get("raw_status_code") if isinstance(asset, dict) else None
        if isinstance(code, int) and not isinstance(code, bool):
            status_codes.append(code)
    for verifier in verifier_dicts:
        v_status = verifier.get("status")
        if v_status == "skipped":
            continue
        status_codes.append(
            classify_outcome(
                "completed" if v_status == "passed" else "halted",
                verifier.get("reason"),
            )
        )
    if not status_codes:
        status_codes.append(63)
    entropy = entropy_regulated_state(status_codes)
    status_code = int(entropy["status_code"])
    transition = transition_for_state(status_code)
    return {
        "task_status_code": status_code,
        "task_transition_action": transition.action,
        "task_transition_reason": action_reason(transition.reason_id),
        "task_dispatch_decision": dispatch_decision(transition.action),
        "task_entropy": entropy["entropy"],
        "task_entropy_decision": entropy["decision"],
        "task_entropy_reason": entropy.get("reason"),
    }


def verifier_dicts(verifier_results: list) -> list[dict]:
    return [verifier.to_dict() if hasattr(verifier, "to_dict") else dict(verifier) for verifier in verifier_results]


def verifier_failure(verifier_results: list[dict]) -> dict | None:
    return next((verifier for verifier in verifier_results if verifier.get("status") == "failed"), None)


def write_result_ledger(workspace: Path, result: dict) -> dict:
    context = create_context(
        workspace_root=workspace,
        http_timeout_seconds=60,
        run_id=result["run_id"],
        resume_from_run_id=result.get("resumed_from"),
        load_resume=False,
    )
    if result.get("evidence_mode") == "wal":
        if result.get("agent_mode") in {"terminal", "phased_terminal"}:
            from onecode.kernel.model_terminal import _finalize_terminal_evidence

            _finalize_terminal_evidence(result, workspace)
        try:
            write_global_wal(context, result)
            result["wal_write_status"] = "ok"
        except OSError as exc:
            result["wal_write_status"] = "failed"
            result["wal_write_error_count"] = result.get("wal_write_error_count", 0) + 1
            result.setdefault("warnings", []).append(f"wal_write_failed: {type(exc).__name__}: {exc}")
        return result
    sync_manifest_final_status(context, result)
    raw_verifier_results = result.get("verifier_results")
    append_final_trace_status(
        context,
        result,
        raw_verifier_results if isinstance(raw_verifier_results, list) else [],
    )
    write_ledger(context, result)
    return result


def refresh_rollback_receipts(workspace: Path, result: dict) -> None:
    """Replace only receipts backed by a successful restore or removal."""
    rollback = result.get("rollback")
    if not isinstance(rollback, dict):
        return
    restored = set(rollback.get("restored_files", []))
    removed = set(rollback.get("removed_files", []))
    assets = list(result.get("assets") or [])
    root = workspace.resolve()

    def identity(path: str) -> Path:
        return (root / path).resolve()

    for path in sorted(restored | removed):
        payload: dict[str, Any] = {"path": path}
        try:
            if path in removed and artifact_path_is_absent(root, path):
                payload["deleted"] = True
            else:
                with PathGuard.open_read_target(root, path) as handle:
                    payload["sha256"] = hashlib.sha256(handle.read()).hexdigest()
        except (OSError, PathGuardError) as exc:
            result.update(status="halted", reason="read_error", delivery_status="blocked", partial=True)
            result.setdefault("warnings", []).append(f"rollback_asset_evidence_failed: {path}: {exc}")
            continue
        target = identity(path)
        matches = [index for index, asset in enumerate(assets)
                   if isinstance(asset.get("payload"), dict) and isinstance(asset["payload"].get("path"), str)
                   and identity(asset["payload"]["path"]) == target]
        index = matches[0] if matches else len(assets)
        receipt = {"index": index + 1, "status": "completed", "intent_type": "write_text",
                   "reason": "rollback_restored" if path in restored else "rollback_removed", "payload": payload}
        if matches:
            assets[index] = receipt
            assets = [asset for position, asset in enumerate(assets) if position not in matches[1:]]
        else:
            assets.append(receipt)
        primary = result.get("payload")
        if isinstance(primary, dict) and isinstance(primary.get("path"), str) and identity(primary["path"]) == target:
            result["payload"] = dict(payload)
            result.pop("sha256", None)
            if "sha256" in payload:
                result["sha256"] = payload["sha256"]
        for key in ("modified_files", "written", "command_modified_files"):
            if isinstance(result.get(key), list):
                result[key] = [value for value in result[key] if identity(value) != target]
    result["assets"] = assets
    if "balance_mutation_summary" in result:
        result["balance_mutation_summary"] = mutation_summary_from_assets(assets)
    if assets:
        result["final_artifact_receipts"] = True
    if rollback.get("rolled_back") is not True:
        result.update(status="halted", delivery_status="blocked", partial=True)
    result["task_completion_evidence"] = task_completion_evidence(result, result.get("verifier_results") or [])


def align_counts_with_manifest(workspace: Path, result: dict) -> dict:
    manifest_path = result.get("manifest_path")
    if not isinstance(manifest_path, str) or not Path(manifest_path).exists():
        return result
    manifest, _, _ = read_json(Path(manifest_path))
    checkpoints = manifest.get("checkpoints") if isinstance(manifest, dict) else None
    if not isinstance(checkpoints, list):
        return result
    completed_count = sum(1 for checkpoint in checkpoints if checkpoint.get("status") == "completed")
    skipped_count = sum(1 for checkpoint in checkpoints if checkpoint.get("status") == "skipped")
    failed_count = sum(1 for checkpoint in checkpoints if checkpoint.get("status") in {"denied", "halted"})
    if result.get("intent_type") == "execution_plan":
        return {
            **result,
            "checkpoint_count": len(checkpoints),
            "checkpoint_completed_count": completed_count,
            "checkpoint_skipped_count": skipped_count,
            "checkpoint_failed_count": failed_count,
        }
    return {
        **result,
        "requested_count": len(checkpoints),
        "completed_count": completed_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
    }


def apply_task_resume_evidence(result: dict, workspace: Path, resume_summary: Any | None) -> dict:
    if resume_summary is None:
        return result
    enhanced = {**result, **resume_summary.to_dict()}
    write_result_ledger(workspace, enhanced)
    return enhanced


def halted_task_resume_result(
    workspace: Path,
    run_id: str | None,
    resume_from_run_id: str,
    resume_summary: Any,
) -> dict:
    from onecode.kernel.runner import halted_result

    first_halt = next(
        (decision for decision in resume_summary.decisions if decision.kind == "halt"),
        None,
    )
    context = create_context(
        workspace_root=workspace,
        run_id=run_id,
        resume_from_run_id=resume_from_run_id,
        load_resume=False,
        new_run=True,
    )
    result = halted_result(
        context,
        reason=first_halt.reason if first_halt is not None else "task_resume_halt",
        payload={},
        checkpoint_intent_type="task_resume",
        write_checkpoint_evidence=True,
        resume_evidence=resume_summary.to_dict(),
    )
    return public_state_record(result)


def checkpoint_asset_path(payload: dict | None, workspace_root: Path) -> str | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("path"), str):
        return None
    path = Path(payload["path"])
    if not path.is_absolute():
        return payload["path"]
    try:
        return str(path.resolve().relative_to(workspace_root))
    except ValueError:
        return None


def checkpoint_assets(checkpoints: list[dict], workspace_root: Path) -> list[dict]:
    assets = []
    for checkpoint in checkpoints:
        checkpoint_payload = checkpoint.get("_verified_payload")
        payload = checkpoint_payload.get("payload") if isinstance(checkpoint_payload, dict) else None
        assets.append(
            {
                "turn_index": checkpoint.get("turn_index"),
                "status": checkpoint.get("status"),
                "reason": checkpoint.get("reason"),
                "intent_type": checkpoint.get("intent_type"),
                "decision": checkpoint.get("decision"),
                "path": checkpoint_asset_path(payload, workspace_root),
                "status_code": public_state_record(checkpoint).get("status_code"),
            }
        )
    return assets


TASK_INSPECT_FIELDS = [
    "dispatch_decision",
    "state_profile",
    "model_usage",
    "model_budget",
    "verifier_results",
    "verifier_integrity_error",
    "task_status_code",
    "task_transition_action",
    "task_transition_reason",
    "task_dispatch_decision",
    "task_entropy",
    "task_entropy_decision",
    "task_entropy_reason",
    "task_completion_evidence",
    "task_resume_decisions",
    "task_resume_status_code",
    "task_resume_transition_action",
    "task_resume_transition_reason",
    "task_resume_dispatch_decision",
    "repair_attempt_count",
    "repaired",
    "initial_verifier_results",
    "repair_verifier_results",
    "repair_results",
    "repair_rejected_reason",
    "repair_prompt_evidence",
]


def _inspection_view(summary: dict) -> dict:
    return public_state_record(summary) | {"inspection_schema_version": 2}


def optional_task_inspect_fields(ledger: dict) -> dict:
    return {field: ledger[field] for field in TASK_INSPECT_FIELDS if field in ledger}


def compact_skill_selection_inspect_fields(
    ledger: dict,
    manifest: dict,
    ledger_path: Path,
    manifest_path: Path,
) -> tuple[dict[str, Any], Path | None, str | None]:
    source_path = ledger_path
    try:
        validated_ledger = validate_skill_selection(ledger.get("skill_selection"))
        source_path = manifest_path
        validated_manifest = validate_skill_selection(manifest.get("skill_selection"))
        for checkpoint in manifest["checkpoints"]:
            source_path = manifest_path
            indexed = validate_skill_selection(checkpoint.get("skill_selection"))
            source_path = manifest_path.parent / checkpoint["path"]
            stored = validate_skill_selection(checkpoint["_verified_payload"].get("skill_selection"))
            if indexed != stored:
                return {}, manifest_path, "skill_selection_mismatch"
    except ValueError:
        return {}, source_path, "invalid_skill_selection_evidence"

    if validated_ledger is not None and validated_manifest is not None:
        if validated_ledger.get("selection_sha256") != validated_manifest.get("selection_sha256"):
            return {}, ledger_path, "skill_selection_mismatch"
    selection = validated_ledger or validated_manifest
    if selection is None:
        return {}, None, None
    return {
        "skill_context_status": selection.get("status"),
        "ssr": selection.get("selection_reason"),
        "ssc": selection.get("selected_count"),
        "ssh": selection.get("selection_sha256"),
    }, None, None


def trace_repair_decision(evidence_metrics: dict[str, Any]) -> dict[str, Any]:
    trace_metrics = evidence_metrics.get("trace") if isinstance(evidence_metrics, dict) else None
    if not isinstance(trace_metrics, dict):
        return {}
    if int(trace_metrics.get("aggregate_gap_count") or 0) <= 0:
        return {}
    return {
        "delivery_status": "blocked",
        "next_action": "repair",
        "repair_required": True,
        "repair_reason": "trace_aggregate_gap",
    }


def read_global_wal_segment(path: Path) -> tuple[list[dict] | None, str | None]:
    try:
        return read_validated_global_wal_segment(path), None
    except UnicodeDecodeError:
        return None, "invalid_global_wal_encoding"
    except OSError:
        return None, "global_wal_unreadable"
    except ValueError as exc:
        return None, str(exc)


def read_global_wal_entries(workspace: Path) -> tuple[list[dict] | None, str | None, str | None]:
    entries: list[dict] = []
    previous_segment_tail: str | None = None
    for wal_path in global_wal_paths(workspace):
        segment_entries, corrupt_reason = read_global_wal_segment(wal_path)
        if corrupt_reason is not None or segment_entries is None:
            return None, str(wal_path), corrupt_reason
        if not segment_entries:
            continue
        first = segment_entries[0]
        if previous_segment_tail is not None:
            expected_prev = first.get("prev_seg")
            if not isinstance(expected_prev, str) or expected_prev != previous_segment_tail:
                return None, str(wal_path), "global_wal_segment_chain_mismatch"
        elif "prev_seg" in first:
            return None, str(wal_path), "global_wal_segment_chain_mismatch"
        previous_segment_tail = segment_entries[-1]["hash"]
        entries.extend(segment_entries)
    return entries, None, None


def artifact_path_is_absent(workspace_root: Path, relative_path: str) -> bool:
    """An absence receipt never accepts symlink components, including dangling links."""
    relative = Path(relative_path)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        return False
    current = workspace_root.resolve()
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return False
        if not current.exists():
            return True
    return False


def _items_match_workspace(workspace_root: Path, items: Any, mismatch_reason: str) -> str | None:
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("p"), str):
            return mismatch_reason
        if "d" in item:
            if item.get("d") is not True or "s" in item or not artifact_path_is_absent(workspace_root, item["p"]):
                return mismatch_reason
            continue
        if not isinstance(item.get("s"), str):
            return mismatch_reason
        try:
            target = PathGuard.resolve_contained(workspace_root, item["p"])
        except PathGuardError:
            return mismatch_reason
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != item["s"]:
            return mismatch_reason
    return None


def ledger_matches_workspace(workspace: Path) -> str | None:
    entries, _, corrupt_reason = read_global_wal_entries(workspace)
    if corrupt_reason is not None or entries is None:
        return corrupt_reason
    target_entry = next(
        (
            entry
            for entry in reversed(entries)
            if isinstance(entry.get("th"), list) or isinstance(entry.get("as"), list)
            or (isinstance(entry.get("rb"), dict) and entry["rb"].get("rolled_back") is not True)
            or isinstance(entry.get("vi"), str)
            or isinstance(entry.get("wr"), dict)
        ),
        None,
    )
    if target_entry is None:
        return None
    if isinstance(target_entry.get("wr"), dict):
        from onecode.kernel.workspace_recovery import recovered_workspace_matches

        return None if recovered_workspace_matches(workspace, target_entry) else "asset_hash_mismatch"
    if isinstance(target_entry.get("vi"), str):
        return "read_error" if target_entry["vi"] == "read_error" else "asset_hash_mismatch"
    resolved_root = workspace.resolve()
    test_check = _items_match_workspace(resolved_root, target_entry.get("th"), "preset_test_hash_mismatch")
    if test_check is not None:
        return test_check
    asset_check = _items_match_workspace(resolved_root, target_entry.get("as"), "asset_hash_mismatch")
    if asset_check is not None:
        return asset_check
    rollback = target_entry.get("rb")
    if isinstance(rollback, dict) and rollback.get("rolled_back") is not True:
        # Failed restore leaves final artifact integrity unresolved, even when
        # known paths happen to retain their previous bytes.
        return "asset_hash_mismatch"
    return None


def read_global_wal_run_entry(workspace: Path, run_id: str) -> tuple[dict | None, str | None, str | None]:
    entries, corrupt_path, corrupt_reason = read_global_wal_entries(workspace)
    if corrupt_path is not None or entries is None:
        return None, corrupt_path, corrupt_reason
    matched = None
    for value in entries:
        if value.get("rid") == run_id:
            matched = value
    return matched, None, None


def _terminal_wal_fields(entry: dict) -> dict[str, Any]:
    """Validate terminal delivery semantics instead of trusting a delivery label."""
    if "te" not in entry:
        return {}
    evidence = entry["te"]
    if (not isinstance(evidence, dict)
            or set(evidence) != {"agent_mode", "verifier_passed", "sandbox_denied", "delivery_status",
                                 "next_action", "completion_state_code"}
            or evidence.get("agent_mode") not in ("terminal", "phased_terminal")
            or type(evidence.get("verifier_passed")) is not bool
            or type(evidence.get("sandbox_denied")) is not bool
            or type(evidence.get("completion_state_code")) is not int
            or any(type(entry.get(key)) is not int or entry[key] < 0 for key in ("rc", "cc", "sc", "fc"))
            or type(entry.get("pc")) is not bool or entry.get("st") not in ("completed", "halted")):
        raise ValueError("invalid_terminal_wal_evidence")
    completed = entry["st"] == "completed"
    verified = evidence["verifier_passed"]
    resolved = entry["cc"] + entry["sc"] + entry["fc"]
    if (entry["pc"] == completed or resolved > entry["rc"]
            or (completed and (entry["fc"] != 0 or resolved != entry["rc"]))
            or (not completed and entry["fc"] == 0)):
        raise ValueError("invalid_terminal_wal_counts")
    if "vr" in entry:
        results = entry["vr"]
        if not isinstance(results, list) or any(not isinstance(item, dict) for item in results):
            raise ValueError("invalid_terminal_wal_verification")
        raw_passed = verification_state({"verifier_results": results}) is True
        # A halted goal may retain a real passing target alongside an unresolved
        # operation. Raw verifier success cannot promote that goal to accepted.
        halted_target_pass = (not completed and not verified and raw_passed and all(
            isinstance(item.get('id'), str) and bool(item['id'])
            and item.get('status') in {'passed', 'skipped'}
            and (item.get('status') != 'passed' or type(item.get('exit_code')) is int and item['exit_code'] == 0)
            for item in results))
        if results and verified != raw_passed and not halted_target_pass:
            raise ValueError("terminal_wal_verification_mismatch")
    delivery = "deliverable" if completed and verified else "unverified" if completed else "blocked"
    next_action = {"deliverable": "idle", "unverified": "verify", "blocked": "resume"}[delivery]
    expected_code = 63 if completed and verified else 64 if completed else 40
    if (evidence.get("delivery_status") != delivery or evidence.get("next_action") != next_action
            or evidence["completion_state_code"] != expected_code):
        raise ValueError("terminal_wal_delivery_mismatch")
    fields = {**evidence, "resolved_count": resolved, "remaining_count": entry["rc"] - resolved}
    if "rb" in entry:
        rollback = entry["rb"]
        if (not isinstance(rollback, dict) or type(rollback.get("rolled_back")) is not bool
                or any(not isinstance(rollback.get(key), list)
                       or any(not isinstance(value, str) for value in rollback[key])
                       for key in ("restored_files", "removed_files", "errors"))):
            raise ValueError("invalid_terminal_wal_rollback")
        fields["rollback"] = rollback
    return fields


def inspect_global_wal_run(workspace: Path, run_id: str) -> tuple[int, dict] | None:
    entry, corrupt_path, corrupt_reason = read_global_wal_run_entry(workspace, run_id)
    wal_path = workspace.resolve() / ".onecode" / "global-ledger.jsonl"
    if corrupt_path is not None:
        return 1, {
            "run_id": run_id,
            "status": "corrupt",
            "corrupt_path": corrupt_path,
            "corrupt_reason": corrupt_reason,
            "wal_path": str(wal_path),
        }
    if entry is None or entry.get("em") != "wal":
        return None
    entry_wal_path = entry.get("_wal_path") if isinstance(entry.get("_wal_path"), str) else str(wal_path)
    try:
        terminal_fields = _terminal_wal_fields(entry)
    except ValueError as exc:
        return 1, {"run_id": run_id, "status": "corrupt", "corrupt_path": entry_wal_path,
                   "corrupt_reason": str(exc), "wal_path": entry_wal_path}
    ledger = {
        "status": entry.get("st"),
        "requested_count": entry.get("rc"),
        "completed_count": entry.get("cc"),
        "skipped_count": entry.get("sc"),
        "failed_count": entry.get("fc"),
        "verifier_results": entry.get("vr", []),
    }
    summary = {
        "run_id": run_id,
        "status": entry.get("st"),
        "partial": entry.get("pc"),
        "reason": entry.get("rs"),
        "evidence_mode": "wal",
        **({"rule_schema": entry["rsv"]} if isinstance(entry.get("rsv"), str) else {}),
        **({"verifier_integrity_error": entry["vi"]} if isinstance(entry.get("vi"), str) else {}),
        **({"model_usage": entry["mu"]} if isinstance(entry.get("mu"), dict) else {}),
        **({"model_budget": entry["mb"]} if isinstance(entry.get("mb"), dict) else {}),
        **({'resumed_from': entry['rf']} if isinstance(entry.get('rf'), str) else {}),
        **({'resume_mode': entry['rm']} if isinstance(entry.get('rm'), str) else {}),
        **({"workspace_recovery": entry["wr"]} if isinstance(entry.get("wr"), dict) else {}),
        "requested_count": entry.get("rc"),
        "completed_count": entry.get("cc"),
        "skipped_count": entry.get("sc"),
        "failed_count": entry.get("fc"),
        "checkpoint_count": None,
        "status_code": entry.get("isc"),
        "transition_action": entry.get("ita"),
        "profile_sha256": entry.get("ph"),
        "profile_registry_ref": entry.get("pr"),
        "ssh": entry.get("ssh"),
        "ssr": entry.get("ssr"),
        "ssc": entry.get("ssc"),
        "balance_mutation_summary": decode_balance_mutation_tuple(entry.get("bm")),
        "manifest_path": entry.get("mp"),
        "ledger_path": entry.get("lp"),
        "wal_path": entry_wal_path,
        "evidence_metrics": {"global_wal": global_wal_evidence_metrics(workspace)},
        "verifier_results": entry.get("vr", []),
        "assets": [{"path": item.get("p"), "sha256": item.get("s"), "intent_type": item.get("i"),
                    **({"deleted": True} if item.get("d") is True else {}),
                    "index": item.get("t"), "status": "completed"}
                   for item in entry.get("as", []) if isinstance(item, dict)],
    } | delivery_summary(ledger) | terminal_fields
    return 0, _inspection_view(summary)


def global_wal_run_summaries(workspace: Path) -> tuple[list[dict] | None, dict | None]:
    entries, corrupt_path, corrupt_reason = read_global_wal_entries(workspace)
    wal_path = workspace.resolve() / ".onecode" / "global-ledger.jsonl"
    if corrupt_path is not None or entries is None:
        return None, {
            "run_id": None,
            "status": "corrupt",
            "corrupt_path": corrupt_path,
            "corrupt_reason": corrupt_reason,
            "wal_path": str(wal_path),
        }
    latest_by_run_id = {}
    for entry in entries:
        run_id = entry.get("rid")
        if isinstance(run_id, str) and entry.get("em") == "wal":
            latest_by_run_id[run_id] = entry
    summaries = []
    for run_id in sorted(latest_by_run_id):
        inspected = inspect_global_wal_run(workspace, run_id)
        if inspected is not None:
            _, summary = inspected
            summaries.append(summary)
    return summaries, None


def corrupt_inspection_payload(
    run_id: str,
    corrupt_path: str | None,
    corrupt_reason: str | None,
    manifest_path: Path,
    ledger_path: Path,
) -> dict:
    return {
        "run_id": run_id,
        "status": "corrupt",
        "corrupt_path": corrupt_path,
        "corrupt_reason": corrupt_reason,
        "manifest_path": str(manifest_path),
        "ledger_path": str(ledger_path),
    }


def validate_run_documents(
    run_id: str,
    manifest: dict,
    ledger: dict,
    manifest_path: Path,
    ledger_path: Path,
) -> tuple[list[dict] | None, dict[str, Any], dict | None]:
    corrupt_path, corrupt_reason = validate_status_document(manifest, manifest_path)
    if corrupt_path is None:
        corrupt_path, corrupt_reason = validate_status_document(ledger, ledger_path)
    if corrupt_path is not None:
        return None, {}, corrupt_inspection_payload(run_id, corrupt_path, corrupt_reason, manifest_path, ledger_path)
    if manifest["status"] != ledger["status"]:
        return None, {}, corrupt_inspection_payload(
            run_id,
            str(ledger_path),
            "status_mismatch",
            manifest_path,
            ledger_path,
        )
    checkpoint_count_fields = (
        "checkpoint_count", "checkpoint_completed_count", "checkpoint_skipped_count", "checkpoint_failed_count",
    )
    explicit_checkpoint_counts = any(field in ledger for field in checkpoint_count_fields)
    classic_checkpoint_counts = ledger.get("checkpoint_count_mode") == "classic"
    if "checkpoint_count_mode" in ledger and (
        not classic_checkpoint_counts or not explicit_checkpoint_counts
    ):
        return None, {}, corrupt_inspection_payload(
            run_id, str(ledger_path), "invalid_checkpoint_count_mode", manifest_path, ledger_path,
        )
    plan_step_counts = (ledger.get("intent_type") == "execution_plan" and explicit_checkpoint_counts
                        and not classic_checkpoint_counts)
    # Older plan ledgers already contain execution_step_results. Only the new
    # checkpoint counters identify the separate step/checkpoint count format.
    if explicit_checkpoint_counts and any(
        type(ledger.get(field)) is not int or ledger[field] < 0
        for field in (*LEDGER_COUNT_FIELDS, *checkpoint_count_fields)
    ):
        return None, {}, corrupt_inspection_payload(
            run_id, str(ledger_path), "invalid_count", manifest_path, ledger_path,
        )
    corrupt_path, corrupt_reason = validate_ledger_counts(ledger, ledger_path)
    if corrupt_path is not None:
        return None, {}, corrupt_inspection_payload(run_id, corrupt_path, corrupt_reason, manifest_path, ledger_path)
    corrupt_path, corrupt_reason = validate_balance_mutation_evidence(ledger, ledger_path)
    if corrupt_path is not None:
        return None, {}, corrupt_inspection_payload(run_id, corrupt_path, corrupt_reason, manifest_path, ledger_path)
    checkpoints, corrupt_path, corrupt_reason = validate_manifest_checkpoint_evidence(manifest, manifest_path)
    if corrupt_path is not None or checkpoints is None:
        return None, {}, corrupt_inspection_payload(run_id, corrupt_path, corrupt_reason, manifest_path, ledger_path)
    latest_checkpoint_summary = checkpoints[-1].get("balance_mutation_summary") if checkpoints else None
    if manifest.get("balance_mutation_summary") != latest_checkpoint_summary:
        return None, {}, corrupt_inspection_payload(
            run_id,
            str(manifest_path),
            "balance_mutation_summary_mismatch",
            manifest_path,
            ledger_path,
        )
    if all(field in ledger for field in LEDGER_COUNT_FIELDS):
        resolved_count = ledger["completed_count"] + ledger["skipped_count"] + ledger["failed_count"]
        if plan_step_counts:
            outcomes = ledger.get("execution_step_results")
            plan = ledger.get("execution_plan")
            steps = plan.get("steps") if isinstance(plan, dict) else None
            if (
                not isinstance(outcomes, list) or not isinstance(steps, list)
                or any(not isinstance(item, dict) for item in outcomes + steps)
                or len(outcomes) != len(steps)
                or any(not isinstance(item.get("step_id"), str) for item in outcomes)
                or any(not isinstance(item.get("id"), str) for item in steps)
                or len({item["step_id"] for item in outcomes}) != len(outcomes)
                or {item.get("step_id") for item in outcomes} != {item.get("id") for item in steps}
                or any(not isinstance(item.get("status"), str)
                       or item["status"] not in {"completed", "failed", "skipped"} for item in outcomes)
                or ledger["requested_count"] != len(steps)
                or any(ledger[f"{status}_count"] != sum(item["status"] == status for item in outcomes)
                       for status in ("completed", "failed", "skipped"))
            ):
                return None, {}, corrupt_inspection_payload(
                    run_id, str(ledger_path), "execution_step_count_mismatch", manifest_path, ledger_path,
                )
        if explicit_checkpoint_counts:
            expected = {
                "checkpoint_count": len(checkpoints),
                "checkpoint_completed_count": sum(item["status"] == "completed" for item in checkpoints),
                "checkpoint_skipped_count": sum(item["status"] == "skipped" for item in checkpoints),
                "checkpoint_failed_count": sum(item["status"] in {"denied", "halted"} for item in checkpoints),
            }
            if any(type(ledger.get(key)) is not int or ledger[key] != value for key, value in expected.items()):
                return None, {}, corrupt_inspection_payload(
                    run_id, str(ledger_path), "checkpoint_count_mismatch", manifest_path, ledger_path,
                )
        elif resolved_count != len(checkpoints):
            return None, {}, corrupt_inspection_payload(
                run_id,
                str(manifest_path),
                "checkpoint_count_mismatch",
                manifest_path,
                ledger_path,
            )
    skill_selection_fields, skill_path, skill_selection_error = compact_skill_selection_inspect_fields(
        ledger, manifest, ledger_path, manifest_path,
    )
    if skill_selection_error is not None:
        return None, {}, corrupt_inspection_payload(
            run_id,
            str(skill_path),
            skill_selection_error,
            manifest_path,
            ledger_path,
        )
    return checkpoints, skill_selection_fields, None


def trace_metrics_for_ledger(
    run_id: str,
    ledger: dict,
    evidence_metrics: dict[str, Any],
    manifest_path: Path,
    ledger_path: Path,
) -> tuple[dict[str, Any], dict | None]:
    trace_value = ledger.get("trace_path")
    if not isinstance(trace_value, str):
        return evidence_metrics, None
    try:
        trace_path = PathGuard.resolve_contained(manifest_path.parent, trace_value)
    except PathGuardError:
        return evidence_metrics, corrupt_inspection_payload(
            run_id,
            trace_value,
            "path_outside_evidence",
            manifest_path,
            ledger_path,
        )
    corrupt_path, corrupt_reason = validate_trace_completion(ledger, trace_path)
    if corrupt_path is not None:
        return evidence_metrics, corrupt_inspection_payload(
            run_id,
            corrupt_path,
            corrupt_reason,
            manifest_path,
            ledger_path,
        )
    return {**evidence_metrics, "trace": trace_evidence_metrics(trace_path)}, None


def workspace_root_from_manifest(manifest: dict, workspace: Path) -> Path:
    if isinstance(manifest.get("workspace_root"), str):
        return Path(manifest["workspace_root"]).resolve()
    return workspace.resolve()


def run_inspection_summary(
    run_id: str,
    workspace: Path,
    manifest: dict,
    ledger: dict,
    checkpoints: list[dict],
    skill_selection_fields: dict[str, Any],
    manifest_path: Path,
    ledger_path: Path,
    evidence_metrics: dict[str, Any],
) -> dict:
    workspace_root = workspace_root_from_manifest(manifest, workspace)
    ledger = public_state_record(ledger)
    manifest = public_state_record(manifest)
    base_summary = {
        "run_id": run_id,
        "status": ledger.get("status", manifest.get("status")),
        "partial": ledger.get("partial", manifest.get("partial")),
        "reason": ledger.get("reason", manifest.get("reason")),
        "resumed_from": ledger.get("resumed_from", manifest.get("resumed_from")),
        "plan_path": ledger.get("plan_path"),
        "plan_sha256": ledger.get("plan_sha256"),
        "plan_asset_count": ledger.get("plan_asset_count"),
        "requested_count": ledger.get("requested_count"),
        "completed_count": ledger.get("completed_count"),
        "skipped_count": ledger.get("skipped_count"),
        "failed_count": ledger.get("failed_count"),
        "checkpoint_count": len(checkpoints),
        "status_code": ledger.get("status_code", manifest.get("status_code")),
        "next_status_code": ledger.get("next_status_code", manifest.get("next_status_code")),
        "transition_action": ledger.get(
            "transition_action", manifest.get("transition_action")
        ),
        "transition_reason": ledger.get(
            "transition_reason", manifest.get("transition_reason")
        ),
        "balance_mutation_summary": ledger.get(
            "balance_mutation_summary", manifest.get("balance_mutation_summary")
        ),
        "assets": checkpoint_assets(checkpoints, workspace_root),
        "manifest_path": str(manifest_path),
        "ledger_path": str(ledger_path),
        "evidence_metrics": evidence_metrics,
    } | skill_selection_fields | delivery_summary(ledger) | optional_task_inspect_fields(ledger)
    return _inspection_view(base_summary | trace_repair_decision(evidence_metrics))


def verifier_results_from_wal(evidence_root: Path, run_id: str) -> list[dict]:
    """Read the verifier verdicts recorded for a run from the global WAL.

    Returns an empty list when the run has no verifier evidence, which callers
    must treat as "no verification ran" rather than "verification passed".
    Only HMAC- and chain-validated WAL entries are trusted.
    """
    try:
        from onecode.kernel.wal import read_validated_global_wal_entries
    except ImportError:  # pragma: no cover - defensive
        return []
    # evidence_root is <workspace>/.onecode/runs/<run_id>
    workspace = evidence_root.parents[2]
    try:
        entries = read_validated_global_wal_entries(workspace)
    except (OSError, ValueError):
        return []
    for entry in reversed(entries):
        if not isinstance(entry, dict) or entry.get("rid") != run_id:
            continue
        verdicts = entry.get("vr")
        if isinstance(verdicts, list):
            return [item for item in verdicts if isinstance(item, dict)]
        return []
    return []


def inspect_run(workspace: Path, run_id: str) -> tuple[int, dict]:
    try:
        run_id = validate_run_id(run_id)
    except ValueError:
        return 1, {
            "run_id": run_id,
            "status": "invalid",
            "reason": "invalid_run_id",
        }
    evidence_root = workspace.resolve() / ".onecode" / "runs" / run_id
    manifest_path = evidence_root / "manifest.json"
    ledger_path = evidence_root / "ledger.json"
    manifest, corrupt_manifest_path, corrupt_manifest_reason = read_json(manifest_path)
    ledger, corrupt_ledger_path, corrupt_ledger_reason = read_json(ledger_path)
    corrupt_path = corrupt_manifest_path or corrupt_ledger_path
    corrupt_reason = corrupt_manifest_reason or corrupt_ledger_reason
    if corrupt_path is not None:
        return 1, corrupt_inspection_payload(run_id, corrupt_path, corrupt_reason, manifest_path, ledger_path)
    wal_result = inspect_global_wal_run(workspace, run_id)
    if wal_result is not None:
        return wal_result
    if manifest is None or ledger is None:
        if manifest is not None or ledger is not None:
            missing_path = manifest_path if manifest is None else ledger_path
            reason = "missing_manifest" if manifest is None else "missing_ledger"
            return 1, corrupt_inspection_payload(run_id, str(missing_path), reason, manifest_path, ledger_path)
        return 1, {
            "run_id": run_id,
            "status": "missing",
            "manifest_path": str(manifest_path),
            "ledger_path": str(ledger_path),
        }
    checkpoints, skill_selection_fields, corrupt_payload = validate_run_documents(
        run_id,
        manifest,
        ledger,
        manifest_path,
        ledger_path,
    )
    if corrupt_payload is not None or checkpoints is None:
        return 1, corrupt_payload or corrupt_inspection_payload(
            run_id,
            str(manifest_path),
            "invalid_run_documents",
            manifest_path,
            ledger_path,
        )
    evidence_metrics = ledger.get("evidence_metrics", {})
    if not isinstance(evidence_metrics, dict):
        evidence_metrics = {}
    # Verification evidence lives only in the WAL projection of the ledger.
    # Hydrate it into the in-memory view so the delivery decision in inspection
    # can see whether a gate actually ran, without changing the ledger schema.
    if not isinstance(ledger.get("verifier_results"), list):
        ledger = {**ledger, "verifier_results": verifier_results_from_wal(manifest_path.parent, run_id)}
    evidence_metrics, corrupt_payload = trace_metrics_for_ledger(
        run_id,
        ledger,
        evidence_metrics,
        manifest_path,
        ledger_path,
    )
    if corrupt_payload is not None:
        return 1, corrupt_payload
    corrupt_path, corrupt_reason = validate_evidence_chain(evidence_root / "evidence-chain.jsonl")
    if corrupt_path is not None:
        return 1, corrupt_inspection_payload(run_id, corrupt_path, corrupt_reason, manifest_path, ledger_path)
    return 0, run_inspection_summary(
        run_id,
        workspace,
        manifest,
        ledger,
        checkpoints,
        skill_selection_fields,
        manifest_path,
        ledger_path,
        evidence_metrics,
    )


def list_runs(workspace: Path) -> dict:
    resolved_workspace = workspace.resolve()
    runs_root = resolved_workspace / ".onecode" / "runs"
    runs = []
    seen_run_ids = set()
    if runs_root.exists():
        for run_dir in sorted(path for path in runs_root.iterdir() if path.is_dir()):
            _, summary = inspect_run(resolved_workspace, run_dir.name)
            runs.append(summary)
            if isinstance(summary.get("run_id"), str):
                seen_run_ids.add(summary["run_id"])
    wal_summaries, corrupt_summary = global_wal_run_summaries(resolved_workspace)
    if corrupt_summary is not None:
        runs.append(corrupt_summary)
    else:
        for summary in wal_summaries or []:
            run_id = summary.get("run_id")
            if isinstance(run_id, str) and run_id not in seen_run_ids:
                runs.append(summary)
    runs.sort(key=lambda run: str(run.get("run_id") or ""))
    return {"workspace": str(workspace), "runs": runs}

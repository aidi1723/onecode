import json
import os
import re
from pathlib import Path
from typing import Any

from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.evidence_io import (
    append_json_line,
    atomic_write_bytes,
    atomic_write_json,
    canonical_json_line,
    ensure_private_file,  # noqa: F401
    file_lock,
    read_jsonl_lines,
    run_evidence_lock,  # noqa: F401
    run_evidence_write_lock,
    sha256_file,  # noqa: F401
    sha256_text,
    utc_now_iso,
)

from onecode.kernel.context import OneCodeContext
from onecode.kernel.core_state_policy import StateGateCode as StateGateCode
from onecode.kernel.evidence_policy import classify_event
from onecode.kernel.rule_schema import ACTIVE_RULE_SCHEMA, normalize_rule_schema
from onecode.kernel.skill_state_record import (
    skill_selection_sha256 as skill_selection_sha256,
    validate_skill_selection as validate_skill_selection,
)
from onecode.kernel.state_records import public_state_record
from onecode.kernel.state_evidence import changed_bits, changed_bands
from onecode.kernel.wal import decode_balance_mutation_tuple, global_wal_paths, wal_entry_hash



def last_global_wal_hash(path: Path) -> str | None:
    if not path.exists():
        return None
    last_hash = None
    for line in read_jsonl_lines(path):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError("invalid_global_wal_json") from exc
        if isinstance(value, dict) and isinstance(value.get("hash"), str):
            last_hash = value["hash"]
    return last_hash


def wal_rotate_limit_bytes() -> int | None:
    raw_value = os.environ.get("ONECODE_WAL_ROTATE_BYTES")
    if raw_value is None or raw_value.strip() == "":
        return None
    try:
        parsed = int(raw_value)
    except ValueError:
        raise ValueError("ONECODE_WAL_ROTATE_BYTES must be a positive integer") from None
    if parsed <= 0:
        raise ValueError("ONECODE_WAL_ROTATE_BYTES must be a positive integer")
    return parsed


def rotated_global_wal_path(wal_path: Path, index: int) -> Path:
    return wal_path.with_name(f"{wal_path.stem}.{index}{wal_path.suffix}")


def rotate_global_wal_if_needed(wal_path: Path) -> None:
    rotate_limit = wal_rotate_limit_bytes()
    if rotate_limit is None or not wal_path.exists() or wal_path.stat().st_size < rotate_limit:
        return
    index = 1
    while rotated_global_wal_path(wal_path, index).exists():
        index += 1
    wal_path.replace(rotated_global_wal_path(wal_path, index))


STATIC_PROFILE_KEYS = {
    "rule_schema",
    "status_code",
    "binary",
    "math",
    "dimension",
    "position",
    "correspondence",
    "perspective",
    "mutation",
    "nuclear",
    "lines",
    "runtime_policy",
    "execution_bandwidth",
    "transition",
    "dispatch_decision",
    "rule_layers",
}


def static_profile_projection(profile: dict[str, Any]) -> dict[str, Any]:
    projection = {key: profile[key] for key in sorted(STATIC_PROFILE_KEYS) if key in profile}
    position = projection.get("position")
    if isinstance(position, dict):
        projection["position"] = {
            "proper_line_count": position.get("proper_line_count"),
            "central_proper_lines": position.get("central_proper_lines"),
            "middle_alignment": position.get("middle_alignment"),
        }
    correspondence = projection.get("correspondence")
    if isinstance(correspondence, dict):
        response_pairs = correspondence.get("response_pairs")
        adjacent_pairs = correspondence.get("adjacent_pairs")
        third_fourth_boundary = correspondence.get("third_fourth_boundary")
        projection["correspondence"] = {
            "responsive_pair_count": correspondence.get("responsive_pair_count"),
            "response_pattern": [pair.get("responsive") for pair in response_pairs if isinstance(pair, dict)]
            if isinstance(response_pairs, list)
            else [],
            "adjacent_pattern": [pair.get("responsive") for pair in adjacent_pairs if isinstance(pair, dict)]
            if isinstance(adjacent_pairs, list)
            else [],
            "third_fourth_responsive": third_fourth_boundary.get("responsive")
            if isinstance(third_fourth_boundary, dict)
            else None,
        }
    perspective = projection.get("perspective")
    if isinstance(perspective, dict):
        projection["perspective"] = {
            "opposite_status_code": perspective.get("opposite_status_code"),
            "inverse_status_code": perspective.get("inverse_status_code"),
        }
    return projection


def profile_sha256(profile: dict[str, Any]) -> str:
    return sha256_text(canonical_json_line(static_profile_projection(profile)))


def profile_registry_ref(profile_hash: str) -> str:
    return f".onecode/profile-registry/{profile_hash}.json"


def workspace_relative_path(workspace_root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(workspace_root.resolve()).as_posix()
    except ValueError:
        return str(path)


def ensure_profile_registry_entry(workspace_root: Path, profile: dict[str, Any] | None) -> str | None:
    if profile is None:
        return None
    digest = profile_sha256(profile)
    path = workspace_root / profile_registry_ref(digest)
    registry_root = path.parent
    with file_lock(registry_root / ".registry.lock"):
        if not path.exists():
            static_profile = static_profile_projection(profile)
            atomic_write_json(path, static_profile)
            atomic_write_json(path.with_suffix(".json.bak"), static_profile)
        elif not path.with_suffix(".json.bak").exists():
            atomic_write_json(path.with_suffix(".json.bak"), json.loads(path.read_text(encoding="utf-8")))
    return profile_registry_ref(digest)


def compact_state_profile(
    profile: dict[str, Any] | None,
    *,
    registry_ref: str | None = None,
) -> dict[str, Any] | None:
    if profile is None:
        return None
    digest = profile_sha256(profile)
    if profile.get("profile_format") == "execution_v2":
        return {
            **profile,
            "profile_sha256": digest,
            "profile_registry_ref": registry_ref or profile_registry_ref(digest),
        }
    transition = profile.get("transition")
    if not isinstance(transition, dict):
        transition = {}
    runtime_policy = profile.get("runtime_policy")
    if not isinstance(runtime_policy, dict):
        runtime_policy = {}
    return {
        "profile_format": "compact_v1",
        "rule_schema": normalize_rule_schema(profile.get("rule_schema")),
        "profile_sha256": digest,
        "profile_registry_ref": registry_ref or profile_registry_ref(digest),
        "status_code": profile.get("status_code"),
        "binary": profile.get("binary"),
        "dispatch_decision": profile.get("dispatch_decision"),
        "transition": {
            "status_code": transition.get("status_code"),
            "action": transition.get("action"),
            "reason": transition.get("reason"),
        },
        "runtime_policy": {
            "action": runtime_policy.get("action"),
            "reason": runtime_policy.get("reason"),
        },
    }


def compact_completed_evidence_profile(
    status: str,
    partial: bool,
    reason: str | None,
    profile: dict[str, Any] | None,
    registry_ref: str | None = None,
) -> dict[str, Any] | None:
    if status == "completed" and not partial and reason is None:
        return compact_state_profile(profile, registry_ref=registry_ref)
    return profile


def compact_completed_ledger_result(
    result: dict[str, Any],
    *,
    registry_ref: str | None = None,
) -> dict[str, Any]:
    if result.get("status") != "completed" or result.get("partial") is True or result.get("reason") is not None:
        return result
    compacted = dict(result)
    if isinstance(compacted.get("state_profile"), dict):
        compacted["state_profile"] = compact_state_profile(compacted["state_profile"], registry_ref=registry_ref)
    assets = compacted.get("assets")
    if isinstance(assets, list):
        compacted_assets = []
        for asset in assets:
            if not isinstance(asset, dict):
                compacted_assets.append(asset)
                continue
            compacted_asset = dict(asset)
            if isinstance(compacted_asset.get("state_profile"), dict):
                compacted_asset["state_profile"] = compact_state_profile(
                    compacted_asset["state_profile"],
                    registry_ref=registry_ref,
                )
            compacted_assets.append(compacted_asset)
        compacted["assets"] = compacted_assets
    return compacted


def global_wal_entry(context: OneCodeContext, result: dict[str, Any]) -> dict[str, Any]:
    profile = result.get("state_profile")
    compact_profile = profile if isinstance(profile, dict) else {}
    profile_hash = compact_profile.get("profile_sha256")
    profile_ref = compact_profile.get("profile_registry_ref")
    evidence_mode = result.get("evidence_mode", "full")
    event_family = str(result.get("event_type") or result.get("intent_type") or "task_finalization")
    classification = classify_event(event_family)
    entry = {
        "v": 1,
        "ts": utc_now_iso(),
        "em": evidence_mode,
        "rt": str(classification.risk_tier),
        "cm": str(classification.capture_mode),
        "cr": classification.reason,
        "rid": result.get("run_id"),
        "st": result.get("status"),
        "pc": bool(result.get("partial")),
        "rs": result.get("reason"),
        "it": result.get("intent_type"),
        "rc": result.get("requested_count"),
        "cc": result.get("completed_count"),
        "sc": result.get("skipped_count"),
        "fc": result.get("failed_count"),
        "isc": result.get("status_code"),
        "rsv": normalize_rule_schema(result.get("rule_schema", ACTIVE_RULE_SCHEMA)),
        "ita": result.get("transition_action"),
        "ph": profile_hash,
        "pr": profile_ref,
        "lp": None if evidence_mode == "wal" else workspace_relative_path(context.workspace_root, context.evidence_root / "ledger.json"),
        "mp": None if evidence_mode == "wal" else workspace_relative_path(context.workspace_root, context.manifest_path),
    }
    skill_selection = validate_skill_selection(result.get("skill_selection"))
    if isinstance(skill_selection, dict):
        selection_hash = skill_selection.get("selection_sha256")
        selection_reason = skill_selection.get("selection_reason")
        selected_count = skill_selection.get("selected_count")
        if isinstance(selected_count, int) and selected_count > 0 and isinstance(selection_hash, str):
            entry["ssh"] = selection_hash
        if isinstance(selected_count, int) and selected_count > 0 and isinstance(selection_reason, str):
            entry["ssr"] = selection_reason
        if isinstance(selected_count, int) and selected_count > 0:
            entry["ssc"] = selected_count
    wal_tests = global_wal_preset_test_entries(result)
    if wal_tests:
        entry["th"] = wal_tests
    verifier_results = result.get("verifier_results")
    if isinstance(result.get("workspace_recovery"), dict):
        entry["wr"] = dict(result["workspace_recovery"])
    if isinstance(result.get("model_usage"), dict):
        entry["mu"] = dict(result["model_usage"])
    if isinstance(result.get("model_budget"), dict):
        entry["mb"] = dict(result["model_budget"])
    if isinstance(result.get('resumed_from'), str):
        entry['rf'] = result['resumed_from']
    if isinstance(result.get('resume_mode'), str):
        entry['rm'] = result['resume_mode']
    terminal_evidence = result.get("terminal_evidence")
    if result.get("agent_mode") in {"terminal", "phased_terminal"} and isinstance(terminal_evidence, dict):
        # Preserve the revision-bound terminal verdict separately from generic
        # command completion; readers validate its types and cross-field rules.
        entry["te"] = dict(terminal_evidence)
    rollback = result.get("rollback")
    if isinstance(rollback, dict):
        entry["rb"] = dict(rollback)
    if isinstance(result.get("verifier_integrity_error"), str):
        entry["vi"] = result["verifier_integrity_error"]
    if isinstance(verifier_results, list) and verifier_results:
        # Verifier verdicts are the only evidence that can certify delivery, so
        # they must survive the ledger compaction that drops verbose fields.
        entry["vr"] = [
            {
                "id": item.get("id"),
                "status": item.get("status"),
                "reason": item.get("reason"),
                "failure_kind": item.get("failure_kind"),
                "exit_code": item.get("exit_code"),
                **({"required": True} if item.get("required") is True else {}),
            }
            for item in verifier_results
            if isinstance(item, dict)
        ]
    final_receipts = result.get("final_artifact_receipts") is True
    if evidence_mode == "wal" or wal_tests or result.get("delivery_status") == "deliverable" or final_receipts:
        wal_assets = global_wal_asset_entries(result)
        if wal_assets or final_receipts:
            entry["as"] = wal_assets
    mutation_summary = result.get("balance_mutation_summary")
    if isinstance(mutation_summary, dict):
        entry["bm"] = [
            mutation_summary.get("changed_asset_count"),
            mutation_summary.get("total_changed_line_count"),
            mutation_summary.get("latest_before_status_code"),
            mutation_summary.get("latest_after_status_code"),
        ]
        decode_balance_mutation_tuple(entry["bm"])
    return entry


def global_wal_preset_test_entries(result: dict[str, Any]) -> list[dict[str, str]]:
    from onecode.kernel.preset_tests import _POLYGLOT_TEST_SUFFIXES
    from onecode.kernel.symbol_locator import is_any_test_path

    hashes = result.get("preset_test_hashes")
    if not isinstance(hashes, dict):
        return []
    normalized: list[tuple[str, str]] = []
    for raw_path, digest in hashes.items():
        if not isinstance(raw_path, str) or not isinstance(digest, str):
            continue
        posix_path = strip_relative_prefix(raw_path.replace("\\", "/"))
        if not posix_path or posix_path.startswith(("/", ".")) or ".." in posix_path.split("/"):
            continue
        folded = posix_path.casefold()
        if not folded.endswith(_POLYGLOT_TEST_SUFFIXES):
            continue
        under_test_root = posix_path.startswith(("tests/", "test/", "__tests__/")) and is_any_test_path(posix_path)
        if not (under_test_root or folded.endswith("_test.go")):
            continue
        normalized.append((posix_path, digest))
    return [{"p": path, "s": digest} for path, digest in sorted(normalized)]


def global_wal_asset_entries(result: dict[str, Any]) -> list[dict[str, Any]]:
    assets = result.get("assets")
    if not isinstance(assets, list):
        return []
    entries = []
    for asset in assets:
        if not isinstance(asset, dict) or not (
            asset.get("status") == "completed"
            or (asset.get("status") == "skipped" and asset.get("reason") == "resumed_asset_ready")
        ):
            continue
        intent_type = asset.get("intent_type")
        if intent_type not in {"write_text", "patch_text"}:
            continue
        payload = asset.get("payload")
        if not isinstance(payload, dict):
            continue
        path = payload.get("path")
        sha256 = payload.get("sha256")
        if isinstance(path, str) and payload.get("deleted") is True:
            entries.append({"p": path, "d": True})
            continue
        if not isinstance(path, str) or not isinstance(sha256, str):
            continue
        entry = {
            "p": path,
            "s": sha256,
            "i": intent_type,
            "t": asset.get("index"),
        }
        if intent_type == "patch_text":
            for source_key, target_key in (
                ("pre_sha256", "pre"),
                ("post_sha256", "post"),
                ("search_block_sha256", "search"),
                ("replace_block_sha256", "replace"),
            ):
                value = payload.get(source_key)
                if isinstance(value, str):
                    entry[target_key] = value
        entries.append(entry)
    return entries


def append_global_wal_entry(context: OneCodeContext, result: dict[str, Any], *, fsync: bool = True,
                            expected_wal_head: str | None = None) -> str:
    wal_path = context.workspace_root / ".onecode" / "global-ledger.jsonl"
    with file_lock(wal_path.with_suffix(".lock")):
        if expected_wal_head is not None:
            from onecode.kernel.wal import read_validated_global_wal_entries

            entries = read_validated_global_wal_entries(context.workspace_root)
            if not entries or entries[-1]['hash'] != expected_wal_head:
                raise ValueError('recovery WAL head changed before adoption')
        pre_rotate_tail = last_global_wal_hash(wal_path)
        rotate_global_wal_if_needed(wal_path)
        entry = global_wal_entry(context, result)
        current_prev = last_global_wal_hash(wal_path)
        entry["prev"] = current_prev
        if current_prev is None:
            prev_seg_tail = pre_rotate_tail
            if prev_seg_tail is None:
                for rotated in reversed(global_wal_paths(context.workspace_root)[:-1]):
                    candidate_tail = last_global_wal_hash(rotated)
                    if candidate_tail is not None:
                        prev_seg_tail = candidate_tail
                        break
            if prev_seg_tail is not None:
                entry["prev_seg"] = prev_seg_tail
        entry["hash"] = wal_entry_hash(entry)
        return append_json_line(wal_path, entry, fsync=fsync)


def write_global_wal(context: OneCodeContext, result: dict[str, Any], *, fsync: bool = True,
                     expected_wal_head: str | None = None) -> Path:
    result = public_state_record(result)
    registry_ref = None
    if result.get("status") == "completed" and result.get("partial") is not True and result.get("reason") is None:
        profile = result.get("state_profile")
        registry_ref = ensure_profile_registry_entry(context.workspace_root, profile if isinstance(profile, dict) else None)
    evidence_result = compact_completed_ledger_result(result, registry_ref=registry_ref)
    append_global_wal_entry(context, evidence_result, fsync=fsync, expected_wal_head=expected_wal_head)
    return context.workspace_root / ".onecode" / "global-ledger.jsonl"


def evidence_chain_hash(record: dict[str, Any]) -> str:
    return sha256_text(canonical_json_line({key: value for key, value in record.items() if key != "chain_hash"}))


def read_last_evidence_chain_record(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    last_line = ""
    for line in read_jsonl_lines(path):
        if line.strip():
            last_line = line
    if not last_line:
        return None
    value = json.loads(last_line)
    if not isinstance(value, dict):
        raise ValueError("invalid evidence chain record")
    return value


def append_evidence_chain_record(
    evidence_root: Path,
    *,
    artifact_type: str,
    artifact_path: Path,
    artifact_sha256: str,
    artifact_line_number: int | None = None,
) -> dict[str, Any]:
    chain_path = evidence_root / "evidence-chain.jsonl"
    previous_record = read_last_evidence_chain_record(chain_path)
    previous_hash = previous_record.get("chain_hash") if previous_record else "0" * 64
    previous_sequence = previous_record.get("sequence") if previous_record else 0
    sequence = previous_sequence + 1 if isinstance(previous_sequence, int) else 1
    try:
        stored_artifact_path = artifact_path.resolve().relative_to(evidence_root.resolve()).as_posix()
    except ValueError:
        stored_artifact_path = str(artifact_path)
    record = {
        "sequence": sequence,
        "artifact_type": artifact_type,
        "artifact_path": stored_artifact_path,
        "artifact_sha256": artifact_sha256,
        "previous_chain_hash": previous_hash,
        "created_at": utc_now_iso(),
    }
    if artifact_line_number is not None:
        record["artifact_line_number"] = artifact_line_number
    record["chain_hash"] = evidence_chain_hash(record)
    append_json_line(chain_path, record)
    return record


def read_manifest(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def ready_assets_summary(context: OneCodeContext) -> dict[str, dict[str, Any]]:
    if context.resume_state is None:
        return {}
    return {
        path: {
            "sha256": asset.sha256,
            "source_run_id": asset.source_run_id,
            "source_turn_index": asset.source_turn_index,
        }
        for path, asset in sorted(context.resume_state.ready_assets.items())
    }


def resume_audit_events_summary(context: OneCodeContext) -> list[dict[str, Any]]:
    if context.resume_state is None:
        return []
    return list(context.resume_state.audit_events)


DOMAIN_PROJECTION_REQUIRED_KEYS = {
    "schema_id",
    "entity_id_hash",
    "from_state",
    "to_state",
    "decision_id",
    "decision_hash",
    "evidence_refs",
}

DOMAIN_PROJECTION_FORBIDDEN_KEYS = {
    "branches",
    "business_rules",
    "compensation_rules",
    "graph",
    "rules",
    "state_machine",
    "states",
    "transition_matrix",
    "transitions",
    "workflow",
}

DOMAIN_PROJECTION_MAX_TOTAL_BYTES = 2048
DOMAIN_PROJECTION_MAX_STRING_BYTES = 192
DOMAIN_PROJECTION_MAX_EVIDENCE_REFS = 16
DOMAIN_PROJECTION_MAX_EVIDENCE_REF_BYTES = 160
DOMAIN_PROJECTION_ALLOWED_REF_PREFIXES = ("trace:", "wal:", "ledger:", "checkpoint:", "artifact:")
DOMAIN_PROJECTION_SAFE_TEXT = re.compile(r"^[A-Za-z0-9._:/=-]+$")
MANIFEST_MAX_TOTAL_BYTES = 250_000
MANIFEST_MAX_SECTION_BYTES = 200_000


def validate_domain_projection(domain_projection: dict[str, Any] | None) -> dict[str, Any] | None:
    if domain_projection is None:
        return None
    if not isinstance(domain_projection, dict):
        raise ValueError("domain_projection_must_be_object")
    forbidden = sorted(set(domain_projection) & DOMAIN_PROJECTION_FORBIDDEN_KEYS)
    if forbidden:
        raise ValueError(f"domain_projection_forbidden_field:{forbidden[0]}")
    unknown = sorted(set(domain_projection) - DOMAIN_PROJECTION_REQUIRED_KEYS)
    if unknown:
        raise ValueError(f"domain_projection_unknown_field:{unknown[0]}")
    missing = sorted(DOMAIN_PROJECTION_REQUIRED_KEYS - set(domain_projection))
    if missing:
        raise ValueError(f"domain_projection_missing_field:{missing[0]}")
    if json_size_bytes(domain_projection) > DOMAIN_PROJECTION_MAX_TOTAL_BYTES:
        raise ValueError("domain_projection_too_large")
    for key in (
        "schema_id",
        "entity_id_hash",
        "from_state",
        "to_state",
        "decision_id",
        "decision_hash",
    ):
        if not isinstance(domain_projection.get(key), str) or not domain_projection[key].strip():
            raise ValueError(f"domain_projection_invalid_field:{key}")
        if len(domain_projection[key].encode("utf-8")) > DOMAIN_PROJECTION_MAX_STRING_BYTES:
            raise ValueError(f"domain_projection_field_too_large:{key}")
        if not DOMAIN_PROJECTION_SAFE_TEXT.fullmatch(domain_projection[key]):
            raise ValueError(f"domain_projection_invalid_charset:{key}")
    evidence_refs = domain_projection.get("evidence_refs")
    if not isinstance(evidence_refs, list) or not all(isinstance(ref, str) and ref.strip() for ref in evidence_refs):
        raise ValueError("domain_projection_invalid_field:evidence_refs")
    if len(evidence_refs) > DOMAIN_PROJECTION_MAX_EVIDENCE_REFS:
        raise ValueError("domain_projection_too_many_evidence_refs")
    for ref in evidence_refs:
        if len(ref.encode("utf-8")) > DOMAIN_PROJECTION_MAX_EVIDENCE_REF_BYTES:
            raise ValueError("domain_projection_evidence_ref_too_large")
        if not ref.startswith(DOMAIN_PROJECTION_ALLOWED_REF_PREFIXES):
            raise ValueError("domain_projection_invalid_evidence_ref")
    return dict(domain_projection)


def json_size_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def manifest_size_metrics(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest_without_metrics = {key: value for key, value in manifest.items() if key != "manifest_metrics"}
    section_sizes = {key: json_size_bytes(value) for key, value in sorted(manifest_without_metrics.items())}
    largest_field_bytes = max(section_sizes.values(), default=0)
    referenced_bytes = 0
    for checkpoint in manifest_without_metrics.get("checkpoints", []):
        if isinstance(checkpoint, dict):
            for key in ("path", "sha256"):
                value = checkpoint.get(key)
                if isinstance(value, str):
                    referenced_bytes += len(value.encode("utf-8"))
    domain_projection = manifest_without_metrics.get("domain_projection")
    if isinstance(domain_projection, dict):
        for ref in domain_projection.get("evidence_refs", []):
            if isinstance(ref, str):
                referenced_bytes += len(ref.encode("utf-8"))
    embedded_bytes = json_size_bytes(manifest_without_metrics)
    ratio = embedded_bytes / referenced_bytes if referenced_bytes else None
    return {
        "total_bytes": embedded_bytes,
        "section_sizes": section_sizes,
        "largest_field_bytes": largest_field_bytes,
        "domain_projection_count": 1 if isinstance(domain_projection, dict) else 0,
        "referenced_artifact_bytes": referenced_bytes,
        "embedded_payload_bytes": embedded_bytes,
        "embedded_to_referenced_bytes_ratio": ratio,
    }


def validate_manifest_metrics(metrics: dict[str, Any]) -> None:
    total_bytes = metrics.get("total_bytes")
    if isinstance(total_bytes, int) and total_bytes > MANIFEST_MAX_TOTAL_BYTES:
        raise ValueError("manifest_metrics_total_bytes_exceeded")
    section_sizes = metrics.get("section_sizes")
    if isinstance(section_sizes, dict):
        for key, value in section_sizes.items():
            if isinstance(value, int) and value > MANIFEST_MAX_SECTION_BYTES:
                raise ValueError(f"manifest_metrics_section_bytes_exceeded:{key}")



CHECKPOINT_TELEMETRY_KEYS = (
    "changed_bits",
    "changed_bands",
    "pattern_state",
    "pattern_name",
)


def compact_checkpoint_telemetry(telemetry: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(telemetry, dict):
        return {}
    return {k: telemetry[k] for k in CHECKPOINT_TELEMETRY_KEYS if k in telemetry}


def _build_telemetry(context: Any, existing_checkpoints: list[dict], turn_number: int, status_code: int | None) -> dict[str, Any]:
    del turn_number
    base_status = None
    if existing_checkpoints:
        try:
            last_path = context.evidence_root / existing_checkpoints[-1]["path"]
            if last_path.is_file():
                last_checkpoint = json.loads(last_path.read_text(encoding="utf-8"))
                if isinstance(last_checkpoint, dict):
                    base_status = public_state_record(last_checkpoint).get("status_code")
        except (OSError, json.JSONDecodeError, UnicodeError, TypeError, KeyError, AttributeError):
            pass

    if status_code is not None:
        before_status = base_status if isinstance(base_status, int) else None
        changed = changed_bits(before_status, status_code)
        return {"changed_bits": changed, "changed_bands": changed_bands(changed)}
    return {}

def _patch_hashes(payload: dict[str, Any]) -> dict[str, str]:
    keys = ("pre_sha256", "post_sha256", "search_block_sha256", "replace_block_sha256")
    return {key: payload[key] for key in keys if isinstance(payload.get(key), str)}


def write_checkpoint(
    context: OneCodeContext,
    payload: dict[str, Any],
    next_state: StateGateCode,
    status: str,
    partial: bool,
    reason: str | None,
    intent_type: str | None = None,
    decision: str | None = None,
    status_code: int | None = None,
    next_status_code: int | None = None,
    transition_action: str | None = None,
    transition_reason: str | None = None,
    state_profile: dict[str, Any] | None = None,
    duration_ms: int = 0,
    run_control: dict[str, Any] | None = None,
    rule_schema: str = ACTIVE_RULE_SCHEMA,
    domain_projection: dict[str, Any] | None = None,
    skill_selection: dict[str, Any] | None = None,
    balance_mutation_summary: dict[str, Any] | None = None,
) -> Path:
    with run_evidence_write_lock(context.evidence_root):
        existing_manifest = read_manifest(context.manifest_path)
        existing_checkpoints = []
        if existing_manifest is not None:
            raw_checkpoints = existing_manifest.get("checkpoints", [])
            if isinstance(raw_checkpoints, list):
                existing_checkpoints = [
                    {
                        **{k: v for k, v in c.items() if k not in {"ready_assets", "resume_audit_events"}},
                        **({"telemetry": compact_checkpoint_telemetry(c.get("telemetry"))} if "telemetry" in c else {}),
                    }
                    if isinstance(c, dict)
                    else c
                    for c in raw_checkpoints
                ]
        evidence_domain_projection = validate_domain_projection(
            domain_projection
            if domain_projection is not None
            else existing_manifest.get("domain_projection") if existing_manifest else None
        )
        evidence_skill_selection = validate_skill_selection(skill_selection)

        turn_number = len(existing_checkpoints) + 1
        checkpoint_path = context.evidence_root / "checkpoints" / f"{turn_number:04d}.json"
        resumed_from = context.resume_from_run_id
        ready_assets = ready_assets_summary(context)
        resume_audit_events = resume_audit_events_summary(context)
        registry_ref = None
        if status == "completed" and not partial and reason is None:
            registry_ref = ensure_profile_registry_entry(context.workspace_root, state_profile)
        evidence_profile = compact_completed_evidence_profile(status, partial, reason, state_profile, registry_ref)
        evidence_rule_schema = normalize_rule_schema(rule_schema)
        telemetry = _build_telemetry(context, existing_checkpoints, turn_number, status_code)

        checkpoint = {
            "run_id": context.run_id,
            "rule_schema": evidence_rule_schema,
            "turn_index": turn_number,
            "previous_state": str(context.state),
            "next_state": str(next_state),
            "status": status,
            "partial": partial,
            "reason": reason,
            "telemetry": telemetry,
            "intent_type": intent_type,
            "decision": decision,
            "status_code": status_code,
            "next_status_code": next_status_code,
            "transition_action": transition_action,
            "transition_reason": transition_reason,
            "state_profile": evidence_profile,

            "duration_ms": duration_ms,
            "run_control": run_control,
            "balance_mutation_summary": balance_mutation_summary,
            "resumed_from": resumed_from,
            "ready_assets": ready_assets,
            "resume_audit_events": resume_audit_events,
            "created_at": utc_now_iso(),
            "payload": payload,
        }
        if evidence_skill_selection is not None:
            checkpoint["skill_selection"] = evidence_skill_selection
        checkpoint_doc = public_state_record(checkpoint)
        encoded_checkpoint = (json.dumps(checkpoint_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        checkpoint_hash = sha256_text(encoded_checkpoint.decode("utf-8"))
        try:
            checkpoint_rel_path = checkpoint_path.resolve().relative_to(context.evidence_root.resolve()).as_posix()
        except ValueError:
            checkpoint_rel_path = str(checkpoint_path)
        checkpoint_record = {
            "path": checkpoint_rel_path,
            "rule_schema": evidence_rule_schema,
            "sha256": checkpoint_hash,
            "turn_index": turn_number,
            "status": status,
            "partial": partial,
            "reason": reason,
            "telemetry": compact_checkpoint_telemetry(telemetry),
            "intent_type": intent_type,
            "decision": decision,
            "status_code": status_code,
            "next_status_code": next_status_code,
            "transition_action": transition_action,
            "transition_reason": transition_reason,
            "state_profile": evidence_profile,
            "duration_ms": duration_ms,
            "run_control": run_control,
            "balance_mutation_summary": balance_mutation_summary,
            "resumed_from": resumed_from,
        }
        if evidence_skill_selection is not None:
            checkpoint_record["skill_selection"] = evidence_skill_selection
        if intent_type == "patch_text":
            patch_evidence = _patch_hashes(payload)
            if patch_evidence:
                checkpoint_record["patch_evidence"] = patch_evidence
        manifest = {
            "manifest_schema_version": 1,
            "rule_schema": evidence_rule_schema,
            "run_id": context.run_id,
            "created_at": existing_manifest.get("created_at") if existing_manifest else utc_now_iso(),
            "updated_at": utc_now_iso(),
            "workspace_root": str(context.workspace_root),
            "current_state": str(next_state),
            "status": status,
            "partial": partial,
            "reason": reason,
            "telemetry": telemetry,
            "status_code": status_code,
            "next_status_code": next_status_code,
            "transition_action": transition_action,
            "transition_reason": transition_reason,
            "state_profile": evidence_profile,
            "balance_mutation_summary": balance_mutation_summary,
            **(run_control or {}),
            "resumed_from": resumed_from,
            "ready_assets": ready_assets,
            "resume_audit_events": resume_audit_events,
            "checkpoints": existing_checkpoints + [public_state_record(checkpoint_record)],
        }
        if evidence_skill_selection is not None:
            manifest["skill_selection"] = evidence_skill_selection
        if evidence_domain_projection is not None:
            manifest["domain_projection"] = evidence_domain_projection
        manifest = public_state_record(manifest)
        manifest_metrics = manifest_size_metrics(manifest)
        validate_manifest_metrics(manifest_metrics)
        manifest["manifest_metrics"] = manifest_metrics
        atomic_write_bytes(checkpoint_path, encoded_checkpoint)
        atomic_write_json(context.manifest_path, manifest)
        force_sync = (
            (isinstance(run_control, dict) and run_control.get("force_wal_checkpoint_sync"))
            or (isinstance(payload, dict) and payload.get("force_wal_checkpoint_sync"))
        )
        if force_sync and hasattr(os, "sync"):
            os.sync()
        return checkpoint_path


def write_ledger(context: OneCodeContext, result: dict[str, Any]) -> Path:
    ledger_path = context.evidence_root / "ledger.json"
    ledger_history_path = context.evidence_root / "ledger.jsonl"
    evidence_result = dict(public_state_record(result))
    evidence_result["rule_schema"] = normalize_rule_schema(result.get("rule_schema", ACTIVE_RULE_SCHEMA))
    evidence_skill_selection = validate_skill_selection(result.get("skill_selection"))
    if evidence_skill_selection is not None:
        evidence_result["skill_selection"] = evidence_skill_selection
    elif "skill_selection" in evidence_result:
        del evidence_result["skill_selection"]
    registry_ref = None
    if evidence_result.get("status") == "completed" and evidence_result.get("partial") is not True and evidence_result.get("reason") is None:
        profile = evidence_result.get("state_profile")
        registry_ref = ensure_profile_registry_entry(context.workspace_root, profile if isinstance(profile, dict) else None)
    evidence_result = compact_completed_ledger_result(evidence_result, registry_ref=registry_ref)
    ledger_record = public_state_record(evidence_result)
    ev_root = context.evidence_root.resolve()
    for path_key in ("trace_path", "manifest_path", "ledger_path"):
        raw_path = ledger_record.get(path_key)
        if isinstance(raw_path, str) and raw_path:
            try:
                ledger_record[path_key] = Path(raw_path).resolve().relative_to(ev_root).as_posix()
            except ValueError:
                pass
    with run_evidence_write_lock(context.evidence_root):
        atomic_write_json(ledger_path, ledger_record)
        ledger_line = append_json_line(ledger_history_path, ledger_record)
        line_count = sum(
            1
            for line in read_jsonl_lines(ledger_history_path)
            if line.strip()
        )
        append_evidence_chain_record(
            context.evidence_root,
            artifact_type="ledger",
            artifact_path=ledger_history_path,
            artifact_sha256=sha256_text(ledger_line),
            artifact_line_number=line_count,
        )
        append_global_wal_entry(context, evidence_result)
        force_sync = (
            evidence_result.get("force_wal_checkpoint_sync")
            or (isinstance(evidence_result.get("run_control"), dict) and evidence_result["run_control"].get("force_wal_checkpoint_sync"))
        )
        if force_sync and hasattr(os, "sync"):
            os.sync()
    return ledger_path

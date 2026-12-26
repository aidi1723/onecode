import json
import string
from pathlib import Path

from onecode.kernel.checkpoint import evidence_chain_hash, sha256_file, sha256_text
from onecode.kernel.evidence_io import read_jsonl_lines


VALID_RUN_STATUSES = {"completed", "skipped", "denied", "halted"}
LEDGER_COUNT_FIELDS = ("requested_count", "completed_count", "skipped_count", "failed_count")
SHA256_HEX_LENGTH = 64
HEX_DIGITS = set(string.hexdigits)


def read_json(path: Path) -> tuple[dict | None, str | None, str | None]:
    if not path.exists():
        return None, None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None, str(path), "invalid_json"
    except UnicodeDecodeError:
        return None, str(path), "invalid_encoding"
    except OSError:
        return None, str(path), "evidence_unreadable"
    if not isinstance(data, dict):
        return None, str(path), "non_object_json"
    return data, None, None


def validate_status_document(data: dict, path: Path) -> tuple[str | None, str | None]:
    if "status" not in data:
        return str(path), "missing_status"
    if not isinstance(data["status"], str) or not data["status"]:
        return str(path), "invalid_status"
    if data["status"] not in VALID_RUN_STATUSES:
        return str(path), "invalid_status"
    return None, None


def validate_ledger_counts(ledger: dict, path: Path) -> tuple[str | None, str | None]:
    for field in LEDGER_COUNT_FIELDS:
        if field in ledger and (isinstance(ledger[field], bool) or not isinstance(ledger[field], int) or ledger[field] < 0):
            return str(path), "invalid_count"
    if all(field in ledger for field in LEDGER_COUNT_FIELDS):
        resolved_count = ledger["completed_count"] + ledger["skipped_count"] + ledger["failed_count"]
        if resolved_count > ledger["requested_count"]:
            return str(path), "count_mismatch"
    return None, None


def mutation_summary_from_assets(assets: list[dict]) -> dict:
    mutation_records = [asset.get("balance_mutation") for asset in assets if isinstance(asset, dict)]
    mutation_records = [mutation for mutation in mutation_records if isinstance(mutation, dict)]
    changed_records = [mutation for mutation in mutation_records if mutation["mutation"]["change_count"] > 0]  # type: ignore
    changed_bands = sorted(
        {
            band
            for mutation in changed_records
            for band in mutation["mutation"]["changed_bands"]  # type: ignore
        },
        key=("low", "mid", "high").index,
    )
    latest = mutation_records[-1]["mutation"] if mutation_records else {}  # type: ignore
    return {
        "asset_count": len(assets),
        "changed_asset_count": len(changed_records),
        "total_changed_line_count": sum(mutation["mutation"]["change_count"] for mutation in changed_records),  # type: ignore
        "changed_bands": changed_bands,
        "latest_before_status_code": latest.get("before"),
        "latest_after_status_code": latest.get("after"),
    }


def validate_balance_mutation_evidence(data: dict, path: Path) -> tuple[str | None, str | None]:
    from onecode.kernel.state_evidence import mutation_evidence

    assets = data.get("assets")
    summary = data.get("balance_mutation_summary")
    if assets is None and summary is None:
        return None, None
    if not isinstance(assets, list):
        return str(path), "invalid_balance_mutation_evidence"
    for asset in assets:
        if not isinstance(asset, dict):
            return str(path), "invalid_balance_mutation_evidence"
        mutation = asset.get("balance_mutation")
        if mutation is None:
            continue
        before = asset.get("raw_status_code")
        after = asset.get("balanced_status_code")
        if isinstance(before, bool) or not isinstance(before, int):
            return str(path), "invalid_balance_mutation_evidence"
        if isinstance(after, bool) or not isinstance(after, int):
            return str(path), "invalid_balance_mutation_evidence"
        if not isinstance(mutation, dict):
            return str(path), "invalid_balance_mutation_evidence"
        if type(mutation.get("evidence_version")) is not int or mutation["evidence_version"] != 2:
            return str(path), "invalid_balance_mutation_evidence"
        if mutation != mutation_evidence(before, after):
            return str(path), "invalid_balance_mutation_evidence"
    if summary is not None:
        try:
            expected_summary = mutation_summary_from_assets(assets)
        except (KeyError, TypeError, ValueError):
            return str(path), "invalid_balance_mutation_evidence"
        if summary != expected_summary:
            return str(path), "balance_mutation_summary_mismatch"
    return None, None


def validate_checkpoint_evidence(checkpoints: list[dict], path: Path) -> tuple[str | None, str | None]:
    for checkpoint in checkpoints:
        if not isinstance(checkpoint.get("path"), str) or not checkpoint["path"]:
            return str(path), "invalid_checkpoint_evidence"
        if not isinstance(checkpoint.get("sha256"), str) or not checkpoint["sha256"]:
            return str(path), "invalid_checkpoint_evidence"
        if len(checkpoint["sha256"]) != SHA256_HEX_LENGTH:
            return str(path), "invalid_checkpoint_evidence"
        if any(character not in HEX_DIGITS for character in checkpoint["sha256"]):
            return str(path), "invalid_checkpoint_evidence"
        from onecode.kernel.path_guard import PathGuard, PathGuardError

        try:
            checkpoint_path = PathGuard.resolve_contained(path.parent, checkpoint["path"])
        except PathGuardError:
            return str(path), "checkpoint_path_outside_evidence_root"
        except (ValueError, OSError):
            return str(path), "invalid_checkpoint_evidence"
        if not checkpoint_path.exists():
            return str(path), "missing_checkpoint_file"
        try:
            checkpoint_hash = sha256_file(checkpoint_path)
        except OSError:
            return str(checkpoint_path), "evidence_unreadable"
        if checkpoint_hash != checkpoint["sha256"]:
            return str(path), "checkpoint_sha_mismatch"
        checkpoint_payload, corrupt_checkpoint_path, corrupt_checkpoint_reason = read_json(checkpoint_path)
        if corrupt_checkpoint_path is not None:
            return corrupt_checkpoint_path, corrupt_checkpoint_reason
        if checkpoint_payload is None:
            return str(checkpoint_path), "missing_checkpoint_file"
        if checkpoint_payload.get("status") != checkpoint.get("status"):
            return str(path), "checkpoint_record_mismatch"
        if checkpoint_payload.get("balance_mutation_summary") != checkpoint.get("balance_mutation_summary"):  # type: ignore
            return str(path), "balance_mutation_summary_mismatch"
        checkpoint["_verified_payload"] = checkpoint_payload

    ledger_path = path.parent / "ledger.json"
    if ledger_path.exists():
        ledger, corrupt_l_path, corrupt_l_reason = read_json(ledger_path)
        if corrupt_l_path is None and isinstance(ledger, dict):
            completed_checkpoints = sum(1 for c in checkpoints if c.get("status") == "completed")
            completed_field = (
                "checkpoint_completed_count"
                if "checkpoint_count" in ledger
                else "completed_count"
            )
            if completed_field in ledger and ledger[completed_field] != completed_checkpoints:
                return str(path), "checkpoint_count_mismatch"
            ledger_assets = {
                a.get("path") for a in ledger.get("assets", [])
                if isinstance(a, dict) and a.get("status") == "completed" and isinstance(a.get("path"), str)
            }
            if ledger_assets:
                ws_root = path.parent.parent.parent.resolve()
                for c in checkpoints:
                    payload = c.get("_verified_payload")
                    if isinstance(payload, dict) and payload.get("status") == "completed":
                        p_data = payload.get("payload")
                        if isinstance(p_data, dict) and "path" in p_data:
                            asset_p = p_data.get("path")
                            if isinstance(asset_p, str):
                                try:
                                    norm_p = Path(asset_p).resolve().relative_to(ws_root).as_posix()
                                except (ValueError, Exception):
                                    norm_p = asset_p
                                if norm_p not in ledger_assets and asset_p not in ledger_assets:
                                    return str(path), "checkpoint_asset_not_in_ledger"
    return None, None


def validate_manifest_checkpoint_evidence(
    manifest: dict, path: Path,
) -> tuple[list[dict] | None, str | None, str | None]:
    """Validate source checkpoint evidence independently of current workspace assets."""
    if "checkpoints" not in manifest:
        return None, str(path), "missing_checkpoints"
    checkpoints = manifest["checkpoints"]
    if not isinstance(checkpoints, list):
        return None, str(path), "invalid_checkpoints"
    if not all(isinstance(checkpoint, dict) for checkpoint in checkpoints):
        return None, str(path), "invalid_checkpoint_entry"
    corrupt_path, corrupt_reason = validate_checkpoint_evidence(checkpoints, path)
    return checkpoints, corrupt_path, corrupt_reason


def validate_trace_completion(ledger: dict, trace_path: Path) -> tuple[str | None, str | None]:
    if not trace_path.exists():
        return str(trace_path), "missing_trace"
    completed_status = None
    try:
        lines = read_jsonl_lines(trace_path)
    except OSError:
        return str(trace_path), "trace_unreadable"
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return str(trace_path), "invalid_trace_json"
        if not isinstance(event, dict):
            return str(trace_path), "invalid_trace_event"
        if event.get("event_type") == "run_completed":
            completed_status = event.get("status")
    if completed_status is None:
        return str(trace_path), "missing_trace_run_completed"
    if completed_status != ledger.get("status"):
        return str(trace_path), "trace_status_mismatch"
    return None, None


def validate_evidence_chain(chain_path: Path) -> tuple[str | None, str | None]:
    if not chain_path.exists():
        if (chain_path.parent / "ledger.json").exists():
            return str(chain_path), "missing_evidence_chain"
        return None, None
    previous_hash = "0" * SHA256_HEX_LENGTH
    expected_sequence = 1
    try:
        lines = read_jsonl_lines(chain_path)
    except OSError:
        return str(chain_path), "evidence_chain_unreadable"
    except UnicodeDecodeError:
        return str(chain_path), "invalid_encoding"
    record_count = 0
    for line in lines:
        if not line.strip():
            continue
        record_count += 1
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return str(chain_path), "invalid_evidence_chain_json"
        if not isinstance(record, dict):
            return str(chain_path), "invalid_evidence_chain_record"
        if record.get("sequence") != expected_sequence:
            return str(chain_path), "evidence_chain_sequence_mismatch"
        if record.get("previous_chain_hash") != previous_hash:
            return str(chain_path), "evidence_chain_previous_hash_mismatch"
        chain_hash = record.get("chain_hash")
        if not isinstance(chain_hash, str) or len(chain_hash) != SHA256_HEX_LENGTH:
            return str(chain_path), "invalid_evidence_chain_hash"
        if chain_hash != evidence_chain_hash(record):
            return str(chain_path), "evidence_chain_hash_mismatch"
        artifact_path_value = record.get("artifact_path")
        artifact_sha256 = record.get("artifact_sha256")
        if not isinstance(artifact_path_value, str) or not isinstance(artifact_sha256, str):
            return str(chain_path), "invalid_evidence_chain_artifact"
        from onecode.kernel.path_guard import PathGuard, PathGuardError

        candidate_artifact = Path(artifact_path_value)
        if candidate_artifact.is_absolute():
            artifact_path = candidate_artifact
        else:
            try:
                artifact_path = PathGuard.resolve_contained(chain_path.parent, artifact_path_value)
            except (PathGuardError, ValueError, OSError):
                return str(chain_path), "invalid_evidence_chain_artifact"
        if not artifact_path.exists():
            return str(chain_path), "missing_evidence_chain_artifact"
        artifact_line_number = record.get("artifact_line_number")
        if isinstance(artifact_line_number, int):
            lines_content = [l + "\n" for l in read_jsonl_lines(artifact_path)]
            index = artifact_line_number - 1
            if index < 0 or index >= len(lines_content):
                return str(chain_path), "missing_evidence_chain_artifact_line"
            artifact_hash = sha256_text(lines_content[index])
        else:
            artifact_hash = sha256_file(artifact_path)
        if artifact_hash != artifact_sha256:
            return str(chain_path), "evidence_chain_artifact_mismatch"
        previous_hash = chain_hash
        expected_sequence += 1
    if record_count == 0:
        return str(chain_path), "empty_evidence_chain"
    return None, None

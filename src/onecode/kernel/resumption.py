import json
import hashlib
from dataclasses import dataclass
from pathlib import Path

from onecode.kernel.execution_state_policy import classify_resume_audit
from onecode.kernel.run_id import validate_run_id
from onecode.kernel.wal import read_validated_global_wal_entries


class ResumeEvidenceError(ValueError):
    """The source run's evidence cannot be trusted for resumption."""

    def __init__(self, source_run_id: str, corrupt_path: str, corrupt_reason: str):
        self.source_run_id = source_run_id
        self.corrupt_path = corrupt_path
        self.corrupt_reason = corrupt_reason
        super().__init__(f"source_evidence_corrupt:{corrupt_reason}:{corrupt_path}")


@dataclass(frozen=True)
class ReadyAsset:
    path: str
    sha256: str
    source_run_id: str
    source_turn_index: int
    intent_type: str = "write_text"
    search_block_sha256: str | None = None
    replace_block_sha256: str | None = None


@dataclass(frozen=True)
class ResumeState:
    source_run_id: str
    ready_assets: dict[str, ReadyAsset]
    audit_events: list[dict]
    terminal_context: dict | None = None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def normalize_asset_path(workspace_root: Path, payload_path: str) -> str | None:
    path = Path(payload_path)
    root = workspace_root.resolve()
    target = path if path.is_absolute() else root / path
    try:
        return str(target.resolve().relative_to(root))
    except ValueError:
        return None


def audit_event(
    path: str | None,
    status: str,
    reason: str | None,
    status_code: int,
    **details: object,
) -> dict:
    return {
        "path": path,
        "status": status,
        "reason": reason,
        "status_code": status_code,
    } | details


def _patch_block_digest(payload: dict, name: str) -> str | None:
    value = payload.get(name)
    recorded = payload.get(name + "_sha256")
    if isinstance(value, str):
        calculated = hashlib.sha256(value.encode("utf-8")).hexdigest()
        return calculated if recorded is None or recorded == calculated else None
    return recorded if isinstance(recorded, str) else None


def _hash_ready_asset(
    asset_path: Path,
    relative_path: str,
    intent_type: str,
) -> tuple[str | None, dict | None]:
    if not asset_path.exists():
        return None, audit_event(
            path=relative_path,
            status="ignored",
            reason="missing_file",
            status_code=classify_resume_audit("ignored", "missing_file"),
        )
    try:
        return sha256_file(asset_path), None
    except OSError:
        return None, audit_event(
            path=relative_path,
            status="ignored",
            reason="asset_unreadable",
            status_code=classify_resume_audit("ignored", "asset_unreadable"),
            intent_type=intent_type,
        )


def checkpoint_to_ready_asset(
    workspace_root: Path,
    source_run_id: str,
    checkpoint: dict,
) -> tuple[ReadyAsset | None, dict | None]:
    if checkpoint.get("status") != "completed" and not (
        checkpoint.get("status") == "skipped" and checkpoint.get("reason") == "resumed_asset_ready"
    ):
        return None, None
    intent_type = checkpoint.get("intent_type")
    if intent_type not in {"write_text", "patch_text"}:
        return None, None
    if checkpoint.get("decision") != "allowed":
        return None, None
    payload = checkpoint.get("payload")
    if not isinstance(payload, dict):
        return None, None
    payload_path = payload.get("path")
    payload_sha = payload.get("sha256")
    if not isinstance(payload_path, str) or not isinstance(payload_sha, str):
        return None, None

    relative_path = normalize_asset_path(workspace_root, payload_path)
    if relative_path is None:
        return None, audit_event(
            path=payload_path,
            status="ignored",
            reason="path_outside_workspace",
            status_code=classify_resume_audit("ignored", "path_outside_workspace"),
        )

    asset_path = workspace_root.resolve() / relative_path
    current_sha256, hash_event = _hash_ready_asset(asset_path, relative_path, intent_type)
    if current_sha256 is None:
        return None, hash_event
    if intent_type == "patch_text":
        search_digest = _patch_block_digest(payload, "search_block")
        replace_digest = _patch_block_digest(payload, "replace_block")
        if checkpoint.get("status") == "skipped" and not (search_digest and replace_digest):
            return None, None
        pre_sha = payload.get("pre_sha256")
        post_sha = payload.get("post_sha256") or payload_sha
        if isinstance(post_sha, str) and (isinstance(pre_sha, str) or checkpoint.get("status") == "skipped"):
            if current_sha256 == post_sha:
                ready_asset = ReadyAsset(
                    path=relative_path,
                    sha256=current_sha256,
                    source_run_id=source_run_id,
                    source_turn_index=int(checkpoint.get("turn_index", 0)),
                    intent_type=intent_type,
                    search_block_sha256=search_digest,
                    replace_block_sha256=replace_digest,
                )
                return ready_asset, audit_event(
                    path=relative_path,
                    status="ready",
                    reason=None,
                    status_code=classify_resume_audit("ready", None),
                    intent_type=intent_type,
                    current_sha256=current_sha256,
                    post_sha256=post_sha,
                )
            if current_sha256 == pre_sha:
                return None, audit_event(
                    path=relative_path,
                    status="apply_patch",
                    reason="patch_base_ready",
                    status_code=classify_resume_audit("apply_patch", "patch_base_ready"),
                    intent_type=intent_type,
                    current_sha256=current_sha256,
                    pre_sha256=pre_sha,
                    post_sha256=post_sha,
                )
            return None, audit_event(
                path=relative_path,
                status="halted",
                reason="patch_resume_conflict",
                status_code=classify_resume_audit("halted", "patch_resume_conflict"),
                intent_type=intent_type,
                current_sha256=current_sha256,
                pre_sha256=pre_sha,
                post_sha256=post_sha,
            )

        replace_block = payload.get("replace_block")
        if not isinstance(replace_block, str) or replace_block == "":
            return None, None
        try:
            current_content = asset_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return None, audit_event(
                path=relative_path,
                status="ignored",
                reason="patch_target_unreadable",
                status_code=classify_resume_audit("ignored", "patch_target_unreadable"),
                intent_type=intent_type,
            )
        if replace_block not in current_content:
            return None, audit_event(
                path=relative_path,
                status="ignored",
                reason="patch_replace_block_missing",
                status_code=classify_resume_audit("ignored", "patch_replace_block_missing"),
                intent_type=intent_type,
                current_sha256=current_sha256,
                expected_sha256=payload_sha,
            )
        if current_sha256 != payload_sha:
            return None, audit_event(
                path=relative_path, status="ignored", reason="sha256_mismatch",
                status_code=classify_resume_audit("ignored", "sha256_mismatch"),
                intent_type=intent_type, current_sha256=current_sha256, expected_sha256=payload_sha,
            )
        ready_asset = ReadyAsset(
            path=relative_path,
            sha256=current_sha256,
            source_run_id=source_run_id,
            source_turn_index=int(checkpoint.get("turn_index", 0)),
            intent_type=intent_type,
            search_block_sha256=search_digest,
            replace_block_sha256=replace_digest,
        )
        return ready_asset, audit_event(
            path=relative_path,
            status="ready",
            reason=None,
            status_code=classify_resume_audit("ready", None),
            intent_type=intent_type,
        )

    if current_sha256 != payload_sha:
        return None, audit_event(
            path=relative_path,
            status="ignored",
            reason="sha256_mismatch",
            status_code=classify_resume_audit("ignored", "sha256_mismatch"),
            intent_type=intent_type,
            current_sha256=current_sha256,
            expected_sha256=payload_sha,
        )

    ready_asset = ReadyAsset(
        path=relative_path,
        sha256=payload_sha,
        source_run_id=source_run_id,
        source_turn_index=int(checkpoint.get("turn_index", 0)),
        intent_type=intent_type,
    )
    return ready_asset, audit_event(
        path=relative_path,
        status="ready",
        reason=None,
        status_code=classify_resume_audit("ready", None),
        intent_type=intent_type,
    )


def wal_asset_to_checkpoint(asset: dict, source_run_id: str) -> dict | None:
    path = asset.get("p")
    sha256 = asset.get("s")
    intent_type = asset.get("i")
    if not isinstance(path, str) or not isinstance(sha256, str) or intent_type not in {"write_text", "patch_text"}:
        return None
    payload = {
        "path": path,
        "sha256": sha256,
    }
    if intent_type == "patch_text":
        for source_key, target_key in (
            ("pre", "pre_sha256"),
            ("post", "post_sha256"),
            ("search", "search_block_sha256"),
            ("replace", "replace_block_sha256"),
        ):
            value = asset.get(source_key)
            if isinstance(value, str):
                payload[target_key] = value
    return {
        "status": "completed",
        "intent_type": intent_type,
        "decision": "allowed",
        "turn_index": asset.get("t", 0),
        "payload": payload,
        "source": "global_wal",
        "run_id": source_run_id,
    }


def load_wal_resume_state(workspace_root: Path, resume_from_run_id: str) -> ResumeState:
    resume_from_run_id = validate_run_id(resume_from_run_id, field_name="resume_from_run_id")
    ready_assets: dict[str, ReadyAsset] = {}
    audit_events: list[dict] = []
    for entry in read_validated_global_wal_entries(workspace_root):
        if entry.get("rid") != resume_from_run_id or entry.get("em") != "wal":
            continue
        assets = entry.get("as")
        if not isinstance(assets, list):
            continue
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            checkpoint = wal_asset_to_checkpoint(asset, resume_from_run_id)
            if checkpoint is None:
                continue
            ready_asset, event = checkpoint_to_ready_asset(workspace_root, resume_from_run_id, checkpoint)
            if event is not None:
                audit_events.append(event)
            if ready_asset is not None:
                ready_assets[ready_asset.path] = ready_asset
    return ResumeState(source_run_id=resume_from_run_id, ready_assets=ready_assets, audit_events=audit_events)


def load_resume_state(workspace_root: Path, resume_from_run_id: str) -> ResumeState:
    resume_from_run_id = validate_run_id(resume_from_run_id, field_name="resume_from_run_id")
    root = workspace_root.resolve()
    run_dir = root / ".onecode" / "runs" / resume_from_run_id
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        from onecode.kernel.run_inspection import inspect_run, read_global_wal_run_entry

        entry, _, error = read_global_wal_run_entry(root, resume_from_run_id)
        if error is None and entry is not None and isinstance(entry.get("te"), dict):
            code, inspected = inspect_run(root, resume_from_run_id)
            if code != 0:
                raise ResumeEvidenceError(resume_from_run_id, str(run_dir), inspected.get("corrupt_reason", "invalid_terminal_wal"))
            state = load_wal_resume_state(root, resume_from_run_id)
            return ResumeState(state.source_run_id, state.ready_assets, state.audit_events,
                               {"mode": "fresh_episode", "source_run_id": resume_from_run_id,
                                "status": entry.get("st"), "reason": entry.get("rs"),
                                "verified": False, "replay_commands": False})
        if run_dir.exists():
            raise ResumeEvidenceError(resume_from_run_id, str(manifest_path), "missing_manifest")
        wal_state = load_wal_resume_state(root, resume_from_run_id)
        if wal_state.ready_assets:
            return wal_state
        raise ResumeEvidenceError(resume_from_run_id, str(manifest_path), "missing_manifest")

    # Keep this import local: inspection -> checkpoint -> context -> resumption.
    from onecode.kernel.inspection import (
        read_json,
        validate_evidence_chain,
        validate_manifest_checkpoint_evidence,
        validate_status_document,
    )
    from onecode.kernel.path_guard import PathGuard

    manifest, corrupt_path, corrupt_reason = read_json(manifest_path)
    if corrupt_path is not None or manifest is None:
        raise ResumeEvidenceError(resume_from_run_id, corrupt_path or str(manifest_path), corrupt_reason or "missing_manifest")
    corrupt_path, corrupt_reason = validate_status_document(manifest, manifest_path)
    if corrupt_path is not None:
        raise ResumeEvidenceError(resume_from_run_id, corrupt_path, corrupt_reason or "invalid_status")
    chain_path = manifest_path.parent / "evidence-chain.jsonl"
    try:
        corrupt_path, corrupt_reason = validate_evidence_chain(chain_path)
    except (OSError, UnicodeDecodeError) as exc:
        raise ResumeEvidenceError(resume_from_run_id, str(chain_path), "evidence_chain_unreadable") from exc
    if corrupt_path is not None:
        raise ResumeEvidenceError(resume_from_run_id, corrupt_path, corrupt_reason or "invalid_evidence_chain")
    checkpoints, corrupt_path, corrupt_reason = validate_manifest_checkpoint_evidence(manifest, manifest_path)
    if corrupt_path is not None or checkpoints is None:
        raise ResumeEvidenceError(resume_from_run_id, corrupt_path or str(manifest_path), corrupt_reason or "invalid_checkpoints")

    ready_assets: dict[str, ReadyAsset] = {}
    audit_events: list[dict] = []
    for record in checkpoints:
        checkpoint = record.get("_verified_payload")
        if checkpoint is None:
            checkpoint_path = PathGuard.resolve_contained(manifest_path.parent, record["path"])
            checkpoint, corrupt_path, corrupt_reason = read_json(checkpoint_path)
            if corrupt_path is not None or checkpoint is None:
                raise ResumeEvidenceError(resume_from_run_id, corrupt_path or str(checkpoint_path), corrupt_reason or "missing_checkpoint_file")
        ready_asset, event = checkpoint_to_ready_asset(root, resume_from_run_id, checkpoint)
        if event is not None:
            audit_events.append(event)
        if ready_asset is not None:
            ready_assets[ready_asset.path] = ready_asset

    return ResumeState(source_run_id=resume_from_run_id, ready_assets=ready_assets, audit_events=audit_events)

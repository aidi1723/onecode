import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from onecode.kernel.evidence_io import encode_jsonl_record, load_or_create_mac_key, read_jsonl_lines
from onecode.kernel.model_config import onecode_home


def global_wal_paths(workspace_root: Path) -> list[Path]:
    onecode_root = workspace_root.resolve() / ".onecode"
    active_path = onecode_root / "global-ledger.jsonl"
    rotated_paths = [
        path
        for path in onecode_root.glob("global-ledger.*.jsonl")
        if path.name.removeprefix("global-ledger.").removesuffix(".jsonl").isdigit()
    ]
    rotated_paths = sorted(
        rotated_paths,
        key=lambda path: int(path.name.removeprefix("global-ledger.").removesuffix(".jsonl")),
    )
    return [path for path in rotated_paths if path.name != active_path.name] + [active_path]


def read_unsafe_raw_global_wal_entries(workspace_root: Path) -> list[dict[str, Any]]:
    """Read WAL JSONL without validating hash chains.

    This exists only for low-level diagnostics. Runtime consumers that make
    resume or trust decisions must use read_validated_global_wal_entries().
    """
    entries: list[dict[str, Any]] = []
    for wal_path in global_wal_paths(workspace_root):
        if not wal_path.exists():
            continue
        for line in read_jsonl_lines(wal_path):
            if not line.strip():
                continue
            value = json.loads(line)
            if isinstance(value, dict):
                entries.append(value)
    return entries


def read_raw_global_wal_entries(workspace_root: Path) -> list[dict[str, Any]]:
    return read_unsafe_raw_global_wal_entries(workspace_root)


def canonical_json_line(data: dict[str, Any]) -> str:
    return encode_jsonl_record(data, sort_keys=True, separators=(",", ":"))


def _ledger_mac_key() -> bytes:
    return load_or_create_mac_key(onecode_home())


def wal_entry_hash(entry: dict[str, Any]) -> str:
    encoded = canonical_json_line({key: value for key, value in entry.items() if key != "hash"})
    return hmac.new(_ledger_mac_key(), encoded.encode("utf-8"), hashlib.sha256).hexdigest()


def decode_balance_mutation_tuple(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError("invalid_global_wal_balance_mutation")
    changed_assets, changed_lines, before, after = value
    if any(isinstance(item, bool) or not isinstance(item, int) for item in (changed_assets, changed_lines)):
        raise ValueError("invalid_global_wal_balance_mutation")
    if changed_assets < 0 or changed_lines < 0 or changed_lines > changed_assets * 6:
        raise ValueError("invalid_global_wal_balance_mutation")
    # No observed mutation has no status pair. Keep that absence distinct from
    # a measured unchanged status, without accepting partially missing evidence.
    empty = changed_assets == changed_lines == 0 and before is None and after is None
    if not empty and (
        any(isinstance(item, bool) or not isinstance(item, int) for item in (before, after))
        or not 0 <= before <= 63 or not 0 <= after <= 63
    ):
        raise ValueError("invalid_global_wal_balance_mutation")
    return {
        "changed_asset_count": changed_assets,
        "total_changed_line_count": changed_lines,
        "latest_before_status_code": before,
        "latest_after_status_code": after,
        "changed_bands": [],
    }


def _check_segment_link(first: dict[str, Any], previous_segment_tail: str | None) -> None:
    if previous_segment_tail is not None:
        expected_prev = first.get("prev_seg")
        if not isinstance(expected_prev, str) or expected_prev != previous_segment_tail:
            raise ValueError("global_wal_segment_chain_mismatch")
    elif "prev_seg" in first:
        raise ValueError("global_wal_segment_chain_mismatch")


def _validate_wal_entry_line(line: str, previous_hash: str | None, path: Path) -> tuple[dict[str, Any], str]:
    try:
        value = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid_global_wal_json") from exc
    if not isinstance(value, dict):
        raise ValueError("invalid_global_wal_entry")
    decode_balance_mutation_tuple(value.get("bm"))
    if "hash" not in value or not isinstance(value["hash"], str) or not value["hash"]:
        raise ValueError("global_wal_chain_hash_missing")
    if value.get("prev") != previous_hash:
        raise ValueError("global_wal_chain_prev_mismatch")
    expected_hash = wal_entry_hash(value)
    if not hmac.compare_digest(value["hash"].encode("utf-8"), expected_hash.encode("utf-8")):
        raise ValueError("global_wal_chain_hash_mismatch")
    return {**value, "_wal_path": str(path.resolve())}, expected_hash


def read_validated_global_wal_entries(workspace_root: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    previous_segment_tail: str | None = None
    for wal_path in global_wal_paths(workspace_root):
        segment = read_validated_global_wal_segment(wal_path)
        if not segment:
            continue
        _check_segment_link(segment[0], previous_segment_tail)
        previous_segment_tail = segment[-1]["hash"]
        entries.extend(segment)
    return entries


def read_validated_global_wal_segment(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    previous_hash: str | None = None
    for line in read_jsonl_lines(path):
        if not line.strip():
            continue
        entry, previous_hash = _validate_wal_entry_line(line, previous_hash, path)
        entries.append(entry)
    return entries


def inspect_global_wal_tail_corruption(workspace_root: Path) -> dict[str, Any] | None:
    """Return details if ONLY the active WAL's final non-empty line is truncated/corrupt.

    Returns None when the WAL is clean, when a rotated segment is corrupt, or
    when any non-final line fails validation (tampering is never auto-truncated).
    """
    wal_paths = global_wal_paths(workspace_root)
    if not wal_paths:
        return None
    previous_segment_tail: str | None = None
    for rotated in wal_paths[:-1]:
        try:
            segment = read_validated_global_wal_segment(rotated)
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not segment:
            continue
        try:
            _check_segment_link(segment[0], previous_segment_tail)
        except ValueError:
            return None
        previous_segment_tail = segment[-1]["hash"]

    active_path = wal_paths[-1]
    if not active_path.is_file():
        return None
    raw = active_path.read_bytes()
    if not raw:
        return None
    segments: list[tuple[int, int, bytes]] = []
    offset = 0
    while offset < len(raw):
        nl = raw.find(b"\n", offset)
        if nl == -1:
            segments.append((offset, len(raw), raw[offset:]))
            break
        segments.append((offset, nl + 1, raw[offset:nl]))
        offset = nl + 1
    non_empty = [idx for idx, (_, _, body) in enumerate(segments) if body.strip()]
    if not non_empty:
        return None
    last_idx = non_empty[-1]
    valid_count = 0
    valid_prefix_bytes = 0
    previous_hash: str | None = None
    for idx in non_empty:
        start, end, body = segments[idx]
        try:
            line = body.rstrip(b"\r").decode("utf-8")
            entry, expected_hash = _validate_wal_entry_line(line, previous_hash, active_path)
            if valid_count == 0:
                _check_segment_link(entry, previous_segment_tail)
        except (UnicodeDecodeError, ValueError):
            if idx != last_idx:
                return None
            return {
                "wal_path": active_path,
                "valid_entry_count": valid_count,
                "valid_prefix_bytes": start,
                "last_valid_hash": previous_hash if previous_hash is not None else previous_segment_tail,
                "corrupt_tail_bytes": len(raw) - start,
                "corrupt_tail_sha256": hashlib.sha256(raw[start:]).hexdigest(),
                "corrupt_tail_raw": raw[start:],
                "truncated_without_newline": not raw.endswith(b"\n"),
            }
        valid_count += 1
        valid_prefix_bytes = end
        previous_hash = expected_hash
    del valid_prefix_bytes
    return None


def global_wal_evidence_metrics(workspace_root: Path) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "entry_count": 0,
        "total_bytes": 0,
        "entries_by_risk_tier": {},
        "entries_by_capture_mode": {},
        "bytes_by_risk_tier": {},
        "bytes_by_capture_mode": {},
    }
    for wal_path in global_wal_paths(workspace_root):
        if not wal_path.exists():
            continue
        read_validated_global_wal_segment(wal_path)
        for line in read_jsonl_lines(wal_path):
            if not line.strip():
                continue
            line_bytes = len((line + "\n").encode("utf-8"))
            entry = json.loads(line)
            if not isinstance(entry, dict):
                continue
            risk_tier = str(entry.get("rt") or "unknown")
            capture_mode = str(entry.get("cm") or "unknown")
            metrics["entry_count"] += 1
            metrics["total_bytes"] += line_bytes
            entries_by_risk = metrics["entries_by_risk_tier"]
            entries_by_mode = metrics["entries_by_capture_mode"]
            bytes_by_risk = metrics["bytes_by_risk_tier"]
            bytes_by_mode = metrics["bytes_by_capture_mode"]
            entries_by_risk[risk_tier] = entries_by_risk.get(risk_tier, 0) + 1
            entries_by_mode[capture_mode] = entries_by_mode.get(capture_mode, 0) + 1
            bytes_by_risk[risk_tier] = bytes_by_risk.get(risk_tier, 0) + line_bytes
            bytes_by_mode[capture_mode] = bytes_by_mode.get(capture_mode, 0) + line_bytes
    return metrics


def _parse_wal_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _increment_metric_group(container: dict[str, int], key: str, amount: int = 1) -> None:
    container[key] = container.get(key, 0) + amount


def global_wal_metrics_summary(workspace_root: Path, *, window_seconds: int = 60) -> dict[str, Any]:
    if window_seconds <= 0:
        raise ValueError("window_seconds_must_be_positive")
    summary: dict[str, Any] = {
        "summary_schema_version": 1,
        "window_seconds": window_seconds,
        "entry_count": 0,
        "total_bytes": 0,
        "entries_by_risk_tier": {},
        "entries_by_capture_mode": {},
        "bytes_by_risk_tier": {},
        "bytes_by_capture_mode": {},
        "windows": [],
    }
    windows: dict[int, dict[str, Any]] = {}
    for wal_path in global_wal_paths(workspace_root):
        if not wal_path.exists():
            continue
        read_validated_global_wal_segment(wal_path)
        for line in read_jsonl_lines(wal_path):
            if not line.strip():
                continue
            line_bytes = len((line + "\n").encode("utf-8"))
            entry = json.loads(line)
            if not isinstance(entry, dict):
                continue
            risk_tier = str(entry.get("rt") or "unknown")
            capture_mode = str(entry.get("cm") or "unknown")
            summary["entry_count"] += 1
            summary["total_bytes"] += line_bytes
            _increment_metric_group(summary["entries_by_risk_tier"], risk_tier)
            _increment_metric_group(summary["entries_by_capture_mode"], capture_mode)
            _increment_metric_group(summary["bytes_by_risk_tier"], risk_tier, line_bytes)
            _increment_metric_group(summary["bytes_by_capture_mode"], capture_mode, line_bytes)

            timestamp = _parse_wal_timestamp(entry.get("ts"))
            bucket = 0 if timestamp is None else int(timestamp.timestamp()) // window_seconds * window_seconds
            window = windows.get(bucket)
            if window is None:
                window_start = datetime.fromtimestamp(bucket, UTC).isoformat()
                window = {
                    "window_start": window_start,
                    "entry_count": 0,
                    "total_bytes": 0,
                    "entries_by_risk_tier": {},
                    "entries_by_capture_mode": {},
                    "bytes_by_risk_tier": {},
                    "bytes_by_capture_mode": {},
                }
                windows[bucket] = window
            window["entry_count"] += 1
            window["total_bytes"] += line_bytes
            _increment_metric_group(window["entries_by_risk_tier"], risk_tier)
            _increment_metric_group(window["entries_by_capture_mode"], capture_mode)
            _increment_metric_group(window["bytes_by_risk_tier"], risk_tier, line_bytes)
            _increment_metric_group(window["bytes_by_capture_mode"], capture_mode, line_bytes)
    summary["windows"] = [windows[key] for key in sorted(windows)]
    return summary

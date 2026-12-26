"""Snapshot and restore a local kernel release without touching the running source tree."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from onecode.kernel.model_config import write_private_text


_VERSION = re.compile(r"\A[0-9A-Za-z][0-9A-Za-z._-]{0,31}\Z")
_HISTORY = ".onecode/release-history"
_RELEASES = ".onecode/releases"
_STATE = ".onecode/release-state.json"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _config_sha256(root: Path) -> str | None:
    cfg = root / "config.json"
    if not cfg.is_file():
        return None
    return _sha256_bytes(cfg.read_bytes())


def _write_state(root: Path, version: str) -> None:
    state_path = root / _STATE
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": version, "config_sha256": _config_sha256(root)}
    write_private_text(state_path, json.dumps(payload, sort_keys=True) + "\n")


def _read_state(root: Path) -> dict[str, object] | None:
    state_path = root / _STATE
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def snapshot_release(root: Path, version: str) -> Path:
    _check_version(version)
    base = Path(root).resolve()
    destination = base / _RELEASES / version
    if destination.exists():
        raise ValueError("release snapshot already exists")
    destination.mkdir(parents=True)
    copied: list[str] = []
    file_sha256: dict[str, str] = {}
    for relative in ("VERSION", "config.json"):
        source = base / relative
        if source.is_file():
            raw = source.read_bytes()
            _store(destination, relative, raw)
            copied.append(relative)
            file_sha256[relative] = _sha256_bytes(raw)
    pending = base / ".onecode" / "pending-cycle"
    if pending.is_dir():
        for source in sorted(pending.glob("*.json")):
            relative = source.relative_to(base).as_posix()
            raw = source.read_bytes()
            _store(destination, relative, raw)
            copied.append(relative)
            file_sha256[relative] = _sha256_bytes(raw)
    manifest = {"version": version, "files": copied, "file_sha256": file_sha256}
    _store(destination, "manifest.json", json.dumps(manifest, sort_keys=True).encode() + b"\n")
    _append_history(base, version)
    _write_state(base, version)
    return destination


def stage_release(root: Path, version: str, files: dict[str, str]) -> None:
    _check_version(version)
    base = Path(root).resolve()
    for relative, content in files.items():
        _checked_relative(relative)
        if not isinstance(content, str):
            raise ValueError("release file content must be text")
        target = base / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        write_private_text(target, content)
    version_path = base / "VERSION"
    if "VERSION" not in files:
        write_private_text(version_path, version + "\n")
    _append_history(base, version)
    _write_state(base, version)


def rollback_release(root: Path, *, force: bool = False) -> dict[str, str]:
    base = Path(root).resolve()
    history = _read_history(base)
    if len(history) < 2:
        raise ValueError("no previous release")
    current_expected = history[-1]
    previous = history[-2]
    if not force:
        version_path = base / "VERSION"
        actual_version = version_path.read_text(encoding="utf-8").strip() if version_path.is_file() else None
        if actual_version != current_expected:
            raise ValueError("current release version does not match release history; pass force=True to overwrite")
        state = _read_state(base)
        if state is not None and state.get("version") == current_expected:
            if _config_sha256(base) != state.get("config_sha256"):
                raise ValueError("current release config modified since staging; pass force=True to overwrite")

    snapshot = base / _RELEASES / previous
    manifest_path = snapshot / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("release snapshot is missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files")
    file_sha256 = manifest.get("file_sha256")
    if manifest.get("version") != previous or not isinstance(files, list):
        raise ValueError("release snapshot is invalid")

    staged_restore: list[tuple[str, str]] = []
    for relative in files:
        if not isinstance(relative, str):
            raise ValueError("release snapshot is invalid")
        _checked_relative(relative)
        source = snapshot / relative
        if not source.is_file():
            raise ValueError(f"release snapshot file is missing: {relative}")
        raw = source.read_bytes()
        if isinstance(file_sha256, dict) and relative in file_sha256:
            if _sha256_bytes(raw) != file_sha256[relative]:
                raise ValueError(f"release snapshot file hash mismatch: {relative}")
        staged_restore.append((relative, raw.decode("utf-8")))

    current_pending = base / ".onecode" / "pending-cycle"
    if current_pending.is_dir():
        for path in current_pending.glob("*.json"):
            path.unlink()
    for relative, content in staged_restore:
        target = base / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        write_private_text(target, content)
    write_private_text(base / "VERSION", previous + "\n")
    _write_history(base, history[:-1])
    _write_state(base, previous)
    return {"version": previous}


def _check_version(version: str) -> None:
    if not isinstance(version, str) or _VERSION.fullmatch(version) is None:
        raise ValueError("release version is invalid")


def _checked_relative(relative: str) -> None:
    if not isinstance(relative, str) or relative == "" or "\\" in relative or "\x00" in relative:
        raise ValueError("release path is invalid")
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or relative.startswith(".onecode/releases"):
        raise ValueError("release path is invalid")


def _store(snapshot: Path, relative: str, content: bytes) -> None:
    target = snapshot / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    write_private_text(target, content.decode("utf-8"))


def _append_history(root: Path, version: str) -> None:
    history = _read_history(root)
    history.append(version)
    _write_history(root, history)


def _read_history(root: Path) -> list[str]:
    path = root / _HISTORY
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _write_history(root: Path, history: list[str]) -> None:
    path = root / _HISTORY
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private_text(path, "".join(f"{item}\n" for item in history))

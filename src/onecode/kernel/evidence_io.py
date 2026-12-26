from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]


_RUN_LOCKS: dict[Path, threading.Lock] = {}
_RUN_LOCKS_GUARD = threading.Lock()
_JSONL_LINE_SEPARATORS = (("\u0085", "\\u0085"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029"))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fsync_directory(directory: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        return
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def run_evidence_lock(evidence_root: Path) -> threading.Lock:
    resolved = evidence_root.resolve()
    with _RUN_LOCKS_GUARD:
        lock = _RUN_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _RUN_LOCKS[resolved] = lock
        return lock


def _acquire_file_lock(fd: int, lock_path: Path, timeout_seconds: float | None) -> None:
    if timeout_seconds is not None and (isinstance(timeout_seconds, bool) or timeout_seconds <= 0):
        raise ValueError("timeout_seconds must be positive")
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    sleep_seconds = 0.01
    if fcntl is not None:
        if deadline is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out waiting for lock: {lock_path}") from exc
                time.sleep(min(sleep_seconds, remaining))
                sleep_seconds = min(sleep_seconds * 1.5, 0.05)
    elif msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        if deadline is None:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            return
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out waiting for lock: {lock_path}") from exc
                time.sleep(min(sleep_seconds, remaining))
                sleep_seconds = min(sleep_seconds * 1.5, 0.05)


@contextmanager
def file_lock(lock_path: Path, *, timeout_seconds: float | None = None) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fd = handle.fileno()
        if fcntl is not None:
            _acquire_file_lock(fd, lock_path, timeout_seconds)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        elif msvcrt is not None:
            _acquire_file_lock(fd, lock_path, timeout_seconds)
            try:
                yield
            finally:
                handle.seek(0)
                try:
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            yield


@contextmanager
def run_evidence_write_lock(evidence_root: Path) -> Iterator[None]:
    with run_evidence_lock(evidence_root):
        with file_lock(evidence_root / ".write.lock"):
            yield


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def encode_jsonl_record(
    data: dict[str, Any],
    *,
    sort_keys: bool = True,
    separators: tuple[str, str] | None = None,
) -> str:
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=sort_keys, separators=separators)
    for char, escaped in _JSONL_LINE_SEPARATORS:
        if char in encoded:
            encoded = encoded.replace(char, escaped)
    return encoded


def read_jsonl_lines(path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8")
    if not raw:
        return []
    if raw.endswith("\n"):
        raw = raw[:-1]
    return [line.rstrip("\r") for line in raw.split("\n")]


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None, prefix: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: str | None = None
    try:
        with NamedTemporaryFile("wb", dir=path.parent, prefix=prefix or f".{path.name}.", delete=False) as handle:
            temp_path = handle.name
            if mode is not None and hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
        _fsync_directory(path.parent)
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def atomic_write_json(path: Path, data: dict[str, Any], *, compact: bool = False) -> None:
    if compact:
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    else:
        encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_write_bytes(path, encoded.encode("utf-8"))


def ensure_private_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def append_json_line(path: Path, data: dict[str, Any], *, fsync: bool = True) -> str:
    ensure_private_file(path)
    if path.stat().st_size > 0:
        with path.open("rb") as existing:
            existing.seek(-1, os.SEEK_END)
            if existing.read(1) != b"\n":
                raise ValueError("jsonl_trailing_incomplete_line")
    encoded = encode_jsonl_record(data) + "\n"
    raw = encoded.encode("utf-8")
    descriptor = os.open(path, os.O_APPEND | os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            step = os.write(descriptor, view[written:])
            if step <= 0:
                raise OSError(f"short write appending JSONL to {path}")
            written += step
        if fsync:
            os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return encoded


def canonical_json_line(data: dict[str, Any]) -> str:
    return encode_jsonl_record(data, sort_keys=True, separators=(",", ":"))


def load_or_create_mac_key(directory: Path, filename: str = "approval-plan.key", *, min_bytes: int = 32) -> bytes:
    path = directory / filename
    if path.is_file():
        key = path.read_bytes()
        if len(key) >= min_bytes:
            return key
    directory.mkdir(parents=True, exist_ok=True)
    with file_lock(directory / f".{filename}.lock"):
        if path.is_file():
            key = path.read_bytes()
            if len(key) >= min_bytes:
                return key
        key = secrets.token_bytes(min_bytes)
        atomic_write_bytes(path, key, mode=0o600, prefix=f".{filename}.")
        return key

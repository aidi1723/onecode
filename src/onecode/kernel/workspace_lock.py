"""Per-workspace reentrant execution mutex (in-process + cross-process)."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import contextvars
import hashlib
import os
from pathlib import Path
import threading
import time

from onecode.kernel.evidence_io import file_lock
from onecode.kernel.model_config import onecode_home

_WS_LOCKS: dict[str, threading.RLock] = {}
_WS_LOCKS_GUARD = threading.Lock()
_THREAD_DEPTH = threading.local()
_PLAN_OWNED_LOCK_KEY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_onecode_plan_owned_lock_key",
    default=None,
)


def default_workspace_lock_timeout() -> float | None:
    raw = os.environ.get("ONECODE_WORKSPACE_LOCK_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return 300.0
    if raw.lower() in {"0", "none", "off"}:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError("ONECODE_WORKSPACE_LOCK_TIMEOUT_SECONDS must be positive") from exc
    if value <= 0:
        raise ValueError("ONECODE_WORKSPACE_LOCK_TIMEOUT_SECONDS must be positive")
    return value


def _canonical_entry_spelling(path: Path) -> Path:
    parts = path.parts
    if not parts:
        return path
    current = Path(parts[0])
    for segment in parts[1:]:
        candidate = current / segment
        resolved_name = segment
        try:
            target_stat = os.stat(candidate)
            with os.scandir(current) as iterator:
                for entry in iterator:
                    if entry.name == segment:
                        resolved_name = entry.name
                        break
                    if entry.name.casefold() == segment.casefold():
                        try:
                            entry_stat = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if entry_stat.st_dev == target_stat.st_dev and entry_stat.st_ino == target_stat.st_ino:
                            resolved_name = entry.name
                            break
        except OSError:
            pass
        current = current / resolved_name
    return current


def _canonical_workspace_key(workspace: Path) -> str:
    resolved = workspace.resolve()
    canonical = str(_canonical_entry_spelling(resolved))
    if os.name == "posix" and __import__("sys").platform == "darwin":
        return canonical.casefold()
    return os.path.normcase(canonical)


def _lock_path_for(key: str) -> Path:
    digest = hashlib.sha256(os.fsencode(key)).hexdigest()[:24]
    return onecode_home() / "ws-locks" / f"{digest}.lock"


def _thread_lock_for(key: str) -> threading.RLock:
    with _WS_LOCKS_GUARD:
        lock = _WS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WS_LOCKS[key] = lock
        return lock


@contextmanager
def mark_plan_owned_workspace_lock(workspace: Path) -> Iterator[None]:
    """Allow child worker threads spawned by an already-locked execute_plan to proceed."""
    token = _PLAN_OWNED_LOCK_KEY.set(_canonical_workspace_key(workspace))
    try:
        yield
    finally:
        _PLAN_OWNED_LOCK_KEY.reset(token)


@contextmanager
def workspace_execution_lock(
    workspace: Path,
    *,
    read_only: bool = False,
    timeout_seconds: float | None = None,
) -> Iterator[None]:
    """Serialize concurrent executions against the same workspace directory.

    Reentrant within the same thread so nested helpers (e.g. phased runs or
    approval continuations) never deadlock. Stores lockfiles under
    ``onecode_home() / "ws-locks"`` so every process locks the same path and
    clean workspaces never receive a spurious ``.onecode/`` directory.
    """
    del read_only
    key = _canonical_workspace_key(workspace)
    if _PLAN_OWNED_LOCK_KEY.get() == key:
        yield
        return
    effective_timeout = default_workspace_lock_timeout() if timeout_seconds is None else timeout_seconds
    if effective_timeout is not None and (isinstance(effective_timeout, bool) or effective_timeout <= 0):
        raise ValueError("timeout_seconds must be positive")
    started = time.monotonic()
    tlock = _thread_lock_for(key)
    acquired = tlock.acquire(timeout=-1 if effective_timeout is None else effective_timeout)
    if not acquired:
        raise TimeoutError(f"workspace_lock_timeout:{workspace}")
    depths: dict[str, int] = getattr(_THREAD_DEPTH, "depths", {})
    if not hasattr(_THREAD_DEPTH, "depths"):
        _THREAD_DEPTH.depths = depths
    try:
        depth = depths.get(key, 0)
        depths[key] = depth + 1
        try:
            if depth == 0:
                remaining = None if effective_timeout is None else max(0.001, effective_timeout - (time.monotonic() - started))
                with file_lock(_lock_path_for(key), timeout_seconds=remaining):
                    yield
            else:
                yield
        finally:
            remaining_depth = depths.get(key, 1) - 1
            if remaining_depth <= 0:
                depths.pop(key, None)
            else:
                depths[key] = remaining_depth
    finally:
        tlock.release()

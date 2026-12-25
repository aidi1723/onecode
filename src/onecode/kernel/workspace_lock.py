"""Per-workspace reentrant execution mutex (in-process + cross-process)."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import threading

from onecode.kernel.evidence_io import file_lock
from onecode.kernel.model_config import onecode_home

_WS_LOCKS: dict[Path, threading.RLock] = {}
_WS_LOCKS_GUARD = threading.Lock()
_THREAD_DEPTH = threading.local()


def _lock_path_for(resolved: Path) -> Path:
    digest = hashlib.sha256(os.fsencode(str(resolved))).hexdigest()[:24]
    return onecode_home() / "ws-locks" / f"{digest}.lock"


def _thread_lock_for(resolved: Path) -> threading.RLock:
    with _WS_LOCKS_GUARD:
        lock = _WS_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _WS_LOCKS[resolved] = lock
        return lock


@contextmanager
def workspace_execution_lock(workspace: Path, *, read_only: bool = False) -> Iterator[None]:
    """Serialize concurrent executions against the same workspace directory.

    Reentrant within the same thread so nested helpers (e.g. phased runs or
    approval continuations) never deadlock. Stores lockfiles under
    ``onecode_home() / "ws-locks"`` so every process locks the same path and
    clean workspaces never receive a spurious ``.onecode/`` directory.
    """
    del read_only
    resolved = workspace.resolve()
    tlock = _thread_lock_for(resolved)
    depths: dict[Path, int] = getattr(_THREAD_DEPTH, "depths", {})
    if not hasattr(_THREAD_DEPTH, "depths"):
        _THREAD_DEPTH.depths = depths
    with tlock:
        depth = depths.get(resolved, 0)
        depths[resolved] = depth + 1
        try:
            if depth == 0:
                with file_lock(_lock_path_for(resolved)):
                    yield
            else:
                yield
        finally:
            remaining = depths.get(resolved, 1) - 1
            if remaining <= 0:
                depths.pop(resolved, None)
            else:
                depths[resolved] = remaining

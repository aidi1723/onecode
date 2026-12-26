"""Bounded host-only hashes and restoration bytes; unreadable inputs stay unknown."""
import hashlib
import os
from pathlib import Path
import stat
import threading
import time
from typing import Iterator

from onecode.kernel.path_guard import PathGuard
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS

_HASH_CACHE_MAX_ENTRIES = 50_000
_HASH_CACHE_RACY_WINDOW_NS = 2_000_000_000
_HASH_CACHE_LOCK = threading.Lock()
_HASH_CACHE: dict[tuple[str, int, int, int, int, int, int], str] = {}


def _stat_cache_key(path: Path, st: os.stat_result) -> tuple[str, int, int, int, int, int, int]:
    return (str(path), st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def cached_regular_file_sha256(path: Path, root: Path, st: os.stat_result | None = None) -> str | None:
    """Return a cached SHA-256 only for old, regular, non-hardlinked files (racy-git safe)."""
    del root
    if st is None or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    if time.time_ns() - max(st.st_mtime_ns, st.st_ctime_ns) <= _HASH_CACHE_RACY_WINDOW_NS:
        return None
    key = _stat_cache_key(path, st)
    with _HASH_CACHE_LOCK:
        return _HASH_CACHE.get(key)


def record_regular_file_sha256(path: Path, st: os.stat_result, digest: str) -> None:
    """Record a verified SHA-256 digest when the file is outside the racy-mtime window."""
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return
    if time.time_ns() - max(st.st_mtime_ns, st.st_ctime_ns) <= _HASH_CACHE_RACY_WINDOW_NS:
        return
    key = _stat_cache_key(path, st)
    with _HASH_CACHE_LOCK:
        if len(_HASH_CACHE) >= _HASH_CACHE_MAX_ENTRIES:
            _HASH_CACHE.pop(next(iter(_HASH_CACHE)))
        _HASH_CACHE[key] = digest


def source_paths(workspace: Path, *, max_entries: int = 100000) -> Iterator[Path]:
    def on_error(error: OSError) -> None:
        raise error

    scanned = 0
    for parent, directories, files in os.walk(workspace, followlinks=False, onerror=on_error):
        base = Path(parent)
        directories[:] = sorted(name for name in directories if name not in IGNORED_OBSERVATION_DIRS)
        scanned += len(directories) + len(files)
        if scanned > max_entries or len(base.relative_to(workspace).parts) > 64:
            raise ValueError('source snapshot entry/depth limit exceeded')
        if any((base / name).is_symlink() for name in directories):
            raise ValueError('source snapshot directory symlink is unsupported')
        for name in sorted(files):
            path = base / name
            relative = path.relative_to(workspace).as_posix()
            if name.endswith(('.pyc', '.pyo')) or is_any_test_path(relative, workspace=workspace):
                continue
            yield path


def snapshot_source_observations(workspace: Path, *, core_contents: bool = False,
                                 include_all_hashes: bool = False,
                                 max_bytes: int = 256 * 1024 * 1024,
                                 max_core_bytes: int = 32 * 1024 * 1024) -> tuple[dict[str, str], dict[str, bytes]]:
    root = workspace.resolve()
    hashes: dict[str, str] = {}
    contents: dict[str, bytes] = {}
    consumed = retained = 0
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    for path in source_paths(root):
        relative = path.relative_to(root).as_posix()
        core = core_contents and (relative.startswith('src/') or '/' not in relative and relative.endswith('.py'))
        if core_contents and not include_all_hashes and not core:
            continue
        link_info = path.lstat() if path.is_symlink() else None
        link_text = os.readlink(path) if link_info is not None else None
        if not core and link_info is None:
            st = path.lstat()
            cached = cached_regular_file_sha256(path, root, st)
            if cached is not None:
                if consumed + st.st_size > max_bytes:
                    raise ValueError('source snapshot byte limit exceeded')
                consumed += st.st_size
                hashes[relative] = cached
                continue
        # Observational aliases are legal only inside the workspace. Include
        # link identity in the hash so changing an alias invalidates evidence.
        target = PathGuard.resolve_contained(root, path) if link_info is not None else path
        if core and link_info is not None:
            raise ValueError('core restoration cannot replace symbolic links with file bytes')
        with PathGuard.open_contained(target, root) as handle:
            before = os.fstat(handle.fileno())
            if consumed + before.st_size > max_bytes:
                raise ValueError('source snapshot byte limit exceeded')
            if core and (before.st_size > 2 * 1024 * 1024 or retained + before.st_size > max_core_bytes):
                raise ValueError('core restoration snapshot byte limit exceeded')
            digest = hashlib.sha256()
            chunks: list[bytes] = []
            retained_file = 0
            while chunk := handle.read(65536):
                consumed += len(chunk)
                if consumed > max_bytes:
                    raise ValueError('source snapshot byte limit exceeded')
                digest.update(chunk)
                if core:
                    retained += len(chunk)
                    retained_file += len(chunk)
                    if retained > max_core_bytes or retained_file > 2 * 1024 * 1024:
                        raise ValueError('core restoration snapshot byte limit exceeded')
                    chunks.append(chunk)
            after = os.fstat(handle.fileno())
            if identity(before) != identity(after) or identity(before) != identity(target.stat(follow_symlinks=False)):
                raise ValueError('source input changed during snapshot')
            if link_info is not None:
                if (identity(path.lstat()) != identity(link_info) or os.readlink(path) != link_text
                        or PathGuard.resolve_contained(root, path) != target):
                    raise ValueError('source alias changed during snapshot')
                digest.update(b'\0source-alias\0' + os.fsencode(link_text or '') + b'\0'
                              + str(identity(link_info)).encode())
            hex_digest = digest.hexdigest()
            if link_info is None:
                record_regular_file_sha256(target, after, hex_digest)
        hashes[relative] = hex_digest
        if core:
            contents[relative] = b''.join(chunks)
    return hashes, contents

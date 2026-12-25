"""Bounded host-only hashes and restoration bytes; unreadable inputs stay unknown."""
import hashlib
import os
from pathlib import Path
from typing import Iterator

from onecode.kernel.path_guard import PathGuard
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS


def source_paths(workspace: Path, *, max_entries: int = 20000) -> Iterator[Path]:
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
                                 max_bytes: int = 256 * 1024 * 1024,
                                 max_core_bytes: int = 32 * 1024 * 1024) -> tuple[dict[str, str], dict[str, bytes]]:
    root = workspace.resolve()
    hashes: dict[str, str] = {}
    contents: dict[str, bytes] = {}
    consumed = retained = 0
    for path in source_paths(root):
        relative = path.relative_to(root).as_posix()
        core = core_contents and (relative.startswith('src/') or '/' not in relative and relative.endswith('.py'))
        if core_contents and not core:
            continue
        link_info = path.lstat() if path.is_symlink() else None
        link_text = os.readlink(path) if link_info is not None else None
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
            identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if identity(before) != identity(os.fstat(handle.fileno())) or identity(before) != identity(target.stat(follow_symlinks=False)):
                raise ValueError('source input changed during snapshot')
            if link_info is not None:
                if (identity(path.lstat()) != identity(link_info) or os.readlink(path) != link_text
                        or PathGuard.resolve_contained(root, path) != target):
                    raise ValueError('source alias changed during snapshot')
                digest.update(b'\0source-alias\0' + os.fsencode(link_text or '') + b'\0'
                              + str(identity(link_info)).encode())
        hashes[relative] = digest.hexdigest()
        if core:
            contents[relative] = b''.join(chunks)
    return hashes, contents

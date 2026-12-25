"""One bounded traversal and safe read policy for immutable workspace tests."""
import hashlib
import os
from pathlib import Path
import stat
from typing import Iterator

from onecode.kernel.path_guard import PathGuard
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS


def iter_protected_test_paths(workspace: Path, *, max_entries: int = 20000) -> Iterator[Path]:
    scanned = 0
    def fail_on_error(error: OSError) -> None:
        raise error
    for parent, directories, files in os.walk(workspace, followlinks=False, onerror=fail_on_error):
        base = Path(parent)
        directories[:] = sorted(name for name in directories if name not in IGNORED_OBSERVATION_DIRS)
        scanned += len(directories) + len(files)
        if scanned > max_entries:
            raise ValueError('protected test snapshot entry limit exceeded')
        for name in list(directories):
            path = base / name
            if path.is_symlink():
                directories.remove(name)
                if is_any_test_path(path.relative_to(workspace).as_posix() + '/test.py'):
                    raise ValueError('protected test directory is a symbolic link')
        for name in sorted(files):
            path = base / name
            if is_any_test_path(path.relative_to(workspace).as_posix(), workspace=workspace):
                yield path


def snapshot_protected_tests(workspace: Path, *, include_contents: bool = True,
                             max_bytes: int = 32 * 1024 * 1024,
                             max_file_bytes: int = 2 * 1024 * 1024,
                             max_entries: int = 20000) -> tuple[dict[str, str], dict[str, bytes]]:
    hashes: dict[str, str] = {}
    contents: dict[str, bytes] = {}
    consumed = 0
    root = workspace.resolve()
    for path in iter_protected_test_paths(root, max_entries=max_entries):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ValueError('protected test file is a symbolic link')
        with PathGuard.open_contained(path, root) as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError('protected test file is not regular')
            limit = min(max_file_bytes, max_bytes - consumed)
            if before.st_size > limit:
                raise ValueError('protected test snapshot byte limit exceeded')
            raw = handle.read(limit + 1)
            after = os.fstat(handle.fileno())
            consumed += len(raw)
            if len(raw) > limit:
                raise ValueError('protected test snapshot byte limit exceeded')
            identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if identity(before) != identity(after) or identity(path.stat(follow_symlinks=False)) != identity(after):
                raise ValueError('protected test changed during snapshot')
        hashes[relative] = hashlib.sha256(raw).hexdigest()
        if include_contents:
            contents[relative] = raw
    return hashes, contents

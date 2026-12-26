"""One bounded traversal and safe read policy for immutable workspace tests."""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
from collections.abc import Mapping
from typing import Iterator

from onecode.kernel.path_guard import PathGuard
from onecode.kernel.source_observation import cached_regular_file_sha256, record_regular_file_sha256
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS


def iter_protected_test_paths(workspace: Path, *, max_entries: int = 100000) -> Iterator[Path]:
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
                             max_bytes: int = 128 * 1024 * 1024,
                             max_file_bytes: int = 4 * 1024 * 1024,
                             max_restore_bytes: int = 32 * 1024 * 1024,
                             max_entries: int = 100000) -> tuple[dict[str, str], dict[str, bytes]]:
    hashes: dict[str, str] = {}
    contents: dict[str, bytes] = {}
    consumed = 0
    retained = 0
    root = workspace.resolve()
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    for path in iter_protected_test_paths(root, max_entries=max_entries):
        relative = path.relative_to(root).as_posix()
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise ValueError('protected test file is a symbolic link')
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('protected test file is not regular')
        if not include_contents:
            cached = cached_regular_file_sha256(path, root, st)
            if cached is not None:
                limit = min(max_file_bytes, max_bytes - consumed)
                if st.st_size > limit:
                    raise ValueError('protected test snapshot byte limit exceeded')
                consumed += st.st_size
                hashes[relative] = cached
                continue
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
            if identity(before) != identity(after) or identity(path.stat(follow_symlinks=False)) != identity(after):
                raise ValueError('protected test changed during snapshot')
        digest = hashlib.sha256(raw).hexdigest()
        record_regular_file_sha256(path, after, digest)
        hashes[relative] = digest
        if include_contents and retained + len(raw) <= max_restore_bytes:
            contents[relative] = raw
            retained += len(raw)
    return hashes, contents


def restore_missing_test_file_from_git(workspace: Path, rel: str, expected_sha256: str) -> bool:
    """Restore a single protected test file from git HEAD only when its SHA-256 matches."""
    if not (workspace / '.git').exists():
        return False
    try:
        proc = subprocess.run(
            [
                'git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
                'show', f'HEAD:{rel}',
            ],
            cwd=str(workspace),
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0 or hashlib.sha256(proc.stdout).hexdigest() != expected_sha256:
        return False
    from onecode.kernel.workspace_snapshot import _safe_write_contained_file

    try:
        _safe_write_contained_file(workspace.resolve(), rel, proc.stdout)
    except (OSError, ValueError):
        return False
    return True


def verify_and_restore_unbuffered_tests(
    workspace: Path,
    initial_test_bytes: Mapping[str, bytes],
    initial_test_hashes: Mapping[str, str],
) -> list[str]:
    """Verify protected tests beyond the in-memory restore cap, restoring via git HEAD or failing closed."""
    root = workspace.resolve()
    restored: list[str] = []
    unresolved: list[str] = []
    for rel, orig_hash in initial_test_hashes.items():
        if rel in initial_test_bytes:
            continue
        target = root / rel
        current_hash: str | None = None
        if not target.is_symlink() and target.is_file():
            try:
                with PathGuard.open_contained(target, root) as handle:
                    digest = hashlib.sha256()
                    while chunk := handle.read(65536):
                        digest.update(chunk)
                    current_hash = digest.hexdigest()
            except (OSError, ValueError):
                current_hash = None
        if current_hash == orig_hash:
            continue
        if restore_missing_test_file_from_git(root, rel, orig_hash):
            restored.append(rel)
        else:
            unresolved.append(rel)
    if unresolved:
        raise OSError('protected test restoration incomplete: ' + ', '.join(sorted(unresolved)))
    return restored

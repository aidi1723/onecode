"""Transactional workspace snapshot and rollback guard for autonomous coding sessions.

Guarantees transactional cleanliness for enterprise workflows:
When an autonomous session halts or encounters a security/tamper violation,
any partial or corrupt modifications can be cleanly reverted, leaving the
workspace in its exact pre-session state.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import stat
from typing import Any

from onecode.kernel.path_guard import PathGuard
from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS


_SNAPSHOT_IGNORED_DIRS = IGNORED_OBSERVATION_DIRS
_MAX_SCAN_ENTRIES = 100000
_MAX_HASH_BYTES = 256 * 1024 * 1024


@contextmanager
def _contained_parent(workspace: Path, rel: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    norm = Path(rel)
    if norm.is_absolute() or '..' in norm.parts or not norm.name:
        raise ValueError(f"path escapes workspace: {rel}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(workspace, flags)
    try:
        for part in norm.parts[:-1]:
            try:
                next_fd = os.open(part, flags, dir_fd=descriptor)
            except OSError:
                if not create:
                    raise
                try:
                    current = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
                except FileNotFoundError:
                    current = None
                if current is not None and stat.S_ISLNK(current.st_mode):
                    os.unlink(part, dir_fd=descriptor)
                os.mkdir(part, dir_fd=descriptor)
                next_fd = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_fd
        PathGuard._verify_open_descriptor(descriptor, workspace, workspace / norm.parent)
        yield descriptor, norm.name
    finally:
        os.close(descriptor)


def _remove_at(parent: int, name: str) -> bool:
    try:
        existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if stat.S_ISDIR(existing.st_mode):
        shutil.rmtree(name, dir_fd=parent)
    else:
        os.unlink(name, dir_fd=parent)
    return True


def _safe_write_contained_file(
    workspace: Path,
    rel: str,
    data: bytes,
    mode: int = 0o644,
) -> None:
    """Safely restore a regular file inside workspace without following symlinks."""
    with _contained_parent(workspace, rel, create=True) as (parent, name):
        temporary = f'.onecode-restore-{os.urandom(16).hex()}'
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'w+b') as handle:
                opened = os.fstat(handle.fileno())
                handle.write(data)
                handle.flush()
                os.fchmod(handle.fileno(), mode)
                os.fsync(handle.fileno())
                PathGuard._verify_open_descriptor(handle.fileno(), workspace, workspace / Path(rel).parent / temporary)
                handle.seek(0)
                if handle.read(len(data) + 1) != data:
                    raise OSError('snapshot contents changed before publication')
                PathGuard._verify_open_descriptor(parent, workspace, workspace / Path(rel).parent)
                staged = os.stat(temporary, dir_fd=parent, follow_symlinks=False)
                if (staged.st_dev, staged.st_ino, staged.st_nlink) != (opened.st_dev, opened.st_ino, 1):
                    raise OSError('snapshot staging target changed before publication')
                try:
                    existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None and stat.S_ISDIR(existing.st_mode):
                    _remove_at(parent, name)
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


class _BaselineHashes(dict[str, str]):
    """Keep pre-command modes and directory membership with the existing tuple API."""
    def __init__(self) -> None:
        super().__init__()
        self.modes: dict[str, int] = {}
        self.directories: set[str] = set()


@dataclass
class WorkspaceSnapshot:
    """Captures file modifications copy-on-write and restores baseline on failure."""

    workspace: Path
    max_command_file_bytes: int = 2 * 1024 * 1024
    max_command_total_bytes: int = 64 * 1024 * 1024
    max_command_files: int = 10000
    _original_contents: dict[str, bytes] = field(default_factory=dict)
    _original_modes: dict[str, int] = field(default_factory=dict)
    _original_symlinks: dict[str, str] = field(default_factory=dict)
    _created_files: set[str] = field(default_factory=set)
    _created_dirs: set[str] = field(default_factory=set)
    _removed_dirs: set[str] = field(default_factory=set)
    _unrestorable_files: set[str] = field(default_factory=set)
    _unrestorable_pre_hashes: dict[str, str] = field(default_factory=dict)
    _capture_errors: list[str] = field(default_factory=list)
    _initial_git_head: str | None = None
    _git_available: bool = False

    def __post_init__(self) -> None:
        self.workspace = self.workspace.resolve()
        self._check_git_baseline()

    def _check_git_baseline(self) -> None:
        dot_git = self.workspace / ".git"
        if not dot_git.exists():
            self._git_available = False
            return
        try:
            res = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "rev-parse",
                    "HEAD",
                ],
                cwd=str(self.workspace),
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if res.returncode == 0:
                self._initial_git_head = res.stdout.strip()
                self._git_available = True
        except (OSError, subprocess.SubprocessError):
            self._git_available = False

    def record_before_write(self, target_path: str | Path) -> None:
        """Records the pre-modification state of a target path before a write/patch occurs."""
        target_p = self.workspace / target_path
        try:
            rel = Path(target_path).as_posix()
            PathGuard.resolve_contained(self.workspace, rel)
        except (ValueError, OSError) as exc:
            self._capture_errors.append(f"Cannot capture {target_path}: {exc}")
            return

        if rel in self._original_contents or rel in self._created_files or rel in self._original_symlinks:
            return

        if os.path.islink(target_p) or target_p.is_symlink():
            try:
                self._original_symlinks[rel] = os.readlink(target_p)
            except OSError as exc:
                self._capture_errors.append(f"Cannot capture {rel}: {exc}")
        elif target_p.is_file():
            try:
                with PathGuard.open_contained(target_p, self.workspace) as handle:
                    raw = handle.read(self.max_command_file_bytes + 1)
                    mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
                if len(raw) > self.max_command_file_bytes or sum(map(len, self._original_contents.values())) + len(raw) > self.max_command_total_bytes:
                    raise ValueError('snapshot byte limit exceeded')
                self._original_contents[rel] = raw
                self._original_modes[rel] = mode
            except (OSError, ValueError) as exc:
                self._capture_errors.append(f"Cannot capture {rel}: {exc}")
        elif target_p.exists():
            self._capture_errors.append(f'Cannot capture non-file target: {rel}')
        else:
            self._created_files.add(rel)
            parent = target_p.parent
            while parent != self.workspace and not parent.exists():
                self._created_dirs.add(parent.relative_to(self.workspace).as_posix())
                parent = parent.parent

    def capture_workspace_baseline(
        self,
        *,
        max_file_bytes: int | None = None,
        max_total_bytes: int | None = None,
        max_files: int | None = None,
        capture_bytes: bool = True,
    ) -> tuple[dict[str, str], dict[str, bytes], set[str]]:
        """Walk non-ignored regular workspace files for bounded command mutation tracking."""
        eff_max_file = self.max_command_file_bytes if max_file_bytes is None else max_file_bytes
        eff_max_total = self.max_command_total_bytes if max_total_bytes is None else max_total_bytes
        eff_max_files = self.max_command_files if max_files is None else max_files
        hashes = _BaselineHashes()
        contents: dict[str, bytes] = {}
        oversized: set[str] = set()
        if not self.workspace.is_dir():
            return hashes, contents, oversized

        total_captured = 0
        total_hashed = 0
        seen_files = 0
        scanned_entries = 0
        def traversal_error(error: OSError) -> None:
            raise error
        for dirpath, dirnames, filenames in os.walk(self.workspace, topdown=True, followlinks=False, onerror=traversal_error):
            scanned_entries += len(dirnames) + len(filenames)
            if scanned_entries > _MAX_SCAN_ENTRIES or len(Path(dirpath).relative_to(self.workspace).parts) > 64:
                raise ValueError('workspace snapshot scan limit exceeded')
            link_dirs = [d for d in dirnames if d not in _SNAPSHOT_IGNORED_DIRS and (Path(dirpath) / d).is_symlink()]
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _SNAPSHOT_IGNORED_DIRS and not (Path(dirpath) / d).is_symlink()
            )
            hashes.directories.update((Path(dirpath) / name).relative_to(self.workspace).as_posix() for name in dirnames)
            for fname in sorted(filenames + link_dirs):
                p = Path(dirpath) / fname
                if p.suffix in {".pyc", ".pyo"}:
                    continue
                try:
                    rel = p.relative_to(self.workspace).as_posix()
                    if os.path.islink(p) or p.is_symlink():
                        link_target = os.readlink(p)
                        hashes[rel] = f"symlink:{hashlib.sha256(link_target.encode('utf-8')).hexdigest()}"
                        contents[rel] = link_target.encode("utf-8")
                        continue
                    seen_files += 1
                    st_pre = p.lstat()
                    can_keep = capture_bytes and seen_files <= eff_max_files and st_pre.st_size <= eff_max_file and total_captured + st_pre.st_size <= eff_max_total
                    if not can_keep:
                        from onecode.kernel.source_observation import cached_regular_file_sha256

                        cached = cached_regular_file_sha256(p, self.workspace, st_pre)
                        if cached is not None:
                            total_hashed += st_pre.st_size
                            if total_hashed > _MAX_HASH_BYTES:
                                raise ValueError('workspace snapshot hash limit exceeded')
                            hashes.modes[rel] = stat.S_IMODE(st_pre.st_mode)
                            hashes[rel] = cached
                            if capture_bytes:
                                oversized.add(rel)
                            continue
                    with PathGuard.open_contained(p, self.workspace) as handle:
                        from onecode.kernel.source_observation import record_regular_file_sha256

                        st = os.fstat(handle.fileno())
                        hashes.modes[rel] = stat.S_IMODE(st.st_mode)
                        keep = capture_bytes and seen_files <= eff_max_files and st.st_size <= eff_max_file and total_captured + st.st_size <= eff_max_total
                        digest = hashlib.sha256()
                        chunks: list[bytes] = []
                        count = 0
                        while chunk := handle.read(65536):
                            count += len(chunk)
                            total_hashed += len(chunk)
                            if total_hashed > _MAX_HASH_BYTES:
                                raise ValueError('workspace snapshot hash limit exceeded')
                            digest.update(chunk)
                            if keep and count <= eff_max_file and total_captured + count <= eff_max_total:
                                chunks.append(chunk)
                            else:
                                keep = False
                                chunks.clear()
                        after = os.fstat(handle.fileno())
                        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (st.st_size, st.st_mtime_ns, st.st_ctime_ns):
                            raise ValueError('workspace snapshot input changed during capture')
                        hex_digest = digest.hexdigest()
                        record_regular_file_sha256(p, after, hex_digest)
                        hashes[rel] = hex_digest
                        if keep:
                            contents[rel] = b''.join(chunks)
                            total_captured += count
                        elif capture_bytes:
                            oversized.add(rel)
                except (OSError, ValueError):
                    raise
        return hashes, contents, oversized

    def record_command_changes(
        self,
        pre_hashes: dict[str, str],
        pre_bytes: dict[str, bytes],
        pre_oversized: set[str],
        post_hashes: dict[str, str],
    ) -> list[str]:
        """Record file mutations and creations caused by a shell command."""
        changed: list[str] = []
        for rel, pre_digest in pre_hashes.items():
            mode_changed = getattr(pre_hashes, 'modes', {}).get(rel) != getattr(post_hashes, 'modes', {}).get(rel)
            if post_hashes.get(rel) != pre_digest or mode_changed:
                changed.append(rel)
                if (
                    rel not in self._original_contents
                    and rel not in self._original_symlinks
                    and rel not in self._created_files
                    and rel not in self._unrestorable_files
                ):
                    if pre_digest.startswith("symlink:"):
                        if rel in pre_bytes:
                            self._original_symlinks[rel] = pre_bytes[rel].decode("utf-8", errors="replace")
                    elif rel in pre_bytes:
                        self._original_contents[rel] = pre_bytes[rel]
                        self._original_modes[rel] = getattr(pre_hashes, "modes", {}).get(rel, 0o644)
                    else:
                        self._unrestorable_files.add(rel)
                        self._unrestorable_pre_hashes[rel] = pre_digest
        for rel in post_hashes:
            if rel not in pre_hashes:
                changed.append(rel)
                if rel not in self._original_contents and rel not in self._original_symlinks and rel not in self._unrestorable_files:
                    self._created_files.add(rel)
        self._created_dirs.update(getattr(post_hashes, "directories", set()) - getattr(pre_hashes, "directories", set()))
        self._removed_dirs.update(getattr(pre_hashes, 'directories', set()) - getattr(post_hashes, 'directories', set()))
        return sorted(set(changed))

    def rollback(self, *, force_git_clean: bool = False) -> dict[str, Any]:
        """Restores modified files and removes newly created files without symlink traversal.

        Returns a summary dict with restored_files, removed_files, and success status.
        """
        restored: list[str] = []
        removed: list[str] = []
        errors: list[str] = list(self._capture_errors)

        for rel in sorted(self._removed_dirs, key=lambda p: (p.count('/'), p)):
            try:
                with _contained_parent(self.workspace, rel, create=True) as (parent, name):
                    try:
                        os.mkdir(name, dir_fd=parent)
                    except FileExistsError:
                        existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if not stat.S_ISDIR(existing.st_mode):
                            raise OSError('original directory replaced by non-directory')
            except (OSError, ValueError) as ex:
                errors.append(f'Failed to restore directory {rel}: {ex}')

        # 1. Restore modified regular files safely
        for rel, original_bytes in self._original_contents.items():
            try:
                mode = self._original_modes.get(rel, 0o644)
                _safe_write_contained_file(self.workspace, rel, original_bytes, mode=mode)
                restored.append(rel)
            except (OSError, ValueError) as ex:
                errors.append(f"Failed to restore {rel}: {ex}")

        # 2. Restore original symlinks safely
        for rel, link_target in self._original_symlinks.items():
            try:
                with _contained_parent(self.workspace, rel, create=True) as (parent, name):
                    _remove_at(parent, name)
                    os.symlink(link_target, name, dir_fd=parent)
                restored.append(rel)
            except (OSError, ValueError) as ex:
                errors.append(f"Failed to restore symlink {rel}: {ex}")

        # 3. Remove files and symlinks created during session
        for rel in sorted(self._created_files, reverse=True):
            try:
                with _contained_parent(self.workspace, rel) as (parent, name):
                    if _remove_at(parent, name):
                        removed.append(rel)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as ex:
                errors.append(f"Failed to remove {rel}: {ex}")

        for rel in sorted(self._created_dirs, key=lambda p: (p.count('/'), p), reverse=True):
            try:
                with _contained_parent(self.workspace, rel) as (parent, name):
                    os.rmdir(name, dir_fd=parent)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as ex:
                errors.append(f"Failed to remove directory {rel}: {ex}")

        # 4. Restore or report unrestorable command mutations (files exceeding snapshot bounds)
        for rel in sorted(self._unrestorable_files):
            restored_via_git = False
            expected_sha = self._unrestorable_pre_hashes.get(rel)
            if self._git_available and self._initial_git_head and expected_sha and not expected_sha.startswith("symlink:"):
                try:
                    proc = subprocess.run(
                        [
                            "git",
                            "-c",
                            "core.fsmonitor=false",
                            "-c",
                            "core.hooksPath=/dev/null",
                            "show",
                            f"{self._initial_git_head}:{rel}",
                        ],
                        cwd=str(self.workspace),
                        capture_output=True,
                        check=False,
                        timeout=10,
                    )
                    if proc.returncode == 0 and hashlib.sha256(proc.stdout).hexdigest() == expected_sha:
                        mode = self._original_modes.get(rel, 0o644)
                        _safe_write_contained_file(self.workspace, rel, proc.stdout, mode=mode)
                        restored.append(rel)
                        restored_via_git = True
                except (OSError, ValueError, subprocess.SubprocessError):
                    restored_via_git = False
            if not restored_via_git:
                errors.append(f"Unrestorable command mutation (exceeded snapshot limit): {rel}")

        # 5. Optional git-level restore if force_git_clean requested and git is available
        if force_git_clean and self._git_available:
            try:
                outcome = subprocess.run(
                    [
                        "git",
                        "-c",
                        "core.fsmonitor=false",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "checkout",
                        "--",
                        ".",
                    ],
                    cwd=str(self.workspace),
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                if outcome.returncode != 0:
                    errors.append(f"git checkout failed: exit {outcome.returncode}")
            except (OSError, subprocess.SubprocessError) as ex:
                errors.append(f"git checkout failed: {ex}")

        return {
            "rolled_back": len(errors) == 0,
            "restored_files": sorted(restored),
            "removed_files": sorted(removed),
            "errors": errors,
        }

    def commit(self) -> dict[str, Any]:
        """Commits changes by clearing the snapshot log so they will not be rolled back."""
        count = len(self._original_contents) + len(self._original_symlinks) + len(self._created_files) + len(self._unrestorable_files)
        self._original_contents.clear()
        self._original_modes.clear()
        self._original_symlinks.clear()
        self._created_files.clear()
        self._created_dirs.clear()
        self._removed_dirs.clear()
        self._unrestorable_files.clear()
        self._unrestorable_pre_hashes.clear()
        self._capture_errors.clear()
        return {"committed": True, "changes_committed": count}

    def capture_pre_rollback_summary(self, *, max_files: int = 20) -> dict[str, Any]:
        """Read-only bounded summary of candidate modifications before rollback."""
        candidates = sorted(
            set(self._original_contents)
            | set(self._original_symlinks)
            | set(self._created_files)
            | set(self._unrestorable_files)
        )
        modified_files: list[str] = []
        entries: list[dict[str, Any]] = []
        for rel in candidates:
            target = self.workspace / rel
            if rel in self._created_files:
                if target.exists() or target.is_symlink():
                    modified_files.append(rel)
                    if len(entries) < max_files:
                        entries.append({"path": rel, "change": "created"})
                continue
            if rel in self._original_contents:
                orig = self._original_contents[rel]
                try:
                    cur = target.read_bytes() if target.is_file() and not target.is_symlink() else None
                except OSError:
                    cur = None
                if cur == orig:
                    continue
                modified_files.append(rel)
                if len(entries) < max_files:
                    if cur is None:
                        entries.append({"path": rel, "change": "deleted"})
                    else:
                        orig_lines = orig.decode("utf-8", errors="replace").splitlines()
                        cur_lines = cur.decode("utf-8", errors="replace").splitlines()
                        entries.append({
                            "path": rel,
                            "change": "modified",
                            "before_lines": len(orig_lines),
                            "after_lines": len(cur_lines),
                            "delta_lines": len(cur_lines) - len(orig_lines),
                        })
                continue
            if rel in self._original_symlinks:
                try:
                    cur_link = os.readlink(target) if target.is_symlink() else None
                except OSError:
                    cur_link = None
                if cur_link != self._original_symlinks[rel]:
                    modified_files.append(rel)
                    if len(entries) < max_files:
                        entries.append({"path": rel, "change": "symlink_modified"})
                continue
            modified_files.append(rel)
            if len(entries) < max_files:
                entries.append({"path": rel, "change": "untracked_snapshot_overflow"})
        return {
            "modified_files": modified_files,
            "total_modified": len(modified_files),
            "truncated": len(modified_files) > max_files,
            "files": entries,
        }

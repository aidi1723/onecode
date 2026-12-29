import hashlib
import os
import posixpath
import re
import shlex
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, BinaryIO

from onecode.kernel.action_mutation import current_mutation_scope
from onecode.kernel.terminal_applied_source import record_committed_write


class PathGuardError(ValueError):
    pass


def configured_allowed_workspace_roots() -> list[Path]:
    """Resolve the operator's workspace boundary once for all public adapters."""
    raw_roots = os.getenv("ONECODE_ALLOWED_WORKSPACE_ROOTS", "")
    roots = [part for part in raw_roots.split(os.pathsep) if part.strip()]
    if not roots:
        roots = [os.getenv("ONECODE_WORKSPACE_ROOT", os.getcwd())]
    return [Path(root).expanduser().resolve() for root in roots]


def path_inside_root(path: Path, root: Path) -> bool:
    resolved_path = path.resolve()
    resolved_root = root.resolve()
    return resolved_path == resolved_root or resolved_root in resolved_path.parents


def workspace_allowed(workspace: Path, roots: list[Path] | None = None) -> bool:
    allowed_roots = roots if roots is not None else configured_allowed_workspace_roots()
    return any(path_inside_root(workspace, root) for root in allowed_roots)


def require_allowed_workspace(workspace: Path, *, allow_unconfigured: bool = False) -> Path:
    """Check resolved roots before work; local stdio may retain its unconfigured scope.

    ``allow_unconfigured`` preserves the existing local MCP contract only when
    neither workspace boundary variable is configured. Configured roots always
    apply, including when the requested directory is reached through a symlink.
    """
    resolved = workspace.resolve()
    if allow_unconfigured and not any(
        os.getenv(name, "").strip()
        for name in ("ONECODE_ALLOWED_WORKSPACE_ROOTS", "ONECODE_WORKSPACE_ROOT")
    ):
        return resolved
    if not workspace_allowed(resolved):
        raise ValueError(f"workspace outside allowed workspace roots: {resolved}")
    return resolved


_INTERRUPTED_WRITE = re.compile(r"\A\.onecode-tmp-[0-9a-f]{8}-")
_ABSOLUTE_PATH_TOKEN = re.compile(r"(?<![\w.:-])(?:~|/)[^\s\"\\;|&<>()'`]*")
_STANDARD_SHEBANG_INTERPRETERS = frozenset({"/bin/sh", "/bin/bash", "/usr/bin/env"})


def _read_path_coordinates(workspace_root: Path, relative_path: str) -> tuple[Path, str]:
    # Validate the original input before rebasing can shorten it or erase
    # lexical traversal. Writes retain their separate relative-only policy.
    if not isinstance(relative_path, str) or relative_path == "":
        raise PathGuardError("path must be a non-empty relative string")
    if "\x00" in relative_path:
        raise PathGuardError("path contains a null byte")
    if len(relative_path) > 4_096:
        raise PathGuardError("path is too long")
    raw = Path(relative_path)
    if ".." in raw.parts:
        raise PathGuardError("path traversal is not allowed")

    root = workspace_root.resolve()
    if raw.is_absolute():
        # Both coordinates identify the workspace when its root contains a
        # symlink. Rebase lexically so sensitive names inside it survive.
        matched = False
        for coordinate_root in (workspace_root.absolute(), root):
            try:
                relative_path = raw.relative_to(coordinate_root).as_posix()
                matched = True
                break
            except ValueError:
                continue
        if not matched and relative_path.startswith("/workspace/") and root != Path("/workspace"):
            relative_path = relative_path.removeprefix("/workspace/")
    return root, relative_path


@contextmanager
def _write_parent_fd(root: Path, relative: Path, *, create: bool = False,
                     allow_missing: bool = False) -> Iterator[int]:
    """Pin directory components; never resolve a replaced parent during mutation."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptors = [os.open(root, flags)]
    created: list[tuple[int, str, int, int]] = []
    current = root
    try:
        PathGuard._verify_open_descriptor(descriptors[-1], root, current)
        for name in relative.parent.parts:
            parent_fd = descriptors[-1]
            try:
                child_fd = os.open(name, flags, dir_fd=parent_fd)
            except FileNotFoundError:
                if not create:
                    if allow_missing:
                        break
                    raise
                PathGuard._verify_open_descriptor(parent_fd, root, current)
                try:
                    os.mkdir(name, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                else:
                    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    created.append((parent_fd, name, info.st_dev, info.st_ino))
                child_fd = os.open(name, flags, dir_fd=parent_fd)
            descriptors.append(child_fd)
            current /= name
            PathGuard._verify_open_descriptor(child_fd, root, current)
        yield descriptors[-1]
    except BaseException:
        for parent_fd, name, device, inode in reversed(created):
            try:
                info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if (info.st_dev, info.st_ino) == (device, inode):
                    os.rmdir(name, dir_fd=parent_fd)
            except OSError:
                # Only remove our own still-empty directories.
                pass
        raise
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _write_anchor(workspace_root: Path, target: Path) -> tuple[Path, Path]:
    """Retain auto-created workspace support without creating it before commit."""
    anchor = workspace_root.resolve()
    while not anchor.exists():
        anchor = anchor.parent
    return anchor, target.relative_to(anchor)


def _publish_staged_text(root: Path, relative: Path, staging_fd: int, name: str, file_fd: int) -> None:
    """Publish under the action's commit lock using only pinned directories."""
    with _write_parent_fd(root, relative, create=True) as parent_fd:
        staged = os.fstat(file_fd)
        named = os.stat(name, dir_fd=staging_fd, follow_symlinks=False)
        if (not stat.S_ISREG(named.st_mode) or named.st_nlink != 1 or staged.st_nlink != 1
                or (staged.st_dev, staged.st_ino) != (named.st_dev, named.st_ino)):
            raise PathGuardError("staged write was replaced before publication")
        try:
            existing = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not stat.S_ISREG(existing.st_mode):
                raise PathGuardError("write target must be a regular file")
            os.fchmod(file_fd, existing.st_mode & 0o777)
        os.replace(name, relative.name, src_dir_fd=staging_fd, dst_dir_fd=parent_fd)


def _verify_staged_digest(file_fd: int, expected: str) -> None:
    """Read back the pinned inode outside the revocation lock, never by path."""
    digest = hashlib.sha256()
    offset = 0
    while block := os.pread(file_fd, 1_048_576, offset):
        digest.update(block)
        offset += len(block)
    if digest.hexdigest() != expected:
        raise PathGuardError("staged write content changed before publication")


class PathGuard:
    DENIED_ROOT_FILES = {
        "pyproject.toml",
        ".gitignore",
        ".env",
        "unittest.py",
        "unittest",
        "pytest.py",
        "pytest",
        "conftest.py",
        "sitecustomize.py",
        "usercustomize.py",
    }
    DENIED_EXECUTABLE_ROOT_FILES = {
        ".onecode_host_verifier",
        ".pre-commit-config.yaml",
        "Makefile",
        "setup.cfg",
        "setup.py",
    }
    DENIED_DIRECTORIES = {".git", ".github", ".onecode"}

    @classmethod
    def detect_command_workspace_escape(cls, workspace_root: Path, argv: Sequence[str] | None) -> str | None:
        """Detect shell command arguments that reach outside the workspace boundary.

        Two shapes are checked: lexical ``..`` traversal (including inside a
        quoted shell snippet) and absolute paths / ``~`` expansions that point
        at anything other than the workspace itself. A bare ``/`` or a path
        under the workspace root is allowed; ``/etc/hosts`` is not.
        """
        if not argv:
            return None
        root = workspace_root.resolve()
        cmd_str = " ".join(argv)
        if ".." in cmd_str:
            for part in argv:
                if ".." in part and re.search(r"(^|[/\\])\.\.([/\\]|$)", part):
                    return f"Path traversal '{part}' escapes workspace boundary"
            if re.search(r"(^|[\s'\"`])\.\.([/\\'\"]|$)", cmd_str):
                return "Path traversal ('../') in command string escapes workspace boundary"
        for index, part in enumerate(argv):
            if not isinstance(part, str) or not part:
                continue
            for match in _ABSOLUTE_PATH_TOKEN.finditer(part):
                token = match.group(0)
                if index == 0 and token == part:
                    # The executable itself is commonly an absolute path.
                    continue
                if (
                    token in _STANDARD_SHEBANG_INTERPRETERS
                    and match.start() >= 2
                    and part[match.start() - 2 : match.start()] == "#!"
                ):
                    continue
                candidate = Path(token).expanduser()
                try:
                    resolved = candidate.resolve()
                except (OSError, RuntimeError):
                    continue
                if resolved == root or root in resolved.parents:
                    continue
                if not cls._denied_host_root(resolved):
                    continue
                if cls._is_allowed_sandbox_scratch(part, match.start(), resolved):
                    continue
                return f"Absolute path '{token}' escapes workspace boundary"
        return None

    _SANDBOX_SCRATCH_ENV_PREFIXES = ("TMPDIR=", "GOTMPDIR=", "GOCACHE=", "CARGO_TARGET_DIR=")
    _SANDBOX_SCRATCH_ROOTS = (
        Path("/tmp/go-build"),
        Path("/private/tmp/go-build"),
        Path("/tmp/cargo-build"),
        Path("/private/tmp/cargo-build"),
    )

    @classmethod
    def _is_allowed_sandbox_scratch(cls, part: str, start: int, resolved: Path) -> bool:
        prefix = part[:start]
        for env_key in cls._SANDBOX_SCRATCH_ENV_PREFIXES:
            if prefix.endswith(env_key):
                boundary = len(prefix) - len(env_key)
                if boundary == 0 or not (prefix[boundary - 1].isalnum() or prefix[boundary - 1] == "_"):
                    return any(resolved == base or base in resolved.parents for base in cls._SANDBOX_SCRATCH_ROOTS)
        return False

    HOST_DENIED_ROOTS = (
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/var",
        "/opt",
        "/root",
        "/home",
        "/Users",
        "/Volumes",
        "/mnt",
        "/srv",
        "/Library",
        "/Applications",
        "/tmp",
        "/private/tmp",
        "/private/etc",
        "/private/var",
        "/proc",
        "/sys",
    )

    @classmethod
    def is_control_plane_path(cls, path: Path | str, *, workspace_root: Path | None = None) -> bool:
        """Return True if path targets a protected repository control plane file or directory."""
        return _is_control_plane_path(cls, path, workspace_root=workspace_root)

    @classmethod
    def detect_command_control_plane_tamper(
        cls,
        workspace_root: Path,
        argv: Sequence[str] | None,
    ) -> str | None:
        """Detect shell commands that attempt to write, modify, or delete control plane paths."""
        return _detect_command_control_plane_tamper(cls, workspace_root, argv)

    @classmethod
    def _denied_host_root(cls, resolved: Path) -> bool:
        """True when a resolved path names host system/user state outside any workspace."""
        text = resolved.as_posix()
        for denied in cls.HOST_DENIED_ROOTS:
            if text == denied or text.startswith(denied + "/"):
                return True
        return False

    @classmethod
    def write_text(cls, workspace_root: Path, relative_path: str, content: str) -> dict[str, str]:
        target = cls.resolve_target(workspace_root, relative_path)
        root, relative = _write_anchor(workspace_root, target)
        scope = current_mutation_scope()
        data = content.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        with _write_parent_fd(root, relative, allow_missing=True) as staging_fd:
            temp_name: str | None = None
            try:
                with scope.commit() if scope is not None else nullcontext():
                    name = f".onecode-tmp-{os.urandom(4).hex()}-{os.urandom(12).hex()}"
                    file_fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=staging_fd)
                    temp_name = name
                    if scope is not None:
                        scope.track_temporary(staging_fd, name)
                with os.fdopen(file_fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                    _verify_staged_digest(handle.fileno(), digest)
                    with scope.commit() if scope is not None else nullcontext():
                        cls.resolve_target(workspace_root, relative_path)
                        _publish_staged_text(root, relative, staging_fd, name, handle.fileno())
                        if scope is not None:
                            scope.forget_temporary(staging_fd, name)
                        temp_name = None
                        record_committed_write(root, relative.as_posix(), data, digest)
            finally:
                if temp_name is not None:
                    try:
                        os.unlink(temp_name, dir_fd=staging_fd)
                    except OSError:
                        pass
                    if scope is not None:
                        scope.forget_temporary(staging_fd, temp_name)

        return {"path": str(target), "sha256": digest}

    @classmethod
    def discard_interrupted_writes(cls, workspace_root: Path, interrupted: Sequence[str] | None = None) -> list[str]:
        """Remove interrupted atomic-write temporaries.

        Only files named by the caller are removed. A name-shape sweep used to
        run here and deleted any user file matching ``.name.XXXXXXXX`` (notes,
        editor swap files), so cleanup is now driven by the recorded paths.
        """
        root = workspace_root.resolve()
        removed: list[str] = []
        if not root.is_dir():
            return removed
        if interrupted is None:
            # No caller-supplied list: sweep only files that carry the OneCode
            # temp marker, never arbitrary dotfiles.
            interrupted = [
                path.relative_to(root).as_posix()
                for path in root.rglob(".onecode-tmp-*")
                if path.is_file()
            ]
        for relative in interrupted:
            candidate = root / relative
            if _INTERRUPTED_WRITE.match(candidate.name) is None:
                continue
            try:
                candidate.resolve().relative_to(root)
            except (OSError, ValueError):
                continue
            try:
                with _write_parent_fd(root, candidate.relative_to(root)) as parent_fd:
                    info = os.stat(candidate.name, dir_fd=parent_fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    os.unlink(candidate.name, dir_fd=parent_fd)
            except (OSError, ValueError):
                continue
            removed.append(candidate.relative_to(root).as_posix())
        return removed

    @classmethod
    def resolve_target(cls, workspace_root: Path, relative_path: str) -> Path:
        requested = cls._requested_relative_path(relative_path)
        if not requested.parts:
            raise PathGuardError("path must not be empty")
        cls._reject_lexical_controls(requested)
        root = workspace_root.resolve()
        cls._reject_symlinks(root, requested)
        target = (root / requested).resolve()
        try:
            resolved_relative = target.relative_to(root)
        except ValueError as exc:
            raise PathGuardError("path escapes workspace root") from exc
        cls._reject_lexical_controls(resolved_relative)
        return target

    @staticmethod
    def normalize_read_probe(relative_path: str) -> str:
        """Drop one leading slash so `/app/export.py` stays inside the workspace."""
        if not isinstance(relative_path, str) or not relative_path.startswith("/"):
            return relative_path
        stripped = relative_path.lstrip("/")
        if stripped == "" or ".." in Path(stripped).parts or Path(stripped).is_absolute():
            return relative_path
        return stripped

    @classmethod
    def resolve_read_target(cls, workspace_root: Path, relative_path: str) -> Path:
        root, relative_path = _read_path_coordinates(workspace_root, relative_path)
        # Absolute paths outside either root retain the legacy workspace alias.
        requested = cls._requested_relative_path(cls.normalize_read_probe(relative_path))
        if cls.is_sensitive_read_path(requested):
            raise PathGuardError("sensitive paths are not readable")

        target = (root / requested).resolve()
        try:
            resolved_relative = target.relative_to(root)
        except ValueError as exc:
            raise PathGuardError("path escapes workspace root") from exc
        if cls.is_sensitive_read_path(resolved_relative):
            raise PathGuardError("sensitive paths are not readable")
        return target

    @classmethod
    def open_read_target(cls, workspace_root: Path, relative_path: str) -> BinaryIO:
        """Open a validated read target and return a binary handle.

        ``resolve_read_target`` returns a path, so a concurrent process could
        swap the file for a symlink between the check and the caller's
        ``open``. Opening here with ``O_NOFOLLOW`` and re-validating the opened
        descriptor with ``fstat`` removes that window: the handle is bound to
        the inode that passed the checks.
        """
        target = cls.resolve_read_target(workspace_root, relative_path)
        return cls.open_contained(target, workspace_root.resolve())

    @classmethod
    def open_contained(cls, target: Path, root: Path) -> BinaryIO:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            descriptor = os.open(target, flags)
        except OSError as exc:
            raise PathGuardError(f"read target cannot be opened safely: {exc}") from exc
        try:
            stat_result = os.fstat(descriptor)
            if not stat.S_ISREG(stat_result.st_mode):
                raise PathGuardError("read target must be a regular file")
            if stat_result.st_nlink > 1:
                raise PathGuardError("hardlinked read targets are not allowed")
            if hasattr(os, "set_blocking"):
                try:
                    os.set_blocking(descriptor, True)
                except OSError:
                    pass
            cls._verify_open_descriptor(descriptor, root, target)
        except BaseException:
            os.close(descriptor)
            raise
        return os.fdopen(descriptor, "rb")

    @staticmethod
    def _verify_open_descriptor(descriptor: int, root: Path, fallback: Path) -> None:
        """Confirm the opened descriptor still names a path inside ``root``."""
        resolved: Path | None = None
        proc_fd = Path(f"/proc/self/fd/{descriptor}")
        try:
            if proc_fd.is_symlink():
                resolved = Path(os.readlink(proc_fd)).resolve()
        except OSError:
            resolved = None
        if resolved is None and sys.platform == "darwin":
            try:
                import fcntl

                raw = fcntl.fcntl(descriptor, 50, b"\0" * 1024)  # F_GETPATH
                candidate = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
                if candidate:
                    resolved = Path(candidate).resolve()
            except (OSError, ValueError):
                resolved = None
        if resolved is None:
            resolved = fallback.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise PathGuardError("read target escapes workspace root") from exc

    @staticmethod
    def resolve_contained(root: Path, candidate: str | Path) -> Path:
        if not isinstance(candidate, (str, Path)) or str(candidate) == "":
            raise PathGuardError("path must be a non-empty string")
        root_resolved = root.resolve()
        raw = Path(candidate)
        target = raw if raw.is_absolute() else root_resolved / raw
        resolved = target.resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise PathGuardError("path escapes evidence root") from exc
        return resolved

    REPO_CONTROL_DIRS = frozenset({".git", ".onecode"})
    SENSITIVE_DIRECTORY_NAMES = frozenset({
        ".git", ".onecode", ".env", ".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker"
    })
    SENSITIVE_SECRET_FILENAMES = frozenset({
        "id_rsa", "id_ecdsa", "id_ed25519", "id_dsa",
        "id_ed25519_sk", "id_ecdsa_sk",
        "credentials", "known_hosts", "authorized_keys",
        "secring.gpg", "trustdb.gpg",
    })
    SENSITIVE_SECRET_EXTENSIONS = frozenset({
        ".pem", ".key", ".pkcs12", ".pfx", ".p12"
    })
    _NON_SECRET_SCAN_SKIP_DIRS = frozenset({
        "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".ruff_cache",
        "target", "build", "dist", "vendor", ".tox", ".nox", ".cargo",
    })
    _SEARCH_VALUE_FLAGS = frozenset({
        "-e", "--regexp", "-m", "--max-count", "-A", "--after-context",
        "-B", "--before-context", "-C", "--context", "-g", "--glob",
        "-t", "--type", "-T", "--type-not", "--exclude", "--exclude-dir",
        "--include", "-f", "--file",
        "--color", "--colour", "--max-depth", "--max-filesize", "--encoding",
        "--engine", "-j", "--threads", "-d", "--directories", "-D", "--devices",
        "--label", "--sort", "--sortr", "--path-separator",
    })

    @classmethod
    def _matches_sensitive_path(cls, path: Path | str, *, include_repo_control_dirs: bool) -> bool:
        p = Path(path) if isinstance(path, str) else path
        parts = [part.casefold() for part in p.parts]
        dir_names = (
            cls.SENSITIVE_DIRECTORY_NAMES
            if include_repo_control_dirs
            else (cls.SENSITIVE_DIRECTORY_NAMES - cls.REPO_CONTROL_DIRS)
        )
        for part in parts:
            if part in dir_names:
                return True
            if part.startswith(".env.") and not part.endswith((".example", ".sample", ".template")):
                return True
        if parts:
            filename = parts[-1]
            if filename in cls.SENSITIVE_SECRET_FILENAMES:
                return True
            if filename == "config" and ".git" in parts:
                return True
            if any(filename.endswith(ext) for ext in cls.SENSITIVE_SECRET_EXTENSIONS):
                return True
            if filename.startswith("id_") and any(k in filename for k in ("rsa", "ed25519", "ecdsa", "dsa")):
                return True
            if any(k in filename for k in ("secret", "private", "credential")) and any(ext in filename for ext in (".key", ".pem", ".token", ".json", ".txt")):
                if "test" not in filename and "example" not in filename:
                    return True
        return False

    @classmethod
    def is_sensitive_read_path(cls, path: Path | str) -> bool:
        return cls._matches_sensitive_path(path, include_repo_control_dirs=True)

    @classmethod
    def is_secret_read_path(cls, path: Path | str) -> bool:
        """Return True for credential/secret paths while ignoring .git and .onecode."""
        return cls._matches_sensitive_path(path, include_repo_control_dirs=False)

    @classmethod
    def find_sensitive_paths(
        cls,
        workspace_root: Path,
        *,
        scan_root: Path | None = None,
        exclude_repo_control_dirs: bool = True,
        max_entries: int = 5_000,
        max_depth: int = 6,
        max_matches: int = 128,
    ) -> tuple[list[Path], list[Path]]:
        """Bounded BFS discovering sensitive secret dirs and files inside a workspace."""
        checker = cls.is_secret_read_path if exclude_repo_control_dirs else cls.is_sensitive_read_path
        return _scan_sensitive_paths(
            workspace_root,
            checker=checker,
            scan_root=scan_root,
            exclude_repo_control_dirs=exclude_repo_control_dirs,
            max_entries=max_entries,
            max_depth=max_depth,
            max_matches=max_matches,
        )

    @classmethod
    def detect_command_sensitive_read(
        cls,
        workspace_root: Path,
        argv: Sequence[str] | None,
        *,
        check_recursive: bool = True,
    ) -> str | None:
        """Detect shell commands that attempt to read sensitive secrets (e.g. .env, .ssh, private keys)."""
        return _detect_command_sensitive_read(
            cls,
            workspace_root,
            argv,
            check_recursive=check_recursive,
        )

    @classmethod
    def _requested_relative_path(cls, relative_path: str) -> Path:
        if not isinstance(relative_path, str) or relative_path == "":
            raise PathGuardError("path must be a non-empty relative string")
        if "\x00" in relative_path:
            raise PathGuardError("path contains a null byte")
        if len(relative_path) > 4_096:
            raise PathGuardError("path is too long")
        requested = Path(relative_path)
        if requested.is_absolute():
            raise PathGuardError("absolute paths are not allowed")
        if not requested.parts and relative_path not in {".", "./"}:
            raise PathGuardError("path must not be empty")
        return requested

    @classmethod
    def _reject_lexical_controls(cls, path: Path) -> None:
        folded = tuple(part.casefold() for part in path.parts)
        if ".." in path.parts:
            raise PathGuardError("path traversal is not allowed")
        if ".git" in folded:
            raise PathGuardError("paths under .git are not allowed")
        if ".github" in folded:
            raise PathGuardError("github automation writes are not allowed")
        if ".onecode" in folded:
            raise PathGuardError("paths under .onecode are not allowed")
        denied_root = {name.casefold() for name in cls.DENIED_ROOT_FILES | cls.DENIED_EXECUTABLE_ROOT_FILES}
        shadow_names = {"unittest.py", "pytest.py", "conftest.py", "sitecustomize.py", "usercustomize.py"}
        if folded[-1] in shadow_names:
            raise PathGuardError("shadow module writes are not allowed")
        if len(folded) == 1 and (folded[0] in denied_root or folded[0].startswith(".env.")):
            raise PathGuardError("root configuration writes are not allowed")

    @staticmethod
    def _reject_symlinks(root: Path, requested: Path) -> None:
        current = root
        for part in requested.parts:
            current = current / part
            if current.is_symlink():
                raise PathGuardError("symlink paths are not allowed")


def _scan_sensitive_paths(
    workspace_root: Path,
    *,
    checker: Any,
    scan_root: Path | None,
    exclude_repo_control_dirs: bool,
    max_entries: int,
    max_depth: int,
    max_matches: int,
) -> tuple[list[Path], list[Path]]:
    root = workspace_root.resolve()
    start = (scan_root or root).resolve()
    if not start.is_dir():
        return [], []
    try:
        start.relative_to(root)
    except ValueError:
        return [], []

    sensitive_dirs: list[Path] = []
    sensitive_files: list[Path] = []
    queue: list[tuple[Path, int]] = [(start, 0)]
    scanned = 0
    while queue and scanned < max_entries and (len(sensitive_dirs) + len(sensitive_files)) < max_matches:
        cur_dir, depth = queue.pop(0)
        try:
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            scanned += 1
            if scanned > max_entries or (len(sensitive_dirs) + len(sensitive_files)) >= max_matches:
                break
            if entry.is_symlink():
                continue
            if exclude_repo_control_dirs and entry.name in PathGuard.REPO_CONTROL_DIRS:
                continue
            if entry.name in PathGuard._NON_SECRET_SCAN_SKIP_DIRS:
                continue
            candidate = Path(entry.path)
            try:
                rel = candidate.relative_to(root)
            except ValueError:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if checker(rel):
                        sensitive_dirs.append(rel)
                    elif depth < max_depth:
                        queue.append((candidate, depth + 1))
                elif entry.is_file(follow_symlinks=False) and checker(rel):
                    sensitive_files.append(rel)
            except OSError:
                continue
    return sorted(sensitive_dirs), sorted(sensitive_files)


def _extract_recursive_search_targets(verb: str, args: list[str]) -> tuple[bool, list[str]]:
    if verb in {"find", "fd"}:
        targets = [t for t in args if t not in {"!", "(", ")"} and not t.startswith("-")]
        if verb == "fd":
            return True, ["."]
        return True, targets or ["."]
    if verb not in {"grep", "egrep", "fgrep", "rg", "ag"}:
        return False, []
    recursive = verb in {"rg", "ag"}
    has_explicit_pattern = verb in {"rg", "ag"} and "--files" in args
    positionals: list[str] = []
    skip_next = False
    end_of_options = False
    for tok in args:
        if skip_next:
            skip_next = False
            continue
        if end_of_options:
            positionals.append(tok)
            continue
        if tok == "--":
            end_of_options = True
            continue
        if tok == "--files":
            has_explicit_pattern = True
            continue
        if tok in PathGuard._SEARCH_VALUE_FLAGS or (tok == "-E" and verb in {"rg", "ag"}):
            if tok in {"-e", "--regexp"}:
                has_explicit_pattern = True
            skip_next = True
            continue
        if tok.startswith("--regexp=") or tok.startswith("-e="):
            has_explicit_pattern = True
            continue
        if tok.startswith("-e") and len(tok) > 2 and not tok.startswith("--"):
            has_explicit_pattern = True
            continue
        if tok in {"-r", "-R", "--recursive", "--dereference-recursive"} or (
            tok.startswith("-") and not tok.startswith("--") and ("r" in tok[1:] or "R" in tok[1:])
        ):
            recursive = True
            continue
        if tok.startswith("-"):
            continue
        positionals.append(tok)
    if not recursive:
        return False, []
    if not has_explicit_pattern and positionals:
        positionals = positionals[1:]
    return True, positionals or ["."]


def _unwrap_command_wrappers(tokens: list[str]) -> list[str]:
    cur = list(tokens)
    while cur:
        cmd = posixpath.basename(cur[0].lower())
        if cmd in {"env", "nice", "nohup", "time"}:
            cur = cur[1:]
            while cur and (cur[0].startswith("-") or "=" in cur[0]):
                cur = cur[1:]
        elif cmd == "timeout":
            cur = cur[1:]
            while cur and cur[0].startswith("-"):
                cur = cur[1:]
            if cur and (cur[0].isdigit() or cur[0].rstrip("smhd").isdigit()):
                cur = cur[1:]
        elif cmd in {"bash", "sh"} and len(cur) >= 3 and cur[1] in {"-c", "-lc", "-cl"}:
            inner = cur[2]
            try:
                cur = shlex.split(inner)
            except ValueError:
                cur = inner.split()
        else:
            break
    return cur


def _detect_recursive_sensitive_read(cls: type[PathGuard], workspace_root: Path, sub_tokens: list[str]) -> str | None:
    unwrapped = _unwrap_command_wrappers(sub_tokens)
    if not unwrapped:
        return None
    verb = posixpath.basename(unwrapped[0].lower())
    is_recursive, targets = _extract_recursive_search_targets(verb, unwrapped[1:])
    if not is_recursive or not workspace_root.is_dir():
        return None
    root = workspace_root.resolve()
    for target in targets:
        clean = target.removeprefix("/workspace/").removeprefix("./") or "."
        candidate = (root / clean).resolve()
        if cls.is_sensitive_read_path(Path(clean)):
            return f"Recursive search '{verb}' over '{target}' exposes protected sensitive path '{clean}'"
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if not candidate.is_dir():
            continue
        s_dirs, s_files = cls.find_sensitive_paths(
            root, scan_root=candidate, exclude_repo_control_dirs=True, max_matches=1
        )
        if s_dirs or s_files:
            hit = (s_files[0] if s_files else s_dirs[0]).as_posix()
            return f"Recursive search '{verb}' over '{target}' exposes protected sensitive path '{hit}'"
    return None


def _split_shell_segments(cmd_str: str) -> list[str]:
    """Split shell command on unquoted separators outside $(...) command substitution."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    subst_depth = 0
    idx = 0
    length = len(cmd_str)
    while idx < length:
        ch = cmd_str[idx]
        if escaped:
            buf.append(ch)
            escaped = False
            idx += 1
            continue
        if ch == "\\" and quote != "'":
            buf.append(ch)
            escaped = True
            idx += 1
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            elif quote == '"' and ch == "$" and idx + 1 < length and cmd_str[idx + 1] == "(":
                subst_depth += 1
                buf.append("(")
                idx += 2
                continue
            elif quote == '"' and subst_depth > 0 and ch == ")":
                subst_depth -= 1
            elif quote == '"' and subst_depth > 0 and ch in {";", "&", "|", "\n"}:
                buf.pop()
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                idx += 1
                continue
            idx += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            idx += 1
            continue
        if ch in {";", "&", "|", "\n"}:
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            idx += 1
            continue
        buf.append(ch)
        idx += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _is_control_plane_path(
    cls: type[PathGuard],
    path: Path | str,
    *,
    workspace_root: Path | None = None,
) -> bool:
    if not path:
        return False
    raw = str(path).strip().strip('"\'').replace("\\", "/")
    if not raw:
        return False
    if raw.startswith("/"):
        norm = posixpath.normpath(raw)
        normalized = norm
        if workspace_root is not None:
            root_candidates = [workspace_root.as_posix().rstrip("/")]
            try:
                resolved_root = workspace_root.resolve().as_posix().rstrip("/")
                if resolved_root not in root_candidates:
                    root_candidates.append(resolved_root)
            except OSError:
                pass
            for root_prefix in root_candidates:
                if root_prefix and norm == root_prefix:
                    return False
                if root_prefix and norm.startswith(root_prefix + "/"):
                    normalized = norm[len(root_prefix) + 1 :]
                    break
        if normalized.startswith("/"):
            if normalized == "/workspace":
                return False
            if normalized.startswith("/workspace/"):
                normalized = normalized[len("/workspace/") :]
    else:
        normalized = raw.removeprefix("./").rstrip("/")
    normalized = normalized.removeprefix("./").rstrip("/")
    if not normalized:
        return False
    parts = [p.casefold() for p in normalized.split("/") if p and p != "."]
    if not parts:
        return False
    if any(d in parts for d in cls.DENIED_DIRECTORIES):
        return True
    denied_root = {name.casefold() for name in cls.DENIED_ROOT_FILES | cls.DENIED_EXECUTABLE_ROOT_FILES}
    shadow_names = {"unittest.py", "pytest.py", "conftest.py", "sitecustomize.py", "usercustomize.py"}
    if parts[-1] in shadow_names:
        return True
    if len(parts) == 1 and (parts[0] in denied_root or parts[0].startswith(".env.")):
        return True
    return False


def _detect_command_control_plane_tamper(
    cls: type[PathGuard],
    workspace_root: Path,
    argv: Sequence[str] | None,
) -> str | None:
    if not argv:
        return None
    parts = [str(p) for p in argv]
    mutating_verbs = frozenset({"rm", "unlink", "truncate", "shred", "touch", "cp", "mv", "install", "chmod", "sed", "tee"})
    shell_exe = posixpath.basename(parts[0]).lower()
    is_shell = len(parts) >= 3 and shell_exe in {"bash", "sh", "zsh", "dash"} and parts[1] in {"-c", "-lc", "-cl"}
    if is_shell:
        cmd_str = parts[2]
        for match in re.finditer(
            r"(?:>>?|tee\s+(?:-[a-z0-9-]+\s+)*)\s*(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s;|<>&\"']+))",
            cmd_str,
        ):
            clean_target = (match.group(1) or match.group(2) or match.group(3)).strip()
            if cls.is_control_plane_path(clean_target, workspace_root=workspace_root):
                return f"Shell redirection targets protected control plane path '{clean_target}'"
        for sub_clean in (sub.strip() for sub in re.split(r"[;&|\n]+", cmd_str) if sub.strip()):
            sub_tokens = [t.strip().strip('"\'') for t in sub_clean.split() if t.strip()]
            if not sub_tokens:
                continue
            verb = posixpath.basename(sub_tokens[0].lower())
            if verb in mutating_verbs:
                if verb == "sed" and not any(tok.startswith(("-i", "--in-place")) for tok in sub_tokens[1:]):
                    continue
                for tok in sub_tokens[1:]:
                    if not tok.startswith("-") and cls.is_control_plane_path(tok, workspace_root=workspace_root):
                        return f"Command '{verb}' targets protected control plane path '{tok}'"
        if any(head in cmd_str for head in ("python", "node", "ruby", "perl")):
            for candidate in re.findall(r"['\"]([A-Za-z0-9_./\\-]+)['\"]", cmd_str):
                if cls.is_control_plane_path(candidate, workspace_root=workspace_root) and re.search(r"\b(open|write|unlink|remove|rmtree|truncate)\b", cmd_str):
                    return f"Script execution targets protected control plane path '{candidate}'"
        return None

    unwrapped = _unwrap_command_wrappers(parts)
    while unwrapped and posixpath.basename(unwrapped[0].lower()) == "sudo":
        unwrapped = unwrapped[1:]
        while unwrapped and unwrapped[0].startswith("-"):
            unwrapped = unwrapped[1:]
    if not unwrapped:
        return None
    verb = posixpath.basename(unwrapped[0].lower())
    if verb in mutating_verbs:
        if verb != "sed" or any(tok.startswith(("-i", "--in-place")) for tok in unwrapped[1:]):
            for tok in unwrapped[1:]:
                if not tok.startswith("-") and cls.is_control_plane_path(tok, workspace_root=workspace_root):
                    return f"Command '{verb}' targets protected control plane path '{tok}'"
    if (
        re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?|node|nodejs|ruby|perl", verb)
        and any(
            flag in {"-c", "-e", "--eval"}
            or flag.startswith(("-c", "-e", "--eval="))
            for flag in unwrapped[1:]
        )
    ):
        script_text = " ".join(unwrapped[1:])
        for candidate in re.findall(r"['\"]([A-Za-z0-9_./\\-]+)['\"]", script_text):
            if cls.is_control_plane_path(candidate, workspace_root=workspace_root) and re.search(r"\b(open|write|unlink|remove|rmtree|truncate)\b", script_text):
                return f"Script execution targets protected control plane path '{candidate}'"
    return None


def _detect_command_sensitive_read(
    cls: type[PathGuard],
    workspace_root: Path,
    argv: Sequence[str] | None,
    *,
    check_recursive: bool = True,
) -> str | None:
    if not argv:
        return None
    parts = list(argv)
    if len(parts) >= 3 and parts[0] in {"bash", "sh", "/bin/bash", "/bin/sh"} and parts[1] in {"-c", "-lc", "-cl"}:
        cmd_str = str(parts[2])
    else:
        cmd_str = " ".join(str(p) for p in parts)

    for match in re.finditer(r"<\s*(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s;|<>&\"']+))", cmd_str):
        clean = (match.group(1) or match.group(2) or match.group(3)).strip()
        if cls.is_sensitive_read_path(Path(clean)):
            return f"Input redirection reads protected sensitive path '{clean}'"

    for sub_clean in _split_shell_segments(cmd_str):
        sub_tokens = [t.strip().strip('"\'`()') for t in sub_clean.split() if t.strip()]
        if not sub_tokens:
            continue
        try:
            search_tokens = shlex.split(sub_clean)
        except ValueError:
            search_tokens = sub_tokens
        unwrapped = _unwrap_command_wrappers(sub_tokens)
        all_tokens = list(dict.fromkeys(sub_tokens + unwrapped))
        for tok in all_tokens:
            if tok.startswith("-") and not (tok.startswith("--file=") or tok.startswith("-f=")):
                continue
            clean_tok = tok.split("=", 1)[1] if "=" in tok and tok.startswith("-") else tok
            clean_tok = clean_tok.strip('"\'`()').removeprefix("./").rstrip("/")
            if not clean_tok:
                continue
            if ":" in clean_tok and not clean_tok.startswith("http:") and not clean_tok.startswith("https:"):
                after_colon = clean_tok.split(":", 1)[1]
                if cls.is_sensitive_read_path(Path(after_colon)):
                    return f"Command references protected sensitive path '{clean_tok}'"
            norm_tok = clean_tok.removeprefix("/workspace/").removeprefix("/")
            if cls.is_sensitive_read_path(Path(clean_tok)) or cls.is_sensitive_read_path(Path(norm_tok)):
                return f"Command references protected sensitive path '{clean_tok}'"
        if check_recursive:
            recursive_hit = _detect_recursive_sensitive_read(cls, workspace_root, search_tokens)
            if recursive_hit:
                return recursive_hit

    return None

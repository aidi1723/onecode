"""Hash-only revision binding for declared verifier workspace inputs.

Hidden paths and sensitive names are inputs, but their contents never leave this
module. Dependency environments, generated caches and OneCode evidence are not
covered: this is a bounded local-input revision, not an environment attestation.
"""
import hashlib
import os
from pathlib import Path
import stat

from onecode.kernel.path_guard import PathGuard, PathGuardError

MAX_SNAPSHOT_ENTRIES = 100_000
MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024
MAX_SNAPSHOT_DEPTH = 128
_EXCLUDED_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", ".tox", ".nox", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".pnpm-store", ".next", ".nuxt", ".turbo", ".cache",
})
_EXCLUDED_CARGO_SUBDIRS = frozenset({"registry", "git", "bin"})
_EVIDENCE_DIRS = frozenset({
    ".onecode/runs", ".onecode/run-ids", ".onecode/subagents", ".onecode/profile-registry",
})
_EVIDENCE_FILES = frozenset({
    ".onecode/global-ledger.jsonl", ".onecode/global_wal.jsonl", ".onecode/memory.jsonl",
    ".onecode/global-ledger.lock",
})


def _excluded(relative: str, *, exclude_rust_target: bool = False) -> bool:
    name = relative.rsplit("/", 1)[-1]
    if exclude_rust_target and name == "target":
        return True
    parts = relative.split("/")
    for idx, part in enumerate(parts[:-1]):
        if part == ".cargo" and parts[idx + 1] in _EXCLUDED_CARGO_SUBDIRS:
            return True
    rotated_wal = (relative.startswith('.onecode/global-ledger.') and relative.endswith('.jsonl')
                   and relative.removeprefix('.onecode/global-ledger.').removesuffix('.jsonl').isdigit())
    return (name in _EXCLUDED_DIRS or relative in _EVIDENCE_DIRS or relative in _EVIDENCE_FILES or rotated_wal
            or name.endswith((".pyc", ".pyo")))


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _entries(descriptor: int, relative: str, budget: list[int], *, count: bool,
             exclude_rust_target: bool = False) -> dict[str, os.stat_result]:
    entries = {}
    scanned = 0
    raw_entries: list[os.DirEntry[str]] = []
    with os.scandir(descriptor) as iterator:
        for entry in iterator:
            scanned += 1
            if count:
                budget[0] += 1
            if scanned > MAX_SNAPSHOT_ENTRIES or budget[0] > MAX_SNAPSHOT_ENTRIES:
                raise PathGuardError("verifier input entry limit exceeded")
            raw_entries.append(entry)
    dir_has_cargo = exclude_rust_target or any(entry.name == "Cargo.toml" for entry in raw_entries)
    for entry in raw_entries:
        child = f"{relative}/{entry.name}" if relative else entry.name
        if not _excluded(child, exclude_rust_target=dir_has_cargo):
            entries[entry.name] = entry.stat(follow_symlinks=False)
    return entries


def _hash_file(parent_fd: int, name: str, expected: os.stat_result, root: Path,
               relative: str, budget: list[int]) -> str:
    descriptor = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise PathGuardError(f"verifier input must be a regular non-hardlinked file: {relative}")
        if _identity(opened) != _identity(expected):
            raise PathGuardError("verifier input changed while opening")
        PathGuard._verify_open_descriptor(descriptor, root, root / relative)
        if budget[1] + opened.st_size > MAX_SNAPSHOT_BYTES:
            raise PathGuardError("verifier input byte limit exceeded")
        digest = hashlib.sha256()
        while chunk := os.read(descriptor, 1024 * 1024):
            budget[1] += len(chunk)
            if budget[1] > MAX_SNAPSHOT_BYTES:
                raise PathGuardError("verifier input byte limit exceeded")
            digest.update(chunk)
        PathGuard._verify_open_descriptor(descriptor, root, root / relative)
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if _identity(os.fstat(descriptor)) != _identity(opened) or _identity(current) != _identity(opened):
            raise PathGuardError("verifier input changed while hashing")
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def _walk_inputs(descriptor: int, root: Path, relative: str,
                 budget: list[int], result: dict[str, str], depth: int = 0,
                 *, exclude_rust_target: bool = False) -> None:
    if depth > MAX_SNAPSHOT_DEPTH:
        raise PathGuardError("verifier input depth limit exceeded")
    PathGuard._verify_open_descriptor(descriptor, root, root / relative)
    entries = _entries(descriptor, relative, budget, count=True, exclude_rust_target=exclude_rust_target)
    for name, expected in sorted(entries.items()):
        child = f"{relative}/{name}" if relative else name
        if stat.S_ISDIR(expected.st_mode):
            child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            try:
                if _identity(os.fstat(child_fd)) != _identity(expected):
                    raise PathGuardError("verifier input directory changed while opening")
                _walk_inputs(child_fd, root, child, budget, result, depth + 1,
                             exclude_rust_target=exclude_rust_target)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(expected.st_mode):
            result[child] = _hash_file(descriptor, name, expected, root, child, budget)
        else:
            raise PathGuardError(f"verifier input symlinks and special files are unsupported: {child}")
    after = _entries(descriptor, relative, budget, count=False, exclude_rust_target=exclude_rust_target)
    # Directories may gain excluded generated cache files while a check runs.
    # Included names, kinds and inodes must remain stable throughout this scan.
    signature = lambda rows: {name: ((info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))
                                    if stat.S_ISDIR(info.st_mode) else _identity(info))
                              for name, info in rows.items()}
    if signature(entries) != signature(after):
        raise PathGuardError("verifier input directory changed while scanning")
    PathGuard._verify_open_descriptor(descriptor, root, root / relative)


def snapshot_verifier_inputs(workspace: Path) -> dict[str, str]:
    """Return path-to-SHA256 inputs, or fail closed with ValueError/OSError.

    This trusted verifier helper hashes sensitive files without granting model
    file-read access. Callers must not put the manifest or file bytes in prompts.
    """
    root = workspace.resolve(strict=True)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        result: dict[str, str] = {}
        _walk_inputs(descriptor, root, "", [0, 0], result, exclude_rust_target=False)
        return result
    finally:
        os.close(descriptor)

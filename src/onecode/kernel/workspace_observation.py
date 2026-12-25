"""Bounded inventory and narrowly proven file-read observations."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
from typing import Any, Sequence

from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.symbol_locator import is_any_test_path

IGNORED_OBSERVATION_DIRS = frozenset({
    '.git', '.onecode', '__pycache__', '.venv', 'venv', 'env',
    '.pylibs', '.deps', 'site-packages', 'dist-packages',
    'node_modules', '.tox', '.nox', 'build', 'dist', 'target',
    '.pytest_cache', '.mypy_cache', '.ruff_cache', '.cargo',
})
_SOURCE_EXTENSIONS = ('.py', '.go', '.rs', '.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.json', '.c', '.cpp', '.h', '.sql', '.sh')


def bounded_workspace_manifest(workspace: Path, *, impl_limit: int = 16, test_limit: int = 6,
                               scan_limit: int = 400) -> dict[str, Any]:
    implementations: list[str] = []
    tests: list[str] = []
    scanned = 0
    truncated = False
    for root, dirs, names in os.walk(workspace):
        dirs[:] = sorted((name for name in dirs if name not in IGNORED_OBSERVATION_DIRS
                          and not name.startswith('.') and not (Path(root) / name).is_symlink()),
                         key=lambda name: (name not in {'tests', 'test', '__tests__', 'spec'}, name))
        for name in sorted(names, key=lambda name: (not is_any_test_path(name), name)):
            if name.startswith('.') or name.endswith(('.pyc', '.pyo')):
                continue
            if scanned >= scan_limit:
                truncated = True
                break
            scanned += 1
            path = Path(root) / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(workspace).as_posix()
            if is_any_test_path(relative, workspace=workspace):
                if not relative.endswith('__init__.py'):
                    tests.append(relative)
            else:
                implementations.append(relative)
        if truncated:
            break
    implementations.sort(key=lambda path: (not path.endswith(_SOURCE_EXTENSIONS), path))
    tests.sort()
    chosen = implementations[:impl_limit] + tests[:test_limit]
    details: dict[str, dict[str, Any]] = {}
    for relative in chosen:
        try:
            with PathGuard.open_read_target(workspace, relative) as handle:
                raw = handle.read(65537)
                size = os.fstat(handle.fileno()).st_size
            bounded = len(raw) > 65536
            sample = raw[:65536]
            lines = sample.count(b'\n') + (bool(sample) and not sample.endswith(b'\n'))
            details[relative] = {'bytes': size, 'lines': int(lines), 'lines_truncated': bounded}
        except (OSError, ValueError):
            details[relative] = {'bytes': None, 'lines': None, 'lines_truncated': True}
    return {'implementation': implementations[:impl_limit], 'tests': tests[:test_limit],
            'scan_truncated': truncated, 'listing_truncated': len(implementations) > impl_limit or len(tests) > test_limit,
            'test_presence': 'present' if tests else ('unknown' if truncated else 'absent'),
            'file_details': details}


def recognize_simple_read(command: Sequence[str]) -> tuple[str, int | None, int | None] | None:
    if not command:
        return None
    head = command[0]
    if head not in {'cat', '/bin/cat', '/usr/bin/cat', 'sed', '/bin/sed', '/usr/bin/sed'}:
        return None
    if Path(head).name == 'cat' and len(command) == 2 and not command[1].startswith('-'):
        return command[1], None, None
    if Path(head).name == 'sed' and len(command) == 4 and command[1] == '-n':
        match = re.fullmatch(r'([1-9]\d*)(?:,([1-9]\d*))?p', command[2])
        if match and not command[3].startswith('-'):
            first, last = int(match[1]), int(match[2] or match[1])
            if first <= last:
                return command[3], first, last
    return None


def observe_simple_read_result(workspace: Path, command: Sequence[str], stdout: str) -> dict[str, Any] | None:
    """Attest only literal cat/sed output equal to a bounded, current file snapshot."""
    request = recognize_simple_read(command)
    if request is None:
        return None
    relative, first, last = request
    try:
        target = PathGuard.resolve_read_target(workspace, relative)
        with PathGuard.open_read_target(workspace, relative) as handle:
            raw = handle.read(100001)
        if len(raw) > 100000:
            return None
        text = raw.decode('utf-8')
        lines = text.splitlines(keepends=True)
        start, end = first or 1, min(last or len(lines), len(lines))
        expected = text if first is None else ''.join(lines[start-1:end])
        if expected != stdout or start > end:
            return None
        canonical = target.relative_to(workspace.resolve()).as_posix()
        excerpt = f'## {canonical} (lines {start}-{end} of {len(lines)})\n' + '\n'.join(
            f'{index:4d} | {line.rstrip(chr(10)).rstrip(chr(13))}'
            for index, line in enumerate(lines[start-1:end], start))
        return {'path': canonical, 'content_sha256': hashlib.sha256(raw).hexdigest(),
                'start_line': start, 'end_line': end, 'total_lines': len(lines), 'output': excerpt}
    except (OSError, UnicodeError, ValueError, PathGuardError):
        return None

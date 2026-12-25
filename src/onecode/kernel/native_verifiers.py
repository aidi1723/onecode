"""Shell-free explicit native test selections; counts remain observed evidence."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
import sys
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:
    from onecode.kernel.verifier import VerifierSpec


def native_test_runner(command: Sequence[str]) -> tuple[str, list[str]] | None:
    if not command:
        return None
    if command[0] in {'pytest', 'py.test'}:
        return 'pytest', list(command[1:])
    if command[0] in {'python', 'python3'} or re.fullmatch(r'python3\.\d+', PurePosixPath(command[0]).name):
        if list(command[1:3]) == ['-m', 'pytest']:
            return 'pytest', list(command[3:])
    if command[0] in {'cargo', 'go', 'npm'} and list(command[1:2]) == ['test']:
        return command[0], list(command[2:])
    if command[0] == 'node' and list(command[1:2]) == ['--test']:
        return 'node', list(command[2:])
    return None


def _local_target(value: str) -> bool:
    return (bool(value) and not value.startswith(('-', '/', '~')) and '..' not in PurePosixPath(value).parts
            and not any(char in value for char in '\\;$`\n\r'))


def native_verifier_allowed(command: Sequence[str]) -> bool:
    parsed = native_test_runner(command)
    if parsed is None:
        return False
    runner, args = parsed
    if runner == 'pytest':
        from onecode.kernel.verifier import _python_executable_allowed

        if command[0] not in {'pytest', 'py.test'} and not _python_executable_allowed(command[0]):
            return False
        index = 0
        while index < len(args):
            value = args[index]
            if value in {'-q', '-v', '--disable-warnings', '--strict-markers', '--strict-config'}:
                index += 1
                continue
            if value in {'-k', '-m'} and index + 1 < len(args):
                if not re.fullmatch(r'[\w .()!<>=:+/-]+', args[index + 1]):
                    return False
                index += 2
                continue
            if not _local_target(value):
                return False
            index += 1
        return True
    if runner == 'node':
        return all(value in {'--test-only', '--test-force-exit'} or _local_target(value) for value in args)
    if runner == 'cargo':
        return all(value in {'--offline', '--locked', '--lib', '--bins', '--tests', '--all-targets', '--workspace', '-q', '-v'}
                   or (not value.startswith('-') and bool(re.fullmatch(r'[\w:.-]+', value))) for value in args)
    if runner == 'go':
        index = 0
        while index < len(args):
            value = args[index]
            if value in {'-json', '-v', '-count=1', '-race', '-short'}:
                index += 1
                continue
            if value == '-run' and index + 1 < len(args) and not any(c in args[index + 1] for c in '\n\r'):
                index += 2
                continue
            if not _local_target(value):
                return False
            index += 1
        return True
    return not args or args[0] == '--' and all(value in {'--runInBand', '--run', '--watch=false', '--ci', '--silent'}
                                             or _local_target(value) for value in args[1:])


def _bounded_read_text(workspace: Path, rel_path: str, *, limit: int = 65536) -> str:
    from onecode.kernel.path_guard import PathGuard, PathGuardError

    try:
        with PathGuard.open_read_target(workspace, rel_path) as handle:
            raw = handle.read(limit + 1)
    except (OSError, ValueError, PathGuardError):
        return ''
    if len(raw) > limit:
        return ''
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return ''


def _package_json_test_script(workspace: Path) -> str:
    if not (workspace / 'package.json').is_file():
        return ''
    raw = _bounded_read_text(workspace, 'package.json')
    if not raw:
        return ''
    try:
        data = json.loads(raw)
    except ValueError:
        return ''
    if not isinstance(data, dict):
        return ''
    scripts = data.get('scripts')
    if not isinstance(scripts, dict):
        return ''
    test_script = scripts.get('test')
    return test_script.strip() if isinstance(test_script, str) else ''


def detect_default_workspace_verifier(workspace: Path, *, timeout_ms: int = 60000) -> VerifierSpec | None:
    """Detect the narrowest default native verifier for a workspace without shell execution."""
    from onecode.kernel.terminal_prompt_projection import _detect_workspace_unittest_hint
    from onecode.kernel.verifier import VerifierSpec
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    if (workspace / 'tests').is_dir() and _detect_workspace_unittest_hint(workspace):
        return VerifierSpec(
            'python-unittest',
            [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'],
            '.',
            timeout_ms,
        )

    manifest = bounded_workspace_manifest(workspace, impl_limit=400, test_limit=16)
    tests = list(manifest.get('tests') or [])
    impls = list(manifest.get('implementation') or [])
    test_script = _package_json_test_script(workspace)

    if test_script.startswith('node --test') or any(
        rel.endswith(('.mjs', '.cjs', '.js')) and 'node:test' in _bounded_read_text(workspace, rel)
        for rel in tests
    ):
        return VerifierSpec('node-test', ['node', '--test'], '.', timeout_ms)

    if (workspace / 'Cargo.toml').is_file():
        has_rs_tests = any(rel.endswith('.rs') for rel in tests)
        has_inline_rs_tests = any(
            rel.startswith('src/') and rel.endswith('.rs')
            and any(marker in _bounded_read_text(workspace, rel) for marker in ('#[test]', '#[cfg(test)]'))
            for rel in impls
        )
        if has_rs_tests or has_inline_rs_tests:
            return VerifierSpec('cargo-test', ['cargo', 'test'], '.', timeout_ms)

    if (workspace / 'go.mod').is_file() and any(rel.endswith('_test.go') for rel in tests):
        return VerifierSpec('go-test', ['go', 'test', './...'], '.', timeout_ms)

    if test_script and 'no test specified' not in test_script.lower() and tests:
        return VerifierSpec('npm-test', ['npm', 'test'], '.', timeout_ms)

    return None


def native_completed_verdict(command: Sequence[str], code: int, stdout: str, stderr: str,
                             *, completion_token: str | None = None) -> tuple[str, str | None, str | None] | None:
    parsed = native_test_runner(command)
    if parsed is None:
        return None
    if code != 0:
        return 'failed', 'verifier_failed', 'command_failed'
    text = stdout + '\n' + stderr
    if re.search(r'(?im)(?:command not found|no module named|runner is unavailable|aborted|interrupted)', text):
        return 'failed', 'verifier_empty_or_aborted', 'command_failed'
    if re.search(r'(?m)(?:^|\s)(?:FAIL|FAILED|ERROR)(?:\s|:|$)', text):
        return 'failed', 'verifier_empty_or_aborted', 'command_failed'
    from onecode.kernel.terminal_prompt_projection import _parse_test_assertion_counts

    if parsed[0] == 'pytest':
        from onecode.kernel.native_pytest import pytest_completion_counts

        counts = pytest_completion_counts(stdout, stderr, code, completion_token)
    else:
        counts = _parse_test_assertion_counts(tuple(command), stdout, stderr, code)
    if counts is None or counts[1] == 0:
        return 'failed', 'verifier_empty_or_aborted', 'command_failed'
    if counts[0] != counts[1]:
        return 'failed', 'verifier_incomplete_tests', 'command_failed'
    return 'passed', None, None

"""Shell-free explicit native test selections; counts remain observed evidence."""
from __future__ import annotations

import json
import os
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
    if '/' in command[0] or '\\' in command[0]:
        from onecode.kernel.verifier import _python_executable_allowed

        is_python = _python_executable_allowed(command[0])
    else:
        is_python = command[0] in {'python', 'python3'} or bool(re.fullmatch(r'python3\.\d+', command[0]))
    if is_python and list(command[1:3]) == ['-m', 'pytest']:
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


_JS_TEST_EXTENSIONS = ('.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx')
_KNOWN_JS_TEST_RUNNERS = (
    'jest', 'vitest', 'mocha', 'ava', 'tap', 'uvu', 'jasmine', 'karma',
    'playwright', 'cypress', 'node --test', 'bun test', 'deno test',
)
_PYTHON_PROJECT_MARKERS = (
    'pyproject.toml', 'setup.py', 'setup.cfg', 'pytest.ini', 'tox.ini', 'manage.py',
)
_PYTEST_CONFIG_HEADER_RE = re.compile(r'(?im)^\s*\[(?:tool\.pytest(?:\.ini_options)?|pytest)\]')


def _has_python_project_markers(workspace: Path, tests: Sequence[str]) -> bool:
    if any((workspace / name).is_file() for name in _PYTHON_PROJECT_MARKERS):
        return True
    if (workspace / 'tests' / 'runtests.py').is_file():
        return True
    return any(rel.endswith('.py') for rel in tests)


def _has_custom_python_runner_config(workspace: Path) -> bool:
    if any(
        (workspace / rel).is_file()
        for rel in ('tests/runtests.py', 'tests/conftest.py', 'conftest.py', 'pytest.ini')
    ):
        return True
    for cfg in ('pyproject.toml', 'setup.cfg', 'tox.ini'):
        if (workspace / cfg).is_file() and _PYTEST_CONFIG_HEADER_RE.search(_bounded_read_text(workspace, cfg)):
            return True
    return False


def should_fallback_to_python_unittest(workspace: Path) -> bool:
    """Return True only when a blind `unittest discover -s tests` fallback is appropriate."""
    if not (workspace / 'tests').is_dir():
        return False
    if _has_custom_python_runner_config(workspace):
        return False
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    manifest = bounded_workspace_manifest(workspace, impl_limit=400, test_limit=16)
    if manifest['scan_truncated'] or manifest['listing_truncated']:
        return False
    tests = list(manifest.get('tests') or [])
    if tests and not any(rel.endswith('.py') for rel in tests):
        return False
    return True


def _bounded_has_rust_tests(workspace: Path, *, limit: int = 200) -> bool:
    from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS

    scanned = 0
    for current, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_OBSERVATION_DIRS and not d.startswith('.'))
        for name in sorted(files):
            if not name.endswith('.rs'):
                continue
            scanned += 1
            rel = (Path(current) / name).relative_to(workspace).as_posix()
            parts = rel.split('/')
            if 'tests' in parts[:-1] or name.endswith('_test.rs') or name == 'tests.rs':
                return True
            if 'src' in parts[:-1]:
                text = _bounded_read_text(workspace, rel)
                if '#[test]' in text or '#[cfg(test)]' in text:
                    return True
            if scanned >= limit:
                return False
    return False


def _bounded_has_go_tests(workspace: Path, *, limit: int = 200) -> bool:
    from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS

    scanned = 0
    for current, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_OBSERVATION_DIRS and not d.startswith('.'))
        for name in sorted(files):
            if name.endswith('_test.go'):
                return True
            scanned += 1
            if scanned >= limit:
                return False
    return False


def detect_default_workspace_verifier(workspace: Path, *, timeout_ms: int = 60000) -> VerifierSpec | None:
    """Detect the narrowest default native verifier for a workspace without shell execution."""
    from onecode.kernel.terminal_prompt_projection import _detect_workspace_unittest_hint
    from onecode.kernel.verifier import VerifierSpec
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    if (
        (workspace / 'tests').is_dir()
        and not _has_custom_python_runner_config(workspace)
        and _detect_workspace_unittest_hint(workspace)
    ):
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
    has_js_tests = any(rel.endswith(_JS_TEST_EXTENSIONS) for rel in tests)
    has_python_project = _has_python_project_markers(workspace, tests)

    has_node_test_files = any(
        rel.endswith(('.mjs', '.cjs', '.js')) and 'node:test' in _bounded_read_text(workspace, rel)
        for rel in tests
    )
    if has_node_test_files or (
        test_script.startswith('node --test') and (has_js_tests or not has_python_project)
    ):
        return VerifierSpec('node-test', ['node', '--test'], '.', timeout_ms)

    if (workspace / 'Cargo.toml').is_file():
        has_rs_tests = any(rel.endswith('.rs') for rel in tests)
        has_inline_rs_tests = any(
            (rel.startswith('src/') or '/src/' in rel) and rel.endswith('.rs')
            and any(marker in _bounded_read_text(workspace, rel) for marker in ('#[test]', '#[cfg(test)]'))
            for rel in impls
        )
        if has_rs_tests or has_inline_rs_tests or (
            manifest['scan_truncated'] and _bounded_has_rust_tests(workspace)
        ):
            return VerifierSpec('cargo-test', ['cargo', 'test'], '.', timeout_ms)

    if (workspace / 'go.mod').is_file() and (
        any(rel.endswith('_test.go') for rel in tests)
        or (manifest['scan_truncated'] and _bounded_has_go_tests(workspace))
    ):
        return VerifierSpec('go-test', ['go', 'test', './...'], '.', timeout_ms)

    lower_script = test_script.lower()
    if (
        test_script
        and 'no test specified' not in lower_script
        and (
            has_js_tests
            or (
                not has_python_project
                and any(runner in lower_script for runner in _KNOWN_JS_TEST_RUNNERS)
            )
        )
    ):
        return VerifierSpec('npm-test', ['npm', 'test'], '.', timeout_ms)

    return None


def guarded_go_test_command(command: Sequence[str]) -> list[str]:
    """Ensure declared or invoked `go test` emits structured JSON events with package identity."""
    parsed = native_test_runner(command)
    if parsed is None or parsed[0] != 'go':
        return list(command)
    args = parsed[1]
    scan = args[:args.index('--')] if '--' in args else args
    if '-v' in scan or '-json' in scan:
        return list(command)
    return [command[0], command[1], '-json', *command[2:]]


def _is_go_test_json_stream(stdout: str) -> bool:
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith('{'):
            continue
        try:
            item = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(item, dict) and 'Action' in item and 'Package' in item:
            return True
    return False


def native_completed_verdict(command: Sequence[str], code: int, stdout: str, stderr: str,
                             *, completion_token: str | None = None,
                             allow_skipped: bool = False) -> tuple[str, str | None, str | None] | None:
    parsed = native_test_runner(command)
    if parsed is None:
        return None
    if code != 0:
        return 'failed', 'verifier_failed', 'command_failed'
    from onecode.kernel.runner_counts import _strip_ansi
    from onecode.kernel.terminal_prompt_projection import _parse_test_assertion_counts
    from onecode.kernel.verifier import verifier_allows_skipped

    effective_allow_skipped = verifier_allows_skipped(allow_skipped)
    if parsed[0] == 'pytest':
        from onecode.kernel.native_pytest import pytest_completion_details

        details = pytest_completion_details(stdout, stderr, code, completion_token)
        if details is None or details[1] == 0:
            return 'failed', 'verifier_empty_or_aborted', 'command_failed'
        passed, selected, skipped, failed = details
        if failed > 0:
            return 'failed', 'verifier_failed', 'command_failed'
        if effective_allow_skipped:
            if passed > 0 and passed + skipped == selected:
                return 'passed', None, None
            return 'failed', 'verifier_incomplete_tests', 'command_failed'
        if passed != selected:
            return 'failed', 'verifier_incomplete_tests', 'command_failed'
        return 'passed', None, None

    go_json = parsed[0] == 'go' and _is_go_test_json_stream(stdout)
    clean_stderr = _strip_ansi(stderr)
    clean_text = clean_stderr if go_json else _strip_ansi(stdout + '\n' + stderr)
    if re.search(r'(?im)(?:command not found|no module named|runner is unavailable)', clean_text):
        return 'failed', 'verifier_empty_or_aborted', 'command_failed'
    if parsed[0] == 'node':
        if re.search(r'(?im)(?:aborted|interrupted)', clean_text):
            return 'failed', 'verifier_empty_or_aborted', 'command_failed'
        if re.search(r'(?m)^\s*(?:FAIL:|FAILED(?:\s|:|$)|ERROR:|FAIL\s+)', clean_text):
            return 'failed', 'verifier_empty_or_aborted', 'command_failed'

    counts = _parse_test_assertion_counts(tuple(command), stdout, stderr, code)
    if counts is None or counts[1] == 0:
        return 'failed', 'verifier_empty_or_aborted', 'command_failed'
    if effective_allow_skipped:
        if counts[0] <= 0:
            return 'failed', 'verifier_incomplete_tests', 'command_failed'
        return 'passed', None, None
    if counts[0] != counts[1]:
        return 'failed', 'verifier_incomplete_tests', 'command_failed'
    return 'passed', None, None

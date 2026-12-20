"""Shell-free explicit native test selections; counts remain observed evidence."""
from pathlib import PurePosixPath
import re
from typing import Sequence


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


def native_completed_verdict(command: Sequence[str], code: int, stdout: str, stderr: str,
                             *, completion_token: str | None = None) -> tuple[str, str | None, str | None] | None:
    parsed = native_test_runner(command)
    if parsed is None:
        return None
    if code != 0:
        return 'failed', 'verifier_failed', 'command_failed'
    text = stdout + '\n' + stderr
    if re.search(r'(?im)(?:command not found|no module named|runner is unavailable|(?:^|\s)(?:FAIL|FAILED|ERROR)(?:\s|:|$)|aborted|interrupted)', text):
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

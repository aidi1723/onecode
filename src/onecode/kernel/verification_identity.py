"""Narrow normalization of runner presentation flags, never test semantics."""
from pathlib import Path
import posixpath
import re
import sys
from typing import Sequence


_PYTHON_HEAD_RE = re.compile(r'^(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?$')
_SCRIPT_VERBOSITY_FLAGS = frozenset({'-v', '-q', '--verbose', '--quiet'})
_SCRIPT_LEVEL_FLAGS = frozenset({'-v', '--verbosity'})


def _unittest_offset(command: Sequence[str]) -> int | None:
    if not command or not re.fullmatch(r'(?:python|pypy)(?:\d+(?:\.\d+)*)?', Path(command[0]).name):
        return None
    index = 1
    while index < len(command) and command[index] in {'-B', '-I', '-P', '-u'}:
        index += 1
    return index + 2 if tuple(command[index:index + 2]) == ('-m', 'unittest') else None


def _is_python_executable(token: str) -> bool:
    if not token:
        return False
    name = Path(token).name.lower()
    if _PYTHON_HEAD_RE.fullmatch(name):
        return True
    return token == sys.executable


def _strip_pytest_presentation_flags(args: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    double_dash = False
    for arg in args:
        if not double_dash and arg == '--':
            double_dash = True
            out.append(arg)
            continue
        if not double_dash and arg in {'-v', '-q', '--verbose', '--quiet'}:
            continue
        out.append(arg)
    return tuple(out)


def _strip_script_presentation_flags(args: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    double_dash = False
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if not double_dash and arg == '--':
            double_dash = True
            out.append(arg)
            idx += 1
            continue
        if double_dash:
            out.append(arg)
            idx += 1
            continue
        if arg in {'--parallel=1'}:
            idx += 1
            continue
        if arg == '--parallel' and idx + 1 < len(args) and args[idx + 1] == '1':
            idx += 2
            continue
        if arg.startswith('--verbosity=') and arg.split('=', 1)[1] in {'0', '1', '2', '3'}:
            idx += 1
            continue
        if arg in _SCRIPT_LEVEL_FLAGS and idx + 1 < len(args) and args[idx + 1] in {'0', '1', '2', '3'}:
            idx += 2
            continue
        if arg in _SCRIPT_VERBOSITY_FLAGS:
            idx += 1
            continue
        out.append(arg)
        idx += 1
    return tuple(out)


def _presentation_free(arguments: Sequence[str]) -> tuple[str, ...]:
    result: list[str] = []
    takes_value = {'-k', '-p', '--pattern', '-s', '--start-directory', '-t', '--top-level-directory'}
    value_pending = False
    for index, arg in enumerate(arguments):
        if value_pending:
            result.append(arg)
            value_pending = False
        elif arg == '--':
            result.extend(arguments[index:])
            break
        elif arg in takes_value:
            result.append(arg)
            value_pending = True
        elif arg not in {'-v', '--verbose'}:
            result.append(arg)
    return tuple(result)


def normalized_verification_command(command: Sequence[str]) -> tuple[str, ...]:
    """Keep executable/options/selection; remove only recognized verbosity flags."""
    offset = _unittest_offset(command)
    return tuple(command) if offset is None else (*command[:offset], *_presentation_free(command[offset:]))


def comparable_verification_command(command: Sequence[str]) -> tuple[str, ...]:
    """Normalize equivalent python/pytest/script spellings for failure resolution only."""
    norm = list(normalized_verification_command(command))
    if not norm:
        return ()
    head_name = Path(norm[0]).name.lower()
    if head_name in {'pytest', 'py.test'}:
        return ('<python>', '-m', 'pytest', *_strip_pytest_presentation_flags(norm[1:]))
    if head_name in {'cargo', 'go'} and norm[1:2] == ['test']:
        out: list[str] = [head_name, 'test']
        double_dash = False
        for arg in norm[2:]:
            if not double_dash and arg == '--':
                double_dash = True
                out.append(arg)
                continue
            if not double_dash and arg in {'-v', '-q'}:
                continue
            out.append(arg)
        return tuple(out)
    if _is_python_executable(norm[0]):
        idx = 1
        while idx < len(norm) and norm[idx] in {'-B', '-I', '-P', '-u'}:
            idx += 1
        if idx >= len(norm):
            return ('<python>',)
        if norm[idx] == '-m' and idx + 1 < len(norm):
            mod = norm[idx + 1]
            if mod in {'pytest', 'py.test'}:
                return ('<python>', '-m', 'pytest', *_strip_pytest_presentation_flags(norm[idx + 2:]))
            if mod == 'unittest':
                return ('<python>', '-m', 'unittest', *norm[idx + 2:])
            return ('<python>', *norm[idx:])
        if norm[idx] == '-c':
            return ('<python>', *norm[idx:])
        if not norm[idx].startswith('-'):
            script = posixpath.normpath(norm[idx].replace('\\', '/')).lstrip('./')
            return ('<python>', script, *_strip_script_presentation_flags(norm[idx + 1:]))
        return ('<python>', *norm[idx:])
    return tuple(norm)


def normalized_verification_selection(command: Sequence[str], selection: Sequence[str]) -> tuple[str, ...]:
    return tuple(selection) if _unittest_offset(command) is None else _presentation_free(selection)

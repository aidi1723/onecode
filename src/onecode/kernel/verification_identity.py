"""Narrow normalization of unittest presentation flags, never test semantics."""
from pathlib import Path
import re
from typing import Sequence


def _unittest_offset(command: Sequence[str]) -> int | None:
    if not command or not re.fullmatch(r'(?:python|pypy)(?:\d+(?:\.\d+)*)?', Path(command[0]).name):
        return None
    index = 1
    while index < len(command) and command[index] in {'-B', '-I', '-P', '-u'}:
        index += 1
    return index + 2 if tuple(command[index:index + 2]) == ('-m', 'unittest') else None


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


def normalized_verification_selection(command: Sequence[str], selection: Sequence[str]) -> tuple[str, ...]:
    return tuple(selection) if _unittest_offset(command) is None else _presentation_free(selection)

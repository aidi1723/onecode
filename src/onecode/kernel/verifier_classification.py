"""Pure command/result classification helpers for non-certifying syntax checks."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any


def is_compileall_command(
    command: Sequence[str],
    python_allowed: Callable[[str], bool],
) -> bool:
    if not command or not python_allowed(command[0]):
        return False
    args = list(command[1:])
    while args and args[0].startswith("-") and args[0] != "--":
        opt = args.pop(0)
        if opt == "-m":
            return bool(args) and args[0] == "compileall"
        if opt.startswith("-m"):
            return opt[2:] == "compileall"
        if opt.startswith(("-W", "-X")):
            if opt in {"-W", "-X"} and args:
                args.pop(0)
            continue
        if opt == "-c":
            return False
        if not opt.startswith("--") and "m" in opt[1:]:
            after_m = opt[1:].split("m", 1)[1]
            return (after_m == "compileall") if after_m else (bool(args) and args[0] == "compileall")
    return False


def is_non_certifying_verifier_result(
    verifier: dict[str, Any],
    python_allowed: Callable[[str], bool],
) -> bool:
    """Syntax-only checks can block delivery on failure, never certify it."""
    if verifier.get("evidence_origin") == "syntax_check_only":
        return True
    if verifier.get("id") == "python-compileall":
        return True
    command = verifier.get("command")
    if isinstance(command, list):
        return is_compileall_command(command, python_allowed)
    return False

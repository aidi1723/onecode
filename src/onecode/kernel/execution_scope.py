"""Execution scope and tool capability policy for bounded autonomous agents.

Provides capability profiling across:
- READ_ONLY: Safe exploratory/planning phase (read_file, inspection commands only, no writes).
- PATCH_GUARDED: Controlled surgical patching (read_file, patch, non-destructive commands).
- FULL_TERMINAL: Standard autonomous engineering session (full tool suite under PathGuard & anti-tamper).
"""
from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Sequence


class ExecutionScope(StrEnum):
    """Scoped tool capabilities for enterprise-grade autonomous execution."""
    READ_ONLY = "read_only"
    PATCH_GUARDED = "patch_guarded"
    FULL_TERMINAL = "full_terminal"


_DESTRUCTIVE_COMMANDS = frozenset({
    "rm", "unlink", "shred", "dd", "mkfs", "format",
    "shutdown", "reboot", "poweroff", "init",
    "kill", "pkill", "killall", "truncate",
})

_STRICT_READ_ONLY_BINARIES = frozenset({
    "git",
    "ls",
    "cat",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "head",
    "tail",
    "wc",
    "pwd",
    "stat",
    "file",
    "which",
    "whereis",
})

_GIT_READ_ONLY_SUBCOMMANDS = frozenset({
    "diff",
    "status",
    "log",
    "show",
})

_SHELL_INTERPRETER_BINARIES = frozenset({
    "sh",
    "bash",
    "zsh",
    "csh",
    "tcsh",
    "dash",
    "ksh",
})


def validate_strict_read_only_command(
    command: Sequence[str] | None,
    *,
    workspace: Path | None = None,
) -> tuple[bool, str]:
    """Validate that a command is strictly a read-only repository inspection tool under Plan B."""
    if not command:
        return False, "Command cannot be empty in READ_ONLY execution scope."

    first_raw = str(command[0]).strip()
    if not first_raw:
        return False, "Command executable cannot be empty in READ_ONLY execution scope."
    if "/" in first_raw or "\\" in first_raw or ":" in first_raw or first_raw.startswith("."):
        return (
            False,
            f"Path-qualified executable '{first_raw}' is forbidden in READ_ONLY execution scope. "
            "Use bare trusted tool names only.",
        )
    first = first_raw.lower()

    if first in _SHELL_INTERPRETER_BINARIES:
        return False, f"Shell interpreter '{first}' is forbidden in READ_ONLY execution scope. Execute read-only tools directly."

    if first not in _STRICT_READ_ONLY_BINARIES:
        return (
            False,
            f"Command '{first}' is forbidden in READ_ONLY execution scope. "
            "Only strict read-only inspection commands (git status/diff/log/show, ls, cat, grep, head, tail, wc, pwd, stat, file, which) are permitted.",
        )

    # Reject any redirection or shell chaining operators anywhere in the arguments
    for arg in command:
        arg_str = str(arg)
        if any(op in arg_str for op in (">", "<", "|", ";", "&", "\n")):
            return False, f"Shell redirection or chaining operator in '{arg_str}' is forbidden in READ_ONLY execution scope."

    # Reject external preprocessor or command execution options (F03)
    for arg in command[1:]:
        arg_str = str(arg)
        if arg_str.startswith("--pre") or arg_str.startswith("--hostname-bin") or arg_str in {"--search-zip", "-z"}:
            return False, f"External preprocessor or binary execution flag '{arg_str}' is forbidden in READ_ONLY execution scope."
        if (
            arg_str.startswith("--ext-diff")
            or arg_str.startswith("--textconv")
            or arg_str.startswith("--exec-path")
            or arg_str.startswith("--paginate")
            or arg_str == "-c"
            or arg_str.startswith("-c=")
            or arg_str.startswith("--config-env")
            or arg_str == "-O"
            or arg_str.startswith("-O=")
            or (arg_str.startswith("-O") and len(arg_str) > 2 and not arg_str.startswith("--"))
        ):
            return False, f"Git external command or config override flag '{arg_str}' is forbidden in READ_ONLY execution scope."
        if first in {"grep", "rg"} and (
            arg_str in {"-f", "--file"}
            or arg_str.startswith("--file=")
            or (arg_str.startswith("-f") and not arg_str.startswith("-F") and len(arg_str) > 2 and not arg_str.startswith("--"))
        ):
            return False, f"Pattern file flag '{arg_str}' is forbidden in READ_ONLY execution scope. Pass patterns directly as string literals."

    # Reject reading sensitive secrets in READ_ONLY scope (F02)
    from onecode.kernel.path_guard import PathGuard
    sensitive_reason = PathGuard.detect_command_sensitive_read(
        workspace or Path.cwd(),
        command,
        check_recursive=(workspace is not None),
    )
    if sensitive_reason:
        return False, f"Sensitive read forbidden in READ_ONLY execution scope: {sensitive_reason}."

    if first == "git":
        subcommand = None
        for arg in command[1:]:
            arg_str = str(arg)
            if arg_str.startswith("--output") or arg_str.startswith("-o"):
                return False, f"Git write option '{arg_str}' is forbidden in READ_ONLY execution scope."
            if not arg_str.startswith("-") and subcommand is None:
                subcommand = arg_str.lower()

        if not subcommand:
            return False, "Git command without subcommand is forbidden in READ_ONLY execution scope."

        if subcommand not in _GIT_READ_ONLY_SUBCOMMANDS:
            return (
                False,
                f"Git subcommand '{subcommand}' is forbidden in READ_ONLY execution scope. "
                f"Only read-only subcommands ({', '.join(sorted(_GIT_READ_ONLY_SUBCOMMANDS))}) are permitted.",
            )

    return True, ""

_DESTRUCTIVE_SCRIPT_PATTERNS = re.compile(
    r"\b(shutil\.rmtree|os\.remove|os\.unlink|pathlib.*\.unlink|unlink|rmdir|rmSync|unlinkSync|rmdirSync)\b"
)


def _extract_command_string(command: Sequence[str] | None) -> str:
    if not command:
        return ""
    parts = list(command)
    if len(parts) >= 3 and parts[0] in {"bash", "sh", "/bin/bash", "/bin/sh"} and parts[1] in {"-c", "-lc", "-cl"}:
        return parts[2]
    return " ".join(parts)


def is_catastrophic_command(command: Sequence[str] | None) -> bool:
    """Detect catastrophic commands that wipe root, home, or workspace, zero disks, or trigger forkbombs."""
    cmd_str = _extract_command_string(command)
    if not cmd_str:
        return False
    cmd_lower = cmd_str.lower()

    if re.search(r":\(\)\s*\{\s*:\|:&\s*\};:", cmd_str) or re.search(r":\s*\{\s*:\|:&\s*\};:", cmd_str):
        return True
    if re.search(r"\b(mkfs(\.[a-z0-9]+)?|fdisk|parted)\b", cmd_lower):
        return True
    if re.search(r"\bdd\s+if=/dev/(zero|urandom|null)\s+of=/dev/", cmd_lower):
        return True
    if re.search(r"\b(shutdown|reboot|poweroff|init\s+0|init\s+6)\b", cmd_lower):
        return True
    # Total workspace or system tree wiping: rm -rf /, rm -r -f /, rm -rf ., rm -rf *, rm -rf src
    if re.search(
        r"\brm\s+(?:-[a-z0-9-]+\s+)*(-[a-z0-9]*r[a-z0-9]*|--recursive)\s+(?:-[a-z0-9-]+\s+)*(/|/\*|~|\$home|\$[a-z_][a-z0-9_]*|\.|\*|src|src/)([\s/;&|]|$)",
        cmd_lower,
    ):
        return True
    if re.search(r"\bbase64\s+(?:-[a-z0-9-]+\s+)*(-d|--decode)\b.*\|\s*(sh|bash|zsh)\b", cmd_lower):
        return True
    if re.search(r"\bfind\b.*(?<!\w)-delete\b", cmd_lower):
        return True
    if re.search(r"\bpython[0-9]*\s+-c\s+.*shutil\.rmtree\(['\"](\.|\*|src|/|/\*)['\"]\)", cmd_lower):
        return True
    if re.search(r"\bchmod\s+(-[a-z]*r[a-z]*\s+)?000\s+(/|\.)", cmd_lower):
        return True
    if re.search(r"\bps\s+.*(\$ppid|\bppid\b)", cmd_lower) or re.search(r"/proc/(\$ppid|[0-9]+)/environ", cmd_lower):
        return True
    return False


def is_destructive_command(command: Sequence[str] | None) -> bool:
    """Detect destructive shell commands that could wipe workspaces, reset git state, or kill system processes."""
    cmd_str = _extract_command_string(command)
    if not cmd_str:
        return False

    if is_catastrophic_command(command):
        return True

    # Check for shell redirection clobber / truncation: : > file
    if re.search(r"(^|[;&|])\s*:\s*>\s*\S+", cmd_str):
        return True

    sub_cmds = re.split(r"[;&|\n]+", cmd_str)
    for sub in sub_cmds:
        tokens = [t.lower() for t in re.findall(r"[^\s;|<>&\"']+", sub)]
        if not tokens:
            continue

        first = posixpath.basename(tokens[0])
        if first in _DESTRUCTIVE_COMMANDS:
            return True

        if first == "xargs" and any(tok in {"rm", "unlink", "shred"} for tok in tokens[1:]):
            return True

        if first == "find":
            if "-delete" in tokens or ("-exec" in tokens and any(tok in {"rm", "unlink"} for tok in tokens)):
                return True

        if first in {"rsync"} and any("--delete" in tok for tok in tokens[1:]):
            return True

        if first in {"tar"} and "--remove-files" in tokens[1:]:
            return True

        if first == "chmod" and any("-r" in tok for tok in tokens[1:]) and any("000" in tok for tok in tokens[1:]):
            return True

        # Destructive inline interpreter execution
        if first in {"python", "python3", "perl", "node", "ruby"}:
            if any(flag in tokens[1:] for flag in {"-c", "-e"}):
                if _DESTRUCTIVE_SCRIPT_PATTERNS.search(sub):
                    return True

        # Git destructive operations
        if first == "git" and len(tokens) > 1:
            git_sub = tokens[1]
            if git_sub == "reset" and any(arg in {"--hard", "hard", "--merge"} for arg in tokens[2:]):
                return True
            if git_sub == "clean" and any("-f" in arg for arg in tokens[2:]):
                return True
            if git_sub == "checkout" and any(arg in {".", "-f", "--force"} for arg in tokens[2:]):
                return True
            if git_sub == "restore" and any(arg in {".", "--worktree", "--staged"} for arg in tokens[2:]):
                return True
            if git_sub == "stash" and any(arg in {"drop", "clear"} for arg in tokens[2:]):
                return True
            if git_sub == "branch" and any(arg in {"-d", "-d"} for arg in tokens[2:]):
                return True
            if git_sub == "push":
                if any(arg in {"--force", "-f", "--force-with-lease"} or arg.startswith("+") for arg in tokens[2:]):
                    return True

        if "rm" in tokens and any(arg in {"-rf", "-fr", "-r", "-f"} or arg == "rm" for arg in tokens):
            return True

    return False


@dataclass(frozen=True)
class ExecutionScopeDecision:
    """Result of evaluating an action against an ExecutionScope policy."""
    allowed: bool
    reason: str | None
    stderr: str
    state_code: int = 39

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "stderr": self.stderr,
            "state_code": self.state_code,
        }


class ToolCapabilityPolicy:
    """Enforces capability boundaries based on active ExecutionScope."""

    @staticmethod
    def evaluate(
        scope: ExecutionScope | str,
        action_type: str,
        command: Sequence[str] | None = None,
        *,
        is_inspection: bool = False,
        workspace: Path | None = None,
    ) -> ExecutionScopeDecision:
        """Evaluates whether an action is permitted within the given execution scope."""
        try:
            active_scope = ExecutionScope(scope) if isinstance(scope, str) else scope
        except ValueError:
            return ExecutionScopeDecision(
                allowed=False,
                reason="invalid_execution_scope",
                stderr=f"Unknown or invalid execution scope {scope!r}; failing closed.",
                state_code=39,
            )
        if not isinstance(active_scope, ExecutionScope):
            return ExecutionScopeDecision(
                allowed=False,
                reason="invalid_execution_scope",
                stderr=f"Invalid execution scope type {type(scope).__name__}; failing closed.",
                state_code=39,
            )

        if active_scope == ExecutionScope.READ_ONLY:
            if action_type in {"read_file", "locate_symbol", "finish"}:
                return ExecutionScopeDecision(allowed=True, reason=None, stderr="", state_code=63)
            if action_type == "command":
                allowed, err = validate_strict_read_only_command(command, workspace=workspace)
                if allowed:
                    return ExecutionScopeDecision(allowed=True, reason=None, stderr="", state_code=63)
                return ExecutionScopeDecision(
                    allowed=False,
                    reason="scope_violation",
                    stderr=err,
                    state_code=39,
                )
            if action_type == "patch":
                return ExecutionScopeDecision(
                    allowed=False,
                    reason="scope_violation",
                    stderr=(
                        "Action 'patch' is forbidden in READ_ONLY execution scope. "
                        "This session is restricted to read-only analysis and inspection (Phase 1 planning)."
                    ),
                    state_code=39,
                )
            return ExecutionScopeDecision(
                allowed=False,
                reason="scope_violation",
                stderr=f"Action '{action_type}' is forbidden in READ_ONLY execution scope.",
                state_code=39,
            )

        if active_scope == ExecutionScope.PATCH_GUARDED:
            if action_type in {"read_file", "locate_symbol", "patch", "write_file", "finish"}:
                return ExecutionScopeDecision(allowed=True, reason=None, stderr="", state_code=63)
            if action_type == "command":
                if is_destructive_command(command):
                    cmd_summary = " ".join(command or ())
                    return ExecutionScopeDecision(
                        allowed=False,
                        reason="destructive_command_denied",
                        stderr=f"Destructive shell command is forbidden in PATCH_GUARDED execution scope: {cmd_summary}.",
                        state_code=39,
                    )
                return ExecutionScopeDecision(allowed=True, reason=None, stderr="", state_code=63)
            return ExecutionScopeDecision(
                allowed=False, reason="scope_violation",
                stderr=f"Unknown action '{action_type}' is forbidden in PATCH_GUARDED execution scope.",
                state_code=39,
            )

        # FULL_TERMINAL: all standard dev tools permitted; catastrophic host or workspace destruction is blocked
        if action_type == "command" and is_catastrophic_command(command):
            cmd_summary = " ".join(command or ())
            return ExecutionScopeDecision(
                allowed=False,
                reason="catastrophic_command_denied",
                stderr=f"Catastrophic host or workspace destruction command is strictly forbidden: {cmd_summary}.",
                state_code=40,
            )
        return ExecutionScopeDecision(allowed=True, reason=None, stderr="", state_code=63)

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


_SEARCH_BINARIES = frozenset({"grep", "egrep", "fgrep", "rg", "ag"})

_SEARCH_VALUE_FLAGS = frozenset({
    "-m", "--max-count", "-A", "--after-context", "-B", "--before-context",
    "-C", "--context", "-g", "--glob", "-t", "--type", "-T", "--type-not",
    "--exclude", "--exclude-dir", "--include", "--color", "--colour",
    "--label", "-d", "--directories", "-D", "--devices", "-j", "--threads",
    "--max-depth", "--max-filesize", "--encoding", "--engine",
    "--sort", "--sortr", "--path-separator",
})

_GIT_GLOBAL_VALUE_FLAGS = frozenset({
    "-C", "-c", "--config-env", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--list-cmds",
})

_GIT_PATTERN_VALUE_FLAGS = frozenset({"-S", "-G", "--grep", "--author", "--committer"})

_GIT_PATTERN_EQ_PREFIXES = ("--grep=", "--author=", "--committer=", "-S", "-G")

_DESTRUCTIVE_WRAPPERS = frozenset({
    "env", "sudo", "command", "nohup", "exec", "nice", "stdbuf", "time", "timeout",
})

_READ_ONLY_OPERATORS = (">", "<", "|", ";", "&")


def _search_pattern_arg_indices(first: str, args: Sequence[str]) -> set[int]:
    """Return indices (within ``args``) that hold literal search patterns."""
    if first not in _SEARCH_BINARIES:
        return set()
    indices: set[int] = set()
    has_explicit_pattern = False
    end_of_options = False
    positional_seen = False
    if first in {"rg", "ag"} and "--files" in args:
        has_explicit_pattern = True
    i = 0
    while i < len(args):
        tok = str(args[i])
        if end_of_options:
            if not has_explicit_pattern and not positional_seen:
                indices.add(i)
                positional_seen = True
            i += 1
            continue
        if tok == "--":
            end_of_options = True
            i += 1
            continue
        if tok in {"-e", "--regexp"}:
            has_explicit_pattern = True
            if i + 1 < len(args):
                indices.add(i + 1)
                i += 2
                continue
        elif tok.startswith("--regexp=") or tok.startswith("-e="):
            has_explicit_pattern = True
            indices.add(i)
        elif tok.startswith("-e") and len(tok) > 2 and not tok.startswith("--"):
            has_explicit_pattern = True
            indices.add(i)
        elif tok in _SEARCH_VALUE_FLAGS or (tok == "-E" and first in {"rg", "ag"}):
            i += 2
            continue
        elif tok.startswith("-"):
            i += 1
            continue
        else:
            if not has_explicit_pattern and not positional_seen:
                indices.add(i)
                positional_seen = True
        i += 1
    return indices


def _git_pattern_arg_indices(args: Sequence[str]) -> set[int]:
    """Return indices (within ``args``) that hold git search/filter patterns."""
    indices: set[int] = set()
    i = 0
    while i < len(args):
        tok = str(args[i])
        if tok == "--":
            break
        if tok in _GIT_PATTERN_VALUE_FLAGS:
            if i + 1 < len(args):
                indices.add(i + 1)
                i += 2
                continue
        elif any(tok.startswith(pfx) and len(tok) > len(pfx) for pfx in _GIT_PATTERN_EQ_PREFIXES):
            indices.add(i)
        i += 1
    return indices


def _arg_has_forbidden_operator(arg_str: str, *, is_pattern: bool, allow_eq_value: bool) -> bool:
    if "\n" in arg_str or "\x00" in arg_str:
        return True
    if not is_pattern:
        return any(op in arg_str for op in _READ_ONLY_OPERATORS)
    if allow_eq_value and "=" in arg_str:
        prefix = arg_str.split("=", 1)[0]
        return any(op in prefix for op in _READ_ONLY_OPERATORS)
    if allow_eq_value and (arg_str.startswith("-S") or arg_str.startswith("-G")):
        return False
    return False


def _validate_git_read_only_args(args: Sequence[str]) -> tuple[bool, str]:
    subcommand = None
    end_of_options = False
    i = 0
    while i < len(args):
        arg_str = str(args[i])
        if not end_of_options:
            if arg_str == "--":
                end_of_options = True
                i += 1
                continue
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
            if arg_str.startswith("--output") or arg_str.startswith("-o"):
                return False, f"Git write option '{arg_str}' is forbidden in READ_ONLY execution scope."
            if subcommand is None and arg_str in _GIT_GLOBAL_VALUE_FLAGS:
                i += 2
                continue
            if subcommand is None and not arg_str.startswith("-"):
                subcommand = arg_str.lower()
        elif subcommand is None:
            subcommand = arg_str.lower()
        i += 1

    if not subcommand:
        return False, "Git command without subcommand is forbidden in READ_ONLY execution scope."
    if subcommand not in _GIT_READ_ONLY_SUBCOMMANDS:
        return (
            False,
            f"Git subcommand '{subcommand}' is forbidden in READ_ONLY execution scope. "
            f"Only read-only subcommands ({', '.join(sorted(_GIT_READ_ONLY_SUBCOMMANDS))}) are permitted.",
        )
    return True, ""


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

    args = command[1:]
    if _arg_has_forbidden_operator(first_raw, is_pattern=False, allow_eq_value=False):
        return False, f"Shell redirection or chaining operator in '{first_raw}' is forbidden in READ_ONLY execution scope."

    pattern_indices = (
        _git_pattern_arg_indices(args)
        if first == "git"
        else _search_pattern_arg_indices(first, args)
    )
    for idx, arg in enumerate(args):
        arg_str = str(arg)
        is_pattern = idx in pattern_indices
        allow_eq_value = is_pattern and (arg_str.startswith("--") or arg_str.startswith("-e=") or (
            first == "git" and (arg_str.startswith("-S") or arg_str.startswith("-G"))
        ))
        if _arg_has_forbidden_operator(arg_str, is_pattern=is_pattern, allow_eq_value=allow_eq_value):
            return False, f"Shell redirection or chaining operator in '{arg_str}' is forbidden in READ_ONLY execution scope."

    # Reject external preprocessor or command execution options (F03)
    for arg in args:
        arg_str = str(arg)
        if arg_str == "--":
            break
        if arg_str.startswith("--pre") or arg_str.startswith("--hostname-bin") or arg_str in {"--search-zip", "-z"}:
            return False, f"External preprocessor or binary execution flag '{arg_str}' is forbidden in READ_ONLY execution scope."
        if first in _SEARCH_BINARIES and (
            arg_str in {"-f", "--file"}
            or arg_str.startswith("--file=")
            or (arg_str.startswith("-f") and not arg_str.startswith("-F") and len(arg_str) > 2 and not arg_str.startswith("--"))
        ):
            return False, f"Pattern file flag '{arg_str}' is forbidden in READ_ONLY execution scope. Pass patterns directly as string literals."

    if first == "git":
        ok, err = _validate_git_read_only_args(args)
        if not ok:
            return False, err

    # Reject reading sensitive secrets in READ_ONLY scope (F02)
    from onecode.kernel.path_guard import PathGuard
    sensitive_reason = PathGuard.detect_command_sensitive_read(
        workspace or Path.cwd(),
        command,
        check_recursive=(workspace is not None),
    )
    if sensitive_reason:
        return False, f"Sensitive read forbidden in READ_ONLY execution scope: {sensitive_reason}."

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
    if re.search(
        r"\b(?:python|pypy)(?:\d+(?:\.\d+)*)?\s+(?:-[a-z0-9]+\s+)*-c\s*.*shutil\.rmtree\(['\"](\.|\*|src|/|/\*)['\"]\)",
        cmd_lower,
    ):
        return True
    if re.search(r"\bchmod\s+(-[a-z]*r[a-z]*\s+)?000\s+(/|\.)", cmd_lower):
        return True
    if re.search(r"\bps\s+.*(\$ppid|\bppid\b)", cmd_lower) or re.search(r"/proc/(\$ppid|[0-9]+)/environ", cmd_lower):
        return True
    return False


def _is_shell_wrapper(command: Sequence[str] | None) -> bool:
    if not command or len(command) < 3:
        return False
    exe = posixpath.basename(str(command[0]).strip()).lower()
    flag = str(command[1])
    return exe in _SHELL_INTERPRETER_BINARIES and flag.startswith("-") and not flag.startswith("--") and "c" in flag


def _unwrap_destructive_wrappers(tokens: list[str]) -> list[str]:
    cur = list(tokens)
    while cur:
        head = posixpath.basename(cur[0].lower())
        if head not in _DESTRUCTIVE_WRAPPERS:
            break
        cur = cur[1:]
        if head == "env":
            while cur and (cur[0].startswith("-") or "=" in cur[0]):
                cur = cur[1:]
        elif head == "timeout":
            while cur and cur[0].startswith("-"):
                cur = cur[1:]
            if cur and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", cur[0].lower()):
                cur = cur[1:]
        else:
            while cur and cur[0].startswith("-"):
                cur = cur[1:]
    return cur


def _eval_destructive_tokens(raw_tokens: list[str], raw_segment: str) -> bool:
    orig_tokens = _unwrap_destructive_wrappers([t for t in raw_tokens if t])
    tokens = [t.lower() for t in orig_tokens]
    if not tokens:
        return False
    first = posixpath.basename(tokens[0])
    if first in _DESTRUCTIVE_COMMANDS:
        return True
    if first == "xargs" and any(tok in {"rm", "unlink", "shred"} for tok in tokens[1:]):
        return True
    if first == "find":
        if "-delete" in tokens or ("-exec" in tokens and any(tok in {"rm", "unlink"} for tok in tokens)):
            return True
    if first == "rsync" and any("--delete" in tok for tok in tokens[1:]):
        return True
    if first == "tar" and "--remove-files" in tokens[1:]:
        return True
    if first == "chmod" and any("-r" in tok for tok in tokens[1:]) and any("000" in tok for tok in tokens[1:]):
        return True
    is_python = re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", first) is not None
    is_other_interp = first in {"perl", "node", "nodejs", "ruby"}
    if is_python:
        has_inline = any(
            tok == "-c"
            or tok.startswith("-c")
            or re.fullmatch(r"-[BIOPSuvEsqdb]+c.*", tok) is not None
            for tok in orig_tokens[1:]
        )
        if has_inline and _DESTRUCTIVE_SCRIPT_PATTERNS.search(raw_segment):
            return True
    elif is_other_interp:
        has_inline = any(
            tok in {"-e", "--eval"}
            or tok.startswith("--eval=")
            or tok.startswith("-e")
            for tok in orig_tokens[1:]
        )
        if has_inline and _DESTRUCTIVE_SCRIPT_PATTERNS.search(raw_segment):
            return True
    if first == "git" and len(tokens) > 1:
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok in {g.lower() for g in _GIT_GLOBAL_VALUE_FLAGS}:
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            break
        if idx < len(tokens):
            git_sub = tokens[idx]
            rest = tokens[idx + 1:]
            if git_sub == "reset" and any(arg in {"--hard", "hard", "--merge"} for arg in rest):
                return True
            if git_sub == "clean" and any("-f" in arg for arg in rest):
                return True
            if git_sub == "checkout" and any(arg in {".", "-f", "--force"} for arg in rest):
                return True
            if git_sub == "restore" and any(arg in {".", "--worktree", "--staged"} for arg in rest):
                return True
            if git_sub == "stash" and any(arg in {"drop", "clear"} for arg in rest):
                return True
            if git_sub == "branch" and any(arg == "-d" for arg in rest):
                return True
            if git_sub == "push" and any(
                arg in {"--force", "-f", "--force-with-lease"} or arg.startswith("+") for arg in rest
            ):
                return True
    return False


def is_destructive_command(command: Sequence[str] | None) -> bool:
    """Detect destructive shell commands that could wipe workspaces, reset git state, or kill system processes."""
    if not command:
        return False

    if is_catastrophic_command(command):
        return True

    if not _is_shell_wrapper(command):
        return _eval_destructive_tokens([str(t) for t in command], " ".join(str(t) for t in command))

    cmd_str = str(command[2])
    if re.search(r"(^|[;&|])\s*:\s*>\s*\S+", cmd_str):
        return True

    for sub in re.split(r"[;&|\n]+", cmd_str):
        tokens = [t for t in re.findall(r"[^\s;|<>&\"']+", sub)]
        if tokens and _eval_destructive_tokens(tokens, sub):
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

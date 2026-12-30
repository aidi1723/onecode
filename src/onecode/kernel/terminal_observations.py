"""Pure engineering terminal observation, mutation attribution, and runner classification."""
from __future__ import annotations

from collections.abc import Iterable
import os
from pathlib import Path
import re
import shlex
from typing import Any

from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.symbol_locator import is_any_test_path


_INSPECTION_UTILITIES = frozenset({
    "ls", "dir", "find", "cat", "grep", "egrep", "fgrep", "rg", "ag",
    "sed", "awk", "head", "tail", "less", "more", "wc", "file", "nl",
    "pwd", "tree", "echo", "which", "whereis", "sort", "uniq", "stat",
    "cut", "tr", "true",
})

_VERIFICATION_INDICATORS = frozenset({
    "pytest", "python", "python3", "tox", "unittest", "runtests",
    "cargo", "go", "npm", "node", "jest", "mocha", "vitest",
    "make", "ctest", "ruby", "rake",
})

_LOCATE_OUTPUT_PATH_RE = re.compile(r"[•←]\s+([^\s:]+):")

PREFLIGHT_DENIAL_REASONS: frozenset[str] = frozenset({
    "workspace_escape_denied",
    "sensitive_read_denied",
    "control_plane_protected",
    "scope_violation",
    "approval_required",
    "approval_denied",
})

GUARD_AND_ENV_DENIAL_REASONS: frozenset[str] = frozenset({
    "unproven_test_path_command",
    "repeated_unproven_test_command",
    "sandbox_required",
    "repeated_read",
    "read_to_patch_gate",
    "repeated_locate_stall",
    "file_not_found",
    "symbol_not_found",
    "missing_symbol_name",
    "empty_path",
    "empty_command",
    "interpreter_not_found",
    "test_runner_unavailable",
    "image_platform_mismatch",
    "docker_not_found",
    "docker_daemon_unavailable",
    "host_verifier_not_found",
    "no_unittest_collected",
    "invalid_action",
    "read_projection_limited",
    "exploration_budget_exhausted",
    "range_out_of_bounds",
    "empty_file",
    "target_verification_required",
})


def _extract_action_fields(action: Any) -> tuple[str, str, tuple[str, ...]]:
    if isinstance(action, dict):
        act_type = str(action.get("action_type") or "")
        path = str(action.get("path") or "")
        raw_cmd = action.get("command") or ()
    else:
        act_type = str(getattr(action, "action_type", "") or "")
        path = str(getattr(action, "path", "") or "")
        raw_cmd = getattr(action, "command", ()) or ()
    if isinstance(raw_cmd, str):
        cmd = tuple(raw_cmd.split())
    elif isinstance(raw_cmd, (list, tuple)):
        cmd = tuple(str(x) for x in raw_cmd)
    else:
        cmd = ()
    return act_type, path, cmd


def _extract_step_fields(step: Any) -> dict[str, Any]:
    if isinstance(step, dict):
        turn_idx = int(step.get("turn_index", step.get("turn_id", 0)) or 0)
        action = step.get("action") if step.get("action") is not None else step
        obs = step.get("observation") if step.get("observation") is not None else step
    else:
        turn_idx = int(getattr(step, "turn_index", 0) or 0)
        action = getattr(step, "action", None)
        obs = getattr(step, "observation", None)

    if isinstance(obs, dict):
        status = str(obs.get("status") or "")
        exit_code = obs.get("exit_code")
        reason = obs.get("reason")
        stdout = str(obs.get("stdout") or "")
        stderr = str(obs.get("stderr") or "")
        output = str(obs.get("output") or "")
    else:
        status = str(getattr(obs, "status", "") or "")
        exit_code = getattr(obs, "exit_code", None)
        reason = getattr(obs, "reason", None)
        stdout = str(getattr(obs, "stdout", "") or "")
        stderr = str(getattr(obs, "stderr", "") or "")
        output = str(getattr(obs, "output", "") or "")
    act_type, path, cmd = _extract_action_fields(action)

    def field(value: Any, key: str, default: Any = None) -> Any:
        return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)

    action_paths = [path] if path else []
    for hunk in field(action, "patches", ()) or ():
        hunk_path = field(hunk, "path", "")
        if hunk_path and hunk_path not in action_paths:
            action_paths.append(hunk_path)
    action_paths = field(step, "action_paths", action_paths)
    evidence = field(step, "evidence", {}) or {}
    rollback = field(evidence, "hard_gate_rollback", None) or field(step, "hard_gate_rollback", {})
    return {
        "turn_index": turn_idx,
        "action_type": act_type,
        "path": path,
        "command": cmd,
        "status": status,
        "exit_code": exit_code,
        "reason": str(reason) if reason is not None else None,
        "stdout": stdout,
        "stderr": stderr,
        "output": output,
        "action_paths": tuple(action_paths),
        "changed_paths": field(obs, "changed_paths"),
        "content_changes": field(obs, "content_changes", {}) or {},
        "hard_gate_rollback": rollback,
        "command_attempted": bool(field(obs, "command_attempted", False)),
    }


_MUTATION_ACTIONS = frozenset({"patch", "patch_text", "write_file", "write_text", "create_file", "edit_file"})


def _extract_phase1_inspected_files(phase1_steps: list[Any]) -> set[str]:
    inspected: set[str] = set()
    for step in phase1_steps:
        fields = _extract_step_fields(step)
        action = step.get("action") if isinstance(step, dict) else getattr(step, "action", None)
        obs = step.get("observation") if isinstance(step, dict) else getattr(step, "observation", None)
        events = (obs.get("read_events") if isinstance(obs, dict) else getattr(obs, "read_events", None)) or ()
        if fields["action_type"] == "read_file" and fields["status"] == "ok":
            if events:
                for ev in events:
                    if isinstance(ev, dict) and ev.get("delivered") and ev.get("path"):
                        inspected.add(strip_relative_prefix(str(ev["path"])))
            else:
                if fields["path"]:
                    inspected.add(strip_relative_prefix(fields["path"]))
                raw_paths = (action.get("paths") if isinstance(action, dict) else getattr(action, "paths", ())) or ()
                for p in raw_paths:
                    if isinstance(p, str) and p.strip():
                        inspected.add(strip_relative_prefix(p.strip()))
                    elif isinstance(p, dict) and isinstance(p.get("path"), str) and p["path"].strip():
                        inspected.add(strip_relative_prefix(p["path"].strip()))
                raw_ranges = (action.get("read_ranges") if isinstance(action, dict) else getattr(action, "read_ranges", ())) or ()
                for rr in raw_ranges:
                    if isinstance(rr, dict) and isinstance(rr.get("path"), str) and rr["path"].strip():
                        inspected.add(strip_relative_prefix(rr["path"].strip()))
        elif fields["action_type"] == "command" and fields["status"] == "ok" and events:
            for ev in events:
                if isinstance(ev, dict) and ev.get("delivered") and ev.get("path"):
                    inspected.add(strip_relative_prefix(str(ev["path"])))
        elif fields["action_type"] == "locate_symbol" and fields["status"] == "ok":
            for path in _LOCATE_OUTPUT_PATH_RE.findall(fields["output"] or fields["stdout"]):
                cleaned = strip_relative_prefix(path.strip())
                if cleaned:
                    inspected.add(cleaned)
    return inspected


def observed_mutation_paths(step_or_fields: Any) -> tuple[str, ...]:
    """Observed net disk changes, including partial writes from failed operations.

    Legacy records without measurements only infer writes from successful mutation
    actions; measured effects never depend on the final operation status.
    """
    fields = _extract_step_fields(step_or_fields)
    measured_paths = fields["changed_paths"]
    changes = fields["content_changes"]
    if measured_paths is None and not changes:
        if fields["status"] != "ok" or fields["action_type"] not in _MUTATION_ACTIONS:
            return ()
    if measured_paths is not None:
        paths = set(measured_paths)
    elif changes:
        paths = set(changes)
    else:
        paths = set(fields["action_paths"])
    for path, change in changes.items():
        if not isinstance(change, dict):
            paths.discard(path)
            continue
        before = change.get("before_sha256", change.get("pre_sha256"))
        after = change.get("after_sha256", change.get("post_sha256"))
        if before == after:
            paths.discard(path)
    paths = {strip_relative_prefix(str(path)) for path in paths if path}
    rollback = fields["hard_gate_rollback"]
    if isinstance(rollback, dict) and rollback.get("triggered"):
        reverted = [*(rollback.get("restored_files") or ()), *(rollback.get("removed_files") or ())]
        if not reverted:
            return ()
        paths.difference_update(strip_relative_prefix(str(path)) for path in reverted)
    return tuple(sorted(paths))


def effective_mutation_paths(step_or_fields: Any) -> tuple[str, ...]:
    """Successful net progress; observation-only changes use observed_mutation_paths."""
    fields = _extract_step_fields(step_or_fields)
    measured_command = (
        fields["action_type"] in {"command", "run_command"}
        and fields["exit_code"] == 0
        and (fields["changed_paths"] is not None or bool(fields["content_changes"]))
    )
    if fields["status"] != "ok" or (fields["action_type"] not in _MUTATION_ACTIONS and not measured_command):
        return ()
    return observed_mutation_paths(fields)


def effective_history_fields(steps: Iterable[Any]) -> list[dict[str, Any]]:
    """Project rollback effects without rewriting historical observation facts."""
    normalized: list[dict[str, Any]] = []
    for step in steps:
        fields = _extract_step_fields(step)
        rollback = fields["hard_gate_rollback"]
        if isinstance(rollback, dict) and rollback.get("triggered") and rollback.get("scope") == "checkpoint":
            reverted = {strip_relative_prefix(str(path)) for path in (
                *(rollback.get("restored_files") or ()), *(rollback.get("removed_files") or ()),
            )}
            for previous in normalized:
                paths = set(observed_mutation_paths(previous))
                if paths:
                    previous["changed_paths"] = tuple(sorted(paths - reverted)) if reverted else ()
        normalized.append(fields)
    return normalized


def is_pytest_invocation(command: tuple[str, ...]) -> bool:
    """Recognize executable argv, never runner words embedded in script/data arguments."""
    if not command:
        return False
    head = Path(command[0]).name.lower()
    if head in {"pytest", "py.test"}:
        return True
    if not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", head):
        return False
    args = list(command[1:])
    while args and args[0] in {"-B", "-I", "-P", "-u"}:
        args.pop(0)
    return args[:2] == ["-m", "pytest"]


def _literal_pytest_pipeline(command: tuple[str, ...]) -> tuple[str, ...]:
    """Recognize only a literal pytest invocation piped to one harmless consumer."""
    shells = {"sh", "bash", "/bin/sh", "/bin/bash", "/usr/bin/sh", "/usr/bin/bash"}
    if len(command) != 3 or command[0] not in shells or command[1] not in {"-c", "-lc"}:
        return ()
    script = command[2]
    if script.count("|") != 1 or not re.fullmatch(r"[A-Za-z0-9_./:=,+@% \t'\"|\-]+", script):
        return ()
    try:
        first, second = (tuple(shlex.split(part)) for part in script.split("|"))
    except ValueError:
        return ()
    if not first or not second or not is_pytest_invocation(first):
        return ()
    consumer = Path(second[0]).name
    if consumer not in {"head", "tail", "cat"} or second[0] not in {
        consumer, f"/bin/{consumer}", f"/usr/bin/{consumer}",
    }:
        return ()
    args = second[1:]
    if not args:
        return first
    if consumer == "cat":
        return ()
    if len(args) == 1 and re.fullmatch(r"(?:-[nc]?[1-9]\d*|--(?:lines|bytes)=[1-9]\d*)", args[0]):
        return first
    if len(args) == 2 and args[0] in {"-n", "-c", "--lines", "--bytes"} and re.fullmatch(r"[1-9]\d*", args[1]):
        return first
    return ()


def is_unavailable_pytest_pipeline_observation(step_or_fields: Any) -> bool:
    """Detect missing pytest behind a successful head/tail/cat exit, without replay."""
    fields = _extract_step_fields(step_or_fields)
    command = fields["command"]
    if (fields["action_type"] != "command" or fields["status"] not in {"ok", "error"}
            or type(fields["exit_code"]) is not int or fields["exit_code"] not in {0, 1, 127}
            or fields["reason"] not in {None, "test_runner_unavailable"}
            or fields["stdout"].strip() or fields["changed_paths"] not in ((), [])
            or fields["content_changes"]):
        return False
    runner = _literal_pytest_pipeline(command)
    if not runner:
        return False
    diagnostic = fields["stderr"].strip()
    if Path(runner[0]).name not in {"pytest", "py.test"}:
        return re.fullmatch(r"(?:[^\n:]*[/\\])?(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?: "
                            r"No module named ['\"]?pytest['\"]?", diagnostic) is not None
    shell_names = {command[0], Path(command[0]).name}
    prefixes = "|".join(re.escape(name) for name in sorted(shell_names))
    return re.fullmatch(rf"(?:{prefixes}): (?:(?:line )?1: )?{re.escape(runner[0])}: "
                        r"(?:(?:command )?not found|No such file or directory)", diagnostic) is not None


def is_unavailable_pytest_observation(step_or_fields: Any) -> bool:
    """Classify one startup observation, not the session's current environment."""
    if is_unavailable_pytest_pipeline_observation(step_or_fields):
        return True
    fields = _extract_step_fields(step_or_fields)
    command = fields["command"]
    if (fields["action_type"] != "command" or fields["status"] != "error"
            or fields["reason"] not in {None, "tool_not_found", "test_runner_unavailable"}
            or not is_pytest_invocation(command) or observed_mutation_paths(fields)):
        return False
    diagnostic = fields["stderr"].strip()
    if fields["exit_code"] == 2 and diagnostic == "Trusted installed pytest runner is unavailable.":
        return True
    if fields["exit_code"] not in {1, 125, 126, 127}:
        return False
    if re.search(r"Traceback|AssertionError|\b(?:FAILED|ERRORS?|\d+ (?:failed|passed|errors?))\b",
                 fields["stdout"], re.IGNORECASE):
        return False
    from onecode.kernel.sandbox import container_executable_missing

    if container_executable_missing(diagnostic) in {"pytest", "py.test"}:
        return True
    if re.fullmatch(r"(?:(?:[^\n:]*[/\\])?(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?: )?"
                    r"No module named ['\"]?pytest['\"]?", diagnostic):
        return True
    head = Path(command[0]).name
    if head not in {"pytest", "py.test"}:
        return False
    if re.fullmatch(re.escape(command[0]) + r": (?:command )?not found", diagnostic):
        return True
    return diagnostic == f"[Errno 2] No such file or directory: {command[0]!r}"


_PIPELINE_FAILURE_MARKER_RE = re.compile(
    r"(?:"
    r"Traceback \(most recent call last\):"
    r"|SyntaxError:"
    r"|ImportError:"
    r"|ModuleNotFoundError:"
    r"|AttributeError:"
    r"|TypeError:"
    r"|NameError:"
    r"|AssertionError"
    r"|error\[E\d+\]"
    r"|test result:\s*FAILED"
    r"|^\s*FAILED\s*\("
    r"|^\s*FAIL:\s"
    r"|^\s*ERROR:\s"
    r"|^---\s+FAIL:"
    r")",
    re.MULTILINE,
)


def _script_has_unquoted_pipe(script: str) -> bool:
    quote = ""
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        if quote:
            if ch == "\\" and quote != "'" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in {"'", '"'}:
            quote = ch
            i += 1
            continue
        if ch == "|":
            if i + 1 < n and script[i + 1] == "|":
                i += 2
                continue
            return True
        i += 1
    return False


def is_masked_failing_pipeline_observation(step_or_fields: Any) -> bool:
    """Detect shell pipelines that exited 0 while emitting clear failure/crash diagnostics."""
    fields = _extract_step_fields(step_or_fields)
    command = fields["command"]
    if fields["action_type"] != "command" or fields["exit_code"] != 0:
        return False
    if len(command) < 3 or command[1] not in {"-c", "-lc", "-cl"}:
        return False
    if Path(command[0]).name.lower() not in {"sh", "bash", "zsh", "dash"}:
        return False
    script = str(command[2])
    if "pipefail" in script or not _script_has_unquoted_pipe(script):
        return False
    combined = f"{fields['stdout']}\n{fields['stderr']}"
    return _PIPELINE_FAILURE_MARKER_RE.search(combined) is not None


_GIT_READ_ONLY_SUBCOMMANDS = frozenset({"diff", "status", "log", "show", "branch"})
_GIT_CANNOT_HASH_RE = re.compile(r"fatal:\s+cannot hash\s+([^\r\n]+)")


def is_sandbox_masked_git_observation(step_or_fields: Any) -> bool:
    """Detect read-only git inspection failing solely on a sandbox-masked sensitive file."""
    if isinstance(step_or_fields, dict) and "action_type" in step_or_fields and "command" in step_or_fields:
        fields = {
            "action_type": step_or_fields.get("action_type"),
            "status": step_or_fields.get("status"),
            "exit_code": step_or_fields.get("exit_code"),
            "reason": step_or_fields.get("reason"),
            "command": tuple(step_or_fields.get("command") or ()),
            "stderr": str(step_or_fields.get("stderr") or ""),
            "changed_paths": step_or_fields.get("changed_paths"),
            "content_changes": step_or_fields.get("content_changes") or {},
            "hard_gate_rollback": step_or_fields.get("hard_gate_rollback") or {},
        }
    else:
        fields = _extract_step_fields(step_or_fields)
    command = fields["command"]
    if (fields["action_type"] != "command" or fields["status"] != "error"
            or fields["exit_code"] != 128 or fields["reason"] is not None
            or not command or observed_mutation_paths(fields)):
        return False
    stderr = str(fields["stderr"] or "")
    if re.search(r"Traceback|AssertionError|\b(?:FAILED|ERRORS?)\b", stderr):
        return False
    unhashable = [match.group(1).strip() for match in _GIT_CANNOT_HASH_RE.finditer(stderr)]
    if not unhashable:
        return False
    if len(command) >= 3 and command[0] in {"bash", "sh", "/bin/bash", "/bin/sh"} and command[1] in {"-c", "-lc", "-cl"}:
        script_text = str(command[2])
    else:
        script_text = " ".join(str(p) for p in command)
    if re.search(r">>?", script_text):
        return False
    saw_git_read = False
    for sub in re.split(r"[;&|\n]+", script_text):
        try:
            sub_tokens = shlex.split(sub)
        except ValueError:
            sub_tokens = sub.split()
        if not sub_tokens:
            continue
        first = Path(sub_tokens[0]).name.lower()
        if first in {"cd", "echo", "pwd"}:
            continue
        if first == "git" and len(sub_tokens) >= 2 and sub_tokens[1] in _GIT_READ_ONLY_SUBCOMMANDS:
            if any(tok.startswith("--output") for tok in sub_tokens):
                return False
            saw_git_read = True
            continue
        return False
    if not saw_git_read:
        return False
    from onecode.kernel.path_guard import PathGuard

    return all(PathGuard.is_sensitive_read_path(Path(path)) for path in unhashable)


def is_preflight_denial_observation(step_or_fields: Any, *, reason: str | None = None) -> bool:
    """True only when a command/action was denied BEFORE execution started.

    Post-execution integrity breaches (e.g. control_plane_protected or
    workspace_destruction_detected with command_attempted=True or exit_code set)
    must never match this exemption.
    """
    if isinstance(step_or_fields, dict) and "action_type" in step_or_fields and "status" in step_or_fields:
        fields = step_or_fields
    else:
        fields = _extract_step_fields(step_or_fields)
    eff_reason = str(reason if reason is not None else (fields.get("reason") or ""))
    if eff_reason not in PREFLIGHT_DENIAL_REASONS:
        return False
    status = str(fields.get("status") or "")
    attempted = bool(fields.get("command_attempted", False))
    exit_code = fields.get("exit_code")
    return status in {"blocked", "error"} and not attempted and exit_code is None


def is_substantive_execution_failure(step_or_fields: Any, *, reason: str | None = None) -> bool:
    """Distinguish true runtime/code/test failures from guard/sandbox denials."""
    if isinstance(step_or_fields, dict) and "action_type" in step_or_fields and "status" in step_or_fields:
        fields = step_or_fields
    else:
        fields = _extract_step_fields(step_or_fields)
    eff_reason = reason if reason is not None else fields.get("reason")
    if eff_reason and str(eff_reason) in GUARD_AND_ENV_DENIAL_REASONS:
        return False
    if is_preflight_denial_observation(fields, reason=eff_reason if isinstance(eff_reason, str) else None):
        return False
    if is_unavailable_pytest_observation(fields):
        return False
    if is_sandbox_masked_git_observation(fields):
        return False
    stderr_text = str(fields.get("stderr") or "").strip()
    if stderr_text.startswith("sandbox_required") or stderr_text.startswith("Stagnation warning:"):
        return False
    status = str(fields.get("status") or "")
    exit_code = fields.get("exit_code")
    return status in {"error", "blocked", "halted"} or (exit_code is not None and exit_code != 0)


def is_inspection_command(command: tuple[str, ...] | list[str] | None) -> bool:
    """Return True if a command is purely read-only repository inspection."""
    if not command:
        return False
    parts = list(command)
    if len(parts) >= 3 and parts[0] in {"bash", "sh", "/bin/bash", "/bin/sh"} and parts[1] in {"-c", "-lc", "-cl"}:
        script_text = str(parts[2])
    else:
        script_text = " ".join(str(p) for p in parts)
    if re.search(r">>?", script_text):
        return False
    tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9_.-]+", script_text)]
    if not tokens or any(tok in _VERIFICATION_INDICATORS for tok in tokens):
        return False
    for sub in re.split(r"[;&|]+", script_text):
        sub_tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9_.-]+", sub)]
        if not sub_tokens:
            continue
        first = sub_tokens[0]
        if first == "git":
            if len(sub_tokens) <= 1 or sub_tokens[1] not in {"diff", "status", "log", "show", "branch"}:
                return False
            if any(tok.startswith("--output") for tok in sub_tokens):
                return False
        elif first not in _INSPECTION_UTILITIES:
            return False
        if first == "sed" and any(tok.startswith("-i") or tok.startswith("--in-place") for tok in sub_tokens):
            return False
        if first == "find" and any(tok == "-delete" or tok == "-exec" for tok in sub_tokens):
            return False
        if first == "sort" and any(tok == "-o" or tok.startswith("--output") for tok in sub_tokens):
            return False
    return True


_OFF_MODES = frozenset({"off", "0", "false", "disabled", "none"})


def get_governance_mode() -> str:
    """Return active runtime governance mode ('off', 'evidence', or 'full')."""
    mode = os.environ.get("ONECODE_GOVERNANCE_MODE", "evidence").strip().lower()
    if mode in _OFF_MODES:
        return "off"
    if mode == "full":
        return "full"
    return "evidence"


def is_governance_enabled() -> bool:
    """Return False when runtime optional governance is disabled for ablation or baseline mode."""
    return get_governance_mode() != "off"


_IGNORED_SCAN_DIRS = frozenset({
    ".git",
    ".onecode",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".worktrees",
    "target",
    "dist",
    "build",
    "vendor",
    ".tox",
    ".nox",
    ".eggs",
})


def is_immediate_post_mutation_verify(
    prior_steps: list[Any],
    current_action_type: str,
    current_path: str = "",
) -> bool:
    """Return True for the first contract read after an observed net disk change."""
    act = str(current_action_type).lower().strip()
    if act not in {"read_file", "read_text", "view_file"} or not prior_steps:
        return False

    norm_prior = effective_history_fields(prior_steps)
    last_mut_idx = -1
    for idx, s in enumerate(norm_prior):
        if observed_mutation_paths(s):
            last_mut_idx = idx
    if last_mut_idx < 0:
        return False

    reads_after = [
        s for s in norm_prior[last_mut_idx + 1 :]
        if s["action_type"] in {"read_file", "read_text", "view_file"}
    ]
    if is_any_test_path(current_path):
        return not any(is_any_test_path(s["path"]) for s in reads_after)
    return not any(not is_any_test_path(s["path"]) for s in reads_after)


def iter_workspace_impl_files(workspace: Path, *, limit: int = 2000) -> list[Path]:
    """Return bounded list of non-test implementation files in the workspace."""
    if not workspace.is_dir():
        return []
    collected: list[Path] = []
    for candidate in workspace.rglob("*"):
        if not candidate.is_file():
            continue
        try:
            rel = candidate.relative_to(workspace).as_posix()
        except ValueError:
            continue
        if any(part in _IGNORED_SCAN_DIRS for part in Path(rel).parts):
            continue
        if is_any_test_path(rel):
            continue
        collected.append(candidate)
        if len(collected) >= limit:
            break
    return collected

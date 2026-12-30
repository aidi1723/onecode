import codecs
import signal
from dataclasses import dataclass, replace
import json
import os
import sys
import re
import select
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.deployment_boundary import command_sandbox_mode
from onecode.kernel.command_execution_identity import capture_command_environment, record_command_environment


_NESTED_REPEAT = re.compile(r"\([^)]*[+*][^)]*\)[+*{]")


COMMAND_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "TERM",
        "SHELL",
        "USER",
        "LOGNAME",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "SYSTEMROOT",
    }
)
SENSITIVE_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "AUTH", "CREDENTIAL")
_BENIGN_FIELD_NAMES = frozenset({
    "max_tokens", "prompt_tokens", "completion_tokens", "total_tokens",
    "env_key", "task_key", "sort_key", "public_key", "public_key_pem",
    "key_paths", "api_token_set",
})
_BENIGN_FIELD_SUFFIXES = (
    "_set", "_count", "_limit", "_budget", "_length", "_size",
    "_paths", "_path", "_file", "_env", "_header", "_name", "_type",
    "_kind", "_url", "_endpoint", "_enabled", "_required", "_configured",
    "_preview", "_ttl", "_timeout", "_seconds", "_ms", "_id", "_index",
)
_SENSITIVE_FIELD_NAMES = frozenset({
    "key", "apikey", "api_key", "token", "secret", "password", "passwd",
    "passphrase", "authorization", "credential", "credentials", "auth",
    "db_pass", "db_password", "access_key", "secret_key", "private_key",
    "client_secret", "signing_key", "master_key", "auth_token", "access_token",
    "refresh_token", "id_token", "session_token", "bearer_token", "api_token",
    "webhook_secret", "x_api_key",
})
_SENSITIVE_FIELD_SEGMENTS = frozenset({
    "password", "passwd", "passphrase", "secret", "credential", "credentials", "authorization",
})
_SENSITIVE_FIELD_SUFFIXES = (
    "_api_key", "_apikey", "_access_key", "_secret_key", "_private_key",
    "_signing_key", "_auth_key", "_master_key", "_token", "_pass",
    "_password", "_passwd", "_secret",
)
QUOTED_SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    r"""(?i)(["'])([A-Za-z0-9_.-]+)\1(\s*[:=]\s*)(["'][^"'\r\n]*["']|Bearer\s+[^\s,;}"'\]]+|[^\s,;}"'\]]+)"""
)
SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    r"""(?i)\b([A-Za-z0-9_-]+)(\s*[:=]\s*)(["'][^"'\r\n]*["']|Bearer\s+[^\s,;]+|[^\s,;]+)"""
)
MAX_DIRECTORY_SCAN_ENTRIES = 10_000


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    requires_approval: bool
    runner_managed: bool = True

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        raise NotImplementedError


@dataclass(frozen=True)
class WriteTextTool(ToolDefinition):
    name: str = "write_text"
    requires_approval: bool = True
    runner_managed: bool = True

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_params(params, {"path", "content", "status_code"})
        action = {
            "action_type": "write_text",
            "path": _required_string(params, "path"),
            "content": _string_value(params, "content"),
        }
        if "status_code" in params:
            action["status_code"] = _status_code(params["status_code"])  # type: ignore
        return action

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        action = self.plan_action(params)
        res = PathGuard.write_text(workspace, action["path"], action["content"])
        return {
            "status": "completed",
            "path": action["path"],
            "summary": f"Successfully wrote {action['path']} ({len(action['content'])} chars)",
            "sha256": res.get("sha256", ""),
        }


@dataclass(frozen=True)
class PatchTextTool(ToolDefinition):
    name: str = "patch_text"
    requires_approval: bool = True
    runner_managed: bool = True

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_params(params, {"path", "search_block", "replace_block", "status_code"})
        action = {
            "action_type": "patch_text",
            "path": _required_string(params, "path"),
            "search_block": _required_string(params, "search_block"),
            "replace_block": _string_value(params, "replace_block"),
        }
        if "status_code" in params:
            action["status_code"] = _status_code(params["status_code"])  # type: ignore
        return action

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        from onecode.kernel.patching import PatchIntent, commit_patch, find_closest_patch_context

        action = self.plan_action(params)
        result = commit_patch(
            workspace,
            PatchIntent(path=action["path"], search_block=action["search_block"], replace_block=action["replace_block"]),
        )
        if result.get("reason") == "patch_search_not_found":
            return {
                **result,
                "reason": "patch_mismatch",
                "closest_context": find_closest_patch_context(workspace, action["path"], action["search_block"]),
            }
        return result


@dataclass(frozen=True)
class ReadTextTool(ToolDefinition):
    name: str = "read_text"
    requires_approval: bool = False
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_params(
            params,
            {"path", "max_bytes", "max_lines", "start_line", "end_line", "line_numbers", "status_code"},
        )
        start_line = (
            _bounded_int(params["start_line"], "start_line", 1, 1_000_000)
            if params.get("start_line") is not None
            else None
        )
        end_line = (
            _bounded_int(params["end_line"], "end_line", 1, 1_000_000)
            if params.get("end_line") is not None
            else None
        )
        if start_line is not None and end_line is not None and end_line < start_line:
            raise ValueError("end_line must be >= start_line")
        line_numbers = params.get("line_numbers", False)
        if not isinstance(line_numbers, bool):
            raise ValueError("line_numbers must be boolean")
        action = {
            "action_type": self.name,
            "path": _required_string(params, "path"),
            "max_bytes": _bounded_int(params.get("max_bytes", 200_000), "max_bytes", 1, 1_000_000),
            "max_lines": _bounded_int(params.get("max_lines", 400), "max_lines", 1, 10_000),
            "start_line": start_line,
            "end_line": end_line,
            "line_numbers": line_numbers,
        }
        return _attach_status_code(action, params)

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        action = self.plan_action(params)
        target = PathGuard.resolve_read_target(workspace, action["path"])
        if not target.exists():
            raise ValueError("path_not_found")
        if not target.is_file():
            raise ValueError("read_target_not_file")
        # Open through the guard so the handle is bound to the validated inode;
        # a plain open here would reopen the path and reintroduce the TOCTOU gap.
        with PathGuard.open_read_target(workspace, action["path"]) as handle:
            raw = handle.read(action["max_bytes"] + 1)
        byte_truncated = len(raw) > action["max_bytes"]
        text = raw[: action["max_bytes"]].decode("utf-8", errors="replace")
        lines = text.splitlines(keepends=True)
        total_lines = len(lines)
        start_idx = (action["start_line"] - 1) if action["start_line"] is not None else 0
        end_idx = action["end_line"] if action["end_line"] is not None else total_lines
        window = lines[start_idx:end_idx]
        line_truncated = len(window) > action["max_lines"]
        selected = window[: action["max_lines"]]
        if action["line_numbers"]:
            content = "".join(f"{start_idx + i + 1}: {line}" for i, line in enumerate(selected))
        else:
            content = "".join(selected)
        actual_start = (start_idx + 1) if selected else (action["start_line"] or 1)
        actual_end = (start_idx + len(selected)) if selected else (action["end_line"] or 0)
        return {
            "path": str(target.relative_to(workspace.resolve())),
            "content": content,
            "byte_count": len(content.encode("utf-8")),
            "line_count": len(selected),
            "start_line": actual_start,
            "end_line": actual_end,
            "total_lines": total_lines,
            "truncated": byte_truncated or line_truncated,
        }


@dataclass(frozen=True)
class ListFilesTool(ToolDefinition):
    name: str = "list_files"
    requires_approval: bool = False
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_params(params, {"path", "max_entries", "max_depth", "status_code"})
        action = {
            "action_type": self.name,
            "path": _optional_path(params),
            "max_entries": _bounded_int(params.get("max_entries", 200), "max_entries", 1, 5_000),
            "max_depth": _bounded_int(params.get("max_depth", 4), "max_depth", 0, 20),
        }
        return _attach_status_code(action, params)

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        action = self.plan_action(params)
        target = PathGuard.resolve_read_target(workspace, _required_string(action, "path"))
        if not target.exists():
            raise ValueError("list_target_not_found")
        root = workspace.resolve()
        candidates, truncated = _collect_bounded_files(
            target,
            root,
            max_depth=action["max_depth"],
            max_files=action["max_entries"],
        )
        files = [str(candidate.relative_to(root)) for candidate in candidates]
        return {"path": str(target.relative_to(root)), "files": files, "truncated": truncated}


@dataclass(frozen=True)
class SearchTextTool(ToolDefinition):
    name: str = "search_text"
    requires_approval: bool = False
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_params(
            params,
            {
                "query",
                "path",
                "regex",
                "max_matches",
                "max_depth",
                "max_files",
                "max_file_bytes",
                "max_total_bytes",
                "status_code",
            },
        )
        regex = params.get("regex", False)
        if not isinstance(regex, bool):
            raise ValueError("regex must be boolean")
        query = _required_string(params, "query")
        if len(query) > 2_000:
            raise ValueError("query must not exceed 2000 characters")
        if regex and _NESTED_REPEAT.search(query):
            raise ValueError("regex pattern is too expensive")
        if regex:
            try:
                re.compile(query)
            except re.error as exc:
                raise ValueError("regex pattern is invalid") from exc
        action = {
            "action_type": self.name,
            "query": query,
            "regex": regex,
            "path": _optional_path(params),
            "max_matches": _bounded_int(params.get("max_matches", 200), "max_matches", 1, 5_000),
            "max_depth": _bounded_int(params.get("max_depth", 8), "max_depth", 0, 20),
            "max_files": _bounded_int(params.get("max_files", 200), "max_files", 1, 1_000),
            "max_file_bytes": _bounded_int(
                params.get("max_file_bytes", 200_000), "max_file_bytes", 1, 1_000_000
            ),
            "max_total_bytes": _bounded_int(
                params.get("max_total_bytes", 20_000_000), "max_total_bytes", 1, 50_000_000
            ),
        }
        return _attach_status_code(action, params)

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        action = self.plan_action(params)
        target = PathGuard.resolve_read_target(workspace, _required_string(action, "path"))
        root = workspace.resolve()
        candidates, truncated = _collect_bounded_files(
            target,
            root,
            max_depth=action["max_depth"],
            max_files=action["max_files"],
        )
        matches = []  # type: ignore
        scanned_file_count = 0
        scanned_bytes = 0
        match_limit_reached = False
        for candidate in candidates:
            remaining_bytes = action["max_total_bytes"] - scanned_bytes
            if remaining_bytes <= 0:
                truncated = True
                break
            read_limit = min(action["max_file_bytes"], remaining_bytes)
            try:
                with PathGuard.open_contained(candidate.resolve(), root) as handle:
                    raw = handle.read(read_limit + 1)
            except (PathGuardError, UnicodeDecodeError, OSError):
                continue
            scanned_file_count += 1
            scanned_bytes += min(len(raw), read_limit)
            if len(raw) > read_limit:
                truncated = True
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            for line_number, line in enumerate(text.splitlines(), start=1):
                matched = _line_matches(line, action["query"], action["regex"])
                if not matched:
                    continue
                if len(matches) >= action["max_matches"]:
                    truncated = True
                    match_limit_reached = True
                    break
                matches.append(
                    {
                        "path": str(candidate.relative_to(root)),
                        "line": line_number,
                        "text": line[:500],
                    }
                )
            if match_limit_reached:
                break
        result = {
            "query": action["query"],
            "matches": matches,
            "scanned_file_count": scanned_file_count,
            "scanned_bytes": scanned_bytes,
            "truncated": truncated,
        }
        if not matches and not truncated:
            result["status"] = "completed"
            result["reason"] = "search_miss"
        return result


@dataclass(frozen=True)
class GlobFilesTool(ToolDefinition):
    name: str = "glob_files"
    requires_approval: bool = False
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_params(params, {"pattern", "path", "max_matches", "status_code"})
        pattern = _required_string(params, "pattern")
        if pattern.startswith("/") or ".." in Path(pattern).parts:
            raise ValueError("pattern must stay inside the workspace")
        action = {
            "action_type": self.name,
            "pattern": pattern,
            "path": _optional_path(params),
            "max_matches": _bounded_int(params.get("max_matches", 200), "max_matches", 1, 5_000),
        }
        return _attach_status_code(action, params)

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        from onecode.kernel.code_index import glob_workspace

        action = self.plan_action(params)
        start = PathGuard.resolve_read_target(workspace, action["path"])
        return glob_workspace(workspace, action["pattern"], start=start, max_matches=action["max_matches"])


@dataclass(frozen=True)
class OutlineTool(ToolDefinition):
    name: str = "outline"
    requires_approval: bool = False
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_params(params, {"path", "status_code"})
        action = {"action_type": self.name, "path": _required_string(params, "path")}
        return _attach_status_code(action, params)

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        from onecode.kernel.code_index import outline_python

        action = self.plan_action(params)
        return outline_python(workspace, action["path"])


@dataclass(frozen=True)
class GitStatusTool(ToolDefinition):
    name: str = "git_status"
    requires_approval: bool = False
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        if params:
            raise ValueError("git_status does not accept parameters")
        return {"action_type": self.name}

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        self.plan_action(params)
        completed = _run_git(
            workspace,
            ["status", "--short", "--untracked-files=normal"],
        )
        if completed.returncode != 0:
            raise ValueError("git_status_failed")
        lines = completed.stdout.splitlines()[:1_000]
        return {"entries": lines, "truncated": len(completed.stdout.splitlines()) > len(lines)}


@dataclass(frozen=True)
class GitDiffTool(ToolDefinition):
    name: str = "git_diff"
    requires_approval: bool = False
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        if params:
            raise ValueError("git_diff does not accept parameters")
        return {"action_type": self.name}

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        self.plan_action(params)
        parts: list[str] = []
        for args in (["diff", "--no-ext-diff", "--no-textconv"], ["diff", "--cached", "--no-ext-diff", "--no-textconv"]):
            completed = _run_git(workspace, args)
            if completed.returncode != 0:
                return {"status": "halted", "reason": "action_exception", "diff": ""}
            if completed.stdout:
                parts.append(completed.stdout)
        diff = "".join(parts)
        return {"status": "completed", "diff": diff[-100_000:], "truncated": len(diff) > 100_000}


@dataclass(frozen=True)
class GitCommitTool(ToolDefinition):
    name: str = "git_commit"
    requires_approval: bool = True
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_params(params, {"message", "paths", "status_code"})
        message = _required_string(params, "message")
        if len(message) > 500:
            raise ValueError("message is too long")
        paths = params.get("paths")
        if not isinstance(paths, list) or not paths or len(paths) > 64:
            raise ValueError("paths must be a non-empty bounded string list")
        if not all(isinstance(item, str) and item and len(item) <= 4_096 for item in paths):
            raise ValueError("paths must be a non-empty bounded string list")
        action = {"action_type": self.name, "message": message, "paths": list(paths)}
        return _attach_status_code(action, params)

    def execute(self, params: dict[str, Any], workspace: Path) -> dict[str, Any]:
        action = self.plan_action(params)
        relative_paths = [_workspace_relative(workspace, path) for path in action["paths"]]
        added = _run_git(workspace, ["add", "--", *relative_paths])
        if added.returncode != 0:
            return {"status": "halted", "reason": "action_exception"}
        committed = _run_git(
            workspace,
            ["commit", "--no-verify", "-m", action["message"], "--", *relative_paths],
        )
        if committed.returncode != 0:
            return {"status": "halted", "reason": "action_exception"}
        return {"status": "completed", "stdout": (committed.stdout or "")[-4_000:]}


_DOCKER_READY: bool | None = None


def _with_available_python(argv: list[str]) -> list[str]:
    if argv and argv[0] in {"python", "python3"} and shutil.which(argv[0]) is None:
        return [sys.executable, *argv[1:]]
    return argv


def _docker_daemon_ready() -> bool:
    global _DOCKER_READY
    if _DOCKER_READY is not None:
        return _DOCKER_READY
    if shutil.which("docker") is None:
        _DOCKER_READY = False
        return False
    try:
        probe = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        _DOCKER_READY = False
        return False
    _DOCKER_READY = probe.returncode == 0
    return _DOCKER_READY


_INTERNAL_RECEIPT_LIMITS: dict[str, int] = {
    "ONECODE_PYTEST_COMPLETION=": 4096,
    "ONECODE_UNITTEST_COMPLETE=": 4096,
    "ONECODE_UNITTEST_EXTERNAL_SKIP=": 8192,
    "ONECODE_UNITTEST_CASES=": 32768,
}
_MAX_CONTROL_RECEIPT_LINES = 16
_PREFLIGHT_DENIAL_PREFIXES = (
    "workspace_escape_denied",
    "control_plane_protected",
    "sensitive_read_denied",
)


def _matched_receipt_prefix(line: str) -> str | None:
    for prefix in _INTERNAL_RECEIPT_LIMITS:
        if line.startswith(prefix):
            return prefix
    return None


def _is_valid_control_receipt_line(line: str, prefix: str) -> bool:
    max_bytes = _INTERNAL_RECEIPT_LIMITS[prefix]
    if len(line.encode("utf-8", errors="replace")) > max_bytes:
        return False
    payload = line[len(prefix):]
    try:
        parsed = json.loads(payload)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, (dict, list))


def _extract_stream_receipts(text: str) -> list[str]:
    extracted: list[str] = []
    overflow_prefixes: set[str] = set()
    for line in text.splitlines():
        prefix = _matched_receipt_prefix(line)
        if prefix is None:
            continue
        if len(extracted) >= _MAX_CONTROL_RECEIPT_LINES:
            overflow_prefixes.add(prefix)
            continue
        if _is_valid_control_receipt_line(line, prefix):
            extracted.append(line)
        else:
            extracted.append(f"{prefix}<invalid_receipt>")
    for prefix in sorted(overflow_prefixes):
        extracted.append(f"{prefix}<overflow_receipt>")
    return extracted


def _extract_control_receipts(stdout: str, stderr: str) -> dict[str, list[str]]:
    out_lines = _extract_stream_receipts(stdout)
    err_lines = _extract_stream_receipts(stderr)
    if not out_lines and not err_lines:
        return {}
    return {"stdout": out_lines, "stderr": err_lines}


def _preflight_denial_reason(stderr: str) -> str | None:
    stripped = stderr.strip()
    for prefix in _PREFLIGHT_DENIAL_PREFIXES:
        if stripped.startswith(prefix + ":"):
            return prefix
    return None


def _run_command(
    argv: list[str],
    workspace: Path,
    timeout_seconds: float,
    on_output: Any | None = None,
    *,
    read_only_workspace: bool = False,
    sandbox_config: Any | None = None,
) -> tuple[int, str, str]:
    from onecode.kernel.native_pytest import logical_pytest_command
    from onecode.kernel.verifier import logical_unittest_command

    # Inspect the logical selection for an exact internally generated guard.
    # The actual launch remains guarded; no caller-controlled bypass flag exists.
    policy_argv = logical_unittest_command(argv) or logical_pytest_command(argv) or argv
    escape_reason = PathGuard.detect_command_workspace_escape(workspace, policy_argv)
    if escape_reason:
        return 1, "", f"workspace_escape_denied: {escape_reason}"

    control_tamper = PathGuard.detect_command_control_plane_tamper(workspace, policy_argv)
    if control_tamper:
        return 1, "", f"control_plane_protected: {control_tamper}"

    sensitive_read = PathGuard.detect_command_sensitive_read(workspace, policy_argv)
    if sensitive_read:
        return 1, "", f"sensitive_read_denied: {sensitive_read}"

    mode = command_sandbox_mode()
    use_docker = mode in {"docker", "on", "true", "1"} or (mode not in {"host", "off", "false", "0"} and _docker_daemon_ready())
    explicit_host = mode in {"host", "off", "false", "0"}
    forced_docker = mode in {"docker", "on", "true", "1"}

    if use_docker:
        # SandboxConfig accepts whole seconds. Never round a remaining budget up.
        if timeout_seconds < 1:
            raise subprocess.TimeoutExpired(argv, timeout_seconds)
        from onecode.kernel import sandbox as sandbox_runtime
        if sandbox_config is not None:
            base_cfg = replace(
                sandbox_config,
                workspace=workspace,
                timeout_seconds=int(timeout_seconds),
                workspace_read_only=read_only_workspace,
            )
        else:
            base_cfg = sandbox_runtime.SandboxConfig(
                workspace=workspace,
                timeout_seconds=int(timeout_seconds),
                workspace_read_only=read_only_workspace,
            )
        config = sandbox_runtime.with_runnable_image(base_cfg)
        if sandbox_runtime.image_platform_mismatch(config.image):
            return 1, "", "image_platform_mismatch"
        record_command_environment('docker', {
            'image': config.image, 'workdir': config.workdir, 'network': config.network,
            'workspace_read_only': config.workspace_read_only, 'read_only': config.read_only,
            'memory': config.memory, 'cpus': config.cpus, 'pids_limit': config.pids_limit,
            'tmpfs': config.tmpfs,
        })
        try:
            runner_fn = sandbox_runtime.run_in_sandbox if read_only_workspace else sandbox_runtime.run_in_reused_sandbox
            completed = runner_fn(config, sandbox_runtime.container_argv(argv))
        except subprocess.TimeoutExpired:
            raise
        except (OSError, ValueError):
            if forced_docker:
                raise
            return 1, "", "sandbox_required"
        else:
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            provision_failed = sandbox_runtime.docker_sandbox_unavailable(stderr)
            if provision_failed and not forced_docker:
                return 1, "", "sandbox_required"
            if on_output is not None and stdout:
                on_output(stdout)
            return completed.returncode, stdout, stderr
    if not explicit_host:
        return 1, "", "sandbox_required"

    argv = _with_available_python(argv)
    environment = _command_environment(workspace)
    record_command_environment('host', {'environment': environment, 'executable': argv[0], 'python': sys.version})
    if on_output is None:
        proc = subprocess.Popen(
            argv,
            cwd=workspace,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            start_new_session=True,
            env=environment,
        )
        try:
            out, err = proc.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                out, err = proc.communicate()
            except OSError:
                out, err = "", ""
            exc.output = out.encode("utf-8", errors="replace") if isinstance(out, str) else out
            exc.stderr = err.encode("utf-8", errors="replace") if isinstance(err, str) else err
            raise
        return proc.returncode, out, err

    code, out, err = _stream_host_command(argv, workspace, timeout_seconds, on_output, environment=environment)
    return code, out, err


@dataclass(frozen=True)
class RunCommandTool(ToolDefinition):
    name: str = "run_command"
    requires_approval: bool = True
    runner_managed: bool = False

    def plan_action(self, params: dict[str, Any]) -> dict[str, Any]:
        argv = params.get("argv")
        if not isinstance(argv, list) or not argv or len(argv) > 64:
            raise ValueError("argv must be a non-empty bounded string list")
        if not all(isinstance(item, str) and item and len(item) <= 65_536 for item in argv):
            raise ValueError("argv must be a non-empty bounded string list")
        _reject_unknown_params(params, {"argv", "timeout_seconds", "status_code"})
        action = {
            "action_type": self.name,
            "argv": list(argv),
            "timeout_seconds": _bounded_int(params.get("timeout_seconds", 60), "timeout_seconds", 1, 600),
        }
        return _attach_status_code(action, params)

    def execute(
        self,
        params: dict[str, Any],
        workspace: Path,
        on_output: Any | None = None,
        *,
        read_only_workspace: bool = False,
        deadline: float | None = None,
        sandbox_config: Any | None = None,
        include_control_receipts: bool = False,
    ) -> dict[str, Any]:
        action = self.plan_action(params)
        from onecode.kernel.model_budget import current_model_budget

        budget = current_model_budget()
        if budget is not None and budget.max_wallclock_seconds is not None:
            budget_deadline = budget.started_at + budget.max_wallclock_seconds
            deadline = budget_deadline if deadline is None else min(deadline, budget_deadline)
        sensitive_values = _sensitive_environment_values()
        argv = [redact_sensitive_text(item, sensitive_values=sensitive_values) for item in action["argv"]]

        def emit(chunk: str) -> None:
            if on_output is not None:
                on_output(redact_sensitive_text(chunk, sensitive_values=sensitive_values))

        execution_identity: dict[str, str] = {}
        try:
            timeout_seconds = float(action["timeout_seconds"])
            if deadline is not None:
                timeout_seconds = min(timeout_seconds, deadline - time.monotonic())
            if timeout_seconds <= 0:
                raise subprocess.TimeoutExpired(action["argv"], timeout_seconds)
            with capture_command_environment() as execution_identity:
                returncode, stdout, stderr = _run_command(
                    action["argv"],
                    workspace,
                    timeout_seconds,
                    on_output=emit if on_output is not None else None,
                    read_only_workspace=read_only_workspace,
                    sandbox_config=sandbox_config,
                )
        except subprocess.TimeoutExpired as exc:
            raw_out = exc.stdout if isinstance(exc.stdout, (str, bytes)) else ""
            raw_err = exc.stderr if isinstance(exc.stderr, (str, bytes)) else ""
            partial_out = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else str(raw_out)
            partial_err = raw_err.decode("utf-8", errors="replace") if isinstance(raw_err, bytes) else str(raw_err)
            partial_out = redact_sensitive_text(partial_out, sensitive_values=sensitive_values)
            partial_err = redact_sensitive_text(partial_err, sensitive_values=sensitive_values)
            return {
                "status": "halted",
                "reason": "command_timeout",
                "environment_id": execution_identity.get("environment_id", ""),
                "argv": argv,
                "returncode": None,
                "stdout": partial_out[-100_000:],
                "stderr": partial_err[-100_000:],
                "truncated": len(partial_out) > 100_000 or len(partial_err) > 100_000,
            }
        raw_stdout, raw_stderr = stdout, stderr
        control_receipts: dict[str, list[str]] = {}
        if include_control_receipts:
            from onecode.kernel.native_pytest import logical_pytest_command
            from onecode.kernel.verifier import logical_unittest_command

            if (
                logical_pytest_command(action["argv"]) is not None
                or logical_unittest_command(action["argv"]) is not None
            ):
                control_receipts = _extract_control_receipts(raw_stdout, raw_stderr)
        stdout = redact_sensitive_text(stdout, sensitive_values=sensitive_values)
        stderr = redact_sensitive_text(stderr, sensitive_values=sensitive_values)
        if stderr.strip() == "image_platform_mismatch":
            return {
                "argv": argv,
                "returncode": None,
                "stdout": "",
                "stderr": stderr,
                "truncated": False,
                "status": "halted",
                "reason": "image_platform_mismatch",
            }
        result: dict[str, Any] = {
            "argv": argv,
            "returncode": returncode,
            "environment_id": execution_identity.get("environment_id", ""),
            "stdout": stdout[-100_000:],
            "stderr": stderr[-100_000:],
            "truncated": len(stdout) > 100_000 or len(stderr) > 100_000,
        }
        if control_receipts:
            result["control_receipts"] = control_receipts
        if returncode != 0:
            preflight_reason = _preflight_denial_reason(stderr)
            if preflight_reason is not None and returncode == 1 and not stdout.strip():
                result["status"] = "blocked"
                result["reason"] = preflight_reason
                result["command_attempted"] = False
            else:
                from onecode.kernel.sandbox import container_executable_missing

                missing_bin = container_executable_missing(stderr)
                if missing_bin is not None:
                    result["status"] = "error"
                    result["reason"] = "tool_not_found"
                    result["missing_executable"] = missing_bin
        return result


class ToolRegistry:
    def __init__(self, tools: list[ToolDefinition] | None = None) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        for tool in tools or []:
            self.register(tool)

    def register(self, tool: ToolDefinition) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)


def tool_requires_approval(tool_name: str) -> bool:
    if tool_name.startswith("mcp."):
        server, dot, remote = tool_name.removeprefix("mcp.").partition(".")
        return bool(dot) and _mcp_name_segment(server) and _mcp_name_segment(remote)
    tool = default_tool_registry().get(tool_name)
    return tool is not None and tool.requires_approval


def _mcp_name_segment(value: str) -> bool:
    return bool(value) and len(value) <= 64 and value.replace("-", "").replace("_", "").isalnum()


def default_tool_registry() -> ToolRegistry:
    return ToolRegistry(
        [
            WriteTextTool(),
            PatchTextTool(),
            ReadTextTool(),
            ListFilesTool(),
            SearchTextTool(),
            GlobFilesTool(),
            OutlineTool(),
            GitStatusTool(),
            GitDiffTool(),
            GitCommitTool(),
            RunCommandTool(),
        ]
    )


def _line_matches(line: str, query: str, regex: bool) -> bool:
    if not regex:
        return query in line
    return re.search(query, line) is not None


def _required_string(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _string_value(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _optional_path(params: dict[str, Any]) -> str:
    value = params.get("path", ".")
    if not isinstance(value, str) or not value:
        raise ValueError("path must be a non-empty string")
    return value


def _attach_status_code(action: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    if "status_code" in params:
        action["status_code"] = _status_code(params["status_code"])
    return action


def _status_code(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 63:
        raise ValueError("status_code must be between 0 and 63")
    return value


def _reject_unknown_params(params: dict[str, Any], allowed: set[str]) -> None:
    unknown = set(params) - allowed
    if unknown:
        rejected = ", ".join(sorted(unknown))
        accepted = ", ".join(sorted(allowed))
        raise ValueError(f"unknown tool parameters: {rejected}. accepted parameters: {accepted}")


def _collect_bounded_files(
    target: Path,
    root: Path,
    *,
    max_depth: int,
    max_files: int,
) -> tuple[list[Path], bool]:
    if target.is_symlink():
        return [], True
    if target.is_file():
        return [target], False

    files: list[Path] = []
    directories: list[tuple[Path, int]] = [(target, 0)]
    scanned_entries = 0
    while directories:
        directory, directory_depth = directories.pop(0)
        try:
            with os.scandir(directory) as iterator:
                entries = []
                for entry in iterator:
                    scanned_entries += 1
                    if scanned_entries > MAX_DIRECTORY_SCAN_ENTRIES:
                        return files, True
                    entries.append(entry)
        except OSError:
            continue
        for entry in sorted(entries, key=lambda item: item.name):
            candidate = Path(entry.path)
            relative = candidate.relative_to(root)
            if entry.is_symlink() or PathGuard.is_sensitive_read_path(relative) or ".onecode" in relative.parts:
                continue
            candidate_depth = directory_depth + 1
            try:
                if entry.is_file(follow_symlinks=False):
                    if candidate_depth > max_depth:
                        continue
                    if len(files) >= max_files:
                        return files, True
                    files.append(candidate)
                elif entry.is_dir(follow_symlinks=False) and candidate_depth < max_depth:
                    directories.append((candidate, candidate_depth))
            except OSError:
                continue
    return files, False


def _workspace_relative(workspace: Path, relative_path: str) -> str:
    target = PathGuard.resolve_target(workspace, relative_path)
    return target.relative_to(workspace.resolve()).as_posix()


def _git_environment(workspace: Path) -> dict[str, str]:
    environment = _command_environment(workspace)
    environment.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return environment


def _git_argv(args: list[str]) -> list[str]:
    return [
        "git",
        "--no-pager",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        f"core.attributesFile={os.devnull}",
        "-c",
        "diff.external=",
        "-c",
        "diff.tool=",
        "-c",
        "diff.textconv=false",
        "-c",
        "core.textconv=false",
        "-c",
        "filter.lfs.smudge=",
        "-c",
        "filter.lfs.clean=",
        *args,
    ]


def _run_git(workspace: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _git_argv(args),
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env=_git_environment(workspace),
    )


def _stream_host_command(
    argv: list[str],
    workspace: Path,
    timeout_seconds: float,
    on_output: Any,
    *,
    environment: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    import os
    proc = subprocess.Popen(
        argv,
        cwd=workspace,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment if environment is not None else _command_environment(workspace),
        shell=False,
        start_new_session=True,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    try:
        if proc.stdout is None or proc.stderr is None:
            raise RuntimeError("command stdio was not captured")
        streams: dict[Any, list[str]] = {proc.stdout: out_chunks, proc.stderr: err_chunks}
        decoders = {
            proc.stdout: codecs.getincrementaldecoder("utf-8")("replace"),
            proc.stderr: codecs.getincrementaldecoder("utf-8")("replace"),
        }
        open_streams = [proc.stdout, proc.stderr]
        while open_streams:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            ready, _, _ = select.select(open_streams, [], [], remaining)
            if not ready:
                timed_out = True
                break
            for pipe in ready:
                chunk = os.read(pipe.fileno(), 4096)
                if not chunk:
                    tail = decoders[pipe].decode(b"", final=True)
                    if tail:
                        streams[pipe].append(tail)
                        on_output(tail)
                    open_streams.remove(pipe)
                    continue
                text = decoders[pipe].decode(chunk, final=False)
                if text:
                    streams[pipe].append(text)
                    on_output(text)
        if timed_out:
            os.killpg(proc.pid, signal.SIGTERM)
            raise subprocess.TimeoutExpired(
                argv,
                timeout_seconds,
                output="".join(out_chunks),
                stderr="".join(err_chunks),
            )
        return proc.wait(timeout=5), "".join(out_chunks), "".join(err_chunks)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=5)
        for handle in (proc.stdout, proc.stderr):
            if handle is not None:
                handle.close()


def sensitive_command_environment(workspace: Path) -> dict[str, str]:
    """Public alias for the allowlisted subprocess environment.

    Any host-side execution of model-authored code must use this instead of
    copying ``os.environ``: it drops provider keys and points ``HOME`` at the
    workspace so tools cannot read user dotfiles.
    """
    return _command_environment(workspace)


def _trusted_command_path(raw_path: str, workspace: Path) -> str:
    """Keep only absolute non-workspace directories from PATH to avoid shadowed host tools."""
    try:
        ws_root = workspace.resolve()
    except OSError:
        ws_root = workspace
    kept: list[str] = []
    for entry in raw_path.split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned or cleaned == ".":
            continue
        if not os.path.isabs(cleaned):
            continue
        if ".." in Path(cleaned).parts:
            continue
        try:
            resolved = Path(cleaned).resolve()
        except OSError:
            continue
        if resolved == ws_root or ws_root in resolved.parents:
            continue
        kept.append(cleaned)
    return os.pathsep.join(kept) if kept else "/usr/bin:/bin"


def _command_environment(workspace: Path) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if key in COMMAND_ENV_ALLOWLIST}
    environment["PATH"] = _trusted_command_path(environment.get("PATH", os.defpath), workspace)
    environment["HOME"] = str(workspace.resolve())
    environment["_ONECODE_GUARD_WORKSPACE"] = str(workspace.resolve())
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    ws_str = str(workspace.resolve())
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = f"{ws_str}:{existing}" if existing else ws_str
    return environment


_NON_SECRET_ENV_VALUES = frozenset({"true", "false", "null", "none", "yes", "no", "off", "on"})


def _sensitive_environment_values() -> tuple[str, ...]:
    values = {
        value
        for key, value in os.environ.items()
        if value
        and len(value) >= 4
        and value.strip().lower() not in _NON_SECRET_ENV_VALUES
        and any(marker in key.upper() for marker in SENSITIVE_ENV_MARKERS)
    }

    def _add_secret(candidate: Any) -> None:
        if not isinstance(candidate, str):
            return
        cleaned = candidate.strip()
        if len(cleaned) >= 4 and cleaned.lower() not in _NON_SECRET_ENV_VALUES:
            values.add(cleaned)

    def _add_endpoint_secrets(candidate: Any) -> None:
        if not isinstance(candidate, str) or "://" not in candidate:
            return
        try:
            parts = urlsplit(candidate.strip())
        except ValueError:
            return
        if parts.password:
            _add_secret(parts.password)
            _add_secret(unquote(parts.password))

    raw_fb_env = os.environ.get("ONECODE_FALLBACK_ENDPOINTS", "").strip()
    if raw_fb_env:
        try:
            parsed_fb = json.loads(raw_fb_env)
        except (ValueError, TypeError):
            parsed_fb = None
        if isinstance(parsed_fb, list):
            for entry in parsed_fb:
                if isinstance(entry, dict):
                    _add_secret(entry.get("api_key"))
                    _add_endpoint_secrets(entry.get("endpoint") or entry.get("base_url") or entry.get("url"))
    try:
        from onecode.kernel.model_config import read_model_config

        stored = read_model_config(include_secret=True)
        _add_secret(stored.get("api_key"))
        _add_endpoint_secrets(stored.get("endpoint") or stored.get("base_url") or stored.get("url"))
        raw_fallbacks = stored.get("fallback_endpoints")
        if isinstance(raw_fallbacks, list):
            for entry in raw_fallbacks:
                if isinstance(entry, dict):
                    _add_secret(entry.get("api_key"))
                    _add_endpoint_secrets(entry.get("endpoint") or entry.get("base_url") or entry.get("url"))
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return tuple(sorted(values, key=len, reverse=True))


SECRET_VALUE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_\-])("
    r"sk-[A-Za-z0-9_\-]{12,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[abprs]-[A-Za-z0-9\-]{10,}"
    r"|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
    r")"
)


def _is_sensitive_field_name(name: str) -> bool:
    norm = name.strip().lower().replace("-", "_")
    if not norm or norm in _BENIGN_FIELD_NAMES or norm.endswith(_BENIGN_FIELD_SUFFIXES):
        return False
    if norm in _SENSITIVE_FIELD_NAMES:
        return True
    if any(seg in _SENSITIVE_FIELD_SEGMENTS for seg in norm.split("_")):
        return True
    return norm.endswith(_SENSITIVE_FIELD_SUFFIXES)


def _redact_inline_patterns(text: str) -> str:
    redacted = QUOTED_SENSITIVE_ASSIGNMENT_PATTERN.sub(_redact_quoted_match, text)
    redacted = SENSITIVE_ASSIGNMENT_PATTERN.sub(_redact_plain_match, redacted)
    redacted = SECRET_VALUE_PATTERN.sub("[REDACTED]", redacted)
    return redacted


def _redact_structured_value(value: Any, *, redact_strings: bool = False) -> Any:
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and _is_sensitive_field_name(k):
                if isinstance(v, dict) or isinstance(v, list):
                    redacted[k] = _redact_structured_value(v, redact_strings=redact_strings)
                elif isinstance(v, str):
                    redacted[k] = "[REDACTED]" if v else v
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    redacted[k] = "[REDACTED]"
                else:
                    redacted[k] = v
            else:
                redacted[k] = _redact_structured_value(v, redact_strings=redact_strings)
        return redacted
    if isinstance(value, list):
        return [_redact_structured_value(item, redact_strings=redact_strings) for item in value]
    if redact_strings and isinstance(value, str):
        return _redact_inline_patterns(value)
    return value


def _try_redact_ndjson_document(text: str) -> str | None:
    lines = text.splitlines(keepends=True)
    if not any(line.strip() for line in lines):
        return None
    saw_json_dict = False
    out: list[str] = []
    for line in lines:
        if not line.strip():
            out.append(line)
            continue
        ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        body = line[: -len(ending)] if ending else line
        parsed: Any = None
        if body.lstrip().startswith("{"):
            try:
                parsed = json.loads(body)
            except (ValueError, TypeError):
                parsed = None
        if isinstance(parsed, dict):
            saw_json_dict = True
            out.append(json.dumps(_redact_structured_value(parsed, redact_strings=True), ensure_ascii=False) + ending)
        else:
            out.append(_redact_inline_patterns(body) + ending)
    return "".join(out) if saw_json_dict else None


def _try_redact_json_document(text: str) -> str:
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return text
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(parsed, (dict, list)):
        return text
    redacted_obj = _redact_structured_value(parsed, redact_strings=True)
    dumped = json.dumps(redacted_obj, ensure_ascii=False)
    if text.endswith("\n") and not dumped.endswith("\n"):
        dumped += "\n"
    return dumped


def _redact_quoted_match(match: re.Match[str]) -> str:
    quote, key, sep, val = match.groups()
    if not _is_sensitive_field_name(key):
        return match.group(0)
    stripped = val.strip()
    if stripped in {"{", "["} or stripped.lower() in {"true", "false", "null", "none"}:
        return match.group(0)
    if (stripped.startswith('"') and stripped.endswith('"')) or (stripped.startswith("'") and stripped.endswith("'")):
        vq = stripped[0]
        return f"{quote}{key}{quote}{sep}{vq}[REDACTED]{vq}"
    return f"{quote}{key}{quote}{sep}[REDACTED]"


def _redact_plain_match(match: re.Match[str]) -> str:
    key, sep, val = match.groups()
    if not _is_sensitive_field_name(key):
        return match.group(0)
    stripped = val.strip()
    if stripped in {"{", "["} or stripped.lower() in {"true", "false", "null", "none"}:
        return match.group(0)
    if (stripped.startswith('"') and stripped.endswith('"')) or (stripped.startswith("'") and stripped.endswith("'")):
        vq = stripped[0]
        return f"{key}{sep}{vq}[REDACTED]{vq}"
    return f"{key}{sep}[REDACTED]"


def redact_sensitive_text(text: str, *, sensitive_values: tuple[str, ...] | None = None) -> str:
    """Mask known secret values and secret-looking tokens in captured output.

    Substituting only the exact environment values misses keys that arrive from
    files or provider responses, so JSON parsing, quoted field matching, plain
    assignment matching, and well-known token prefixes are applied before text
    reaches traces, ledgers, or prompt context.
    """
    redacted = text
    for value in sensitive_values if sensitive_values is not None else _sensitive_environment_values():
        redacted = redacted.replace(value, "[REDACTED]")
    single_json = _try_redact_json_document(redacted)
    if single_json != redacted:
        return single_json
    stripped = redacted.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(redacted)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return single_json
    ndjson_redacted = _try_redact_ndjson_document(redacted)
    if ndjson_redacted is not None:
        return ndjson_redacted
    return _redact_inline_patterns(redacted)

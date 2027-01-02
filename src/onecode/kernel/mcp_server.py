"""Stdio MCP server for OneCode ledger, sandbox, verifier, diagnostics, and symbol locator tools.

Launch with ``python -m onecode.kernel.mcp_server`` or ``onecode mcp``. The process speaks
newline-delimited JSON-RPC 2.0.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
import sys
from typing import Any

from onecode import __version__
from onecode.kernel.execution_tools import redact_sensitive_text
from onecode.kernel.path_guard import require_allowed_workspace


def _redacted(value: Any) -> str:
    return redact_sensitive_text(str(value))

PROTOCOL_VERSION = "2024-11-05"
_TOOLS = (
    {
        "name": "onecode_ledger",
        "description": "列出指定工作区的 OneCode 运行账本摘要。",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string"}},
            "required": ["workspace"],
        },
    },
    {
        "name": "onecode_sandbox",
        "description": "运行有界 OneCode 沙箱冒烟检查（不接受调用方自定义命令）。",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string"}},
            "required": ["workspace"],
        },
    },
    {
        "name": "onecode_verify",
        "description": "通过 OneCode 验证器运行工作区 unittest 测试或指定的校验器预设/策略。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "verifier": {"type": "string"},
            },
            "required": ["workspace"],
        },
    },
    {
        "name": "onecode_doctor",
        "description": "运行 OneCode 环境诊断、Docker 沙箱就绪状态与部署边界检查。",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "onecode_locate",
        "description": "根据 traceback 或符号名称定位工作区符号与故障根因位置。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "traceback": {"type": "string"},
                "symbol": {"type": "string"},
                "max_candidates": {"type": "integer"},
            },
            "required": ["workspace"],
        },
    },
    {
        "name": "onecode_audit",
        "description": "校验指定工作区的 OneCode WAL 账本并输出证据指标。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "status_code": {"type": "integer"},
            },
            "required": ["workspace"],
        },
    },
    {
        "name": "onecode_inspect",
        "description": "查看指定 OneCode 运行的状态、交付结论、验证回执与回滚状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "run_id": {"type": "string"},
            },
            "required": ["workspace", "run_id"],
        },
    },
    {
        "name": "onecode_verifier_presets",
        "description": "列出内置校验器预设及工作区校验策略 ID。",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string"}},
            "required": ["workspace"],
        },
    },
    {
        "name": "onecode_run_task",
        "description": "在护栏与失败回滚保护下，于工作区执行有界自主 OneCode 编码或只读检查任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "task": {"type": "string"},
                "agent_mode": {"type": "string", "enum": ["terminal", "phased_terminal", "classic"]},
                "execution_scope": {"type": "string", "enum": ["read_only", "patch_guarded", "full_terminal"]},
                "rollback_on_failure": {"type": "boolean"},
                "max_turns": {"type": "integer", "minimum": 1, "maximum": 50},
                "verifier": {"type": "string"},
                "run_id": {"type": "string"},
            },
            "required": ["workspace", "task"],
        },
    },
    {
        "name": "onecode_resume",
        "description": "在护栏与失败回滚保护下，于工作区断点续跑此前的 OneCode 运行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "run_id": {"type": "string"},
                "message": {"type": "string"},
                "agent_mode": {"type": "string", "enum": ["terminal", "phased_terminal", "classic"]},
                "execution_scope": {"type": "string", "enum": ["read_only", "patch_guarded", "full_terminal"]},
                "rollback_on_failure": {"type": "boolean"},
                "max_turns": {"type": "integer", "minimum": 1, "maximum": 50},
                "verifier": {"type": "string"},
            },
            "required": ["workspace", "run_id"],
        },
    },
    {
        "name": "onecode_recover_workspace",
        "description": "预览或显式采纳当前工作区基线（用于人工修改后解除 asset_hash_mismatch，不认证测试通过）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "action": {"type": "string", "enum": ["preview", "adopt"]},
                "reason": {"type": "string"},
            },
            "required": ["workspace"],
        },
    },
)


def handle_mcp_message(
    message: dict[str, Any],
    *,
    notify: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any] | None:
    """Answer one JSON-RPC message. Notifications return None."""
    if "id" not in message:
        return None
    request_id = message.get("id")
    method = message.get("method")
    raw_params = message.get("params")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
    if method == "initialize":
        return _result(request_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "onecode", "version": __version__},
        })
    if method == "tools/list":
        return _result(request_id, {"tools": list(_TOOLS)})
    if method == "tools/call":
        return _result(request_id, _call_tool(params, notify=notify))
    return _error(request_id, -32601, "method not found")


def serve_stdio(stdin: Any = None, stdout: Any = None) -> None:
    reader = stdin if stdin is not None else sys.stdin
    writer = stdout if stdout is not None else sys.stdout

    def _emit_notification(method: str, params: dict[str, Any]) -> None:
        try:
            writer.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False, separators=(",", ":")) + "\n")
            writer.flush()
        except OSError:
            return

    def _notify_progress(params: dict[str, Any]) -> None:
        _emit_notification("notifications/progress", params)

    for line in reader:
        if not str(line).strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            writer.write(json.dumps(_error(None, -32700, "parse error"), separators=(",", ":")) + "\n")
            writer.flush()
            continue
        if not isinstance(message, dict):
            continue
        response = handle_mcp_message(message, notify=_notify_progress)
        if response is None:
            continue
        writer.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
        writer.flush()


def _progress_token_from_params(params: dict[str, Any]) -> str | int | None:
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    token = meta.get("progressToken")
    if isinstance(token, bool):
        return None
    return token if isinstance(token, (str, int)) else None


def _call_tool(
    params: dict[str, Any],
    *,
    notify: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    name = params.get("name")
    raw_args = params.get("arguments")
    arguments: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    progress_token = _progress_token_from_params(params)

    if name == "onecode_doctor":
        return _text(_doctor())

    try:
        workspace = _workspace(arguments.get("workspace"))
    except ValueError as exc:
        return _text({"status": "failed", "reason": _redacted(exc)}, is_error=True)

    if name == "onecode_ledger":
        return _text(_ledger(workspace))
    if name == "onecode_sandbox":
        return _text(_sandbox(workspace))
    if name == "onecode_verify":
        raw_verifier = arguments.get("verifier")
        verifier_id = raw_verifier.strip() if isinstance(raw_verifier, str) and raw_verifier.strip() else None
        try:
            verified = _verify(workspace, verifier=verifier_id)
        except ValueError as exc:
            return _text({"status": "failed", "reason": _redacted(exc), "workspace": str(workspace)}, is_error=True)
        return _text(verified, is_error=verified.get("status") == "failed")
    if name == "onecode_locate":
        tb = str(arguments.get("traceback") or "")
        symbol = str(arguments.get("symbol") or "").strip()
        raw_mc = arguments.get("max_candidates", 5)
        mc = int(raw_mc) if isinstance(raw_mc, int) and not isinstance(raw_mc, bool) and raw_mc > 0 else 5
        located = _locate(workspace, tb, symbol=symbol, max_candidates=mc)
        return _text(located, is_error=located.get("status") == "failed")
    if name == "onecode_audit":
        raw_code = arguments.get("status_code")
        status_code = int(raw_code) if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
        audit = _audit(workspace, status_code=status_code)
        return _text(audit, is_error=audit["status"] == "failed")
    if name == "onecode_inspect":
        return _handle_inspect(workspace, arguments)
    if name == "onecode_verifier_presets":
        return _text(_verifier_presets(workspace))
    if name == "onecode_run_task":
        return _handle_run_task(workspace, arguments, is_resume=False, progress_token=progress_token, notify=notify)
    if name == "onecode_resume":
        return _handle_run_task(workspace, arguments, is_resume=True, progress_token=progress_token, notify=notify)
    if name == "onecode_recover_workspace":
        return _handle_recover_workspace(workspace, arguments)
    return _text({"status": "failed", "reason": "unknown_tool"}, is_error=True)


def _workspace(value: object) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("workspace is required")
    workspace = Path(value).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("workspace must be an existing directory")
    return require_allowed_workspace(workspace, allow_unconfigured=True)


def _ledger(workspace: Path) -> dict[str, Any]:
    from onecode.kernel.run_inspection import list_runs

    payload = list_runs(workspace)
    runs = payload.get("runs") if isinstance(payload, dict) else []
    summaries = []
    for run in runs if isinstance(runs, list) else []:
        if not isinstance(run, dict):
            continue
        summaries.append({
            "run_id": run.get("run_id"),
            "status": run.get("status"),
            "reason": run.get("reason"),
            "host_reward": run.get("host_reward"),
        })
    return {"status": "completed", "workspace": str(workspace), "runs": summaries}


def _sandbox(workspace: Path) -> dict[str, Any]:
    from onecode.kernel.sandbox import SandboxConfig, run_sandbox_smoke

    result = run_sandbox_smoke(SandboxConfig(workspace=workspace))
    return {"status": result.get("status"), "reason": result.get("reason"), "workspace": str(workspace)}


def _verify(workspace: Path, verifier: str | None = None) -> dict[str, Any]:
    from onecode.kernel.sandbox import SandboxConfig
    from onecode.kernel.verifier import VerifierSpec, resolve_verifier_specs, run_verifier

    if verifier is not None:
        specs = resolve_verifier_specs(workspace, verifier)
        if not specs:
            return {"status": "skipped", "reason": "verifier_not_selected", "workspace": str(workspace)}
        spec = specs[0]
        checked = run_verifier(
            workspace,
            spec,
            sandbox_config=SandboxConfig(workspace=workspace, timeout_seconds=60),
        )
        from onecode.kernel.execution_tools import redact_sensitive_text

        return {
            "status": checked.status,
            "reason": checked.reason,
            "verifier_id": checked.id,
            "exit_code": checked.exit_code,
            "stdout_tail": redact_sensitive_text(checked.stdout_tail)[-1000:],
            "stderr_tail": redact_sensitive_text(checked.stderr_tail)[-1000:],
            "workspace": str(workspace),
        }
    from onecode.kernel.native_verifiers import (
        detect_default_workspace_verifier,
        should_fallback_to_python_unittest,
    )

    default_spec = detect_default_workspace_verifier(workspace, timeout_ms=60_000)
    if default_spec is None:
        if not should_fallback_to_python_unittest(workspace):
            return {"status": "skipped", "reason": "tests_absent", "workspace": str(workspace)}
        default_spec = VerifierSpec(
            id="python-unittest",
            command=["python3", "-m", "unittest", "discover", "-s", "tests"],
            cwd=".",
            timeout_ms=60_000,
        )
    checked = run_verifier(
        workspace,
        default_spec,
        sandbox_config=SandboxConfig(workspace=workspace, timeout_seconds=60),
    )
    from onecode.kernel.execution_tools import redact_sensitive_text

    return {
        "status": checked.status,
        "reason": checked.reason,
        "verifier_id": checked.id,
        "exit_code": checked.exit_code,
        "stdout_tail": redact_sensitive_text(checked.stdout_tail)[-1000:],
        "stderr_tail": redact_sensitive_text(checked.stderr_tail)[-1000:],
        "workspace": str(workspace),
    }


_ALLOWED_MCP_AGENT_MODES = frozenset({"terminal", "phased_terminal", "classic"})
_ALLOWED_MCP_SCOPES = frozenset({"read_only", "patch_guarded", "full_terminal"})


def _verifier_presets(workspace: Path) -> dict[str, Any]:
    from onecode.kernel.verifier import DEFAULT_VERIFIER_POLICY_PATH, load_verifier_policy, verifier_policy_presets_summary

    summary = verifier_policy_presets_summary()
    policy_path = workspace / DEFAULT_VERIFIER_POLICY_PATH
    policy_present = policy_path.is_file()
    policy_verifiers: list[str] = []
    if policy_present:
        try:
            policy = load_verifier_policy(policy_path)
            policy_verifiers = sorted(policy.specs.keys())
        except (OSError, ValueError):
            policy_verifiers = []
    return {
        "status": "completed",
        "workspace": str(workspace),
        "presets": summary.get("presets", []),
        "policy_present": policy_present,
        "policy_verifiers": policy_verifiers,
    }


def _compact_verifier_items(raw_items: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list):
        return []
    from onecode.kernel.execution_tools import redact_sensitive_text

    compact: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        compact.append({
            "id": item.get("id"),
            "status": item.get("status"),
            "reason": item.get("reason"),
            "exit_code": item.get("exit_code"),
            "stderr_tail": redact_sensitive_text(str(item.get("stderr_tail") or ""))[-400:],
        })
    return compact


def _compact_mcp_run_summary(workspace: Path, result: dict[str, Any]) -> dict[str, Any]:
    from onecode.kernel.shell_projection import attach_shell_projection

    projected = attach_shell_projection(result)
    modified = result.get("modified_files")
    modified_list = [str(p) for p in modified if isinstance(p, str)][:50] if isinstance(modified, list) else []
    return {
        "status": result.get("status"),
        "run_id": result.get("run_id"),
        "agent_mode": result.get("agent_mode"),
        "delivery_status": result.get("delivery_status"),
        "reason": result.get("reason"),
        "detail": result.get("detail"),
        "turns_completed": result.get("turns_completed"),
        "modified_files": modified_list,
        "verifier_results": _compact_verifier_items(result.get("verifier_results")),
        "rollback": result.get("rollback") if isinstance(result.get("rollback"), dict) else None,
        "shell_projection": projected.get("shell_projection"),
        "workspace": str(workspace),
    }


def _handle_recover_workspace(workspace: Path, arguments: dict[str, Any]) -> dict[str, Any]:
    from onecode.kernel.workspace_recovery import adopt_workspace_baseline, recovery_preview

    action = str(arguments.get("action") or "preview").strip().lower()
    if action not in {"preview", "adopt"}:
        return _text({"status": "failed", "reason": "invalid_action", "detail": "action must be preview or adopt"}, is_error=True)
    try:
        preview = recovery_preview(workspace)
        if action == "preview":
            return _text({"status": "completed", "workspace": str(workspace), "preview": preview})
        reason = str(arguments.get("reason") or "").strip()
        if not reason:
            return _text({"status": "failed", "reason": "missing_reason", "detail": "reason is required when action=adopt"}, is_error=True)
        if not preview.get("wal_head"):
            return _text({"status": "failed", "reason": "no_wal_head", "detail": "workspace has no WAL entries to adopt from"}, is_error=True)
        adopted = adopt_workspace_baseline(
            workspace,
            expected_wal_head=str(preview["wal_head"]),
            expected_input_sha256=str(preview["input_sha256"]),
            reason=reason,
        )
        return _text({
            "status": "completed",
            "workspace": str(workspace),
            "run_id": adopted.get("run_id"),
            "delivery_status": adopted.get("delivery_status"),
            "workspace_recovery": adopted.get("workspace_recovery"),
        })
    except (OSError, ValueError) as exc:
        return _text({"status": "failed", "reason": type(exc).__name__, "detail": _redacted(exc), "workspace": str(workspace)}, is_error=True)


def _handle_inspect(workspace: Path, arguments: dict[str, Any]) -> dict[str, Any]:
    from onecode.kernel.run_id import validate_run_id
    from onecode.kernel.run_inspection import inspect_run

    raw_run_id = arguments.get("run_id")
    if not isinstance(raw_run_id, str) or not raw_run_id.strip():
        return _text({"status": "failed", "reason": "invalid_run_id", "detail": "run_id is required"}, is_error=True)
    try:
        run_id = validate_run_id(raw_run_id.strip())
    except ValueError as exc:
        return _text({"status": "failed", "reason": "invalid_run_id", "detail": _redacted(exc)}, is_error=True)
    exit_code, result = inspect_run(workspace, run_id)
    summary = _compact_mcp_run_summary(workspace, result if isinstance(result, dict) else {"run_id": run_id})
    summary["exit_code"] = exit_code
    return _text(summary, is_error=exit_code != 0)


def _handle_run_task(
    workspace: Path,
    arguments: dict[str, Any],
    *,
    is_resume: bool,
    progress_token: str | int | None = None,
    notify: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    from onecode.kernel.effective_model_config import model_timeout_seconds_from_env, resolve_effective_model_config
    from onecode.kernel.model_config import read_model_config
    from onecode.kernel.model_loop import run_model_task
    from onecode.kernel.model_provider import MissingModelApiKey, ModelProviderError
    from onecode.kernel.run_id import RunIdConflict, validate_optional_run_id, validate_run_id
    from onecode.kernel.sandbox import SandboxConfig
    from onecode.kernel.verifier import resolve_verifier_specs

    try:
        agent_mode = str(arguments.get("agent_mode") or os.environ.get("ONECODE_AGENT_MODE") or "terminal").strip().lower()
        if agent_mode not in _ALLOWED_MCP_AGENT_MODES:
            raise ValueError(f"unsupported agent_mode: {agent_mode}")
        scope = str(
            arguments.get("execution_scope") or os.environ.get("ONECODE_EXECUTION_SCOPE") or "patch_guarded"
        ).strip().lower()
        if scope not in _ALLOWED_MCP_SCOPES:
            raise ValueError(f"unsupported execution_scope: {scope}")
        raw_rollback = arguments.get("rollback_on_failure", True)
        if not isinstance(raw_rollback, bool):
            raise ValueError("rollback_on_failure must be a boolean")
        raw_turns = arguments.get("max_turns")
        max_turns: int | None = None
        if raw_turns is not None:
            if isinstance(raw_turns, bool) or not isinstance(raw_turns, int) or not 1 <= raw_turns <= 50:
                raise ValueError("max_turns must be an integer between 1 and 50")
            max_turns = raw_turns
        raw_verifier = arguments.get("verifier")
        verifier_specs = resolve_verifier_specs(workspace, raw_verifier if isinstance(raw_verifier, str) else None)
        if is_resume:
            raw_rid = arguments.get("run_id")
            if not isinstance(raw_rid, str) or not raw_rid.strip():
                raise ValueError("run_id is required")
            resume_run_id = validate_run_id(raw_rid.strip())
            new_run_id = None
            raw_msg = arguments.get("message")
            task = raw_msg.strip() if isinstance(raw_msg, str) and raw_msg.strip() else f"继续运行 {resume_run_id}"
        else:
            raw_task = arguments.get("task")
            if not isinstance(raw_task, str) or not raw_task.strip():
                raise ValueError("task is required")
            task = raw_task.strip()
            raw_rid = arguments.get("run_id")
            new_run_id = validate_optional_run_id(raw_rid.strip() if isinstance(raw_rid, str) and raw_rid.strip() else None)
            resume_run_id = None
        effective_model = resolve_effective_model_config(os.environ, read_model_config(include_secret=True))
        timeout_seconds = model_timeout_seconds_from_env()
        approval_mode = os.environ.get("ONECODE_APPROVAL_MODE", "").strip().lower() or "scoped_auto"
        if approval_mode not in {"strict", "scoped_auto"}:
            approval_mode = "scoped_auto"
        on_turn: Callable[[dict[str, Any]], None] | None = None
        if progress_token is not None and notify is not None:
            def _emit_turn_progress(event: dict[str, Any]) -> None:
                raw_turn = event.get("turn_index") if event.get("turn_index") is not None else event.get("turn")
                progress = raw_turn if isinstance(raw_turn, int) and not isinstance(raw_turn, bool) else 0
                action = event.get("action")
                action_type = action.get("action_type") if isinstance(action, dict) else event.get("event") or "step"
                obs = event.get("observation")
                status = obs.get("status") if isinstance(obs, dict) else event.get("status") or "ok"
                payload: dict[str, Any] = {
                    "progressToken": progress_token,
                    "progress": progress,
                    "message": f"第 {progress} 轮: {action_type} -> {status}"[:200],
                }
                if max_turns is not None:
                    payload["total"] = max_turns
                try:
                    notify(payload)
                except Exception:
                    return

            on_turn = _emit_turn_progress
        result = run_model_task(
            task,
            workspace=workspace,
            run_id=new_run_id,
            resume_from_run_id=resume_run_id,
            model=effective_model.model,
            api_key=effective_model.api_key,
            provider_kind=effective_model.provider,
            endpoint=effective_model.endpoint,
            http_timeout_seconds=timeout_seconds,
            approval_mode=approval_mode,
            agent_mode=agent_mode,
            phased=(agent_mode == "phased_terminal"),
            execution_scope=scope,
            rollback_on_failure=raw_rollback,
            max_turns=max_turns,
            verifier_specs=verifier_specs,
            sandbox_config=SandboxConfig(workspace=workspace, workspace_read_only=(scope == "read_only")),
            on_turn=on_turn,
        )
        summary = _compact_mcp_run_summary(workspace, result)
        return _text(summary, is_error=summary.get("status") != "completed")
    except (ValueError, RunIdConflict, MissingModelApiKey, ModelProviderError, TimeoutError) as exc:
        return _text({"status": "failed", "reason": type(exc).__name__, "detail": _redacted(exc), "workspace": str(workspace)}, is_error=True)


def _doctor() -> dict[str, Any]:
    from onecode.kernel.diagnostics import run_doctor
    return run_doctor()


def _locate_symbol_graph(workspace: Path, symbol: str, max_candidates: int) -> dict[str, Any]:
    from onecode.kernel.symbol_locator import SymbolDef, WorkspaceSymbolIndex

    index = WorkspaceSymbolIndex(workspace)
    graph = index.query_symbol_graph(symbol, max_hops=2)

    def _serialize(sym: SymbolDef) -> dict[str, Any]:
        return {
            "name": sym.name,
            "qualified_name": sym.qualified_name,
            "kind": sym.kind,
            "file_path": sym.file_path,
            "line_start": sym.line_start,
            "line_end": sym.line_end,
            "parameters": list(sym.parameters),
            "bases": list(sym.bases),
        }

    definitions = [_serialize(sym) for sym in graph["definitions"][:max_candidates]]
    inherited = [_serialize(sym) for sym in graph["inherited_definitions"][:max_candidates]]
    bases = [_serialize(sym) for sym in graph["bases"][:max_candidates]]
    subclasses = [
        {"file_path": rel_file, "class_name": sub_name}
        for rel_file, sub_name in graph["subclasses"][:10]
    ]
    callers = [
        {"file_path": rel_file, "caller": caller_name}
        for rel_file, caller_name in graph["callers"][:10]
    ]
    callees = list(graph["callees"][:10])
    return {
        "definitions": definitions,
        "inherited_definitions": inherited,
        "bases": bases,
        "subclasses": subclasses,
        "callers": callers,
        "callees": callees,
    }


def _locate(
    workspace: Path,
    traceback_text: str = "",
    *,
    symbol: str = "",
    max_candidates: int = 5,
) -> dict[str, Any]:
    has_tb = bool(traceback_text.strip())
    has_sym = bool(symbol.strip())
    if not has_tb and not has_sym:
        return {
            "status": "failed",
            "error": "missing_traceback_or_symbol",
            "reason": "missing_traceback_or_symbol",
            "workspace": str(workspace),
        }
    from onecode.kernel.symbol_locator import SymbolLocator

    result: dict[str, Any] = {
        "status": "completed",
        "workspace": str(workspace),
    }
    if has_sym:
        sym_graph = _locate_symbol_graph(workspace, symbol.strip(), max_candidates)
        result["symbol"] = symbol.strip()
        result["symbol_definitions"] = sym_graph["definitions"]
        result["definitions"] = sym_graph["definitions"]
        result["inherited_definitions"] = sym_graph["inherited_definitions"]
        result["bases"] = sym_graph["bases"]
        result["subclasses"] = sym_graph["subclasses"]
        result["callers"] = sym_graph["callers"]
        result["callees"] = sym_graph["callees"]
    if has_tb:
        locator = SymbolLocator(workspace)
        locations = locator.locate_fault(traceback_text, max_candidates=max_candidates)
        result["candidate_count"] = len(locations)
        result["candidates"] = [loc.to_dict() for loc in locations]
    return result


def _audit(workspace: Path, *, status_code: int | None = None) -> dict[str, Any]:
    from onecode.kernel.wal import global_wal_evidence_metrics, read_validated_global_wal_entries

    try:
        entries = read_validated_global_wal_entries(workspace)
        metrics = global_wal_evidence_metrics(workspace)
        payload: dict[str, Any] = {
            "status": "completed",
            "workspace": str(workspace),
            "validated_entry_count": len(entries),
            "tamper_detected": False,
            "evidence_metrics": metrics,
        }
    except Exception as exc:
        return {
            "status": "failed",
            "reason": "wal_integrity_compromised",
            "detail": _redacted(exc),
            "workspace": str(workspace),
        }
    if status_code is not None:
        payload["status_code"] = status_code
    return payload


def generate_mcp_client_config(target: str = "claude", python_bin: str = "python3") -> dict[str, Any]:
    """Generate configuration dict for Claude Code / Desktop, Cursor, or Goose."""
    target_norm = target.strip().lower()
    if target_norm in {"goose"}:
        return {
            "extensions": {
                "onecode": {
                    "cmd": python_bin,
                    "args": ["-m", "onecode.kernel.mcp_server"],
                    "type": "stdio",
                }
            }
        }
    if target_norm == "librechat":
        return {
            "mcpServers": {
                "onecode": {
                    "type": "stdio",
                    "command": python_bin,
                    "args": ["-m", "onecode.kernel.mcp_server"],
                    "timeout": 300000,
                    "startup": True,
                    "chatMenu": True,
                }
            }
        }
    # Default format for Claude Desktop, Claude Code, Cursor, and VS Code
    return {
        "mcpServers": {
            "onecode": {
                "command": python_bin,
                "args": ["-m", "onecode.kernel.mcp_server"],
            }
        }
    }


def _text(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": is_error,
    }


def _result(request_id: object, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: object, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def main() -> int:
    serve_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

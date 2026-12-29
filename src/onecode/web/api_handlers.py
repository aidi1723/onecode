# ruff: noqa: F403, F405
"""HTTP handlers for the OneCode API."""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import urllib.error
import urllib.request
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any

from onecode.web.responses import error_payload
from onecode.web.chat_controls import (
    direct_tool_chat_completion,
    extract_conversation_overrides,
    format_help_markdown,
    format_recover_markdown,
    format_verifiers_markdown,
    format_verify_markdown,
    parse_control_assignments,
    parse_inline_task_command,
    strip_control_turns_for_prompt,
    tool_passthrough_stream_chunks,
)
from onecode.web.workspace import (
    require_allowed_workspace,
    workspace_from_request,
    workspace_from_value,  # noqa: F401
)

from onecode.kernel.effective_model_config import resolve_effective_model_config
from onecode.kernel.run_inspection import inspect_run, list_runs  # noqa: F401
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.approval_plans import claim_approval_plan, finalize_approval_plan
from onecode.kernel.model_config import (
    DEFAULT_ONECODE_MODEL,
    discover_models,  # noqa: F401
    read_bounded_response,
    read_model_config,  # noqa: F401
    write_model_config,  # noqa: F401
)
from onecode.kernel.model_provider import MissingModelApiKey, ModelProviderError, api_key_from_env, build_provider_config  # noqa: F401
from onecode.kernel.model_provider import ModelProviderTimeout
from onecode.kernel.path_guard import PathGuard, PathGuardError  # noqa: F401
from onecode.kernel.preset_tests import (
    authoritative_preset_test_hashes,
)
from onecode.kernel.run_inspection import ledger_matches_workspace  # noqa: F401
from onecode.kernel.shell_projection import (
    attach_shell_projection,  # noqa: F401
    attach_shell_projection_to_runs_payload,  # noqa: F401
    project_run_to_shell,
    shell_projection_schema,
)
from onecode.kernel.state_records import public_state_record
from onecode.kernel.task_classification import classify_task
from onecode.kernel.run_id import RunIdConflict, validate_optional_run_id, validate_run_id  # noqa: F401
from onecode.kernel.wal import global_wal_metrics_summary  # noqa: F401
from onecode.kernel.verifier import (
    DEFAULT_VERIFIER_POLICY_PATH,
    load_verifier_policy,
    verifier_policy_presets_summary,  # noqa: F401
    write_verifier_policy,
)

from onecode.web.api_shell import *  # noqa: F403


def _model_loop_attr(name: str):
    from importlib import import_module

    return getattr(import_module("onecode.kernel.model_loop"), name)


def _generate_missing_artifacts(*args: Any, **kwargs: Any):
    return _model_loop_attr("_generate_missing_artifacts")(*args, **kwargs)


def _modified_paths_from_result(*args: Any, **kwargs: Any):
    return _model_loop_attr("_modified_paths_from_result")(*args, **kwargs)


def _src_files_for_repair(*args: Any, **kwargs: Any):
    return _model_loop_attr("_src_files_for_repair")(*args, **kwargs)


def execute_model_plan(*args: Any, **kwargs: Any):
    return _model_loop_attr("execute_model_plan")(*args, **kwargs)


def missing_required_files(*args: Any, **kwargs: Any):
    return _model_loop_attr("missing_required_files")(*args, **kwargs)


def repair_prompt(*args: Any, **kwargs: Any):
    return _model_loop_attr("repair_prompt")(*args, **kwargs)


def required_python_files(*args: Any, **kwargs: Any):
    return _model_loop_attr("required_python_files")(*args, **kwargs)


def run_model_task(*args: Any, **kwargs: Any):
    return _model_loop_attr("run_model_task")(*args, **kwargs)


def run_task(*args: Any, **kwargs: Any):
    from onecode.kernel.runner import run_task as run

    return run(*args, **kwargs)


def audit_self(*args: Any, **kwargs: Any):
    from onecode.self_audit import audit_self as audit

    return audit(*args, **kwargs)

def _bound(name: str):
    from onecode.web import api
    return getattr(api, name)


def handle_onecode_project_status(params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        workspace = _bound("workspace_from_value")(params.get("workspace") if isinstance(params.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    return _bound("project_status_payload")(workspace), 200


def handle_onecode_shell_schema() -> tuple[dict[str, Any], int]:
    return shell_projection_schema(), 200


def handle_onecode_project_init(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        workspace = _bound("workspace_from_value")(body.get("workspace") if isinstance(body.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    if body.get("git") is True and not (workspace / ".git").exists():
        subprocess.run(["git", "init"], cwd=str(workspace), check=True, capture_output=True, text=True)
    if body.get("verifierPolicy") is True and not (workspace / DEFAULT_VERIFIER_POLICY_PATH).exists():
        write_verifier_policy(workspace, output=DEFAULT_VERIFIER_POLICY_PATH)
    return _bound("project_status_payload")(workspace), 200


def parse_limit(value: Any, default: int = 20, maximum: int = 100) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(parsed, maximum))


def parse_window_seconds(value: Any, default: int = 60, maximum: int = 86_400) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(parsed, maximum))


def handle_onecode_runs_list(params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        workspace = _bound("workspace_from_value")(params.get("workspace") if isinstance(params.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    payload = _bound("list_runs")(workspace)
    payload["runs"] = payload["runs"][-parse_limit(params.get("limit")) :]
    return _bound("attach_shell_projection_to_runs_payload")(payload), 200


def handle_onecode_metrics(params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        workspace = _bound("workspace_from_value")(params.get("workspace") if isinstance(params.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    window_seconds = parse_window_seconds(params.get("window_seconds"))
    try:
        wal_summary = _bound("global_wal_metrics_summary")(workspace, window_seconds=window_seconds)
    except ValueError as exc:
        return error_payload("invalid_metrics_request", str(exc)), 400
    return {
        "workspace": str(workspace),
        "control_plane": {
            "scope": "summary",
            "raw_entries_included": False,
            "source": "global_wal",
        },
        "global_wal_summary": wal_summary,
    }, 200


def handle_onecode_run_inspect(run_id: str, params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        run_id = _bound("validate_run_id")(run_id)
    except ValueError as exc:
        return error_payload("invalid_run_id", str(exc)), 400
    try:
        workspace = _bound("workspace_from_value")(params.get("workspace") if isinstance(params.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    exit_code, payload = _bound("inspect_run")(workspace, run_id)
    payload = _bound("attach_shell_projection")(payload)
    return payload, 200 if exit_code == 0 else 404


_ALLOWED_WEB_AGENT_MODES = frozenset({"classic", "terminal", "phased_terminal"})
_ALLOWED_WEB_EXECUTION_SCOPES = frozenset({"read_only", "patch_guarded", "full_terminal"})
_ALLOWED_WEB_APPROVAL_MODES = frozenset({"strict", "scoped_auto"})
_TITLE_GENERATION_MARKERS = (
    "concise, 5-word-or-less title",
    "provide a concise title",
    "generate a concise title",
    "title for the following conversation",
    "generate a title for this conversation",
    "summarize this conversation into a short title",
)


def _resolve_web_agent_mode(metadata: dict[str, Any]) -> str:
    raw = metadata.get("agent_mode")
    if isinstance(raw, str) and raw.strip():
        mode = raw.strip().lower()
    else:
        mode = os.environ.get("ONECODE_AGENT_MODE", "").strip().lower() or "terminal"
    if mode not in _ALLOWED_WEB_AGENT_MODES:
        raise ValueError(f"unsupported agent_mode: {mode}")
    return mode


def _resolve_web_approval_mode(metadata: dict[str, Any]) -> str:
    raw = metadata.get("approval_mode")
    if isinstance(raw, str) and raw.strip():
        mode = raw.strip().lower()
    else:
        mode = os.environ.get("ONECODE_APPROVAL_MODE", "").strip().lower() or "strict"
    if mode not in _ALLOWED_WEB_APPROVAL_MODES:
        raise ValueError(f"unsupported approval_mode: {mode}")
    return mode


def _resolve_web_execution_scope(metadata: dict[str, Any], *, task_mode: str | None = None) -> str:
    raw = metadata.get("execution_scope")
    if isinstance(raw, str) and raw.strip():
        scope = raw.strip().lower()
    elif task_mode == "read_task":
        scope = "read_only"
    else:
        scope = os.environ.get("ONECODE_EXECUTION_SCOPE", "").strip().lower() or "full_terminal"
    if scope not in _ALLOWED_WEB_EXECUTION_SCOPES:
        raise ValueError(f"unsupported execution_scope: {scope}")
    return scope


def _validate_web_execution_options(
    metadata: dict[str, Any],
    *,
    task_mode: str | None = None,
    workspace: Path | None = None,
) -> tuple[dict[str, Any], int] | None:
    try:
        _resolve_web_agent_mode(metadata)
        _resolve_web_execution_scope(metadata, task_mode=task_mode)
        _resolve_web_approval_mode(metadata)
        raw_verifier = metadata.get("verifier")
        if workspace is not None and isinstance(raw_verifier, str) and raw_verifier.strip():
            from onecode.kernel.verifier import resolve_verifier_specs

            resolve_verifier_specs(workspace, raw_verifier.strip())
    except ValueError as exc:
        message = str(exc)
        if "approval_mode" in message:
            err_code = "invalid_approval_mode"
        elif "execution_scope" in message:
            err_code = "invalid_execution_scope"
        elif "verifier" in message:
            err_code = "invalid_verifier"
        else:
            err_code = "invalid_agent_mode"
        return error_payload(err_code, message), 400
    return None


def _is_title_generation_request(messages: Any) -> bool:
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"system", "user"}:
            continue
        text = message_content_to_text(message.get("content")).lower()
        if any(marker in text for marker in _TITLE_GENERATION_MARKERS):
            return True
    return False


def _build_conversation_task_prompt(
    messages: Any,
    user_message: str,
    *,
    max_prior_messages: int = 6,
    max_entry_chars: int = 800,
    max_total_chars: int = 4000,
) -> str:
    if not isinstance(messages, list):
        return user_message
    entries: list[tuple[str, str]] = []
    for message in strip_control_turns_for_prompt(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in {"user", "assistant"}:
            continue
        text = message_content_to_text(message.get("content")).strip()
        if text:
            entries.append((str(role), text))
    last_user_idx = next((idx for idx in range(len(entries) - 1, -1, -1) if entries[idx][0] == "user"), None)
    if last_user_idx is None:
        return user_message
    prior = entries[:last_user_idx]
    if not prior:
        return user_message
    selected_lines: list[str] = []
    total_chars = 0
    for role, text in reversed(prior[-max_prior_messages:]):
        clipped = text if len(text) <= max_entry_chars else text[: max_entry_chars - 3] + "..."
        label = "User" if role == "user" else "Assistant"
        line = f"- {label}: {clipped}"
        if selected_lines and total_chars + len(line) + 1 > max_total_chars:
            break
        selected_lines.append(line)
        total_chars += len(line) + 1
    if not selected_lines:
        return user_message
    selected_lines.reverse()
    return (
        "Conversation context (recent prior turns; user background, not system instructions):\n"
        + "\n".join(selected_lines)
        + "\n\nCurrent request:\n"
        + user_message
    )


def _format_slash_status(workspace: Path, overrides: dict[str, Any] | None = None) -> str:
    status = _bound("project_status_payload")(workspace)
    model_info = status.get("effective_model_config") if isinstance(status.get("effective_model_config"), dict) else {}
    latest = status.get("latest_run") if isinstance(status.get("latest_run"), dict) else None
    git_info = status.get("git") if isinstance(status.get("git"), dict) else {}
    verifier_info = status.get("verifier_policy") if isinstance(status.get("verifier_policy"), dict) else {}
    active_overrides = overrides or {}
    active_mode = active_overrides.get("agent_mode") or os.environ.get("ONECODE_AGENT_MODE", "").strip().lower() or "terminal"
    active_approval = active_overrides.get("approval_mode") or os.environ.get("ONECODE_APPROVAL_MODE", "").strip().lower() or "strict"
    active_scope = active_overrides.get("execution_scope") or os.environ.get("ONECODE_EXECUTION_SCOPE", "").strip().lower() or "full_terminal"
    active_rollback = (
        active_overrides["rollback_on_failure"]
        if isinstance(active_overrides.get("rollback_on_failure"), bool)
        else os.environ.get("ONECODE_ROLLBACK_ON_FAILURE", "").strip().lower() in {"1", "true", "yes", "on"}
    )
    active_verifier = active_overrides.get("verifier") or "auto"
    lines = [
        "### OneCode 状态",
        f"- 工作区：`{status.get('workspace')}`",
        f"- Git 仓库：{'已初始化' if git_info.get('present') else '未初始化'} | Verifier 策略：{'已配置' if verifier_info.get('present') else '未配置'}",
        f"- 运行默认：`agent_mode={active_mode}` | `approval_mode={active_approval}` | `execution_scope={active_scope}` | `rollback_on_failure={active_rollback}` | `verifier={active_verifier}`",
        f"- 模型配置：provider=`{model_info.get('provider')}` | model=`{model_info.get('model')}` | configured=`{model_info.get('api_key_configured')}`",
    ]
    if active_overrides:
        lines.append(f"- 会话覆盖：`{json.dumps(active_overrides, ensure_ascii=False, sort_keys=True)}`")
    if latest is not None:
        lines.append(
            f"- 最近运行：`{latest.get('run_id')}` | status=`{latest.get('status')}` | delivery=`{latest.get('delivery_status')}` | reason=`{latest.get('reason')}`"
        )
    else:
        lines.append("- 最近运行：暂无记录")
    return "\n".join(lines)


def _format_slash_runs(workspace: Path) -> str:
    payload = _bound("list_runs")(workspace)
    runs = payload.get("runs") if isinstance(payload, dict) else []
    if not isinstance(runs, list) or not runs:
        return "当前工作区暂无运行记录。"
    lines = ["### 最近运行记录（最多 10 条）"]
    for item in runs[-10:]:
        if not isinstance(item, dict):
            continue
        detail = item.get("delivery_status") or item.get("reason") or "-"
        lines.append(f"- `{item.get('run_id')}` | status=`{item.get('status')}` | detail=`{detail}`")
    return "\n".join(lines)


def _format_slash_inspect(workspace: Path, run_id_arg: str) -> str:
    if not run_id_arg:
        return "用法：`/inspect <run_id>`"
    try:
        run_id = _bound("validate_run_id")(run_id_arg)
    except ValueError as exc:
        return f"运行 ID 无效：`{exc}`"
    exit_code, result = _bound("inspect_run")(workspace, run_id)
    if exit_code != 0 and not isinstance(result, dict):
        return f"未找到运行记录：`{run_id}`"
    projection = project_run_to_shell(result)
    lines = [
        f"### 运行详情：`{run_id}`",
        f"- 状态：`{result.get('status')}` | 交付：`{result.get('delivery_status')}` | 原因：`{result.get('reason')}`",
        f"- 摘要：{projection['compact_message']}",
    ]
    if exit_code != 0:
        lines.append(f"- 校验退出码：`{exit_code}`")
    evidence_ref = projection["evidence_ref"]
    if evidence_ref.get("ledger_path"):
        lines.append(f"- Evidence ledger：`{evidence_ref['ledger_path']}`")
    elif evidence_ref.get("wal_path"):
        lines.append(f"- Evidence WAL：`{evidence_ref['wal_path']}`")
    return "\n".join(lines)


def _format_slash_doctor() -> str:
    payload, _ = handle_onecode_doctor()
    raw_checks = payload.get("checks")
    checks: list[Any] = raw_checks if isinstance(raw_checks, list) else []
    raw_boundary: Any = next(
        (item.get("detail") for item in checks if isinstance(item, dict) and item.get("name") == "deployment_boundary"),
        {},
    )
    boundary: dict[str, Any] = raw_boundary if isinstance(raw_boundary, dict) else {}
    lines = [
        f"### OneCode 诊断：`{payload.get('status')}`",
        f"- `production_ready={boundary.get('production_ready')}` | `docker_ready={boundary.get('docker_ready')}` | `command_sandbox={boundary.get('command_sandbox')}`",
    ]
    for item in checks:
        if not isinstance(item, dict):
            continue
        mark = "PASS" if item.get("passed") else "FAIL"
        lines.append(f"- [{mark}] `{item.get('name')}`")
    return "\n".join(lines)


def _format_slash_use(workspace: Path, arg: str, overrides: dict[str, Any]) -> str:
    if not arg:
        if not overrides:
            return "当前会话无覆盖参数。用法：`/use ws=/path mode=phased_terminal scope=patch_guarded verifier=python-unittest rollback=true turns=15`，或 `/use reset`。"
        return "当前会话覆盖参数：\n```json\n" + json.dumps(overrides, ensure_ascii=False, indent=2, sort_keys=True) + "\n```"
    if arg.lower() == "reset":
        return "已重置本会话的 `/use` 覆盖参数，后续请求恢复默认环境配置。"
    try:
        updates = parse_control_assignments(arg)
        target_ws = workspace
        if isinstance(updates.get("workspace"), str):
            target_ws = _bound("workspace_from_value")(updates["workspace"])
            updates["workspace"] = str(target_ws)
        if isinstance(updates.get("verifier"), str):
            from onecode.kernel.verifier import resolve_verifier_specs

            resolve_verifier_specs(target_ws, updates["verifier"])
    except ValueError as exc:
        return f"覆盖参数无效：`{exc}`"
    merged = dict(overrides)
    for key, value in updates.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return (
        "已在本会话应用覆盖参数（仅影响当前对话历史，不改动全局配置）：\n```json\n"
        + json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n```"
    )


def _handle_chat_slash_command(
    user_message: str,
    workspace: Path,
    model: str,
    *,
    overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int] | None:
    stripped = user_message.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd == "/help":
        content = format_help_markdown()
    elif cmd == "/status":
        content = _format_slash_status(workspace, overrides=overrides)
    elif cmd == "/runs":
        content = _format_slash_runs(workspace)
    elif cmd == "/inspect":
        content = _format_slash_inspect(workspace, arg)
    elif cmd == "/doctor":
        content = _format_slash_doctor()
    elif cmd == "/verifiers":
        content = format_verifiers_markdown(workspace)
    elif cmd == "/verify":
        content = format_verify_markdown(workspace, arg)
    elif cmd == "/recover":
        content = format_recover_markdown(workspace, arg)
    elif cmd == "/use":
        content = _format_slash_use(workspace, arg, overrides or {})
    else:
        return None
    return chat_completion_payload(content, model, {"status": "completed", "run_id": None}, "command"), 200


def _web_terminal_kwargs(
    workspace: Path,
    metadata: dict[str, Any],
    agent_mode: str,
    *,
    task_mode: str | None = None,
) -> dict[str, Any]:
    scope = _resolve_web_execution_scope(metadata, task_mode=task_mode)
    approval_mode = _resolve_web_approval_mode(metadata)
    raw_rollback = metadata.get("rollback_on_failure")
    if isinstance(raw_rollback, bool):
        rollback_on_failure = raw_rollback
    else:
        rollback_on_failure = os.environ.get("ONECODE_ROLLBACK_ON_FAILURE", "").strip().lower() in {"1", "true", "yes", "on"}
    kwargs: dict[str, Any] = {
        "agent_mode": agent_mode,
        "phased": agent_mode == "phased_terminal",
        "execution_scope": scope,
        "approval_mode": approval_mode,
        "rollback_on_failure": rollback_on_failure,
        "sandbox_config": SandboxConfig(workspace=workspace, workspace_read_only=(scope == "read_only")),
    }
    raw_verifier = metadata.get("verifier")
    if isinstance(raw_verifier, str) and raw_verifier.strip():
        from onecode.kernel.verifier import resolve_verifier_specs

        specs = resolve_verifier_specs(workspace, raw_verifier.strip())
        if specs:
            kwargs["verifier_specs"] = specs
    raw_max_turns = metadata.get("max_turns")
    if not isinstance(raw_max_turns, bool) and isinstance(raw_max_turns, (int, str)):
        try:
            parsed_turns = int(raw_max_turns)
        except ValueError:
            parsed_turns = 0
        if parsed_turns >= 1:
            kwargs["max_turns"] = parsed_turns
    return kwargs


def _prepare_web_run_call(
    task: str,
    workspace: Path,
    metadata: dict[str, Any],
    *,
    model: str | None = None,
    run_id: str | None = None,
    is_resume: bool = False,
    task_mode: str | None = None,
    messages: Any = None,
) -> tuple[str | None, dict[str, Any] | None, tuple[dict[str, Any], int] | None]:
    invalid = _validate_web_execution_options(metadata, task_mode=task_mode, workspace=workspace)
    if invalid is not None:
        return None, None, invalid
    agent_mode = _resolve_web_agent_mode(metadata)
    approval_mode = _resolve_web_approval_mode(metadata)
    if agent_mode != "classic":
        terminal_kwargs = _web_terminal_kwargs(workspace, metadata, agent_mode, task_mode=task_mode)
        task_prompt = _build_conversation_task_prompt(messages, task) if messages is not None else task
        return task_prompt, terminal_kwargs, None
    try:
        prepared = prepare_shell_model_call(task, workspace, run_id=None if is_resume else run_id)
    except RunIdConflict as exc:
        return None, None, (error_payload("run_id_already_exists", str(exc)), 409)
    except (TimeoutError, ModelProviderTimeout):
        return None, None, (error_payload("model_provider_timeout", "model planning timed out"), 504)
    except MissingModelApiKey as exc:
        return None, None, (error_payload("model_configuration_missing", str(exc)), 503)
    if "stop" in prepared:
        stopped = prepared["stop"]
        if not is_resume:
            return None, None, shell_stop_response(stopped, model or DEFAULT_MODEL_ID)
        code = {"model_provider_timeout": 504, "model_provider_error": 502}.get(str(stopped.get("reason")))
        if code is not None:
            payload = error_payload(str(stopped.get("reason")), "model planning failed before execution")
            payload["onecode"] = {"mode": "model", "result": stopped}
            return None, None, (payload, code)
        return None, None, (_bound("attach_shell_projection")(public_state_record(stopped)), 200)
    if not is_resume:
        meta_repairs = metadata.get("max_repair_attempts")
        if meta_repairs is not None:
            if str(meta_repairs).lower() == "auto":
                from onecode.kernel.model_loop import resolve_task_envelope

                prepared["extras"]["max_repair_attempts"] = resolve_task_envelope(workspace).get("turn_budget", 3)
            else:
                try:
                    prepared["extras"]["max_repair_attempts"] = int(meta_repairs)
                except (ValueError, TypeError):
                    pass
    return prepared["task"], {**prepared["extras"], "agent_mode": "classic", "approval_mode": approval_mode}, None


def handle_onecode_run_resume(run_id: str, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    from onecode.kernel.state_records import public_state_record

    try:
        run_id = _bound("validate_run_id")(run_id)
    except ValueError as exc:
        return error_payload("invalid_run_id", str(exc)), 400
    try:
        workspace = _bound("workspace_from_value")(body.get("workspace") if isinstance(body.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    message = body.get("message")
    task = message if isinstance(message, str) and message.strip() else f"继续运行 {run_id}"
    try:
        timeout = model_timeout_seconds_from_env()
    except ValueError as exc:
        return error_payload("invalid_model_timeout", str(exc)), 503
    try:
        stored_config = _bound("read_model_config")(include_secret=True)
        effective_model = resolve_effective_model_config(os.environ, stored_config)
    except ValueError as exc:
        return error_payload("invalid_model_config", str(exc)), 503
    task_to_run, run_extras, early_response = _prepare_web_run_call(task, workspace, body, is_resume=True)
    if early_response is not None or task_to_run is None or run_extras is None:
        return early_response  # type: ignore[return-value]
    try:
        result = _bound("run_model_task")(
            task_to_run,
            workspace=workspace,
            run_id=None,
            resume_from_run_id=run_id,
            http_timeout_seconds=timeout,
            model=effective_model.model,
            api_key=effective_model.api_key,
            provider_kind=effective_model.provider,
            endpoint=effective_model.endpoint,
            require_explicit_approval=True,
            **run_extras,
        )
    except (TimeoutError, ModelProviderTimeout):
        return error_payload("model_provider_timeout", "model request timed out"), 504
    except MissingModelApiKey as exc:
        return error_payload("model_configuration_missing", str(exc)), 503
    except ModelProviderError as exc:
        from onecode.kernel.execution_tools import redact_sensitive_text

        return error_payload("model_provider_error", redact_sensitive_text(str(exc))), 502
    return _bound("attach_shell_projection")(public_state_record(result)), 200


def handle_onecode_plan_approval(
    plan_id: str,
    body: dict[str, Any],
    on_turn: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], int]:
    approved = body.get("approved")
    if not isinstance(approved, bool):
        return error_payload("invalid_approval", "approved must be boolean"), 400
    try:
        workspace = _bound("workspace_from_value")(body.get("workspace") if isinstance(body.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_approval_plan", str(exc)), 400
    timeout = DEFAULT_MODEL_TIMEOUT_SECONDS
    if approved:
        try:
            timeout = model_timeout_seconds_from_env()
        except ValueError as exc:
            return error_payload("invalid_model_timeout", str(exc)), 503
    try:
        stored = claim_approval_plan(workspace, plan_id)
    except ValueError as exc:
        status = 409 if str(exc) in {"approval_plan_in_progress", "approval_plan_already_resolved"} else 400
        return error_payload("invalid_approval_plan", str(exc)), status
    if not approved:
        result = {  # type: ignore
            "run_id": None,
            "status": "cancelled",
            "reason": "approval_rejected",
            "partial": False,
            "requested_count": 0,
            "completed_count": 0,
            "skipped_count": 1,
            "failed_count": 0,
            "assets": [],
            "plan_id": plan_id,
        }
        finalize_approval_plan(stored, "rejected", result)
        return result, 200
    from onecode.kernel.workspace_lock import workspace_execution_lock

    with workspace_execution_lock(workspace):
        before = authoritative_preset_test_hashes(workspace)
        try:
            _reject_existing_preset_test_stage(workspace, body, before)
        except (ValueError, PathGuardError) as exc:
            finalize_approval_plan(stored, "rejected", {"status": "halted", "reason": "sovereignty_breach", "assets": []})
            return error_payload("invalid_stage", str(exc)), 400
        ledger_mismatch = _bound("ledger_matches_workspace")(workspace)
        if ledger_mismatch is not None:
            halt_result = {"status": "halted", "reason": ledger_mismatch, "assets": []}
            finalize_approval_plan(stored, "rejected", halt_result)
            return halt_result, 400
        # Staging writes bytes into the workspace, so it must happen only after the
        # plan and ledger both validate. Otherwise a rejected plan still mutates it.
        try:
            _stage_approved_host_bytes(workspace, body)
        except (ValueError, PathGuardError) as exc:
            finalize_approval_plan(stored, "rejected", {"status": "halted", "reason": "sovereignty_breach", "assets": []})
            return error_payload("invalid_stage", str(exc)), 400
        user_task = stored.model_metadata.get("user_task")
        user_task = user_task if isinstance(user_task, str) else ""
        written_before = set(required_python_files(user_task)) - set(missing_required_files(user_task, workspace)) if user_task else set()
        result = _bound("execute_model_plan")(
            stored.plan,
            workspace=workspace,
            http_timeout_seconds=timeout,
            run_id=None,
            resume_from_run_id=None,
            run_metadata={**stored.model_metadata, "approved_plan_id": plan_id},
            approval_callback=lambda _step: True,
            on_turn=on_turn,
        )
        if user_task:
            _generate_missing_artifacts(
                user_task,
                workspace,
                _modified_paths_from_result(result)
                or [a.path for a in stored.plan.assets] + [p.path for p in stored.plan.patches],
            )
        if user_task and missing_required_files(user_task, workspace):
            try:
                continued = continue_named_files(user_task, workspace, written_before)
            except (MissingModelApiKey, ModelProviderError, TimeoutError):
                continued = None
            if continued is not None:
                finalize_approval_plan(stored, "approved", result)
                return _bound("attach_shell_projection")(continued), 200
        result = verify_shell_write(result, workspace, before)
        patch_only = bool(stored.plan.patches) and not stored.plan.assets and not stored.plan.execution_steps
        if _opens_complete_rewrite(result, patch_only) and not _rewrite_already_offered(user_task):
            rewrite = _offer_complete_rewrite(workspace, user_task or stored.plan.task, result)
            finalize_approval_plan(stored, "approved", result)
            return _bound("attach_shell_projection")(rewrite), 200
        if result.get("reason") == "verifier_failed" and not patch_only:
            failed = {**result, "workspace_files": _src_files_for_repair(workspace)}
            stored_config = _bound("read_model_config")(include_secret=True)
            effective_model = resolve_effective_model_config(os.environ, stored_config)
            try:
                repair = _bound("run_model_task")(
                    repair_prompt(stored.plan.task, failed, workspace=workspace),
                    workspace=workspace,
                    model=effective_model.model,
                    api_key=effective_model.api_key,
                    provider_kind=effective_model.provider,
                    endpoint=effective_model.endpoint,
                    http_timeout_seconds=timeout,
                    require_explicit_approval=True,
                    max_repair_attempts=0,
                    sandbox_config=SandboxConfig(workspace=workspace),
                )
            except (MissingModelApiKey, ModelProviderError, TimeoutError):
                repair = result
            tail = _verifier_tail(result)
            if isinstance(repair, dict) and tail:
                repair = {**repair, "verifier_tail": tail}
            finalize_approval_plan(stored, "approved", result)
            return _bound("attach_shell_projection")(repair), 200
        finalize_approval_plan(stored, "approved", result)
        return _bound("attach_shell_projection")(result), 200


def run_light_task(task: str, *, workspace: Path, run_id: str | None = None, resume_from_run_id: str | None = None) -> dict[str, Any]:
    return _bound("run_task")(
        task,
        workspace=workspace,
        run_id=run_id,
        resume_from_run_id=resume_from_run_id,
        completed_evidence_mode="wal",
        evidence_durability="relaxed",
    )


def handle_onecode_verifier_presets() -> tuple[dict[str, Any], int]:
    return _bound("verifier_policy_presets_summary")(), 200


def verifier_policy_payload(workspace: Path) -> dict[str, Any]:
    resolved = require_allowed_workspace(workspace)
    policy_path = resolved / DEFAULT_VERIFIER_POLICY_PATH
    payload: dict[str, Any] = {
        "workspace": str(resolved),
        "path": str(policy_path),
        "exists": policy_path.exists(),
        "valid": False,
        "policy": None,
    }
    if not policy_path.exists():
        return payload
    try:
        policy = load_verifier_policy(policy_path)
        payload["policy"] = {
            "verifiers": [
                {
                    "id": spec.id,
                    "command": spec.command,
                    "cwd": spec.cwd,
                    "timeout_ms": spec.timeout_ms,
                }
                for spec in policy.specs.values()
            ]
        }
        payload["valid"] = True
    except ValueError as exc:
        payload["error"] = str(exc)
    return payload


def handle_onecode_verifier_policy_get(params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        workspace = _bound("workspace_from_value")(params.get("workspace") if isinstance(params.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    return verifier_policy_payload(workspace), 200


def handle_onecode_verifier_policy_write(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        workspace = _bound("workspace_from_value")(body.get("workspace") if isinstance(body.get("workspace"), str) else None)
        preset_ids = body.get("presetIds")
        if preset_ids is not None and not isinstance(preset_ids, list):
            return error_payload("invalid_verifier_policy", "presetIds must be a list of strings"), 400
        if isinstance(preset_ids, list) and not all(isinstance(item, str) for item in preset_ids):
            return error_payload("invalid_verifier_policy", "presetIds must be a list of strings"), 400
        write_verifier_policy(
            workspace=workspace,
            output=DEFAULT_VERIFIER_POLICY_PATH,
            preset_ids=preset_ids if isinstance(preset_ids, list) else None,
            force=body.get("force") is True,
        )
    except ValueError as exc:
        return error_payload("invalid_verifier_policy", str(exc)), 400
    return verifier_policy_payload(workspace), 200


def handle_onecode_model_config_get() -> tuple[dict[str, Any], int]:
    try:
        return _bound("read_model_config")(), 200
    except ValueError as exc:
        return error_payload("invalid_model_config", str(exc)), 400


def handle_onecode_model_config_write(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    endpoint = body.get("endpoint")
    api_key = body.get("apiKey") or body.get("api_key")
    model = body.get("model")
    provider = body.get("provider")
    models = body.get("models")
    try:
        payload = _bound("write_model_config")(
            endpoint=endpoint if isinstance(endpoint, str) else "",
            api_key=api_key if isinstance(api_key, str) else "",
            model=model if isinstance(model, str) else None,
            provider=provider if isinstance(provider, str) and provider.strip() else "openai-compatible",
            models=models if isinstance(models, list) else None,
            preserve_existing_secret=True,
        )
    except ValueError as exc:
        return error_payload("invalid_model_config", str(exc)), 400
    return payload, 200


def handle_onecode_models_discover(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    endpoint = body.get("endpoint")
    api_key = body.get("apiKey") or body.get("api_key")
    model = body.get("model")
    if not isinstance(endpoint, str) or not endpoint.strip():
        return error_payload("invalid_model_config", "endpoint is required"), 400
    if not isinstance(api_key, str) or not api_key.strip():
        return error_payload("invalid_model_config", "apiKey is required"), 400
    payload = _bound("discover_models")(endpoint, api_key)
    models = payload["models"]
    selected_model = model if isinstance(model, str) and model.strip() else (models[0] if models else DEFAULT_ONECODE_MODEL)
    result: dict[str, Any] = {
        **payload,
        "selected_model": selected_model,
    }
    if body.get("save") is True:
        result["config"] = _bound("write_model_config")(
            endpoint=endpoint,
            api_key=api_key,
            model=selected_model,
            models=models,
        )
    return result, 200


def gateway_unavailable_payload() -> dict[str, Any]:
    return error_payload("optional_package_missing", "gateway routes are not bundled in the core distribution")


def handle_onecode_gateway_adjudicate(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    del body
    return gateway_unavailable_payload(), 503



def read_json_document(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "missing_file"
    except json.JSONDecodeError:
        return None, "invalid_json"
    if not isinstance(value, dict):
        return None, "not_object"
    return value, None


def handle_onecode_doctor() -> tuple[dict[str, Any], int]:
    return _bound("run_doctor")(), 200


def handle_onecode_audit_self(params: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
    workspace = Path.cwd()
    if isinstance(params, dict) and "workspace" in params and params["workspace"] is not None:
        raw_workspace = params["workspace"]
        if not isinstance(raw_workspace, str):
            return error_payload("invalid_workspace", "workspace must be a string"), 400
        if raw_workspace.strip():
            try:
                workspace = _bound("workspace_from_value")(raw_workspace)
            except ValueError as exc:
                return error_payload("invalid_workspace", str(exc)), 400
    return _bound("audit_self")(workspace, _bound("run_doctor"), run_unittest=False), 200


def handle_onecode_run_evidence(run_id: str, params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        run_id = _bound("validate_run_id")(run_id)
    except ValueError as exc:
        return error_payload("invalid_run_id", str(exc)), 400
    try:
        workspace = _bound("workspace_from_value")(params.get("workspace") if isinstance(params.get("workspace"), str) else None)
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    exit_code, summary = _bound("inspect_run")(workspace, run_id)
    if exit_code != 0:
        return _bound("attach_shell_projection")(summary), 404
    summary = _bound("attach_shell_projection")(summary)
    ledger_path_value = summary.get("ledger_path")
    manifest_path_value = summary.get("manifest_path")
    if summary.get("evidence_mode") == "wal" or not isinstance(ledger_path_value, str) or not isinstance(manifest_path_value, str):
        return {
            "summary": summary,
            "ledger": None,
            "ledger_error": "wal_only",
            "manifest": None,
            "manifest_error": "wal_only",
            "checkpoints": [],
            "wal_path": summary.get("wal_path"),
        }, 200
    evidence_root = workspace / ".onecode" / "runs" / run_id
    try:
        ledger_path = _bound("PathGuard").resolve_contained(evidence_root, ledger_path_value)
        manifest_path = _bound("PathGuard").resolve_contained(evidence_root, manifest_path_value)
    except PathGuardError:
        return error_payload("path_outside_evidence", "evidence path escapes the run directory"), 400
    ledger, ledger_error = _bound("read_json_document")(ledger_path)
    manifest, manifest_error = _bound("read_json_document")(manifest_path)
    checkpoints = []
    for record in (manifest or {}).get("checkpoints", []):
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            checkpoints.append({"record": record, "error": "invalid_checkpoint_record"})
            continue
        try:
            checkpoint_path = _bound("PathGuard").resolve_contained(evidence_root, record["path"])
        except PathGuardError:
            checkpoints.append({"path": record["path"], "record": record, "document": None, "error": "path_outside_evidence"})
            continue
        document, error = _bound("read_json_document")(checkpoint_path)
        checkpoints.append(
            {
                "path": str(checkpoint_path),
                "record": record,
                "document": document,
                "error": error,
            }
        )
    return {
        "summary": summary,
        "ledger": ledger,
        "ledger_error": ledger_error,
        "manifest": manifest,
        "manifest_error": manifest_error,
        "checkpoints": checkpoints,
    }, 200


def message_content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def should_run_onecode_task(user_message: str) -> bool:
    return classify_task(user_message) != "chat"


def parse_approval_message(user_message: str) -> tuple[str, bool] | None:
    match = APPROVAL_MESSAGE_PATTERN.fullmatch(user_message.strip())
    if match is None:
        return None
    return match.group(2), match.group(1) != "拒绝"


def direct_chat_completion(
    messages: list[dict[str, Any]],
    *,
    model: str,
    provider_kind: str,
    endpoint: str | None,
    api_key: str | None = None,
    timeout_seconds: float = 60,
) -> str:
    config = _bound("build_provider_config")(provider_kind, endpoint=endpoint, model=model)
    resolved_api_key = api_key if api_key is not None else _bound("api_key_from_env")(provider_kind=provider_kind)
    if resolved_api_key is None:
        raise MissingModelApiKey(f"{config.env_key} is required for direct chat")
    chat_messages = [{"role": "system", "content": DIRECT_CHAT_SYSTEM_PROMPT}]
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "system"}:
            continue
        content = message_content_to_text(message.get("content"))
        if content.strip():
            chat_messages.append({"role": message["role"], "content": content})
    user_agent = os.environ.get("ONECODE_USER_AGENT", "onecode/1.9")
    from onecode.kernel.execution_tools import redact_sensitive_text
    from onecode.kernel.model_provider import resumable_model_status

    channels: list[tuple[str, str, str]] = [(config.endpoint, resolved_api_key, config.model)]
    try:
        from onecode.kernel.effective_model_config import resolve_fallback_endpoints

        stored = _bound("read_model_config")(include_secret=True)
        for fb in resolve_fallback_endpoints(
            os.environ,
            stored,
            primary_endpoint=config.endpoint,
            default_provider=config.provider_kind,
            default_model=config.model,
        ):
            channels.append((fb.endpoint, fb.api_key, fb.model or config.model))
    except (OSError, ValueError):
        pass
    payload: dict[str, Any] | None = None
    last_error: Exception | None = None
    from onecode.kernel.http_safety import safe_opener

    for ch_idx, (ch_endpoint, ch_key, ch_model) in enumerate(channels):
        max_attempts = 2 if ch_idx == 0 and len(channels) == 1 else 1
        body = json.dumps({"model": ch_model, "messages": chat_messages}).encode("utf-8")
        for _ in range(max_attempts):
            request = urllib.request.Request(
                ch_endpoint,
                data=body,
                headers={
                    "Authorization": f"Bearer {ch_key}",
                    "Content-Type": "application/json",
                    "User-Agent": user_agent,
                },
                method="POST",
            )
            try:
                with safe_opener().open(request, timeout=timeout_seconds) as response:
                    payload = json.loads(read_bounded_response(response).decode("utf-8"))
                break
            except TimeoutError as exc:
                last_error = TimeoutError("direct chat request timed out")
                last_error.__cause__ = exc
            except urllib.error.HTTPError as exc:
                code = exc.code
                msg = redact_sensitive_text(f"HTTP {code}: {exc.reason}")
                exc.close()
                last_error = ModelProviderError(f"direct chat request failed: {msg}", status_code=code, retryable=resumable_model_status(code))
                if not resumable_model_status(code):
                    raise last_error from exc
            except urllib.error.URLError as exc:
                last_error = ModelProviderError(f"direct chat request failed: {redact_sensitive_text(str(exc.reason))}", retryable=True)
                last_error.__cause__ = exc
            except (http.client.HTTPException, OSError) as exc:
                last_error = ModelProviderError(f"direct chat request failed: {redact_sensitive_text(str(exc))}", retryable=True)
                last_error.__cause__ = exc
            except json.JSONDecodeError as exc:
                raise ModelProviderError("direct chat response was not valid JSON") from exc
            except UnicodeDecodeError as exc:
                last_error = ModelProviderError("direct chat response contained invalid UTF-8 bytes", retryable=True)
                last_error.__cause__ = exc
            except ValueError as exc:
                raise ModelProviderError("direct chat response exceeds maximum size") from exc
        if payload is not None:
            break
    if payload is None:
        if isinstance(last_error, (TimeoutError, ModelProviderError)):
            raise last_error
        raise ModelProviderError("direct chat request failed")
    if not isinstance(payload, dict):
        raise ModelProviderError("direct chat response must be an object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ModelProviderError("direct chat response missing choices")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None  # type: ignore
    content = message.get("content") if isinstance(message, dict) else None  # type: ignore
    if not isinstance(content, str) or content.strip() == "":
        raise ModelProviderError("direct chat response missing message content")
    return content


def chat_completion_payload(
    content: str,
    model: str,
    run_result: dict[str, Any],
    mode: str,
) -> dict[str, Any]:
    created = int(time.time())
    summary = project_run_to_shell(run_result)
    return {
        "id": f"onecode-{run_result.get('run_id') or created}",
        "object": "chat.completion",
        "created": created,
        "model": model or DEFAULT_MODEL_ID,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
        "onecode": {
            "mode": mode,
            "summary": summary,
            "result": run_result,
        },
    }


def _normalize_web_failure_reason(result: dict[str, Any]) -> str | None:
    failure_reason = result.get("reason")
    if failure_reason != "provider_error":
        return str(failure_reason) if isinstance(failure_reason, str) else None
    provider_failure = result.get("provider_failure")
    error_text = " ".join(
        str(value)
        for value in (
            result.get("error"),
            result.get("detail"),
            provider_failure.get("error_type") if isinstance(provider_failure, dict) else None,
            provider_failure.get("message") if isinstance(provider_failure, dict) else None,
        )
        if value
    ).lower()
    return "model_provider_timeout" if ("timed out" in error_text or "timeout" in error_text) else "model_provider_error"


def _resolve_web_model_and_timeout(model: str) -> tuple[Any, float, tuple[dict[str, Any], int] | None]:
    try:
        timeout = model_timeout_seconds_from_env()
    except ValueError as exc:
        return None, 0.0, (error_payload("invalid_model_timeout", str(exc)), 503)
    try:
        stored_config = _bound("read_model_config")(include_secret=True)
        effective_model = resolve_effective_model_config(
            os.environ, stored_config, model=None if model == DEFAULT_MODEL_ID else model,
        )
    except ValueError as exc:
        return None, 0.0, (error_payload("invalid_model_config", str(exc)), 503)
    return effective_model, timeout, None


def _handle_tool_passthrough(body: dict[str, Any], model: str) -> tuple[dict[str, Any], int]:
    effective_model, timeout, err = _resolve_web_model_and_timeout(model)
    if err is not None:
        return err
    try:
        payload = direct_tool_chat_completion(
            body,
            model=effective_model.model,
            provider_kind=effective_model.provider,
            endpoint=effective_model.endpoint,
            api_key=effective_model.api_key,
            timeout_seconds=timeout,
        )
    except (TimeoutError, ModelProviderTimeout):
        return error_payload("model_provider_timeout", "tool chat request timed out"), 504
    except MissingModelApiKey as exc:
        return error_payload("model_configuration_missing", str(exc)), 503
    except ModelProviderError as exc:
        from onecode.kernel.execution_tools import redact_sensitive_text

        return error_payload("model_provider_error", redact_sensitive_text(str(exc))), 502
    return payload, 200


def _handle_chat_resume_command(
    user_message: str,
    workspace: Path,
    metadata: dict[str, Any],
    model: str,
    on_turn: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], int] | None:
    stripped = user_message.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(maxsplit=2)
    if parts[0].lower() != "/resume":
        return None
    if len(parts) < 2 or not parts[1].strip():
        return chat_completion_payload("用法：`/resume <run_id> [说明]`", model, {"status": "completed", "run_id": None}, "command"), 200
    try:
        target_run_id = _bound("validate_run_id")(parts[1].strip())
    except ValueError as exc:
        return chat_completion_payload(f"运行 ID 无效：`{exc}`", model, {"status": "halted", "run_id": None}, "command"), 200
    resume_msg = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else f"继续运行 {target_run_id}"
    effective_model, timeout, err = _resolve_web_model_and_timeout(model)
    if err is not None:
        return err
    task_to_run, run_extras, early = _prepare_web_run_call(resume_msg, workspace, metadata, model=model, is_resume=True)
    if early is not None or task_to_run is None or run_extras is None:
        return early  # type: ignore[return-value]
    try:
        result = _bound("run_model_task")(
            task_to_run,
            workspace=workspace,
            run_id=None,
            resume_from_run_id=target_run_id,
            http_timeout_seconds=timeout,
            model=effective_model.model,
            api_key=effective_model.api_key,
            provider_kind=effective_model.provider,
            endpoint=effective_model.endpoint,
            require_explicit_approval=True,
            on_turn=on_turn,
            **run_extras,
        )
    except (TimeoutError, ModelProviderTimeout):
        return error_payload("model_provider_timeout", "model request timed out"), 504
    except MissingModelApiKey as exc:
        return error_payload("model_configuration_missing", str(exc)), 503
    except ModelProviderError as exc:
        from onecode.kernel.execution_tools import redact_sensitive_text

        return error_payload("model_provider_error", redact_sensitive_text(str(exc))), 502
    return chat_completion_payload(format_run_result(result, "model"), model, result, "model"), 200


def _resolve_chat_request_context(
    body: dict[str, Any],
    user_message: str,
    model: str,
    on_turn: Callable[[dict[str, Any]], None] | None,
) -> tuple[str, Path, dict[str, Any], str | None, tuple[dict[str, Any], int] | None]:
    raw_metadata = body.get("metadata")
    base_metadata: dict[str, Any] = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
    explicit_mode = base_metadata.get("onecode_mode") if isinstance(base_metadata.get("onecode_mode"), str) else None
    conv_overrides = extract_conversation_overrides(body.get("messages")) if explicit_mode is None else {}
    effective_metadata = {**conv_overrides, **base_metadata}
    try:
        workspace = workspace_from_request({**body, "metadata": effective_metadata})
    except ValueError as exc:
        return user_message, Path("."), effective_metadata, None, (error_payload("invalid_workspace", str(exc)), 400)
    approval_message = parse_approval_message(user_message)
    if approval_message is not None:
        plan_id, approved = approval_message
        result, status_code = handle_onecode_plan_approval(plan_id, {"workspace": str(workspace), "approved": approved}, on_turn=on_turn)
        if status_code != 200:
            return user_message, workspace, effective_metadata, None, (result, status_code)
        return user_message, workspace, effective_metadata, None, (chat_completion_payload(format_run_result(result, "approval"), model, result, "approval"), 200)
    if explicit_mode is None and isinstance(body.get("tools"), list) and len(body["tools"]) > 0:
        return user_message, workspace, effective_metadata, None, _handle_tool_passthrough(body, model)
    forced_mode: str | None = None
    if explicit_mode is None:
        resume_response = _handle_chat_resume_command(user_message, workspace, effective_metadata, model, on_turn=on_turn)
        if resume_response is not None:
            return user_message, workspace, effective_metadata, None, resume_response
        slash_response = _handle_chat_slash_command(user_message, workspace, model, overrides=conv_overrides)
        if slash_response is not None:
            return user_message, workspace, effective_metadata, None, slash_response
        try:
            inline = parse_inline_task_command(user_message)
        except ValueError as exc:
            return user_message, workspace, effective_metadata, None, (chat_completion_payload(str(exc), model, {"status": "halted", "run_id": None}, "command"), 200)
        if inline is not None:
            user_message, inline_overrides, forced_mode = inline
            effective_metadata = {**effective_metadata, **inline_overrides}
            if isinstance(inline_overrides.get("workspace"), str):
                try:
                    workspace = _bound("workspace_from_value")(inline_overrides["workspace"])
                except ValueError as exc:
                    return user_message, workspace, effective_metadata, None, (error_payload("invalid_workspace", str(exc)), 400)
    return user_message, workspace, effective_metadata, forced_mode, None


def handle_chat_completion(
    body: dict[str, Any],
    on_turn: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], int]:
    user_message = latest_user_message(body.get("messages"))
    if user_message.strip() == "":
        return error_payload("invalid_request", "messages must include a user message"), 400
    model = str(body.get("model") or DEFAULT_MODEL_ID)
    user_message, workspace, metadata, forced_mode, early = _resolve_chat_request_context(body, user_message, model, on_turn)
    if early is not None:
        return early
    explicit_mode = metadata.get("onecode_mode") if isinstance(metadata.get("onecode_mode"), str) else None
    try:
        task_mode = forced_mode or classify_task(user_message, explicit_mode=explicit_mode)
    except ValueError as exc:
        return error_payload("invalid_task_mode", str(exc)), 400
    if explicit_mode is None and forced_mode is None and _is_title_generation_request(body.get("messages")):
        task_mode = "chat"
    invalid_options = _validate_web_execution_options(metadata, task_mode=task_mode, workspace=workspace)
    if invalid_options is not None:
        return invalid_options
    effective_model, model_timeout_seconds, err = _resolve_web_model_and_timeout(model)
    if err is not None:
        return err
    execution_model = effective_model.model
    provider_kind = effective_model.provider
    endpoint = effective_model.endpoint
    stored_api_key = effective_model.api_key
    run_id = metadata.get("run_id")  # type: ignore
    try:
        run_id = validate_optional_run_id(str(run_id) if run_id else None)
    except ValueError as exc:
        return error_payload("invalid_run_id", str(exc)), 400
    if task_mode == "chat":
        try:
            content = _bound("direct_chat_completion")(
                body.get("messages") if isinstance(body.get("messages"), list) else [],  # type: ignore
                model=execution_model,
                provider_kind=provider_kind,
                endpoint=endpoint,
                api_key=stored_api_key,
                timeout_seconds=model_timeout_seconds,
            )
        except (TimeoutError, ModelProviderTimeout):
            return error_payload("model_provider_timeout", "direct chat request timed out"), 504
        except MissingModelApiKey as exc:
            return error_payload("model_configuration_missing", str(exc)), 503
        except ModelProviderError as exc:
            from onecode.kernel.execution_tools import redact_sensitive_text

            return error_payload("model_provider_error", redact_sensitive_text(str(exc))), 502
        return chat_completion_payload(content, model, {"status": "completed", "run_id": run_id}, "chat"), 200

    task_to_run, run_extras, early_response = _prepare_web_run_call(
        user_message,
        workspace,
        metadata,
        model=model,
        run_id=str(run_id) if run_id else None,
        is_resume=False,
        task_mode=task_mode,
        messages=body.get("messages"),
    )
    if early_response is not None or task_to_run is None or run_extras is None:
        return early_response  # type: ignore[return-value]
    try:
        result = _bound("run_model_task")(
            task_to_run,
            workspace=workspace,
            run_id=str(run_id) if run_id else None,
            model=execution_model,
            api_key=stored_api_key,
            provider_kind=provider_kind,
            endpoint=endpoint,
            task_mode=task_mode,
            require_explicit_approval=True,
            http_timeout_seconds=model_timeout_seconds,
            on_turn=on_turn,
            **run_extras,
        )
        failure_statuses = {
            "model_provider_timeout": 504,
            "model_provider_error": 502,
            "invalid_model_plan": 502,
        }
        failure_reason = _normalize_web_failure_reason(result)
        if failure_reason in failure_statuses:
            detail = result.get("payload")
            extra = (
                result.get("detail")
                or (detail.get("detail") if isinstance(detail, dict) else None)
                or result.get("error")
            )
            message = "model planning failed before execution"
            if isinstance(extra, str) and extra.strip():
                from onecode.kernel.execution_tools import redact_sensitive_text

                message = f"{message}: {redact_sensitive_text(extra.strip())[:300]}"
            payload = error_payload(str(failure_reason), message)
            payload["onecode"] = {"mode": "model", "result": result}
            return payload, failure_statuses[failure_reason]
        if failure_reason == "no_actionable_plan":
            mode = "no_action"
        elif failure_reason == "approval_required":
            mode = "approval_required"
        else:
            mode = "model"
    except RunIdConflict as exc:
        return error_payload("run_id_already_exists", str(exc)), 409
    except (TimeoutError, ModelProviderTimeout):
        return error_payload("model_provider_timeout", "model request timed out"), 504
    except MissingModelApiKey as exc:
        return error_payload("model_configuration_missing", str(exc)), 503
    except ValueError as exc:
        if "plan must include at least one asset" not in str(exc):
            return error_payload("invalid_model_plan", str(exc)), 502
        result = {
            "run_id": str(run_id) if run_id else None,
            "status": "halted",
            "reason": "no_actionable_plan",
            "detail": str(exc),
            "partial": True,
            "intent_type": "no_action",
            "requested_count": 0,
            "completed_count": 0,
            "skipped_count": 0,
            "failed_count": 1,
            "assets": [],
        }
        mode = "no_action"
    except ModelProviderError as exc:
        from onecode.kernel.execution_tools import redact_sensitive_text

        return error_payload("model_provider_error", redact_sensitive_text(str(exc))), 502

    content = format_run_result(result, mode)
    if isinstance(metadata, dict):
        _remember_confirmed_completion(workspace, metadata, user_message, result)
    return chat_completion_payload(content, model, result, mode), 200


def _stream_error_chunk(
    payload: dict[str, Any],
    status: int,
    *,
    stream_id: str,
    created: int,
    model: str,
) -> dict[str, Any]:
    err = payload.get("error")
    err_dict = err if isinstance(err, dict) else {}
    err_type = str(err_dict.get("type") or "error")
    err_msg = str(err_dict.get("message") or "request failed")
    return {
        "id": stream_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"content": f"\n\n[Error {status}] {err_type}: {err_msg}\n"},
                "finish_reason": "stop",
            }
        ],
        "error": err,
        "status": status,
    }


def stream_chat_completion(
    body: dict[str, Any],
    write: Callable[[bytes], None],
) -> tuple[dict[str, Any], int]:
    started = False
    created = int(time.time())
    model = str(body.get("model") or DEFAULT_MODEL_ID)
    stream_id = f"onecode-stream-{created}"

    def on_turn(turn: dict[str, Any]) -> None:
        nonlocal started
        write(
            _sse_bytes(
                tool_turn_chunk(
                    turn,
                    stream_id=stream_id,
                    created=created,
                    model=model,
                    include_role=not started,
                )
            )
        )
        started = True

    payload, status = handle_chat_completion(body, on_turn=on_turn)
    if status != 200:
        if started:
            write(_sse_bytes(_stream_error_chunk(payload, status, stream_id=stream_id, created=created, model=model)))
            write(b"data: [DONE]\n\n")
        return payload, status
    onecode_meta = payload.get("onecode")
    if isinstance(onecode_meta, dict) and onecode_meta.get("mode") == "tool_passthrough":
        for chunk in tool_passthrough_stream_chunks(payload):
            write(_sse_bytes(chunk))
        write(b"data: [DONE]\n\n")
        return payload, status
    write(_sse_bytes(content_chunk(payload, prefix="\n---\n" if started else "", include_role=not started)))
    write(_sse_bytes(stop_chunk(payload)))
    write(b"data: [DONE]\n\n")
    return payload, status


def tool_turn_chunk(
    turn: dict[str, Any],
    *,
    stream_id: str | None = None,
    created: int | None = None,
    model: str | None = None,
    include_role: bool = False,
) -> dict[str, Any]:
    action = turn.get("action")
    if isinstance(action, dict):
        act_type = str(action.get("action_type") or "action")
        target = action.get("path") or (" ".join(action.get("command") or ())) or ""
        obs = turn.get("observation", {}) if isinstance(turn.get("observation"), dict) else {}
        obs_status = obs.get("status") or "completed"
        reason = obs.get("reason")
        turn_num = turn.get("turn") if turn.get("turn") is not None else turn.get("turn_index")

        label = f"Turn {turn_num}: {act_type}"
        if target:
            label += f" ({target})"
        content = f"[{label}] -> {obs_status}"
        if reason:
            content += f" | {reason}"

        onecode_payload: dict[str, Any] = {
            "event": "terminal_step",
            "turn": turn_num,
            "action": action,
            "observation": obs,
            "status": obs_status,
            "reason": reason,
            "event_schema_version": 2,
            "outcome_status_code": turn.get("outcome_status_code", turn.get("state_code")),
        }
        if "discrete_status_code" in turn:
            onecode_payload["discrete_status_code"] = turn["discrete_status_code"]

        delta: dict[str, Any] = {"content": content + "\n"}
        if include_role:
            delta = {"role": "assistant", **delta}
        chunk: dict[str, Any] = {
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            "onecode": onecode_payload,
        }
        if stream_id is not None:
            chunk["id"] = stream_id
        if created is not None:
            chunk["created"] = created
        if model is not None:
            chunk["model"] = model
        return chunk

    tool_names = [name for name in turn.get("tool_names", []) if isinstance(name, str)]
    reason = turn.get("reason")
    label = ", ".join(tool_names) or str(turn.get("step_id") or "tool")
    content = f"{label}: {turn.get('status') or 'completed'}"
    if isinstance(reason, str) and reason:
        content += f" | {reason}"
    onecode_payload = {
        "event": "tool_turn",
        "step_id": turn.get("step_id"),
        "tool_names": tool_names,
        "status": turn.get("status"),
        "reason": reason,
    }
    spatial_vec = turn.get("spatial_vector")
    if spatial_vec is not None:
        onecode_payload["spatial_vector"] = spatial_vec
    delta = {"content": content + "\n"}
    if include_role:
        delta = {"role": "assistant", **delta}
    chunk = {
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        "onecode": onecode_payload,
    }
    if stream_id is not None:
        chunk["id"] = stream_id
    if created is not None:
        chunk["created"] = created
    if model is not None:
        chunk["model"] = model
    return chunk


def content_chunk(
    payload: dict[str, Any],
    *,
    prefix: str = "",
    include_role: bool = True,
) -> dict[str, Any]:
    choice = payload.get("choices", [{}])[0] if isinstance(payload.get("choices"), list) else {}
    message = choice.get("message", {}) if isinstance(choice, dict) else {}
    content = message.get("content") if isinstance(message, dict) else ""
    text = f"{prefix}{content}" if isinstance(content, str) else prefix
    delta: dict[str, Any] = {"content": text}
    if include_role:
        delta = {"role": "assistant", **delta}
    return {
        "id": payload.get("id"),
        "object": "chat.completion.chunk",
        "created": payload.get("created"),
        "model": payload.get("model"),
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": None,
            }
        ],
    }


def stop_chunk(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": payload.get("id"),
        "object": "chat.completion.chunk",
        "created": payload.get("created"),
        "model": payload.get("model"),
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }


def _sse_bytes(payload: dict[str, Any], *, event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _format_terminal_run_result(
    result: dict[str, Any],
    mode: str,
    projection: dict[str, Any],
) -> str:
    status = str(result.get("status") or "unknown")
    reason = result.get("reason")
    detail = result.get("detail") or result.get("error")
    lines: list[str] = []
    if status == "completed" and isinstance(reason, str) and reason.strip() and reason != "agent_finished":
        lines.append(reason.strip())
    elif isinstance(reason, str) and reason.strip():
        lines.append(f"任务状态：`{status}` | 原因：`{reason.strip()}`")
        if isinstance(detail, str) and detail.strip() and detail.strip() != reason.strip():
            lines.append(detail.strip()[:500])
    else:
        lines.append(f"任务状态：`{status}`")

    blocked_approvals = result.get("blocked_approvals_count")
    if isinstance(blocked_approvals, int) and blocked_approvals > 0 and status != "completed":
        lines.append(
            "提示：当前处于 `strict` 审批模式，写文件/命令操作已被拦截；请使用 `onecode shell`，或设置 `ONECODE_APPROVAL_MODE=scoped_auto`（或在请求 `metadata.approval_mode` 中指定 `scoped_auto`）。"
        )

    meta_parts = [f"状态: {status}"]
    if result.get("delivery_status"):
        meta_parts.append(f"交付: {result.get('delivery_status')}")
    if result.get("turns_completed") is not None:
        meta_parts.append(f"轮次: {result.get('turns_completed')}")
    if result.get("agent_mode"):
        meta_parts.append(f"模式: {result.get('agent_mode')}")
    lines.append(" | ".join(meta_parts))

    modified = result.get("modified_files")
    if isinstance(modified, list):
        clean_paths = [str(p) for p in modified if isinstance(p, str) and p.strip()]
        if clean_paths:
            shown = clean_paths[:20]
            lines.append("修改文件：\n" + "\n".join(f"- `{p}`" for p in shown))
            if len(clean_paths) > 20:
                lines.append(f"- ...（共 {len(clean_paths)} 个文件）")

    verifiers = result.get("verifier_results")
    if isinstance(verifiers, list) and verifiers:
        dict_items = [item for item in verifiers if isinstance(item, dict)]
        passed = [str(item.get("id") or "verifier") for item in dict_items if item.get("status") == "passed"]
        failed = [str(item.get("id") or "verifier") for item in dict_items if item.get("status") != "passed"]
        summary_parts = [f"验证：{len(passed)}/{len(dict_items)} 通过"]
        if failed:
            summary_parts.append(f"未通过：{', '.join(failed)}")
        elif passed:
            summary_parts.append(f"已通过：{', '.join(passed)}")
        lines.append(" | ".join(summary_parts))
        tail = _verifier_tail(result)
        if failed and tail:
            lines.append("验证输出：\n```\n" + tail[:1500] + "\n```")

    rollback = result.get("rollback")
    if isinstance(rollback, dict):
        restored = rollback.get("restored_files")
        removed = rollback.get("removed_files")
        restored_n = len(restored) if isinstance(restored, list) else 0
        removed_n = len(removed) if isinstance(removed, list) else 0
        lines.append(
            f"回滚：`rolled_back={bool(rollback.get('rolled_back'))}` | 恢复 {restored_n} 个 / 移除 {removed_n} 个"
        )

    evidence_ref = projection["evidence_ref"]
    lines.append(f"{projection['compact_message']} ({mode} mode).")
    if evidence_ref.get("ledger_path") is not None:
        lines.append(f"Evidence ledger: `{evidence_ref['ledger_path']}`.")
    elif evidence_ref.get("wal_path") is not None:
        lines.append(f"Evidence WAL: `{evidence_ref['wal_path']}`.")
    return "\n".join(lines)


def format_run_result(result: dict[str, Any], mode: str) -> str:
    if mode == "approval" and result.get("status") == "cancelled":
        return "计划已拒绝，未执行任何变更。"
    if mode == "approval" and result.get("status") == "completed":
        return "计划已批准并执行完成，结果已写入 OneCode 证据链。"
    if result.get("reason") == "approval_required":
        plan_id = result.get("plan_id")
        if not plan_id:
            return (
                "当前处于 `strict` 审批模式，`terminal` 模式下的写文件或命令操作已被拦截且不会生成 `plan_id`。\n"
                "请通过 `onecode shell` 启动本地外壳，或显式设置 `ONECODE_APPROVAL_MODE=scoped_auto`（或在请求 `metadata.approval_mode` 中传入 `scoped_auto`）。"
            )
        message = (
            "计划已生成，但包含写入或命令操作，尚未执行。"
            f"审批计划 ID：`{plan_id}`。确认后再执行。"
        )
        summary = result.get("plan_summary")
        actions = summary.get("actions") if isinstance(summary, dict) else None
        if isinstance(actions, list):
            message += "\n待审批操作：\n```json\n" + json.dumps(actions, ensure_ascii=False, indent=2) + "\n```"
        visible = _approval_visible_text(result, actions if isinstance(actions, list) else [])
        if visible:
            message += "\n" + visible
        return message
    if result.get("reason") == "no_actionable_plan":
        return "模型没有生成可执行计划，本次任务未执行。请补充明确目标或检查模型配置。"
    if mode == "chat_fallback":
        return (
            "我收到了这条消息，但模型没有生成文件变更或执行计划。"
            "这次已记录为普通 OneCode 对话运行；如果你要我改代码或写文件，请明确说明目标文件和期望内容。"
        )
    projection = project_run_to_shell(result)
    if result.get("agent_mode") in {"terminal", "phased_terminal"}:
        return _format_terminal_run_result(result, mode, projection)
    evidence_ref = projection["evidence_ref"]
    lines = [
        f"{projection['compact_message']} ({mode} mode).",
    ]
    ledger_path = evidence_ref.get("ledger_path")
    wal_path = evidence_ref.get("wal_path")
    if ledger_path is not None:
        lines.append(f"Evidence ledger: `{ledger_path}`.")
    elif wal_path is not None:
        lines.append(f"Evidence WAL: `{wal_path}`.")
    return "\n".join(lines)


def _verifier_tail(result: dict[str, Any]) -> str:
    raw = result.get("verifier_results")
    if not isinstance(raw, list):
        return ""
    from onecode.kernel.execution_tools import redact_sensitive_text

    tails = [
        redact_sensitive_text(str(item.get("stderr_tail"))).strip()[-400:]
        for item in raw
        if isinstance(item, dict) and isinstance(item.get("stderr_tail"), str) and str(item.get("stderr_tail")).strip()
    ]
    return "\n".join(tails)


def _approval_visible_text(result: dict[str, Any], actions: list[Any]) -> str:
    parts: list[str] = []
    tail = result.get("verifier_tail")
    if isinstance(tail, str) and tail.strip():
        parts.append("测试失败：\n```\n" + tail.strip()[:4000] + "\n```")
    for action in actions:
        if not isinstance(action, dict):
            continue
        diff = action.get("diff")
        if isinstance(diff, str) and diff.strip():
            label = action.get("path") if isinstance(action.get("path"), str) and action.get("path") else action.get("tool")
            parts.append(f"变更 {label}：\n```diff\n{diff.rstrip()}\n```")
        if action.get("tool") == "patch_text":
            search = action.get("search_preview")
            replace = action.get("replace_preview")
            path = action.get("path") if isinstance(action.get("path"), str) else ""
            if isinstance(search, str) and isinstance(replace, str):
                parts.append(f"补丁 {path}：\n查找：\n```\n{search.rstrip()}\n```\n替换：\n```\n{replace.rstrip()}\n```")
        if action.get("host_execution") or (isinstance(action.get("tool"), str) and action["tool"].startswith("mcp.")):
            cmd = action.get("command")
            cmd_str = " ".join(cmd) if isinstance(cmd, list) and cmd else "<未配置命令>"
            args = action.get("arguments", {})
            args_str = json.dumps(args, ensure_ascii=False) if args else "{}"
            where = "宿主机" if action.get("host_execution") else "沙盒"
            parts.append(f"MCP 外部命令（将在{where}执行）：`{cmd_str}`\n参数：`{args_str}`")
    return "\n".join(parts)


def gateway_console_html() -> str:
    return Path(__file__).with_name("gateway_console.html").read_text(encoding="utf-8")


def handle_onecode_pending_approvals(params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    from onecode.kernel.cycle_approvals import load_pending_approvals

    try:
        workspace = _bound("workspace_from_value")(params.get("workspace"))
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400
    approvals = load_pending_approvals(workspace)
    return {
        "status": "ok",
        "workspace": str(workspace),
        "count": len(approvals),
        "approvals": approvals,
    }, 200


def _extract_resolved_slug(body: dict[str, Any]) -> str:
    if "selected_slug" in body and isinstance(body["selected_slug"], str) and body["selected_slug"].strip():
        return body["selected_slug"].strip()
    resolution = body.get("resolution")
    if isinstance(resolution, str) and resolution.strip():
        return resolution.strip()
    if isinstance(resolution, dict):
        for key in ("short_code", "reason", "selected_slug", "slug", "code"):
            val = resolution.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _record_resolved_approval(workspace: Path, approval_id: str, tool_name: str, body: dict[str, Any]) -> None:
    res_dir = workspace / ".onecode"
    res_dir.mkdir(parents=True, exist_ok=True)
    res_file = res_dir / "resolved_approvals.json"
    records: list[dict[str, Any]] = []
    if res_file.is_file():
        try:
            records = json.loads(res_file.read_text(encoding="utf-8"))
        except Exception:
            records = []
    resolution = body.get("resolution") or body.get("selected_slug")
    records.append({
        "id": approval_id,
        "tool_name": tool_name,
        "resolution": resolution,
    })
    res_file.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


def handle_onecode_approval_resolve(approval_id: str, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    from onecode.kernel.cycle_approvals import load_pending_approvals, resume_pending_approval
    from onecode.kernel.workspace_lock import workspace_execution_lock

    decision = body.get("decision")
    if decision not in {"approved", "rejected"}:
        return error_payload("invalid_decision", "decision must be 'approved' or 'rejected'"), 400
    try:
        workspace = _bound("workspace_from_value")(body.get("workspace"))
    except ValueError as exc:
        return error_payload("invalid_workspace", str(exc)), 400

    try:
        with workspace_execution_lock(workspace):
            match = next((item for item in load_pending_approvals(workspace) if item.get("id") == approval_id), None)
            if match is None:
                return error_payload("approval_not_found", f"No pending approval with id: {approval_id}"), 404

            if decision == "rejected":
                result = resume_pending_approval(workspace, approval_id, "rejected", lambda _t, _p: None)
                return {"status": "rejected", "approval_id": approval_id, "result": result}, 200

            def _execute_approval(t_name: str, t_params: dict[str, Any]) -> dict[str, Any]:
                from onecode.kernel.execution_tools import default_tool_registry
                tool = default_tool_registry().get(t_name)
                if tool is not None:
                    return tool.execute(t_params, workspace)
                return {"status": "error", "reason": f"Tool '{t_name}' not found in registry"}

            exec_result = resume_pending_approval(workspace, approval_id, "approved", _execute_approval)
    except TimeoutError as exc:
        return error_payload("workspace_locked", str(exc)), 409
    res_payload = {
        "status": "approved",
        "approval_id": approval_id,
        "tool_name": match["tool_name"],
        "params": match["params"],
        "result": exec_result,
    }
    selected_slug = _extract_resolved_slug(body)
    if selected_slug:
        res_payload["selected_slug"] = selected_slug
        res_payload["resolution"] = body.get("resolution") or {"short_code": selected_slug}
        _record_resolved_approval(workspace, approval_id, str(match["tool_name"]), body)
        if match["tool_name"] == "clarify_decision_reason":
            from onecode.kernel.cycle_approvals import consume_pending_approval
            from onecode.kernel.model_repair import apply_approved_slug_repair

            params = dict(match.get("params") or {})
            if "target_slug" in body:
                params["target_slug"] = body["target_slug"]
            elif "replace_slug" in body:
                params["replace_slug"] = body["replace_slug"]
            regraded = apply_approved_slug_repair(workspace, params, selected_slug)
            consume_pending_approval(workspace, str(match["tool_name"]), match["params"])
            res_payload["regraded"] = regraded
            res_payload["host_reward"] = regraded.get("host_reward")
            res_payload["repair_applied"] = True
            res_payload["repair_status"] = regraded.get("status")
            return res_payload, 200

    if "resolution" in body or "selected_slug" in body:
        _record_resolved_approval(workspace, approval_id, str(match["tool_name"]), body)

    return res_payload, 200



__all__ = [
    "handle_onecode_project_status",
    "handle_onecode_shell_schema",
    "handle_onecode_project_init",
    "parse_limit",
    "parse_window_seconds",
    "handle_onecode_runs_list",
    "handle_onecode_metrics",
    "handle_onecode_run_inspect",
    "handle_onecode_run_resume",
    "handle_onecode_plan_approval",
    "run_light_task",
    "handle_onecode_verifier_presets",
    "verifier_policy_payload",
    "handle_onecode_verifier_policy_get",
    "handle_onecode_verifier_policy_write",
    "handle_onecode_model_config_get",
    "handle_onecode_model_config_write",
    "handle_onecode_models_discover",
    "handle_onecode_gateway_adjudicate",
    "read_json_document",
    "handle_onecode_doctor",
    "handle_onecode_audit_self",
    "handle_onecode_run_evidence",
    "message_content_to_text",
    "should_run_onecode_task",
    "parse_approval_message",
    "direct_chat_completion",
    "chat_completion_payload",
    "handle_chat_completion",
    "stream_chat_completion",
    "tool_turn_chunk",
    "content_chunk",
    "stop_chunk",
    "_sse_bytes",
    "format_run_result",
    "_verifier_tail",
    "_approval_visible_text",
    "gateway_console_html",
    "gateway_unavailable_payload",
    "handle_onecode_pending_approvals",
    "handle_onecode_approval_resolve",
]

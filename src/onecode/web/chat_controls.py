"""Stateless per-conversation chat controls and OpenAI tools/tool_calls passthrough."""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import time
from typing import Any
import urllib.error
import urllib.request

from onecode.kernel.model_config import read_bounded_response
from onecode.kernel.model_provider import (
    MissingModelApiKey,
    ModelProviderError,
    ModelProviderTimeout,
    api_key_from_env,
    build_provider_config,
)

ALLOWED_AGENT_MODES = frozenset({"classic", "terminal", "phased_terminal"})
ALLOWED_EXECUTION_SCOPES = frozenset({"read_only", "patch_guarded", "full_terminal"})
ALLOWED_APPROVAL_MODES = frozenset({"strict", "scoped_auto"})
_CONTROL_KEY_ALIASES = {
    "ws": "workspace",
    "workspace": "workspace",
    "mode": "agent_mode",
    "agent_mode": "agent_mode",
    "scope": "execution_scope",
    "execution_scope": "execution_scope",
    "approval": "approval_mode",
    "approval_mode": "approval_mode",
    "rollback": "rollback_on_failure",
    "rollback_on_failure": "rollback_on_failure",
    "turns": "max_turns",
    "max_turns": "max_turns",
    "verifier": "verifier",
}


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item["text"]
            for item in content
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        )
    return ""


def _parse_bool(raw: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"invalid boolean value: {raw!r}")


def parse_control_assignments(raw_args: str) -> dict[str, Any]:
    tokens = shlex.split(raw_args)
    if not tokens:
        return {}
    parsed: dict[str, Any] = {}
    for token in tokens:
        if "=" not in token:
            raise ValueError(f"expected key=value assignment, got {token!r}")
        raw_key, raw_value = token.split("=", 1)
        key = _CONTROL_KEY_ALIASES.get(raw_key.strip().lower())
        if key is None:
            raise ValueError(f"unknown control key: {raw_key!r}")
        value = raw_value.strip()
        if not value:
            raise ValueError(f"empty value for control key: {raw_key!r}")
        if key == "agent_mode":
            lowered = value.lower()
            if lowered not in ALLOWED_AGENT_MODES:
                raise ValueError(f"unsupported agent_mode: {value}")
            parsed[key] = lowered
        elif key == "execution_scope":
            lowered = value.lower()
            if lowered not in ALLOWED_EXECUTION_SCOPES:
                raise ValueError(f"unsupported execution_scope: {value}")
            parsed[key] = lowered
        elif key == "approval_mode":
            lowered = value.lower()
            if lowered not in ALLOWED_APPROVAL_MODES:
                raise ValueError(f"unsupported approval_mode: {value}")
            parsed[key] = lowered
        elif key == "rollback_on_failure":
            parsed[key] = _parse_bool(value)
        elif key == "max_turns":
            try:
                turns = int(value)
            except ValueError as exc:
                raise ValueError(f"max_turns must be an integer between 1 and 50: {value!r}") from exc
            if not 1 <= turns <= 50:
                raise ValueError("max_turns must be an integer between 1 and 50")
            parsed[key] = turns
        elif key == "verifier":
            parsed[key] = None if value.lower() == "none" else value
        else:
            parsed[key] = value
    return parsed


def extract_conversation_overrides(messages: Any) -> dict[str, Any]:
    if not isinstance(messages, list):
        return {}
    user_indices = [
        idx
        for idx, msg in enumerate(messages)
        if isinstance(msg, dict) and msg.get("role") == "user" and _message_text(msg.get("content")).strip()
    ]
    if len(user_indices) <= 1:
        return {}
    overrides: dict[str, Any] = {}
    for idx in user_indices[:-1]:
        text = _message_text(messages[idx].get("content")).strip()
        if not text.lower().startswith("/use"):
            continue
        parts = text.split(maxsplit=1)
        if parts[0].lower() != "/use" or len(parts) == 1:
            continue
        arg = parts[1].strip()
        if arg.lower() == "reset":
            overrides = {}
            continue
        try:
            updates = parse_control_assignments(arg)
        except ValueError:
            continue
        for key, value in updates.items():
            if value is None:
                overrides.pop(key, None)
            else:
                overrides[key] = value
    return overrides


def strip_control_turns_for_prompt(messages: Any) -> list[dict[str, Any]]:
    if not isinstance(messages, list):
        return []
    cleaned: list[dict[str, Any]] = []
    skip_next_assistant = False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        text = _message_text(msg.get("content")).strip()
        if role == "user" and text.split(maxsplit=1)[0].lower() == "/use":
            skip_next_assistant = True
            continue
        if skip_next_assistant and role == "assistant":
            skip_next_assistant = False
            continue
        skip_next_assistant = False
        cleaned.append(msg)
    return cleaned


def parse_inline_task_command(user_message: str) -> tuple[str, dict[str, Any], str] | None:
    stripped = user_message.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd == "/phased":
        if not arg:
            raise ValueError("用法：`/phased <任务描述>`")
        return arg, {"agent_mode": "phased_terminal"}, "change_task"
    if cmd == "/readonly":
        if not arg:
            raise ValueError("用法：`/readonly <只读检查问题>`")
        return arg, {"execution_scope": "read_only"}, "read_task"
    if cmd == "/run":
        if "--" not in arg:
            raise ValueError("用法：`/run key=value ... -- <任务描述>`")
        assign_str, task_str = arg.split("--", 1)
        task = task_str.strip()
        if not task:
            raise ValueError("用法：`/run key=value ... -- <任务描述>`")
        overrides = parse_control_assignments(assign_str.strip())
        task_mode = "read_task" if overrides.get("execution_scope") == "read_only" else "change_task"
        return task, overrides, task_mode
    return None


def format_verifiers_markdown(workspace: Path) -> str:
    from onecode.kernel.verifier import DEFAULT_VERIFIER_POLICY_PATH, load_verifier_policy, verifier_policy_presets_summary

    presets = verifier_policy_presets_summary().get("presets", [])
    policy_path = workspace / DEFAULT_VERIFIER_POLICY_PATH
    policy_ids: list[str] = []
    if policy_path.is_file():
        try:
            policy_ids = sorted(load_verifier_policy(policy_path).specs.keys())
        except (OSError, ValueError):
            policy_ids = []
    lines = ["### 可用 Verifier 策略"]
    lines.append("- 内置预设：" + (", ".join(f"`{p['id']}`" for p in presets if isinstance(p, dict)) or "无"))
    if policy_path.is_file():
        lines.append("- 工作区策略（`.onecode/verifier-policy.json`）：" + (", ".join(f"`{i}`" for i in policy_ids) or "空或无效"))
    else:
        lines.append("- 工作区策略：未初始化（可用 `onecode init-verifier-policy` 创建）")
    return "\n".join(lines)


def format_verify_markdown(workspace: Path, verifier_arg: str) -> str:
    from onecode.kernel.sandbox import SandboxConfig
    from onecode.kernel.verifier import resolve_verifier_specs, run_verifier

    target = verifier_arg.strip() or ("python-unittest" if (workspace / "tests").is_dir() else "")
    if not target:
        return "当前工作区未检测到 `tests/`，请使用 `/verify <preset>` 指定校验器。"
    try:
        specs = resolve_verifier_specs(workspace, target)
    except ValueError as exc:
        return f"校验器无效：`{exc}`"
    if not specs:
        return "未选择任何校验器。"
    spec = specs[0]
    checked = run_verifier(
        workspace,
        spec,
        sandbox_config=SandboxConfig(workspace=workspace, timeout_seconds=60),
    )
    lines = [
        f"### Verifier 结果：`{checked.id}` -> `{checked.status}`",
        f"- 退出码：`{checked.exit_code}` | 原因：`{checked.reason}` | 耗时：`{checked.duration_ms}ms`",
    ]
    tail = (checked.stderr_tail or checked.stdout_tail or "").strip()
    if tail:
        lines.append("```\n" + tail[-1200:] + "\n```")
    return "\n".join(lines)


def format_help_markdown() -> str:
    return "\n".join([
        "### OneCode 聊天指令",
        "- `/help` — 查看全部聊天控制指令",
        "- `/status` — 查看工作区、模型配置（脱敏）、当前会话覆盖与最近运行",
        "- `/runs` — 查看最近 10 条运行记录",
        "- `/inspect <run_id>` — 查看指定运行的验证与证据摘要",
        "- `/doctor` — 运行本地环境与安全边界诊断",
        "- `/verifiers` — 查看内置与工作区 Verifier 策略",
        "- `/verify [verifier_id]` — 在沙箱中执行校验器",
        "- `/use` / `/use reset` / `/use key=value ...` — 会话级无状态参数覆盖（支持 `ws`、`mode`、`scope`、`approval`、`rollback`、`turns`、`verifier`）",
        "- `/phased <任务>` — 单次使用 `phased_terminal` 两阶段模式执行",
        "- `/readonly <问题>` — 单次锁定 `read_only` 只读分析",
        "- `/run key=value ... -- <任务>` — 单次带覆盖参数执行任务",
        "- `/resume <run_id> [说明]` — 断点续跑指定运行",
        "- 提示：直连 `OneCode` 支持逐轮流式输出与上述指令；需要原生中文审批弹窗时，请选择预置智能体「OneCode 内核助手」。",
    ])


def _normalize_passthrough_messages(messages: Any) -> list[dict[str, Any]]:
    if not isinstance(messages, list):
        return []
    normalized: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in {"system", "user", "assistant", "tool"}:
            continue
        entry: dict[str, Any] = {"role": role, "content": msg.get("content")}
        if role == "assistant" and isinstance(msg.get("tool_calls"), list):
            entry["tool_calls"] = msg["tool_calls"]
        if role == "tool" and isinstance(msg.get("tool_call_id"), str):
            entry["tool_call_id"] = msg["tool_call_id"]
        if isinstance(msg.get("name"), str) and msg["name"].strip():
            entry["name"] = msg["name"]
        normalized.append(entry)
    return normalized


def direct_tool_chat_completion(
    body: dict[str, Any],
    *,
    model: str,
    provider_kind: str,
    endpoint: str | None,
    api_key: str | None = None,
    timeout_seconds: float = 60,
) -> dict[str, Any]:
    config = build_provider_config(provider_kind, endpoint=endpoint, model=model)
    resolved_api_key = api_key if api_key is not None else api_key_from_env(provider_kind=provider_kind)
    if resolved_api_key is None:
        raise MissingModelApiKey(f"{config.env_key} is required for tool chat")
    upstream: dict[str, Any] = {
        "model": config.model,
        "messages": _normalize_passthrough_messages(body.get("messages")),
        "tools": body["tools"],
    }
    for key in ("tool_choice", "parallel_tool_calls", "temperature", "max_tokens"):
        if key in body and body[key] is not None:
            upstream[key] = body[key]
    request = urllib.request.Request(
        config.endpoint,
        data=json.dumps(upstream).encode("utf-8"),
        headers={"Authorization": f"Bearer {resolved_api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        from onecode.kernel.http_safety import safe_opener

        with safe_opener().open(request, timeout=timeout_seconds) as response:
            raw = json.loads(read_bounded_response(response).decode("utf-8"))
    except TimeoutError as exc:
        raise ModelProviderTimeout("tool chat request timed out") from exc
    except urllib.error.URLError as exc:
        raise ModelProviderError(f"tool chat request failed: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise ModelProviderError("tool chat response was not valid JSON") from exc
    except ValueError as exc:
        raise ModelProviderError("tool chat response exceeds maximum size") from exc
    if not isinstance(raw, dict):
        raise ModelProviderError("tool chat response must be an object")
    choices = raw.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ModelProviderError("tool chat response missing choices")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ModelProviderError("tool chat response missing message")
    content = message.get("content")
    tool_calls = message.get("tool_calls")
    has_content = isinstance(content, str) and bool(content)
    tool_calls_list: list[Any] = tool_calls if isinstance(tool_calls, list) else []
    has_tools = len(tool_calls_list) > 0
    if not has_content and not has_tools:
        raise ModelProviderError("tool chat response missing content and tool_calls")
    finish_reason = "tool_calls" if has_tools else str(choice.get("finish_reason") or "stop")
    out_message: dict[str, Any] = {"role": "assistant", "content": content if has_content else None}
    if has_tools:
        out_message["tool_calls"] = tool_calls_list
    created = int(raw.get("created") or time.time())
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    return {
        "id": str(raw.get("id") or f"onecode-tool-{created}"),
        "object": "chat.completion",
        "created": created,
        "model": str(body.get("model") or config.model),
        "choices": [{"index": 0, "message": out_message, "finish_reason": finish_reason}],
        "usage": usage,
        "onecode": {
            "mode": "tool_passthrough",
            "summary": {"status_label": "completed", "severity": "ok", "tool_calls_count": len(tool_calls_list)},
            "result": {"status": "completed", "run_id": None, "tool_calls_count": len(tool_calls_list)},
        },
    }


def tool_passthrough_stream_chunks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    choices = payload.get("choices") if isinstance(payload.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    raw_message = choice.get("message")
    message: dict[str, Any] = raw_message if isinstance(raw_message, dict) else {}
    content = message.get("content")
    tool_calls = message.get("tool_calls")
    finish_reason = str(choice.get("finish_reason") or ("tool_calls" if isinstance(tool_calls, list) and tool_calls else "stop"))
    base = {
        "id": payload.get("id"),
        "object": "chat.completion.chunk",
        "created": payload.get("created"),
        "model": payload.get("model"),
    }
    chunks: list[dict[str, Any]] = []
    sent_role = False
    if isinstance(content, str) and content:
        chunks.append({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}]})
        sent_role = True
    if isinstance(tool_calls, list) and tool_calls:
        delta_calls = []
        for idx, tc in enumerate(tool_calls):
            if not isinstance(tc, dict):
                continue
            delta_calls.append({
                "index": idx,
                "id": tc.get("id"),
                "type": tc.get("type") or "function",
                "function": tc.get("function") or {},
            })
        delta: dict[str, Any] = {"tool_calls": delta_calls}
        if not sent_role:
            delta["role"] = "assistant"
        chunks.append({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
    chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]})
    return chunks

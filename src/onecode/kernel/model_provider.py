import ast
from contextlib import contextmanager
import contextvars
import hashlib
import http.client
import inspect
import json
import os
import time
import threading
import urllib.error
import urllib.request
from pathlib import Path

from onecode.kernel.http_safety import safe_opener

# Unify credential handling: one opener for every model call.
_SAFE_OPENER = safe_opener()

from dataclasses import dataclass, field
from typing import Any

from onecode.kernel.model_config import DEFAULT_ONECODE_MODEL, MAX_RESPONSE_BYTES, read_bounded_response
from onecode.kernel.model_output_policy import output_control_fields
from onecode.kernel.preset_tests import is_preset_test_path, new_test_asset_allowed


DEFAULT_OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
_MODEL_USAGE: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("onecode_model_usage", default=None)


def empty_model_usage() -> dict[str, Any]:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "call_count": 0,
            "cost_usd": None, "estimated_response_count": 0}


def _usage_int(payload: dict[str, Any], *keys: str) -> int:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return 0


def usage_counts(payload: object) -> dict[str, Any]:
    """Read token and cost fields from a provider response. Missing fields stay at zero."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        usage = {}
    prompt_tokens = _usage_int(usage, "prompt_tokens", "input_tokens")
    completion_tokens = _usage_int(usage, "completion_tokens", "output_tokens")
    total_tokens = _usage_int(usage, "total_tokens") or prompt_tokens + completion_tokens
    cost_usd = None
    for key in ("cost", "total_cost", "cost_usd"):
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            cost_usd = float(value)
            break
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "call_count": 1 if usage else 0,
        "cost_usd": cost_usd,
    }


def begin_model_usage() -> contextvars.Token[dict[str, Any] | None]:
    return _MODEL_USAGE.set(empty_model_usage())


def note_model_usage(payload: object) -> None:
    current = _MODEL_USAGE.get()
    if current is None:
        return
    counts = usage_counts(payload)
    current["prompt_tokens"] += counts["prompt_tokens"]
    current["completion_tokens"] += counts["completion_tokens"]
    current["total_tokens"] += counts["total_tokens"]
    current["call_count"] += counts["call_count"]
    if isinstance(payload, dict) and payload.get('_usage_estimated') is True:
        current['estimated_response_count'] += 1
    if counts["cost_usd"] is not None:
        current["cost_usd"] = float(current["cost_usd"] or 0.0) + float(counts["cost_usd"])


def finish_model_usage(token: contextvars.Token[dict[str, Any] | None]) -> dict[str, Any]:
    totals = dict(_MODEL_USAGE.get() or empty_model_usage())
    _MODEL_USAGE.reset(token)
    return totals
DEFAULT_OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODEL = DEFAULT_ONECODE_MODEL


@dataclass(frozen=True)
class ProviderConfig:
    provider_kind: str
    endpoint: str
    env_key: str
    model: str


DEFAULT_DOMESTIC_PROVIDER_CONFIGS = {
    "qwen": ProviderConfig(
        provider_kind="qwen",
        endpoint="https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        env_key="DASHSCOPE_API_KEY",
        model="qwen-plus",
    ),
    "deepseek": ProviderConfig(
        provider_kind="deepseek",
        endpoint="https://api.deepseek.com/chat/completions",
        env_key="DEEPSEEK_API_KEY",
        model="deepseek-v4-flash",
    ),
    "kimi": ProviderConfig(
        provider_kind="kimi",
        endpoint="https://api.moonshot.ai/v1/chat/completions",
        env_key="MOONSHOT_API_KEY",
        model="kimi-k2",
    ),
    "zhipu": ProviderConfig(
        provider_kind="zhipu",
        endpoint="https://open.bigmodel.cn/api/paas/v4/chat/completions",
        env_key="ZHIPUAI_API_KEY",
        model="glm-4.5",
    ),
    "minimax": ProviderConfig(
        provider_kind="minimax",
        endpoint="https://api.minimaxi.chat/v1/chat/completions",
        env_key="MINIMAX_API_KEY",
        model="MiniMax-Text-01",
    ),
}


PROVIDER_ALIASES = {
    "dashscope": "qwen",
    "moonshot": "kimi",
    "glm": "zhipu",
    "compatible": "openai-compatible",
    "zhipuai": "zhipu",
    "tongyi": "qwen",
    "aliyun": "qwen",
    "minimaxi": "minimax",
}


PROVIDER_FALLBACK_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "zhipu": ("ZHIPUAI_API_KEY", "GLM_API_KEY"),
    "kimi": ("MOONSHOT_API_KEY", "KIMI_API_KEY"),
    "qwen": ("DASHSCOPE_API_KEY", "QWEN_API_KEY"),
    "minimax": ("MINIMAX_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
}


def infer_provider_kind(endpoint: str | None = None, model: str | None = None) -> str | None:
    """Infer domestic or specific model provider kind from endpoint URL or model name."""
    ep = (endpoint or "").lower().strip()
    md = (model or "").lower().strip()
    combined = f"{ep} {md}"

    if "deepseek" in combined:
        return "deepseek"
    if "bigmodel.cn" in ep or "zhipu" in combined or "glm" in combined:
        return "zhipu"
    if "moonshot" in combined or "kimi" in combined:
        return "kimi"
    if "dashscope" in combined or "aliyuncs" in combined or "qwen" in combined:
        return "qwen"
    if "minimax" in combined or "abab" in md:
        return "minimax"
    return None


class MissingModelApiKey(ValueError):
    pass


class ModelProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response_text: str | None = None,
        retryable: bool | None = None,
        budget_state: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_text = response_text
        self.retryable = retryable
        self.budget_state = budget_state


class ModelProviderTimeout(ModelProviderError):
    pass


class ModelResourceBudgetExceeded(ModelProviderError):
    """A local caller budget is exhausted; another HTTP attempt cannot replenish it."""

    def __init__(self, message: str = "model resource budget exceeded") -> None:
        super().__init__(message, retryable=False)


class ModelRequestAdmissionError(ModelResourceBudgetExceeded):
    """A smaller prompt may be planned again; no wire attempt has been committed."""

    compactable = True

    def __init__(self, message: str, *, planning_facts: dict[str, Any]) -> None:
        super().__init__(message)
        self.planning_facts = dict(planning_facts)


class _TransportPreparedBody(dict[str, Any]):
    """Transport wrappers already resolved; this marker is never serialized."""


def _prepare_transport_body(endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
    if isinstance(body, _TransportPreparedBody):
        return body
    prepared = _TransportPreparedBody(body)
    stream_mode = os.environ.get("ONECODE_STREAM_CHAT", "1").strip().lower()
    if stream_mode not in {"0", "false", "no", "off"} and ("chat/completions" in endpoint or "messages" in prepared):
        prepared["stream"] = True
        prepared.setdefault("stream_options", {"include_usage": True})
    return prepared


@dataclass(frozen=True)
class PreparedModelRequest:
    """A complete primary request snapshot; preparing it neither admits nor sends it."""

    prompt: str
    endpoint: str
    body: dict[str, Any]
    timeout_seconds: float
    wire_body_bytes: bytes | None = None
    body_sha256: str | None = None
    admission_body_bytes: bytes | None = None


def _validate_frozen_wire(
    body: dict[str, Any],
    frozen_wire_bytes: bytes,
    expected_body_sha256: str | None = None,
) -> str:
    if not isinstance(frozen_wire_bytes, bytes):
        raise TypeError("frozen_wire_bytes must be bytes")
    digest = hashlib.sha256(frozen_wire_bytes).hexdigest()
    if expected_body_sha256 is not None and digest != expected_body_sha256:
        raise ModelRequestAdmissionError(
            "frozen wire body digest mismatch before dispatch",
            planning_facts={"admission_reason": "frozen_wire_digest_mismatch"},
        )
    try:
        decoded = json.loads(frozen_wire_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelRequestAdmissionError(
            "frozen wire body is not valid JSON before dispatch",
            planning_facts={"admission_reason": "frozen_wire_invalid_json"},
        ) from exc
    if not isinstance(decoded, dict) or decoded != body:
        raise ModelRequestAdmissionError(
            "frozen wire body mutated before dispatch",
            planning_facts={"admission_reason": "frozen_wire_body_mutated"},
        )
    return digest


class ModelOutputError(ValueError):
    """A received response cannot supply an action; never retry it as a transport error."""

    output_boundary = "output_incomplete"

    def __init__(
        self,
        message: str,
        *,
        finish_reason: str | None = None,
        response_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.finish_reason = finish_reason
        self.response_id = response_id


class ModelOutputTruncated(ModelOutputError):
    output_boundary = "output_truncated"

    def __init__(self, *, finish_reason: str, response_id: str | None = None) -> None:
        super().__init__("model response was truncated", finish_reason=finish_reason, response_id=response_id)


class ModelOutputMissingContent(ModelOutputError):
    output_boundary = "output_missing_content"

    def __init__(self, *, response_id: str | None = None) -> None:
        super().__init__("model response is missing action content", response_id=response_id)


class ModelOutputIncomplete(ModelOutputError):
    def __init__(self, *, finish_reason: str = "incomplete", response_id: str | None = None) -> None:
        super().__init__("model response was incomplete", finish_reason=finish_reason, response_id=response_id)


@dataclass(frozen=True)
class ModelPlanAsset:
    path: str
    content: str


@dataclass(frozen=True)
class ModelPlanPatch:
    path: str
    search_block: str
    replace_block: str


@dataclass(frozen=True)
class ModelToolCall:
    tool_name: str
    params: dict[str, Any] = field(default_factory=dict)
    description: str = ""


@dataclass(frozen=True)
class ModelExecutionStep:
    id: str
    description: str
    tool_calls: list[ModelToolCall]
    depends_on: list[str] = field(default_factory=list)
    mode: str = "auto"


@dataclass(frozen=True)
class ModelPlan:
    task: str
    assets: list[ModelPlanAsset] = field(default_factory=list)
    patches: list[ModelPlanPatch] = field(default_factory=list)
    execution_steps: list[ModelExecutionStep] = field(default_factory=list)
    no_action_reason: str | None = None


MODEL_PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["task"],
    "properties": {
        "task": {"type": "string", "minLength": 1},
        "assets": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "content"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "content": {"type": "string"},
                },
            },
        },
        "patches": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "search_block", "replace_block"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "search_block": {"type": "string", "minLength": 1},
                    "replace_block": {"type": "string"},
                },
            },
        },
        "execution_plan": {
            "type": "object",
            "additionalProperties": False,
            "required": ["steps"],
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["id", "description", "tool_calls"],
                        "properties": {
                            "id": {"type": "string", "minLength": 1},
                            "description": {"type": "string"},
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                            "mode": {"type": "string", "enum": ["auto", "review", "manual"]},
                            "tool_calls": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["tool_name", "params"],
                                    "properties": {
                                        "tool_name": {"type": "string", "minLength": 1},
                                        "description": {"type": "string"},
                                        "params": {"type": "object"},
                                    },
                                },
                            },
                        },
                    },
                }
            },
        },
        "no_action": {
            "type": "object",
            "additionalProperties": False,
            "required": ["reason"],
            "properties": {"reason": {"type": "string", "minLength": 1}},
        },
    },
}

MODEL_TOOL_CONTRACTS = {
    "list_files": {"approval": False, "params": {"path": "string", "max_entries": "integer", "max_depth": "integer"}},
    "read_text": {
        "approval": False,
        "params": {
            "path": "string",
            "max_bytes": "integer",
            "max_lines": "integer",
            "start_line": "integer",
            "end_line": "integer",
            "line_numbers": "boolean",
        },
    },
    "search_text": {
        "approval": False,
        "params": {
            "query": "literal string or regex",
            "regex": "boolean",
            "path": "string",
            "max_matches": "integer",
            "max_depth": "integer",
            "max_files": "integer",
            "max_file_bytes": "integer",
            "max_total_bytes": "integer",
        },
    },
    "glob_files": {"approval": False, "params": {"pattern": "string", "path": "string", "max_matches": "integer"}},
    "outline": {"approval": False, "params": {"path": "string"}},
    "git_status": {"approval": False, "params": {}},
    "git_diff": {"approval": False, "params": {}},
    "git_commit": {"approval": True, "params": {"message": "string", "paths": "string[]"}},
    "run_command": {"approval": True, "params": {"argv": "string[]", "timeout_seconds": "integer"}},
    "write_text": {"approval": True, "params": {"path": "string", "content": "string"}},
    "patch_text": {
        "approval": True,
        "params": {"path": "string", "search_block": "string", "replace_block": "string"},
    },
}
SUPPORTED_MODEL_TOOLS = frozenset(MODEL_TOOL_CONTRACTS)


def canonical_provider_kind(provider_kind: str) -> str:
    return PROVIDER_ALIASES.get(provider_kind, provider_kind)


def normalize_chat_endpoint(endpoint_or_base_url: str) -> str:
    endpoint = endpoint_or_base_url.strip()
    if endpoint == "":
        raise ValueError("endpoint must be a non-empty string")
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith("/chat/completions"):
        return endpoint
    return f"{endpoint}/chat/completions"


def resumable_model_status(code: int) -> bool:
    return code in {408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 529}


def build_provider_config(
    provider_kind: str,
    endpoint: str | None,
    model: str | None,
) -> ProviderConfig:
    canonical_kind = canonical_provider_kind(provider_kind)
    if canonical_kind in {"chat", "openai-compatible"}:
        inferred = infer_provider_kind(endpoint, model)
        if inferred is not None:
            canonical_kind = inferred

    if canonical_kind in DEFAULT_DOMESTIC_PROVIDER_CONFIGS:
        default = DEFAULT_DOMESTIC_PROVIDER_CONFIGS[canonical_kind]
        return ProviderConfig(
            provider_kind=canonical_kind,
            endpoint=normalize_chat_endpoint(endpoint) if endpoint is not None else default.endpoint,
            env_key=default.env_key,
            model=model if model is not None else default.model,
        )
    if canonical_kind in {"chat", "openai-compatible"}:
        return ProviderConfig(
            provider_kind=canonical_kind,
            endpoint=normalize_chat_endpoint(endpoint) if endpoint is not None else DEFAULT_OPENAI_CHAT_COMPLETIONS_URL,
            env_key="OPENAI_API_KEY",
            model=model if model is not None else DEFAULT_MODEL,
        )
    if canonical_kind == "responses":
        return ProviderConfig(
            provider_kind=canonical_kind,
            endpoint=endpoint if endpoint is not None else DEFAULT_OPENAI_RESPONSES_URL,
            env_key="OPENAI_API_KEY",
            model=model if model is not None else DEFAULT_MODEL,
        )
    raise ValueError(f"unknown model provider: {provider_kind}")


_RESOLVED_API_KEYS: dict[str, str] = {}


def purge_sensitive_environ_keys() -> None:
    """Purge sensitive API keys and tokens from os.environ to prevent child process inspection."""
    for key in list(os.environ.keys()):
        upper = key.upper()
        if any(marker in upper for marker in ("API_KEY", "SECRET", "TOKEN", "AUTH_KEY")):
            _RESOLVED_API_KEYS[key] = os.environ[key]
            os.environ.pop(key, None)


def api_key_from_env(
    env: dict[str, str] | None = None,
    provider_kind: str = "chat",
    *,
    endpoint: str | None = None,
    model: str | None = None,
    purge: bool = False,
) -> str | None:
    config = build_provider_config(provider_kind, endpoint=endpoint, model=model)
    source = env if env is not None else os.environ
    value = source.get(config.env_key)
    if value is None or value.strip() == "":
        for alt_key in PROVIDER_FALLBACK_ENV_KEYS.get(config.provider_kind, ()):
            candidate = source.get(alt_key)
            if candidate is not None and candidate.strip() != "":
                value = candidate
                break
    if (value is None or value.strip() == "") and config.env_key != "OPENAI_API_KEY":
        value = source.get("OPENAI_API_KEY")

    if value is None or value.strip() == "":
        if env is None:
            for cache_key in (
                config.env_key,
                *PROVIDER_FALLBACK_ENV_KEYS.get(config.provider_kind, ()),
                provider_kind,
                config.provider_kind,
                "OPENAI_API_KEY",
            ):
                cached = _RESOLVED_API_KEYS.get(cache_key)
                if cached is not None and cached.strip() != "":
                    return cached
        return None

    if env is None and purge:
        _RESOLVED_API_KEYS[provider_kind] = value
        _RESOLVED_API_KEYS[config.provider_kind] = value
        _RESOLVED_API_KEYS[config.env_key] = value
        if config.env_key in os.environ:
            os.environ.pop(config.env_key, None)
        for alt_key in PROVIDER_FALLBACK_ENV_KEYS.get(config.provider_kind, ()):
            if alt_key in os.environ:
                os.environ.pop(alt_key, None)
        if "OPENAI_API_KEY" in os.environ:
            os.environ.pop("OPENAI_API_KEY", None)
    return value


def validate_model_plan(
    data: dict[str, Any],
    known_modules: set[str] | None = None,
    existing_preset_tests: set[str] | None = None,
) -> ModelPlan:
    task = data.get("task")
    if not isinstance(task, str) or task == "":
        raise ValueError("task must be a non-empty string")
    assets = data.get("assets", [])
    patches = data.get("patches", [])
    execution_plan = data.get("execution_plan")
    no_action = data.get("no_action")
    if not isinstance(assets, list):
        raise ValueError("assets must be a list")
    if not isinstance(patches, list):
        raise ValueError("patches must be a list")
    execution_steps = validate_execution_plan(execution_plan) if execution_plan is not None else []
    if no_action is not None and (assets or patches or execution_steps):
        raise ValueError("no_action cannot be combined with actions")
    no_action_reason = validate_no_action(no_action) if no_action is not None else None
    if not assets and not patches and not execution_steps and no_action_reason is None:
        raise ValueError("plan must include at least one asset, patch, or execution step")

    plan_assets: list[ModelPlanAsset] = []
    seen_paths: set[str] = set()
    for index, asset in enumerate(assets, start=1):
        if not isinstance(asset, dict):
            raise ValueError(f"asset {index} must be an object")
        unknown_fields = sorted(set(asset) - {"path", "content"})
        if unknown_fields:
            raise ValueError(f"asset {index} has unknown fields: {', '.join(unknown_fields)}")
        path = asset.get("path")
        content = asset.get("content")
        if not isinstance(path, str) or path == "":
            raise ValueError(f"asset {index} path must be a non-empty string")
        if is_preset_test_path(path) and not new_test_asset_allowed(path, existing_preset_tests):
            raise ValueError(f"paths under tests/ are protected: {path}")
        if not isinstance(content, str) or content == "":
            raise ValueError(f"asset {index} content must be a non-empty string")
        if path in seen_paths:
            raise ValueError(f"asset {index} duplicate path: {path}")
        seen_paths.add(path)
        plan_assets.append(ModelPlanAsset(path=path, content=content))
    _reject_unusable_python_assets(plan_assets, known_modules)

    plan_patches: list[ModelPlanPatch] = []
    for index, patch in enumerate(patches, start=1):
        if not isinstance(patch, dict):
            raise ValueError(f"patch {index} must be an object")
        unknown_fields = sorted(set(patch) - {"path", "search_block", "replace_block"})
        if unknown_fields:
            raise ValueError(f"patch {index} has unknown fields: {', '.join(unknown_fields)}")
        path = patch.get("path")
        search_block = patch.get("search_block")
        replace_block = patch.get("replace_block")
        if not isinstance(path, str) or path == "":
            raise ValueError(f"patch {index} path must be a non-empty string")
        if is_preset_test_path(path):
            from onecode.kernel.model_shared import asks_for_new_tests

            if not asks_for_new_tests(task):
                raise ValueError(f"paths under tests/ are protected: {path}")
        if not isinstance(search_block, str) or search_block == "":
            raise ValueError(f"patch {index} search_block must be a non-empty string")
        if not isinstance(replace_block, str) or replace_block == "":
            raise ValueError(f"patch {index} replace_block must be a non-empty string")
        plan_patches.append(
            ModelPlanPatch(path=path, search_block=search_block, replace_block=replace_block)
        )
    return ModelPlan(
        task=task,
        assets=plan_assets,
        patches=plan_patches,
        execution_steps=execution_steps,
        no_action_reason=no_action_reason,
    )


def _reject_unusable_python_assets(assets: list[ModelPlanAsset], known_modules: set[str] | None = None) -> None:
    module_names = set(known_modules or ())
    for asset in assets:
        if not asset.path.endswith(".py"):
            continue
        stem = asset.path.replace("\\", "/").rsplit("/", 1)[-1][:-3]
        if stem and stem != "__init__":
            module_names.add(stem)
    for asset in assets:
        if not asset.path.endswith(".py"):
            continue
        try:
            tree = ast.parse(asset.content)
        except SyntaxError as exc:
            raise ValueError(f"{asset.path} is not valid Python") from exc
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    pkg = alias.name.split(".", 1)[0]
                    if pkg == "pytest":
                        raise ValueError(f"{asset.path} must not import pytest")
                    if pkg == "unittest" and not is_preset_test_path(asset.path):
                        raise ValueError(f"{asset.path} must not import unittest")
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0 and known_modules is None:
                    raise ValueError(f"{asset.path} must not use a relative import")
                if not node.module:
                    continue
                pkg = node.module.split(".", 1)[0]
                if pkg == "pytest":
                    raise ValueError(f"{asset.path} must not import pytest")
                if pkg == "unittest" and not is_preset_test_path(asset.path):
                    raise ValueError(f"{asset.path} must not import unittest")
                parts = node.module.split(".")
                if parts[0] == "src" and (len(parts) < 2 or parts[1] not in module_names):
                    missing = parts[1] if len(parts) > 1 else "src"
                    raise ValueError(f"{asset.path} imports missing module {missing}")
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "_exit":
                    raise ValueError(f"{asset.path} must not call {func.id}")
                elif isinstance(func, ast.Attribute) and func.attr == "_exit":
                    raise ValueError(f"{asset.path} must not call {func.attr}")
                if framework := _imported_test_framework(node):
                    if framework == "pytest" or not is_preset_test_path(asset.path):
                        raise ValueError(f"{asset.path} must not import {framework}")


def _imported_test_framework(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name) and func.id == "__import__":
        target = node.args[0] if node.args else None
    elif isinstance(func, ast.Attribute) and func.attr == "import_module":
        target = node.args[0] if node.args else None
    else:
        return None
    if not isinstance(target, ast.Constant) or not isinstance(target.value, str):
        return None
    root = target.value.split(".", 1)[0]
    if root in {"unittest", "pytest"}:
        return root
    return None


def validate_no_action(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        reason = value.get("reason")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
        for fallback_k in ("detail", "explanation", "summary", "notes"):
            fb = value.get(fallback_k)
            if isinstance(fb, str) and fb.strip():
                return fb.strip()
    raise ValueError("no_action must contain only reason")


def validate_execution_plan(execution_plan: Any) -> list[ModelExecutionStep]:
    if not isinstance(execution_plan, dict):
        raise ValueError("execution_plan must be an object")
    unknown_fields = sorted(set(execution_plan) - {"steps"})
    if unknown_fields:
        raise ValueError(f"execution_plan has unknown fields: {', '.join(unknown_fields)}")
    steps = execution_plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("execution_plan.steps must be a non-empty list")

    parsed_steps = []
    seen_step_ids: set[str] = set()
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise ValueError(f"execution step {index} must be an object")
        unknown_step_fields = sorted(set(step) - {"id", "description", "depends_on", "mode", "tool_calls"})
        if unknown_step_fields:
            raise ValueError(f"execution step {index} has unknown fields: {', '.join(unknown_step_fields)}")
        step_id = step.get("id")
        description = step.get("description")
        depends_on = step.get("depends_on", [])
        mode = step.get("mode", "auto")
        tool_calls = step.get("tool_calls")
        if not isinstance(step_id, str) or step_id == "":
            raise ValueError(f"execution step {index} id must be a non-empty string")
        if step_id in seen_step_ids:
            raise ValueError(f"execution step {index} duplicate id: {step_id}")
        seen_step_ids.add(step_id)
        if not isinstance(description, str):
            raise ValueError(f"execution step {index} description must be a string")
        if not isinstance(depends_on, list) or not all(isinstance(item, str) for item in depends_on):
            raise ValueError(f"execution step {index} depends_on must be a string list")
        if mode not in {"auto", "review", "manual"}:
            raise ValueError(f"execution step {index} mode must be auto, review, or manual")
        if not isinstance(tool_calls, list) or not tool_calls:
            raise ValueError(f"execution step {index} tool_calls must be a non-empty list")
        parsed_steps.append(
            ModelExecutionStep(
                id=step_id,
                description=description,
                depends_on=depends_on,
                mode=mode,
                tool_calls=[
                    validate_tool_call(step_index=index, call_index=call_index, tool_call=tool_call)
                    for call_index, tool_call in enumerate(tool_calls, start=1)
                ],
            )
        )
    return parsed_steps


def validate_tool_call(step_index: int, call_index: int, tool_call: Any) -> ModelToolCall:
    if not isinstance(tool_call, dict):
        raise ValueError(f"execution step {step_index} tool {call_index} must be an object")
    unknown_fields = sorted(set(tool_call) - {"tool_name", "description", "params"})
    if unknown_fields:
        raise ValueError(
            f"execution step {step_index} tool {call_index} has unknown fields: {', '.join(unknown_fields)}"
        )
    tool_name = tool_call.get("tool_name")
    description = tool_call.get("description", "")
    params = tool_call.get("params")
    if not isinstance(tool_name, str) or tool_name == "":
        raise ValueError(f"execution step {step_index} tool {call_index} name must be a non-empty string")
    if tool_name not in SUPPORTED_MODEL_TOOLS:
        raise ValueError(f"execution step {step_index} tool {call_index} unsupported tool: {tool_name}")
    if not isinstance(description, str):
        raise ValueError(f"execution step {step_index} tool {call_index} description must be a string")
    if not isinstance(params, dict):
        raise ValueError(f"execution step {step_index} tool {call_index} params must be an object")
    if tool_name in {"write_text", "patch_text"}:
        path_val = params.get("path")
        if isinstance(path_val, str) and is_preset_test_path(path_val):
            raise ValueError(f"paths under tests/ are protected: {path_val}")
    elif tool_name == "git_commit":
        paths_val = params.get("paths")
        if isinstance(paths_val, list):
            for p in paths_val:
                if isinstance(p, str) and is_preset_test_path(p):
                    raise ValueError(f"paths under tests/ are protected: {p}")
    return ModelToolCall(tool_name=tool_name, description=description, params=params)


def extract_response_text(response: dict[str, Any]) -> str:
    response_id = response.get("id") if isinstance(response.get("id"), str) else None
    details = response.get("incomplete_details")
    incomplete_reason = details.get("reason") if isinstance(details, dict) else None
    if incomplete_reason == "max_output_tokens":
        raise ModelOutputTruncated(finish_reason=incomplete_reason, response_id=response_id)
    status = response.get("status")
    if isinstance(status, str) and status != "completed":
        raise ModelOutputIncomplete(
            finish_reason=incomplete_reason if isinstance(incomplete_reason, str) else status or "incomplete",
            response_id=response_id,
        )
    output_text = response.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text
    chunks: list[str] = []
    outputs = response.get("output")
    for output in outputs if isinstance(outputs, list) else []:
        if (not isinstance(output, dict) or output.get("type") not in {None, "message"}
                or output.get("role") not in {None, "assistant"}):
            continue
        contents = output.get("content")
        for content in contents if isinstance(contents, list) else []:
            if (isinstance(content, dict) and content.get("type") in {None, "text", "output_text"}
                    and isinstance(content.get("text"), str)):
                chunks.append(content["text"])
    text = "".join(chunks)
    if text.strip():
        return text
    raise ModelOutputMissingContent(response_id=response_id)


def json_object_from_model_text(text: str) -> Any:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError as exc:
        start = stripped.find("{")
        if start == -1:
            raise
        try:
            payload, _end = json.JSONDecoder().raw_decode(stripped[start:])
        except json.JSONDecodeError:
            if not stripped.rstrip().endswith("}"):
                raise ValueError("model response was truncated") from exc
            raise
        return payload


def _message_text(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif (isinstance(item, dict) and item.get("type") in {None, "text", "output_text"}
              and isinstance(item.get("text"), str)):
            parts.append(item["text"])
    if not parts:
        return None
    return "".join(parts)


def workspace_python_modules(workspace: Path) -> set[str]:
    names: set[str] = set()
    skip = {".git", ".onecode", ".venv", "venv", "__pycache__", "build", "dist", "node_modules"}
    for folder in ("src", "tests"):
        root = workspace / folder
        if root.is_dir():
            for path in root.rglob("*.py"):
                if "__pycache__" in path.parts:
                    continue
                stem = path.name[:-3]
                if stem and stem != "__init__":
                    names.add(stem)
    if workspace.is_dir():
        for item in workspace.iterdir():
            if item.is_dir() and item.name not in skip and not item.name.startswith("."):
                for path in item.glob("*.py"):
                    stem = path.name[:-3]
                    if stem and stem != "__init__":
                        names.add(stem)
    return names


def normalize_model_plan_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return payload
    normalized = dict(payload)
    if "patches" in normalized and normalized["patches"] is None:
        normalized["patches"] = []
    if "assets" in normalized and normalized["assets"] is None:
        normalized["assets"] = []
    if isinstance(normalized.get("execution_plan"), dict) and not normalized["execution_plan"].get("steps"):
        normalized.pop("execution_plan", None)
    elif "execution_plan" in normalized and normalized["execution_plan"] is None:
        normalized.pop("execution_plan", None)
    if "no_action" in normalized:
        na = normalized["no_action"]
        if na is False or na is None or na == "":
            normalized.pop("no_action", None)
        elif na is True:
            normalized["no_action"] = {"reason": "no further action required"}
        elif isinstance(na, str):
            trimmed = na.strip()
            if trimmed:
                normalized["no_action"] = {"reason": trimmed}
            else:
                normalized.pop("no_action", None)
        elif isinstance(na, dict):
            reason = (
                na.get("reason")
                or na.get("detail")
                or na.get("explanation")
                or na.get("summary")
                or na.get("notes")
                or ""
            )
            reason_str = str(reason).strip() if reason else ""
            if reason_str:
                normalized["no_action"] = {"reason": reason_str}
            else:
                normalized["no_action"] = {"reason": "no further action required"}
    if not normalized.get("task") or not isinstance(normalized.get("task"), str):
        normalized["task"] = "workspace_task"
    if "assets" not in normalized and ("target" in normalized or "path" in normalized) and "content" in normalized:
        target_path = normalized.get("target") or normalized.get("path")
        if isinstance(target_path, str) and isinstance(normalized.get("content"), str):
            normalized["assets"] = [{"path": target_path, "content": normalized["content"]}]
    if isinstance(normalized.get("assets"), list):
        fixed_assets: list[dict[str, Any]] = []
        for a in normalized["assets"]:
            if isinstance(a, dict):
                a_copy = dict(a)
                for meta_key in (
                    "description", "comment", "comments", "summary",
                    "explanation", "title", "notes", "rationale", "reason",
                ):
                    a_copy.pop(meta_key, None)
                fixed_assets.append(a_copy)
        normalized["assets"] = fixed_assets
    if "patches" not in normalized and isinstance(normalized.get("patch"), dict):
        normalized["patches"] = [normalized["patch"]]
    elif "patches" not in normalized and ("search_block" in normalized and "replace_block" in normalized):
        target_path = normalized.get("path") or normalized.get("target")
        if isinstance(target_path, str):
            normalized["patches"] = [{
                "path": target_path,
                "search_block": normalized["search_block"],
                "replace_block": normalized["replace_block"],
            }]
    if isinstance(normalized.get("patches"), list):
        fixed_patches: list[dict[str, Any]] = []
        for p in normalized["patches"]:
            if isinstance(p, dict):
                p_copy = dict(p)
                for meta_key in (
                    "description", "comment", "comments", "summary",
                    "explanation", "title", "notes", "rationale", "reason",
                    "line", "start_line", "end_line", "index",
                ):
                    p_copy.pop(meta_key, None)
                p_path = p_copy.get("path")
                if isinstance(p_path, str) and p_path.startswith("/") and not p_path.startswith("//"):
                    p_copy["path"] = p_path.lstrip("/")
                if isinstance(p_copy.get("search_block"), list):
                    p_copy["search_block"] = "".join(
                        line if line.endswith(("\n", "\r\n")) else line + "\n"
                        for line in p_copy["search_block"]
                        if isinstance(line, str)
                    )
                if isinstance(p_copy.get("replace_block"), list):
                    p_copy["replace_block"] = "".join(
                        line if line.endswith(("\n", "\r\n")) else line + "\n"
                        for line in p_copy["replace_block"]
                        if isinstance(line, str)
                    )
                fixed_patches.append(p_copy)
        normalized["patches"] = fixed_patches
    return normalized


def parse_response_plan(
    response: dict[str, Any],
    known_modules: set[str] | None = None,
    existing_preset_tests: set[str] | None = None,
) -> ModelPlan:
    try:
        payload = json_object_from_model_text(extract_response_text(response))
    except json.JSONDecodeError as exc:
        raise ValueError("model response was not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("model response JSON must be an object")
    return validate_model_plan(
        normalize_model_plan_payload(payload),
        known_modules=known_modules,
        existing_preset_tests=existing_preset_tests,
    )


def _responses_input_message(role: str, text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "role": role,
        "content": [{"type": "input_text", "text": text}],
    }


def _responses_prompt_cache() -> dict[str, str]:
    value = os.environ.get("ONECODE_PROMPT_CACHE_KEY", "").strip()
    if value == "":
        return {}
    return {"prompt_cache_key": value}


def _responses_json_schema_enabled() -> bool:
    mode = os.environ.get("ONECODE_RESPONSES_TEXT_FORMAT", "json_schema").strip().casefold()
    return mode not in {"off", "text", "none", "false", "0"}


def _read_provider_output(owner: Any, reader: Any, payload: dict[str, Any], **kwargs: Any) -> Any:
    try:
        result = reader(payload, **kwargs)
    except ModelOutputTruncated:
        owner.output_recovery_active = True
        raise
    owner.output_recovery_active = False
    return result


class OpenAIResponsesProvider:
    manages_model_budget = True
    supports_request_planning = True
    def __init__(self, api_key: str, *, endpoint: str = DEFAULT_OPENAI_RESPONSES_URL) -> None:
        if api_key.strip() == "":
            raise MissingModelApiKey("OPENAI_API_KEY is required for model-backed runs")
        self.api_key = api_key
        self.endpoint = endpoint
        self.last_transmitted_temperature: float | None = None
        self.last_wire_dispatch: dict[str, Any] | None = None
        self.output_recovery_active = False

    def request_payload(
        self,
        task: str,
        *,
        model: str,
        planning_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "stream": False,
            "input": [
                _responses_input_message("system", canonical_planning_prompt(planning_context, task=task)),
                _responses_input_message("user", task),
            ],
        }
        payload.update(_responses_prompt_cache())
        payload.update(output_control_fields(self.endpoint, model, responses=True, recovering=self.output_recovery_active))
        if _responses_json_schema_enabled():
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "onecode_task_plan",
                    "strict": True,
                    "schema": MODEL_PLAN_SCHEMA,
                }
            }
        return payload

    def create_plan(
        self,
        task: str,
        *,
        model: str,
        http_timeout_seconds: float,
        planning_context: dict[str, Any] | None = None,
        known_modules: set[str] | None = None,
        existing_preset_tests: set[str] | None = None,
    ) -> ModelPlan:
        response_payload = _post_model_json(
            self.endpoint,
            self.api_key,
            self.request_payload(task, model=model, planning_context=planning_context),
            http_timeout_seconds,
        )
        note_model_usage(response_payload)
        return _read_provider_output(self, parse_response_plan,
            response_payload,
            known_modules=known_modules,
            existing_preset_tests=existing_preset_tests,
        )

    def prepare_complete_request(
        self,
        prompt: str,
        *,
        model: str | None = None,
        http_timeout_seconds: float = 60.0,
    ) -> PreparedModelRequest:
        resolved_model = model or os.environ.get("ONECODE_MODEL", "deepseek-chat")
        body: dict[str, Any] = {
            "model": resolved_model,
            "stream": False,
            "input": [_responses_input_message("user", prompt)],
        }
        body.update(_responses_prompt_cache())
        body.update(output_control_fields(self.endpoint, resolved_model, responses=True, recovering=self.output_recovery_active))
        return PreparedModelRequest(prompt, self.endpoint, _prepare_transport_body(self.endpoint, body), http_timeout_seconds)

    def complete_prepared(self, request: PreparedModelRequest) -> str:
        payload = _invoke_post_model_json(self, request, self.api_key)
        note_model_usage(payload)
        return _read_provider_output(self, extract_response_text, payload)

    def complete(self, prompt: str, *, model: str | None = None, http_timeout_seconds: float = 60.0) -> str:
        return self.complete_prepared(self.prepare_complete_request(
            prompt, model=model, http_timeout_seconds=http_timeout_seconds))


def _chat_thinking_fields() -> dict[str, Any]:
    mode = os.environ.get("ONECODE_CHAT_THINKING", "").strip().casefold()
    if mode in {"off", "disabled", "false", "0", "none"}:
        return {"thinking": {"type": "disabled"}}
    return {}


def _model_user_agent() -> str:
    return os.environ.get("ONECODE_USER_AGENT", "onecode/0.8")


class OpenAIChatCompletionsProvider:
    manages_model_budget = True
    supports_request_planning = True
    def __init__(
        self,
        api_key: str,
        *,
        endpoint: str = DEFAULT_OPENAI_CHAT_COMPLETIONS_URL,
        env_key: str = "OPENAI_API_KEY",
    ) -> None:
        if api_key.strip() == "":
            raise MissingModelApiKey(f"{env_key} is required for model-backed runs")
        self.api_key = api_key
        self.endpoint = endpoint
        self.env_key = env_key
        self.last_transmitted_temperature: float | None = None
        self.last_wire_dispatch: dict[str, Any] | None = None
        self.output_recovery_active = False

    def request_payload(
        self,
        task: str,
        *,
        model: str,
        planning_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        system_content = canonical_planning_prompt(planning_context, task=task)
        embed_system = os.environ.get("ONECODE_EMBED_SYSTEM_IN_USER", "").lower() in {"1", "true", "yes"}
        user_content = f"{system_content}\n\nTask: {task}" if embed_system else task
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": system_content,
                },
                {"role": "user", "content": user_content},
            ],
            "response_format": {"type": "json_object"},
        }
        payload.update(_chat_thinking_fields())
        stream_val = os.environ.get("ONECODE_STREAM_CHAT", "1").strip().lower()
        if stream_val not in {"0", "false", "no", "off"}:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        payload.update(output_control_fields(self.endpoint, model, recovering=self.output_recovery_active))
        return payload

    def parse_response(
        self,
        response: dict[str, Any],
        known_modules: set[str] | None = None,
        existing_preset_tests: set[str] | None = None,
    ) -> ModelPlan:
        content = _read_provider_output(self, _chat_message_text, response)
        try:
            payload = json_object_from_model_text(content)
        except json.JSONDecodeError as exc:
            raise ValueError("model response was not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("model response JSON must be an object")
        return validate_model_plan(
            normalize_model_plan_payload(payload),
            known_modules=known_modules,
            existing_preset_tests=existing_preset_tests,
        )

    def create_plan(
        self,
        task: str,
        *,
        model: str,
        http_timeout_seconds: float,
        planning_context: dict[str, Any] | None = None,
        known_modules: set[str] | None = None,
        existing_preset_tests: set[str] | None = None,
    ) -> ModelPlan:
        body = self.request_payload(task, model=model, planning_context=planning_context)
        response_payload = _post_model_json(self.endpoint, self.api_key, body, http_timeout_seconds)
        note_model_usage(response_payload)
        if not isinstance(response_payload, dict):
            raise ModelProviderError("model response envelope must be an object")
        return self.parse_response(
            response_payload,
            known_modules=known_modules,
            existing_preset_tests=existing_preset_tests,
        )

    def prepare_complete_request(
        self,
        prompt: str,
        *,
        model: str | None = None,
        http_timeout_seconds: float = 60.0,
    ) -> PreparedModelRequest:
        resolved_model = model or os.environ.get("ONECODE_MODEL", "deepseek-chat")
        body: dict[str, Any] = {
            "model": resolved_model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        body.update(_chat_thinking_fields())
        body.update(output_control_fields(self.endpoint, resolved_model, recovering=self.output_recovery_active))
        return PreparedModelRequest(prompt, self.endpoint, _prepare_transport_body(self.endpoint, body), http_timeout_seconds)

    def complete_prepared(self, request: PreparedModelRequest) -> str:
        payload = _invoke_post_model_json(self, request, self.api_key)
        note_model_usage(payload)
        return _read_provider_output(self, _chat_message_text, payload)

    def complete(self, prompt: str, *, model: str | None = None, http_timeout_seconds: float = 60.0) -> str:
        return self.complete_prepared(self.prepare_complete_request(
            prompt, model=model, http_timeout_seconds=http_timeout_seconds))


def complete_model_text(
    *,
    provider_kind: str,
    endpoint: str | None,
    model: str | None,
    api_key: str | None,
    prompt: str,
    timeout_seconds: float,
) -> str:
    config = build_provider_config(provider_kind, endpoint=endpoint, model=model)
    if api_key is None or api_key.strip() == "":
        raise MissingModelApiKey(f"{config.env_key} is required for model-backed runs")
    if config.provider_kind == "responses":
        body = {
            "model": config.model,
            "stream": False,
            "input": [_responses_input_message("user", prompt)],
        }
        body.update(_responses_prompt_cache())
        body.update(output_control_fields(config.endpoint, config.model, responses=True))
    else:
        body = {
            "model": config.model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        body.update(_chat_thinking_fields())
        body.update(output_control_fields(config.endpoint, config.model))
    payload = _post_model_json(config.endpoint, api_key, body, timeout_seconds)
    note_model_usage(payload)
    if config.provider_kind == "responses":
        return extract_response_text(payload)
    return _chat_message_text(payload)


def _chat_message_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ModelProviderError("missing chat completion choices")
    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        raise ModelProviderError("invalid chat completion choice")
    response_id = payload.get("id") if isinstance(payload.get("id"), str) else None
    finish_reason = first_choice.get("finish_reason")
    if finish_reason in {"length", "max_tokens"}:
        raise ModelOutputTruncated(finish_reason=finish_reason, response_id=response_id)
    if payload.get("_stream_complete") is False:
        raise ModelOutputIncomplete(finish_reason="stream_incomplete", response_id=response_id)
    message = first_choice.get("message")
    content = _message_text(message.get("content")) if isinstance(message, dict) else None
    if not isinstance(content, str) or content.strip() == "":
        raise ModelOutputMissingContent(response_id=response_id)
    return content


def _fallback_channel_config() -> tuple[str, str, str | None] | None:
    endpoint = os.environ.get("ONECODE_FALLBACK_ENDPOINT", "").strip()
    api_key = os.environ.get("ONECODE_FALLBACK_API_KEY", "").strip()
    model = os.environ.get("ONECODE_FALLBACK_MODEL", "").strip() or None
    if endpoint and api_key:
        return endpoint, api_key, model
    return None


def _read_streaming_chat_response(response: Any, *, max_bytes: int = MAX_RESPONSE_BYTES,
                                  deadline: float | None = None) -> dict[str, Any]:
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    finish_reason: str | None = None
    received_bytes = 0
    resp_id: str | None = None
    usage_dict: dict[str, Any] | None = None
    for raw_line in _bounded_stream_lines(response, max_bytes=max_bytes, deadline=deadline):
        if deadline is not None and time.monotonic() >= deadline:
            raise ModelProviderTimeout("model stream exceeded total deadline")
        received_bytes += len(raw_line)
        if received_bytes > max_bytes:
            raise ModelResourceBudgetExceeded("model stream exceeded maximum response bytes")
        line = raw_line.decode("utf-8").strip()
        if not line or not line.startswith("data: "):
            continue
        data_str = line[6:]
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
            if not resp_id and chunk.get("id"):
                resp_id = chunk.get("id")
            if isinstance(chunk.get("usage"), dict):
                usage_dict = chunk["usage"]
            choices = chunk.get("choices", [])
            if choices:
                delta = choices[0].get("delta", {})
                if delta.get("content"):
                    content_parts.append(delta["content"])
                if delta.get("reasoning_content"):
                    reasoning_parts.append(delta["reasoning_content"])
                reason = choices[0].get("finish_reason")
                if isinstance(reason, str) and reason.strip():
                    finish_reason = reason
        except json.JSONDecodeError:
            pass
    usage_estimated = not usage_dict
    if not usage_dict:
        total_chars = sum(len(p) for p in content_parts) + sum(len(p) for p in reasoning_parts)
        est_tokens = max(1, total_chars // 4)
        usage_dict = {
            "prompt_tokens": 0,
            "completion_tokens": est_tokens,
            "total_tokens": est_tokens,
        }
    return {
        "id": resp_id,
        "object": "chat.completion",
        "_stream_complete": finish_reason is not None,
        "_usage_estimated": usage_estimated,
        "usage": usage_dict,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "".join(content_parts),
                    "reasoning_content": "".join(reasoning_parts),
                },
                "finish_reason": finish_reason,
            }
        ],
    }


def _bounded_stream_lines(response: Any, *, max_bytes: int, deadline: float | None) -> Any:
    """Bound each read as well as aggregation; socket waits consume total deadline."""
    remaining = max_bytes
    fallback = iter(response) if not callable(getattr(response, 'readline', None)) else None
    while True:
        if deadline is not None:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise ModelProviderTimeout('model stream exceeded total deadline')
            sock = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
            if sock is not None:
                sock.settimeout(timeout)
        raw = next(fallback, b'') if fallback is not None else response.readline(remaining + 1)
        if not raw:
            return
        remaining -= len(raw)
        if remaining < 0:
            raise ModelResourceBudgetExceeded('model stream exceeded maximum response bytes')
        yield raw


@contextmanager
def _response_deadline(response: Any, deadline: float) -> Any:
    """Close a stalled/dripping body at the request's total deadline."""
    expired = threading.Event()

    def cancel() -> None:
        expired.set()
        sock = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
        if sock is not None:
            try:
                import socket
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        elif callable(getattr(response, 'close', None)):
            response.close()

    timer = threading.Timer(max(0.0, deadline - time.monotonic()), cancel)
    timer.daemon = True
    timer.start()
    try:
        try:
            yield
        except (OSError, ValueError):
            if expired.is_set() or time.monotonic() >= deadline:
                raise ModelProviderTimeout('model response exceeded total deadline') from None
            raise
        if expired.is_set() or time.monotonic() >= deadline:
            raise ModelProviderTimeout('model response exceeded total deadline')
    finally:
        timer.cancel()


def _read_wire_response(response: Any, deadline: float) -> dict[str, Any]:
    with _response_deadline(response, deadline):
        headers = getattr(response, 'headers', None)
        if headers is None and callable(getattr(response, 'info', None)):
            headers = response.info()
        content_type = str(headers.get('Content-Type', '') or '') if headers is not None and hasattr(headers, 'get') else ''
        payload = (_read_streaming_chat_response(response, deadline=deadline) if 'text/event-stream' in content_type
                   else json.loads(read_bounded_response(response).decode('utf-8')))
        return payload


def _read_http_error_body(response: Any, deadline: float) -> str:
    try:
        with _response_deadline(response, deadline):
            return response.read(4096).decode('utf-8', errors='replace')[:1000]
    except (OSError, ValueError):
        return ''
    finally:
        response.close()


def _model_retry_backoff(seconds: float) -> None:
    from onecode.kernel.model_budget import current_model_budget

    budget = current_model_budget()
    if budget is not None:
        budget.check()
        if budget.max_wallclock_seconds is not None:
            seconds = min(seconds, max(0.0, budget.started_at + budget.max_wallclock_seconds - time.monotonic()))
    time.sleep(seconds)
    if budget is not None:
        budget.check()


def _failed_model_request_state(budget: Any) -> tuple[dict[str, Any] | None, bool]:
    """Settle an unknown attempt without replacing the provider's original cause."""
    if budget is None:
        return None, False
    budget.request_failed()
    state = budget.snapshot()
    try:
        budget.check()
    except ModelResourceBudgetExceeded as exc:
        state['stop_reason'] = str(exc)
        return state, True
    return state, False


def _authorize_wire_attempt(
    endpoint: str,
    req_body: dict[str, Any],
    timeout_seconds: float,
    budget: Any,
    *,
    attempt: int,
    frozen_wire_bytes: bytes | None,
    expected_body_sha256: str | None,
    wire_receipt: dict[str, Any] | None,
) -> tuple[float, bytes]:
    if frozen_wire_bytes is not None:
        try:
            if budget is not None:
                _, request_timeout, encoded_body = budget.before_frozen_request(
                    req_body,
                    timeout_seconds,
                    frozen_wire_bytes=frozen_wire_bytes,
                    expected_body_sha256=expected_body_sha256,
                )
            else:
                _validate_frozen_wire(req_body, frozen_wire_bytes, expected_body_sha256)
                request_timeout, encoded_body = timeout_seconds, frozen_wire_bytes
        except ModelRequestAdmissionError:
            if wire_receipt is not None and attempt == 0:
                wire_receipt.update(
                    endpoint=endpoint,
                    body_sha256=expected_body_sha256 or hashlib.sha256(frozen_wire_bytes).hexdigest(),
                    wire_bytes=len(frozen_wire_bytes),
                    frozen_wire_used=True,
                    matches_planned_body=False,
                    attempts=0,
                    status="rejected_pre_dispatch",
                )
            raise
    else:
        request_body, request_timeout = (
            budget.before_request(req_body, timeout_seconds) if budget else (req_body, timeout_seconds)
        )
        encoded_body = json.dumps(request_body).encode("utf-8")
    body_digest = hashlib.sha256(encoded_body).hexdigest()
    if wire_receipt is not None:
        wire_receipt.update(
            endpoint=endpoint,
            body_sha256=body_digest,
            wire_bytes=len(encoded_body),
            frozen_wire_used=frozen_wire_bytes is not None,
            matches_planned_body=(
                True
                if frozen_wire_bytes is None
                else (expected_body_sha256 is None or body_digest == expected_body_sha256)
            ),
            attempts=attempt + 1,
            status="dispatched",
        )
    return request_timeout, encoded_body


def _retry_backoff_or_block(
    budget: Any,
    attempt: int,
    max_attempts: int,
    budget_state: dict[str, Any] | None,
    blocked: bool,
) -> tuple[bool, dict[str, Any] | None, bool]:
    if not blocked and attempt < max_attempts - 1:
        try:
            _model_retry_backoff(1.0 * (attempt + 1))
            return True, budget_state, False
        except ModelResourceBudgetExceeded as stop:
            return False, {**(budget.snapshot() if budget else {}), 'stop_reason': str(stop)}, True
    return False, budget_state, blocked


def _is_timeout_http_error(code: int, reason_text: str) -> bool:
    lowered = reason_text.lower()
    return code in {408, 504, 524} or "time-out" in lowered or "timeout" in lowered


def _raise_http_model_error(
    exc: urllib.error.HTTPError,
    reason_text: str,
    resp_body: str,
    budget_state: dict[str, Any] | None,
    blocked: bool,
) -> None:
    if _is_timeout_http_error(exc.code, reason_text):
        raise ModelProviderTimeout(
            f"model request timed out: {exc.code} {reason_text}",
            status_code=exc.code,
            response_text=resp_body,
            retryable=False if blocked else None,
            budget_state=budget_state,
        ) from exc
    if resumable_model_status(exc.code):
        raise ModelProviderTimeout(
            f"model request can be resumed: {exc.code}",
            status_code=exc.code,
            response_text=resp_body,
            retryable=False if blocked else None,
            budget_state=budget_state,
        ) from exc
    err_msg = f"model request failed with HTTP {exc.code}: {exc.reason}"
    if resp_body:
        err_msg += f" - {resp_body[:200]}"
    raise ModelProviderError(
        err_msg,
        status_code=exc.code,
        response_text=resp_body,
        retryable=False if blocked else resumable_model_status(exc.code),
        budget_state=budget_state,
    ) from exc


def _post_model_json_direct(
    endpoint: str,
    api_key: str,
    body: dict[str, Any],
    timeout_seconds: float,
    *,
    max_attempts: int = 3,
    frozen_wire_bytes: bytes | None = None,
    expected_body_sha256: str | None = None,
    wire_receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from onecode.kernel.model_budget import current_model_budget

    budget = current_model_budget()
    last_url_error: urllib.error.URLError | None = None
    req_body = body if frozen_wire_bytes is not None else _prepare_transport_body(endpoint, body)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": _model_user_agent(),
    }
    for attempt in range(max_attempts):
        request_timeout, encoded_body = _authorize_wire_attempt(
            endpoint,
            req_body,
            timeout_seconds,
            budget,
            attempt=attempt,
            frozen_wire_bytes=frozen_wire_bytes,
            expected_body_sha256=expected_body_sha256,
            wire_receipt=wire_receipt,
        )
        request = urllib.request.Request(
            endpoint,
            data=encoded_body,
            headers=headers,
            method="POST",
        )
        try:
            deadline = time.monotonic() + request_timeout
            with _SAFE_OPENER.open(request, timeout=request_timeout) as response:
                payload = _read_wire_response(response, deadline)
            if budget:
                try:
                    budget.after_response(payload if isinstance(payload, dict) else {})
                except ModelResourceBudgetExceeded:
                    note_model_usage(payload)  # Usage survives a received response rejected by the local budget.
                    if wire_receipt is not None:
                        wire_receipt["status"] = "failed"
                    raise
            if wire_receipt is not None:
                wire_receipt["status"] = "confirmed"
            break
        except TimeoutError as exc:
            budget_state, blocked = _failed_model_request_state(budget)
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            raise ModelProviderTimeout("model request timed out", budget_state=budget_state,
                                       retryable=False if blocked else None) from exc
        except urllib.error.HTTPError as exc:
            budget_state, blocked = _failed_model_request_state(budget)
            reason_text = str(getattr(exc, "reason", "") or "")
            try:
                resp_body = _read_http_error_body(exc, deadline)
            except ModelProviderTimeout:
                # The provider status is established even if its diagnostic body stalls.
                exc.close()
                resp_body = ''
                blocked = True
            if resumable_model_status(exc.code) and not (
                frozen_wire_bytes is not None and _is_timeout_http_error(exc.code, reason_text)
            ):
                should_retry, budget_state, blocked = _retry_backoff_or_block(
                    budget, attempt, max_attempts, budget_state, blocked,
                )
                if should_retry:
                    continue
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            _raise_http_model_error(exc, reason_text, resp_body, budget_state, blocked)
        except urllib.error.URLError as exc:
            budget_state, blocked = _failed_model_request_state(budget)
            last_url_error = exc
            reason_text = str(getattr(exc, "reason", "") or "")
            is_timeout_url = (
                isinstance(exc.reason, TimeoutError)
                or "timed out" in reason_text.lower()
                or "time-out" in reason_text.lower()
            )
            if not (frozen_wire_bytes is not None and is_timeout_url):
                should_retry, budget_state, blocked = _retry_backoff_or_block(
                    budget, attempt, max_attempts, budget_state, blocked,
                )
                if should_retry:
                    continue
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            if is_timeout_url:
                raise ModelProviderTimeout(f"model request timed out: {reason_text}", budget_state=budget_state,
                                           retryable=False if blocked else None) from exc
            raise ModelProviderError(f"model request failed: {exc.reason}", budget_state=budget_state,
                                     retryable=False if blocked else None) from exc
        except (http.client.HTTPException, OSError) as exc:
            budget_state, blocked = _failed_model_request_state(budget)
            should_retry, budget_state, blocked = _retry_backoff_or_block(
                budget, attempt, max_attempts, budget_state, blocked,
            )
            if should_retry:
                continue
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            raise ModelProviderError(
                f"model stream interrupted: {exc}",
                budget_state=budget_state,
                retryable=False if blocked else None,
            ) from exc
        except json.JSONDecodeError as exc:
            budget_state, blocked = _failed_model_request_state(budget)
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            raise ModelProviderError(
                "model response envelope was not valid JSON",
                retryable=False if blocked else None,
                budget_state=budget_state,
            ) from exc
        except ValueError as exc:
            budget_state, _ = _failed_model_request_state(budget)
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            raise ModelProviderError("model response exceeds maximum size", retryable=False,
                                     budget_state=budget_state) from exc
        except ModelProviderError as exc:
            budget_state, blocked = _failed_model_request_state(budget)
            if budget_state is not None:
                exc.budget_state = budget_state
            if blocked:
                exc.retryable = False
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            raise
    else:
        if wire_receipt is not None:
            wire_receipt["status"] = "failed"
        raise ModelProviderError("model request failed: connection failed") from last_url_error
    if not isinstance(payload, dict):
        if wire_receipt is not None:
            wire_receipt["status"] = "failed"
        raise ModelProviderError("model response envelope must be an object")
    return payload


def _post_model_json(
    endpoint: str,
    api_key: str,
    body: dict[str, Any],
    timeout_seconds: float,
    *,
    frozen_wire_bytes: bytes | None = None,
    expected_body_sha256: str | None = None,
    wire_receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from onecode.kernel.model_budget import begin_model_turn, model_budget_scope

    with model_budget_scope(), begin_model_turn():
        fallback = None if frozen_wire_bytes is not None else _fallback_channel_config()
        if fallback is not None and fallback[0] == endpoint:
            fallback = None
        extra_kwargs: dict[str, Any] = {}
        if frozen_wire_bytes is not None:
            extra_kwargs["frozen_wire_bytes"] = frozen_wire_bytes
        if expected_body_sha256 is not None:
            extra_kwargs["expected_body_sha256"] = expected_body_sha256
        if wire_receipt is not None:
            extra_kwargs["wire_receipt"] = wire_receipt
        try:
            return _post_model_json_direct(
                endpoint,
                api_key,
                body,
                timeout_seconds,
                max_attempts=2 if fallback else 3,
                **extra_kwargs,
            )
        except ModelProviderError as exc:
            if exc.retryable is False or fallback is None:
                raise
            fb_endpoint, fb_key, fb_model = fallback
            fallback_body = dict(body)
            if fb_model and "model" in fallback_body:
                fallback_body["model"] = fb_model
            fb_kwargs: dict[str, Any] = {"wire_receipt": wire_receipt} if wire_receipt is not None else {}
            return _post_model_json_direct(
                fb_endpoint,
                fb_key,
                fallback_body,
                timeout_seconds,
                max_attempts=1,
                **fb_kwargs,
            )


def _post_model_json_accepts_frozen() -> bool:
    target: Any = _post_model_json
    side_effect = getattr(target, "side_effect", None)
    if callable(side_effect):
        target = side_effect
    signature = inspect.signature(target)
    return (
        "frozen_wire_bytes" in signature.parameters
        or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values())
    )


def _invoke_post_model_json(
    owner: Any,
    request: PreparedModelRequest,
    api_key: str,
) -> dict[str, Any]:
    owner.last_transmitted_temperature = request.body.get("temperature")
    owner.last_wire_dispatch = None
    receipt: dict[str, Any] = {}
    frozen_bytes = request.wire_body_bytes
    expected_sha = request.body_sha256
    try:
        accepts_frozen = _post_model_json_accepts_frozen()
        if accepts_frozen:
            payload = _post_model_json(
                request.endpoint,
                api_key,
                request.body,
                request.timeout_seconds,
                frozen_wire_bytes=frozen_bytes,
                expected_body_sha256=expected_sha,
                wire_receipt=receipt,
            )
        else:
            if frozen_bytes is not None:
                _validate_frozen_wire(request.body, frozen_bytes, expected_sha)
            legacy_bytes = frozen_bytes if frozen_bytes is not None else json.dumps(request.body).encode("utf-8")
            receipt.update(
                endpoint=request.endpoint,
                body_sha256=expected_sha or hashlib.sha256(legacy_bytes).hexdigest(),
                wire_bytes=len(legacy_bytes),
                frozen_wire_used=False,
                matches_planned_body=True,
                attempts=1,
                status="dispatched",
                transport_hook="legacy_post_stub",
            )
            payload = _post_model_json(request.endpoint, api_key, request.body, request.timeout_seconds)
            receipt["status"] = "confirmed"
    except BaseException:
        if receipt:
            if receipt.get("status") == "dispatched":
                receipt["status"] = "failed"
            owner.last_wire_dispatch = dict(receipt)
        raise
    if receipt:
        owner.last_wire_dispatch = dict(receipt)
    return payload


def canonical_planning_prompt(planning_context: dict[str, Any] | None = None, task: str | None = None) -> str:
    context = planning_context if isinstance(planning_context, dict) else {}
    contract = {
        "task_mode": context.get("task_mode"),
        "safe_agent": context.get("safe_agent", {"status": "not_requested", "safety_boundary": "method_only"}),
        "tools": MODEL_TOOL_CONTRACTS,
        "output_schema": MODEL_PLAN_SCHEMA,
    }
    if "verifier_targets" in context:
        contract["verifier_targets"] = context["verifier_targets"]
    user_task = task if isinstance(task, str) else ""
    lowered = user_task.lower()
    forbid_execution_plan = (
        "do not include execution_plan" in lowered
        or "do not return patches, execution_plan" in lowered
        or "do not return assets or execution_plan" in lowered
    )
    forbid_unittest = "do not import unittest" in lowered
    tool_sentence = "" if forbid_execution_plan else "Use execution_plan.steps for tool calls. "
    unittest_sentence = "" if forbid_unittest else "Tests must use the standard-library unittest module, not pytest. "
    return (
        "Return only one JSON object matching output_schema. Do not emit tool calling markup or special tokens. "
        + tool_sentence
        + "Read-only tools may be planned automatically. Tools with approval=true must only be planned; "
        "the OneCode host decides approval and execution. Safe-Agent context provides method guidance only. "
        "If no valid workspace action can be planned, return no_action with a concrete reason. "
        "To modify existing files in the workspace, prefer patches (with path, search_block, and replace_block) rather than rewriting large files into assets. "
        "Every asset content must be the complete non-empty file. "
        + unittest_sentence
        + "Do not include commentary or markdown fences. Contract: "
        + json.dumps(contract, ensure_ascii=False, sort_keys=True)
    )

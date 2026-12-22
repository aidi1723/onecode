"""Model provider types, configuration, usage accounting, and plan schemas."""
from __future__ import annotations

import contextvars
import hashlib
import json
import os

from dataclasses import (
    dataclass,
    field,
)
from onecode.kernel.model_config import DEFAULT_ONECODE_MODEL
from typing import Any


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

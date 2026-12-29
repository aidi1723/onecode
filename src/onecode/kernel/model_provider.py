"""Model provider adapters and HTTP transport."""
from __future__ import annotations

import hashlib
import http.client
import inspect
import json
import os
import threading
import time  # noqa: F401
import urllib.request

from contextlib import contextmanager
from onecode.kernel.http_safety import safe_opener
from onecode.kernel.model_config import (
    MAX_RESPONSE_BYTES,
    read_bounded_response,
)
from onecode.kernel.model_output_policy import output_control_fields
from onecode.kernel.model_plan_parser import (
    _message_text,
    canonical_planning_prompt,
    extract_response_text,
    json_object_from_model_text,
    normalize_model_plan_payload,
    parse_response_plan,
    validate_model_plan,
)
from onecode.kernel.model_types import (
    DEFAULT_OPENAI_CHAT_COMPLETIONS_URL,
    DEFAULT_OPENAI_RESPONSES_URL,
    MODEL_PLAN_SCHEMA,
    MissingModelApiKey,
    ModelOutputIncomplete,
    ModelOutputMissingContent,
    ModelOutputTruncated,
    ModelPlan,
    ModelProviderError,
    ModelProviderTimeout,
    ModelRequestAdmissionError,
    ModelResourceBudgetExceeded,
    PreparedModelRequest,
    _prepare_transport_body,
    _validate_frozen_wire,
    build_provider_config,
    note_model_usage,
    resumable_model_status,
)
from typing import Any

from onecode.kernel.model_types import (  # noqa: F401
    DEFAULT_DOMESTIC_PROVIDER_CONFIGS,
    DEFAULT_MODEL,
    MODEL_TOOL_CONTRACTS,
    ModelExecutionStep,
    ModelOutputError,
    ModelPlanAsset,
    ModelPlanPatch,
    ModelToolCall,
    PROVIDER_ALIASES,
    PROVIDER_FALLBACK_ENV_KEYS,
    ProviderConfig,
    SUPPORTED_MODEL_TOOLS,
    _MODEL_USAGE,
    _RESOLVED_API_KEYS,
    _TransportPreparedBody,
    _usage_int,
    api_key_from_env,
    begin_model_usage,
    canonical_provider_kind,
    empty_model_usage,
    finish_model_usage,
    infer_provider_kind,
    normalize_chat_endpoint,
    purge_sensitive_environ_keys,
    usage_counts,
)
from onecode.kernel.model_plan_parser import (  # noqa: F401
    _imported_test_framework,
    _reject_unusable_python_assets,
    validate_execution_plan,
    validate_no_action,
    validate_tool_call,
    workspace_python_modules,
)


_SAFE_OPENER = safe_opener()

_FIXED_TEMPERATURE_MODEL_PREFIXES = ("o1", "o3", "o4", "gpt-5", "gpt-6", "deepseek-reasoner")


def _resolved_provider_temperature(model: str, temperature: float | None) -> float | None:
    if temperature is None or isinstance(temperature, bool):
        return None
    if os.environ.get("ONECODE_SEND_TEMPERATURE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    lowered = (model or "").strip().lower()
    if lowered.startswith(_FIXED_TEMPERATURE_MODEL_PREFIXES):
        return None
    return round(float(temperature), 4)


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
    supports_opt_in_temperature = True
    def __init__(self, api_key: str, *, endpoint: str = DEFAULT_OPENAI_RESPONSES_URL) -> None:
        if api_key.strip() == "":
            raise MissingModelApiKey("OPENAI_API_KEY is required for model-backed runs")
        self.api_key = api_key
        self.endpoint = endpoint
        self.last_transmitted_temperature: float | None = None
        self.last_wire_dispatch: dict[str, Any] | None = None
        self.output_recovery_active = False
        self.turn_wire_max_attempts: int | None = None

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
        temperature: float | None = None,
    ) -> PreparedModelRequest:
        resolved_model = model or os.environ.get("ONECODE_MODEL", "deepseek-chat")
        body: dict[str, Any] = {
            "model": resolved_model,
            "stream": False,
            "input": [_responses_input_message("user", prompt)],
        }
        body.update(_responses_prompt_cache())
        body.update(output_control_fields(self.endpoint, resolved_model, responses=True, recovering=self.output_recovery_active))
        resolved_temp = _resolved_provider_temperature(resolved_model, temperature)
        if resolved_temp is not None:
            body["temperature"] = resolved_temp
        return PreparedModelRequest(prompt, self.endpoint, _prepare_transport_body(self.endpoint, body), http_timeout_seconds)

    def complete_prepared(self, request: PreparedModelRequest) -> str:
        payload = _invoke_post_model_json(self, request, self.api_key)
        note_model_usage(payload)
        return _read_provider_output(self, extract_response_text, payload)

    def complete(
        self,
        prompt: str,
        *,
        model: str | None = None,
        http_timeout_seconds: float = 60.0,
        temperature: float | None = None,
    ) -> str:
        return self.complete_prepared(self.prepare_complete_request(
            prompt, model=model, http_timeout_seconds=http_timeout_seconds, temperature=temperature))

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
    supports_opt_in_temperature = True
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
        self.turn_wire_max_attempts: int | None = None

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
        temperature: float | None = None,
    ) -> PreparedModelRequest:
        resolved_model = model or os.environ.get("ONECODE_MODEL", "deepseek-chat")
        body: dict[str, Any] = {
            "model": resolved_model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        body.update(_chat_thinking_fields())
        body.update(output_control_fields(self.endpoint, resolved_model, recovering=self.output_recovery_active))
        resolved_temp = _resolved_provider_temperature(resolved_model, temperature)
        if resolved_temp is not None:
            body["temperature"] = resolved_temp
        return PreparedModelRequest(prompt, self.endpoint, _prepare_transport_body(self.endpoint, body), http_timeout_seconds)

    def complete_prepared(self, request: PreparedModelRequest) -> str:
        payload = _invoke_post_model_json(self, request, self.api_key)
        note_model_usage(payload)
        return _read_provider_output(self, _chat_message_text, payload)

    def complete(
        self,
        prompt: str,
        *,
        model: str | None = None,
        http_timeout_seconds: float = 60.0,
        temperature: float | None = None,
    ) -> str:
        return self.complete_prepared(self.prepare_complete_request(
            prompt, model=model, http_timeout_seconds=http_timeout_seconds, temperature=temperature))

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

def _fallback_channels(primary_endpoint: str) -> list[tuple[str, str, str | None]]:
    channels: list[tuple[str, str, str | None]] = []
    seen: set[tuple[str, str | None]] = set()
    def _append_entry(ep: str, key: str, model: str | None) -> None:
        if not ep or not key or ep == primary_endpoint or (ep, model) in seen:
            return
        seen.add((ep, model))
        channels.append((ep, key, model))
    legacy = _fallback_channel_config()
    if legacy is not None:
        _append_entry(legacy[0], legacy[1], legacy[2])
    raw = os.environ.get("ONECODE_FALLBACK_ENDPOINTS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                _append_entry(
                    str(item.get("endpoint") or "").strip(),
                    str(item.get("api_key") or "").strip(),
                    str(item.get("model") or "").strip() or None,
                )
    try:
        from onecode.kernel.model_config import read_model_config

        stored_cfg = read_model_config(include_secret=True)
        raw_stored = stored_cfg.get("fallback_endpoints")
        if isinstance(raw_stored, list):
            for item in raw_stored:
                if not isinstance(item, dict):
                    continue
                _append_entry(
                    str(item.get("endpoint") or "").strip(),
                    str(item.get("api_key") or "").strip(),
                    str(item.get("model") or "").strip() or None,
                )
    except (OSError, ValueError):
        pass
    return channels

def _raise_stream_error_payload(err_obj: Any) -> None:
    if isinstance(err_obj, dict):
        raw_code = err_obj.get("code") if isinstance(err_obj.get("code"), int) else err_obj.get("status")
        status_code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
        msg = str(err_obj.get("message") or err_obj.get("error") or err_obj)
    else:
        status_code = None
        msg = str(err_obj)
    if status_code is not None and _is_timeout_http_error(status_code, msg):
        raise ModelProviderTimeout(
            f"model stream error: {msg[:200]}",
            status_code=status_code,
            retryable=True,
        )
    retryable = resumable_model_status(status_code) if status_code is not None else True
    raise ModelProviderError(
        f"model stream error: {msg[:200]}",
        status_code=status_code,
        retryable=retryable,
    )

def _read_streaming_chat_response(response: Any, *, max_bytes: int = MAX_RESPONSE_BYTES,
                                  deadline: float | None = None) -> dict[str, Any]:
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    finish_reason: str | None = None
    received_bytes = 0
    resp_id: str | None = None
    usage_dict: dict[str, Any] | None = None
    corrupt_chunks = 0
    for raw_line in _bounded_stream_lines(response, max_bytes=max_bytes, deadline=deadline):
        if deadline is not None and time.monotonic() >= deadline:
            raise ModelProviderTimeout("model stream exceeded total deadline")
        received_bytes += len(raw_line)
        if received_bytes > max_bytes:
            raise ModelResourceBudgetExceeded("model stream exceeded maximum response bytes")
        try:
            line = raw_line.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise ModelProviderError("model stream contained invalid UTF-8 bytes", retryable=True) from exc
        if not line or not line.startswith("data:"):
            continue
        data_str = line[5:].lstrip(" ")
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            corrupt_chunks += 1
            continue
        if not isinstance(chunk, dict):
            corrupt_chunks += 1
            continue
        if chunk.get("error"):
            _raise_stream_error_payload(chunk["error"])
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
    if corrupt_chunks > 0:
        raise ModelProviderError(
            f"model stream contained {corrupt_chunks} corrupted JSON chunk(s)",
            retryable=True,
        )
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
        payload = (_read_streaming_chat_response(response, deadline=deadline) if 'text/event-stream' in content_type.lower()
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

def _handle_model_provider_error(
    exc: ModelProviderError,
    budget: Any,
    attempt: int,
    max_attempts: int,
    wire_receipt: dict[str, Any] | None,
) -> bool:
    budget_state, blocked = _failed_model_request_state(budget)
    if exc.retryable is True and not blocked:
        should_retry, budget_state, blocked = _retry_backoff_or_block(
            budget, attempt, max_attempts, budget_state, blocked,
        )
        if should_retry:
            return True
    if budget_state is not None:
        exc.budget_state = budget_state
    if blocked:
        exc.retryable = False
    if wire_receipt is not None:
        wire_receipt["status"] = "failed"
    return False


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
        except UnicodeDecodeError as exc:
            budget_state, blocked = _failed_model_request_state(budget)
            should_retry, budget_state, blocked = _retry_backoff_or_block(budget, attempt, max_attempts, budget_state, blocked)
            if should_retry:
                continue
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            raise ModelProviderError("model response contained invalid UTF-8 bytes",
                                     retryable=not blocked, budget_state=budget_state) from exc
        except ValueError as exc:
            budget_state, _ = _failed_model_request_state(budget)
            if wire_receipt is not None:
                wire_receipt["status"] = "failed"
            raise ModelProviderError("model response exceeds maximum size", retryable=False,
                                     budget_state=budget_state) from exc
        except ModelProviderError as exc:
            if _handle_model_provider_error(exc, budget, attempt, max_attempts, wire_receipt):
                continue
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
    max_attempts: int | None = None,
) -> dict[str, Any]:
    from onecode.kernel.model_budget import begin_model_turn, model_budget_scope

    with model_budget_scope(), begin_model_turn():
        fallbacks = [] if frozen_wire_bytes is not None else _fallback_channels(endpoint)
        extra_kwargs: dict[str, Any] = {}
        if frozen_wire_bytes is not None:
            extra_kwargs["frozen_wire_bytes"] = frozen_wire_bytes
        if expected_body_sha256 is not None:
            extra_kwargs["expected_body_sha256"] = expected_body_sha256
        if wire_receipt is not None:
            extra_kwargs["wire_receipt"] = wire_receipt
        primary_attempts = (
            max_attempts
            if isinstance(max_attempts, int) and max_attempts >= 1
            else (2 if fallbacks else 3)
        )
        try:
            return _post_model_json_direct(
                endpoint,
                api_key,
                body,
                timeout_seconds,
                max_attempts=primary_attempts,
                **extra_kwargs,
            )
        except ModelProviderError as exc:
            if exc.retryable is False or not fallbacks:
                raise
            last_error: ModelProviderError = exc
            fb_kwargs: dict[str, Any] = {"wire_receipt": wire_receipt} if wire_receipt is not None else {}
            for fb_endpoint, fb_key, fb_model in fallbacks:
                fallback_body = dict(body)
                if fb_model and "model" in fallback_body:
                    fallback_body["model"] = fb_model
                try:
                    return _post_model_json_direct(
                        fb_endpoint,
                        fb_key,
                        fallback_body,
                        timeout_seconds,
                        max_attempts=1,
                        **fb_kwargs,
                    )
                except ModelProviderError as fb_exc:
                    last_error = fb_exc
                    if fb_exc.retryable is False:
                        raise
            raise last_error

def _post_model_json_signature() -> inspect.Signature:
    target: Any = _post_model_json
    side_effect = getattr(target, "side_effect", None)
    if callable(side_effect):
        target = side_effect
    return inspect.signature(target)

def _post_model_json_accepts_frozen() -> bool:
    signature = _post_model_json_signature()
    return (
        "frozen_wire_bytes" in signature.parameters
        or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values())
    )

def _post_model_json_accepts_max_attempts() -> bool:
    signature = _post_model_json_signature()
    return (
        "max_attempts" in signature.parameters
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
            call_kwargs: dict[str, Any] = {
                "frozen_wire_bytes": frozen_bytes,
                "expected_body_sha256": expected_sha,
                "wire_receipt": receipt,
            }
            turn_cap = getattr(owner, "turn_wire_max_attempts", None)
            if isinstance(turn_cap, int) and turn_cap >= 1 and _post_model_json_accepts_max_attempts():
                call_kwargs["max_attempts"] = turn_cap
            payload = _post_model_json(
                request.endpoint,
                api_key,
                request.body,
                request.timeout_seconds,
                **call_kwargs,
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

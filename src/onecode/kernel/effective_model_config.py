from __future__ import annotations

from dataclasses import dataclass
import json
import os
from typing import Mapping, Any

from onecode.kernel.model_config import DEFAULT_MODEL_PROVIDER, mask_api_key
from onecode.kernel.model_provider import api_key_from_env, build_provider_config


DEFAULT_MODEL_TIMEOUT_SECONDS = 60.0
MAX_MODEL_TIMEOUT_SECONDS = 600.0


@dataclass(frozen=True)
class FallbackEndpointConfig:
    provider: str
    endpoint: str
    model: str | None
    api_key: str
    source: str

    def public(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "endpoint": self.endpoint,
            "model": self.model,
            "api_key_configured": bool(self.api_key),
            "api_key_preview": mask_api_key(self.api_key),
            "source": self.source,
        }


@dataclass(frozen=True)
class EffectiveModelConfig:
    provider: str
    endpoint: str
    model: str
    api_key: str | None
    public: dict[str, object]
    fallback_endpoints: tuple[FallbackEndpointConfig, ...] = ()


def model_timeout_seconds_from_env() -> float:
    raw = os.getenv("ONECODE_MODEL_TIMEOUT_SECONDS", str(DEFAULT_MODEL_TIMEOUT_SECONDS))
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("ONECODE_MODEL_TIMEOUT_SECONDS must be a number") from None
    if not 0 < value <= MAX_MODEL_TIMEOUT_SECONDS:
        raise ValueError("ONECODE_MODEL_TIMEOUT_SECONDS must be greater than zero and at most 600")
    return value


def canonical_model_environment(environment: Mapping[str, str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for canonical, aliases in (
        ("ONECODE_MODEL_PROVIDER", ("ONECODE_PROVIDER",)),
        ("ONECODE_MODEL_ENDPOINT", ("ONECODE_ENDPOINT", "OPENAI_BASE_URL")),
        ("ONECODE_MODEL", ("OPENAI_MODEL",)),
    ):
        for name in (canonical, *aliases):
            value = environment.get(name, "").strip()
            if value:
                result[canonical] = value
                break
    return result


def resolve_fallback_endpoints(
    environment: Mapping[str, str],
    stored_config: Mapping[str, Any],
    *,
    primary_endpoint: str = "",
    default_provider: str = DEFAULT_MODEL_PROVIDER,
    default_model: str | None = None,
) -> tuple[FallbackEndpointConfig, ...]:
    candidates: list[tuple[dict[str, Any], str]] = []
    raw_env_list = environment.get("ONECODE_FALLBACK_ENDPOINTS", "").strip()
    if raw_env_list:
        try:
            parsed = json.loads(raw_env_list)
        except json.JSONDecodeError as exc:
            raise ValueError("ONECODE_FALLBACK_ENDPOINTS must be valid JSON array") from exc
        if not isinstance(parsed, list):
            raise ValueError("ONECODE_FALLBACK_ENDPOINTS must be a JSON array")
        for item in parsed:
            if not isinstance(item, dict):
                raise ValueError("each ONECODE_FALLBACK_ENDPOINTS entry must be an object")
            candidates.append((item, "environment"))
    legacy_endpoint = environment.get("ONECODE_FALLBACK_ENDPOINT", "").strip()
    legacy_key = environment.get("ONECODE_FALLBACK_API_KEY", "").strip()
    if legacy_endpoint and legacy_key:
        candidates.append((
            {
                "endpoint": legacy_endpoint,
                "api_key": legacy_key,
                "model": environment.get("ONECODE_FALLBACK_MODEL", "").strip() or None,
                "provider": environment.get("ONECODE_FALLBACK_PROVIDER", "").strip() or default_provider,
            },
            "environment",
        ))
    raw_stored = stored_config.get("fallback_endpoints")
    if isinstance(raw_stored, list):
        for item in raw_stored:
            if isinstance(item, dict):
                candidates.append((item, "stored"))

    primary_norm = ""
    if primary_endpoint.strip():
        primary_norm = build_provider_config(default_provider, primary_endpoint, default_model).endpoint
    seen: set[tuple[str, str | None]] = set()
    resolved: list[FallbackEndpointConfig] = []
    for entry, source in candidates:
        raw_ep = entry.get("endpoint")
        raw_key = entry.get("api_key")
        if not isinstance(raw_ep, str) or not raw_ep.strip():
            continue
        if not isinstance(raw_key, str) or not raw_key.strip():
            continue
        raw_provider = entry.get("provider")
        fb_provider = (
            raw_provider.strip()
            if isinstance(raw_provider, str) and raw_provider.strip()
            else default_provider
        )
        raw_model = entry.get("model")
        fb_model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
        fb_cfg = build_provider_config(fb_provider, raw_ep.strip(), fb_model or default_model)
        eff_model = fb_model or default_model
        if primary_norm and fb_cfg.endpoint == primary_norm and (eff_model == default_model):
            continue
        dedup_key = (fb_cfg.endpoint, fb_cfg.model)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        resolved.append(
            FallbackEndpointConfig(
                provider=fb_cfg.provider_kind,
                endpoint=fb_cfg.endpoint,
                model=fb_cfg.model,
                api_key=raw_key.strip(),
                source=source,
            )
        )
    return tuple(resolved)


def resolve_effective_model_config(
    environment: Mapping[str, str],
    stored_config: Mapping[str, Any],
    *,
    provider: str | None = None,
    endpoint: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> EffectiveModelConfig:
    canonical = canonical_model_environment(environment)
    if stored_config.get("configured") is False and not stored_config.get("endpoint"):
        stored_config = {}
    selected_provider, provider_source = _value_with_source(
        provider, canonical.get("ONECODE_MODEL_PROVIDER"), stored_config.get("provider"), DEFAULT_MODEL_PROVIDER,
    )
    selected_endpoint, endpoint_source = _value_with_source(
        endpoint, canonical.get("ONECODE_MODEL_ENDPOINT"), stored_config.get("endpoint"), None,
    )
    selected_model, model_source = _value_with_source(
        model, canonical.get("ONECODE_MODEL"), stored_config.get("model"), None,
    )
    config = build_provider_config(selected_provider, selected_endpoint, selected_model)
    stored_api_key = stored_config.get("api_key")
    stored_profile_active = (
        provider_source == "stored"
        and endpoint_source == "stored"
        and isinstance(stored_api_key, str)
        and bool(stored_api_key.strip())
    )
    environment_key = (
        None
        if stored_profile_active
        else api_key_from_env(
            dict(environment), provider_kind=config.provider_kind, endpoint=config.endpoint, model=config.model,
        )
    )
    selected_key, api_key_source = _value_with_source(
        api_key, environment_key, stored_api_key, None,
    )
    fallbacks = resolve_fallback_endpoints(
        environment,
        stored_config,
        primary_endpoint=config.endpoint,
        default_provider=selected_provider,
        default_model=config.model,
    )
    return EffectiveModelConfig(
        provider=selected_provider,
        endpoint=config.endpoint,
        model=config.model,
        api_key=selected_key,
        fallback_endpoints=fallbacks,
        public={
            "provider": selected_provider,
            "provider_source": provider_source,
            "endpoint": config.endpoint,
            "endpoint_source": endpoint_source,
            "model": config.model,
            "model_source": model_source,
            "api_key_configured": selected_key is not None,
            "api_key_source": api_key_source,
            "fallback_endpoints": [item.public() for item in fallbacks],
            "fallback_endpoints_count": len(fallbacks),
        },
    )


def _value_with_source(
    explicit_value: Any,
    environment_value: Any,
    stored_value: Any,
    default_value: Any,
) -> tuple[Any, str]:
    if isinstance(explicit_value, str) and explicit_value.strip():
        return explicit_value.strip(), "explicit"
    if isinstance(environment_value, str) and environment_value.strip():
        return environment_value.strip(), "environment"
    if isinstance(stored_value, str) and stored_value.strip():
        return stored_value.strip(), "stored"
    return default_value, "default"

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Mapping, Any

from onecode.kernel.model_config import DEFAULT_MODEL_PROVIDER
from onecode.kernel.model_provider import api_key_from_env, build_provider_config


DEFAULT_MODEL_TIMEOUT_SECONDS = 60.0
MAX_MODEL_TIMEOUT_SECONDS = 600.0


@dataclass(frozen=True)
class EffectiveModelConfig:
    provider: str
    endpoint: str
    model: str
    api_key: str | None
    public: dict[str, object]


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
        and model_source != "environment"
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
    return EffectiveModelConfig(
        provider=selected_provider,
        endpoint=config.endpoint,
        model=config.model,
        api_key=selected_key,
        public={
            "provider": selected_provider,
            "provider_source": provider_source,
            "endpoint": config.endpoint,
            "endpoint_source": endpoint_source,
            "model": config.model,
            "model_source": model_source,
            "api_key_configured": selected_key is not None,
            "api_key_source": api_key_source,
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

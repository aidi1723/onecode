"""Explicit provider output controls without guessing arbitrary gateway dialects."""
import os
from urllib.parse import urlparse
from typing import Any


def output_control_fields(endpoint: str, model: str, *, responses: bool = False,
                          recovering: bool = False) -> dict[str, Any]:
    from onecode.kernel.model_budget import current_model_budget

    raw_cap = os.environ.get("ONECODE_MODEL_MAX_TOKENS", "").strip()
    cap = int(raw_cap) if raw_cap else None
    budget = current_model_budget()
    if cap is None and budget is not None and (budget.max_total_tokens is not None or budget.max_cost_usd is not None):
        cap = 4096  # A financial/token reservation requires an explicit provider output cap.
    if cap is not None and cap <= 0:
        raise ValueError("ONECODE_MODEL_MAX_TOKENS must be positive")
    dialect = os.environ.get("ONECODE_CHAT_OUTPUT_DIALECT", "auto").strip().lower()
    if dialect not in {"auto", "legacy", "openai", "deepseek"}:
        raise ValueError("ONECODE_CHAT_OUTPUT_DIALECT must be auto, legacy, openai or deepseek")
    host = (urlparse(endpoint).hostname or "").lower()
    if dialect == "auto":
        dialect = "openai" if host == "api.openai.com" else (
            "deepseek" if host == "api.deepseek.com" else "legacy")
    fields: dict[str, Any] = {}
    modern_model = model.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6"))
    cap_name = "max_output_tokens" if responses else (
        "max_completion_tokens" if dialect == "openai" and modern_model else "max_tokens")
    if cap is not None:
        fields[cap_name] = cap
    effort = os.environ.get("ONECODE_REASONING_EFFORT", "").strip().lower()
    if effort and effort not in {"none", "minimal", "low", "medium", "high", "xhigh"}:
        raise ValueError("ONECODE_REASONING_EFFORT is invalid")
    if responses or (dialect == "openai" and modern_model):
        if recovering:
            effort = "low" if effort not in {"none", "minimal", "low"} else effort
        if effort:
            fields["reasoning" if responses else "reasoning_effort"] = {"effort": effort} if responses else effort
    elif dialect == "deepseek" and recovering:
        fields["thinking"] = {"type": "disabled"}
    return fields

"""Versioned neutral state fields for public results and durable run records."""
from typing import Any

from onecode.kernel.skill_state_record import public_skill_record


def _state_fields(record: dict[str, Any]) -> dict[str, Any]:
    return record.copy()


def _convert(record: dict[str, Any]) -> dict[str, Any]:
    converted = _state_fields(record)
    selection = record.get("skill_selection")
    if isinstance(selection, dict):
        converted["skill_selection"] = public_skill_record(selection)
    for key in ("assets", "initial_assets", "resume_audit_events"):
        entries = record.get(key)
        if isinstance(entries, list):
            converted[key] = [
                _state_fields(entry) if isinstance(entry, dict) else entry
                for entry in entries
            ]
    repairs = record.get("repair_results")
    if isinstance(repairs, list):
        converted["repair_results"] = [
            _convert(entry) if isinstance(entry, dict) else entry
            for entry in repairs
        ]
    evidence = record.get("terminal_evidence")
    if isinstance(evidence, dict):
        converted["terminal_evidence"] = _state_fields(evidence)
    converted["state_schema_version"] = 2
    return converted


def public_state_record(record: dict[str, Any]) -> dict[str, Any]:
    if record.get("state_schema_version") == 2:
        return record
    return _convert(record)

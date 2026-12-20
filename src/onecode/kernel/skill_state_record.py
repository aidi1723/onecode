"""Validate and sign neutral skill selection records."""
import json
import re
from typing import Any

from onecode.kernel.evidence_io import canonical_json_line, sha256_text


_STATE_FIELDS = (
    "status_code",
    "transition_action",
    "transition_reason",
)
SKILL_SELECTION_ALLOWED_KEYS = {
    "status",
    "selection_reason",
    "selected_skills",
    "selected_count",
    "skill_context_summary",
    *_STATE_FIELDS,
    "dispatch_decision",
    "selection_sha256",
}
SKILL_SELECTION_SKILL_ALLOWED_KEYS = {
    "name",
    "mode",
    "risk",
    "matched_capabilities",
    "content_sha256",
}
SKILL_SELECTION_SUMMARY_ALLOWED_KEYS = {
    "skill_count",
    "invalid_count",
    "method_only_count",
    "reference_only_count",
    "domain_class",
    "load_balance_state",
}
SKILL_SELECTION_ALLOWED_STATUSES = {"ok", "warning", "missing", "blocked"}
SKILL_SELECTION_ALLOWED_REASONS = {"capability_match", "no_matching_capability", "skill_context_unavailable"}
SKILL_SELECTION_ALLOWED_MODES = {"method_only", "reference_only"}
SKILL_SELECTION_ALLOWED_RISKS = {"low", "medium", "high"}
SKILL_SELECTION_MAX_TOTAL_BYTES = 4096
SKILL_SELECTION_MAX_SELECTED_SKILLS = 8
SKILL_SELECTION_MAX_MATCHED_CAPABILITIES = 32
SKILL_SELECTION_SAFE_TEXT = re.compile(r"^[A-Za-z0-9._:-]+$")
SKILL_SELECTION_HEX = re.compile(r"^[a-f0-9]{64}$")


def _check_size(record: dict[str, Any]) -> None:
    if len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > SKILL_SELECTION_MAX_TOTAL_BYTES:
        raise ValueError("skill_selection_too_large")


def _signed_fields(record: dict[str, Any]) -> dict[str, Any]:
    if "state_schema_version" not in record:
        return record
    version = record["state_schema_version"]
    if type(version) is not int or version != 2:
        raise ValueError("skill_selection_invalid_field:state_schema_version")
    _check_size(record)
    fields = record.copy()
    del fields["state_schema_version"]
    return fields


def skill_selection_sha256(skill_selection: dict[str, Any]) -> str:
    payload = {key: value for key, value in _signed_fields(skill_selection).items() if key != "selection_sha256"}
    return sha256_text(canonical_json_line(payload))


def public_skill_record(record: dict[str, Any]) -> dict[str, Any]:
    fields = validate_skill_record(record)
    fields["state_schema_version"] = 2
    _check_size(fields)
    return fields


def validate_skill_selection(skill_selection: dict[str, Any] | None) -> dict[str, Any] | None:
    return None if skill_selection is None else validate_skill_record(skill_selection)


def validate_skill_record(skill_selection: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(skill_selection, dict):
        raise ValueError("skill_selection_must_be_object")
    skill_selection = _signed_fields(skill_selection)
    forbidden = sorted(set(skill_selection) - SKILL_SELECTION_ALLOWED_KEYS)
    if forbidden:
        raise ValueError(f"skill_selection_forbidden_field:{forbidden[0]}")
    _check_size(skill_selection)

    selected_skills = skill_selection.get("selected_skills")
    if not isinstance(selected_skills, list):
        raise ValueError("skill_selection_invalid_field:selected_skills")
    if len(selected_skills) > SKILL_SELECTION_MAX_SELECTED_SKILLS:
        raise ValueError("skill_selection_too_many_selected_skills")
    selected_count = skill_selection.get("selected_count")
    if isinstance(selected_count, bool) or not isinstance(selected_count, int) or selected_count != len(selected_skills):
        raise ValueError("skill_selection_count_mismatch")

    for field in ("status", "selection_reason", "selection_sha256"):
        value = skill_selection.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"skill_selection_invalid_field:{field}")
    if skill_selection["status"] not in SKILL_SELECTION_ALLOWED_STATUSES:
        raise ValueError("skill_selection_invalid_field:status")
    if skill_selection["selection_reason"] not in SKILL_SELECTION_ALLOWED_REASONS:
        raise ValueError("skill_selection_invalid_field:selection_reason")
    if SKILL_SELECTION_HEX.fullmatch(skill_selection["selection_sha256"]) is None:
        raise ValueError("skill_selection_invalid_field:selection_sha256")
    status_code = skill_selection.get("status_code")
    if status_code is not None and (isinstance(status_code, bool) or not isinstance(status_code, int) or not 0 <= status_code <= 63):
        raise ValueError("skill_selection_invalid_field:status_code")
    for field in ("transition_action", "transition_reason", "dispatch_decision"):
        value = skill_selection.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip() or SKILL_SELECTION_SAFE_TEXT.fullmatch(value) is None):
            raise ValueError(f"skill_selection_invalid_field:{field}")
    summary = skill_selection.get("skill_context_summary")
    if summary is not None:
        if not isinstance(summary, dict):
            raise ValueError("skill_selection_invalid_field:skill_context_summary")
        forbidden_summary_fields = sorted(set(summary) - SKILL_SELECTION_SUMMARY_ALLOWED_KEYS)
        if forbidden_summary_fields:
            raise ValueError(f"skill_selection_summary_forbidden_field:{forbidden_summary_fields[0]}")
        for field in ("skill_count", "invalid_count", "method_only_count", "reference_only_count"):
            value = summary.get(field)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise ValueError(f"skill_selection_invalid_summary_field:{field}")
        for field in ("domain_class", "load_balance_state"):
            value = summary.get(field)
            if value is not None and (not isinstance(value, str) or SKILL_SELECTION_SAFE_TEXT.fullmatch(value) is None):
                raise ValueError(f"skill_selection_invalid_summary_field:{field}")

    validated_skills = []
    for item in selected_skills:
        if not isinstance(item, dict):
            raise ValueError("skill_selection_invalid_selected_skill")
        forbidden_skill_fields = sorted(set(item) - SKILL_SELECTION_SKILL_ALLOWED_KEYS)
        if forbidden_skill_fields:
            raise ValueError(f"skill_selection_forbidden_field:{forbidden_skill_fields[0]}")
        for field in ("name", "mode", "risk", "content_sha256"):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"skill_selection_invalid_selected_field:{field}")
        if item["mode"] not in SKILL_SELECTION_ALLOWED_MODES:
            raise ValueError("skill_selection_invalid_selected_field:mode")
        if item["risk"] not in SKILL_SELECTION_ALLOWED_RISKS:
            raise ValueError("skill_selection_invalid_selected_field:risk")
        if SKILL_SELECTION_SAFE_TEXT.fullmatch(item["name"]) is None:
            raise ValueError("skill_selection_invalid_selected_field:name")
        if SKILL_SELECTION_HEX.fullmatch(item["content_sha256"]) is None:
            raise ValueError("skill_selection_invalid_selected_field:content_sha256")
        matched_capabilities = item.get("matched_capabilities")
        if not isinstance(matched_capabilities, list):
            raise ValueError("skill_selection_invalid_selected_field:matched_capabilities")
        if len(matched_capabilities) > SKILL_SELECTION_MAX_MATCHED_CAPABILITIES:
            raise ValueError("skill_selection_too_many_matched_capabilities")
        if not all(isinstance(capability, str) and SKILL_SELECTION_SAFE_TEXT.fullmatch(capability) for capability in matched_capabilities):
            raise ValueError("skill_selection_invalid_selected_field:matched_capabilities")
        validated_skills.append(dict(item))

    validated = dict(skill_selection)
    validated["selected_skills"] = validated_skills
    if skill_selection_sha256(validated) != validated["selection_sha256"]:
        raise ValueError("skill_selection_hash_mismatch")
    return validated

"""Workload sizing, bounded progress extensions, and phase alignment."""
from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import re
from typing import Any

from onecode.kernel.governance_types import WorkloadEnvelope
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.runtime_telemetry import compute_workspace_envelope
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.terminal_observations import (
    _IGNORED_SCAN_DIRS,
    _extract_phase1_inspected_files,
    _extract_step_fields,
    is_governance_enabled,
    iter_workspace_impl_files,
)


def phase_alignment(investigation: list[Any], implementation: list[Any]) -> dict[str, Any]:
    inspected = _extract_phase1_inspected_files(investigation)
    patched: set[str] = set()
    for fields in map(_extract_step_fields, implementation):
        if fields["action_type"] not in {"patch", "write_file"} or fields["status"] != "ok":
            continue
        paths = fields.get("action_paths") or ((fields["path"],) if fields["path"] else ())
        for rel in paths:
            cleaned = strip_relative_prefix(str(rel))
            if cleaned:
                patched.add(cleaned)
    score = 0.0
    relation = "peer_support"
    if patched and inspected:
        score = round(len(inspected & patched) / len(patched), 4)
        if score >= 0.6:
            relation = "aligned"
        elif score == 0.0:
            relation = "off_target_drift"
    elif patched:
        score = 0.5
    return {
        "alignment_score": score,
        "relation": relation,
        "phase1_inspected_files": sorted(inspected),
        "phase2_patched_files": sorted(patched),
    }


def _count_file_lines_bounded(path: Path, remaining_budget: int) -> int:
    if remaining_budget <= 0:
        return 0
    try:
        raw = path.read_bytes()
    except OSError:
        return 0
    if not raw or b"\x00" in raw[:1024]:
        return 0
    return min(raw.count(b"\n") + int(not raw.endswith(b"\n")), remaining_budget)


_TEST_CONTRACT_DEF_RE = re.compile(
    r"^\s*(?:async\s+)?def\s+test_|^\s*func\s+Test|^\s*(?:it|test)\s*\(", re.MULTILINE,
)


def count_test_contracts(workspace: Path, *, file_limit: int = 64) -> int:
    total = 0
    seen = 0
    for candidate in workspace.rglob("*"):
        if not candidate.is_file():
            continue
        relative = candidate.relative_to(workspace)
        if _IGNORED_SCAN_DIRS.intersection(relative.parts) or not is_any_test_path(relative.as_posix(), workspace=workspace):
            continue
        seen += 1
        try:
            with candidate.open(encoding="utf-8", errors="replace") as stream:
                total += len(_TEST_CONTRACT_DEF_RE.findall(stream.read(32_000)))
        except OSError:
            continue
        if seen >= file_limit:
            break
    return total


def estimate_scope(file_count: int, contracts: int = 1, issues: int = 1) -> tuple[int, int, int]:
    files = max(1, int(file_count))
    scope = min(files, max(int(contracts), int(issues), 1))
    minimum = max(8, 3 * scope + 2 * (files - scope) + 3)
    tier = 2 + sum(minimum > threshold for threshold in (8, 12, 16, 20))
    return scope, minimum, tier


def workload_envelope(workspace: Path) -> WorkloadEnvelope:
    files = iter_workspace_impl_files(workspace, limit=400)
    lines = 0
    for path in files:
        lines += _count_file_lines_bounded(path, 200_000 - lines)
        if lines >= 200_000:
            break
    contracts = count_test_contracts(workspace)
    _, minimum, tier_floor = estimate_scope(len(files), contracts)
    envelope = compute_workspace_envelope(len(files), lines)
    tier = int(envelope["complexity_tier"])
    if contracts >= 2 or len(files) >= 3:
        tier = max(tier, tier_floor)
    return {
        "scale": float(envelope["scale"]),
        "complexity_tier": tier,
        "tier_name": str(envelope["tier_name"]),
        "turn_budget": max(int(envelope["turn_budget"]), minimum // 3),
        "timeout_sec": int(envelope["timeout_sec"]),
        "patch_strategy": str(envelope["patch_strategy"]),
        "preview_limit_chars": int(envelope["preview_limit_chars"]),
        "repair_file_limit": int(envelope["repair_file_limit"]),
        "file_count": len(files),
        "total_loc": lines,
        "test_contract_count": contracts,
        "recommended_min_turns": minimum,
        "warmup_turns": max(1, tier - 1),
    }


def extend_for_verified_progress(session: Any) -> dict[str, Any] | None:
    if not is_governance_enabled() or getattr(session, "enforce_turn_limit", False):
        return None
    if os.environ.get("ONECODE_ADAPTIVE_TURN_BUDGET", "0").strip() != "1" or getattr(session, "_adaptive_extended", False):
        return None
    if not 10 <= session.max_turns < 24 or len(session.steps) < session.max_turns - 1:
        return None
    evidence = getattr(session, "_evidence_state", {}) or {}
    progress = evidence.get("latest_verification_comparison")
    if not isinstance(progress, Mapping) or (
        progress.get("comparable") is not True or progress.get("progress") is not True
        or not progress.get("new_passed") or progress.get("lost_passed") or progress.get("unknown_previous_passes")
    ):
        return None
    if not 0 < int(evidence.get("passed") or 0) <= int(evidence.get("total") or 0):
        return None
    if not evidence.get("modified") or int(getattr(session, "consecutive_stalls", 0)) or int(getattr(session, "consecutive_read_stalls", 0)):
        return None
    if getattr(session, "sandbox_denied", False) or evidence.get("regression_alerts"):
        return None
    from onecode.kernel.model_budget import current_model_budget
    from onecode.kernel.model_provider import ModelResourceBudgetExceeded

    budget = current_model_budget()
    if budget is None:
        return None
    try:
        budget.check()
    except ModelResourceBudgetExceeded:
        return None
    old_max = int(session.max_turns)
    extension = min(4, 24 - old_max, budget.max_requests - budget.requests)
    if extension <= 0:
        return None
    session.max_turns = old_max + extension
    session._adaptive_extended = True
    telemetry = getattr(session, "rule_telemetry", None)
    if isinstance(telemetry, dict):
        bucket = telemetry.setdefault("adaptive_turn_extension", {"triggers": 0})
        bucket["triggers"] = int(bucket.get("triggers", 0)) + 1
    return {
        "old_max_turns": old_max, "new_max_turns": session.max_turns,
        "reason": "measured_nonregressing_progress", "new_passed": list(progress["new_passed"]),
    }

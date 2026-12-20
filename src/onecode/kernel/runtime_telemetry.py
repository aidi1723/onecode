"""Deterministic state-bit governance helpers and workspace complexity sizing."""
from __future__ import annotations

import math
from typing import Any


def compute_workspace_envelope(file_count: int, total_loc: int) -> dict[str, Any]:
    """Map workspace complexity metrics to a bounded execution resource envelope."""
    scale = math.log(max(1, total_loc) + 1) * math.sqrt(max(1, file_count))
    if scale < 4.0:
        tier = 2
        turn_budget = 3
        timeout_sec = 45
        patch_strategy = "surgical_diff_only"
        preview_limit_chars = 4000
        repair_file_limit = 6
    elif scale < 8.0:
        tier = 3
        turn_budget = 4
        timeout_sec = 60
        patch_strategy = "incremental_feature_growth"
        preview_limit_chars = 6000
        repair_file_limit = 8
    elif scale < 14.0:
        tier = 4
        turn_budget = 5
        timeout_sec = 90
        patch_strategy = "strict_contract_refactoring"
        preview_limit_chars = 8000
        repair_file_limit = 10
    elif scale < 22.0:
        tier = 5
        turn_budget = 6
        timeout_sec = 120
        patch_strategy = "foundational_stability_migration"
        preview_limit_chars = 10000
        repair_file_limit = 12
    else:
        tier = 6
        turn_budget = 8
        timeout_sec = 180
        patch_strategy = "distributed_orchestration"
        preview_limit_chars = 14000
        repair_file_limit = 16

    return {
        "scale": round(scale, 2),
        "complexity_tier": tier,
        "tier_name": f"tier_{tier}",
        "turn_budget": turn_budget,
        "timeout_sec": timeout_sec,
        "patch_strategy": patch_strategy,
        "preview_limit_chars": preview_limit_chars,
        "repair_file_limit": repair_file_limit,
    }


def trace_causal_origin_file(
    error_traceback: str | None,
    history: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Locate the most recent modified file referenced in an error traceback."""
    if not error_traceback or not history:
        return None

    for past_turn in reversed(history):
        modified = past_turn.get("modified_files")
        files = list(modified) if isinstance(modified, (list, set)) else []
        for file_path in files:
            if str(file_path) in error_traceback:
                turn_id = int(past_turn.get("turn_id", past_turn.get("turn_index", 0)))
                return {
                    "incoming_turn_id": turn_id,
                    "culprit_file": str(file_path),
                    "target_rollback_point": max(0, turn_id - 1),
                    "reason": f"Defect originated in Turn {turn_id} modifying {file_path}",
                }
    return None


def is_degraded_status(status_code: int) -> bool:
    """Determine degraded mode purely from the 6-bit state and Lyapunov energy."""
    from onecode.kernel.execution_state_policy import state_energy

    normalized = int(status_code) & 0b111111
    if normalized in {0, 32} or (normalized & 0b000111) != 0:
        return True
    return state_energy(normalized) > 1.60


def resolve_state_governance_mode(status_code: int) -> str:
    """Resolve deterministic governance mode ('autonomous', 'guarded', or 'degraded')."""
    from onecode.kernel.execution_state_policy import state_energy

    normalized = int(status_code) & 0b111111
    if is_degraded_status(normalized):
        return "degraded"
    energy = state_energy(normalized)
    if energy <= 0.60:
        return "autonomous"
    return "guarded"


def compute_damping_factor(attempt_count: int) -> float:
    """Compute exponential-decay bounded damping factor for retry backoff."""
    return round(max(0.40, 0.75 - 0.15 * max(0, int(attempt_count) - 1)), 2)


def compute_systemic_intervention(status_code: int) -> dict[str, Any]:
    """Compute bounded execution throttling and WAL checkpoint interventions from Hamming weight."""
    normalized = int(status_code) & 0x3F
    active_count = bin(normalized).count("1")
    inactive_count = 6 - active_count
    if active_count >= 5:
        return {
            "turn_budget_damping_factor": 0.85,
            "adaptive_cooldown_ms": 50,
            "force_wal_checkpoint_sync": False,
            "execution_mode": "degraded",
        }
    if inactive_count >= 5:
        return {
            "turn_budget_damping_factor": 1.0,
            "adaptive_cooldown_ms": 0,
            "force_wal_checkpoint_sync": True,
            "execution_mode": "degraded",
        }
    return {
        "turn_budget_damping_factor": 1.0,
        "adaptive_cooldown_ms": 0,
        "force_wal_checkpoint_sync": False,
        "execution_mode": "autonomous",
    }

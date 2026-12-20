"""Domain-neutral governance hooks for the terminal loop and prompt projection."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from onecode.kernel.governance_types import WorkloadEnvelope
from onecode.kernel.terminal_observations import is_governance_enabled


def resolve_workload_envelope(workspace: Path) -> WorkloadEnvelope:
    """Return adaptive workspace complexity envelope, or neutral defaults when disabled."""
    if not is_governance_enabled():
        return {
            "scale": 1.0,
            "complexity_tier": 2,
            "tier_name": "tier_2",
            "turn_budget": 10,
            "timeout_sec": 30,
            "patch_strategy": "surgical",
            "preview_limit_chars": 4000,
            "repair_file_limit": 3,
            "file_count": 0,
            "total_loc": 0,
            "test_contract_count": 0,
            "recommended_min_turns": 0,
            "warmup_turns": 1,
        }
    return compute_terminal_workload_envelope(workspace)


def maybe_compute_phase_alignment(
    phase1_steps: list[dict[str, Any]],
    phase2_steps: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Compute cross-phase alignment profile when runtime governance is active."""
    if not is_governance_enabled():
        return None
    return compute_phase_alignment(phase1_steps, phase2_steps)


def maybe_extend_turn_budget(session: Any) -> dict[str, Any] | None:
    """Extend turn budget for measured non-regressing progress when enabled."""
    if not is_governance_enabled():
        return None
    from onecode.kernel.terminal_scheduling import extend_for_verified_progress

    return extend_for_verified_progress(session)


def compute_phase_alignment(
    phase1_steps: list[dict[str, Any]],
    phase2_steps: list[dict[str, Any]],
) -> dict[str, Any]:
    from onecode.kernel.terminal_scheduling import phase_alignment

    return phase_alignment(phase1_steps, phase2_steps)


def compute_terminal_workload_envelope(workspace: Path) -> WorkloadEnvelope:
    from onecode.kernel.terminal_scheduling import workload_envelope

    return workload_envelope(workspace)

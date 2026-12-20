"""Typed governance contracts shared across terminal scheduling and budgeting."""
from typing import TypedDict


class TurnBudgetEstimate(TypedDict):
    """Turn budget estimate derived from workspace scope and test contracts."""

    effective_scope: int
    recommended_min_turns: int
    recommended_tier: int


class WorkloadEnvelope(TypedDict, total=False):
    """Adaptive workspace complexity envelope returned by ``compute_terminal_workload_envelope``."""

    complexity_tier: int
    turn_budget: int
    tier_name: str
    scale: float
    timeout_sec: int
    patch_strategy: str
    preview_limit_chars: int
    repair_file_limit: int
    file_count: int
    total_loc: int
    test_contract_count: int
    recommended_min_turns: int
    warmup_turns: int


class KineticSamplingParams(TypedDict):
    """Bounded annealing sampling temperature schedule."""

    recommended_temperature: float
    base_temperature: float
    phase_energy_factor: float
    temperature_multiplier: float
    cooldown_active: bool
    damping_factor: float
    regime: str
    turn_index: int

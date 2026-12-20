"""Orthogonal bit-position alignment and transition-distance governance tiers.

Computes bit-position alignment, central bit alignment (positions 1 and 4),
and transition Hamming distance as a monotonic escalation view:

* The 64-state transition table remains a pure 1-state time-invariant lookup.
* Escalation is strictly **monotonic toward caution**: it may request a
  verifier recheck or conservative inspection, and never relaxes a ``halt``,
  ``PathGuard``, ``ToolCapabilityPolicy``, or required ``--verifier``.
"""
from __future__ import annotations

from typing import Final

CENTRALITY_TIERS: Final[dict[int, str]] = {
    2: "aligned",
    1: "partial",
    0: "misaligned",
}

CENTRALITY_STRICTNESS: Final[dict[str, str]] = {
    "aligned": "standard",
    "partial": "review_recommended",
    "misaligned": "conservative_inspect",
}

REGIME_SHIFT_MIN_BITS: Final[int] = 4
DUAL_ALIGNMENT_MASK: Final[int] = 0b101010


def _bit_alignment_summary(code: int) -> tuple[int, list[int], str, str]:
    proper_bit_count = sum(
        1 for bit_index in range(6) if ((code >> bit_index) & 1) == (1 if bit_index % 2 == 0 else 0)
    )
    central_proper_bits: list[int] = []
    if ((code >> 1) & 1) == 0:
        central_proper_bits.append(1)
    if ((code >> 4) & 1) == 1:
        central_proper_bits.append(4)
    tier = CENTRALITY_TIERS[len(central_proper_bits)]
    return proper_bit_count, central_proper_bits, tier, CENTRALITY_STRICTNESS[tier]


def centrality_assessment(status_code: int) -> dict[str, object]:
    """Assess alternating-bit alignment and its complementary dual perspective."""
    code = int(status_code) & 0b111111
    proper_bit_count, central_proper_bits, tier, strictness = _bit_alignment_summary(code)
    dual_code = code ^ DUAL_ALIGNMENT_MASK
    dual_proper, dual_central, dual_tier, dual_strictness = _bit_alignment_summary(dual_code)
    return {
        "status_code": code,
        "proper_bit_count": proper_bit_count,
        "central_proper_bits": central_proper_bits,
        "middle_alignment": len(central_proper_bits) == 2,
        "centrality_tier": tier,
        "approval_strictness": strictness,
        "dual_code": dual_code,
        "dual_proper_bit_count": dual_proper,
        "dual_central_proper_bits": dual_central,
        "dual_middle_alignment": len(dual_central) == 2,
        "dual_centrality_tier": dual_tier,
        "dual_approval_strictness": dual_strictness,
        "dual_perspective": {
            "alternating": {
                "status_code": code,
                "proper_bit_count": proper_bit_count,
                "middle_alignment": len(central_proper_bits) == 2,
                "centrality_tier": tier,
            },
            "complementary": {
                "dual_code": dual_code,
                "proper_bit_count": dual_proper,
                "middle_alignment": len(dual_central) == 2,
                "centrality_tier": dual_tier,
            },
        },
    }


def bit_transition_assessment(previous_status_code: int | None, current_status_code: int) -> dict[str, object]:
    """Assess transition Hamming magnitude from previous state to current state."""
    curr = int(current_status_code) & 0b111111
    if previous_status_code is None:
        return {
            "previous_status_code": None,
            "current_status_code": curr,
            "changed_bits": [],
            "change_count": 0,
            "magnitude_tier": "initial",
            "escalation_level": "none",
            "requires_verifier_recheck": False,
        }

    prev = int(previous_status_code) & 0b111111
    mask = (prev ^ curr) & 0b111111
    changed_bits = [bit_index for bit_index in range(6) if mask & (1 << bit_index)]
    change_count = len(changed_bits)
    if change_count <= 1:
        magnitude_tier = "stable"
        escalation_level = "none"
        requires_recheck = False
    elif change_count in {2, 3}:
        magnitude_tier = "plane_shift"
        escalation_level = "advisory"
        requires_recheck = False
    else:
        magnitude_tier = "regime_shift"
        escalation_level = "verifier_recheck"
        requires_recheck = True

    return {
        "previous_status_code": prev,
        "current_status_code": curr,
        "changed_bits": changed_bits,
        "change_count": change_count,
        "magnitude_tier": magnitude_tier,
        "escalation_level": escalation_level,
        "requires_verifier_recheck": requires_recheck,
    }


def state_dynamics_profile(
    status_code: int,
    *,
    previous_status_code: int | None = None,
    base_outcome: str | None = None,
) -> dict[str, object]:
    """Combine centrality and transition-distance assessments under monotonic safety."""
    code = int(status_code) & 0b111111
    centrality = centrality_assessment(code)
    moving = bit_transition_assessment(previous_status_code, code)
    hard_plane = (code >> 3) == 0b101

    if hard_plane or base_outcome in {"refuse", "halt"}:
        effective_escalation = "hard_boundary_preserved"
    elif bool(moving["requires_verifier_recheck"]):
        effective_escalation = "verifier_recheck"
    elif centrality["centrality_tier"] == "misaligned":
        effective_escalation = "conservative_inspect"
    elif moving["escalation_level"] == "advisory" or centrality["centrality_tier"] == "partial":
        effective_escalation = "advisory"
    else:
        effective_escalation = "standard"

    return {
        "status_code": code,
        "centrality": centrality,
        "moving": moving,
        "effective_escalation": effective_escalation,
        "safety_preserved": True,
    }


line_dynamics_profile = state_dynamics_profile
moving_line_assessment = bit_transition_assessment


def line_dynamics_invariant_violations() -> list[dict[str, object]]:
    """Verify centrality partition and exhaustive 64x64 transition / safety invariants."""
    violations: list[dict[str, object]] = []

    ref_aligned = centrality_assessment(21)
    if ref_aligned["centrality_tier"] != "aligned" or ref_aligned["proper_bit_count"] != 6 or ref_aligned["middle_alignment"] is not True:
        violations.append({"kind": "aligned_ref_invalid", "profile": ref_aligned})
    ref_misaligned = centrality_assessment(42)
    if (
        ref_misaligned["centrality_tier"] != "misaligned"
        or ref_misaligned["proper_bit_count"] != 0
        or ref_misaligned["middle_alignment"] is not False
    ):
        violations.append({"kind": "misaligned_ref_invalid", "profile": ref_misaligned})

    counts: dict[str, int] = {"aligned": 0, "partial": 0, "misaligned": 0}
    dual_counts: dict[str, int] = {"aligned": 0, "partial": 0, "misaligned": 0}
    for code in range(64):
        if ((code ^ DUAL_ALIGNMENT_MASK) ^ DUAL_ALIGNMENT_MASK) != code:
            violations.append({"kind": "dual_mask_not_involutive", "code": code})
        assess = centrality_assessment(code)
        tier = str(assess["centrality_tier"])
        dual_tier = str(assess["dual_centrality_tier"])
        counts[tier] = counts.get(tier, 0) + 1
        dual_counts[dual_tier] = dual_counts.get(dual_tier, 0) + 1
    if counts != {"aligned": 16, "partial": 32, "misaligned": 16}:
        violations.append({"kind": "centrality_partition_mismatch", "counts": counts})
    if dual_counts != {"aligned": 16, "partial": 32, "misaligned": 16}:
        violations.append({"kind": "dual_partition_mismatch", "counts": dual_counts})

    all_ones = centrality_assessment(63)
    if all_ones["dual_proper_bit_count"] != 6 or all_ones["dual_centrality_tier"] != "aligned":
        violations.append({"kind": "dual_63_invalid", "profile": all_ones})
    all_zeros = centrality_assessment(0)
    if all_zeros["dual_proper_bit_count"] != 0 or all_zeros["dual_centrality_tier"] != "misaligned":
        violations.append({"kind": "dual_0_invalid", "profile": all_zeros})
    if ref_aligned["dual_proper_bit_count"] != 3 or ref_aligned["dual_middle_alignment"] is not False:
        violations.append({"kind": "ref_21_dual_split_invalid", "profile": ref_aligned})

    for prev in range(64):
        for curr in range(64):
            fwd = bit_transition_assessment(prev, curr)
            rev = bit_transition_assessment(curr, prev)
            expected_k = ((prev ^ curr) & 0b111111).bit_count()
            if fwd["change_count"] != expected_k:
                violations.append({"kind": "hamming_mismatch", "prev": prev, "curr": curr, "got": fwd["change_count"]})
                break
            if bool(fwd["requires_verifier_recheck"]) != (expected_k >= REGIME_SHIFT_MIN_BITS):
                violations.append({"kind": "regime_shift_threshold_mismatch", "prev": prev, "curr": curr})
                break
            if fwd["change_count"] != rev["change_count"]:
                violations.append({"kind": "hamming_asymmetric", "prev": prev, "curr": curr})
                break

    for code in range(64):
        if (code >> 3) == 0b101:
            prof = state_dynamics_profile(code, previous_status_code=code ^ 0b111111)
            if prof["effective_escalation"] != "hard_boundary_preserved" or prof["safety_preserved"] is not True:
                violations.append({"kind": "hard_plane_safety_broken", "code": code, "profile": prof})
        refused = state_dynamics_profile(code, previous_status_code=code ^ 0b111111, base_outcome="refuse")
        if refused["effective_escalation"] != "hard_boundary_preserved" or refused["safety_preserved"] is not True:
            violations.append({"kind": "refuse_safety_broken", "code": code, "profile": refused})

    return violations


def line_dynamics_audit_summary() -> dict[str, object]:
    """Build compact summary for ``onecode math-audit`` without bloating caller functions."""
    counts: dict[str, int] = {"aligned": 0, "partial": 0, "misaligned": 0}
    for code in range(64):
        tier = str(centrality_assessment(code)["centrality_tier"])
        counts[tier] += 1
    regime_shift_pair_count = sum(
        1
        for prev in range(64)
        for curr in range(64)
        if ((prev ^ curr) & 0b111111).bit_count() >= REGIME_SHIFT_MIN_BITS
    )
    return {
        "implemented": True,
        "centrality_counts": counts,
        "regime_shift_threshold": REGIME_SHIFT_MIN_BITS,
        "regime_shift_pair_count": regime_shift_pair_count,
        "monotonic_safety_verified": not line_dynamics_invariant_violations(),
        "dual_perspective_verified": not line_dynamics_invariant_violations(),
        "dual_alignment_mask": DUAL_ALIGNMENT_MASK,
    }

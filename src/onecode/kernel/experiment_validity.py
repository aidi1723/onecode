"""Experiment delivery validity gates and dual-reviewer blind-labeling calibration."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

DEFAULT_EXPECTED_ROLES: frozenset[str] = frozenset({"system", "user"})
DEFAULT_ENV_KEYS: tuple[str, ...] = (
    "image_digest",
    "model_id",
    "prompt_template_hash",
    "temperature",
    "seed",
)
DEFAULT_REVIEW_LABELS: frozenset[str] = frozenset({"true_positive", "false_positive", "uncertain"})


@dataclass(frozen=True)
class InterventionDeliveryReport:
    """Wire-level verification for a single experimental turn."""

    arm: str
    valid: bool
    marker_present: bool
    marker_role: str | None
    truncated: bool
    control_contaminated: bool
    prompt_chars: int
    failure_reasons: tuple[str, ...]


@dataclass(frozen=True)
class Turn1PreflightDecision:
    """Fail-fast gate evaluated immediately after turn-1 request serialization."""

    action: str  # "continue" | "abort_run"
    report: InterventionDeliveryReport
    failure_reasons: tuple[str, ...]


@dataclass(frozen=True)
class TrialValidityReport:
    """Aggregate experiment validity across treatment/control arms and frozen env."""

    valid_trial: bool
    env_frozen: bool
    treatment_total_turns: int
    treatment_delivered_turns: int
    treatment_delivery_rate: float
    control_contamination_count: int
    failure_reasons: tuple[str, ...]


@dataclass(frozen=True)
class ReviewerCalibrationReport:
    """Inter-rater reliability and leakage audit for dual-reviewer labeling."""

    passed: bool
    sample_count: int
    raw_agreement: float
    cohens_kappa: float
    uncertain_counts: dict[str, int]
    uncertain_rate_gap: float
    overlap_ids: tuple[str, ...]
    disagreement_ids: tuple[str, ...]
    unresolved_disagreement_ids: tuple[str, ...]
    failure_reasons: tuple[str, ...]


def _message_truncation_cuts_marker(msg: Mapping[str, Any], content: str, marker: str) -> bool:
    if bool(msg.get("truncated")):
        return True
    trunc = msg.get("truncation")
    if isinstance(trunc, Mapping) and bool(trunc.get("truncated")):
        offset = trunc.get("truncated_at_offset")
        if offset is None:
            return True
        idx = content.find(marker)
        if idx < 0 or idx + len(marker) > int(offset):
            return True
    return False


def check_turn_intervention_delivery(
    *,
    arm: str,
    wire_messages: Sequence[Mapping[str, Any]],
    marker: str,
    expected_roles: frozenset[str] = DEFAULT_EXPECTED_ROLES,
    max_prompt_chars: int | None = None,
) -> InterventionDeliveryReport:
    """Verify whether the experimental intervention marker arrived intact on the wire."""
    if arm not in {"treatment", "control"}:
        raise ValueError(f"Unsupported experimental arm: {arm!r}")
    if not marker:
        raise ValueError("Intervention marker must be a non-empty string")

    total_chars = 0
    matched_role: str | None = None
    marker_found = False
    marker_in_expected_role = False
    truncated = False

    for msg in wire_messages:
        role = str(msg.get("role") or "")
        content = str(msg.get("content") or "")
        total_chars += len(content)
        if marker in content:
            marker_found = True
            matched_role = role
            if role in expected_roles:
                marker_in_expected_role = True
            if _message_truncation_cuts_marker(msg, content, marker):
                truncated = True
        elif bool(msg.get("truncated")) or (isinstance(msg.get("truncation"), Mapping) and bool(msg["truncation"].get("truncated"))):
            if role in expected_roles:
                truncated = True

    if max_prompt_chars is not None and total_chars > max_prompt_chars:
        truncated = True

    failures: list[str] = []
    if arm == "treatment":
        if not marker_found:
            failures.append("treatment_marker_missing")
        elif not marker_in_expected_role:
            failures.append(f"treatment_marker_wrong_role:{matched_role or 'missing'}")
        if truncated:
            failures.append("treatment_prompt_truncated")
        return InterventionDeliveryReport(
            arm=arm,
            valid=not failures,
            marker_present=marker_found and marker_in_expected_role and not truncated,
            marker_role=matched_role,
            truncated=truncated,
            control_contaminated=False,
            prompt_chars=total_chars,
            failure_reasons=tuple(failures),
        )

    contaminated = marker_found
    if contaminated:
        failures.append("control_arm_contaminated")
    return InterventionDeliveryReport(
        arm=arm,
        valid=not contaminated,
        marker_present=marker_found,
        marker_role=matched_role,
        truncated=truncated,
        control_contaminated=contaminated,
        prompt_chars=total_chars,
        failure_reasons=tuple(failures),
    )


def check_turn1_fail_fast(
    *,
    arm: str,
    wire_messages: Sequence[Mapping[str, Any]],
    marker: str,
    expected_roles: frozenset[str] = DEFAULT_EXPECTED_ROLES,
    max_prompt_chars: int | None = None,
) -> Turn1PreflightDecision:
    """Abort an evaluation run immediately if Turn-1 wire delivery fails."""
    report = check_turn_intervention_delivery(
        arm=arm,
        wire_messages=wire_messages,
        marker=marker,
        expected_roles=expected_roles,
        max_prompt_chars=max_prompt_chars,
    )
    action = "continue" if report.valid else "abort_run"
    return Turn1PreflightDecision(action=action, report=report, failure_reasons=report.failure_reasons)


def _env_pair_matches(val_a: Any, val_b: Any) -> bool:
    if val_a is None or val_b is None:
        return False
    if isinstance(val_a, str) and not val_a.strip():
        return False
    return val_a == val_b


def evaluate_trial_validity(
    *,
    treatment_turns: Sequence[InterventionDeliveryReport],
    control_turns: Sequence[InterventionDeliveryReport],
    env_treatment: Mapping[str, Any],
    env_control: Mapping[str, Any],
    required_env_keys: Sequence[str] = DEFAULT_ENV_KEYS,
    min_delivery_rate: float = 0.95,
) -> TrialValidityReport:
    """Enforce ValidTrial = EnvFrozen ∧ InterventionDelivered(T) ∧ InterventionAbsent(C)."""
    failures: list[str] = []
    env_mismatches = [
        key for key in required_env_keys
        if key not in env_treatment or key not in env_control or not _env_pair_matches(env_treatment[key], env_control[key])
    ]
    env_frozen = not env_mismatches
    if env_mismatches:
        failures.append("env_not_frozen:" + ",".join(env_mismatches))

    total_t = len(treatment_turns)
    delivered_t = sum(1 for item in treatment_turns if item.valid and item.marker_present)
    rate_t = (delivered_t / total_t) if total_t > 0 else 0.0
    if total_t == 0:
        failures.append("treatment_no_turns")
    elif rate_t < min_delivery_rate:
        failures.append(f"treatment_delivery_rate_below_threshold:{rate_t:.4f}<{min_delivery_rate:.4f}")

    contaminated_c = sum(1 for item in control_turns if item.control_contaminated or not item.valid)
    if contaminated_c > 0:
        failures.append(f"control_contamination_count:{contaminated_c}")

    return TrialValidityReport(
        valid_trial=not failures,
        env_frozen=env_frozen,
        treatment_total_turns=total_t,
        treatment_delivered_turns=delivered_t,
        treatment_delivery_rate=rate_t,
        control_contamination_count=contaminated_c,
        failure_reasons=tuple(failures),
    )


def compute_cohens_kappa(labels_a: Sequence[str], labels_b: Sequence[str]) -> float:
    """Compute Cohen's kappa across two aligned categorical label sequences."""
    if len(labels_a) != len(labels_b):
        raise ValueError("Reviewer label sequences must have equal length")
    n = len(labels_a)
    if n == 0:
        raise ValueError("Cannot compute Cohen's kappa on empty sequences")
    p_o = sum(1 for a, b in zip(labels_a, labels_b) if a == b) / n
    counts_a = Counter(labels_a)
    counts_b = Counter(labels_b)
    categories = set(counts_a) | set(counts_b)
    p_e = sum((counts_a[cat] / n) * (counts_b[cat] / n) for cat in categories)
    if p_e >= 1.0 - 1e-12:
        return 1.0 if p_o >= 1.0 - 1e-12 else 0.0
    return (p_o - p_e) / (1.0 - p_e)


def evaluate_dual_reviewer_calibration(
    *,
    calibration_ids: Sequence[str],
    formal_ids: Sequence[str],
    reviewer_a: Mapping[str, str],
    reviewer_b: Mapping[str, str],
    allowed_labels: frozenset[str] = DEFAULT_REVIEW_LABELS,
    min_kappa: float = 0.80,
    max_uncertain_rate_gap: float = 0.10,
    adjudication_records: Mapping[str, Mapping[str, Any]] | None = None,
) -> ReviewerCalibrationReport:
    """Audit calibration disjointness, Cohen's kappa, uncertain-rate gap, and adjudication."""
    failures: list[str] = []
    cal_list = list(calibration_ids)
    overlap = tuple(sorted(set(cal_list) & set(formal_ids)))
    if overlap:
        failures.append("calibration_formal_leakage")
    if not cal_list:
        failures.append("empty_calibration_set")

    labels_a: list[str] = []
    labels_b: list[str] = []
    invalid_ids: list[str] = []
    for item_id in cal_list:
        la = reviewer_a.get(item_id)
        lb = reviewer_b.get(item_id)
        if la not in allowed_labels or lb not in allowed_labels:
            invalid_ids.append(item_id)
            continue
        labels_a.append(la)
        labels_b.append(lb)
    if invalid_ids:
        failures.append("invalid_or_missing_labels:" + ",".join(sorted(invalid_ids)))

    if labels_a and len(labels_a) == len(cal_list):
        raw_agreement = sum(1 for a, b in zip(labels_a, labels_b) if a == b) / len(cal_list)
        kappa = compute_cohens_kappa(labels_a, labels_b)
        unc_a = sum(1 for item in labels_a if item == "uncertain")
        unc_b = sum(1 for item in labels_b if item == "uncertain")
        unc_gap = abs(unc_a - unc_b) / len(cal_list)
    else:
        raw_agreement = 0.0
        kappa = 0.0
        unc_a = sum(1 for item_id in cal_list if reviewer_a.get(item_id) == "uncertain")
        unc_b = sum(1 for item_id in cal_list if reviewer_b.get(item_id) == "uncertain")
        unc_gap = 1.0 if cal_list else 0.0

    if cal_list and not invalid_ids and kappa < min_kappa:
        failures.append(f"kappa_below_threshold:{kappa:.4f}<{min_kappa:.4f}")
    if cal_list and not invalid_ids and unc_gap > max_uncertain_rate_gap:
        failures.append(f"uncertain_rate_gap_exceeded:{unc_gap:.4f}>{max_uncertain_rate_gap:.4f}")

    disagreements = tuple(
        item_id for item_id in cal_list
        if reviewer_a.get(item_id) != reviewer_b.get(item_id)
    )
    unresolved: list[str] = []
    if adjudication_records is not None:
        for item_id in disagreements:
            rec = adjudication_records.get(item_id)
            final_label = rec.get("final_label") if isinstance(rec, Mapping) else None
            rationale = str(rec.get("rationale") or "").strip() if isinstance(rec, Mapping) else ""
            if final_label not in allowed_labels or not rationale:
                unresolved.append(item_id)
        if unresolved:
            failures.append("unresolved_disagreements:" + ",".join(sorted(unresolved)))

    return ReviewerCalibrationReport(
        passed=not failures,
        sample_count=len(cal_list),
        raw_agreement=raw_agreement,
        cohens_kappa=kappa,
        uncertain_counts={"reviewer_a": unc_a, "reviewer_b": unc_b},
        uncertain_rate_gap=unc_gap,
        overlap_ids=overlap,
        disagreement_ids=disagreements,
        unresolved_disagreement_ids=tuple(unresolved),
        failure_reasons=tuple(failures),
    )

"""Domain-neutral core state gates, transition records, and delivery verdicts."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast


@dataclass(frozen=True)
class StateTransition:
    """One transition decision taken by a deterministic rule surface."""

    status_code: int
    action: str
    reason: str | None
    source_status_code: int | None = None

    @property
    def decision_status_code(self) -> int:
        """The state whose rule produced ``action`` and ``reason``."""
        return self.source_status_code if self.source_status_code is not None else self.status_code


def delivery_decision(
    status: str | None,
    requested_count: int | None,
    completed_count: int | None,
    skipped_count: int | None,
    failed_count: int | None,
    verified: bool | None = None,
) -> dict[str, int | str]:
    """Decide whether the produced assets may be delivered.

    ``verified`` is the verdict of an executed verification gate:
    ``True`` means a verifier ran and passed, ``False`` means it ran and
    failed, and ``None`` means no verification evidence exists. A run is
    only ``deliverable`` when the gate actually passed; counts alone can
    complete a run but cannot certify it. Runs with no verifier evidence are
    reported as ``unverified`` instead of claiming delivery approval.
    """
    def _delivery(counts: dict[str, int], verified_state: bool | None) -> dict[str, int | str]:
        if verified_state is False:
            return {"delivery_status": "blocked", "next_action": "resume"} | counts
        if verified_state is True:
            return {"delivery_status": "deliverable", "next_action": "idle"} | counts
        return {"delivery_status": "unverified", "next_action": "verify"} | counts

    if all(isinstance(value, int) and not isinstance(value, bool) for value in (requested_count, completed_count, skipped_count, failed_count)):
        resolved = cast(int, completed_count) + cast(int, skipped_count) + cast(int, failed_count)  # type: ignore
        counts = {
            "resolved_count": resolved,
            "remaining_count": max(cast(int, requested_count) - resolved, 0),  # type: ignore
        }
        if status == "completed" and cast(int, failed_count) == 0 and resolved == cast(int, requested_count):  # type: ignore
            if cast(int, requested_count) == 0:  # type: ignore
                return {"delivery_status": "blocked", "next_action": "inspect"} | counts
            return _delivery(counts, verified)
        if cast(int, failed_count) > 0 or status in {"halted", "denied"}:  # type: ignore
            return {"delivery_status": "blocked", "next_action": "resume"} | counts
        if resolved < cast(int, requested_count):  # type: ignore
            return {"delivery_status": "partial", "next_action": "resume"} | counts
    if status == "completed":
        return _delivery({}, verified)
    return {"delivery_status": "unknown", "next_action": "inspect"}


def is_valid_state_code(value: str) -> bool:
    return len(value) == 6 and all(char in "01" for char in value)


VALID_GATE_PHASES = frozenset({
    "permission_gate",
    "permission_entry_gate",
    "permission_verify_gate",
    "permission_correction_gate",
    "permission_inspect_gate",
    "permission_terminal_gate",
    "outcome_ledger",
})


@dataclass(frozen=True)
class StateGateCode:
    value: str
    phase: str = field(default="permission_gate", compare=False)

    def __post_init__(self) -> None:
        if not is_valid_state_code(self.value):
            raise ValueError(f"invalid 6-bit status code: {self.value!r}")
        if self.phase not in VALID_GATE_PHASES:
            raise ValueError(f"invalid state lifecycle phase: {self.phase!r}")

    def __str__(self) -> str:
        return self.value

    @property
    def int_code(self) -> int:
        return int(self.value, 2)

    @property
    def is_permission_gate(self) -> bool:
        return self.phase != "outcome_ledger"

    @property
    def is_outcome_ledger(self) -> bool:
        return self.phase == "outcome_ledger"

    @classmethod
    def from_outcome_code(cls, status_code: int) -> "StateGateCode":
        if not isinstance(status_code, int) or isinstance(status_code, bool) or not (0 <= status_code <= 63):
            raise ValueError(f"invalid integer outcome state code: {status_code!r}")
        return cls(format(status_code, "06b"), phase="outcome_ledger")


WRITE_ADMISSION_GATE = StateGateCode("111111", phase="permission_entry_gate")
BUILD_ENTRY = WRITE_ADMISSION_GATE
VERIFY_GATE = StateGateCode("000001", phase="permission_verify_gate")
CORRECTION_GATE = StateGateCode("110000", phase="permission_correction_gate")
INSPECT_GATE = StateGateCode("101000", phase="permission_inspect_gate")
TERMINAL_SEAL_GATE = StateGateCode("000000", phase="permission_terminal_gate")
COMPLETE = TERMINAL_SEAL_GATE

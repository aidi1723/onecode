from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from onecode.kernel.core_state_policy import WRITE_ADMISSION_GATE, StateGateCode
from onecode.kernel.run_id import reserve_run_id, validate_optional_run_id

if TYPE_CHECKING:
    from onecode.kernel.resumption import ResumeState


@dataclass(frozen=True)
class OneCodeContext:
    run_id: str
    workspace_root: Path
    evidence_root: Path
    state: StateGateCode
    turn_index: int
    manifest_path: Path
    http_timeout_seconds: float
    resume_from_run_id: str | None = None
    resume_state: ResumeState | None = None


def create_context(
    workspace_root: Path,
    http_timeout_seconds: float = 60,
    run_id: str | None = None,
    resume_from_run_id: str | None = None,
    create_evidence_dirs: bool = True,
    *,
    load_resume: bool = True,
    new_run: bool = False,
) -> OneCodeContext:
    """Create a run context; disable resume loading only when recording existing results."""
    if isinstance(http_timeout_seconds, bool) or not isinstance(http_timeout_seconds, (int, float)) or http_timeout_seconds <= 0:
        raise ValueError("http_timeout_seconds must be greater than zero")

    resolved_workspace = workspace_root.resolve()
    resolved_workspace.mkdir(parents=True, exist_ok=True)
    selected_run_id = validate_optional_run_id(run_id, field_name="run_id") or uuid4().hex
    selected_resume_from_run_id = validate_optional_run_id(
        resume_from_run_id,
        field_name="resume_from_run_id",
    )
    if new_run:
        from onecode.kernel.run_id import RunIdConflict

        if (resolved_workspace / ".onecode" / "runs" / selected_run_id).exists() or (
            resolved_workspace / ".onecode" / "run-ids" / selected_run_id
        ).exists():
            raise RunIdConflict()
    resume_state: ResumeState | None = None
    if selected_resume_from_run_id and load_resume:
        from onecode.kernel.resumption import load_resume_state

        resume_state = load_resume_state(resolved_workspace, selected_resume_from_run_id)
    if new_run:
        reserve_run_id(resolved_workspace, selected_run_id)
    evidence_root = resolved_workspace / ".onecode" / "runs" / selected_run_id
    checkpoints_root = evidence_root / "checkpoints"
    if create_evidence_dirs:
        checkpoints_root.mkdir(parents=True, exist_ok=True)

    return OneCodeContext(
        run_id=selected_run_id,
        workspace_root=resolved_workspace,
        evidence_root=evidence_root,
        state=WRITE_ADMISSION_GATE,
        turn_index=0,
        manifest_path=evidence_root / "manifest.json",
        http_timeout_seconds=http_timeout_seconds,
        resume_from_run_id=selected_resume_from_run_id,
        resume_state=resume_state,
    )

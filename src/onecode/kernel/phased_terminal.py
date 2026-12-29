"""Two-phase session orchestration for autonomous terminal exploration.

Phase 1: Investigation & Root-Cause Analysis (Plan isolation).
Phase 2: Surgical Implementation & Verification (Clean context execution).
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

from onecode.kernel.long_task_experiments import delivered_file_reads, phased_effort_metrics
from onecode.kernel.path_guard import PathGuard
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.protected_test_snapshot import snapshot_protected_tests
from onecode.kernel.source_observation import snapshot_source_observations
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.terminal_tamper_guard import _restore_workspace_test_files
from onecode.kernel.terminal_loop import (
    OutputRecoveryState,
    TerminalAction,
    TerminalStep,
    TestCommandPolicyState,
    resolve_adaptive_turn_budget,
    run_terminal_session,
)
from onecode.kernel.terminal_governance_hook import (
    compute_phase_alignment,
)
from onecode.kernel.terminal_observations import is_governance_enabled
from onecode.kernel.terminal_verification import format_failure_output
from onecode.kernel.verifier import is_non_certifying_verifier_result
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot
from onecode.kernel.verifier import VerifierSpec
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from functools import wraps


@dataclass(frozen=True)
class PlanMilestone:
    milestone_id: str
    title: str
    target_files: tuple[str, ...]
    verification_hint: str = ""


_MILESTONES_MARKER_RE = re.compile(
    r"MILESTONES_JSON\s*:?\s*(?:```(?:json)?\s*)?(\{.*?\})(?:\s*```)?",
    re.DOTALL,
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_MAX_MILESTONE_HANDOFF_CHARS = 1500


def _extract_milestones_json_object(explanation: str) -> dict[str, Any] | None:
    if not isinstance(explanation, str) or '"milestones"' not in explanation:
        return None
    candidates: list[str] = []
    marker_match = _MILESTONES_MARKER_RE.search(explanation)
    if marker_match:
        candidates.append(marker_match.group(1))
    for match in _FENCED_JSON_RE.finditer(explanation):
        block = match.group(1)
        if '"milestones"' in block:
            candidates.append(block)
    for raw_json in candidates:
        try:
            parsed = json.loads(raw_json)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("milestones"), list):
            return parsed
    return None


def extract_plan_milestones(
    explanation: str,
    *,
    workspace: Path | None = None,
) -> tuple[PlanMilestone, ...]:
    """Parse 2..4 validated ordered implementation milestones from a Phase 1 plan."""
    parsed = _extract_milestones_json_object(explanation)
    if parsed is None:
        return ()
    raw_items = parsed.get("milestones")
    if not isinstance(raw_items, list) or not (2 <= len(raw_items) <= 4):
        return ()
    milestones: list[PlanMilestone] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            return ()
        title = str(item.get("title") or "").strip()
        if not title or len(title) > 160:
            return ()
        raw_id = str(item.get("id") or f"M{idx}").strip()
        milestone_id = raw_id[:32] if raw_id else f"M{idx}"
        if milestone_id in seen_ids:
            milestone_id = f"M{idx}"
        seen_ids.add(milestone_id)
        raw_files = item.get("target_files")
        if not isinstance(raw_files, list) or not (1 <= len(raw_files) <= 6):
            return ()
        normalized_files: list[str] = []
        for entry in raw_files:
            if not isinstance(entry, str):
                return ()
            raw_p = entry.replace("\\", "/").strip()
            if not raw_p or raw_p.startswith("/"):
                return ()
            parts = raw_p.split("/")
            if any(part == ".." for part in parts):
                return ()
            norm = strip_relative_prefix(raw_p)
            if not norm or norm.startswith("/") or PathGuard.is_control_plane_path(norm):
                return ()
            if is_any_test_path(norm, workspace=workspace):
                return ()
            if norm not in normalized_files:
                normalized_files.append(norm)
        if not normalized_files:
            return ()
        hint = str(item.get("verification_hint") or "").strip()[:240]
        milestones.append(
            PlanMilestone(
                milestone_id=milestone_id,
                title=title,
                target_files=tuple(normalized_files),
                verification_hint=hint,
            )
        )
    return tuple(milestones) if 2 <= len(milestones) <= 4 else ()


def _format_phase1_task(task: str, plan_turns: int) -> str:
    return (
        f"[PHASE 1: INVESTIGATION & ROOT-CAUSE ANALYSIS (BUDGET: {plan_turns} TURNS)]\n\n"
        f"USER TASK:\n{task}\n\n"
        "PHASE 1 DIRECTIVES:\n"
        "1. Inspect the codebase using 'locate_symbol', 'read_file', and permitted read-only shell commands (git status, git diff, git log, git show, ls, cat, grep, head, tail, wc; use rg only if installed). Runtime test execution happens in Phase 2.\n"
        "2. Locate the bug and identify the exact files, symbols, and contracts to modify.\n"
        "3. DO NOT write or modify test files (tests are immutable across all languages).\n"
        "4. Focus on diagnosis and repair strategy. Do not apply patches in Phase 1.\n"
        "5. Once your investigation is complete, submit an action_type='finish' with your detailed explanation covering:\n"
        "   - (a) Root cause explanation\n"
        "   - (b) Exact target files and functions to patch\n"
        "   - (c) Specific patch and verification plan\n"
        "   - (d) Only if the repair spans 5+ implementation files or large multi-subsystem modules, include a MILESTONES_JSON fenced JSON block:\n"
        '     MILESTONES_JSON:\n     ```json\n     {"milestones": [{"id": "M1", "title": "...", "target_files": ["path/a.py"], "verification_hint": "..."}]}\n     ```\n'
        "     with 2 to 4 ordered milestones covering implementation files only (no test files).\n"
        "Your finish explanation will be distilled and handed over to Phase 2 with a clean context."
    )


def _short_file_sha(workspace: Path, rel_path: str) -> str:
    try:
        target = PathGuard.resolve_target(workspace, rel_path)
        if not target.is_file():
            return "deleted"
        return hashlib.sha256(target.read_bytes()).hexdigest()[:8]
    except (OSError, ValueError):
        return "unknown"


def _build_milestone_handoff(workspace: Path, records: list[dict[str, Any]]) -> str:
    if not records:
        return ""
    lines: list[str] = ["COMPLETED MILESTONES:"]
    for rec in records:
        files_desc = ", ".join(
            f"{rel}@{_short_file_sha(workspace, rel)}" for rel in rec.get("modified_files", [])
        ) or "no file changes"
        summary = str(rec.get("summary") or "").strip().replace("\n", " ")[:180]
        entry = f"- {rec['id']} ({rec['title']}): [{files_desc}]"
        if summary:
            entry += f" - {summary}"
        lines.append(entry)
    return _bounded_summary_text("\n".join(lines), _MAX_MILESTONE_HANDOFF_CHARS)


def _format_milestone_task(
    task: str,
    plan_summary: str,
    milestone: PlanMilestone,
    index: int,
    total: int,
    handoff_ledger: str,
    *,
    is_final: bool,
) -> str:
    targets = ", ".join(milestone.target_files)
    verify_line = (
        "3. Run full tests or reproduction commands to verify all changes resolve the issue without regressions.\n"
        "4. When verified, submit action_type='finish' immediately to conclude the task."
        if is_final
        else (
            f"3. {milestone.verification_hint or 'Keep changes scoped to this milestone and syntactically valid.'}\n"
            "4. Submit action_type='finish' as soon as this milestone's edits are in place so the next milestone can proceed."
        )
    )
    ledger_block = f"\n\n{handoff_ledger}\n" if handoff_ledger else "\n"
    return (
        f"[PHASE 2 - MILESTONE {index}/{total}: {milestone.title}]\n\n"
        f"USER TASK:\n{task}\n\n"
        f"INVESTIGATION FINDINGS & REPAIR PLAN FROM PHASE 1:\n"
        f"\"\"\"\n{plan_summary}\n\"\"\""
        f"{ledger_block}\n"
        f"CURRENT MILESTONE TARGET FILES: [{targets}]\n"
        "MILESTONE DIRECTIVES:\n"
        "1. Focus edits on the current milestone target files above; reuse inspected facts from Phase 1 and prior milestones.\n"
        "2. Do NOT touch or modify test files (tests are strictly immutable across all languages).\n"
        f"{verify_line}"
    )


def _format_phase2_task(task: str, plan_summary: str) -> str:
    return (
        f"[PHASE 2: IMPLEMENTATION & VERIFICATION]\n\n"
        f"USER TASK:\n{task}\n\n"
        f"INVESTIGATION FINDINGS & REPAIR PLAN FROM PHASE 1:\n"
        f"\"\"\"\n{plan_summary}\n\"\"\"\n\n"
        "PHASE 2 DIRECTIVES:\n"
        "1. Root cause and target locations are already diagnosed above in the Phase 1 plan. "
        "Read any exact source range still needed for a safe patch, then apply the surgical patch. "
        "Reuse the inspected facts above rather than repeating broad exploration.\n"
        "2. Do NOT touch or modify test files (tests are strictly immutable across all languages).\n"
        "3. Run tests or reproduction commands to verify your changes resolve the issue without regressions.\n"
        "4. When verified or when all planned patches are in place, submit action_type='finish' immediately to conclude the task."
    )


def _inspected_paths(steps: list[dict[str, Any]]) -> list[str]:
    """Prefer file receipts: an overall successful batch can contain failed reads."""
    inspected: dict[str, None] = {}
    for step in steps:
        action = step.get("action") or {}
        observation = step.get("observation") or {}
        if action.get("action_type") != "read_file" or observation.get("status") != "ok":
            continue
        events = observation.get("read_events")
        if events is not None:
            paths = [event.get("path") for event in events if event.get("delivered")]
        else:
            paths = [action.get("path"), *(action.get("paths") or ())]
            paths.extend(item.get("path") for item in action.get("read_ranges") or ())
        for path in paths:
            normalized = strip_relative_prefix(str(path or "").strip())
            if normalized:
                inspected[normalized] = None
    return list(inspected)


def _extract_phase1_inspected_impl_files(
    steps: list[dict[str, Any]],
    workspace: Path | None = None,
) -> list[str]:
    return [path for path in _inspected_paths(steps) if not is_any_test_path(path, workspace=workspace)]


def _bounded_summary_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "\n[...]\n"
    side = (limit - len(marker)) // 2
    return text[:side] + marker + text[-side:]


def _read_locations(steps: list[dict[str, Any]]) -> dict[str, str]:
    """Use only visible lines on the most recently inspected file version."""
    latest: dict[str, tuple[str, set[int]]] = {}
    for path, version, numbers in delivered_file_reads(steps):
        path = strip_relative_prefix(path)
        if path not in latest or latest[path][0] != version:
            latest[path] = version, set()
        latest[path][1].update(numbers)
    locations = {}
    for path, (_, numbers) in latest.items():
        ranges: list[tuple[int, int]] = []
        for number in sorted(numbers):
            if ranges and ranges[-1][1] + 1 == number:
                ranges[-1] = ranges[-1][0], number
            else:
                ranges.append((number, number))
        labels = [str(start) if start == end else f"{start}-{end}" for start, end in ranges[:4]]
        locations[path] = f"{path}:{','.join(labels)}" + (",..." if len(ranges) > 4 else "")
    return locations


def _extract_plan_summary(
    phase1_result: dict[str, Any],
    workspace: Path | None = None,
) -> str:
    """Carry observed facts independently of the model's optional finish narrative."""
    explanation = (phase1_result.get("explanation") or "").strip()
    steps = phase1_result.get("steps") or []
    if not steps and not explanation:
        return "Phase 1 completed with no recorded exploration steps."
    paths = _inspected_paths(steps)
    locations = _read_locations(steps)
    sources = [locations.get(path, path) for path in paths if not is_any_test_path(path, workspace=workspace)]
    tests = [locations.get(path, path) for path in paths if is_any_test_path(path, workspace=workspace)]
    symbols: list[str] = []
    commands: list[str] = []
    hypotheses: list[str] = []
    diagnostic = ""
    for step in steps:
        action = step.get("action") or {}
        observation = step.get("observation") or {}
        hypothesis = (action.get("explanation") or "").strip()
        if not explanation and hypothesis and hypothesis not in hypotheses:
            hypotheses.append(hypothesis)
        if action.get("action_type") == "locate_symbol" and observation.get("status") == "ok":
            symbol = action.get("path") or (action.get("command") or [""])[0]
            if symbol and symbol not in symbols:
                symbols.append(symbol)
        if action.get("action_type") != "command":
            continue
        command = observation.get("executed_command") or action.get("command")
        if command and (observation.get("exit_code") is not None or observation.get("status") == "ok"):
            commands.append(" ".join(command) if isinstance(command, (list, tuple)) else str(command))
        if observation.get("exit_code") or observation.get("status") == "error":
            diagnostic = format_failure_output(
                observation.get("stdout") or "", observation.get("stderr") or "", max_chars=800,
            ) or diagnostic

    lines: list[str] = []
    for label, values, limit in (
        ("Inspected source files", sources, 900),
        ("Inspected test files", tests, 400),
        ("Located AST symbols", symbols, 300),
        ("Executed commands", commands[-5:], 420),
    ):
        if values:
            lines.append(f"- {label}: {_bounded_summary_text(', '.join(values), limit)}")
    if diagnostic:
        lines.append(f"- Latest failed command diagnostics:\n{diagnostic}")
    if explanation or hypotheses:
        lines.append("- Proposed repair plan:")
        remaining = 4096 - len("\n".join(lines)) - 1
        lines.append(_bounded_summary_text(explanation or "\n".join(hypotheses[-4:]), remaining))
    return "\n".join(lines) or "Phase 1 produced no confirmed inspection results."


def _merge_phased_rule_telemetry(
    t1: dict[str, dict[str, int]] | None,
    t2: dict[str, dict[str, int]] | None,
) -> dict[str, dict[str, int]]:
    merged: dict[str, dict[str, int]] = {}
    for src in (t1 or {}, t2 or {}):
        if not isinstance(src, dict):
            continue
        for key, metrics in src.items():
            if not isinstance(metrics, dict):
                continue
            bucket = merged.setdefault(str(key), {})
            for mk, mv in metrics.items():
                if isinstance(mv, int):
                    bucket[str(mk)] = bucket.get(str(mk), 0) + mv
    return merged


def _assemble_phased_result(
    *,
    p1_steps: list[dict[str, Any]],
    phase1_result: dict[str, Any],
    phase2_result: dict[str, Any],
    plan_summary: str,
    approval_mode: str,
    auto_approved_for_eval: bool,
) -> dict[str, Any]:
    phase1_step_count = len(p1_steps)
    p2_steps = list(phase2_result.get("steps", []))
    combined_steps: list[dict[str, Any]] = [dict(s) for s in p1_steps]
    for s in p2_steps:
        step_dict = dict(s)
        step_dict["turn_index"] = phase1_step_count + step_dict.get("turn_index", 1)
        combined_steps.append(step_dict)

    alignment = compute_phase_alignment(p1_steps, p2_steps) if is_governance_enabled() else None
    merged_telemetry = _merge_phased_rule_telemetry(
        phase1_result.get("rule_telemetry"),
        phase2_result.get("rule_telemetry"),
    )
    result_dict: dict[str, Any] = {
        "status": phase2_result.get("status", "halted"),
        "reason": phase2_result.get("reason", "unknown"),
        "explanation": phase2_result.get("explanation", ""),
        "error": phase2_result.get("error"),
        "turns_completed": len(combined_steps),
        "steps": combined_steps,
        "approval_mode": approval_mode,
        "auto_approved_for_eval": auto_approved_for_eval,
        "approved_actions_count": (
            phase1_result.get("approved_actions_count", 0)
            + phase2_result.get("approved_actions_count", 0)
        ),
        "blocked_approvals_count": (
            phase1_result.get("blocked_approvals_count", 0)
            + phase2_result.get("blocked_approvals_count", 0)
        ),
        "phase1_turns": phase1_step_count,
        "phase2_turns": len(p2_steps),
        "effort_metrics": phased_effort_metrics(
            combined_steps, phase1_turns=phase1_step_count,
            verified_finish=bool(
                phase2_result.get("verifier_receipt")
                and phase2_result.get("verifier_passed")
                and phase2_result.get("status") == "completed"
                and not (
                    phase2_result.get("verifier_results")
                    and all(
                        isinstance(item, dict) and is_non_certifying_verifier_result(item)
                        for item in phase2_result["verifier_results"]
                    )
                )
            ),
        ),
        "phase1_summary": plan_summary,
        "phase1_status": phase1_result.get("status"),
        "phase2_status": phase2_result.get("status"),
        "phase_alignment": alignment,
        "verifier_passed": bool(phase2_result.get("verifier_passed", False)),
        "local_verification_passed": bool(phase2_result.get("local_verification_passed", False)),
        "sandbox_denied": bool(
            phase1_result.get("sandbox_denied", False) or phase2_result.get("sandbox_denied", False)
        ),
        "unavailable_runners": sorted(
            set(phase1_result.get("unavailable_runners") or ())
            | set(phase2_result.get("unavailable_runners") or ())
        ),
        "command_modified_files": list(phase2_result.get("command_modified_files", [])),
        "provider_retries": int(phase1_result.get("provider_retries", 0))
        + int(phase2_result.get("provider_retries", 0)),
        "rule_telemetry": merged_telemetry,
        "output_recovery": phase2_result.get("output_recovery", {}),
    }
    if "net_modified_files" in phase2_result:
        result_dict["net_modified_files"] = list(phase2_result["net_modified_files"])
    if "hard_gate_rollbacks" in phase2_result:
        result_dict["hard_gate_rollbacks"] = list(phase2_result["hard_gate_rollbacks"])
    if "rollback" in phase2_result:
        result_dict["rollback"] = phase2_result["rollback"]
    if "verifier_results" in phase2_result:
        result_dict["verifier_results"] = phase2_result["verifier_results"]
    if "verifier_integrity_error" in phase2_result:
        result_dict["verifier_integrity_error"] = phase2_result["verifier_integrity_error"]
    if "verifier_receipt" in phase2_result:
        result_dict["verifier_receipt"] = phase2_result["verifier_receipt"]
    if "provider_failure" in phase2_result:
        result_dict["provider_failure"] = phase2_result["provider_failure"]
    elif "provider_failure" in phase1_result:
        result_dict["provider_failure"] = phase1_result["provider_failure"]
    if "baseline_handoff" in phase2_result:
        result_dict["baseline_handoff"] = phase2_result["baseline_handoff"]
    elif "baseline_handoff" in phase1_result:
        result_dict["baseline_handoff"] = phase1_result["baseline_handoff"]
    for key in ("milestones_total", "milestones_completed", "milestones", "pre_rollback_modified_files", "pre_rollback_summary"):
        if key in phase2_result:
            result_dict[key] = phase2_result[key]
    return result_dict


_MILESTONE_AUTO_MIN_FILES = 5
_MILESTONE_AUTO_MIN_FILES_WITH_BYTES = 4
_MILESTONE_AUTO_MIN_BYTES = 64_000


def _should_use_milestones(
    milestones: tuple[PlanMilestone, ...],
    workspace: Path,
    remaining_turns: int,
) -> bool:
    if not (2 <= len(milestones) <= 4) or remaining_turns < 2 * len(milestones):
        return False
    explicit_env = os.environ.get("ONECODE_ENABLE_MILESTONES", "").strip().lower()
    if explicit_env in {"0", "false", "no", "off"}:
        return False
    if explicit_env in {"1", "true", "yes", "on"}:
        return True
    if remaining_turns < 4 * len(milestones):
        return False
    unique_files = {rel for ms in milestones for rel in ms.target_files}
    if len(unique_files) >= _MILESTONE_AUTO_MIN_FILES:
        return True
    if len(unique_files) < _MILESTONE_AUTO_MIN_FILES_WITH_BYTES:
        return False
    total_bytes = 0
    for rel in unique_files:
        try:
            target = PathGuard.resolve_target(workspace, rel)
            if target.is_file():
                total_bytes += target.stat().st_size
        except (OSError, ValueError):
            continue
    return total_bytes >= _MILESTONE_AUTO_MIN_BYTES


def _diff_source_hashes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(
        rel
        for rel in (set(before) | set(after))
        if before.get(rel) != after.get(rel)
    )


def _merge_milestone_results(
    milestone_results: list[dict[str, Any]],
    milestone_records: list[dict[str, Any]],
    total_milestones: int,
    *,
    authoritative_net_modified: list[str] | None = None,
    rollback_info: dict[str, Any] | None = None,
    pre_rollback_modified_files: list[str] | None = None,
    pre_rollback_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    last = milestone_results[-1]
    combined_steps: list[dict[str, Any]] = []
    for res in milestone_results:
        offset = len(combined_steps)
        for s in res.get("steps", []):
            step_dict = dict(s)
            step_dict["turn_index"] = offset + step_dict.get("turn_index", 1)
            combined_steps.append(step_dict)
    merged_telemetry: dict[str, dict[str, int]] = {}
    cmd_modified: list[str] = []
    net_modified: list[str] = []
    hard_rollbacks: list[Any] = []
    for res in milestone_results:
        merged_telemetry = _merge_phased_rule_telemetry(merged_telemetry, res.get("rule_telemetry"))
        for path in res.get("command_modified_files", []) or []:
            if path not in cmd_modified:
                cmd_modified.append(path)
        if authoritative_net_modified is None:
            for path in res.get("net_modified_files", []) or []:
                if path not in net_modified:
                    net_modified.append(path)
        hard_rollbacks.extend(res.get("hard_gate_rollbacks", []) or [])
    if authoritative_net_modified is not None:
        net_modified = list(authoritative_net_modified)
    merged = dict(last)
    merged.update({
        "steps": combined_steps,
        "turns_completed": len(combined_steps),
        "approved_actions_count": sum(int(r.get("approved_actions_count", 0)) for r in milestone_results),
        "blocked_approvals_count": sum(int(r.get("blocked_approvals_count", 0)) for r in milestone_results),
        "provider_retries": sum(int(r.get("provider_retries", 0)) for r in milestone_results),
        "sandbox_denied": any(bool(r.get("sandbox_denied", False)) for r in milestone_results),
        "unavailable_runners": sorted({
            str(item) for r in milestone_results for item in (r.get("unavailable_runners") or ())
        }),
        "command_modified_files": [] if rollback_info is not None else cmd_modified,
        "rule_telemetry": merged_telemetry,
        "milestones_total": total_milestones,
        "milestones_completed": sum(1 for r in milestone_records if r.get("status") == "completed"),
        "milestones": milestone_records,
    })
    if authoritative_net_modified is not None or net_modified or any("net_modified_files" in r for r in milestone_results):
        merged["net_modified_files"] = net_modified
    if hard_rollbacks:
        merged["hard_gate_rollbacks"] = hard_rollbacks
    if rollback_info is not None:
        merged["rollback"] = rollback_info
        merged["verifier_passed"] = False
        merged["local_verification_passed"] = False
        merged.pop("verifier_receipt", None)
    if pre_rollback_modified_files:
        merged["pre_rollback_modified_files"] = list(pre_rollback_modified_files)
    if pre_rollback_summary:
        merged["pre_rollback_summary"] = dict(pre_rollback_summary)
    return merged


def _skip_covered_milestones(
    workspace: Path,
    baseline_source_hashes: dict[str, str],
    milestones: tuple[PlanMilestone, ...],
    milestone_records: list[dict[str, Any]],
    next_idx: int,
    total: int,
) -> int:
    cur_hashes, _ = snapshot_source_observations(workspace)
    cumulative_modified = set(_diff_source_hashes(baseline_source_hashes, cur_hashes))
    while next_idx < total - 1 and all(
        strip_relative_prefix(f) in cumulative_modified for f in milestones[next_idx].target_files
    ):
        skipped = milestones[next_idx]
        milestone_records.append({
            "id": skipped.milestone_id,
            "title": skipped.title,
            "target_files": list(skipped.target_files),
            "status": "completed",
            "reason": "covered_by_prior_milestone",
            "turns_used": 0,
            "modified_files": [],
            "summary": "Skipped: all target files were already updated by prior milestone.",
        })
        next_idx += 1
    return next_idx


def _capture_milestone_rollback(
    workspace: Path,
    baseline_source_hashes: dict[str, str],
    active_snapshot: WorkspaceSnapshot,
    initial_test_bytes: dict[str, bytes],
    initial_test_hashes: dict[str, str],
) -> tuple[dict[str, Any], list[str] | None, dict[str, Any] | None]:
    pre_rb_files: list[str] | None = None
    pre_rb_summary: dict[str, Any] | None = None
    try:
        pre_hashes_now, _ = snapshot_source_observations(workspace)
        pre_rb_files = _diff_source_hashes(baseline_source_hashes, pre_hashes_now)
        pre_rb_summary = active_snapshot.capture_pre_rollback_summary()
        if not pre_rb_files:
            pre_rb_files = list(pre_rb_summary.get("modified_files") or [])
    except (OSError, ValueError):
        pass
    _restore_workspace_test_files(workspace, initial_test_bytes, initial_test_hashes)
    return active_snapshot.rollback(), pre_rb_files, pre_rb_summary


def _run_milestone_phase2(
    *,
    task: str,
    plan_summary: str,
    milestones: tuple[PlanMilestone, ...],
    workspace: Path,
    provider: Any,
    remaining_turns: int,
    phase1_step_count: int,
    phase1_inspected: list[str],
    require_modification: bool | None,
    approval_mode: str,
    execution_approval: Callable[[TerminalAction], bool] | None,
    auto_approved_for_eval: bool,
    on_step: Callable[[TerminalStep], None] | None,
    execution_scope: str,
    rollback_on_failure: bool,
    snapshot: WorkspaceSnapshot | None,
    verifier_spec: VerifierSpec | None,
    verifier_specs: tuple[VerifierSpec, ...] | None,
    sandbox_config: Any | None,
    test_command_policy: TestCommandPolicyState,
    output_recovery_state: OutputRecoveryState,
    runtime_budget: ModelRuntimeBudget | None,
    initial_unavailable_runners: set[str] | None = None,
    initial_sandbox_denied: bool = False,
) -> dict[str, Any]:
    active_snapshot = (
        snapshot
        if snapshot is not None
        else (WorkspaceSnapshot(workspace) if rollback_on_failure else None)
    )
    baseline_source_hashes, _ = snapshot_source_observations(workspace)
    initial_test_hashes, initial_test_bytes = snapshot_protected_tests(workspace)
    turns_left = remaining_turns
    step_offset = phase1_step_count
    known_unavailable = set(initial_unavailable_runners or ())
    known_sandbox_denied = bool(initial_sandbox_denied)
    milestone_results: list[dict[str, Any]] = []
    milestone_records: list[dict[str, Any]] = []
    total = len(milestones)
    idx = 0
    while idx < total and turns_left > 0:
        milestone = milestones[idx]
        remaining_count = total - idx
        is_final = remaining_count == 1
        slice_turns = (
            turns_left
            if is_final
            else max(2, min(turns_left - 2 * (remaining_count - 1), turns_left // remaining_count))
        )
        handoff_ledger = _build_milestone_handoff(workspace, milestone_records)
        ms_task = _format_milestone_task(
            task, plan_summary, milestone, idx + 1, total, handoff_ledger, is_final=is_final,
        )
        current_offset = step_offset

        def _ms_on_step(step: TerminalStep, _offset: int = current_offset) -> None:
            if on_step is not None:
                on_step(TerminalStep(
                    turn_index=_offset + step.turn_index,
                    action=step.action,
                    observation=step.observation,
                    state_code=step.state_code,
                    timestamp_ns=step.timestamp_ns,
                    evidence=step.evidence,
                ))

        ms_result = run_terminal_session(
            ms_task,
            workspace,
            provider,
            max_turns=slice_turns,
            require_modification=require_modification if is_final else False,
            approval_mode=approval_mode,
            execution_approval=execution_approval,
            auto_approved_for_eval=auto_approved_for_eval,
            on_step=_ms_on_step,
            execution_scope=execution_scope,
            rollback_on_failure=False,
            hard_gate_rollback=rollback_on_failure,
            snapshot=active_snapshot,
            phase1_inspected_files=phase1_inspected,
            verifier_spec=verifier_spec if is_final else None,
            verifier_specs=verifier_specs if is_final else None,
            sandbox_config=sandbox_config,
            test_command_policy=test_command_policy,
            output_recovery_state=output_recovery_state,
            allow_budget_extension=False,
            runtime_budget=runtime_budget,
            milestone_intermediate=(not is_final),
            baseline_source_hashes=baseline_source_hashes if is_final else None,
            turn_index_offset=step_offset,
            initial_unavailable_runners=known_unavailable,
            initial_sandbox_denied=known_sandbox_denied,
        )
        known_unavailable.update(str(x) for x in (ms_result.get("unavailable_runners") or ()))
        known_sandbox_denied = known_sandbox_denied or bool(ms_result.get("sandbox_denied", False))
        ms_steps = list(ms_result.get("steps", []))
        turns_used = len(ms_steps)
        turns_left = max(0, turns_left - turns_used)
        step_offset += turns_used
        modified = list(ms_result.get("net_modified_files") or ms_result.get("command_modified_files") or [])
        milestone_results.append(ms_result)
        milestone_records.append({
            "id": milestone.milestone_id,
            "title": milestone.title,
            "target_files": list(milestone.target_files),
            "status": ms_result.get("status", "halted"),
            "reason": ms_result.get("reason", ""),
            "turns_used": turns_used,
            "modified_files": modified,
            "summary": str(ms_result.get("explanation") or ms_result.get("reason") or "")[:240],
        })
        if is_final:
            break
        ms_status = ms_result.get("status")
        ms_reason = ms_result.get("reason", "")
        if ms_status != "completed" and ms_reason != "turn_limit_exhausted":
            break
        next_idx = _skip_covered_milestones(
            workspace, baseline_source_hashes, milestones, milestone_records, idx + 1, total,
        )
        if next_idx > idx + 1:
            idx = next_idx
            continue
        if ms_status != "completed" and ms_reason == "turn_limit_exhausted" and not modified and turns_left >= 2:
            remaining_titles = " / ".join(m.title for m in milestones[idx:])
            remaining_targets: list[str] = []
            for m in milestones[idx:]:
                for f in m.target_files:
                    if f not in remaining_targets:
                        remaining_targets.append(f)
            collapsed = PlanMilestone(
                milestone_id=f"{milestones[idx + 1].milestone_id}-final",
                title=remaining_titles[:160],
                target_files=tuple(remaining_targets[:12]),
                verification_hint=milestones[-1].verification_hint,
            )
            milestones = (*milestones[: idx + 1], collapsed)
            total = len(milestones)
        idx += 1

    final_status = milestone_results[-1].get("status", "halted")
    rollback_info: dict[str, Any] | None = None
    pre_rb_files: list[str] | None = None
    pre_rb_summary: dict[str, Any] | None = None
    if final_status != "completed" and rollback_on_failure and active_snapshot is not None:
        rollback_info, pre_rb_files, pre_rb_summary = _capture_milestone_rollback(
            workspace, baseline_source_hashes, active_snapshot, initial_test_bytes, initial_test_hashes,
        )
    final_source_hashes, _ = snapshot_source_observations(workspace)
    authoritative_net = _diff_source_hashes(baseline_source_hashes, final_source_hashes)
    return _merge_milestone_results(
        milestone_results, milestone_records, total,
        authoritative_net_modified=authoritative_net, rollback_info=rollback_info,
        pre_rollback_modified_files=pre_rb_files, pre_rollback_summary=pre_rb_summary,
    )


def _budgeted_phased_session(function: Any) -> Any:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with model_budget_scope(kwargs.get('runtime_budget'), default_requests=3 * max(1, kwargs.get('max_turns', 15))):
            return function(*args, **kwargs)
    return wrapped


def _run_phase2_dispatch(
    *,
    task: str,
    plan_summary: str,
    phase1_result: dict[str, Any],
    p1_steps: list[dict[str, Any]],
    workspace: Path,
    provider: Any,
    remaining_turns: int,
    require_modification: bool | None,
    approval_mode: str,
    execution_approval: Callable[[TerminalAction], bool] | None,
    auto_approved_for_eval: bool,
    on_step: Callable[[TerminalStep], None] | None,
    execution_scope: str,
    rollback_on_failure: bool,
    snapshot: WorkspaceSnapshot | None,
    verifier_spec: VerifierSpec | None,
    verifier_specs: tuple[VerifierSpec, ...] | None,
    sandbox_config: Any | None,
    test_command_policy: TestCommandPolicyState,
    output_recovery_state: OutputRecoveryState,
    runtime_budget: ModelRuntimeBudget | None,
) -> dict[str, Any]:
    phase1_step_count = len(p1_steps)
    phase1_inspected = _extract_phase1_inspected_impl_files(p1_steps, workspace=workspace)
    milestones = (
        extract_plan_milestones(str(phase1_result.get("explanation") or ""), workspace=workspace)
        if execution_scope != "read_only"
        else ()
    )
    p1_unavailable = set(str(x) for x in (phase1_result.get("unavailable_runners") or ()))
    p1_sandbox_denied = bool(phase1_result.get("sandbox_denied", False))
    if _should_use_milestones(milestones, workspace, remaining_turns):
        return _run_milestone_phase2(
            task=task,
            plan_summary=plan_summary,
            milestones=milestones,
            workspace=workspace,
            provider=provider,
            remaining_turns=remaining_turns,
            phase1_step_count=phase1_step_count,
            phase1_inspected=phase1_inspected,
            require_modification=require_modification,
            approval_mode=approval_mode,
            execution_approval=execution_approval,
            auto_approved_for_eval=auto_approved_for_eval,
            on_step=on_step,
            execution_scope=execution_scope,
            rollback_on_failure=rollback_on_failure,
            snapshot=snapshot,
            verifier_spec=verifier_spec,
            verifier_specs=verifier_specs,
            sandbox_config=sandbox_config,
            test_command_policy=test_command_policy,
            output_recovery_state=output_recovery_state,
            runtime_budget=runtime_budget,
            initial_unavailable_runners=p1_unavailable,
            initial_sandbox_denied=p1_sandbox_denied,
        )

    phase2_task = _format_phase2_task(task, plan_summary)

    def phase2_on_step(step: TerminalStep) -> None:
        if on_step is not None:
            on_step(TerminalStep(
                turn_index=phase1_step_count + step.turn_index,
                action=step.action,
                observation=step.observation,
                state_code=step.state_code,
                timestamp_ns=step.timestamp_ns,
                evidence=step.evidence,
            ))

    return run_terminal_session(
        phase2_task,
        workspace,
        provider,
        max_turns=remaining_turns,
        require_modification=require_modification,
        approval_mode=approval_mode,
        execution_approval=execution_approval,
        auto_approved_for_eval=auto_approved_for_eval,
        on_step=phase2_on_step,
        execution_scope=execution_scope,
        rollback_on_failure=rollback_on_failure,
        snapshot=snapshot,
        phase1_inspected_files=phase1_inspected,
        verifier_spec=verifier_spec,
        verifier_specs=verifier_specs,
        sandbox_config=sandbox_config,
        test_command_policy=test_command_policy,
        output_recovery_state=output_recovery_state,
        allow_budget_extension=False,
        runtime_budget=runtime_budget,
        turn_index_offset=phase1_step_count,
        initial_unavailable_runners=p1_unavailable,
        initial_sandbox_denied=p1_sandbox_denied,
    )


@_budgeted_phased_session
def run_phased_terminal_session(
    task: str,
    workspace: Path,
    provider: Any,
    *,
    max_turns: int = 15,
    plan_turns: int = 5,
    require_modification: bool | None = None,
    approval_mode: str = "strict",
    execution_approval: Callable[[TerminalAction], bool] | None = None,
    auto_approved_for_eval: bool = False,
    on_step: Callable[[TerminalStep], None] | None = None,
    execution_scope: str = "full_terminal",
    rollback_on_failure: bool = False,
    snapshot: WorkspaceSnapshot | None = None,
    verifier_spec: VerifierSpec | None = None,
    verifier_specs: tuple[VerifierSpec, ...] | None = None,
    sandbox_config: Any | None = None,
    runtime_budget: ModelRuntimeBudget | None = None,
) -> dict[str, Any]:
    """Runs a two-phase terminal session: Phase 1 (Plan/Investigation) -> Phase 2 (Execute/Verify)."""
    effective_max_turns = (
        resolve_adaptive_turn_budget(workspace, max_turns)
        if max_turns >= 12 and is_governance_enabled()
        else max_turns
    )
    if effective_max_turns < 4:
        return run_terminal_session(
            task,
            workspace,
            provider,
            max_turns=effective_max_turns,
            require_modification=require_modification,
            approval_mode=approval_mode,
            execution_approval=execution_approval,
            auto_approved_for_eval=auto_approved_for_eval,
            on_step=on_step,
            execution_scope=execution_scope,
            rollback_on_failure=rollback_on_failure,
            snapshot=snapshot,
            verifier_spec=verifier_spec,
            verifier_specs=verifier_specs,
            sandbox_config=sandbox_config,
            allow_budget_extension=False,
            runtime_budget=runtime_budget,
        )

    phase1_max = min(plan_turns, max(2, effective_max_turns // 3))
    phase1_task = _format_phase1_task(task, phase1_max)
    if verifier_specs:
        from onecode.kernel.terminal_acceptance import ExplicitVerifierGate

        phase1_task += '\n' + ExplicitVerifierGate(workspace, verifier_specs, sandbox_config).prompt()
    test_command_policy = TestCommandPolicyState()
    output_recovery_state = OutputRecoveryState()

    def phase1_approval(action: TerminalAction) -> bool:
        if action.action_type in {"patch", "write_file"}:
            return False
        if execution_approval is not None:
            return execution_approval(action)
        return approval_mode != "strict" or auto_approved_for_eval

    phase1_steps_recorded: list[TerminalStep] = []

    def phase1_on_step(step: TerminalStep) -> None:
        phase1_steps_recorded.append(step)
        if on_step is not None:
            on_step(step)

    from onecode.kernel.sandbox import cleanup_workspace_sandbox

    try:
        phase1_result = run_terminal_session(
            phase1_task,
            workspace,
            provider,
            max_turns=phase1_max,
            require_modification=False,
            approval_mode="strict",
            execution_approval=phase1_approval if execution_approval is not None else None,
            auto_approved_for_eval=auto_approved_for_eval or approval_mode != "strict",
            on_step=phase1_on_step,
            execution_scope="read_only",
            snapshot=snapshot,
            sandbox_config=sandbox_config,
            test_command_policy=test_command_policy,
            output_recovery_state=output_recovery_state,
            allow_budget_extension=False,
            runtime_budget=runtime_budget,
        )

        p1_reason = phase1_result.get("reason", "")
        if phase1_result.get('status') != 'completed' and p1_reason != 'turn_limit_exhausted':
            return phase1_result

        plan_summary = _extract_plan_summary(phase1_result, workspace=workspace)
        p1_steps = list(phase1_result.get("steps", []))
        remaining_turns = effective_max_turns - len(p1_steps)
        if remaining_turns < 1:
            return phase1_result

        phase2_result = _run_phase2_dispatch(
            task=task,
            plan_summary=plan_summary,
            phase1_result=phase1_result,
            p1_steps=p1_steps,
            workspace=workspace,
            provider=provider,
            remaining_turns=remaining_turns,
            require_modification=require_modification,
            approval_mode=approval_mode,
            execution_approval=execution_approval,
            auto_approved_for_eval=auto_approved_for_eval,
            on_step=on_step,
            execution_scope=execution_scope,
            rollback_on_failure=rollback_on_failure,
            snapshot=snapshot,
            verifier_spec=verifier_spec,
            verifier_specs=verifier_specs,
            sandbox_config=sandbox_config,
            test_command_policy=test_command_policy,
            output_recovery_state=output_recovery_state,
            runtime_budget=runtime_budget,
        )
        return _assemble_phased_result(
            p1_steps=p1_steps,
            phase1_result=phase1_result,
            phase2_result=phase2_result,
            plan_summary=plan_summary,
            approval_mode=approval_mode,
            auto_approved_for_eval=auto_approved_for_eval,
        )
    finally:
        cleanup_workspace_sandbox(workspace)

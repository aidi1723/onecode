"""Two-phase session orchestration for autonomous terminal exploration.

Phase 1: Investigation & Root-Cause Analysis (Plan isolation).
Phase 2: Surgical Implementation & Verification (Clean context execution).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from onecode.kernel.long_task_experiments import delivered_file_reads, phased_effort_metrics
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.symbol_locator import is_any_test_path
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
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot
from onecode.kernel.verifier import VerifierSpec
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from functools import wraps


def _format_phase1_task(task: str, plan_turns: int) -> str:
    return (
        f"[PHASE 1: INVESTIGATION & ROOT-CAUSE ANALYSIS (BUDGET: {plan_turns} TURNS)]\n\n"
        f"USER TASK:\n{task}\n\n"
        "PHASE 1 DIRECTIVES:\n"
        "1. Inspect the codebase using 'locate_symbol', 'read_file', and permitted read-only shell commands (git status, git diff, git log, git show, ls, cat, grep, rg, head, tail, wc). Runtime test execution happens in Phase 2.\n"
        "2. Locate the bug and identify the exact files, symbols, and contracts to modify.\n"
        "3. DO NOT write or modify test files (tests are immutable across all languages).\n"
        "4. Focus on diagnosis and repair strategy. Do not apply patches in Phase 1.\n"
        "5. Once your investigation is complete, submit an action_type='finish' with your detailed explanation covering:\n"
        "   - (a) Root cause explanation\n"
        "   - (b) Exact target files and functions to patch\n"
        "   - (c) Specific patch and verification plan\n"
        "Your finish explanation will be distilled and handed over to Phase 2 with a clean context."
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


def _extract_phase1_inspected_impl_files(steps: list[dict[str, Any]]) -> list[str]:
    return [path for path in _inspected_paths(steps) if not is_any_test_path(path)]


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


def _extract_plan_summary(phase1_result: dict[str, Any]) -> str:
    """Carry observed facts independently of the model's optional finish narrative."""
    explanation = (phase1_result.get("explanation") or "").strip()
    steps = phase1_result.get("steps") or []
    if not steps and not explanation:
        return "Phase 1 completed with no recorded exploration steps."
    paths = _inspected_paths(steps)
    locations = _read_locations(steps)
    sources = [locations.get(path, path) for path in paths if not is_any_test_path(path)]
    tests = [locations.get(path, path) for path in paths if is_any_test_path(path)]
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
            verified_finish=bool(phase2_result.get("verifier_receipt") and phase2_result.get("verifier_passed")
                                 and phase2_result.get("status") == "completed"),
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
    return result_dict


def _budgeted_phased_session(function: Any) -> Any:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with model_budget_scope(kwargs.get('runtime_budget'), default_requests=3 * max(1, kwargs.get('max_turns', 15))):
            return function(*args, **kwargs)
    return wrapped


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
        test_command_policy=test_command_policy,
        output_recovery_state=output_recovery_state,
        allow_budget_extension=False,
        runtime_budget=runtime_budget,
    )

    p1_reason = phase1_result.get("reason", "")
    if phase1_result.get('status') != 'completed' and p1_reason != 'turn_limit_exhausted':
        return phase1_result

    plan_summary = _extract_plan_summary(phase1_result)
    p1_steps = list(phase1_result.get("steps", []))
    phase1_step_count = len(p1_steps)
    remaining_turns = effective_max_turns - phase1_step_count

    if remaining_turns < 1:
        return phase1_result

    phase1_inspected = _extract_phase1_inspected_impl_files(p1_steps)
    phase2_task = _format_phase2_task(task, plan_summary)

    def phase2_on_step(step: TerminalStep) -> None:
        if on_step is not None:
            offset_step = TerminalStep(
                turn_index=phase1_step_count + step.turn_index,
                action=step.action,
                observation=step.observation,
                state_code=step.state_code,
                timestamp_ns=step.timestamp_ns,
                evidence=step.evidence,
            )
            on_step(offset_step)

    phase2_result = run_terminal_session(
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
    )

    return _assemble_phased_result(
        p1_steps=p1_steps,
        phase1_result=phase1_result,
        phase2_result=phase2_result,
        plan_summary=plan_summary,
        approval_mode=approval_mode,
        auto_approved_for_eval=auto_approved_for_eval,
    )

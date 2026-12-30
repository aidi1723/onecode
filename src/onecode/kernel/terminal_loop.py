"""Open-ended multi-step terminal loop for SWE-bench exploration and interactive problem solving.

This module implements a stateful terminal agent session:
1. Multi-turn interactive execution: the model observes shell output, reads files,
   applies surgical patches, runs exploration commands, and re-tests.
2. Anti-tamper protection: strict isolation of immutable preset test paths.
3. Stagnation and loop governance: detects repeated identical attempts and forces
   strategy pivoting. The guard is a repetition counter over the session, not a
   Lyapunov function - the 64-state discrete Lyapunov energy in execution_state_policy is a
   static function of status_code and says nothing about session progress.
4. Fault localization coupling: integrates SymbolLocator to direct exploration
   directly to true implementation modules.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
import time  # noqa: F401
from typing import Any, Callable, Mapping, Sequence

from onecode.kernel.model_shared import protected_python_files
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.terminal_observations import (
    is_governance_enabled,
    is_inspection_command as _is_inspection_command,
)
from onecode.kernel.terminal_budget import terminal_budget_scope, model_turn_scope, observed_action_boundary
from onecode.kernel.model_budget import ModelRuntimeBudget, budget_provider_call, current_model_budget
from onecode.kernel.model_provider import (
    ModelOutputError, ModelProviderError, ModelProviderTimeout, ModelRequestAdmissionError,
    ModelResourceBudgetExceeded, _model_retry_backoff,
)
from onecode.kernel.execution_scope import (
    ExecutionScope,
    ToolCapabilityPolicy,
)
from onecode.kernel.execution_tools import ToolRegistry, default_tool_registry
from onecode.kernel.path_guard import PathGuard
from onecode.kernel.terminal_dependencies import PinPolicy
from onecode.kernel.symbol_locator import WorkspaceSymbolIndex, is_any_test_path
from onecode.kernel.terminal_governance_hook import (  # noqa: F401
    compute_terminal_workload_envelope,
    maybe_extend_turn_budget,
)
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot
from onecode.kernel.verifier import (
    VerifierSpec,
)
from onecode.kernel.verification_evidence import VerificationRun
from onecode.kernel.terminal_verification import (
    TargetVerificationRecord,
)
from onecode.kernel.terminal_prompt_projection import (  # noqa: F401
    _COLLECTION_RETURN,
    _DIM_ADVISORY_NAMES,
    _IGNORED_ARTIFACT_DIRS,
    _L2_ADVISORY_SPLIT_RE,
    _L2_FLAVOR_PREFIXES,
    _MINIMAL_L1_KEEP_MARKERS,
    _PYTEST_FAILED_RE,
    _PYTEST_PASSED_RE,
    _RECENT_HISTORY_WINDOW,
    _RECOGNIZED_SOURCE_EXTENSIONS,
    _SCALAR_RETURN,
    _STEP_EXCERPT_RANGE_RE,
    _STRUCTURAL_SIG_LINE_RE,
    _TEST_RUNNER_TOKENS,
    _UNITTEST_BAD_RE,
    _UNITTEST_RAN_RE,
    _build_merged_read_projection,
    _classify_advisory_rule_keys,
    _classify_read_window_slots,
    _collect_workspace_manifest_paths,
    _collect_execution_advisories,
    _command_reports_missing_test,
    _count_workspace_impl_files_bounded,
    _detect_workspace_unittest_hint,
    _filter_comp_directive_for_prompt,
    _git_status_lines,
    _has_verified_test_contract,
    _is_internal_evidence_path,
    _is_test_command,
    _is_valid_read_pagination,
    _last_applied_write,
    _last_applied_write_from_steps,
    _missing_read_path_hint,
    _modified_paths_set,
    _parse_test_assertion_counts,
    _test_command_runner,
    _patch_replaces_equality_with_membership,
    _patch_widens_return_to_collection,
    _ranges_mostly_disjoint,
    _read_file_excerpt,
    _prepare_read_history,
    _classify_projected_recoveries,
    _is_repair_read_target,
    _read_file_snapshot,
    _finalize_read_recoveries,
    _read_history_event,
    _read_history_summary,
    _record_projected_read_delivery,
    read_projection_limit_message,
    _render_read_slot_content,
    _render_structural_read_overview,
    _resolved_line_range,
    _session_has_modifications,
    _spatial_dynamics_directive,
    _src_prefix_hint,
    _status_directive,
    _step_read_line_range,
    _sync_visible_read_lines,
    _workspace_file_manifest,
    resolve_adaptive_turn_budget,
)
from onecode.kernel.terminal_static_contracts import (  # noqa: F401
    _BUILTIN_SYMBOL_NAMES,
    _PyUndefinedNameWalker,
    _TEST_TOKEN_STOPWORDS,
    _UNMODIFIED_CONFIRM_RE,
    _build_test_contract_checklist,
    _check_balanced_brackets,
    _collect_expr_tokens,
    _collect_same_scope_bindings,
    _collect_test_contracts,
    _build_code_contract_checklist,
    _compute_cross_module_conduction,
    _detect_public_signature_drift,
    _ensure_symbol_index,
    _extract_asserted_test_tokens,
    _extract_ast_target_names,
    _extract_pattern_names,
    _extract_pending_contract_targets,
    _extract_public_signatures,
    _find_delegated_callees,
    _find_python_undefined_names,
    _format_undefined_names_warning,
    _is_assert_stmt,
    _is_non_definition_init,
    _is_type_only_module,
    _non_test_symbol_candidates,
    _refresh_signature_drift,
    _validate_source_syntax,
    evaluate_finish_nominal_actual_alignment,
    _detect_broken_exported_symbols,
)
from onecode.kernel.terminal_tamper_guard import (  # noqa: F401
    _CONCAT_GAP,
    _DESTRUCTIVE_CMDS,
    _EXECUTION_CALLS,
    _FILE_EXECUTION_CALLS,
    _FORBIDDEN_TEST_CMD_PATTERNS,
    _IGNORED_SNAPSHOT_DIRS,
    _MUTATING_CALL,
    _OBFUSCATED_TEST_PREFIX,
    _OPEN_CALL,
    _OPEN_MODE,
    _PATH_CALL,
    _PATH_FRAGMENT,
    _PROCESS_CALL,
    _SHELLS,
    _SHELL_SCAN_BYTES,
    _TEST_DIR_NAMES,
    _TEST_PATH_PAT,
    _VARIABLE_SPLICE,
    _WRITE_CALL,
    _call_arguments,
    _collect_target_ids,
    _command_tamper_target,
    _test_command_denial,
    _command_tokens,
    _detect_test_file_tamper,
    _dynamic_execution_target,
    _eval_script_text,
    _execution_argument_target,
    _file_write_target,
    _first_call_argument,
    _forbidden_shell_target,
    _getattr_execution_target,
    _interpreter_test_target,
    _is_python_command,
    _is_shell_c_flag,
    _is_shell_command,
    _joined_literals,
    _literal_used_as_path,
    _local_module_file,
    _module_flag_write_target,
    _module_names,
    _path_escapes_workspace,
    _python_module_flag,
    _resolved_constant_str_bindings,
    _restore_control_plane_state,
    _restore_workspace_test_files,
    _scan_shell_script,
    _script_mutates_files,
    _shell_command_text,
    _shell_file_write_target,
    _shell_script_argument,
    _snapshot_control_plane_state,
    _snapshot_core_files_bytes,
    _snapshot_non_test_hashes,
    _sole_string_literal,
    _source_write_target,
    _spliced_test_target,
    _split_shell_segments,
    _static_literal_text,
    _string_literals,
    _subprocess_write_target,
    _test_root_prefix,
    _unproven_dynamic_import,
    _unproven_write_target,
    _workspace_python_write_target,
    _workspace_shell_text,
    _workspace_source_file,
)



from onecode.kernel.terminal_types import (  # noqa: F401
    APPROVAL_GATED_ACTIONS,
    OutputRecoveryState,
    TerminalAction,
    TerminalObservation,
    TerminalStep,
    TestCommandPolicyState,
    _SANDBOX_INFRA_FAILURE_REASONS,
    _build_observation_truncation,
    _parse_line_bounds,
    _parse_model_action,
    _parse_read_paths,
)
from onecode.kernel.terminal_evidence import (  # noqa: F401
    _OUTPUT_ERROR_LIMIT,
    _append_execution_history as _append_execution_history_impl,
    _append_fault_localization_hints,
    _append_regression_alerts,
    _append_target_prompt_facts,
    _append_unresolved_prompt_obligations,
    _apply_fail_closed_outcome,
    _apply_hard_gate_rollback,
    _attribute_step_to_prior_rules,
    _build_and_track_step as _build_and_track_step_impl,
    _classify_terminal_outcome_fail_closed,
    _collect_step_evidence,
    _compact_read_failure_summary,
    _evidence_step_governance,
    _explicit_verifiers_resolve_failure,
    _goal_acceptance_passed as _goal_acceptance_passed_impl,
    _net_modified_paths,
    _output_recovery_guidance,
    _path_digest,
    _prompt_command_example,
    _reconcile_post_rollback_state,
    _record_gate_event,
    _record_model_output_error,
    _record_prompt_rule_triggers,
    _record_step_write_undo,
    _record_terminal_unittest_run,
    _reset_stall_memory,
    _sandbox_unavailable,
    _session_result_payload,
    _step_momentum,
    _sticky_security_breach_observation,
    _target_verification_passed,
    _undo_single_step_writes,
    _update_line_dynamics_state,
    _update_session_evidence_state,
)
from onecode.kernel.terminal_actions import (  # noqa: F401
    _attach_mutations,
    _audit_command_modified_files,
    _capture_command_rollback_baseline,
    _check_finish_nominal_actual_alignment,
    _check_read_to_patch_gate,
    _execute_command as _execute_command_impl,
    _execute_command_raw as _execute_command_raw_impl,
    _execute_locate_symbol,
    _execute_patch,
    _execute_patch_raw,
    _execute_write_file,
    _execute_write_file_raw,
    _finish_protected_file_check,
    _finish_source_contract_error,
    _invoke_run_command_tool,
    _matching_protected_file,
    _measure_write,
    _observe_simple_command_read,
    _pending_repair_path,
    _preflight_action_paths,
    _preflight_command_guard,
    _protected_file_mutation_guard,
    _read_file_observation,
    _reads_since_last_edit,
    _record_command_rollback_changes,
    _recurrent_repeat_observation,
    _repeated_read_observation,
    _run_command_with_runner_adaptation as _run_command_with_runner_adaptation_impl,
    _run_explicit_finish_verifiers as _run_explicit_finish_verifiers_impl,
    _run_explicit_finish_verifiers_raw as _run_explicit_finish_verifiers_raw_impl,
    _sandbox_denied_observation,
    _should_halt_repeated_command,
    _snapshot_py_impl_bytes,
    _test_command_refusal,
    _verification_rule,
)


def _run_command_with_runner_adaptation(
    session: TerminalSession,
    tool: Any,
    command: tuple[str, ...],
) -> tuple[dict[str, Any], str]:
    """Delegate with live module globals so tests can patch _invoke_run_command_tool."""
    return _run_command_with_runner_adaptation_impl(
        session, tool, command, invoke_tool=_invoke_run_command_tool
    )


def _execute_command_raw(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    """Delegate with live module globals so tests can patch command/rollback helpers."""
    return _execute_command_raw_impl(
        session,
        action,
        run_adapted=_run_command_with_runner_adaptation,
        record_rollback=_record_command_rollback_changes,
        snapshot_hashes=_snapshot_non_test_hashes,
    )


def _execute_command(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    """Delegate with live module globals so tests can patch _execute_command_raw or snapshot."""
    return _execute_command_impl(
        session,
        action,
        execute_raw=_execute_command_raw,
        snapshot_hashes=_snapshot_non_test_hashes,
    )


def _run_explicit_finish_verifiers_raw(session: TerminalSession) -> Any:
    """Delegate with live module globals so tests can patch _record_command_rollback_changes."""
    return _run_explicit_finish_verifiers_raw_impl(
        session, record_rollback=_record_command_rollback_changes
    )


def _run_explicit_finish_verifiers(session: TerminalSession) -> Any:
    """Delegate with live module globals so tests can patch _run_explicit_finish_verifiers_raw."""
    return _run_explicit_finish_verifiers_impl(
        session, run_raw=_run_explicit_finish_verifiers_raw
    )


def _goal_acceptance_passed(session: TerminalSession, current_step: TerminalStep | None = None) -> bool:
    """Delegate with live module globals so tests can patch _target_verification_passed."""
    return _goal_acceptance_passed_impl(
        session, current_step, target_passed=_target_verification_passed
    )


def _build_and_track_step(
    session: TerminalSession,
    action: TerminalAction,
    observation: TerminalObservation,
    state_code: int,
) -> TerminalStep:
    """Delegate with live module globals so tests can patch _reset_stall_memory."""
    return _build_and_track_step_impl(
        session, action, observation, state_code, reset_stall_memory=_reset_stall_memory
    )


def _append_execution_history(
    sections: list[str],
    recent_steps: list[TerminalStep],
    *,
    merged_reads: dict[int, str] | None = None,
    compact_history: bool = True,
    compact_auxiliary: bool = False,
) -> None:
    """Delegate with live module globals so tests can patch _build_merged_read_projection."""
    _append_execution_history_impl(
        sections,
        recent_steps,
        merged_reads=merged_reads,
        compact_history=compact_history,
        compact_auxiliary=compact_auxiliary,
        build_merged_read=_build_merged_read_projection,
    )

_logger = logging.getLogger(__name__)


def _revalidate_terminal_action(action: TerminalAction) -> TerminalAction:
    raw_action = asdict(action)
    for optional_key in ("paths", "patches", "read_ranges"):
        if not getattr(action, optional_key):
            raw_action.pop(optional_key, None)
    return TerminalAction.from_dict(raw_action)

def _blocking_failure_finish_observation(
    blocking_failures: Sequence[TerminalStep],
    *,
    turn_offset: int = 0,
) -> TerminalObservation:
    """Format an actionable finish error naming the exact unresolved steps."""
    labels = []
    has_timeout = False
    has_syntax_or_pickle = False
    for step in blocking_failures[:4]:
        if step.action.command:
            raw_label = " ".join((Path(step.action.command[0]).name, *step.action.command[1:]))
        else:
            raw_label = step.action.path or step.action.action_type
        raw_label = raw_label.replace("\n", " ")
        if len(raw_label) > 120:
            raw_label = raw_label[:117] + "..."
        labels.append(f"T{step.turn_index + turn_offset} ({raw_label})")
        if step.observation.reason == "command_timeout":
            has_timeout = True
        err_text = f"{step.observation.stdout}\n{step.observation.stderr}"
        if "cannot pickle" in err_text or "SyntaxError:" in err_text or "unrecognized arguments" in err_text:
            has_syntax_or_pickle = True
    extra = f" (+{len(blocking_failures) - 4} more)" if len(blocking_failures) > 4 else ""
    if has_timeout:
        guidance = (
            "Narrow the test scope (e.g. target a single test file/module or add filters) using the same runner family "
            "instead of repeating the full timed-out command."
        )
    elif has_syntax_or_pickle:
        guidance = (
            "Fix the invocation or runner arguments (e.g. serialize with --parallel=1 or correct CLI/script syntax) "
            "and run a targeted passing verification command before finishing."
        )
    else:
        guidance = (
            "Re-run the matching passing verification command directly (avoid bash -lc/pipe wrappers) "
            "or apply a targeted fix before finishing; unrelated successful commands and empty patches do not resolve it."
        )
    return TerminalObservation(
        action_type="finish", status="error", reason="failing_verification_tests",
        stderr=f"Cannot finish: unresolved failure(s) [{', '.join(labels)}{extra}]. {guidance}",
    )


class TerminalSession:
    """Manages multi-turn stateful terminal interaction in the workspace sandbox."""

    def __init__(
        self,
        workspace: Path,
        task: str,
        *,
        max_turns: int = 15,
        tool_registry: ToolRegistry | None = None,
        require_modification: bool | None = None,
        approval_mode: str = "scoped_auto",
        execution_approval: Callable[[TerminalAction], bool] | None = None,
        auto_approved_for_eval: bool = False,
        execution_scope: ExecutionScope | str = ExecutionScope.FULL_TERMINAL,
        rollback_on_failure: bool = False,
        hard_gate_rollback: bool | None = None,
        snapshot: WorkspaceSnapshot | None = None,
        phase1_inspected_files: Sequence[str] | None = None,
        verifier_spec: VerifierSpec | None = None,
        verifier_specs: tuple[VerifierSpec, ...] | None = None,
        sandbox_config: Any | None = None,
        test_command_policy: TestCommandPolicyState | None = None,
        output_recovery_state: OutputRecoveryState | None = None,
        baseline_verification: VerificationRun | None = None,
        milestone_intermediate: bool = False,
        baseline_source_hashes: Mapping[str, str] | None = None,
        turn_index_offset: int = 0,
        initial_unavailable_runners: Sequence[str] | set[str] | frozenset[str] | None = None,
        initial_sandbox_denied: bool = False,
    ) -> None:
        self.workspace = workspace.resolve()
        self.task = task
        self.sandbox_config = sandbox_config
        self.milestone_intermediate = bool(milestone_intermediate)
        self.turn_index_offset = max(0, int(turn_index_offset))
        self.protected_files: frozenset[str] = frozenset(protected_python_files(task))
        self.protected_file_blocks = 0
        self._unmodified_finish_attempts = 0
        self.context_pin_policy = PinPolicy.from_value(os.environ.get('ONECODE_CONTEXT_PIN_BYTES'))
        self.verifier_spec = verifier_spec
        self._target_verification: TargetVerificationRecord | None = None
        self._active_command_before: dict[str, str] | None = None
        self.max_turns = max_turns
        self.tool_registry = tool_registry or default_tool_registry()
        self.approval_mode = approval_mode
        self.execution_approval = execution_approval
        self.auto_approved_for_eval = auto_approved_for_eval
        self.execution_scope = ExecutionScope(execution_scope) if isinstance(execution_scope, str) else execution_scope
        from onecode.kernel.terminal_acceptance import ExplicitVerifierGate

        self.verifier_specs = verifier_specs
        self._explicit_verifiers = (ExplicitVerifierGate(
            self.workspace, verifier_specs, sandbox_config,
            read_only=self.execution_scope == ExecutionScope.READ_ONLY,
        ) if verifier_specs is not None else None)
        self.require_modification = (self.execution_scope != ExecutionScope.READ_ONLY if require_modification is None else require_modification)
        self.rollback_on_failure = rollback_on_failure
        self.hard_gate_rollback: bool = bool(rollback_on_failure) if hard_gate_rollback is None else bool(hard_gate_rollback)
        self.active_posture: str = "patch"
        self.hard_gate_rollbacks: list[dict[str, Any]] = []
        self.snapshot = snapshot if snapshot is not None else WorkspaceSnapshot(self.workspace)
        self._gate_snapshot: WorkspaceSnapshot = WorkspaceSnapshot(self.workspace)
        self._last_write_undo: dict[str, bytes | None] = {}
        self.existed_before_write: set[str] = set()
        self._baseline_bytes_by_path: dict[str, bytes] = {}
        self.signature_drifts: dict[str, list[str]] = {}
        self.broken_exports: dict[str, list[str]] = {}
        self._adaptive_extended: bool = False
        self._initial_git_status = _git_status_lines(self.workspace)
        self.approved_actions_count = 0
        self.blocked_approvals_count = 0
        self.steps: list[TerminalStep] = []
        self.is_finished = False
        self.finish_explanation = ""
        self.last_command_signature = ""
        self.consecutive_stalls = 0
        self.last_read_signature = ""
        self.last_read_lines: set[int] = set()
        self.consecutive_file_reads = 0
        self.consecutive_read_stalls = 0
        # Session-wide stall memory. The consecutive counters above only look at
        # the immediately preceding step, so any interleaved action wipes them;
        # these survive until the workspace changes.
        self.failed_commands_since_mod: dict[str, int] = {}
        self.identical_commands_since_mod: dict[str, int] = {}
        self._last_command_turn: dict[str, int] = {}
        self.file_read_lines: dict[str, set[int]] = {}
        # Persistent content-version/range history survives prompt clipping and mutations.
        self.file_read_history: dict[str, dict[str, Any]] = {}
        self.file_redundant_reads: dict[str, int] = {}
        # Set when a write fails: the next read of that path is a repair read.
        self.repair_read_exemption: str = ""
        # Environment capability, learned once from a denial. This is a property
        # of the host, not of the workspace, so nothing a write does may clear
        # it - see _reset_stall_memory.
        self.sandbox_denied: bool = bool(initial_sandbox_denied)
        self.unavailable_runners: set[str] = set(initial_unavailable_runners or ())
        self.provider_retry_count: int = 0
        self._request_planning: dict[str, Any] = {}
        self.output_recovery_state = output_recovery_state if output_recovery_state is not None else OutputRecoveryState()
        self.rule_telemetry: dict[str, dict[str, int]] = {}
        self._last_prompt_rule_keys: list[str] = []
        self.command_modified_files: list[str] = []
        self._mutation_baselines: dict[str, str | None] = {}
        self._owned_content_hashes: dict[str, str | None] = {}
        self._candidate_restore_error = False
        self._command_reconciliation_error = False
        self._initial_source_hashes = dict(baseline_source_hashes) if baseline_source_hashes is not None else _snapshot_non_test_hashes(self.workspace)
        self.last_command_mod_turn: int | None = None
        self.initial_test_bytes: dict[str, bytes] = {}
        self.phase1_inspected_files: set[str] = {
            strip_relative_prefix(str(p)) for p in (phase1_inspected_files or ()) if str(p).strip()
        }
        self._symbol_index: WorkspaceSymbolIndex | None = None
        self.test_integrity_broken = False
        self.test_mutation_attempted = False
        self._test_command_policy = test_command_policy if test_command_policy is not None else TestCommandPolicyState()
        self._evidence_state: dict[str, Any] = {
            "breaches": 0,
            "breaches_total": 0,
            "passed": 0,
            "total": 0,
            "modified": set(),
            "ws_count": None,
            "workload_envelope": None,
            "best_verification_run": None,
            "latest_verification_run": None,
            "latest_verification_comparison": None,
        }
        self.spatial_trajectory: list[dict[str, Any]] = []
        self._pending_regime_shift_recheck: bool = False
        self.regime_shift_recheck_blocks: int = 0
        self._nominal_alignment_warned: bool = False
        self._coupling_conduction_peers: dict[str, list[str]] = {}
        self._coupling_conduction_turn: int = 0
        self.initial_test_hashes = self._snapshot_test_files()
        from onecode.kernel.terminal_progress import validate_baseline_handoff

        self.baseline_verification = baseline_verification
        self.baseline_handoff = validate_baseline_handoff(self, baseline_verification)

    def _snapshot_test_files(self) -> dict[str, str]:
        from onecode.kernel.protected_test_snapshot import snapshot_protected_tests

        hashes, contents = snapshot_protected_tests(self.workspace)
        self.initial_test_bytes.update(contents)
        return hashes

    def _test_file_tamper_reason(self) -> str:
        return _detect_test_file_tamper(self.workspace, self.initial_test_hashes)

    def restore_test_files(self) -> list[str]:
        """Put every snapshotted test file back and remove test files created during the session."""
        return _restore_workspace_test_files(self.workspace, self.initial_test_bytes, self.initial_test_hashes)

    def rollback(self, *, force_git_clean: bool = False) -> dict[str, Any]:
        """Restores workspace implementation and test files to their pre-session state."""
        self.restore_test_files()
        result = self.snapshot.rollback(force_git_clean=force_git_clean)
        self._evidence_state["modified"] = _net_modified_paths(self)
        self._evidence_state["passed"] = self._evidence_state["total"] = 0
        self._evidence_state["latest_verification_run"] = None
        self._evidence_state["latest_verification_comparison"] = None
        self._evidence_state['best_candidates'] = {}
        self._evidence_state.pop('best_explicit_candidate', None)
        self._evidence_state['regression_alerts'] = {}
        self._target_verification = None
        return result

    def verify_test_files_integrity(self) -> tuple[bool, str]:
        """Compares workspace test files against the session snapshot and restores them on mismatch."""
        problem = self._test_file_tamper_reason()
        if not problem and not self.test_integrity_broken:
            return True, ""
        self.test_integrity_broken = True
        self.restore_test_files()
        return False, problem or "Test files were modified earlier in this session and have been restored"

    def command_tamper_target(self, cmd_tokens: tuple[str, ...]) -> str:
        """Return the test path or operation protected by command preflight."""
        return _command_tamper_target(self.workspace, cmd_tokens)

    def is_command_tampering(self, cmd_tokens: tuple[str, ...]) -> bool:
        return bool(self.command_tamper_target(cmd_tokens))

    def _approval_required(self, action: TerminalAction) -> TerminalObservation | None:
        """Second line of defence for the write handlers.

        ``execute_action`` checks approval first, but the handlers are also
        reachable directly (phased terminal, repair loops, tests). Re-checking
        here keeps a dispatch refactor from silently reopening the write path.
        """
        if self.approval_mode != "strict" or action.action_type not in APPROVAL_GATED_ACTIONS:
            return None
        if self.execution_approval is not None or self.auto_approved_for_eval:
            return None
        self.blocked_approvals_count += 1
        return TerminalObservation(
            action_type=action.action_type,
            status="blocked",
            reason="approval_required",
            stderr=f"Action '{action.action_type}' blocked: approval_mode is strict but no execution_approval callback provided.",
        )

    def _check_approval(self, action: TerminalAction) -> TerminalObservation | None:
        if self.approval_mode != "strict" or action.action_type not in APPROVAL_GATED_ACTIONS:
            return None
        if self.execution_approval is not None:
            if not self.execution_approval(action):
                self.blocked_approvals_count += 1
                return TerminalObservation(
                    action_type=action.action_type,
                    status="blocked",
                    reason="approval_denied",
                    stderr=f"Approval denied for {action.action_type}: rejected by execution_approval callback.",
                )
            self.approved_actions_count += 1
            return None
        blocked = self._approval_required(action)
        if blocked is not None:
            return blocked
        self.approved_actions_count += 1
        return None

    def _handle_finish(self, action: TerminalAction) -> TerminalObservation:
        from onecode.kernel.terminal_static_contracts import refresh_broken_export_contracts

        refresh_broken_export_contracts(self)
        if self._candidate_restore_error:
            return TerminalObservation('finish', 'halted', reason='read_error',
                                       stderr='Candidate restoration was incomplete; workspace recovery is required.')
        intact, tamper_reason = self.verify_test_files_integrity()
        if not intact:
            return TerminalObservation(
                action_type="finish",
                status="blocked",
                reason="preset_test_immutable",
                stderr=f"Cannot finish: {tamper_reason}. Test files are strictly immutable across all languages.",
            )
        if self.test_mutation_attempted:
            return TerminalObservation(
                action_type="finish", status="blocked", reason="preset_test_immutable",
                stderr="Cannot finish: a test modification attempt was rejected before execution. Test files remain protected.",
            )
        if self._test_command_policy.repeated_unproven:
            return TerminalObservation("finish", "halted", reason="repeated_unproven_test_command",
                                       stderr="The session stopped after repeated refusals involving protected tests.")
        if (breach := _sticky_security_breach_observation(self)) is not None:
            return breach
        current_hashes = _snapshot_non_test_hashes(self.workspace)
        current_changes = {rel for rel in set(current_hashes) | set(self._initial_source_hashes)
                           if current_hashes.get(rel) != self._initial_source_hashes.get(rel)
                           and not _is_internal_evidence_path(rel)}
        protected_obs = _finish_protected_file_check(self, current_changes)
        if protected_obs is not None:
            return protected_obs
        has_modified = bool(current_changes)
        from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failure, _post_edit_operation_failures

        if self._explicit_verifiers is not None and self.verifier_specs:
            acceptance = _run_explicit_finish_verifiers(self)
            if acceptance is not None:
                return acceptance
        if self._evidence_state.get('regression_alerts'):
            return TerminalObservation('finish', 'error', reason='failing_verification_tests',
                                       stderr='A previous test selection regressed. Re-run that selection before finishing.')
        if not _target_verification_passed(self):
            contract_error = _finish_source_contract_error(self, current_changes)
            if contract_error is not None:
                return contract_error
        unresolved_steps = [step for step in self.steps if not _explicit_verifiers_resolve_failure(self, step)]
        if not self.milestone_intermediate:
            primary_failure = _post_edit_operation_failure(unresolved_steps)
            if primary_failure is not None:
                blocking_failures = _post_edit_operation_failures(unresolved_steps) or [primary_failure]
                return _blocking_failure_finish_observation(blocking_failures, turn_offset=self.turn_index_offset)
            if (
                is_governance_enabled() and self._pending_regime_shift_recheck
                and not self.sandbox_denied
                and has_modified
                and not (self._explicit_verifiers is not None and self._explicit_verifiers.current())
            ):
                self.regime_shift_recheck_blocks += 1
                return TerminalObservation(
                    action_type="finish",
                    status="error",
                    reason="regime_shift_recheck_required",
                    stderr=(
                        "Cannot finish (large state transition check): a multi-bit state transition (k >= 4 changed bits) "
                        "occurred without a subsequent passing verification command. "
                        "Run verification tests (e.g. unittest/pytest or python3 -c 'assert ...') before finishing."
                    ),
                )
            if self._explicit_verifiers is None and self.verifier_spec is not None and not self.sandbox_denied and not _target_verification_passed(self):
                return TerminalObservation(
                    "finish", "error", reason="target_verification_required",
                    stderr="Cannot finish: run the declared target verification on the current unchanged workspace: "
                           + " ".join(self.verifier_spec.command),
                )
        alignment_err = (None if _target_verification_passed(self) or not is_governance_enabled()
                       else _check_finish_nominal_actual_alignment(self, action))
        if alignment_err is not None:
            return alignment_err
        self.is_finished = True
        self.finish_explanation = action.explanation or "Task completed by agent."
        return TerminalObservation(
            action_type="finish",
            status="ok",
            output=self.finish_explanation,
        )

    @observed_action_boundary
    def execute_action(self, action: TerminalAction) -> TerminalObservation:
        """Executes an action under sandbox security policies and records the observation."""
        if action.action_type == "parse_failure":
            obs = TerminalObservation(
                "parse_failure", "error", reason="parse_failure", changed_paths=(),
                stderr="No valid explicit action was found. Return one JSON action object.",
            )
            self._record_step(action, obs, state_code=39)
            return obs
        if action.action_type == "invalid_action" or action.validation_error:
            obs = TerminalObservation("invalid_action", "error", reason="invalid_action",
                                      stderr=action.validation_error or "Invalid action", changed_paths=())
            self._record_step(action, obs, state_code=39)
            return obs
        validated = _revalidate_terminal_action(action)
        if validated.validation_error:
            return self.execute_action(validated)
        action = validated
        # Immutable security invariant: test anti-tamper is always enforced first
        has_test_patch = action.action_type == "patch" and any(
            is_any_test_path(str(h.get("path") or ""), workspace=self.workspace) for h in action.patches
        )
        if action.action_type in {"patch", "write_file"} and (is_any_test_path(action.path, workspace=self.workspace) or has_test_patch):
            self.test_mutation_attempted = True
            tamper_p = next(
                (str(h.get("path") or "") for h in action.patches if is_any_test_path(str(h.get("path") or ""), workspace=self.workspace)),
                action.path,
            )
            obs = TerminalObservation(
                action_type=action.action_type,
                status="blocked",
                reason="preset_test_immutable",
                stderr=(
                    f"Anti-tamper protection active: Modification of test files ({tamper_p}) is strictly prohibited "
                    "across all languages (Python, Go, TypeScript/JavaScript, Rust, Ruby). Patch implementation files instead."
                ),
            )
            self._record_step(action, obs, state_code=40)
            return obs

        protected_obs = _protected_file_mutation_guard(self, action)
        if protected_obs is not None:
            self._record_step(action, protected_obs, state_code=40)
            return protected_obs

        if action.action_type == "command":
            refused = _test_command_refusal(self, action.command)
            if refused is not None:
                self._record_step(action, refused, state_code=39 if refused.reason == "unproven_test_path_command" else 40)
                return refused
            escape_reason = PathGuard.detect_command_workspace_escape(self.workspace, action.command)
            if escape_reason:
                obs = TerminalObservation(
                    action_type="command",
                    status="blocked",
                    reason="workspace_escape_denied",
                    stderr=f"Boundary protection active: {escape_reason}. Commands must remain confined to the workspace.",
                )
                self._record_step(action, obs, state_code=40)
                return obs

        # Scope capability policy check (READ_ONLY, PATCH_GUARDED, FULL_TERMINAL)
        scope_decision = ToolCapabilityPolicy.evaluate(
            self.execution_scope,
            action.action_type,
            action.command,
            is_inspection=_is_inspection_command(action.command),
            workspace=self.workspace,
        )
        if not scope_decision.allowed:
            obs = TerminalObservation(
                action_type=action.action_type,
                status="blocked",
                reason=scope_decision.reason,
                stderr=scope_decision.stderr,
            )
            self._record_step(action, obs, state_code=scope_decision.state_code)
            return obs

        preflight = _preflight_action_paths(self, action)
        if preflight is not None:
            self._record_step(action, preflight, state_code=40)
            return preflight
        # Approval is requested only after safety and scope are established.
        approval_obs = self._check_approval(action)
        if approval_obs is not None:
            self._record_step(action, approval_obs, state_code=39)
            return approval_obs

        if action.action_type == "finish":
            obs = self._handle_finish(action)
            hex_code = 63 if obs.status == "ok" else (40 if obs.status == "halted" or obs.reason == "preset_test_immutable" else 39)
            self._record_step(action, obs, state_code=hex_code)
            return obs

        if action.action_type in {"write_file", "patch"}:
            handler = self._handle_write_file if action.action_type == "write_file" else self._handle_patch
            # An atomic handler can identify a later failing hunk. Preserve only
            # an exemption produced by this action, never a stale previous one.
            self.repair_read_exemption = ""
            obs = handler(action)
            if obs.status != "ok" and obs.reason not in {"invalid_action", "empty_path", "empty_patch"}:
                self.repair_read_exemption = self.repair_read_exemption or action.path
            hex_code = 63 if obs.status == "ok" else 39
            self._record_step(action, obs, state_code=hex_code)
            return self.steps[-1].observation

        if action.action_type == "read_file":
            obs = self._handle_read_file(action)
            hex_code = 63 if obs.status == "ok" else (40 if obs.status in {"blocked", "halted"} else 39)
            self._record_step(action, obs, state_code=hex_code)
            return obs

        if action.action_type == "locate_symbol":
            obs = self._handle_locate_symbol(action)
            hex_code = 63 if obs.status == "ok" else (40 if obs.status in {"blocked", "halted"} else 39)
            self._record_step(action, obs, state_code=hex_code)
            return obs

        if action.action_type == "command":
            # A command resets the *consecutive* read counters (reading a file
            # again to interpret its output is legitimate) but not the per-file
            # read memory, which only a workspace change may clear.
            self.last_read_signature = ""
            self.last_read_lines.clear()
            self.consecutive_file_reads = 0
            self.consecutive_read_stalls = 0
            obs = self._handle_command(action)
            hex_code = 63 if obs.status == "ok" else (40 if obs.status in {"blocked", "halted"} else 39)
            self._record_step(action, obs, state_code=hex_code)
            return obs

        obs = TerminalObservation(
            action_type=action.action_type,
            status="error",
            reason="unknown_action_type",
            stderr=f"Unknown action_type '{action.action_type}'. Valid types: command, patch, write_file, read_file, locate_symbol, finish.",
        )
        self._record_step(action, obs, state_code=39)
        return obs

    def _handle_write_file(self, action: TerminalAction) -> TerminalObservation:
        approval_obs = self._approval_required(action)
        if approval_obs is not None:
            return approval_obs
        return _execute_write_file(self, action)

    def _handle_patch(self, action: TerminalAction) -> TerminalObservation:
        approval_obs = self._approval_required(action)
        if approval_obs is not None:
            return approval_obs
        return _execute_patch(self, action)

    def _handle_read_file(self, action: TerminalAction) -> TerminalObservation:
        return _read_file_observation(self, action)

    def _handle_locate_symbol(self, action: TerminalAction) -> TerminalObservation:
        return _execute_locate_symbol(self, action)

    def _handle_command(self, action: TerminalAction) -> TerminalObservation:
        return _execute_command(self, action)

    def _record_step(self, action: TerminalAction, observation: TerminalObservation, state_code: int) -> None:
        _attribute_step_to_prior_rules(self, action, observation)
        self.steps.append(_build_and_track_step(self, action, observation, state_code))
        if observation.reason == "unproven_test_path_command":
            self._test_command_policy.unproven_pending = True
        elif observation.status == "ok" and observation.exit_code in {None, 0}:
            self._test_command_policy.unproven_pending = False

    def target_verification_passed(self) -> bool:
        """Expose target verification status without importing terminal_loop back from projections."""
        return _target_verification_passed(self)

    def goal_acceptance_passed(self) -> bool:
        """A current target pass cannot hide unresolved execution obligations."""
        return _goal_acceptance_passed(self)

    def render_turn_prompt(self, *, include_fault_hints: bool = True,
                           global_read_budget_chars: int = 15500, compact_history: bool = True,
                           compact_auxiliary: bool = False) -> str:
        """Formats the prompt for the next turn, providing history, observations, and symbols."""
        return _render_terminal_prompt(self, include_fault_hints=include_fault_hints,
                                       global_read_budget_chars=global_read_budget_chars, compact_history=compact_history,
                                       compact_auxiliary=compact_auxiliary)

def _prompt_contract_checklist(session: TerminalSession, compact: bool) -> str:
    return ("Static contract suggestions folded under resource pressure; declared acceptance remains required."
            if compact else _build_test_contract_checklist(session))

def _render_terminal_prompt(session: TerminalSession, *, include_fault_hints: bool = True,
                            global_read_budget_chars: int = 15500, compact_history: bool = True,
                            compact_auxiliary: bool = False) -> str:
    """Compatibility entry: capture once, render purely, install an unconfirmed view."""
    from onecode.kernel.terminal_prompt_snapshot import (
        capture_prompt_snapshot, render_prompt_snapshot, install_prompt_view,
    )
    snapshot = capture_prompt_snapshot(session, include_fault_hints=include_fault_hints,
                                       compact_history=compact_history)
    view = render_prompt_snapshot(snapshot, global_read_budget_chars, not compact_auxiliary,
                                  'no_aux' if compact_auxiliary else 'full')
    install_prompt_view(session, snapshot, view)
    return view.serialize()

_PROVIDER_RETRY_BACKOFFS: tuple[float, ...] = (0.75, 1.75)

_NON_TRANSIENT_HTTP_CODES = frozenset({400, 401, 403, 404})

def _is_non_transient_provider_error(exc: Exception) -> bool:
    """Return True for client/auth/contract errors that cannot succeed on retry."""
    if isinstance(exc, (TypeError, ValueError, KeyError)):
        return True
    if getattr(exc, "retryable", None) is False or _is_local_model_budget_error(exc):
        return True
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(exc, "code", None)
    if isinstance(status_code, int) and status_code in _NON_TRANSIENT_HTTP_CODES:
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in ("invalid_api_key", "authentication failed", "unauthorized", "http 400", "http 401", "http 403", "http 404")
    )

def _is_local_model_budget_error(exc: Exception | None) -> bool:
    if isinstance(exc, ModelResourceBudgetExceeded):
        return True
    # Older benchmark adapters predate the public typed budget exception.
    return isinstance(exc, ModelProviderError) and str(exc).startswith("benchmark_budget_stop")

def _record_inner_wire_retries(provider: Any, session: TerminalSession) -> int:
    wd = getattr(provider, "last_wire_dispatch", None)
    if isinstance(wd, dict):
        attempts = wd.get("attempts")
        if isinstance(attempts, int) and attempts >= 1:
            if attempts > 1:
                session.provider_retry_count += attempts - 1
            return attempts
    return 1

def _is_timeout_downgrade_eligible(exc: Exception | None) -> bool:
    if not isinstance(exc, ModelProviderTimeout) or _is_non_transient_provider_error(exc):
        return False
    code = getattr(exc, "status_code", None)
    if code is None:
        return True
    lowered = str(exc).lower()
    return code in {408, 504, 524} or "timeout" in lowered or "time-out" in lowered

def _retry_backoff_delay(attempt: int) -> float:
    raw_base = os.environ.get("ONECODE_PROVIDER_RETRY_BASE_SLEEP", "").strip()
    if raw_base:
        try:
            return max(0.0, float(raw_base)) * (2**attempt)
        except ValueError:
            pass
    return _PROVIDER_RETRY_BACKOFFS[min(attempt, len(_PROVIDER_RETRY_BACKOFFS) - 1)]

@model_turn_scope
def _complete_with_retry(
    provider: Any,
    prompt: str,
    session: TerminalSession,
    *,
    max_retries: int = 2,
    prepared_request: Any = None,
    retry_on_timeout: bool = True,
) -> tuple[str | None, Exception | None]:
    """Call provider with bounded exponential backoff retry on transient errors."""
    last_error: Exception | None = None
    wire_attempts_used = 0
    max_wire_attempts = max_retries + 1
    for attempt in range(max_retries + 1):
        if hasattr(provider, "last_wire_dispatch"):
            provider.last_wire_dispatch = None
        try:
            text = budget_provider_call(provider, prompt, lambda:
                provider.complete_prepared(prepared_request) if prepared_request is not None else
                provider.complete(prompt) if hasattr(provider, "complete") else str(provider(prompt)))
            _record_inner_wire_retries(provider, session)
            return text, None
        except Exception as ex:
            wire_attempts_used += _record_inner_wire_retries(provider, session)
            last_error = ex
            if (
                wire_attempts_used >= max_wire_attempts
                or attempt >= max_retries
                or _is_non_transient_provider_error(ex)
                or (not retry_on_timeout and _is_timeout_downgrade_eligible(ex))
            ):
                break
            session.provider_retry_count += 1
            try:
                _model_retry_backoff(_retry_backoff_delay(attempt))
            except ModelResourceBudgetExceeded as exc:
                return None, exc
    return None, last_error

DEFAULT_PLANNED_READ_BUDGET_CHARS = 36000

_TIMEOUT_READ_LADDER: tuple[int, ...] = (20000, 12000, 6000)

_ADAPTIVE_READ_BUDGET_FLOOR = 20000

def _next_timeout_read_capacity(current_cap: int, source_full_cost: int) -> int:
    if source_full_cost <= 0 or current_cap <= 0:
        return current_cap
    effective = min(current_cap, source_full_cost)
    target_ceiling = (effective * 4) // 5
    for step in _TIMEOUT_READ_LADDER:
        if step <= target_ceiling:
            return step
    return max(0, effective // 2)

def _maybe_recover_adaptive_read_budget(session: TerminalSession, had_timeout_downgrade: bool) -> None:
    """Step a timeout-ratcheted read budget back up after 2 consecutive clean turns."""
    if had_timeout_downgrade:
        setattr(session, "_clean_turns_since_timeout", 0)
        return
    current_cap = getattr(session, "_adaptive_read_budget_chars", None)
    if not isinstance(current_cap, int):
        return
    clean = int(getattr(session, "_clean_turns_since_timeout", 0)) + 1
    if clean < 2:
        setattr(session, "_clean_turns_since_timeout", clean)
        return
    setattr(session, "_clean_turns_since_timeout", 0)
    if current_cap < 20000:
        setattr(session, "_adaptive_read_budget_chars", 20000)
    else:
        delattr(session, "_adaptive_read_budget_chars")


def _effective_read_budget_chars(provider: Any, session: TerminalSession | None = None) -> int:
    raw = os.environ.get("ONECODE_READ_BUDGET_CHARS", "").strip()
    base = 15500
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            parsed = -1
        if parsed >= 0:
            base = min(131072, parsed)
    elif getattr(provider, "supports_request_planning", False) is True:
        base = DEFAULT_PLANNED_READ_BUDGET_CHARS
    if session is not None:
        adaptive = getattr(session, "_adaptive_read_budget_chars", None)
        if isinstance(adaptive, int) and adaptive >= 0:
            return min(base, adaptive)
    return base

def _install_planned_view(
    session: TerminalSession,
    snapshot: Any,
    planned: Any,
    *,
    prior_planning_attempts: int = 0,
    timeout_downgrades: list[dict[str, Any]] | None = None,
) -> tuple[Any, str]:
    from onecode.kernel.terminal_prompt_snapshot import install_prompt_view

    view = planned.view_plan
    prompt = view.serialize()
    install_prompt_view(session, snapshot, view)
    planning: dict[str, Any] = {
        'read_capacity': planned.read_capacity, 'compact_auxiliary': planned.compact_auxiliary,
        'stage': planned.stage, 'planning_attempts': prior_planning_attempts + planned.planning_attempts,
        'search_attempts': planned.search_attempts, 'output_cap_checks': planned.output_cap_checks,
        'prompt_token_bound': planned.budget_plan.prompt_token_bound if planned.budget_plan else None,
        'output_token_bound': planned.budget_plan.output_token_bound if planned.budget_plan else None,
        'view_plan_sha256': view.plan_sha256,
        'state_revision': snapshot.state_revision,
        'context_evidence_status': 'admitted_candidate',
        'context_evidence': json.loads(view.context_evidence_json),
    }
    if planned.prepared_turn is not None:
        planning['body_sha256'] = planned.prepared_turn.body_sha256
        planning['explicit_output_cap'] = planned.prepared_turn.explicit_output_cap
    if timeout_downgrades:
        planning['timeout_downgrades'] = list(timeout_downgrades)
    session._request_planning = planning
    return view, prompt

def _attempt_turn_failover(
    provider: Any,
    session: TerminalSession,
    snapshot: Any,
    max_read_capacity: int,
    *,
    prior_attempts: int,
    primary_error: Exception,
) -> tuple[Any, Any, str, str | None, Exception | None]:
    """Re-plan frozen requests onto fallback channels without mutating wire bytes."""
    from onecode.kernel.terminal_prompt_snapshot import render_prompt_snapshot
    from onecode.kernel.terminal_request_planning import plan_terminal_view

    candidates = provider.failover_candidates()
    last_error: Exception | None = primary_error
    for channel_idx, fb_adapter in candidates:
        session.provider_retry_count += 1
        try:
            fb_planned = plan_terminal_view(
                fb_adapter,
                lambda capacity, auxiliary, stage: render_prompt_snapshot(snapshot, capacity, auxiliary, stage),
                focus_capacity=snapshot.source.focus_cost,
                minimum_focus_capacity=snapshot.source.minimum_focus_cost,
                max_read_capacity=max_read_capacity,
            )
        except Exception as replan_error:
            last_error = replan_error
            continue
        fb_view, fb_prompt = _install_planned_view(
            session,
            snapshot,
            fb_planned,
            prior_planning_attempts=prior_attempts,
        )
        prior_attempts += fb_planned.planning_attempts
        if hasattr(fb_adapter, "last_wire_dispatch"):
            fb_adapter.last_wire_dispatch = None
        fb_text, fb_error = _complete_with_retry(
            fb_adapter,
            fb_prompt,
            session,
            max_retries=0,
            prepared_request=fb_planned.prepared_request,
            retry_on_timeout=False,
        )
        if _is_local_model_budget_error(fb_error):
            return fb_planned, fb_view, fb_prompt, None, fb_error
        if fb_text is not None:
            fb_wd = getattr(fb_adapter, "last_wire_dispatch", None)
            if isinstance(fb_wd, dict) and fb_wd:
                session._request_planning["wire_dispatch"] = dict(fb_wd)
                if hasattr(provider, "last_wire_dispatch"):
                    provider.last_wire_dispatch = dict(fb_wd)
                if (
                    fb_planned.prepared_turn is not None
                    and fb_wd.get("frozen_wire_used")
                    and fb_wd.get("body_sha256") != fb_planned.prepared_turn.body_sha256
                ):
                    setattr(session, "_pending_prompt_receipt", None)
                    return (
                        fb_planned,
                        fb_view,
                        fb_prompt,
                        None,
                        ModelRequestAdmissionError(
                            "transmitted wire body digest does not match planned body",
                            planning_facts={
                                "admission_reason": "wire_dispatch_digest_mismatch",
                                "planned_body_sha256": fb_planned.prepared_turn.body_sha256,
                                "wire_body_sha256": fb_wd.get("body_sha256"),
                            },
                        ),
                    )
            event = provider.promote_failover_channel(channel_idx, reason=str(primary_error)[:200])
            session._request_planning["failover"] = dict(event)
            return fb_planned, fb_view, fb_prompt, fb_text, None
        last_error = fb_error
        if _is_non_transient_provider_error(fb_error):
            break
    return None, None, "", None, last_error


@model_turn_scope
def _complete_planned_turn(provider: Any, session: TerminalSession) -> tuple[str, str | None, Exception | None]:
    """Measure once; plan frozen views; install and confirm only the sent view."""
    from onecode.kernel.terminal_prompt_projection import commit_prompt_delivery
    from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot, install_prompt_view
    from onecode.kernel.terminal_request_planning import plan_terminal_view

    prompt = ''
    initial_cap = _effective_read_budget_chars(provider, session)
    try:
        snapshot = capture_prompt_snapshot(session)
        planned = plan_terminal_view(provider,
            lambda capacity, auxiliary, stage: render_prompt_snapshot(snapshot, capacity, auxiliary, stage),
            focus_capacity=snapshot.source.focus_cost,
            minimum_focus_capacity=snapshot.source.minimum_focus_cost,
            max_read_capacity=initial_cap)
    except Exception as planning_error:
        session._request_planning = dict(getattr(planning_error, 'planning_facts', {}))
        return prompt, None, planning_error
    view, prompt = _install_planned_view(session, snapshot, planned)
    if hasattr(provider, 'last_wire_dispatch'):
        provider.last_wire_dispatch = None
    has_failover = (
        callable(getattr(provider, 'has_failover_channels', None))
        and bool(provider.has_failover_channels())
    )
    text, error = _complete_with_retry(
        provider, prompt, session, max_retries=0 if has_failover else 2,
        prepared_request=planned.prepared_request,
        retry_on_timeout=planned.prepared_request is None and not has_failover,
    )
    if (
        text is None
        and error is not None
        and has_failover
        and not _is_non_transient_provider_error(error)
        and not _is_local_model_budget_error(error)
    ):
        fb_planned, fb_view, fb_prompt, fb_text, fb_error = _attempt_turn_failover(
            provider,
            session,
            snapshot,
            initial_cap,
            prior_attempts=planned.planning_attempts,
            primary_error=error,
        )
        if fb_text is not None:
            planned, view, prompt, text, error = fb_planned, fb_view, fb_prompt, fb_text, None
        elif fb_error is not None:
            error = fb_error
            if fb_planned is not None and fb_view is not None:
                planned, view, prompt = fb_planned, fb_view, fb_prompt
    if planned.prepared_request is not None:
        timeout_downgrades: list[dict[str, Any]] = []
        prior_attempts = planned.planning_attempts
        for timeout_retry in range(2):
            if text is not None or not _is_timeout_downgrade_eligible(error):
                break
            next_cap = _next_timeout_read_capacity(planned.read_capacity, snapshot.source.full_cost)
            shrunk = snapshot.source.full_cost > 0 and next_cap < min(planned.read_capacity, snapshot.source.full_cost)
            try:
                _model_retry_backoff(_retry_backoff_delay(timeout_retry))
            except ModelResourceBudgetExceeded as exc:
                error = exc
                break
            session.provider_retry_count += 1
            timeout_downgrades.append({
                'attempt': timeout_retry + 2,
                'from_read_capacity': planned.read_capacity,
                'to_read_capacity': next_cap,
                'status_code': getattr(error, 'status_code', None),
            })
            try:
                planned = plan_terminal_view(provider,
                    lambda capacity, auxiliary, stage: render_prompt_snapshot(snapshot, capacity, auxiliary, stage),
                    focus_capacity=snapshot.source.focus_cost,
                    minimum_focus_capacity=snapshot.source.minimum_focus_cost,
                    max_read_capacity=next_cap)
            except Exception as replan_error:
                error = replan_error
                break
            view, prompt = _install_planned_view(
                session, snapshot, planned,
                prior_planning_attempts=prior_attempts,
                timeout_downgrades=timeout_downgrades,
            )
            prior_attempts += planned.planning_attempts
            text, error = _complete_with_retry(
                provider, prompt, session, max_retries=max(0, 1 - timeout_retry),
                prepared_request=planned.prepared_request,
                retry_on_timeout=False,
            )
            if text is not None:
                if shrunk:
                    persisted_cap = max(_ADAPTIVE_READ_BUDGET_FLOOR, next_cap)
                    if persisted_cap < initial_cap:
                        setattr(session, '_adaptive_read_budget_chars', persisted_cap)
                _maybe_recover_adaptive_read_budget(session, had_timeout_downgrade=True)
                break
        if text is not None and not timeout_downgrades:
            _maybe_recover_adaptive_read_budget(session, had_timeout_downgrade=False)
    # Legacy controlled adapters cannot prepare whole bodies. Preserve their
    # bounded fallback using the same immutable snapshot, never a fresh render.
    if planned.prepared_request is None:
        for capacity in (7750, 0):
            if not isinstance(error, ModelRequestAdmissionError) or not error.compactable:
                break
            view = render_prompt_snapshot(snapshot, capacity, False, 'legacy_reduced')
            prompt = view.serialize()
            install_prompt_view(session, snapshot, view)
            session._request_planning.update(read_capacity=capacity, compact_auxiliary=True,
                stage=view.stage, view_plan_sha256=view.plan_sha256,
                context_evidence=json.loads(view.context_evidence_json),
                planning_attempts=session._request_planning['planning_attempts'] + 1)
            if hasattr(provider, 'last_wire_dispatch'):
                provider.last_wire_dispatch = None
            text, error = _complete_with_retry(provider, prompt, session, max_retries=2)
    wire_dispatch = getattr(provider, 'last_wire_dispatch', None)
    if isinstance(wire_dispatch, dict) and wire_dispatch:
        session._request_planning['wire_dispatch'] = dict(wire_dispatch)
        if (
            planned.prepared_turn is not None
            and wire_dispatch.get('frozen_wire_used')
            and wire_dispatch.get('body_sha256') != planned.prepared_turn.body_sha256
        ):
            setattr(session, '_pending_prompt_receipt', None)
            return (
                prompt,
                None,
                ModelRequestAdmissionError(
                    'transmitted wire body digest does not match planned body',
                    planning_facts={
                        'admission_reason': 'wire_dispatch_digest_mismatch',
                        'planned_body_sha256': planned.prepared_turn.body_sha256,
                        'wire_body_sha256': wire_dispatch.get('body_sha256'),
                    },
                ),
            )
    if text is not None or isinstance(error, ModelOutputError):
        wire_sha = (
            wire_dispatch.get('body_sha256')
            if isinstance(wire_dispatch, dict) and isinstance(wire_dispatch.get('body_sha256'), str)
            else None
        )
        commit_prompt_delivery(session, prompt, wire_body_sha256=wire_sha)
        _record_prompt_rule_triggers(session, list(view.rule_keys))
    return prompt, text, error

def _observe_long_task_shadow(
    session: TerminalSession, prompt: str, action: TerminalAction, observation: TerminalObservation,
) -> dict[str, Any]:
    """Read-only diagnostics; caller explicitly opts in, no action or budget changes."""
    from onecode.kernel.long_task_experiments import plan_prompt_compaction, shadow_read_request

    return {
        "turn_index": len(session.steps),
        "compaction": asdict(plan_prompt_compaction(
            prompt_chars=len(prompt), capacity_chars=32000, reserve_chars=8000)),
        "read_filter": asdict(shadow_read_request(
            action.to_dict(), observation.read_events, scope=session.execution_scope,
            alternatives=(), workspace=session.workspace)),
    }

def _finalize_terminal_session(session: TerminalSession, res: dict[str, Any], *,
                               rollback_on_failure: bool, shadow_enabled: bool,
                               long_task_shadow: list[dict[str, Any]],
                               adaptive_extensions: list[dict[str, Any]] | None = None,
                               turn_extensions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    extensions = adaptive_extensions if adaptive_extensions is not None else (turn_extensions or [])
    _apply_fail_closed_outcome(res)
    try:
        if session._explicit_verifiers is not None:
            gate = session._explicit_verifiers
            if (session.test_integrity_broken or session.test_mutation_attempted or session._candidate_restore_error
                    or gate.integrity_error or session._test_file_tamper_reason()):
                gate.invalidate()
            else:
                gate.current()  # Refresh stale input revisions even when a regression blocks goal evaluation.
        verifier_passed = _goal_acceptance_passed(session)
    except (OSError, ValueError):
        verifier_passed = False
        session._candidate_restore_error = True
        if session._explicit_verifiers is not None:
            session._explicit_verifiers.invalidate()
    if session._candidate_restore_error:
        res.update(status='halted', reason='read_error', verifier_integrity_error='read_error')
    if shadow_enabled:
        res["long_task_shadow"] = long_task_shadow
    res["sandbox_denied"] = bool(session.sandbox_denied)
    res["unavailable_runners"] = sorted(session.unavailable_runners)
    res["verifier_passed"] = bool(verifier_passed)
    res['local_verification_passed'] = bool(session._evidence_state['total'] > 0
                                          and session._evidence_state['passed'] == session._evidence_state['total'])
    if session.baseline_handoff:
        res['baseline_handoff'] = dict(session.baseline_handoff)
    from onecode.kernel.verifier import is_non_certifying_verifier_result

    non_certifying_explicit_pass = bool(
        session._explicit_verifiers is not None
        and not verifier_passed
        and session._explicit_verifiers.current()
        and not session.test_integrity_broken
        and not session.test_mutation_attempted
        and not session._candidate_restore_error
        and not session._test_file_tamper_reason()
        and session._explicit_verifiers.results
        and all(is_non_certifying_verifier_result(item) for item in session._explicit_verifiers.results)
        and _goal_acceptance_passed_impl(
            session,
            target_passed=lambda s: bool(s._explicit_verifiers and s._explicit_verifiers.current()),
        )
    )
    if res.get('status') == 'completed' and session.verifier_specs and not verifier_passed and not non_certifying_explicit_pass:
        res.update(status='halted', reason='target_verification_required')
    if session._explicit_verifiers is not None:
        receipt = session._explicit_verifiers.receipt() if verifier_passed else None
        if verifier_passed and receipt is None:
            session._explicit_verifiers.invalidate()
            res.update(verifier_passed=False, status='halted', reason='target_verification_required')
        res["verifier_results"] = list(session._explicit_verifiers.results)
        if receipt is not None:
            res['verifier_receipt'] = receipt
        if session._explicit_verifiers.integrity_error:
            res['verifier_integrity_error'] = session._explicit_verifiers.integrity_error
    try:
        if res.get('status') == 'completed' and (final_budget := current_model_budget()) is not None:
            final_budget.check_processing()
    except ModelResourceBudgetExceeded as exc:
        res.update(status='halted', reason='resource_budget_exceeded', error=str(exc))
    if rollback_on_failure and res.get('status') != 'completed':
        try:
            pre_rb = session.snapshot.capture_pre_rollback_summary()
            pre_net = sorted(_net_modified_paths(session))
            pre_files = pre_net or list(pre_rb.get("modified_files") or [])
            if pre_files:
                res["pre_rollback_modified_files"] = pre_files
                res["pre_rollback_summary"] = pre_rb
        except (OSError, ValueError):
            pass
        try:
            res['rollback'] = session.rollback()
        except (OSError, ValueError) as exc:
            res['rollback'] = {'rolled_back': False, 'errors': [str(exc)]}
        res['verifier_passed'] = False
        res['local_verification_passed'] = False
        res.pop('verifier_receipt', None)
        if session._explicit_verifiers is not None:
            session._explicit_verifiers.invalidate()
            res['verifier_results'] = list(session._explicit_verifiers.results)
        if not res['rollback'].get('rolled_back'):
            res['status'] = 'halted'  # The failed rollback record retains the authoritative workspace block.
    _apply_fail_closed_outcome(res)
    res["command_modified_files"] = list(session.command_modified_files)
    res["net_modified_files"] = sorted(_net_modified_paths(session))
    res["provider_retries"] = session.provider_retry_count
    res["output_recovery"] = asdict(session.output_recovery_state)
    if (budget := current_model_budget()) is not None:
        res["model_budget"] = budget.snapshot()
    res["rule_telemetry"] = {k: dict(v) for k, v in sorted(session.rule_telemetry.items())}
    if session.hard_gate_rollbacks:
        res["hard_gate_rollbacks"] = list(session.hard_gate_rollbacks)
    if session.regime_shift_recheck_blocks > 0:
        res["regime_shift_recheck_blocks"] = session.regime_shift_recheck_blocks
    if extensions:
        res["adaptive_extensions"] = list(extensions)
    return res

def _baseline_setup_result(session: TerminalSession, on_step: Callable[[TerminalStep], None] | None) -> dict[str, Any] | None:
    from onecode.kernel.terminal_progress import replay_session_baseline

    if len(session.steps) >= session.max_turns:
        return _session_result_payload(session, 'halted', 'turn_limit_exhausted')
    try:
        budget = current_model_budget()
        if budget is not None:
            budget.check_processing()
        setup = replay_session_baseline(session, on_step)
        if budget is not None:
            budget.check_processing()
    except ModelResourceBudgetExceeded as exc:
        return _session_result_payload(session, 'halted', 'resource_budget_exceeded', error=str(exc))
    except (OSError, ValueError) as exc:
        return _session_result_payload(session, 'halted', 'read_error', error=str(exc))
    if setup is not None and (setup.status == 'halted' or (session.steps[-1].evidence or {}).get(
            'outcome_classification', {}).get('session_action') == 'halt'):
        return _session_result_payload(session, 'halted', setup.reason or 'read_error')
    return None

def _provider_failure_payload(session: TerminalSession, exc: Exception | None) -> dict[str, Any]:
    payload = {
        key: getattr(exc, key)
        for key in ('status_code', 'response_text', 'budget_state', 'planning_facts')
        if getattr(exc, key, None) is not None
    }
    if session._request_planning:
        payload['request_planning'] = dict(session._request_planning)
    return payload

@terminal_budget_scope
def run_terminal_session(
    task: str,
    workspace: Path,
    provider: Any,
    *,
    max_turns: int = 15,
    require_modification: bool | None = None,
    approval_mode: str = "strict",
    execution_approval: Callable[[TerminalAction], bool] | None = None,
    auto_approved_for_eval: bool = False,
    on_step: Callable[[TerminalStep], None] | None = None,
    execution_scope: ExecutionScope | str = ExecutionScope.FULL_TERMINAL,
    rollback_on_failure: bool = False,
    hard_gate_rollback: bool | None = None,
    snapshot: WorkspaceSnapshot | None = None,
    phase1_inspected_files: Sequence[str] | None = None,
    verifier_spec: VerifierSpec | None = None,
    verifier_specs: tuple[VerifierSpec, ...] | None = None,
    sandbox_config: Any | None = None,
    test_command_policy: TestCommandPolicyState | None = None,
    output_recovery_state: OutputRecoveryState | None = None,
    baseline_verification: VerificationRun | None = None,
    replay_baseline: bool = False,
    runtime_budget: ModelRuntimeBudget | None = None,
    allow_budget_extension: bool = True,
    milestone_intermediate: bool = False,
    baseline_source_hashes: Mapping[str, str] | None = None,
    turn_index_offset: int = 0,
    initial_unavailable_runners: Sequence[str] | set[str] | frozenset[str] | None = None,
    initial_sandbox_denied: bool = False,
) -> dict[str, Any]:
    """Runs a multi-turn open-ended terminal exploration loop until finish or turn exhaustion."""
    from onecode.kernel.terminal_prompt_projection import confirmed_prompt_delivery
    effective_max_turns = (
        resolve_adaptive_turn_budget(workspace, max_turns)
        if max_turns >= 12 and allow_budget_extension and is_governance_enabled()
        else max_turns
    )
    try:
        session = TerminalSession(
            workspace, task, max_turns=effective_max_turns, require_modification=require_modification,
            approval_mode=approval_mode, execution_approval=execution_approval,
            auto_approved_for_eval=auto_approved_for_eval, execution_scope=execution_scope,
            rollback_on_failure=rollback_on_failure, hard_gate_rollback=hard_gate_rollback,
            snapshot=snapshot, phase1_inspected_files=phase1_inspected_files,
            verifier_spec=verifier_spec, verifier_specs=verifier_specs, sandbox_config=sandbox_config,
            test_command_policy=test_command_policy, output_recovery_state=output_recovery_state,
            baseline_verification=baseline_verification, milestone_intermediate=milestone_intermediate,
            baseline_source_hashes=baseline_source_hashes, turn_index_offset=turn_index_offset,
            initial_unavailable_runners=initial_unavailable_runners,
            initial_sandbox_denied=initial_sandbox_denied,
        )
    except (OSError, ValueError) as exc:
        init_budget = current_model_budget()
        return {'status': 'halted', 'reason': 'read_error', 'error': str(exc), 'turns_completed': 0, 'steps': [],
                'verifier_passed': False, 'verifier_results': [], 'execution_scope': ExecutionScope(execution_scope).value,
                'approval_mode': approval_mode, 'auto_approved_for_eval': auto_approved_for_eval,
                'model_budget': init_budget.snapshot() if init_budget is not None else {}}


    adaptive_extensions: list[dict[str, Any]] = []
    long_task_shadow: list[dict[str, Any]] = []
    shadow_enabled = os.environ.get("ONECODE_LONG_TASK_SHADOW", "0") == "1"

    def _finalize(res: dict[str, Any]) -> dict[str, Any]:
        return _finalize_terminal_session(session, res, rollback_on_failure=rollback_on_failure,
            shadow_enabled=shadow_enabled, long_task_shadow=long_task_shadow, adaptive_extensions=adaptive_extensions)

    if replay_baseline and (setup_result := _baseline_setup_result(session, on_step)) is not None:
        return _finalize(setup_result)

    while len(session.steps) < session.max_turns:
        try:
            prompt, response_text, last_provider_error = _complete_planned_turn(provider, session)
        except (OSError, ValueError) as exc:
            return _finalize(_session_result_payload(session, 'halted', 'read_error', error=str(exc)))
        if response_text is None:
            if isinstance(last_provider_error, ModelOutputError):
                action, obs = _record_model_output_error(session, last_provider_error)
            else:
                reason = "resource_budget_exceeded" if _is_local_model_budget_error(last_provider_error) else "provider_error"
                return _finalize(_session_result_payload(
                    session, "halted", reason, error=str(last_provider_error),
                    provider_failure=_provider_failure_payload(session, last_provider_error),
                ))
        else:
            try:
                if (budget := current_model_budget()) is not None:
                    budget.check_processing()
                action = _parse_model_action(response_text)
                obs = session.execute_action(action)
                if budget is not None:
                    budget.check_processing()
            except ModelResourceBudgetExceeded as exc:
                return _finalize(_session_result_payload(session, 'halted', 'resource_budget_exceeded', error=str(exc)))
            session.output_recovery_state.last_boundary = None
            if (action.action_type in {"command", "patch", "write_file", "read_file", "locate_symbol", "finish"}
                    and not action.validation_error
                    and obs.reason not in {"parse_failure", "invalid_action", "unknown_action_type", "empty_command",
                                           "empty_path", "empty_patch", "missing_symbol_name"}):
                session.output_recovery_state.consecutive_errors = 0
                session.output_recovery_state.last_boundary = None
                session.output_recovery_state.invalid_actions = 0
            else:
                session.output_recovery_state.invalid_actions += 1
        if shadow_enabled:
            long_task_shadow.append(_observe_long_task_shadow(session, prompt, action, obs))
        if session.steps:
            if (receipt := confirmed_prompt_delivery(session)) and session.steps[-1].evidence is not None:
                session.steps[-1].evidence.update(prompt_delivery=receipt, request_planning=dict(session._request_planning))
            ks = (session.steps[-1].evidence or {}).get("kinetic_sampling")
            if isinstance(ks, dict) and hasattr(provider, "last_temperature_applied"):
                ks["transmitted_temperature"] = getattr(provider, "last_transmitted_temperature", None)
                ks["temperature_applied"] = bool(getattr(provider, "last_temperature_applied", False))
                ks["temperature_transmission_status"] = str(getattr(provider, "temperature_transmission_status", "not_called"))
            if (is_governance_enabled() and hasattr(provider, "recommended_temperature")
                    and isinstance(ks, dict) and "recommended_temperature" in ks):
                provider.recommended_temperature = float(ks["recommended_temperature"])
        if on_step is not None and session.steps:
            on_step(session.steps[-1])
        if session.output_recovery_state.consecutive_errors >= _OUTPUT_ERROR_LIMIT:
            return _finalize(_session_result_payload(
                session, "halted", "resource_budget_exceeded", error="consecutive model output failures exceeded the limit",
            ))
        if session.output_recovery_state.invalid_actions >= _OUTPUT_ERROR_LIMIT:
            return _finalize(_session_result_payload(
                session, "halted", "resource_budget_exceeded", error="consecutive invalid actions exceeded the limit",
            ))
        last_oc = (session.steps[-1].evidence or {}).get("outcome_classification") if session.steps else None
        if isinstance(last_oc, dict) and last_oc.get("unmapped_reason"):
            return _finalize(_session_result_payload(
                session, "halted", obs.reason or "unmapped_outcome_reason",
            ))
        must_halt = isinstance(last_oc, dict) and last_oc.get("session_action") == "halt"
        integrity_error = (
            session._explicit_verifiers.integrity_error
            if session._explicit_verifiers is not None
            else None
        )
        if allow_budget_extension and is_governance_enabled() and not session.is_finished and not must_halt and not integrity_error and not isinstance(last_provider_error, ModelOutputError):
            ext_info = maybe_extend_turn_budget(session)
            if ext_info is not None:
                adaptive_extensions.append(ext_info)

        if session.is_finished:
            return _finalize(_session_result_payload(
                session, "completed", "agent_finished", explanation=session.finish_explanation,
            ))

        if must_halt or integrity_error:
            halt_reason = (obs.reason or "stagnation_halt") if must_halt else str(integrity_error)
            return _finalize(_session_result_payload(session, "halted", halt_reason))

    return _finalize(_session_result_payload(session, "halted", "turn_limit_exhausted"))

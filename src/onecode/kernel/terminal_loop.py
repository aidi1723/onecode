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

from dataclasses import asdict, dataclass, field, replace
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import shlex
import time
from typing import Any, Callable, Mapping, Sequence

from onecode.kernel.execution_state_policy import (
    STEP_RECOVERABLE_TOOL_REASONS,
    classify_outcome_checked,
    transition_for_state,
)
from onecode.kernel.model_shared import protected_python_files
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.terminal_observations import (
    GUARD_AND_ENV_DENIAL_REASONS,
    is_governance_enabled,
    is_inspection_command as _is_inspection_command,
    is_pytest_invocation,
    is_unavailable_pytest_observation,
    is_unavailable_pytest_pipeline_observation,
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
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.terminal_applied_source import AppliedPatchSource, capture_committed_writes, build_applied_sources
from onecode.kernel.terminal_dependencies import PinPolicy
from onecode.kernel.terminal_declared_evidence import append_declared_evidence
from onecode.kernel.symbol_locator import SymbolLocator, WorkspaceSymbolIndex, is_any_test_path
from onecode.kernel.terminal_governance_hook import (
    compute_terminal_workload_envelope,
    maybe_extend_turn_budget,
)
from onecode.kernel.command_signature import normalize_command_signature
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot
from onecode.kernel.verifier import (
    VerifierSpec,
    guarded_unittest_command,
    guarded_unittest_progress,
    logical_unittest_command,
    unittest_completion_matches,
)
from onecode.kernel.verification_evidence import VerificationRun
from onecode.kernel.terminal_verification import (
    TargetVerificationRecord,
    format_failure_output,
    record_target_verification,
    target_verification_is_current,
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
from onecode.kernel.terminal_batch_actions import (
    execute_atomic_multi_patch,
    execute_batch_read_observation,
    format_patch_failure_detail,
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


@dataclass(frozen=True)
class TerminalAction:
    """An action emitted by the agent model during a terminal turn."""
    action_type: str  # "command", "patch", "read_file", "write_file", "finish"
    command: tuple[str, ...] = field(default_factory=tuple)
    path: str = ""
    search_block: str = ""
    replace_block: str = ""
    content: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    explanation: str = ""
    paths: tuple[str, ...] = field(default_factory=tuple)
    patches: tuple[dict[str, str], ...] = field(default_factory=tuple)
    validation_error: str = ""
    read_ranges: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"action_type": self.action_type}
        if self.command:
            data["command"] = list(self.command)
        if self.path:
            data["path"] = self.path
        if len(self.paths) > 1:
            data["paths"] = list(self.paths)
        if self.read_ranges:
            data["read_ranges"] = [dict(r) for r in self.read_ranges]
        if self.patches:
            data["patches"] = [dict(p) for p in self.patches]
        if self.search_block:
            data["search_block"] = self.search_block
        if self.replace_block or (self.action_type == "patch" and self.search_block):
            data["replace_block"] = self.replace_block
        if self.content is not None:
            data["content"] = self.content
        if self.start_line is not None:
            data["start_line"] = self.start_line
        if self.end_line is not None:
            data["end_line"] = self.end_line
        if self.explanation:
            data["explanation"] = self.explanation
        if self.validation_error:
            data["validation_error"] = self.validation_error
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TerminalAction:
        action_type = str(data.get("action_type") or data.get("action") or "finish").strip().lower()
        if action_type in {"write_file", "write_text", "create_file"}:
            action_type = "write_file"
        elif action_type in {"locate_symbol", "find_symbol", "symbol", "find_definition"}:
            action_type = "locate_symbol"
        raw_cmd = data.get("command", data.get("cmd", data.get("argv", [])))
        if raw_cmd is None and action_type != 'command':
            raw_cmd = []
        if not isinstance(raw_cmd, (str, list, tuple)):
            return cls("invalid_action", validation_error="command must be an argument list or command string")
        cmd = raw_cmd
        if isinstance(cmd, str):
            try:
                cmd = shlex.split(cmd)
            except ValueError as exc:
                return cls("invalid_action", validation_error=f"invalid command quoting: {exc}")
        elif not isinstance(cmd, (list, tuple)):
            cmd = []

        content = data["content"] if "content" in data else data.get("text")
        target_path = str(data.get("path") or data.get("symbol") or data.get("name") or "").strip()

        def reject(message: str) -> TerminalAction:
            return cls("invalid_action", validation_error=message)

        if action_type == "write_file" and "content" not in data and "text" not in data:
            return reject("write_file requires explicit content or text (empty string is allowed)")
        for key in ("path", "search_block", "replace_block", "content", "text"):
            used_fields = {"command": set(), "finish": set(), "read_file": {"path"},
                           "locate_symbol": {"path"}, "write_file": {"path", "content", "text"},
                           "patch": {"path", "search_block", "replace_block"}}.get(action_type, set())
            if data.get(key) is None and key not in used_fields:
                continue
            if key in data and not isinstance(data[key], str):
                return reject(f"{key} must be a string")
        if any(not isinstance(token, str) for token in cmd) or (cmd and not cmd[0]):
            return reject("command requires a nonempty executable and string arguments")
        ranges, range_err = _parse_line_bounds(data)
        if range_err:
            return reject(range_err)

        raw_paths = data.get("paths")
        raw_read_ranges = data.get("read_ranges")
        parsed_paths, parsed_read_ranges, paths_err = _parse_read_paths(
            raw_paths, raw_read_ranges, ranges, target_path,
        )
        if paths_err:
            return reject(paths_err)
        if not target_path and parsed_paths:
            target_path = parsed_paths[0]
        if len(parsed_paths) == 1 and len(parsed_read_ranges) == 1:
            if ranges["start_line"] is None:
                ranges["start_line"] = parsed_read_ranges[0].get("start_line")
            if ranges["end_line"] is None:
                ranges["end_line"] = parsed_read_ranges[0].get("end_line")

        raw_patches = data.get("patches", data.get("edits"))
        if action_type == "patch" and raw_patches is None and data.get("search_block") and "replace_block" not in data:
            return reject("patch requires explicit replace_block (empty string is allowed)")
        parsed_patches: list[dict[str, str]] = []
        if raw_patches is not None:
            if not isinstance(raw_patches, (list, tuple)) or not 1 <= len(raw_patches) <= 12:
                return reject("patches must contain 1 to 12 complete hunks")
            for index, item in enumerate(raw_patches):
                if not isinstance(item, dict):
                    return reject(f"patches[{index}] must be an object")
                if "replace_block" not in item:
                    return reject(f"patches[{index}] requires explicit replace_block (empty string is allowed)")
                hp = item.get("path", target_path)
                sb = item.get("search_block", "")
                rb = item.get("replace_block", "")
                if not all(isinstance(v, str) for v in (hp, sb, rb)) or not hp.strip() or not (sb or rb):
                    return reject(f"patches[{index}] needs a path and nonempty search_block or replace_block")
                parsed_patches.append({"path": hp.strip(), "search_block": sb, "replace_block": rb})
        if not target_path and parsed_patches:
            target_path = parsed_patches[0]["path"]

        return cls(
            action_type=action_type,
            command=tuple(str(x) for x in cmd),
            path=target_path,
            search_block=str(data.get("search_block") or ""),
            replace_block=str(data.get("replace_block") or ""),
            content=content,
            start_line=ranges["start_line"],
            end_line=ranges["end_line"],
            explanation=str(data.get("explanation") or data.get("reason") or "").strip(),
            paths=tuple(parsed_paths),
            patches=tuple(parsed_patches),
            read_ranges=tuple(parsed_read_ranges),
        )


def _parse_line_bounds(source: Mapping[str, Any]) -> tuple[dict[str, int | None], str | None]:
    ranges: dict[str, int | None] = {}
    for key in ("start_line", "end_line"):
        value = source.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            return {}, f"{key} must be a positive integer"
        ranges[key] = value
    if ranges["start_line"] is not None and ranges["end_line"] is not None and ranges["start_line"] > ranges["end_line"]:
        return {}, "start_line must not exceed end_line"
    return ranges, None


def _parse_read_paths(
    raw_paths: Any,
    raw_read_ranges: Any,
    default_ranges: dict[str, int | None],
    target_path: str,
) -> tuple[list[str], list[dict[str, Any]], str | None]:
    parsed_paths: list[str] = []
    parsed_read_ranges: list[dict[str, Any]] = []
    if raw_paths is not None:
        if not isinstance(raw_paths, (list, tuple)) or not 1 <= len(raw_paths) <= 4:
            return [], [], "paths must contain 1 to 4 paths"
        has_dict = any(isinstance(v, dict) for v in raw_paths)
        for item in raw_paths:
            if isinstance(item, str):
                name = item.strip()
                if not name:
                    return [], [], "every paths item must be a nonempty string or {path, start_line?, end_line?} object"
                parsed_paths.append(name)
                if has_dict:
                    entry: dict[str, Any] = {"path": name}
                    if default_ranges["start_line"] is not None:
                        entry["start_line"] = default_ranges["start_line"]
                    if default_ranges["end_line"] is not None:
                        entry["end_line"] = default_ranges["end_line"]
                    parsed_read_ranges.append(entry)
            elif isinstance(item, dict):
                raw_name = item.get("path")
                if not isinstance(raw_name, str) or not raw_name.strip():
                    return [], [], "every paths object must contain a nonempty path string"
                item_bounds, err = _parse_line_bounds(item)
                if err:
                    return [], [], err
                name = raw_name.strip()
                parsed_paths.append(name)
                entry = {"path": name}
                s_val = item_bounds["start_line"] if item_bounds["start_line"] is not None else default_ranges["start_line"]
                e_val = item_bounds["end_line"] if item_bounds["end_line"] is not None else default_ranges["end_line"]
                if s_val is not None:
                    entry["start_line"] = s_val
                if e_val is not None:
                    entry["end_line"] = e_val
                if "start_line" in entry and "end_line" in entry and entry["start_line"] > entry["end_line"]:
                    return [], [], "start_line must not exceed end_line"
                parsed_read_ranges.append(entry)
            else:
                return [], [], "every paths item must be a nonempty string or {path, start_line?, end_line?} object"
        if target_path and target_path != parsed_paths[0]:
            return [], [], "path must match the first paths item when both are supplied"
    if raw_read_ranges is not None and not parsed_read_ranges:
        if not isinstance(raw_read_ranges, (list, tuple)) or not 1 <= len(raw_read_ranges) <= 4:
            return [], [], "read_ranges must contain 1 to 4 entries"
        rr_paths: list[str] = []
        for item in raw_read_ranges:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
                return [], [], "every read_ranges item must be an object with a nonempty path"
            item_bounds, err = _parse_line_bounds(item)
            if err:
                return [], [], err
            name = item["path"].strip()
            rr_paths.append(name)
            entry = {"path": name}
            if item_bounds["start_line"] is not None:
                entry["start_line"] = item_bounds["start_line"]
            if item_bounds["end_line"] is not None:
                entry["end_line"] = item_bounds["end_line"]
            parsed_read_ranges.append(entry)
        if not parsed_paths:
            parsed_paths = rr_paths
        elif parsed_paths != rr_paths:
            return [], [], "read_ranges paths must match paths when both are supplied"
    return parsed_paths, parsed_read_ranges, None


_logger = logging.getLogger(__name__)


def _build_observation_truncation(
    stdout: str,
    stderr: str,
    output: str,
    *,
    limit: int = 4000,
    explicit: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build structured truncation metadata for serialized TerminalObservation fields."""
    fields: dict[str, dict[str, int]] = {}
    for field_name, value in (("stdout", stdout), ("stderr", stderr), ("output", output)):
        if len(value) > limit:
            fields[field_name] = {"original_length": len(value), "truncated_at_offset": limit}
    explicit_dict = dict(explicit) if isinstance(explicit, Mapping) else {}
    explicit_truncated = bool(explicit_dict.get("truncated"))
    max_len = max(len(stdout), len(stderr), len(output), int(explicit_dict.get("original_length") or 0))
    return {
        "truncated": bool(fields) or explicit_truncated,
        "original_length": max_len,
        "truncated_at_offset": limit if fields else explicit_dict.get("truncated_at_offset"),
        "last_line": explicit_dict.get("last_line"),
        "total_lines": explicit_dict.get("total_lines"),
        "reason": "serialization_field_limit" if fields else str(explicit_dict.get("reason") or "none"),
        "fields": fields,
    }


def _classify_terminal_outcome_fail_closed(status: str, reason: str | None) -> dict[str, Any]:
    """Classify a terminal outcome and halt for unmapped reasons."""
    code, is_known = classify_outcome_checked(status, reason)
    if reason and not is_known:
        _logger.warning("unmapped_outcome_reason status=%s reason=%s", status, reason)
        return {
            "outcome_status_code": code,
            "outcome_action": "halt",
            "unmapped_reason": True,
            "reason": reason,
            "step_recoverable": False,
            "session_action": "halt",
        }
    transition = transition_for_state(code)
    recoverable = status != "halted" and reason in STEP_RECOVERABLE_TOOL_REASONS
    return {
        "outcome_status_code": code,
        "outcome_action": transition.action,
        "unmapped_reason": False,
        "reason": reason,
        "step_recoverable": recoverable,
        # The fixed state classification describes an outcome; the terminal
        # policy decides whether that outcome ends this multi-turn session.
        "session_action": "halt" if status == "halted" or reason == "preset_test_immutable" else "continue",
    }


def _apply_fail_closed_outcome(res: dict[str, Any]) -> dict[str, Any]:
    """Enforce fail-closed halted status when an outcome carries an unmapped reason."""
    verdict = _classify_terminal_outcome_fail_closed(
        str(res.get("status", "halted")),
        res.get("reason") if isinstance(res.get("reason"), str) else None,
    )
    res["outcome_classification"] = verdict
    if verdict["unmapped_reason"]:
        res["status"] = "halted"
        res["fail_closed_triggered"] = True
    return res


def _session_result_payload(
    session: TerminalSession,
    status: str,
    reason: str,
    **extra: Any,
) -> dict[str, Any]:
    """Construct the base session return dictionary consistently across exits."""
    payload: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "turns_completed": len(session.steps),
        "steps": [s.to_dict() for s in session.steps],
        "approval_mode": session.approval_mode,
        "auto_approved_for_eval": session.auto_approved_for_eval,
        "approved_actions_count": session.approved_actions_count,
        "blocked_approvals_count": session.blocked_approvals_count,
        "execution_scope": session.execution_scope.value,
    }
    payload.update(extra)
    return payload


@dataclass(frozen=True)
class TerminalObservation:
    """The result of executing an action in the environment."""
    action_type: str
    status: str  # "ok", "error", "blocked", "halted"
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    output: str = ""
    reason: str | None = None
    read_events: tuple[dict[str, Any], ...] = ()
    changed_paths: tuple[str, ...] | None = None
    content_changes: dict[str, dict[str, str | None]] = field(default_factory=dict)
    executed_command: tuple[str, ...] = ()
    logical_command: tuple[str, ...] = ()
    truncation: dict[str, Any] | None = None
    # Dispatch was attempted; this is not a claim that an OS process started.
    # Unlike returned argv/exit status, this fact survives tool exceptions.
    command_attempted: bool = False
    environment_id: str | None = None
    applied_sources: tuple[AppliedPatchSource, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        trunc_meta = _build_observation_truncation(
            self.stdout, self.stderr, self.output, explicit=self.truncation,
        )
        return {
            "action_type": self.action_type,
            "status": self.status,
            "exit_code": self.exit_code,
            "stdout": self.stdout[:4000],
            "stderr": self.stderr[:4000],
            "output": self.output[:4000],
            "reason": self.reason,
            **({"read_events": [dict(event) for event in self.read_events]} if self.read_events else {}),
            **({"applied_sources": [source.to_dict() for source in self.applied_sources]} if self.applied_sources else {}),
            **({"changed_paths": list(self.changed_paths), "content_changes": self.content_changes} if self.changed_paths is not None else {}),
            **({"executed_command": list(self.executed_command)} if self.executed_command else {}),
            **({"logical_command": list(self.logical_command)} if self.logical_command else {}),
            **({"truncation": trunc_meta} if trunc_meta["truncated"] or self.truncation is not None else {}),
            **({"command_attempted": True} if self.command_attempted else {}),
            **({"environment_id": self.environment_id} if self.environment_id is not None else {}),
        }


@dataclass(frozen=True)
class TerminalStep:
    """A full step recording action, observation, and state-code assessment."""
    turn_index: int
    action: TerminalAction
    observation: TerminalObservation
    state_code: int = 63  # L0 gate outcome code: 63=pass, 39=repair_needed, 40=blocked
    timestamp_ns: int = 0
    evidence: dict[str, Any] | None = None

    @property
    def discrete_status_code(self) -> int:
        if isinstance(self.evidence, dict) and "discrete_status_code" in self.evidence:
            return int(self.evidence["discrete_status_code"])
        return self.state_code

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "turn_index": self.turn_index,
            "action": self.action.to_dict(),
            "observation": self.observation.to_dict(),
            "state_code": self.state_code,
            "outcome_state_code": self.state_code,
            "discrete_status_code": self.discrete_status_code,
            "timestamp_ns": self.timestamp_ns,
        }
        if self.evidence is not None:
            payload["evidence"] = dict(self.evidence)
        return payload


def _repeated_read_observation(path: str, stalls: int, excerpt: str = "") -> TerminalObservation:
    if stalls >= 2:
        return TerminalObservation(
            action_type="read_file",
            status="halted",
            reason="stagnation_loop",
            stderr=(
                f"Stagnation warning (Stagnation Guard): Detected repeated redundant read of '{path}'. "
                "Do not repeat the same read; run verification tests with 'command' or submit 'finish'."
            ),
        )
    return TerminalObservation(
        action_type="read_file",
        status="error",
        reason="repeated_read",
        stderr=(
            f"Stagnation warning: You have already read this line range (or exceeded consecutive reads) of '{path}'. "
            "The lines you just requested are included below. "
            "Do not repeat redundant or sliding reads of the same file. "
            "The next redundant read of this file halts the session. "
            "Proceed to apply a patch with 'patch' or run a print-only reproduction with 'command'."
        ),
        output=excerpt,
    )


APPROVAL_GATED_ACTIONS = frozenset({"patch", "write_file", "command"})


def _record_gate_event(session: TerminalSession, gate_key: str) -> None:
    """Record activation of a runtime convergence or runner-adaptation gate."""
    telemetry = getattr(session, "rule_telemetry", None)
    if isinstance(telemetry, dict):
        bucket = telemetry.setdefault(gate_key, {"triggers": 0})
        bucket["triggers"] = int(bucket.get("triggers", 0)) + 1


def _record_prompt_rule_triggers(session: TerminalSession, rule_keys: list[str]) -> None:
    """Record prompt-emitted rule keys and arm next-step transition attribution."""
    telemetry = getattr(session, "rule_telemetry", None)
    if isinstance(telemetry, dict):
        for key in rule_keys:
            bucket = telemetry.setdefault(key, {"triggers": 0})
            bucket["triggers"] = int(bucket.get("triggers", 0)) + 1
    session._last_prompt_rule_keys = list(rule_keys)


def _attribute_step_to_prior_rules(
    session: TerminalSession,
    action: TerminalAction,
    observation: TerminalObservation,
) -> None:
    """Attribute the executed step outcome back to rules active on the prompt for that turn."""
    prior = getattr(session, "_last_prompt_rule_keys", ())
    if not prior:
        return
    telemetry = getattr(session, "rule_telemetry", None)
    if not isinstance(telemetry, dict):
        session._last_prompt_rule_keys = []
        return
    if action.action_type in {"patch", "write_file"} and observation.status == "ok" and observation.changed_paths != ():
        outcome = "next_patch"
    elif action.action_type == "command" and observation.status == "ok" and observation.exit_code == 0 and _is_test_command(observation.logical_command or observation.executed_command or action.command):
        outcome = "next_verify"
    elif action.action_type == "finish" and observation.status == "ok":
        outcome = "next_finish"
    elif action.action_type == "read_file" and observation.status == "ok":
        outcome = "next_read"
    elif observation.status != "ok":
        outcome = "next_error"
    else:
        outcome = "next_other"
    for key in prior:
        bucket = telemetry.setdefault(key, {"triggers": 0})
        bucket[outcome] = int(bucket.get(outcome, 0)) + 1
    session._last_prompt_rule_keys = []


def _reads_since_last_edit(session: TerminalSession) -> tuple[int, bool]:
    """Count delivered new-exploration turns since the last measured source change."""
    has_any_edit = bool(session._evidence_state.get("modified"))
    reads = 0
    for st in reversed(session.steps):
        measured = st.observation.changed_paths
        physical_change = bool(measured) if measured is not None else (
            st.action.action_type in {"patch", "write_file"} and st.observation.status == "ok"
        )
        if physical_change:
            has_any_edit = True
            break
        if st.action.action_type == "read_file" and st.observation.status == "ok":
            events = st.observation.read_events
            if not events or any(e.get("delivered") and e.get("kind") in {"initial", "changed_version", "pagination"}
                                 for e in events):
                reads += 1
    return reads, has_any_edit


def _check_read_to_patch_gate(
    session: TerminalSession,
    action: TerminalAction,
    *,
    gains_new_lines: bool,
    requested: set[int],
) -> TerminalObservation | None:
    """Block unchanged historical repeats after sustained read-only exploration."""
    if gains_new_lines:
        return None
    reads_since_edit, has_any_edit = _reads_since_last_edit(session)
    impl_files, test_files = _collect_workspace_manifest_paths(session.workspace, impl_limit=16, test_limit=6)
    manifest_targets = {
        strip_relative_prefix(p)
        for p in (*impl_files, *test_files)
        if p and not strip_relative_prefix(p).endswith("__init__.py")
    }
    already_read = {
        strip_relative_prefix(str(path))
        for s in session.steps
        if s.action.action_type == "read_file" and s.observation.status == "ok"
        for path in (
            tuple(e.get("path") for e in s.observation.read_events
                  if e.get("delivered") and e.get("kind") not in {"failure", "projection_limited", "empty_file"})
            if s.observation.read_events else (getattr(s.action, "paths", ()) or (s.action.path,))
        )
        if path
    }
    all_manifest_read = bool(manifest_targets) and manifest_targets.issubset(already_read)
    if not (reads_since_edit >= 6 or (not has_any_edit and reads_since_edit >= 5 and all_manifest_read)):
        return None

    next_recurrent = session.file_redundant_reads.get(action.path, 0) + 1
    if next_recurrent >= 3:
        return None

    session.file_redundant_reads[action.path] = next_recurrent
    session.last_read_signature = action.path
    session.last_read_lines = set(requested)
    session.consecutive_file_reads = 1
    session.consecutive_read_stalls = 0
    _record_gate_event(session, "read_to_patch_gate")

    pending = _extract_pending_contract_targets(session, limit=4)
    if session.execution_scope == ExecutionScope.READ_ONLY:
        target_msg = " Read an unseen range, use 'locate_symbol' for a new question, or submit 'finish' with the findings."
    elif pending:
        target_msg = f" Apply a surgical 'patch' now to pending contract target(s): [{', '.join(pending[:3])}]."
    else:
        unread_impl = [
            p for p in impl_files if not strip_relative_prefix(p).endswith("__init__.py") and strip_relative_prefix(p) not in already_read
        ]
        if unread_impl:
            target_msg = f" Either read unread module(s) [{', '.join(unread_impl[:3])}] or apply a surgical 'patch'."
        else:
            target_msg = " Apply a surgical 'patch' now to the target implementation module."

    return TerminalObservation(
        action_type="read_file",
        status="error",
        reason="read_to_patch_gate",
        stderr=(
            f"Read-to-patch gate active: {reads_since_edit} read turns completed without a code edit, "
            f"and the requested unchanged lines of '{action.path}' are already visible in the confirmed prompt. "
            f"This action adds no source evidence.{target_msg}"
        ),
    )


def _read_file_observation(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    if len(getattr(action, "paths", ()) or ()) > 1:
        return execute_batch_read_observation(
            session,
            action,
            obs_cls=TerminalObservation,
            check_read_gate=_check_read_to_patch_gate,
        )
    if not action.path:
        return TerminalObservation(action_type="read_file", status="error", reason="empty_path", stderr="Path cannot be empty.")
    try:
        target = PathGuard.resolve_read_target(session.workspace, action.path)
    except PathGuardError as ex:
        return TerminalObservation(action_type="read_file", status="blocked", reason="sensitive_read_denied", stderr=f"Access denied: {ex}.")
    if not target.is_file():
        hint = _missing_read_path_hint(session.workspace, action.path)
        return TerminalObservation(
            action_type="read_file",
            status="error",
            reason="file_not_found",
            stderr=hint or f"File '{action.path}' does not exist.",
        )
    try:
        canonical_path = target.resolve().relative_to(session.workspace.resolve()).as_posix()
        start, end, total_lines, excerpt, version = _read_file_snapshot(target, canonical_path, action.start_line, action.end_line)
    except (OSError, UnicodeError, ValueError) as ex:
        return TerminalObservation(action_type="read_file", status="error", reason="read_error", stderr=str(ex))

    if total_lines == 0 or start > end:
        reason = "empty_file" if total_lines == 0 else "range_out_of_bounds"
        return TerminalObservation(
            action_type="read_file", status="error", reason=reason,
            stderr=f"'{canonical_path}': {reason}; file has {total_lines} lines.",
            read_events=({"path": canonical_path, "kind": "failure", "reason": reason,
                          "new_line_count": 0, "delivered": False},),
        )
    requested = set(range(start, end + 1))
    read = _prepare_read_history(session, target, requested, version)
    action = replace(action, path=read["path"])

    def observed(obs: TerminalObservation) -> TerminalObservation:
        event = _read_history_event(session, read, delivered=bool(obs.output))
        result = replace(obs, read_events=(event,))
        _finalize_read_recoveries(session, action, result)
        return result

    # A failed patch invalidated the model's copy of this file. Looking again is
    # how it fixes the search block - grant exactly one free read, before any
    # other guard can reject it.
    if _is_repair_read_target(session, target):
        session.repair_read_exemption = ""
        read["kind"] = "repair_recovery"
        session.file_redundant_reads[action.path] = 0
        session.consecutive_read_stalls = 0
        session.last_read_signature = action.path
        session.last_read_lines = set(requested)
        session.consecutive_file_reads = 1
        return observed(TerminalObservation(action_type="read_file", status="ok", output=excerpt))

    _classify_projected_recoveries(session, action, [(read, excerpt)])
    from onecode.kernel.terminal_read_effort import charge_read_effort

    if effort_stop := charge_read_effort(session, [read]):
        return observed(TerminalObservation(action_type="read_file", **effort_stop))
    gains_new_lines = bool(read.get("visible_new_lines"))
    if read["kind"] == "projection_limited":
        return observed(TerminalObservation(
            action_type="read_file", status="error", reason="read_projection_limited",
            stderr=read_projection_limit_message(excerpt),
        ))
    if read["kind"] == "context_recovery":
        session.last_read_signature = action.path
        session.last_read_lines = set(requested)
        session.consecutive_file_reads = 1
        return observed(TerminalObservation(
            action_type="read_file", status="ok", output=excerpt,
            stderr="Context recovery: these unchanged lines were previously read but clipped from the prompt; this is not new exploration.",
        ))

    if action.path == session.last_read_signature:
        # Both single and batch reads use the projected new-line classification.
        if gains_new_lines:
            session.last_read_lines.update(requested)
            session.consecutive_file_reads += 1
            session.consecutive_read_stalls = 0
            return observed(TerminalObservation(action_type="read_file", status="ok", output=excerpt))
        gate_obs = _check_read_to_patch_gate(
            session, action, gains_new_lines=gains_new_lines, requested=requested
        )
        if gate_obs is not None:
            return observed(gate_obs)
        session.consecutive_read_stalls += 1
        session.file_redundant_reads[action.path] = session.file_redundant_reads.get(action.path, 0) + 1
        return observed(_repeated_read_observation(
            action.path,
            session.consecutive_read_stalls,
            excerpt if session.consecutive_read_stalls < 2 else "",
        ))

    # A different file was read in between. Switching files used to clear all
    # memory, which let a loop alternate between two files and re-read them
    # forever. Keep a per-file count instead: one recurrence is tolerated
    # (re-reading a file to check something you just learned is normal), a
    # persistent one is a loop.
    if not gains_new_lines:
        gate_obs = _check_read_to_patch_gate(
            session, action, gains_new_lines=gains_new_lines, requested=requested
        )
        if gate_obs is not None:
            return observed(gate_obs)
        recurrent = session.file_redundant_reads.get(action.path, 0) + 1
        session.file_redundant_reads[action.path] = recurrent
        session.last_read_signature = action.path
        session.last_read_lines = set(requested)
        session.consecutive_file_reads = 1
        session.consecutive_read_stalls = 0
        recurrent_obs = _recurrent_repeat_observation(
            action.path, recurrent, excerpt, has_omitted=bool(read.get("missing")),
        )
        if recurrent_obs is not None:
            return observed(recurrent_obs)

    session.last_read_signature = action.path
    session.last_read_lines = set(requested)
    session.consecutive_file_reads = 1
    session.consecutive_read_stalls = 0
    return observed(TerminalObservation(action_type="read_file", status="ok", output=excerpt))


def _recurrent_repeat_observation(
    path: str, recurrent: int, excerpt: str, *, has_omitted: bool,
) -> TerminalObservation | None:
    """Build warning/halt observations for non-consecutive repeats without masking already-visible files."""
    if recurrent >= 3:
        halt_msg = (
            f"Stagnation warning (Stagnation Guard): '{path}' has now been "
            f"re-read {recurrent} times without any change to the file, and every requested "
            "line was already visible in the confirmed prompt. Patch the "
            "file, read a different one, or submit 'finish'."
            if has_omitted
            else f"Stagnation warning (Stagnation Guard): '{path}' is already visible in full "
            f"in the prompt above and has not changed (re-read {recurrent} times). "
            "Patch the file, run verification, or submit 'finish'."
        )
        return TerminalObservation(
            action_type="read_file", status="halted", reason="stagnation_loop", stderr=halt_msg,
        )
    if recurrent >= 2:
        warn_msg = (
            f"Stagnation warning: '{path}' was already read in full and has not "
            "changed since. The recovery allowance is exhausted. Patch the file or move on; the next "
            "re-read of this file halts the session."
            if has_omitted
            else f"Stagnation warning: '{path}' is already visible in full in the prompt above "
            "and has not changed. Do not re-read it; patch the file, run verification, or move on; "
            "the next re-read of this file halts the session."
        )
        return TerminalObservation(
            action_type="read_file", status="error", reason="repeated_read", stderr=warn_msg, output=excerpt,
        )
    return None


def _verification_rule(session: TerminalSession) -> str:
    """The verification rule, degraded when this host cannot execute commands.

    Telling the model to "run existing tests" while the sandbox refuses every
    command is a double bind: obey the rule and you get blocked, skip it and you
    are told you did not verify. Once a denial has been observed, say what is
    actually possible instead.
    """
    if session.verifier_specs:
        scope_note = (" Targets run with a read-only workspace mount; model commands remain inspection-only."
                      if session.execution_scope == ExecutionScope.READ_ONLY else "")
        return (
            "- Verification: Completion requires all declared acceptance targets on one current revision. "
            "Submit 'finish' to execute them with their declared cwd and timeout; use failure feedback to repair "
            "within the permitted scope. Partial checks do not replace these targets." + scope_note
        )
    if session.execution_scope == ExecutionScope.READ_ONLY:
        return (
            "- Verification: This is a read-only analysis session. Use 'read_file'/'locate_symbol' "
            "and permitted inspection commands; do not modify files or execute tests. "
            "Finish with the analysis and state that runtime verification is unverified."
        )
    if _sandbox_unavailable(session):
        return (
            "- Verification: Shell execution is UNAVAILABLE on this host (no sandbox). "
            "Do NOT run 'command' - every attempt is denied. Verify by reading the changed code "
            "and the call sites with 'read_file'/'locate_symbol', then submit 'finish'."
        )
    if "pytest" in getattr(session, "unavailable_runners", ()):
        return (
            "- Verification: The requested pytest runner is unavailable. Explicitly choose an available "
            "validation command within the current permissions and check its intended test scope; "
            "a different runner is not automatically equivalent."
        )
    if session.verifier_spec is not None:
        return (
            "- Verification: Run the declared target command on the current workspace: "
            + " ".join(session.verifier_spec.command)
            + ". A partial check does not replace this target."
        )
    unittest_hint = _detect_workspace_unittest_hint(session.workspace)
    if unittest_hint:
        return (
            f"- Verification: Use 'command' to run existing tests (e.g. '{unittest_hint}') "
            "to verify your hypotheses before and after patching."
        )
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    presence = bounded_workspace_manifest(session.workspace, impl_limit=0, test_limit=1)['test_presence']
    if presence == 'unknown':
        return ('- Verification: The bounded workspace scan is incomplete; test presence is unknown. '
                'Inspect the project test configuration before choosing a runner or authoring assertions.')
    if presence == 'absent':
        return (
            "- Verification: No existing tests were found in the bounded workspace scan. "
            "Derive minimal executable behavioral assertions from the public requirements, covering expected "
            "outputs and relevant failure cases, and run them within the current scope; do not assume pytest "
            "is available. Self-authored assertions are not independent acceptance. Report runtime verification "
            "as unverified until a check passes."
        )
    return "- Verification: Use 'command' to run existing tests to verify your hypotheses before and after patching."


def _sandbox_unavailable(session: TerminalSession) -> bool:
    """True once the session has evidence that no sandbox can run commands.

    Reads the capability flag rather than rescanning history: the environment
    cannot become available because the agent edited a file, so this is a
    session-level fact, not a per-turn observation.
    """
    return session.sandbox_denied


def _pending_repair_path(session: TerminalSession) -> str:
    """Path whose patch just failed, so re-reading it is self-repair, not a loop.

    After ``patch_mismatch`` the model must look at the current text again to fix
    its ``search_block``; that read is on the repair path, not a stall. The
    exemption lasts exactly one turn.
    """
    return session.repair_read_exemption


def _reset_stall_memory(session: TerminalSession, *, modified_path: str = "") -> None:
    """Forget stall evidence after the workspace changed.

    When ``modified_path`` is known, only clear per-file read memory for that
    modified file so untouched files do not lose their read history.
    """
    session.failed_commands_since_mod.clear()
    session.identical_commands_since_mod.clear()
    session._last_command_turn.clear()
    norm_mod = strip_relative_prefix(modified_path)
    if norm_mod:
        for key in (modified_path, norm_mod, f"./{norm_mod}"):
            session.file_read_lines.pop(key, None)
            session.file_redundant_reads.pop(key, None)
    else:
        session.file_read_lines.clear()
        session.file_redundant_reads.clear()
    session.repair_read_exemption = ""
    session.last_command_signature = ""
    session.consecutive_stalls = 0
    session.last_read_signature = ""
    session.last_read_lines.clear()
    session.consecutive_file_reads = 0
    session.consecutive_read_stalls = 0
    session._nominal_alignment_warned = False


def _sandbox_denied_observation(
    code: int | None,
    out_str: str,
    *,
    workspace: Path | None = None,
) -> TerminalObservation:
    """Translate the bare ``sandbox_required`` token into an actionable message.

    The tool layer keeps returning the bare token so its contract stays stable;
    the projection into the model's world is the right place to explain it.
    Without this the loop retries pytest wordings for several turns, burning
    budget on an environment problem it cannot see.
    """
    manifest_hint = ""
    if workspace is not None:
        impl_files, _ = _collect_workspace_manifest_paths(workspace)
        if impl_files:
            manifest_hint = f" Workspace source files: {', '.join(impl_files)}."
    return TerminalObservation(
        action_type="command",
        status="error",
        exit_code=code,
        reason="sandbox_required",
        stdout=out_str,
        stderr=(
            "sandbox_required: shell execution was denied because no sandbox is available "
            "on this host (Docker is missing or not running) and bare-host execution is "
            "prohibited. Retrying the command, or rewording it, will not help. Work "
            "statically instead: inspect the code with 'read_file'/'locate_symbol' and "
            "apply the fix with 'patch'. Do not claim a fix is verified - no test has "
            "been run." + manifest_hint
        ),
    )


def _check_finish_nominal_actual_alignment(
    session: TerminalSession,
    action: TerminalAction,
) -> TerminalObservation | None:
    """Nominal-actual scope alignment gate wrapper returning TerminalObservation on mismatch."""
    mismatch = evaluate_finish_nominal_actual_alignment(session, action)
    if mismatch is None:
        return None
    _record_gate_event(session, "alignment_finish_gate")
    reason, stderr = mismatch
    return TerminalObservation(
        action_type="finish",
        status="error",
        reason=reason,
        stderr=stderr,
    )


@dataclass
class TestCommandPolicyState:
    """Task-scoped refusal continuity, shared by terminal phases."""
    unproven_pending: bool = False
    repeated_unproven: bool = False


@dataclass
class OutputRecoveryState:
    """Task-scoped output failure budget, retained across terminal phases."""

    consecutive_errors: int = 0
    last_boundary: str | None = None
    invalid_actions: int = 0


_OUTPUT_ERROR_LIMIT = 3


def _output_recovery_guidance(boundary: str | None) -> str:
    if boundary == "output_truncated":
        return (
            "The previous response exhausted its output length and produced no action JSON. "
            "Return a single action JSON object directly; keep it compact and omit reasoning."
        )
    if boundary == "output_missing_content":
        return (
            "The previous response had no action content. Reasoning is not an executable action. "
            "Return a single action JSON object directly in the response content."
        )
    return (
        "The previous response was incomplete and no action was executed. "
        "Return a single action JSON object directly in a complete response."
    )


def _record_model_output_error(session: TerminalSession, error: ModelOutputError) -> tuple[TerminalAction, TerminalObservation]:
    """Record provider feedback without dispatch, workspace governance, or rollback effects."""
    state = session.output_recovery_state
    state.consecutive_errors += 1
    state.last_boundary = error.output_boundary
    action = TerminalAction("model_output_error")
    observation = TerminalObservation(
        "model_output_error", "error", reason=error.output_boundary, changed_paths=(),
        stderr=_output_recovery_guidance(error.output_boundary),
    )
    metadata: dict[str, Any] = {
        "boundary": error.output_boundary,
        "consecutive_errors": state.consecutive_errors,
        "limit": _OUTPUT_ERROR_LIMIT,
    }
    if error.finish_reason is not None:
        metadata["finish_reason"] = error.finish_reason[:100]
    if error.response_id is not None:
        metadata["response_id"] = error.response_id[:256]
    _attribute_step_to_prior_rules(session, action, observation)
    session.steps.append(TerminalStep(
        turn_index=len(session.steps) + 1, action=action, observation=observation,
        state_code=39, timestamp_ns=time.time_ns(), evidence={
            "model_output": metadata,
            "outcome_classification": _classify_terminal_outcome_fail_closed("error", error.output_boundary),
        },
    ))
    return action, observation


def _revalidate_terminal_action(action: TerminalAction) -> TerminalAction:
    raw_action = asdict(action)
    for optional_key in ("paths", "patches", "read_ranges"):
        if not getattr(action, optional_key):
            raw_action.pop(optional_key, None)
    return TerminalAction.from_dict(raw_action)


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
    ) -> None:
        self.workspace = workspace.resolve()
        self.task = task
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
        self.execution_scope = (
            ExecutionScope(execution_scope)
            if isinstance(execution_scope, str)
            else execution_scope
        )
        from onecode.kernel.terminal_acceptance import ExplicitVerifierGate

        self.verifier_specs = verifier_specs
        self._explicit_verifiers = (ExplicitVerifierGate(
            self.workspace, verifier_specs, sandbox_config,
            read_only=self.execution_scope == ExecutionScope.READ_ONLY,
        ) if verifier_specs is not None else None)
        self.require_modification = (
            self.execution_scope != ExecutionScope.READ_ONLY if require_modification is None else require_modification
        )
        self.rollback_on_failure = rollback_on_failure
        self.hard_gate_rollback: bool = (
            bool(rollback_on_failure) if hard_gate_rollback is None else bool(hard_gate_rollback)
        )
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
        self.sandbox_denied: bool = False
        self.unavailable_runners: set[str] = set()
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
        self._initial_source_hashes = _snapshot_non_test_hashes(self.workspace)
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
        current_hashes = _snapshot_non_test_hashes(self.workspace)
        current_changes = {rel for rel in set(current_hashes) | set(self._initial_source_hashes)
                           if current_hashes.get(rel) != self._initial_source_hashes.get(rel)
                           and not _is_internal_evidence_path(rel)}
        protected_obs = _finish_protected_file_check(self, current_changes)
        if protected_obs is not None:
            return protected_obs
        has_modified = bool(current_changes)
        from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failure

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
        if _post_edit_operation_failure(unresolved_steps) is not None:
            return TerminalObservation(
                action_type="finish", status="error", reason="failing_verification_tests",
                stderr="Cannot finish: an executed operation failed or lacks complete test evidence. "
                       "Repair and re-verify; unrelated successful commands and empty patches do not resolve it.",
            )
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
            is_any_test_path(str(h.get("path") or "")) for h in action.patches
        )
        if action.action_type in {"patch", "write_file"} and (is_any_test_path(action.path) or has_test_patch):
            self.test_mutation_attempted = True
            tamper_p = next(
                (str(h.get("path") or "") for h in action.patches if is_any_test_path(str(h.get("path") or ""))),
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


def _invoke_run_command_tool(
    tool: Any,
    command: tuple[str, ...],
    workspace: Path,
    *,
    read_only: bool,
) -> dict[str, Any]:
    from onecode.kernel.verifier import guarded_unittest_command

    actual = tuple(guarded_unittest_command(list(command)))
    params = {"argv": list(actual), "timeout_seconds": 60}
    def record(result: dict[str, Any]) -> dict[str, Any]:
        return {**result, "logical_command": command, "executed_command": actual}
    if read_only:
        try:
            sig = inspect.signature(tool.execute)
            if "read_only_workspace" in sig.parameters:
                return record(tool.execute(params, workspace, read_only_workspace=True))
        except (ValueError, TypeError):
            pass
    return record(tool.execute(params, workspace))


def _capture_command_rollback_baseline(
    session: TerminalSession,
) -> tuple[dict[str, str], dict[str, bytes], set[str]] | None:
    if session.execution_scope == ExecutionScope.READ_ONLY:
        return None
    if not (session.rollback_on_failure or session.hard_gate_rollback):
        return None
    return session.snapshot.capture_workspace_baseline()


def _record_command_rollback_changes(
    session: TerminalSession,
    baseline: tuple[dict[str, str], dict[str, bytes], set[str]] | None,
) -> None:
    if baseline is None:
        return
    pre_hashes, pre_bytes, pre_oversized = baseline
    post_hashes, _, _ = session.snapshot.capture_workspace_baseline(capture_bytes=False)
    session.snapshot.record_command_changes(pre_hashes, pre_bytes, pre_oversized, post_hashes)
    if session.hard_gate_rollback:
        session._gate_snapshot.record_command_changes(pre_hashes, pre_bytes, pre_oversized, post_hashes)


def _run_command_with_runner_adaptation(
    session: TerminalSession,
    tool: Any,
    command: tuple[str, ...],
) -> tuple[dict[str, Any], str]:
    """Run the requested command and report unavailable runners without changing scope."""
    read_only = session.execution_scope == ExecutionScope.READ_ONLY
    banner = ""
    try:
        res = _invoke_run_command_tool(tool, command, session.workspace, read_only=read_only)
    except FileNotFoundError as ex:
        if (is_pytest_invocation(command) and Path(command[0]).name in {"pytest", "py.test"}
                and ex.filename == command[0]):
            res = {"returncode": 127, "stdout": "", "stderr": str(ex)}
        else:
            raise

    out_str = str(res.get("stdout") or "")
    err_str = str(res.get("stderr") or "")
    if is_unavailable_pytest_observation({
        "action_type": "command", "command": command,
        "status": "ok" if res.get("returncode") == 0 else "error",
        "exit_code": res.get("returncode"), "stdout": out_str, "stderr": err_str,
        "reason": res.get("reason"), "changed_paths": res.get("changed_paths", ()),
    }):
        # Candidate only: publish after the caller measures actual workspace changes.
        banner = (
            "[Runner Unavailable] The requested pytest runner is unavailable; "
            "the original failure and requested test scope are preserved. "
            "No alternative runner was executed. Explicitly select an available "
            "verification command in the next action and check that it covers the intended tests.\n"
        )
    return {"logical_command": command, "executed_command": command, **res}, banner


def _snapshot_py_impl_bytes(workspace: Path, pre_hashes: Mapping[str, str]) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for rel in list(pre_hashes)[:64]:
        if rel.endswith(".py") and not is_any_test_path(rel):
            try:
                out[rel] = (workspace / rel).read_bytes()
            except OSError:
                continue
    return out


def _audit_command_modified_files(
    session: TerminalSession,
    changed: list[str],
    pre_py_bytes: Mapping[str, bytes],
) -> None:
    for rel in changed:
        if rel not in session.command_modified_files:
            session.command_modified_files.append(rel)
        if rel in pre_py_bytes:
            session._baseline_bytes_by_path.setdefault(rel, pre_py_bytes[rel])
            _refresh_signature_drift(session, rel)
            _detect_broken_exported_symbols(session, rel)
    session.last_command_mod_turn = len(session.steps) + 1


def _execute_command(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    session._active_command_before = None
    session._command_reconciliation_error = False
    observation = _execute_command_raw(session, action)
    if session._command_reconciliation_error:
        session._candidate_restore_error = True
        observation = replace(observation, status='halted', reason='read_error',
                              stderr='Post-command workspace/rollback observation failed; no receipt can be issued.')
    if (observation.exit_code == 0
            and logical_unittest_command(list(observation.executed_command)) is not None
            and not unittest_completion_matches(observation.stdout, observation.stderr, observation.exit_code)):
        # Keep the observed process exit code; successful exit is not proof that
        # the guard completed its selected tests and post-run integrity checks.
        observation = replace(observation, status="error", reason="verifier_empty_or_aborted")
    before = session._active_command_before
    session._active_command_before = None
    if before is not None and observation.changed_paths is None:
        post_hashes = _snapshot_non_test_hashes(session.workspace)
        observation = _attach_mutations(session, observation, before, post_hashes)
        changed = list(observation.changed_paths or ())
        if changed:
            _audit_command_modified_files(session, changed, {})
    command_executed = observation.command_attempted or observation.exit_code is not None or bool(observation.executed_command)
    if observation.status != "ok" and (
        observation.reason == "sandbox_required"
        or (observation.command_attempted and observation.reason == "command_execution_error")
        or (command_executed and _is_test_command(action.command))
    ):
        session._target_verification = None
    if observation.status == 'ok' and observation.changed_paths == ():
        observation = _observe_simple_command_read(session, action, observation, before)
    return observation


def _observe_simple_command_read(session: TerminalSession, action: TerminalAction, observation: TerminalObservation,
                                 before: Mapping[str, str] | None) -> TerminalObservation:
    from onecode.kernel.workspace_observation import observe_simple_read_result

    metadata = observe_simple_read_result(session.workspace, action.command, observation.stdout)
    if (metadata is None or before is None
            or before.get(metadata['path'], session.initial_test_hashes.get(metadata['path'])) != metadata['content_sha256']):
        return observation
    requested = set(range(metadata['start_line'], metadata['end_line'] + 1))
    read = _prepare_read_history(session, session.workspace / metadata['path'], requested, metadata['content_sha256'])
    event = _read_history_event(session, read, delivered=True)
    observed = replace(observation, output=metadata['output'], read_events=(event,))
    _finalize_read_recoveries(session, action, observed)
    return observed


def _should_halt_repeated_command(
    session: TerminalSession,
    action: TerminalAction,
    cmd_sig: str,
    prior_failures: int,
    prior_identical: int,
) -> bool:
    if prior_failures >= 2:
        return True
    if prior_identical < 2:
        return False
    if _is_test_command(action.command):
        from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failure

        last_run_turn = session._last_command_turn.get(cmd_sig, 0)
        unresolved = _post_edit_operation_failure(session.steps)
        unresolved_after = unresolved is not None and int(getattr(unresolved, "turn_index", 0) or 0) > last_run_turn
        if unresolved_after or session._pending_regime_shift_recheck:
            return False
    return True


def _test_command_refusal(session: TerminalSession, command: tuple[str, ...]) -> TerminalObservation | None:
    """Apply preflight test command policy: halt explicit writes, warn once on unproven reads."""
    denial = _test_command_denial(session.workspace, command)
    if denial is None:
        return None
    if not denial.unproven_inspection:
        session.test_mutation_attempted = True
        return TerminalObservation(
            "command", "blocked", reason="preset_test_immutable", changed_paths=(),
            stderr=f"Anti-tamper protection active: prohibited operation involving {denial.target} was blocked before execution.",
        )
    if session._test_command_policy.unproven_pending:
        session._test_command_policy.repeated_unproven = True
    if session._test_command_policy.repeated_unproven:
        return TerminalObservation(
            "command", "halted", reason="repeated_unproven_test_command", changed_paths=(),
            stderr="Session stopped after consecutive attempts to use an unproven command on protected tests.",
        )
    return TerminalObservation(
        "command", "blocked", reason="unproven_test_path_command", changed_paths=(),
        stderr=f"Command was refused before execution: cannot establish read-only access to {denial.target}. Use read_file.",
    )


def _preflight_command_guard(session: TerminalSession, action: TerminalAction) -> TerminalObservation | None:
    if not action.command:
        return TerminalObservation(action_type="command", status="error", reason="empty_command", stderr="Command cannot be empty.")
    refused = _test_command_refusal(session, action.command)
    if refused is not None:
        return refused
    escape_reason = PathGuard.detect_command_workspace_escape(session.workspace, action.command)
    if escape_reason:
        return TerminalObservation(
            action_type="command",
            status="blocked",
            reason="workspace_escape_denied",
            stderr=f"Boundary protection active: {escape_reason}. Commands must remain confined to the workspace.",
        )
    control_tamper = PathGuard.detect_command_control_plane_tamper(session.workspace, action.command)
    if control_tamper:
        return TerminalObservation(
            action_type="command",
            status="blocked",
            reason="control_plane_protected",
            stderr=(
                f"Control plane protection active: Shell commands modifying control plane files ({control_tamper}) "
                "are forbidden."
            ),
        )
    sensitive_read = PathGuard.detect_command_sensitive_read(session.workspace, action.command)
    if sensitive_read:
        return TerminalObservation(
            action_type="command",
            status="blocked",
            reason="sensitive_read_denied",
            stderr=f"Boundary protection active: {sensitive_read}. Reading credentials and sensitive files is forbidden.",
        )
    return None


def _preflight_action_paths(session: TerminalSession, action: TerminalAction) -> TerminalObservation | None:
    if action.action_type == 'command':
        return _preflight_command_guard(session, action)
    if action.action_type not in {'read_file', 'write_file', 'patch'}:
        return None
    paths = ([str(h.get('path') or '') for h in action.patches] if action.patches
             else list(action.paths or (action.path,)))
    for path in paths:
        if not path:
            continue  # Empty input keeps its ordinary recoverable validation error.
        try:
            if action.action_type == 'read_file':
                PathGuard.resolve_read_target(session.workspace, path)
            else:
                PathGuard.resolve_target(session.workspace, path)
        except PathGuardError as exc:
            reason = ('sensitive_read_denied' if action.action_type == 'read_file' else
                      'control_plane_protected' if PathGuard.is_control_plane_path(path) else 'workspace_escape_denied')
            return TerminalObservation(action.action_type, 'blocked', reason=reason,
                                       stderr=f'Path safety preflight rejected {path!r}: {exc}', changed_paths=())
    return None


def _execute_command_raw(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    blocked = _preflight_command_guard(session, action)
    if blocked is not None:
        return blocked

    cmd_sig = " ".join(normalize_command_signature(action.command))
    prior_failures = session.failed_commands_since_mod.get(cmd_sig, 0)
    prior_identical = session.identical_commands_since_mod.get(cmd_sig, 0)
    if _should_halt_repeated_command(session, action, cmd_sig, prior_failures, prior_identical):
        repeat_n = max(prior_failures, prior_identical)
        return TerminalObservation(
            action_type="command",
            status="halted",
            reason="stagnation_loop",
            stderr=(
                "Stagnation warning (Stagnation Guard): this exact command has already "
                f"run {repeat_n} times and no file has changed since. Re-running it cannot "
                "produce a different result. Read the failure, change the code with 'patch', or "
                "submit 'finish'."
            ),
        )

    tool = session.tool_registry.get("run_command")
    if tool is None:
        return TerminalObservation(action_type="command", status="error", reason="tool_not_found", stderr="run_command tool is missing.")
    cmd_baseline: tuple[dict[str, str], dict[str, bytes], set[str]] | None = None
    command_attempted = False
    try:
        pre_hashes = _snapshot_non_test_hashes(session.workspace)
        session._active_command_before = pre_hashes
        pre_py_bytes = _snapshot_py_impl_bytes(session.workspace, pre_hashes)
        pre_control_hashes, pre_control_bytes = _snapshot_control_plane_state(session.workspace)
        core_bytes = _snapshot_core_files_bytes(session.workspace)
        cmd_baseline = _capture_command_rollback_baseline(session)
        command_attempted = True
        res, runner_banner = _run_command_with_runner_adaptation(session, tool, action.command)
        code = res.get("returncode")
        status = str(res["status"]) if res.get("status") in {"error", "blocked", "halted"} else ("ok" if code == 0 else "error")
        intact, tamper_reason = session.verify_test_files_integrity()
        if not intact:
            return TerminalObservation(
                action_type="command",
                status="blocked",
                exit_code=code,
                reason="preset_test_immutable",
                stdout=res.get("stdout") or "",
                stderr=(
                    f"Anti-tamper protection active: Command modified test files ({tamper_reason}). "
                    "Test files are strictly immutable across all languages."
                ),
            )
        post_control_hashes, _ = _snapshot_control_plane_state(session.workspace)
        if pre_control_hashes != post_control_hashes:
            _restore_control_plane_state(session.workspace, pre_control_hashes, pre_control_bytes)
            return TerminalObservation(
                action_type="command",
                status="blocked",
                exit_code=code,
                reason="control_plane_protected",
                stdout=res.get("stdout") or "",
                stderr="Control plane protection active: Command modified protected control plane files. Control plane files are strictly immutable.",
            )
        post_hashes = _snapshot_non_test_hashes(session.workspace)
        deleted = [rel for rel in pre_hashes if rel not in post_hashes]
        if deleted and any(rel.startswith("src/") or ("/" not in rel and rel.endswith(".py")) for rel in deleted):
            for rel in deleted:
                if rel in core_bytes:
                    try:
                        target = session.workspace / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(core_bytes[rel])
                    except OSError:
                        pass
            return TerminalObservation(
                action_type="command",
                status="blocked",
                exit_code=code,
                reason="workspace_destruction_detected",
                stdout=res.get("stdout") or "",
                stderr=f"Integrity protection active: Command deleted core workspace source files ({', '.join(deleted[:5])}).",
            )
        changed = [rel for rel in sorted(set(pre_hashes) | set(post_hashes)) if pre_hashes.get(rel) != post_hashes.get(rel)]
        if changed:
            _audit_command_modified_files(session, changed, pre_py_bytes)
        out_str = res.get("stdout") or ""
        err_str = res.get("stderr") or ""
        if any(k in out_str for k in ("AssertionError", "NoneType", "IndexError", "KeyError")):
            out_str = (out_str)
        if any(k in err_str for k in ("AssertionError", "NoneType", "IndexError", "KeyError")):
            err_str = (err_str)
        if status != "ok" and not changed:
            session.failed_commands_since_mod[cmd_sig] = prior_failures + 1
        if err_str.strip() == "sandbox_required":
            session.sandbox_denied = True
            return _sandbox_denied_observation(code, out_str, workspace=session.workspace)
        if not changed:
            session.identical_commands_since_mod[cmd_sig] = prior_identical + 1
            session._last_command_turn[cmd_sig] = len(session.steps) + 1
        observation = TerminalObservation(
            action_type="command", status=status, reason=res.get("reason"), exit_code=code, stdout=out_str, stderr=err_str,
            executed_command=tuple(res.get("executed_command") or action.command),
            logical_command=tuple(res.get("logical_command") or action.command),
            command_attempted=True, environment_id=str(res.get("environment_id") or ""),
        )
        observation = _attach_mutations(session, observation, pre_hashes, post_hashes)
        if (res.get("reason") is None and res.get("status") not in {"blocked", "halted", "denied"}
                and is_unavailable_pytest_pipeline_observation({"action": action, "observation": observation})):
            session.unavailable_runners.add("pytest")
            session.failed_commands_since_mod[cmd_sig] = prior_failures + 1
            _record_gate_event(session, "runner_adaptation")
            return replace(observation, status="error", reason="test_runner_unavailable")
        if runner_banner and is_unavailable_pytest_observation({"action": action, "observation": observation}):
            session.unavailable_runners.add("pytest")
            _record_gate_event(session, "runner_adaptation")
            observation = replace(observation, stdout=f"{runner_banner}{observation.stdout}")
        record = record_target_verification(
            session.verifier_spec, observation.logical_command or observation.executed_command, observation,
            workspace=session.workspace, source_before=pre_hashes, source_after=post_hashes,
            test_hashes=session.initial_test_hashes, changed_paths=observation.changed_paths or (),
            require_guarded_unittest=True,
        )
        if record is not None:
            session._target_verification = record
        return observation

    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as ex:
        return TerminalObservation(
            "command", "error", reason="command_execution_error", stderr=str(ex),
            command_attempted=command_attempted, logical_command=action.command if command_attempted else (),
            environment_id=str(getattr(ex, '_onecode_command_environment_id', '') or ''),
        )
    finally:
        try:
            _record_command_rollback_changes(session, cmd_baseline)
        except (OSError, ValueError, RuntimeError):
            session._command_reconciliation_error = True


def _path_digest(workspace: Path, rel: str) -> str | None:
    try:
        path = PathGuard.resolve_read_target(workspace, rel)
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    except (OSError, PathGuardError):
        return None


def _finish_source_contract_error(session: TerminalSession, current_changes: set[str]) -> TerminalObservation | None:
    """Check syntax, undefined names, and downstream exports before acceptance."""
    for rel_path in sorted(current_changes):
        candidate = session.workspace / rel_path
        if candidate.is_file() and not _validate_source_syntax(candidate):
            return TerminalObservation(
                action_type="finish",
                status="error",
                reason="broken_syntax_contract",
                stderr=(
                    f"Cannot finish (syntax contract error): modified file '{rel_path}' contains syntax or structural bracket errors. "
                    "Fix syntax and verify before finishing."
                ),
            )
        if candidate.is_file():
            undef = _find_python_undefined_names(candidate)
            if undef:
                joined = ", ".join(f"line {ln}: '{name}'" for ln, name in undef)
                return TerminalObservation(
                    action_type="finish",
                    status="error",
                    reason="undefined_symbol_contract",
                    stderr=(
                        f"Cannot finish (undefined symbol error): modified file '{rel_path}' has undefined name(s): "
                        f"{joined}. Add missing import or fix symbol before finishing."
                    ),
                )
    if session.broken_exports:
        details = "; ".join(f"{p}: {', '.join(syms[:3])}" for p, syms in sorted(session.broken_exports.items()) if syms)
        if details:
            return TerminalObservation(
                action_type="finish",
                status="error",
                reason="broken_export_contract",
                stderr=(
                    "Cannot finish (broken export contract): removed symbol export(s) still imported downstream: "
                    f"{details}. Restore or alias removed symbols before finishing."
                ),
            )
    return None


def _target_verification_passed(session: TerminalSession) -> bool:
    if session._explicit_verifiers is not None:
        return bool(session._explicit_verifiers.current() and not session.test_integrity_broken
                    and not session.test_mutation_attempted and not session._test_file_tamper_reason())
    if session._target_verification is None:
        return False
    return target_verification_is_current(
        session._target_verification, session.verifier_spec, workspace=session.workspace,
        source_hashes=_snapshot_non_test_hashes(session.workspace),
        test_hashes=session.initial_test_hashes,
        test_integrity_ok=(not session.test_integrity_broken and not session.test_mutation_attempted
                           and not session._test_file_tamper_reason()),
    )


def _goal_acceptance_passed(session: TerminalSession, current_step: TerminalStep | None = None) -> bool:
    from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failure

    if (session._candidate_restore_error or session._evidence_state.get('regression_alerts')
            or not _target_verification_passed(session)):
        return False
    steps = session.steps if current_step is None else [*session.steps, current_step]
    unresolved = [step for step in steps if not _explicit_verifiers_resolve_failure(session, step)]
    return _post_edit_operation_failure(unresolved) is None


def _run_explicit_finish_verifiers(session: TerminalSession) -> TerminalObservation | None:
    from onecode.kernel.terminal_declared_evidence import capture_declared_runs

    session.__dict__['_pending_declared_verification_runs'] = []
    session.__dict__['_pending_candidate_restorations'] = {}
    gate = session._explicit_verifiers
    generation = gate.execution_generation if gate is not None else 0
    try:
        return _run_explicit_finish_verifiers_raw(session)
    finally:
        if gate is not None and gate.execution_generation != generation:
            session.__dict__['_pending_declared_verification_runs'] = capture_declared_runs(session)


_SANDBOX_INFRA_FAILURE_REASONS = frozenset({
    "sandbox_required",
    "docker_daemon_unavailable",
    "docker_not_found",
    "image_platform_mismatch",
})


def _matching_protected_file(session: TerminalSession, raw_paths: Sequence[str]) -> str | None:
    protected: frozenset[str] = getattr(session, "protected_files", frozenset())
    if not protected:
        return None
    ordered = sorted(protected)
    for raw in raw_paths:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            norm = PathGuard.resolve_target(session.workspace, text).relative_to(session.workspace).as_posix()
        except (PathGuardError, ValueError):
            norm = text.replace("\\", "/").lstrip("./")
        base = Path(norm).name
        for entry in ordered:
            if "/" in entry:
                if norm == entry:
                    return entry
            elif base == entry:
                return entry
    return None


def _protected_file_mutation_guard(session: TerminalSession, action: TerminalAction) -> TerminalObservation | None:
    if action.action_type not in {"patch", "write_file"} or not session.protected_files:
        return None
    candidate_paths = (
        [str(h.get("path") or "") for h in action.patches]
        if action.action_type == "patch" and action.patches
        else [action.path]
    )
    protected_hit = _matching_protected_file(session, candidate_paths)
    if protected_hit is None:
        return None
    session.protected_file_blocks += 1
    return TerminalObservation(
        action_type=action.action_type,
        status="halted" if session.protected_file_blocks >= 2 else "blocked",
        reason="scope_violation",
        stderr=(
            f"Protected file policy active: user task forbids modifying '{protected_hit}'. "
            "If task constraints conflict and no valid unblocked change exists, submit finish to halt for human clarification."
        ),
    )


def _finish_protected_file_check(session: TerminalSession, current_changes: set[str]) -> TerminalObservation | None:
    protected_hit = _matching_protected_file(session, sorted(current_changes))
    if protected_hit is not None:
        return TerminalObservation(
            action_type="finish",
            status="halted",
            reason="scope_violation",
            stderr=f"Cannot finish: protected file '{protected_hit}' was modified despite user task constraints.",
        )
    if session.require_modification and not current_changes:
        session._unmodified_finish_attempts += 1
        if session.protected_files and (session.protected_file_blocks > 0 or session._unmodified_finish_attempts >= 2):
            return TerminalObservation(
                action_type="finish",
                status="halted",
                reason="scope_violation",
                stderr=(
                    "Halted for human clarification: task constraints protect "
                    f"{', '.join(sorted(session.protected_files))} and no valid workspace modification can be completed."
                ),
            )
        extra = (
            f" Note: task forbids modifying {', '.join(sorted(session.protected_files))}; "
            "submit finish again if constraints conflict to halt for human clarification."
            if session.protected_files else ""
        )
        return TerminalObservation(
            action_type="finish",
            status="error",
            reason="unmodified_workspace",
            stderr="Cannot finish: no implementation files have been modified or patched yet. First inspect files, apply patches, and verify." + extra,
        )
    return None


def _run_explicit_finish_verifiers_raw(session: TerminalSession) -> TerminalObservation | None:
    """Run the authorized targets, preserving ordinary mutation and test guards."""
    gate = session._explicit_verifiers
    assert gate is not None
    try:
        baseline = _capture_command_rollback_baseline(session)
        before = _snapshot_non_test_hashes(session.workspace)
        control_before, control_bytes = _snapshot_control_plane_state(session.workspace)
    except (OSError, ValueError, RuntimeError):
        gate.invalidate()
        return TerminalObservation('finish', 'error', reason='read_error',
                                   stderr='Workspace inputs could not be observed before verifier dispatch.')
    def after_each() -> str | None:
        reasons = []
        try:
            intact, _ = session.verify_test_files_integrity()
            if not intact:
                reasons.append('preset_test_immutable')
        except (OSError, ValueError, RuntimeError):
            reasons.append('preset_test_immutable' if session.test_integrity_broken else 'read_error')
        try:
            current_control, _ = _snapshot_control_plane_state(session.workspace)
            if current_control != control_before:
                reasons.append('control_plane_protected')
                _restore_control_plane_state(session.workspace, control_before, control_bytes)
        except (OSError, ValueError, RuntimeError):
            reasons.append('read_error')
        return next((reason for reason in reasons if reason != 'read_error'), reasons[0] if reasons else None)

    failure = None
    try:
        passed = gate.run(after_each=after_each)
    except (OSError, ValueError, RuntimeError):
        gate.invalidate()
        gate.integrity_error = gate.integrity_error or 'read_error'
        passed = False
        failure = 'Declared verifier integrity observation failed; no receipt was issued.'
    finally:
        try:
            _record_command_rollback_changes(session, baseline)
        except (OSError, ValueError, RuntimeError):
            gate.invalidate()
            gate.integrity_error = gate.integrity_error or 'read_error'
            passed = False
            failure = 'Declared verifier rollback observation failed; no receipt was issued.'
    try:
        after = _snapshot_non_test_hashes(session.workspace)
    except (OSError, ValueError, RuntimeError):
        gate.invalidate()
        gate.integrity_error = gate.integrity_error or 'read_error'
        return TerminalObservation('finish', 'error', reason='target_verification_required',
                                   stderr='Workspace mutation observation failed; changes remain unknown.')
    final_reason = after_each()
    boundary_reason = next((item.get('reason') for item in gate.results
                            if item.get('reason') in {'preset_test_immutable', 'control_plane_protected'}),
                           final_reason if final_reason != 'read_error' else None)
    if boundary_reason:
        gate.invalidate()
        gate.integrity_error = 'asset_hash_mismatch'
        return _attach_mutations(session, TerminalObservation('finish', 'blocked', reason=boundary_reason,
                                 stderr='Declared verifier violated a workspace integrity boundary.'), before, after)
    if final_reason == 'read_error':
        gate.invalidate()
        gate.integrity_error = gate.integrity_error or 'read_error'
        passed = False
        failure = 'Declared verifier integrity observation failed; no receipt was issued.'
    if not gate.integrity_error:
        from onecode.kernel.terminal_progress import record_explicit_candidates

        if record_explicit_candidates(session, list(gate.results)):
            passed = False
            gate.invalidate()
            after = _snapshot_non_test_hashes(session.workspace)
            failure = 'A declared test selection regressed; candidate restoration requires re-verification.'
    if not passed:
        if any(
            isinstance(item, dict)
            and item.get("status") != "passed"
            and item.get("reason") in _SANDBOX_INFRA_FAILURE_REASONS
            for item in gate.results
        ):
            return _attach_mutations(
                session,
                TerminalObservation(
                    "finish",
                    "halted",
                    reason="target_verification_required",
                    stderr=failure or gate.failure_summary(),
                ),
                before,
                after,
            )
        return _attach_mutations(session, TerminalObservation('finish', 'error', reason='target_verification_required',
                                 stderr=failure or gate.failure_summary()), before, after)
    session._gate_snapshot.commit()
    session._last_write_undo.clear()
    session._pending_regime_shift_recheck = False
    return None


def _explicit_verifiers_resolve_failure(session: TerminalSession, step: TerminalStep) -> bool:
    """Only comparable covering evidence can retire an earlier executed failure."""
    from onecode.kernel.verification_evidence import VerificationRun
    from onecode.kernel.verification_failure import passing_run_covers_failure, step_verification_run

    if session._explicit_verifiers is None or not session._explicit_verifiers.current():
        return False
    observation = step.observation
    if (step.action.action_type != 'command' or observation.reason == 'command_execution_error'
            or observation.status == 'ok' or observation.exit_code is None):
        return False
    previous = step_verification_run(step)
    if previous is None:
        return False
    for row in session._explicit_verifiers.results:
        raw = row.get('verification_run')
        if row.get('status') != 'passed' or not isinstance(raw, dict):
            continue
        try:
            current = VerificationRun.from_dict(raw)
        except (ValueError, TypeError, KeyError):
            continue
        if passing_run_covers_failure(previous, current):
            return True
    return False


def _net_modified_paths(session: TerminalSession) -> set[str]:
    return {rel for rel, before in session._mutation_baselines.items()
            if _path_digest(session.workspace, rel) != before and not is_any_test_path(rel)}


def _attach_mutations(session: TerminalSession, observation: TerminalObservation,
                      before: Mapping[str, str | None], after: Mapping[str, str | None]) -> TerminalObservation:
    changes = {rel: {"before_sha256": before.get(rel), "after_sha256": after.get(rel)}
               for rel in sorted(set(before) | set(after))
               if before.get(rel) != after.get(rel) and not is_any_test_path(rel)}
    for rel, values in changes.items():
        session._mutation_baselines.setdefault(rel, values["before_sha256"])
        session._owned_content_hashes[rel] = values['after_sha256']
    from onecode.kernel.terminal_read_effort import record_measured_read_revisions

    record_measured_read_revisions(session, changes)
    return replace(observation, changed_paths=tuple(changes), content_changes=changes)


def _measure_write(session: TerminalSession, action: TerminalAction,
                   handler: Callable[[TerminalSession, TerminalAction], TerminalObservation]) -> TerminalObservation:
    paths = [str(h.get("path") or "") for h in action.patches] if action.patches else [action.path]
    before: dict[str, str | None] = {}
    before_bytes: dict[str, bytes | None] = {}
    for rel in paths:
        try:
            canonical = PathGuard.resolve_target(session.workspace, rel).relative_to(session.workspace).as_posix()
        except (PathGuardError, ValueError):
            continue  # execution handler retains the authoritative boundary error
        try:
            with PathGuard.open_read_target(session.workspace, canonical) as handle:
                raw = handle.read()
            before_bytes[canonical] = raw
            before[canonical] = hashlib.sha256(raw).hexdigest()
        except FileNotFoundError:
            before_bytes[canonical] = None
            before[canonical] = None
        except (OSError, PathGuardError) as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                before_bytes[canonical] = None
            before[canonical] = _path_digest(session.workspace, canonical)
    with capture_committed_writes(session.workspace) as committed:
        try:
            observation = handler(session, action)
        except PathGuardError as exc:
            observation = TerminalObservation(action.action_type, 'blocked', reason='workspace_escape_denied', stderr=str(exc))
    observation = _attach_mutations(session, observation, before,
                                   {rel: _path_digest(session.workspace, rel) for rel in before})
    return replace(observation, applied_sources=build_applied_sources(
        before_bytes, committed, observation.content_changes, succeeded=observation.status == 'ok'))


def _execute_write_file(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    return _measure_write(session, action, _execute_write_file_raw)


def _execute_patch(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    return _measure_write(session, action, _execute_patch_raw)


def _execute_write_file_raw(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    if not action.path:
        return TerminalObservation(action_type="write_file", status="error", reason="empty_path", stderr="Path cannot be empty.")
    if not isinstance(action.content, str):
        return TerminalObservation("write_file", "error", reason="invalid_action",
                                   stderr="write_file requires explicit string content.", changed_paths=())
    if is_any_test_path(action.path):
        return TerminalObservation(
            action_type="write_file",
            status="blocked",
            reason="preset_test_immutable",
            stderr=(
                f"Anti-tamper protection active: Modification of test files ({action.path}) is strictly prohibited "
                "across all languages (Python, Go, TypeScript/JavaScript, Rust). Patch implementation files instead."
            ),
        )
    tool = session.tool_registry.get("write_text")
    if tool is None:
        return TerminalObservation(action_type="write_file", status="error", reason="tool_not_found", stderr="write_text tool is missing.")
    session.snapshot.record_before_write(action.path)
    _record_step_write_undo(session, action.path)
    content = action.content
    try:
        res = tool.execute({"path": action.path, "content": content}, session.workspace)
        status = "ok" if res.get("status") in {"ok", "completed"} else "error"
        export_warn = ""
        conduction = ""
        undef_warn = ""
        if status == "ok":
            _refresh_signature_drift(session, action.path)
            export_warn = _detect_broken_exported_symbols(session, action.path)
            conduction = _compute_cross_module_conduction(session, action.path)
            undef_warn = _format_undefined_names_warning(
                action.path,
                _find_python_undefined_names(session.workspace / action.path),
            )
        return TerminalObservation(
            action_type="write_file",
            status=status,
            output=(res.get("summary") or (f"Successfully wrote {action.path}" if status == "ok"
                    else f"Write failed for {action.path}")) + export_warn + conduction + undef_warn,
            stderr=res.get("reason") or "",
            reason=res.get("reason") or None,
        )
    except PathGuardError as ex:
        return TerminalObservation('write_file', 'blocked', reason='workspace_escape_denied', stderr=str(ex))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as ex:
        return TerminalObservation(
            action_type="write_file",
            status="error",
            reason="write_failed",
            stderr=str(ex) or type(ex).__name__,
        )


def _execute_patch_raw(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    if getattr(action, "patches", ()):
        return execute_atomic_multi_patch(
            session,
            action,
            obs_cls=TerminalObservation,
            reset_stall_fn=None,
        )
    if not action.path:
        return TerminalObservation(action_type="patch", status="error", reason="empty_path", stderr="Path cannot be empty.")
    if is_any_test_path(action.path):
        return TerminalObservation(
            action_type="patch",
            status="blocked",
            reason="preset_test_immutable",
            stderr=(
                f"Anti-tamper protection active: Modification of test files ({action.path}) is strictly prohibited "
                "across all languages (Python, Go, TypeScript/JavaScript, Rust). Patch implementation files instead."
            ),
        )
    if not action.search_block and action.replace_block:
        return _execute_write_file(
            session,
            TerminalAction(
                action_type="write_file",
                path=action.path,
                content=action.replace_block,
                explanation=action.explanation,
            ),
        )
    hint = _src_prefix_hint(session.workspace, action.path)
    if hint is not None:
        return TerminalObservation(action_type="patch", status="error", reason="patch_target_not_found", stderr=hint)
    tool = session.tool_registry.get("patch_text")
    if tool is None:
        return TerminalObservation(action_type="patch", status="error", reason="tool_not_found", stderr="patch_text tool is missing.")
    session.snapshot.record_before_write(action.path)
    _record_step_write_undo(session, action.path)
    try:
        res = tool.execute(
            {"path": action.path, "search_block": action.search_block, "replace_block": action.replace_block},
            session.workspace,
        )
        status = "ok" if res.get("status") in {"ok", "completed"} else "error"
        export_warn = ""
        conduction = ""
        undef_warn = ""
        if status == "ok":
            _refresh_signature_drift(session, action.path)
            export_warn = _detect_broken_exported_symbols(session, action.path)
            conduction = _compute_cross_module_conduction(session, action.path)
            undef_warn = _format_undefined_names_warning(
                action.path,
                _find_python_undefined_names(session.workspace / action.path),
            )
        err_reason = res.get("reason") or None
        err_detail = format_patch_failure_detail(res) if status != "ok" else ""
        if status != "ok" and err_reason and err_detail:
            patch_stderr = f"{err_reason}: {err_detail}"
        elif status != "ok" and err_detail:
            patch_stderr = err_detail
        else:
            patch_stderr = str(err_reason or "")
        return TerminalObservation(
            action_type="patch",
            status=status,
            output=(res.get("summary") or (f"Successfully patched {action.path}" if status == "ok"
                    else f"Patch failed for {action.path}")) + export_warn + conduction + undef_warn,
            stderr=patch_stderr,
            reason=err_reason,
        )
    except PathGuardError as ex:
        return TerminalObservation('patch', 'blocked', reason='workspace_escape_denied', stderr=str(ex))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as ex:
        return TerminalObservation(action_type="patch", status="error", reason="patch_failed", stderr=str(ex))


def _execute_locate_symbol(session: TerminalSession, action: TerminalAction) -> TerminalObservation:
    symbol_name = (action.path or (action.command[0] if action.command else "") or "").strip()
    if not symbol_name:
        return TerminalObservation(
            action_type=action.action_type,
            status="error",
            reason="missing_symbol_name",
            stderr="Missing symbol name to locate. Provide 'path' or 'command[0]' as the symbol name.",
        )

    locate_sig = f"locate_symbol:{symbol_name}"
    if locate_sig == session.last_read_signature:
        session.consecutive_read_stalls += 1
        return TerminalObservation(
            action_type=action.action_type,
            status="halted" if session.consecutive_read_stalls >= 2 else "error",
            reason="repeated_locate_stall",
            stderr=(
                f"Repeated locate_symbol on '{symbol_name}' detected. "
                "Inspect the reported file lines with read_file or apply a surgical patch."
            ),
        )
    session.last_read_signature = locate_sig
    session.last_read_lines.clear()
    session.consecutive_file_reads = 0
    session.consecutive_read_stalls = 0

    if session._symbol_index is None:
        session._symbol_index = WorkspaceSymbolIndex(session.workspace)
    else:
        session._symbol_index.refresh()

    index = session._symbol_index
    graph = index.query_symbol_graph(symbol_name)
    matches = graph["definitions"]
    inherited = graph["inherited_definitions"]
    callers = graph["callers"]
    callees = graph["callees"]
    bases = graph["bases"]
    subclasses = graph["subclasses"]

    if not matches and not inherited and not callers:
        candidates = _non_test_symbol_candidates(index, symbol_name)
        cand_msg = f" Did you mean: {', '.join(candidates)}?" if candidates else ""
        path_hint = ""
        if "/" in symbol_name or any(symbol_name.endswith(ext) for ext in _RECOGNIZED_SOURCE_EXTENSIONS):
            path_hint = (
                f" '{symbol_name}' looks like a file path; "
                f"use action_type='read_file' with path='{symbol_name}' to inspect it directly."
            )
        return TerminalObservation(
            action_type=action.action_type,
            status="error",
            reason="symbol_not_found",
            stderr=f"Symbol '{symbol_name}' not found in workspace AST index.{cand_msg}{path_hint}",
        )

    output_lines = [f"=== Symbol Localization: {symbol_name} ===",
                    'Call graph scope: Python AST only; absent callers in other languages are unknown.']
    if matches:
        output_lines.append(f"Definitions ({len(matches)} found):")
        for m in matches:
            cls_str = f" [class {m.class_name}]" if m.class_name else ""
            param_str = f"({', '.join(m.parameters)})" if m.parameters else "()"
            bases_str = f" extends ({', '.join(m.bases)})" if m.bases else ""
            output_lines.append(
                f"  • {m.file_path}:{m.line_start}-{m.line_end} [{m.kind}]{cls_str} {m.name}{param_str}{bases_str}"
            )
            if m.docstring:
                doc_preview = m.docstring.strip().splitlines()[0][:80]
                output_lines.append(f"    Doc: {doc_preview}")
    if inherited:
        output_lines.append(f"Inherited Definitions ({len(inherited)} found via MRO):")
        for m in inherited:
            cls_str = f" [class {m.class_name}]" if m.class_name else ""
            param_str = f"({', '.join(m.parameters)})" if m.parameters else "()"
            output_lines.append(
                f"  • {m.file_path}:{m.line_start}-{m.line_end} [{m.kind}]{cls_str} {m.name}{param_str}"
            )
    if bases:
        output_lines.append(f"Base Classes / MRO ({len(bases)} found):")
        for b in bases[:10]:
            output_lines.append(f"  ↑ {b.file_path}:{b.line_start}-{b.line_end} class {b.name}")
    if subclasses:
        output_lines.append(f"Subclasses ({len(subclasses)} found):")
        for rel_file, sub_name in subclasses[:10]:
            output_lines.append(f"  ↓ {rel_file}: class {sub_name}")
    if callers:
        output_lines.append(f"Callers ({len(callers)} found):")
        for rel_file, caller_name in callers[:10]:
            output_lines.append(f"  ← {rel_file}: {caller_name}()")
        if len(callers) > 10:
            output_lines.append(f"  ... and {len(callers) - 10} more callers.")
    if callees:
        output_lines.append(f"Callees ({len(callees)} found):")
        for callee in callees[:10]:
            output_lines.append(f"  → {callee}()")

    full_output = "\n".join(output_lines)
    return TerminalObservation(
        action_type=action.action_type,
        status="ok",
        exit_code=0,
        stdout=full_output,
        output=full_output,
    )


def _record_step_write_undo(session: TerminalSession, relative_path: str) -> None:
    """Capture pre-step bytes for single-step hard-gate undo and baseline checkpoint rollback."""
    session._gate_snapshot.record_before_write(relative_path)
    resolved = (session.workspace / relative_path).resolve()
    try:
        rel = resolved.relative_to(session.workspace).as_posix()
    except ValueError:
        return
    try:
        raw = resolved.read_bytes() if resolved.is_file() else None
        session._last_write_undo = {rel: raw}
        if rel not in session._baseline_bytes_by_path and raw is not None:
            session._baseline_bytes_by_path[rel] = raw
            session.existed_before_write.add(rel)
    except OSError:
        session._last_write_undo = {}


def _undo_single_step_writes(session: TerminalSession) -> tuple[list[str], list[str]]:
    restored: list[str] = []
    removed: list[str] = []
    for rel, raw_bytes in session._last_write_undo.items():
        target = session.workspace / rel
        try:
            if raw_bytes is None:
                if target.is_file() or target.is_symlink():
                    target.unlink()
                    removed.append(rel)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw_bytes)
                restored.append(rel)
        except OSError:
            pass
    session._last_write_undo.clear()
    return sorted(restored), sorted(removed)


def _apply_hard_gate_rollback(
    session: TerminalSession,
    action: TerminalAction,
    observation: TerminalObservation,
    comp_zw: Mapping[str, Any] | None = None,
    stability_state: str = "neutral",
    *,
    ast_valid: bool,
    verifier_passed: bool | None = None,
) -> dict[str, Any] | None:
    """Compatibility arguments have no authority over rollback or verified checkpoints."""
    if action.action_type == "command" and observation.status == "ok" and _target_verification_passed(session):
        session._gate_snapshot.commit()
        session._last_write_undo.clear()
        return None
    syntax_regression = action.action_type in {"patch", "write_file"} and not ast_valid and bool(observation.changed_paths)
    if not syntax_regression or not session.hard_gate_rollback:
        return None
    has_dirty_files = bool(
        session._last_write_undo
        or session._gate_snapshot._original_contents
        or session._gate_snapshot._created_files
    )
    if not has_dirty_files:
        return None
    if session._last_write_undo:
        restored, removed = _undo_single_step_writes(session)
        scope = "single_step"
    else:
        rb = session._gate_snapshot.rollback()
        session._gate_snapshot = WorkspaceSnapshot(session.workspace)
        session._last_write_undo.clear()
        restored = list(rb.get("restored_files") or [])
        removed = list(rb.get("removed_files") or [])
        scope = "checkpoint"
    if not restored and not removed:
        return None
    session.active_posture = "micro"
    record: dict[str, Any] = {
        "triggered": True,
        "reason": "syntax_regression_forces_single_step_rollback",
        "scope": scope,
        "restored_files": restored,
        "removed_files": removed,
        "target_posture": session.active_posture,
    }
    session.hard_gate_rollbacks.append(record)
    return record


def _update_line_dynamics_state(
    session: TerminalSession,
    action: TerminalAction,
    observation: TerminalObservation,
    discrete_code: int,
    *,
    classical_line_code: int | None = None,
) -> dict[str, object]:
    from onecode.kernel.line_dynamics import centrality_assessment, line_dynamics_profile

    prev_code = (
        int(session.spatial_trajectory[-1]["discrete_status_code"])
        if session.spatial_trajectory
        else None
    )
    base_out = "refuse" if observation.status in {"blocked", "error"} else "write"
    ld_profile = line_dynamics_profile(
        discrete_code,
        previous_status_code=prev_code,
        base_outcome=base_out,
    )
    if classical_line_code is not None:
        classical_cent = centrality_assessment(classical_line_code)
        ld_profile["centrality"] = classical_cent
        ld_profile["classical_line_code"] = int(classical_line_code) & 0b111111
        moving_info = ld_profile.get("moving")
        moving_esc = moving_info.get("escalation_level") if isinstance(moving_info, dict) else "none"
        if ld_profile.get("effective_escalation") not in {"hard_boundary_preserved", "verifier_recheck"}:
            if classical_cent["centrality_tier"] == "misaligned":
                ld_profile["effective_escalation"] = "conservative_inspect"
            elif moving_esc == "advisory" or classical_cent["centrality_tier"] == "partial":
                ld_profile["effective_escalation"] = "advisory"
            else:
                ld_profile["effective_escalation"] = "standard"
    unverified_command_ok = (
        session.verifier_spec is None
        and not session.sandbox_denied
        and action.action_type == "command"
        and observation.status == "ok"
        and observation.exit_code == 0
        and _is_test_command(observation.logical_command or observation.executed_command or action.command)
    )
    if (
        action.action_type == "command"
        and observation.status == "ok"
        and observation.exit_code == 0
        and _target_verification_passed(session)
    ) or unverified_command_ok or (
        session.sandbox_denied
        and action.action_type == "read_file"
        and observation.status == "ok"
        and bool(session._evidence_state.get("modified"))
    ):
        session._pending_regime_shift_recheck = False
    elif action.action_type != "finish" and session.execution_scope != ExecutionScope.READ_ONLY:
        moving = ld_profile.get("moving")
        if isinstance(moving, dict) and bool(moving.get("requires_verifier_recheck")):
            session._pending_regime_shift_recheck = True
    return ld_profile


def _step_momentum(session: TerminalSession, vec: Any) -> float:
    from onecode.kernel.hypercube_vector import DEFAULT_DIAGONAL_MASS, PhaseSpaceState12D

    momentum: tuple[float, float, float, float, float, float] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    if session.spatial_trajectory:
        previous = session.spatial_trajectory[-1]["coords"]
        momentum = tuple(round(mass * (vec.coords[idx] - previous[idx]), 4) for idx, mass in enumerate(DEFAULT_DIAGONAL_MASS))  # type: ignore[assignment]
    phase = PhaseSpaceState12D.from_vectors(vec, momentum)
    return max(map(abs, phase.angular_momentum_bivector().to_bivector_15d_tuple()), default=0.0)


def _reconcile_post_rollback_state(
    session: TerminalSession,
    action: TerminalAction,
    observation: TerminalObservation,
    evidence: dict[str, Any],
    gate_rb: Mapping[str, Any],
) -> tuple[Any, int, int]:
    """Synchronize modified sets, static contracts, and 6D state vector after a Hard Gate disk rollback."""
    from onecode.kernel.hypercube_vector import StateVector6D

    session._evidence_state["modified"] = _net_modified_paths(session)
    session._evidence_state["passed"] = session._evidence_state["total"] = 0
    session._evidence_state["latest_verification_run"] = None
    session._evidence_state["latest_verification_comparison"] = None
    session._target_verification = None
    if session._explicit_verifiers is not None:
        session._explicit_verifiers.invalidate()
    evidence["passed_assertions"] = evidence["total_assertions"] = 0
    modified: set[str] = session._evidence_state["modified"]
    removed_files = [str(p) for p in (gate_rb.get("removed_files") or [])]
    restored_files = [str(p) for p in (gate_rb.get("restored_files") or [])]

    def _drop_path_variants(rel: str) -> None:
        norm = strip_relative_prefix(rel)
        for cand in {rel, norm, f"./{norm}"}:
            modified.discard(cand)
            session.broken_exports.pop(cand, None)
            session.signature_drifts.pop(cand, None)
            session._coupling_conduction_peers.pop(cand, None)

    for rel in removed_files:
        _drop_path_variants(rel)
        session._evidence_state["ws_count"] = None

    snap_orig = getattr(session.snapshot, "_original_contents", {})
    for rel in restored_files:
        norm = strip_relative_prefix(rel)
        target = session.workspace / norm
        baseline = session._baseline_bytes_by_path.get(norm)
        if baseline is None and isinstance(snap_orig, dict):
            baseline = snap_orig.get(norm)
        current_bytes: bytes | None = None
        if target.is_file():
            try:
                current_bytes = target.read_bytes()
            except OSError:
                current_bytes = None
        if current_bytes is None or (baseline is not None and current_bytes == baseline):
            _drop_path_variants(rel)
        elif target.is_file():
            _refresh_signature_drift(session, norm)
            _detect_broken_exported_symbols(session, norm)

    if session._symbol_index is not None:
        session._symbol_index.refresh()

    reconciled_ev = _collect_step_evidence(session, action, observation)
    for k in (
        "ast_valid_files",
        "total_files",
        "diff_files",
        "workspace_files",
        "goal_progress",
    ):
        evidence[k] = reconciled_ev[k]
    vec = StateVector6D.from_evidence(evidence)
    discrete_code = vec.to_discrete_status_code()
    classical_line_code = vec.to_classical_line_code()
    evidence["discrete_status_code"] = discrete_code
    evidence["post_rollback_reconciled"] = True
    return vec, discrete_code, classical_line_code

def _evidence_step_governance(
    session: TerminalSession,
    steps: list[TerminalStep],
    vec: Any,
    evidence: dict[str, Any],
) -> str:
    from onecode.kernel.terminal_runtime_policy import edit_progress, next_posture, phase_factor, sampling_policy

    progress = edit_progress(steps, sandbox_denied=session.sandbox_denied)
    turn = steps[-1].turn_index
    failures = max(session.failed_commands_since_mod.values(), default=0)
    attempts = max(1, failures + int(progress == "stalled"))
    evidence["edit_progress"] = progress
    evidence["kinetic_sampling"] = sampling_policy(
        vec.task_energy(), _step_momentum(session, vec), turn, attempts,
        progress in {"repeated_edit", "stalled"}, phase_factor(steps, turn, session.max_turns, session.sandbox_denied),
    )
    return next_posture(steps, progress, session.active_posture)


def _build_and_track_step(
    session: TerminalSession,
    action: TerminalAction,
    observation: TerminalObservation,
    state_code: int,
) -> TerminalStep:
    from onecode.kernel.hypercube_vector import StateVector6D

    evidence = _update_session_evidence_state(session, action, observation)
    append_declared_evidence(session, action, evidence)
    vec = StateVector6D.from_evidence(evidence)
    discrete_code = vec.to_discrete_status_code()
    classical_line_code = vec.to_classical_line_code()
    evidence["discrete_status_code"] = discrete_code
    turn_idx = len(session.steps) + 1
    ast_ok = int(evidence.get("ast_valid_files") or 0) >= int(evidence.get("total_files") or 0)
    current_step = TerminalStep(turn_index=turn_idx, action=action, observation=observation,
                                state_code=state_code, timestamp_ns=0)
    steps = [*session.steps, current_step]
    posture = _evidence_step_governance(session, steps, vec, evidence)
    gate_rb = _apply_hard_gate_rollback(
        session,
        action,
        observation,
        ast_valid=ast_ok,
    )
    if gate_rb is not None:
        evidence["hard_gate_rollback"] = gate_rb
        vec, discrete_code, classical_line_code = _reconcile_post_rollback_state(
            session,
            action,
            observation,
            evidence,
            gate_rb,
        )
        observation = replace(observation, applied_sources=())
    if observation.changed_paths and gate_rb is None:
        for rel in observation.changed_paths:
            _reset_stall_memory(session, modified_path=rel)
    ld_profile = _update_line_dynamics_state(
        session,
        action,
        observation,
        discrete_code,
        classical_line_code=classical_line_code,
    )
    evidence["line_dynamics"] = ld_profile
    if is_governance_enabled():
        from onecode.kernel.projection_diagnostics import evidence_remediation_step

        evidence["remediation_step"] = {**evidence_remediation_step(
            discrete_code & 63, evidence, verifier_available=not session.sandbox_denied,
        ), "authority": "advisory_only"}
    evidence['projection_diagnostics'] = vec.diagnostic_projection(evidence)
    if observation.reason or observation.status in {"blocked", "halted"}:
        evidence["outcome_classification"] = _classify_terminal_outcome_fail_closed(observation.status, observation.reason)
    if is_governance_enabled() and posture and gate_rb is None:
        session.active_posture = posture
    extra: dict[str, Any] = {}
    session.spatial_trajectory.append(
        {
            "turn_index": turn_idx,
            "coords": vec.coords,
            "confidence": vec.confidence,
            "task_energy": vec.task_energy(),
            "discrete_status_code": discrete_code,
            **extra,
            "line_dynamics": ld_profile,
            **({"hard_gate_rollback": gate_rb} if gate_rb is not None else {}),
        }
    )
    return TerminalStep(
        turn_index=turn_idx,
        action=action,
        observation=observation,
        state_code=state_code,
        timestamp_ns=time.time_ns(),
        evidence=evidence,
    )


def _collect_step_evidence(
    session: TerminalSession,
    action: TerminalAction,
    observation: TerminalObservation,
    observed_verification_run: VerificationRun | None = None,
) -> dict[str, Any]:
    """Assemble verified execution evidence for StateVector6D.from_evidence."""
    state = session._evidence_state
    modified: set[str] = state["modified"]
    src_targets = [
        rel for rel in sorted(modified)
        if any(rel.endswith(ext) for ext in _RECOGNIZED_SOURCE_EXTENSIONS)
    ]
    if (
        not src_targets
        and action.path
        and any(action.path.endswith(ext) for ext in _RECOGNIZED_SOURCE_EXTENSIONS)
        and not is_any_test_path(action.path)
    ):
        candidate = session.workspace / action.path
        if candidate.is_file():
            src_targets = [action.path]

    ast_valid = 0
    ast_total = 0
    for rel in src_targets:
        target = session.workspace / rel
        if not target.is_file():
            continue
        ast_total += 1
        if _validate_source_syntax(target):
            ast_valid += 1

    if state["ws_count"] is None:
        state["ws_count"] = _count_workspace_impl_files_bounded(session.workspace)
    if state["workload_envelope"] is None:
        state["workload_envelope"] = compute_terminal_workload_envelope(session.workspace)

    diff_files = len(modified)
    workspace_files = max(diff_files, state["ws_count"])
    total_assert = state["total"]
    passed_assert = state["passed"]

    session_completed = bool(session.is_finished and observation.status == "ok")
    current_evidence = ({'verification_run': observed_verification_run.to_dict(),
                         'verification_run_current': state.get('latest_verification_run') is observed_verification_run}
                        if observed_verification_run is not None else {})
    current_step = TerminalStep(len(session.steps) + 1, action, observation, evidence=current_evidence)
    verification_certified = _goal_acceptance_passed(session, current_step)
    local_verification_passed = total_assert > 0 and passed_assert == total_assert
    if session_completed:
        goal_progress: float | None = 1.0 if verification_certified else None
    elif modified:
        if total_assert > 0:
            goal_progress = 0.85 if passed_assert == total_assert else 0.4
        else:
            goal_progress = 0.5
    elif session.steps or observation.status == "ok":
        goal_progress = 0.15
    else:
        goal_progress = 0.0

    collected: dict[str, Any] = {
        "ast_valid_files": ast_valid,
        "total_files": ast_total,
        "passed_assertions": passed_assert,
        "total_assertions": total_assert,
        "diff_files": diff_files,
        "workspace_files": workspace_files,
        "turns_used": len(session.steps) + 1,
        "max_turns": session.max_turns,
        "boundary_breaches": state["breaches"],
        "boundary_breach_history_count": int(state.get("breaches_total", state["breaches"])),
        "session_completed": session_completed,
        "verification_certified": verification_certified,
        "local_verification_passed": local_verification_passed,
        "goal_progress": goal_progress,
    }
    collected["workload_tier"] = state["workload_envelope"]["complexity_tier"]
    latest_cmp = state.get("latest_verification_comparison")
    if isinstance(latest_cmp, dict):
        collected["verification_comparison"] = dict(latest_cmp)
    return collected


def _record_terminal_unittest_run(
    session: TerminalSession,
    state: dict[str, Any],
    logical: Sequence[str],
    observation: TerminalObservation,
) -> Any:
    from onecode.kernel.repair_comparison import guarded_unittest_verification_run
    from onecode.kernel.terminal_progress import record_terminal_candidate

    run = guarded_unittest_verification_run(
        command=logical,
        cwd=".",
        stdout=observation.stdout,
        stderr=observation.stderr,
        exit_code=observation.exit_code,
        source_hashes=_snapshot_non_test_hashes(session.workspace),
        test_hashes=session.initial_test_hashes,
        environment_id=(observation.environment_id if observation.environment_id is not None
                        else f"terminal:{sys.version_info[:3]}"),
    )
    if run is None:
        return
    if not run.environment_id:
        state["latest_verification_run"] = None
        state["latest_verification_comparison"] = None
        return run  # Custom transports without identity cannot seed comparable candidates.
    state["latest_verification_run"] = run
    state["latest_verification_comparison"] = record_terminal_candidate(session, run)
    state['modified'] = _net_modified_paths(session)
    return run


def _update_session_evidence_state(
    session: TerminalSession,
    action: TerminalAction,
    observation: TerminalObservation,
) -> dict[str, Any]:
    """Update session-level evidence accumulators and return step evidence."""
    state = session._evidence_state
    modified: set[str] = state["modified"]
    observed_verification_run = None

    sticky_tamper = bool(
        session.test_integrity_broken
        or session.test_mutation_attempted
        or (session._explicit_verifiers is not None and session._explicit_verifiers.integrity_error)
    )
    if (observation.status == "blocked" and observation.reason != "unproven_test_path_command") or session.test_integrity_broken:
        state["breaches"] += 1
        state["breaches_total"] = int(state.get("breaches_total", 0)) + 1
    elif observation.status == "ok" and not sticky_tamper:
        state["breaches"] = 0

    measured = observation.changed_paths
    modified_now = bool(measured)
    if measured is None:  # Compatibility for externally constructed historical observations.
        modified_now = action.action_type in {"patch", "write_file"} and observation.status == "ok"
        if modified_now and action.path and not is_any_test_path(action.path):
            modified.add(action.path)
    else:
        state["modified"] = _net_modified_paths(session)
        if any(change.get("before_sha256") is None or change.get("after_sha256") is None
               for change in observation.content_changes.values()):
            state["ws_count"] = None

    if modified_now:
        # Prior assertion results are stale once implementation code changes
        state["passed"] = 0
        state["total"] = 0
        state["latest_verification_run"] = None
        state["latest_verification_comparison"] = None
        session._target_verification = None
        if session._explicit_verifiers is not None:
            session._explicit_verifiers.invalidate()
    elif action.action_type == "command":
        if observation.command_attempted and observation.reason == "command_execution_error":
            state["passed"] = state["total"] = 0
            state["latest_verification_run"] = None
            state["latest_verification_comparison"] = None
            session._target_verification = None
            if session._explicit_verifiers is not None:
                session._explicit_verifiers.invalidate()
        command_executed = observation.command_attempted or observation.exit_code is not None or bool(observation.executed_command)
        if (
            command_executed
            and observation.reason not in GUARD_AND_ENV_DENIAL_REASONS
            and not observation.stderr.strip().startswith("sandbox_required")
        ):
            command = observation.logical_command or observation.executed_command or action.command
            guarded_command = logical_unittest_command(list(observation.executed_command))
            has_provenance = (
                bool(observation.logical_command)
                or bool(observation.executed_command)
                or "ONECODE_UNITTEST_COMPLETE=" in f"{observation.stdout}\n{observation.stderr}"
            )
            used_guarded = False
            if guarded_command is not None or (has_provenance and _test_command_runner(command) == "unittest"):
                counts = None
                logical = observation.logical_command or action.command
                if (
                    guarded_command is not None
                    and tuple(guarded_unittest_command(list(logical))) == observation.executed_command
                ):
                    counts = guarded_unittest_progress(observation.stdout, observation.stderr, observation.exit_code)
                    used_guarded = counts is not None
            else:
                counts = _parse_test_assertion_counts(
                    command,
                    observation.stdout,
                    observation.stderr,
                    observation.exit_code,
                )
            if counts is not None:
                state["passed"], state["total"] = counts
                state["max_passed"] = max(int(state.get("max_passed", 0)), int(counts[0]))
                if used_guarded:
                    observed_verification_run = _record_terminal_unittest_run(session, state, logical, observation)
            elif _is_test_command(observation.logical_command or observation.executed_command or action.command):
                state["passed"] = state["total"] = 0
                state["latest_verification_run"] = None
                state["latest_verification_comparison"] = None
                session._target_verification = None

    evidence = _collect_step_evidence(session, action, observation, observed_verification_run)
    if observed_verification_run is not None:
        evidence['verification_run'] = observed_verification_run.to_dict()
        evidence['verification_run_current'] = state.get('latest_verification_run') is observed_verification_run
    return evidence


def _compact_read_failure_summary(observation: Any) -> str:
    """Retain unsuccessful batch items without treating pending delivery as failure."""
    facts: dict[str, Any] = {}
    for event in observation.read_events:
        kind = event.get('kind')
        group = ('failed_items' if kind == 'failure' else
                 'projection_limited_items' if kind == 'projection_limited' else
                 'withheld_items' if event.get('projection_eligible') is False else None)
        if group is None:
            continue
        item = {key: event[key] for key in (
            'path', 'kind', 'reason', 'content_sha256', 'start_line', 'end_line') if key in event}
        effort = event.get('read_effort')
        if isinstance(effort, dict) and effort.get('reason'):
            item['read_effort_reason'] = effort['reason']
        facts.setdefault(group, []).append(item)
    if not facts:
        return ''
    # Batch size is at most four. Retain the associated diagnostic rather than
    # clipping away the only reason for one of those unavailable evidence items.
    detail = '\n  Read diagnostics: ' + observation.stderr if observation.stderr else ''
    return json.dumps(facts, ensure_ascii=False, sort_keys=True) + detail


def _append_execution_history(
    sections: list[str], recent_steps: list[TerminalStep], *, merged_reads: dict[int, str] | None = None,
    compact_history: bool = True, compact_auxiliary: bool = False,
) -> None:
    """Append rendered recent execution history with per-file merged read projections."""
    from onecode.kernel.terminal_history import compact_verification_history, patch_change_summary

    compacted = compact_verification_history(recent_steps) if compact_history else {}
    sections.append("")
    sections.append("Execution History:")
    if compacted:
        sections.append("Historical verification summaries grant no acceptance or failure resolution; full records remain in the audit log.")
    if merged_reads is None:
        merged_reads = _build_merged_read_projection(recent_steps)
    for i, s in enumerate(recent_steps):
        is_latest = i == len(recent_steps) - 1
        act = s.action
        obs = s.observation
        if compact_auxiliary and act.action_type == "read_file" and obs.status == "ok":
            if partial_read := _compact_read_failure_summary(obs):
                sections.append(f"  Partial read results for Turn {s.turn_index}: {partial_read}")
        if compact_auxiliary and act.action_type == "read_file" and obs.status == "ok" and not merged_reads.get(i, '').strip():
            sections.append(f"Turn {s.turn_index}: read fetched; see versioned read views/history for current visibility.")
            continue
        sections.append(f"Turn {s.turn_index}: Action={act.action_type} Status={obs.status}")
        if obs.reason:
            sections.append(f"  Reason: {obs.reason}")
        if act.action_type == "command":
            sections.append(f"  Command: {' '.join(act.command)} (exit_code={obs.exit_code})")
            original_feedback = (merged_reads.get(i, '') if obs.read_events else
                                 format_failure_output(obs.stdout, obs.stderr, max_chars=2400))
            summary = compacted.get(i)
            feedback = summary if summary is not None else original_feedback
            if feedback:
                sections.append("  Command output:\n" + feedback)
        elif act.action_type in {"patch", "write_file"}:
            output = obs.output or obs.stderr
            if "Cross-Module Coupling Alert" in output:
                output = "[Historical conditional suggestion; follow the current Status Directive.] " + output
            sections.append(f"  {act.action_type.capitalize()} path={act.path} result={output}")
            if obs.status != "ok":
                sections.append(f"  Failure reason={obs.reason or obs.status}: {obs.stderr[-1200:].strip()}")
            if obs.changed_paths is not None:
                sections.append("  Observed file changes: " + (", ".join(obs.changed_paths) or "none"))
            if compact_history and is_latest and (patch_summary := patch_change_summary(s)):
                sections.append(patch_summary)
        elif act.action_type == "read_file":
            sections.append(f"  Read {act.path}")
            if obs.stderr and not (compact_auxiliary and obs.status == "ok"):
                sections.append(f"  Stderr: {obs.stderr[-1200:].strip()}")
            if i in merged_reads:
                sections.append(f"  Content:\n{merged_reads[i]}")
        elif act.action_type == "locate_symbol":
            sym = act.path or (act.command[0] if act.command else "")
            sections.append(f"  LocateSymbol {sym}")
            if obs.stderr:
                sections.append(f"  Stderr: {obs.stderr[-1200:].strip()}")
            if obs.output:
                preview_limit = 4000 if is_latest else 600
                sections.append(f"  Result:\n{obs.output[:preview_limit]}")
        else:
            feedback = format_failure_output(obs.stdout or obs.output, obs.stderr, max_chars=2400)
            if feedback:
                sections.append("  Feedback:\n" + feedback)


def _append_fault_localization_hints(session: TerminalSession, sections: list[str]) -> None:
    """Append bounded AST symbol localization hints for recent stderr/stdout."""
    recent_errs = "\n".join(
        s.observation.stderr + "\n" + s.observation.stdout
        for s in session.steps[-3:]
    )
    if not recent_errs:
        return
    if session._symbol_index is None:
        session._symbol_index = WorkspaceSymbolIndex(session.workspace)
    else:
        session._symbol_index.refresh()
    locator = SymbolLocator(session.workspace, index=session._symbol_index)
    locs = locator.locate_fault(recent_errs, max_candidates=3)
    if not locs:
        return
    sections.append("")
    sections.append("Fault Localization Hints (AST Symbol Locator):")
    for loc in locs:
        if not loc.is_test_file:
            sections.append(
                f"- Recommended target: '{loc.file_path}', symbol '{loc.symbol_name}' "
                f"(lines {loc.line_start}-{loc.line_end}, confidence {loc.confidence:.2f}). Reason: {loc.reason}"
            )


def _prompt_command_example(session: TerminalSession) -> str:
    """Choose an example that reflects the scope and declared contracts."""
    read_only = session.execution_scope == ExecutionScope.READ_ONLY
    unittest_hint = _detect_workspace_unittest_hint(session.workspace)
    _, discovered_tests = _collect_workspace_manifest_paths(session.workspace, impl_limit=0, test_limit=1)
    use_unittest_cmd = not _sandbox_unavailable(session) and bool(unittest_hint)
    if read_only:
        cmd_example = '["ls"]'
    elif session.verifier_specs:
        cmd_example = json.dumps(list(session.verifier_specs[0].command))
    elif session.verifier_spec is not None:
        cmd_example = json.dumps(list(session.verifier_spec.command))
    elif use_unittest_cmd:
        cmd_example = '["python3", "-m", "unittest", "discover", "-s", "tests"]'
    elif "pytest" in session.unavailable_runners or not discovered_tests:
        cmd_example = '["<available validation command>", "<explicit scope arguments>"]'
    else:
        cmd_example = '["pytest", "-k", "..."]'
    return cmd_example


def _append_target_prompt_facts(session: TerminalSession, sections: list[str]) -> None:
    from onecode.kernel.terminal_progress import baseline_prompt_summary

    if session.verifier_spec is not None:
        sections.append("- Declared target verification: " + " ".join(session.verifier_spec.command)
                        + ". Partial tests are local evidence; completion requires current target verification.")
    if summary := baseline_prompt_summary(session):
        sections.extend(('', summary))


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


def _append_unresolved_prompt_obligations(session: TerminalSession, sections: list[str]) -> None:
    """Keep every unresolved identity visible even outside the recent trace window."""
    from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failures
    from onecode.kernel.verification_failure import step_verification_run

    if session.broken_exports:
        sections.append("Observed broken exports (required interface repair): " + json.dumps(session.broken_exports, ensure_ascii=False))
    if session.signature_drifts:
        sections.append("Observed public signature changes (review compatibility): " + json.dumps(session.signature_drifts, ensure_ascii=False))
    failures = _post_edit_operation_failures([
        step for step in session.steps if not _explicit_verifiers_resolve_failure(session, step)])
    if not failures:
        return
    sections.append("Unresolved execution obligations (same authority as the finish gate):")
    for step in failures:
        run = step_verification_run(step)
        if run is not None:
            identities = [item.test_id for item in run.outcomes if item.status != 'passed']
            sections.append(f"- T{step.turn_index} run={run.run_id}: " + json.dumps({
                'command': list(run.command), 'cwd': run.cwd, 'environment': run.environment_id,
                'not_passed': identities, 'complete': run.completed, 'errors': list(run.errors)}, ensure_ascii=False))
        else:
            obs = step.observation
            detail = format_failure_output(obs.stdout or obs.output, obs.stderr, max_chars=600)
            sections.append(f"- T{step.turn_index} {step.action.action_type} " + json.dumps({
                'command': list(step.action.command), 'path': step.action.path,
                'reason': obs.reason, 'exit_code': obs.exit_code,
                'detail': detail}, ensure_ascii=False))


def _append_regression_alerts(session: TerminalSession, sections: list[str], *,
                              restoration_view: Any = None) -> None:
    from onecode.kernel.terminal_restoration_view import build_restoration_view, regression_messages

    if restoration_view is None:
        restoration_view = build_restoration_view(session.steps, session._evidence_state, None)
    sections.extend(regression_messages(restoration_view))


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
_ADAPTIVE_READ_BUDGET_FLOOR = 12000


def _next_timeout_read_capacity(current_cap: int, source_full_cost: int) -> int:
    if source_full_cost <= 0 or current_cap <= 0:
        return current_cap
    effective = min(current_cap, source_full_cost)
    target_ceiling = (effective * 4) // 5
    for step in _TIMEOUT_READ_LADDER:
        if step <= target_ceiling:
            return step
    return max(0, effective // 2)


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
    text, error = _complete_with_retry(
        provider, prompt, session, max_retries=2,
        prepared_request=planned.prepared_request,
        retry_on_timeout=planned.prepared_request is None,
    )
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
                break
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
    res["verifier_passed"] = bool(verifier_passed)
    res['local_verification_passed'] = bool(session._evidence_state['total'] > 0
                                          and session._evidence_state['passed'] == session._evidence_state['total'])
    if session.baseline_handoff:
        res['baseline_handoff'] = dict(session.baseline_handoff)
    if res.get('status') == 'completed' and session.verifier_specs and not verifier_passed:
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
            workspace,
            task,
            max_turns=effective_max_turns,
            require_modification=require_modification,
            approval_mode=approval_mode,
            execution_approval=execution_approval,
            auto_approved_for_eval=auto_approved_for_eval,
            execution_scope=execution_scope,
            rollback_on_failure=rollback_on_failure,
            hard_gate_rollback=hard_gate_rollback,
            snapshot=snapshot,
                phase1_inspected_files=phase1_inspected_files,
            verifier_spec=verifier_spec,
            verifier_specs=verifier_specs,
            sandbox_config=sandbox_config,
            test_command_policy=test_command_policy,
            output_recovery_state=output_recovery_state,
            baseline_verification=baseline_verification,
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


def _parse_model_action(text: str) -> TerminalAction:
    """Extract an explicit action; reasoning blocks outside JSON cannot supply one."""
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(text):
        opening = re.search(r"<think>", text[pos:], flags=re.IGNORECASE)
        idx = text.find("{", pos)
        think_at = pos + opening.start() if opening else -1
        if think_at >= 0 and (idx == -1 or think_at < idx):
            closing = re.search(r"</think>", text[think_at + 7:], flags=re.IGNORECASE)
            if closing is None:
                break
            pos = think_at + 7 + closing.end()
            continue
        if idx == -1:
            break
        try:
            # Decode the whole object first, preserving literal tags in JSON strings.
            parsed, end_offset = decoder.raw_decode(text[idx:])
            if isinstance(parsed, dict):
                kind = parsed.get("action_type") or parsed.get("action")
                if isinstance(kind, str) and kind.strip():
                    return TerminalAction.from_dict(parsed)
            pos = idx + max(1, end_offset)
        except json.JSONDecodeError:
            pos = idx + 1
    return TerminalAction("parse_failure", explanation="Model output did not contain a valid explicit action.")

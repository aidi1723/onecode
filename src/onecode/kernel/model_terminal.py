"""Terminal-mode model task execution."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.model_runtime_context import ModelTaskRuntimeContext, _record_kernel_fault
from onecode.kernel.terminal_loop import TerminalAction, TerminalStep, run_terminal_session
from onecode.kernel.terminal_observations import is_governance_enabled
from onecode.kernel.native_verifiers import detect_default_workspace_verifier
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot
from onecode.kernel.verifier import VerifierSpec


class _TerminalProviderAdapter:
    manages_model_budget = True
    supports_request_planning = True
    def __init__(
        self,
        inner: Any,
        model: str,
        timeout: float,
        *,
        fallback_providers: Sequence[tuple[Any, str]] = (),
    ) -> None:
        self.inner = inner
        self.model = model
        self.timeout = timeout
        self._channels: list[tuple[Any, str]] = [(inner, model), *list(fallback_providers)]
        self.active_channel_index: int = 0
        self.failover_events: list[dict[str, Any]] = []
        self.recommended_temperature: float = 0.2
        self.last_recommended_temperature: float | None = None
        self.last_transmitted_temperature: float | None = None
        self.last_temperature_applied: bool = False
        self.temperature_transmission_status: str = "not_called"
        self.last_wire_dispatch: dict[str, Any] | None = None

    def has_failover_channels(self) -> bool:
        return len(self._channels) > 1

    def failover_candidates(self) -> list[tuple[int, "_TerminalProviderAdapter"]]:
        candidates: list[tuple[int, _TerminalProviderAdapter]] = []
        for idx, (inner, model) in enumerate(self._channels):
            if idx == self.active_channel_index:
                continue
            adapter = _TerminalProviderAdapter(inner, model, self.timeout)
            adapter.recommended_temperature = self.recommended_temperature
            candidates.append((idx, adapter))
        return candidates

    def promote_failover_channel(self, channel_index: int, *, reason: str) -> dict[str, Any]:
        if not (0 <= channel_index < len(self._channels)):
            raise ValueError("failover channel index out of range")
        prev_inner, prev_model = self._channels[self.active_channel_index]
        next_inner, next_model = self._channels[channel_index]
        event: dict[str, Any] = {
            "from_endpoint": str(getattr(prev_inner, "endpoint", "") or ""),
            "from_model": prev_model,
            "to_endpoint": str(getattr(next_inner, "endpoint", "") or ""),
            "to_model": next_model,
            "channel_index": channel_index,
            "reason": str(reason or "")[:200],
        }
        self.active_channel_index = channel_index
        self.inner = next_inner
        self.model = next_model
        self.failover_events.append(event)
        return dict(event)

    def control_telemetry(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "recommended_temperature": self.recommended_temperature,
            "last_recommended_temperature": self.last_recommended_temperature,
            "transmitted_temperature": self.last_transmitted_temperature,
            "temperature_applied": self.last_temperature_applied,
            "temperature_transmission_status": self.temperature_transmission_status,
        }
        if self.has_failover_channels() or self.failover_events:
            payload["active_model"] = self.model
            payload["failover_events"] = [dict(ev) for ev in self.failover_events]
        return payload

    def prepare_complete_request(self, prompt: str) -> Any:
        """Forward pure preparation only when the wrapped provider supports it."""
        prepare = getattr(self.inner, "prepare_complete_request", None)
        if (getattr(self.inner, 'supports_request_planning', False) is not True
                or not callable(prepare) or not callable(getattr(self.inner, "complete_prepared", None))):
            return None
        supplied = {"model": self.model, "http_timeout_seconds": self.timeout,
                    "temperature": self.recommended_temperature}
        signature = inspect.signature(prepare)
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values())
        kwargs = {key: value for key, value in supplied.items() if accepts_kwargs or key in signature.parameters}
        signature.bind(prompt, **kwargs)
        return prepare(prompt, **kwargs)

    def complete_prepared(self, request: Any) -> str:
        from onecode.kernel.model_budget import budget_provider_call

        self.last_recommended_temperature = float(self.recommended_temperature)
        self.last_wire_dispatch = None
        if hasattr(self.inner, "last_wire_dispatch"):
            self.inner.last_wire_dispatch = None
        try:
            response = str(budget_provider_call(self.inner, request.prompt, lambda: self.inner.complete_prepared(request)))
        finally:
            inner_dispatch = getattr(self.inner, "last_wire_dispatch", None)
            self.last_wire_dispatch = dict(inner_dispatch) if isinstance(inner_dispatch, dict) else None
        actual = request.body.get("temperature")
        self.last_temperature_applied = isinstance(actual, (int, float)) and not isinstance(actual, bool)
        self.last_transmitted_temperature = float(actual) if self.last_temperature_applied else None
        self.temperature_transmission_status = "transmitted" if self.last_temperature_applied else "unsupported_by_provider"
        return response

    def complete(self, prompt: str) -> str:
        from onecode.kernel.model_budget import budget_provider_call

        self.last_recommended_temperature = float(self.recommended_temperature)
        self.last_wire_dispatch = None
        if hasattr(self.inner, "last_wire_dispatch"):
            self.inner.last_wire_dispatch = None
        if hasattr(self.inner, "complete"):
            complete = self.inner.complete
            send_temp_enabled = os.environ.get("ONECODE_SEND_TEMPERATURE", "").strip().lower() in {"1", "true", "yes", "on"}
            is_builtin_temp = (
                getattr(self.inner, "supports_opt_in_temperature", False) is True
                and not send_temp_enabled
            )
            supplied: dict[str, Any] = {"model": self.model, "http_timeout_seconds": self.timeout}
            if not is_builtin_temp:
                supplied["temperature"] = self.recommended_temperature
            signature = inspect.signature(complete)
            accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values())
            kwargs = {name: value for name, value in supplied.items() if accepts_kwargs or name in signature.parameters}
            signature.bind(prompt, **kwargs)  # Validate once, before any provider side effect.
            try:
                response = str(budget_provider_call(self.inner, prompt, lambda: complete(prompt, **kwargs)))
            finally:
                inner_dispatch = getattr(self.inner, "last_wire_dispatch", None)
                self.last_wire_dispatch = dict(inner_dispatch) if isinstance(inner_dispatch, dict) else None
            if "temperature" in kwargs:
                if hasattr(self.inner, "last_transmitted_temperature"):
                    actual = getattr(self.inner, "last_transmitted_temperature")
                    applied = isinstance(actual, (int, float)) and not isinstance(actual, bool)
                    self.last_transmitted_temperature = float(actual) if applied else None
                    self.last_temperature_applied = applied
                    self.temperature_transmission_status = "transmitted" if applied else "provider_omitted"
                else:
                    self.last_transmitted_temperature = float(self.recommended_temperature)
                    self.last_temperature_applied = True
                    self.temperature_transmission_status = "transmitted"
            else:
                self.last_transmitted_temperature = None
                self.last_temperature_applied = False
                self.temperature_transmission_status = "unsupported_by_provider"
            return response
        if callable(self.inner):
            self.last_transmitted_temperature = None
            self.last_temperature_applied = False
            self.temperature_transmission_status = "unsupported_by_provider"
            try:
                return str(budget_provider_call(self.inner, prompt, lambda: self.inner(prompt)))
            finally:
                inner_dispatch = getattr(self.inner, "last_wire_dispatch", None)
                self.last_wire_dispatch = dict(inner_dispatch) if isinstance(inner_dispatch, dict) else None
        raise RuntimeError(f"Provider {self.inner!r} has no complete method and is not callable")

    def __call__(self, prompt: str) -> str:
        return self.complete(prompt)


def _sync_adapter_sampling_telemetry(
    kinetic_sampling: Mapping[str, Any],
    phase_tracker: dict[str, Any] | None,
) -> Mapping[str, Any]:
    if phase_tracker is None or phase_tracker.get("provider_adapter") is None:
        return kinetic_sampling
    adapter = phase_tracker["provider_adapter"]
    enriched: Mapping[str, Any] = kinetic_sampling
    if isinstance(kinetic_sampling, dict) and hasattr(adapter, "last_temperature_applied"):
        enriched = {
            **kinetic_sampling,
            "transmitted_temperature": getattr(adapter, "last_transmitted_temperature", None),
            "temperature_applied": bool(getattr(adapter, "last_temperature_applied", False)),
            "temperature_transmission_status": str(getattr(adapter, "temperature_transmission_status", "not_called")),
        }
    if is_governance_enabled() and hasattr(adapter, "recommended_temperature"):
        adapter.recommended_temperature = kinetic_sampling["recommended_temperature"]
    return enriched


def _compute_spatial_telemetry(step: TerminalStep, phase_tracker: dict[str, Any] | None, trace_path: Path) -> dict[str, Any] | None:
    del step, phase_tracker, trace_path
    return None


def _write_trace_and_notify_turn(
    trace_path: Path,
    step: TerminalStep,
    on_turn: Callable[[dict[str, Any]], None] | None,
    phase_tracker: dict[str, Any] | None = None,
) -> None:
    try:
        if step.action.action_type not in {"model_output_error", "parse_failure", "invalid_action"}:
            sampling = (step.evidence or {}).get("kinetic_sampling")
            if isinstance(sampling, dict) and "recommended_temperature" in sampling:
                _sync_adapter_sampling_telemetry(sampling, phase_tracker)
    except Exception:
        pass

    event: dict[str, Any] = {
        "action": step.action.to_dict(),
        "observation": step.observation.to_dict(),
        "discrete_status_code": step.discrete_status_code,
        "event_schema_version": 2,
        "outcome_status_code": step.state_code,
    }

    step_payload = {
        "step_type": "terminal_step",
        "turn_index": step.turn_index,
        **event,
        "timestamp_ns": step.timestamp_ns,
    }

    try:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        with open(trace_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(step_payload) + "\n")
    except OSError:
        pass
    if on_turn is not None:
        try:
            on_turn({"turn": step.turn_index, **event})
        except Exception as ex:
            _record_kernel_fault("terminal_on_turn", ex)


def _public_step_evidence(raw: Mapping[str, Any]) -> dict[str, Any]:
    evidence = dict(raw)
    evidence.pop("spatial_vector", None)
    dynamics = evidence.pop("line_dynamics", None)
    if isinstance(dynamics, dict):
        for field in ("effective_escalation", "safety_preserved"):
            if field in dynamics:
                evidence.setdefault(field, dynamics[field])
        moving = dynamics.get("moving")
        if isinstance(moving, dict) and "requires_verifier_recheck" in moving:
            evidence.setdefault("requires_verifier_recheck", moving["requires_verifier_recheck"])
    return evidence


def _public_terminal_step(raw: Mapping[str, Any]) -> dict[str, Any]:
    step = dict(raw)
    step.pop("spatial_vector", None)
    for field in ("outcome_state_code", "state_code"):
        if field in step:
            step.setdefault("outcome_status_code", step.pop(field))
    if isinstance(step.get("evidence"), Mapping):
        step["evidence"] = _public_step_evidence(step["evidence"])
    return step


def public_terminal_result(result: dict[str, Any]) -> dict[str, Any]:
    """Project completed terminal records for callers after the final ledger write."""
    if "terminal_schema_version" in result:
        return result
    steps = result.get("terminal_steps")
    if not isinstance(steps, list) and result.get("agent_mode") not in {"terminal", "phased_terminal"}:
        return result
    public = result.copy()
    public["terminal_schema_version"] = 2
    public.pop("spatial_vector", None)
    if isinstance(steps, list):
        public["terminal_steps"] = [
            _public_terminal_step(step) if isinstance(step, Mapping) else step for step in steps
        ]
    alignment = public.pop("alignment_profile", None)
    if isinstance(alignment, dict):
        alignment = alignment.copy()
        public.setdefault("phase_alignment", alignment)
    return public


def _extract_effective_terminal_modifications(
    steps_list: Sequence[Mapping[str, Any]],
    term_result: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Collect successful non-rolled-back write actions and modified file paths."""
    applied_patches: list[dict[str, Any]] = []
    modified_paths: list[str] = []
    committed_paths: set[str] = set()

    for s in steps_list:
        act = s.get("action") or {}
        obs = s.get("observation") or {}
        raw_ev = s.get("evidence")
        ev: Mapping[str, Any] = raw_ev if isinstance(raw_ev, Mapping) else {}
        gate_rb = ev.get("hard_gate_rollback")
        act_type = act.get("action_type")

        if act_type in {"patch", "write_file"} and obs.get("status") == "ok":
            if obs.get("changed_paths") == []:
                continue
            if isinstance(gate_rb, Mapping) and gate_rb.get("triggered"):
                if gate_rb.get("scope") == "checkpoint":
                    reverted = {
                        strip_relative_prefix(str(p))
                        for p in [*(gate_rb.get("removed_files") or []), *(gate_rb.get("restored_files") or [])]
                    }
                    modified_paths = [
                        p for p in modified_paths if strip_relative_prefix(p) in committed_paths or strip_relative_prefix(p) not in reverted
                    ]
                continue
            applied_patches.append(dict(act))
            touched: list[str] = []
            if isinstance(act.get("path"), str) and act["path"]:
                touched.append(act["path"])
            for h in act.get("patches") or ():
                if isinstance(h, Mapping) and isinstance(h.get("path"), str) and h["path"]:
                    touched.append(h["path"])
            if "changed_paths" in obs:
                touched = list(obs.get("changed_paths") or [])
            for p_str in touched:
                p_str = strip_relative_prefix(p_str)
                if p_str not in modified_paths:
                    modified_paths.append(p_str)
        elif act_type == "command":
            if (
                obs.get("status") == "ok"
                and obs.get("exit_code") == 0
                and int(ev.get("total_assertions", 0) or 0) > 0
                and ev.get("passed_assertions") == ev.get("total_assertions")
            ):
                committed_paths.update(strip_relative_prefix(p) for p in modified_paths)
            elif isinstance(gate_rb, Mapping) and gate_rb.get("triggered"):
                reverted = {
                    strip_relative_prefix(str(p))
                    for p in [*(gate_rb.get("removed_files") or []), *(gate_rb.get("restored_files") or [])]
                }
                modified_paths = [
                    p for p in modified_paths if strip_relative_prefix(p) in committed_paths or strip_relative_prefix(p) not in reverted
                ]

    command_modified_files: list[str] = []
    for cmd_path in term_result.get("command_modified_files", []):
        if isinstance(cmd_path, str) and cmd_path:
            cmd_path = strip_relative_prefix(cmd_path)
            if cmd_path not in command_modified_files:
                command_modified_files.append(cmd_path)
            if cmd_path not in modified_paths:
                modified_paths.append(cmd_path)
    if "net_modified_files" in term_result:
        net = {strip_relative_prefix(p) for p in term_result["net_modified_files"]}
        modified_paths = [p for p in modified_paths if strip_relative_prefix(p) in net]
        command_modified_files = [p for p in command_modified_files if strip_relative_prefix(p) in net]
    return applied_patches, modified_paths, command_modified_files


def _terminal_delivery_fields(is_completed: bool, term_result: dict[str, Any]) -> dict[str, Any]:
    """Compute honest verified/unverified delivery semantics from terminal session outcome."""
    verifier_passed = bool(term_result.get("verifier_passed", False))
    sandbox_denied = bool(term_result.get("sandbox_denied", False))
    completion_state_code = 63 if (is_completed and verifier_passed) else (64 if is_completed else 40)
    delivery_status = (
        "deliverable" if (is_completed and verifier_passed)
        else ("unverified" if is_completed else "blocked")
    )
    next_action = (
        "idle" if delivery_status == "deliverable"
        else ("verify" if delivery_status == "unverified" else "resume")
    )
    return {
        "completion_state_code": completion_state_code,
        "delivery_status": delivery_status,
        "next_action": next_action,
        "sandbox_denied": sandbox_denied,
        "verifier_passed": verifier_passed,
        "local_verification_passed": bool(term_result.get("local_verification_passed", False)),
    }


def _finalize_terminal_evidence(result: dict[str, Any], workspace: Path) -> None:
    """Describe final filesystem state after verification and any rollback."""
    from onecode.kernel.run_inspection import artifact_path_is_absent, task_completion_evidence, verification_state

    rollback = result.get("rollback")
    prior_receipts: dict[str, dict[str, Any]] = {}
    reverted = set()
    if isinstance(rollback, dict):
        reverted = {strip_relative_prefix(path) for path in [*rollback.get("restored_files", []), *rollback.get("removed_files", [])]}
    touched = {strip_relative_prefix(path) for path in result.get("modified_files", [])} | reverted
    for step in result.get("terminal_steps", []):
        observation = step.get("observation") or {}
        touched.update(strip_relative_prefix(path) for path in observation.get("changed_paths") or [])
        for path, change in (observation.get("content_changes") or {}).items():
            if result.get("verifier_integrity_error") and (step.get("action") or {}).get("action_type") == "finish":
                continue  # Acceptance-side mutations are not successful agent writes.
            if not isinstance(change, dict) or "after_sha256" not in change:
                continue
            digest = change["after_sha256"]
            if digest is not None and not isinstance(digest, str):
                continue
            path = strip_relative_prefix(path)
            payload = {"path": path, "deleted": True} if digest is None else {"path": path, "sha256": digest}
            prior_receipts[path] = {"status": "completed", "intent_type": "write_text", "payload": payload}
        gate_rollback = (step.get("evidence") or {}).get("hard_gate_rollback")
        if isinstance(gate_rollback, dict):
            touched.update(strip_relative_prefix(path) for path in gate_rollback.get("restored_files") or [])
            touched.update(strip_relative_prefix(path) for path in gate_rollback.get("removed_files") or [])
    if reverted:
        for key in ("modified_files", "written", "command_modified_files"):
            result[key] = [path for path in result.get(key, []) if strip_relative_prefix(path) not in reverted]
    assets: list[dict[str, Any]] = []
    previous = {strip_relative_prefix(asset["payload"]["path"]): asset for asset in result.get("assets", [])
                if isinstance(asset.get("payload"), dict) and isinstance(asset["payload"].get("path"), str)}
    previous = {**prior_receipts, **previous}
    for path in sorted(touched):
        if path not in reverted and (result.get("verifier_integrity_error") or (
            isinstance(rollback, dict) and rollback.get("rolled_back") is not True
        )):
            # A failed restore is not evidence for accepting whatever bytes it left.
            if path in previous:
                assets.append({**previous[path], "index": len(assets) + 1})
            else:
                result.setdefault("warnings", []).append(f"rollback_artifact_evidence_missing: {path}")
            continue
        try:
            with PathGuard.open_read_target(workspace, path) as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
        except (OSError, PathGuardError) as exc:
            # Deletions have no current digest. Other unreadable final artifacts
            # cannot be certified as deliverable.
            if artifact_path_is_absent(workspace, path):
                assets.append({"index": len(assets) + 1, "status": "completed", "intent_type": "write_text",
                               "payload": {"path": path, "deleted": True}})
                continue
            result.update(status="halted", reason="read_error", delivery_status="blocked")
            result.setdefault("warnings", []).append(f"terminal_asset_evidence_failed: {path}: {exc}")
            continue
        assets.append({"index": len(assets) + 1, "status": "completed", "intent_type": "write_text",
                       "payload": {"path": path, "sha256": digest}})
    result["assets"] = assets
    if result.get("verifier_integrity_error"):
        result.update(status="halted", reason=result["verifier_integrity_error"], delivery_status="blocked")
    if touched:
        result["final_artifact_receipts"] = True
    completed = result.get("status") == "completed"
    verifier_state = verification_state(result)
    verified = (verifier_state is True) if result.get("verifier_results") else bool(result.get("verifier_passed"))
    if not completed:
        verified = verified and bool(result.get('verifier_passed'))
    result.update(_terminal_delivery_fields(completed, {**result, "verifier_passed": verified}))
    count = len(result.get("modified_files", []))
    result.update(evidence_mode="wal", partial=not completed, requested_count=max(count, int(not completed)),
                  completed_count=count if completed else 0, skipped_count=0, failed_count=int(not completed))
    result["terminal_evidence"] = {key: result[key] for key in (
        "agent_mode", "verifier_passed", "sandbox_denied", "delivery_status", "next_action",
        "completion_state_code",
    )}
    result["task_completion_evidence"] = task_completion_evidence(result, result.get("verifier_results") or [])


def _terminal_verifier_policy(ctx: ModelTaskRuntimeContext) -> tuple[VerifierSpec | None, Any]:
    """Infer only the writable terminal default; explicit policy retains its scope."""
    spec = (
        detect_default_workspace_verifier(ctx.workspace, timeout_ms=60000)
        if ctx.verifier_specs is None and ctx.execution_scope != "read_only"
        else None
    )
    sandbox = ctx.sandbox_config
    if sandbox is not None and ctx.execution_scope == "read_only":
        sandbox = replace(sandbox, workspace_read_only=True)
    return spec, sandbox


def _verify_terminal_candidate(
    result: dict[str, Any], ctx: ModelTaskRuntimeContext, sandbox: Any,
    snapshot: WorkspaceSnapshot | None,
) -> dict[str, Any]:
    """Include post-session verification effects in the same rollback boundary."""
    from onecode.kernel.model_shared import _with_sandbox_tests

    selected = ctx.verifier_specs
    if selected is None and ctx.execution_scope == "read_only":
        selected = ()
    baseline = None
    observation_errors: list[str] = []
    if snapshot is not None and result.get("status") == "completed":
        try:
            baseline = snapshot.capture_workspace_baseline()
        except (OSError, ValueError) as exc:
            observation_errors.append(f"Verifier rollback baseline unavailable: {exc}")
    if observation_errors:
        verified = dict(result)
    else:
        verified = _with_sandbox_tests(result, ctx.workspace, sandbox, verifier_specs=selected)
    if snapshot is not None and baseline is not None:
        try:
            post_hashes, _, _ = snapshot.capture_workspace_baseline(capture_bytes=False)
            before, contents, oversized = baseline
            snapshot.record_command_changes(before, contents, oversized, post_hashes)
        except (OSError, ValueError) as exc:
            observation_errors.append(f"Verifier rollback changes unavailable: {exc}")
    if observation_errors:
        verified.update(status="halted", reason="read_error", delivery_status="blocked", partial=True)
        verified.setdefault("verifier_integrity_error", "read_error")
    if snapshot is not None and "rollback" not in verified and (
        verified.get("status") != "completed" or verified.get("delivery_status") == "blocked"
    ):
        if "pre_rollback_modified_files" not in verified:
            try:
                pre_rb = snapshot.capture_pre_rollback_summary()
                if pre_rb.get("modified_files"):
                    verified["pre_rollback_modified_files"] = list(pre_rb["modified_files"])
                    verified["pre_rollback_summary"] = pre_rb
            except (OSError, ValueError):
                pass
        try:
            verified["rollback"] = snapshot.rollback()
        except (OSError, ValueError) as exc:
            verified["rollback"] = {"rolled_back": False, "restored_files": [], "removed_files": [], "errors": [str(exc)]}
    if observation_errors:
        rollback = verified["rollback"]
        rollback["rolled_back"] = False
        rollback["errors"] = [*rollback.get("errors", []), *observation_errors]
    return verified


_FORWARDED_TERMINAL_RESULT_KEYS = (
    "rollback",
    "alignment_profile",
    "provider_retries",
    "rule_telemetry",
    "verifier_results",
    "verifier_integrity_error",
    "verifier_receipt",
    "provider_failure",
    "baseline_handoff",
    "milestones_total",
    "milestones_completed",
    "milestones",
    "pre_rollback_modified_files",
    "pre_rollback_summary",
    "unavailable_runners",
)


def _build_terminal_raw_result(
    ctx: ModelTaskRuntimeContext,
    term_result: dict[str, Any],
    adapted_provider: _TerminalProviderAdapter,
    resume: Any,
    auto_approved_for_eval: bool,
    effective_phased: bool,
) -> dict[str, Any]:
    from onecode.kernel.model_shared import ledger_fields_for_state
    from onecode.kernel.rule_schema import NEUTRAL_RULE_SCHEMA
    
    is_completed = term_result.get("status") == "completed"
    status = "completed" if is_completed else "halted"
    reason = term_result.get("explanation") if is_completed else term_result.get("reason", "terminal_loop_halted")
    state_code = 63 if is_completed else 40

    steps_list = term_result.get("steps", [])
    applied_patches, modified_paths, command_modified_files = _extract_effective_terminal_modifications(
        steps_list,
        term_result,
    )

    raw_result: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "detail": term_result.get("error") or reason,
        "error": term_result.get("error"),
        "rule_schema": NEUTRAL_RULE_SCHEMA,
        **ledger_fields_for_state(state_code),
        **_terminal_delivery_fields(is_completed, term_result),
        "repair_attempt_count": len(applied_patches),
        "turns_completed": term_result.get("turns_completed", 0),
        "terminal_steps": steps_list,
        "applied_patches": applied_patches,
        "command_modified_files": command_modified_files,
        "modified_files": modified_paths,
        "written": modified_paths,
        "requested_count": len(modified_paths),
        "completed_count": len(modified_paths) if is_completed else 0,
        "skipped_count": 0,
        "failed_count": 0 if is_completed else 1,
        "run_id": ctx.model_context.run_id,
        "trace_path": str(ctx.trace_path),
        "agent_mode": "phased_terminal" if effective_phased else "terminal",
        "evidence_mode": "wal",
        "resolved_model": ctx.resolved_model,
        "approval_mode": term_result.get("approval_mode", ctx.approval_mode),
        "auto_approved_for_eval": term_result.get("auto_approved_for_eval", auto_approved_for_eval),
        "approved_actions_count": term_result.get("approved_actions_count", 0),
        "blocked_approvals_count": term_result.get("blocked_approvals_count", 0),
        "phase1_turns": term_result.get("phase1_turns"),
        "phase2_turns": term_result.get("phase2_turns"),
        "phase1_summary": term_result.get("phase1_summary"),
    }
    for key in _FORWARDED_TERMINAL_RESULT_KEYS:
        if key in term_result:
            raw_result[key] = term_result[key]
    if resume is not None:
        raw_result["resumed_from"] = resume.source_run_id
        raw_result["resume_mode"] = "fresh_episode"
    raw_result["control_telemetry"] = adapted_provider.control_telemetry()
    return raw_result


def _run_terminal_model_task(
    runtime_ctx: ModelTaskRuntimeContext | None = None,
    **legacy_kwargs: Any,
) -> dict[str, Any]:
    from onecode.kernel.terminal_loop import resolve_adaptive_turn_budget

    ctx = ModelTaskRuntimeContext.coerce_keyword_call(runtime_ctx, legacy_kwargs)
    resume = ctx.model_context.resume_state
    if resume is not None:
        resume_info = resume.terminal_context or {"mode": "fresh_episode", "source_run_id": resume.source_run_id}
        ctx = replace(ctx, task=ctx.task + "\n\nResumption context: " + json.dumps(resume_info, sort_keys=True)
                      + ". Inspect current files and verify again; prior commands are not replayed and prior passes are not current evidence.")
    effective_rollback = ctx.rollback_on_failure or (
        os.environ.get("ONECODE_ROLLBACK_ON_FAILURE", "").lower() in {"1", "true", "yes"}
    )
    max_turns = ctx.max_turns
    if max_turns is None or max_turns < 1:
        max_turns = max(10, ctx.max_repair_attempts * 3)
    if is_governance_enabled():
        max_turns = resolve_adaptive_turn_budget(ctx.workspace, max_turns)
    auto_approved_for_eval = (ctx.approval_mode == "scoped_auto") or (
        not ctx.require_explicit_approval and ctx.execution_approval is None
    )
    term_approval_callback: Callable[[TerminalAction], bool] | None = ctx.execution_approval

    if ctx.trace_path.exists():
        try:
            ctx.trace_path.unlink()
        except OSError:
            pass

    adapted_provider = _TerminalProviderAdapter(
        ctx.active_provider,
        ctx.resolved_model,
        ctx.http_timeout_seconds,
        fallback_providers=ctx.fallback_providers,
    )

    phase_tracker: dict[str, Any] = {
        "workspace": ctx.workspace,
        "task": ctx.task,
        "max_turns": max_turns,
        "provider_adapter": adapted_provider,
    }

    def on_step_callback(step: TerminalStep) -> None:
        _write_trace_and_notify_turn(ctx.trace_path, step, ctx.on_turn, phase_tracker=phase_tracker)

    effective_phased = ctx.phased or (os.environ.get("ONECODE_PHASED_SESSION", "").lower() in {"1", "true", "yes"})
    session_snapshot = WorkspaceSnapshot(ctx.workspace) if effective_rollback else None
    verifier_spec, verifier_sandbox = _terminal_verifier_policy(ctx)
    from onecode.kernel.sandbox import cleanup_workspace_sandbox

    try:
        if effective_phased:
            from onecode.kernel.phased_terminal import run_phased_terminal_session
            term_result = run_phased_terminal_session(
                ctx.task,
                ctx.workspace,
                adapted_provider,
                max_turns=max_turns,
                approval_mode=ctx.approval_mode,
                execution_approval=term_approval_callback,
                auto_approved_for_eval=auto_approved_for_eval,
                on_step=on_step_callback,
                execution_scope=ctx.execution_scope,
                rollback_on_failure=effective_rollback,
                snapshot=session_snapshot,
                verifier_spec=verifier_spec,
                verifier_specs=ctx.verifier_specs,
                sandbox_config=verifier_sandbox,
                require_modification=ctx.require_modification,
            )
        else:
            term_result = run_terminal_session(
                ctx.task,
                ctx.workspace,
                adapted_provider,
                max_turns=max_turns,
                approval_mode=ctx.approval_mode,
                execution_approval=term_approval_callback,
                auto_approved_for_eval=auto_approved_for_eval,
                on_step=on_step_callback,
                execution_scope=ctx.execution_scope,
                rollback_on_failure=effective_rollback,
                snapshot=session_snapshot,
                verifier_spec=verifier_spec,
                verifier_specs=ctx.verifier_specs,
                sandbox_config=verifier_sandbox,
                require_modification=ctx.require_modification,
            )

        raw_result = _build_terminal_raw_result(
            ctx,
            term_result,
            adapted_provider,
            resume,
            auto_approved_for_eval,
            effective_phased,
        )

        verified = _verify_terminal_candidate(raw_result, ctx, verifier_sandbox, session_snapshot)

        _finalize_terminal_evidence(verified, ctx.workspace)
    finally:
        cleanup_workspace_sandbox(ctx.workspace)
    try:
        from onecode.kernel.checkpoint import write_global_wal
        write_global_wal(ctx.model_context, verified)
        verified["wal_write_status"] = "ok"
    except (OSError, ValueError) as ex:
        verified["wal_write_status"] = "failed"
        verified["wal_write_error_count"] = verified.get("wal_write_error_count", 0) + 1
        verified.setdefault("warnings", []).append(f"wal_write_failed: {type(ex).__name__}: {ex}")

    return verified

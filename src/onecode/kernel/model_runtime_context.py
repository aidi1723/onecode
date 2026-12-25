"""Kernel warning capture and immutable runtime context for model task orchestration."""
from __future__ import annotations

import contextvars
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Callable

from onecode.kernel.execution_contracts import ExecutionStep
from onecode.kernel.model_provider import ModelPlan
from onecode.kernel.verifier import VerifierSpec
from onecode.kernel.model_budget import ModelRuntimeBudget

_KERNEL_WARNINGS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "onecode_kernel_warnings",
    default=None,
)


def _record_kernel_fault(scope: str, exc: BaseException) -> None:
    """Keep the current control flow, and retain the exception on the active task."""
    bucket = _KERNEL_WARNINGS.get()
    if bucket is None:
        return
    message = f"{scope}: {type(exc).__name__}: {exc}"
    if message not in bucket:
        bucket.append(message)


def _merge_kernel_warnings(result: dict[str, Any], bucket: list[str]) -> dict[str, Any]:
    """Attach unique recorded kernel warnings onto the task result payload."""
    if not bucket:
        return result
    warnings = result.setdefault("warnings", [])
    if isinstance(warnings, list):
        for item in bucket:
            if item not in warnings:
                warnings.append(item)
    return result


_FINISH_PARAM_ORDER: tuple[str, ...] = (
    "task",
    "workspace",
    "sandbox_config",
    "max_repair_attempts",
    "active_provider",
    "model_context",
    "trace_path",
    "provider_config",
    "resolved_model",
    "http_timeout_seconds",
    "planning_context",
    "run_id",
    "resume_from_run_id",
    "run_metadata",
    "require_explicit_approval",
    "execution_approval",
    "on_turn",
)

_REPAIR_LOOP_PARAM_ORDER: tuple[str, ...] = (
    "task",
    "workspace",
    "run_metadata",
    "max_repair_attempts",
    "active_provider",
    "model_context",
    "trace_path",
    "provider_config",
    "resolved_model",
    "http_timeout_seconds",
    "planning_context",
    "run_id",
    "resume_from_run_id",
    "require_explicit_approval",
    "execution_approval",
    "on_turn",
    "sandbox_config",
)


@dataclass(frozen=True)
class ModelTaskRequest:
    """Structured request descriptor for `run_model_task` and `_execute_model_task`."""

    task: str
    workspace: Path
    http_timeout_seconds: float = 60.0
    run_id: str | None = None
    resume_from_run_id: str | None = None
    model: str | None = None
    api_key: str | None = None
    provider: Any | None = None
    provider_kind: str = "responses"
    endpoint: str | None = None
    plan_approval: Callable[[ModelPlan], bool] | None = None
    max_repair_attempts: int = 0
    task_mode: str | None = None
    safe_agent_route: Any | None = None
    require_explicit_approval: bool = True
    execution_approval: Callable[[Any], bool] | None = None
    on_turn: Callable[[dict[str, Any]], None] | None = None
    sandbox_config: Any | None = None
    preface: str | None = None
    approval_mode: str = "strict"
    agent_mode: str | None = None
    host_verifier_path: str | None = None
    max_turns: int | None = None
    phased: bool = False
    execution_scope: str | None = None
    rollback_on_failure: bool = False
    verifier_specs: tuple[VerifierSpec, ...] | None = None
    require_modification: bool | None = None
    runtime_budget: ModelRuntimeBudget | None = None

    @classmethod
    def from_call(
        cls,
        task: str | ModelTaskRequest,
        workspace: Path | None = None,
        *legacy_args: Any,
        **kwargs: Any,
    ) -> ModelTaskRequest:
        """Normalize a `ModelTaskRequest` or legacy positional/keyword call arguments."""
        if isinstance(task, cls):
            if workspace is not None:
                kwargs = {"workspace": workspace, **kwargs}
            return replace(task, **kwargs) if kwargs else task
        if not isinstance(task, str):
            raise TypeError("run_model_task() expected 'task' to be a str or ModelTaskRequest")
        if workspace is None:
            if "workspace" not in kwargs:
                raise TypeError("run_model_task() missing required argument: 'workspace'")
            workspace = kwargs.pop("workspace")
        field_names = [f.name for f in fields(cls)][2:]
        if len(legacy_args) > len(field_names):
            raise TypeError(f"run_model_task() takes at most {len(field_names) + 2} positional arguments")
        bound: dict[str, Any] = dict(zip(field_names, legacy_args))
        for key, val in kwargs.items():
            if key in bound:
                raise TypeError(f"run_model_task() got multiple values for argument '{key}'")
            bound[key] = val
        return cls(task=task, workspace=workspace, **bound)


@dataclass(frozen=True)
class ModelTaskRuntimeContext:
    """Immutable parameter bundle passed across model planning, narrow writes, and repair loops."""

    task: str
    workspace: Path
    max_repair_attempts: int
    active_provider: Any
    model_context: Any
    trace_path: Path
    provider_config: Any = None
    resolved_model: str = ""
    http_timeout_seconds: float = 60.0
    planning_context: dict[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    resume_from_run_id: str | None = None
    require_explicit_approval: bool = True
    approval_mode: str = "strict"
    execution_approval: Callable[[Any], bool] | None = None
    on_turn: Callable[[dict[str, Any]], None] | None = None
    sandbox_config: Any | None = None
    run_metadata: dict[str, Any] = field(default_factory=dict)
    plan_approval: Callable[[ModelPlan], bool] | None = None
    max_turns: int | None = None
    phased: bool = False
    execution_scope: str = "full_terminal"
    rollback_on_failure: bool = False
    verifier_specs: tuple[VerifierSpec, ...] | None = None
    require_modification: bool | None = None
    runtime_budget: ModelRuntimeBudget | None = None
    fallback_providers: tuple[tuple[Any, str], ...] = ()

    @classmethod
    def _coerce_positional_and_keyword(
        cls,
        param_order: tuple[str, ...],
        runtime_ctx: Any,
        legacy_args: tuple[Any, ...],
        legacy_kwargs: dict[str, Any],
    ) -> ModelTaskRuntimeContext:
        normalized_kwargs = dict(legacy_kwargs)
        if "provider" in normalized_kwargs:
            provider_val = normalized_kwargs.pop("provider")
            normalized_kwargs.setdefault("active_provider", provider_val)
        if isinstance(runtime_ctx, cls):
            if legacy_args:
                raise TypeError("Unexpected positional arguments alongside ModelTaskRuntimeContext")
            return replace(runtime_ctx, **normalized_kwargs) if normalized_kwargs else runtime_ctx
        positional = () if (runtime_ctx is None and not legacy_args) else (runtime_ctx, *legacy_args)
        if len(positional) > len(param_order):
            raise TypeError(f"Expected at most {len(param_order)} positional runtime arguments, got {len(positional)}")
        bound: dict[str, Any] = dict(zip(param_order, positional))
        for key, val in normalized_kwargs.items():
            if key in bound:
                raise TypeError(f"Got multiple values for runtime argument '{key}'")
            bound[key] = val
        return cls(**bound)

    @classmethod
    def coerce_finish_call(
        cls,
        runtime_ctx: Any,
        legacy_args: tuple[Any, ...],
        legacy_kwargs: dict[str, Any],
    ) -> ModelTaskRuntimeContext:
        """Accept a `ModelTaskRuntimeContext` or legacy `_finish_verified_task` positional/keyword args."""
        return cls._coerce_positional_and_keyword(_FINISH_PARAM_ORDER, runtime_ctx, legacy_args, legacy_kwargs)

    @classmethod
    def coerce_repair_loop_call(
        cls,
        runtime_ctx: Any,
        legacy_args: tuple[Any, ...],
        legacy_kwargs: dict[str, Any],
    ) -> ModelTaskRuntimeContext:
        """Accept a `ModelTaskRuntimeContext` or legacy `_run_model_task_repair_loop` args."""
        return cls._coerce_positional_and_keyword(_REPAIR_LOOP_PARAM_ORDER, runtime_ctx, legacy_args, legacy_kwargs)

    @classmethod
    def coerce_keyword_call(
        cls,
        runtime_ctx: ModelTaskRuntimeContext | None,
        legacy_kwargs: dict[str, Any],
    ) -> ModelTaskRuntimeContext:
        """Accept a `ModelTaskRuntimeContext` or legacy keyword arguments."""
        return cls._coerce_positional_and_keyword((), runtime_ctx, (), legacy_kwargs)

    def with_execution_state(
        self,
        *,
        run_metadata: dict[str, Any],
        require_explicit_approval: bool,
        execution_approval: Callable[[ExecutionStep], bool] | None,
    ) -> ModelTaskRuntimeContext:
        """Return a shallow copy bound to computed run metadata and resolved approval settings."""
        return replace(
            self,
            run_metadata=run_metadata,
            require_explicit_approval=require_explicit_approval,
            execution_approval=execution_approval,
        )

    def _shared_loop_kwargs(self) -> dict[str, Any]:
        """Return shared task, workspace, provider-config, and callback fields across execution/repair calls."""
        return {
            "task": self.task,
            "workspace": self.workspace,
            "max_repair_attempts": self.max_repair_attempts,
            "model_context": self.model_context,
            "trace_path": self.trace_path,
            "provider_config": self.provider_config,
            "resolved_model": self.resolved_model,
            "http_timeout_seconds": self.http_timeout_seconds,
            "planning_context": self.planning_context,
            "run_id": self.run_id,
            "resume_from_run_id": self.resume_from_run_id,
            "run_metadata": self.run_metadata,
            "require_explicit_approval": self.require_explicit_approval,
            "execution_approval": self.execution_approval,
            "on_turn": self.on_turn,
            "verifier_specs": self.verifier_specs,
            "require_modification": self.require_modification,
        }

    def terminal_task_kwargs(self) -> dict[str, Any]:
        """Return keyword arguments for `_run_terminal_model_task`."""
        return {
            "task": self.task,
            "workspace": self.workspace,
            "active_provider": self.active_provider,
            "model_context": self.model_context,
            "trace_path": self.trace_path,
            "sandbox_config": self.sandbox_config,
            "max_repair_attempts": self.max_repair_attempts,
            "on_turn": self.on_turn,
            "resolved_model": self.resolved_model,
            "http_timeout_seconds": self.http_timeout_seconds,
            "approval_mode": self.approval_mode,
            "require_explicit_approval": self.require_explicit_approval,
            "execution_approval": self.execution_approval,
            "plan_approval": self.plan_approval,
            "max_turns": self.max_turns,
            "phased": self.phased,
            "execution_scope": self.execution_scope,
            "rollback_on_failure": self.rollback_on_failure,
            "verifier_specs": self.verifier_specs,
            "require_modification": self.require_modification,
        }

    def execute_plan_kwargs(self, *, run_metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return keyword arguments for `execute_model_plan`."""
        return {
            "_continue_run": True,
            "workspace": self.workspace,
            "http_timeout_seconds": self.http_timeout_seconds,
            "run_id": self.run_id,
            "resume_from_run_id": self.resume_from_run_id,
            "run_metadata": run_metadata if run_metadata is not None else self.run_metadata,
            "require_explicit_approval": self.require_explicit_approval,
            "approval_callback": self.execution_approval,
            "on_turn": self.on_turn,
        }

    def plan_kwargs(self) -> dict[str, Any]:
        """Return keyword arguments for `_initial_model_plan`."""
        return {
            "task": self.task,
            "max_repair_attempts": self.max_repair_attempts,
            "provider": self.active_provider,
            "model_context": self.model_context,
            "trace_path": self.trace_path,
            "provider_config": self.provider_config,
            "resolved_model": self.resolved_model,
            "http_timeout_seconds": self.http_timeout_seconds,
            "planning_context": self.planning_context,
        }

    def early_plan_kwargs(self, plan: ModelPlan) -> dict[str, Any]:
        """Return keyword arguments for `early_model_plan_result`."""
        return {
            "require_explicit_approval": self.require_explicit_approval,
            "workspace": self.workspace,
            "model_context": self.model_context,
            "trace_path": self.trace_path,
            "plan": plan,
            "provider_config": self.provider_config,
            "resolved_model": self.resolved_model,
            "planning_context": self.planning_context,
            "user_task": self.task,
            "approval_mode": self.approval_mode,
        }

    def narrow_write_kwargs(self, plan: ModelPlan, result: dict[str, Any]) -> dict[str, Any]:
        """Return keyword arguments for `_write_following_narrow_files`."""
        return {
            **self._shared_loop_kwargs(),
            "plan": plan,
            "result": result,
            "provider": self.active_provider,
        }

    def finish_verified_kwargs(self, result: dict[str, Any]) -> dict[str, Any]:
        """Return keyword arguments for `_finish_verified_task`."""
        return {
            **self._shared_loop_kwargs(),
            "result": result,
            "sandbox_config": self.sandbox_config,
            "provider": self.active_provider,
        }

    def repair_loop_kwargs(self, result: dict[str, Any]) -> dict[str, Any]:
        """Return keyword arguments for `_run_model_task_repair_loop`."""
        return {
            **self._shared_loop_kwargs(),
            "result": result,
            "active_provider": self.active_provider,
            "sandbox_config": self.sandbox_config,
        }

    def repair_plan_kwargs(
        self,
        *,
        prompt: str,
        span_id: str,
        posture: str,
        score: float | None,
    ) -> dict[str, Any]:
        """Return keyword arguments for `_obtain_validated_repair_plan`."""
        return {
            "provider": self.active_provider,
            "prompt": prompt,
            "model_context": self.model_context,
            "trace_path": self.trace_path,
            "provider_config": self.provider_config,
            "resolved_model": self.resolved_model,
            "http_timeout_seconds": self.http_timeout_seconds,
            "planning_context": self.planning_context,
            "span_id": span_id,
            "workspace": self.workspace,
            "task": self.task,
            "posture": posture,
            "score": score,
        }

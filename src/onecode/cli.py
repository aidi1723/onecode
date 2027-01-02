import argparse
import json
import os
import re
import time

from pathlib import Path
from typing import Any

DEFAULT_VERIFIER_POLICY_PATH = ".onecode/verifier-policy.json"

from onecode.cli_commands.configuration import (
    dispatch_configuration_command,
    register_configuration_commands,
)
from onecode.cli_commands.approvals import (
    dispatch_approvals_command,
    register_approvals_commands,
)
from onecode.cli_commands.release import dispatch_release_command, register_release_commands
from onecode.kernel import run_inspection as _run_inspection
from onecode.kernel.execution_state_policy import process_exit_code
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot
from onecode.kernel.shell_projection import (
    attach_shell_projection,
)
from onecode.cli_commands.workspace_recovery import dispatch_workspace_recovery_command, register_workspace_recovery_commands
from onecode.cli_commands.local_interfaces import (
    dispatch_local_interface_command,
    register_local_interface_commands,
)


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return parsed


def safe_task_id_for_cli(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()[:80] or "extra"


def __getattr__(name: str) -> Any:
    run_inspection_exports = {
        "align_counts_with_manifest",
        "apply_task_resume_evidence",
        "apply_verifier_evidence",
        "apply_verifier_evidence_from_dicts",
        "delivery_summary",
        "halted_task_resume_result",
        "inspect_run",
        "list_runs",
        "task_status_from_verifier_dicts",
        "verifier_dicts",
        "verifier_failure",
        "write_result_ledger",
    }
    if name in run_inspection_exports:
        return getattr(_run_inspection, name)
    if name in {"READ_ONLY_COMMANDS", "math_audit_payload"}:
        from onecode.cli_commands import read_only

        return getattr(read_only, name)
    if name == "run_doctor":
        from onecode.kernel.diagnostics import run_doctor

        return run_doctor
    runtime_exports = {
        "execute_plan": ("onecode.kernel.execution_engine", "execute_plan"),
        "execution_trace_to_dict": ("onecode.kernel.execution_plan_loader", "execution_trace_to_dict"),
        "load_execution_plan": ("onecode.kernel.execution_plan_loader", "load_execution_plan"),
        "run_task": ("onecode.kernel.runner", "run_task"),
        "load_task_plan": ("onecode.kernel.task_plan", "load_task_plan"),
        "PlannedAsset": ("onecode.kernel.task_resume", "PlannedAsset"),
        "classify_task_resume": ("onecode.kernel.task_resume", "classify_task_resume"),
        "build_provider": ("onecode.kernel.model_loop", "build_provider"),
        "execute_model_plan": ("onecode.kernel.model_loop", "execute_model_plan"),
        "is_patch_only_repair_plan": ("onecode.kernel.model_loop", "is_patch_only_repair_plan"),
        "run_model_task": ("onecode.kernel.model_loop", "run_model_task"),
        "api_key_from_env": ("onecode.kernel.model_provider", "api_key_from_env"),
        "build_provider_config": ("onecode.kernel.model_provider", "build_provider_config"),
        "SandboxConfig": ("onecode.kernel.sandbox", "SandboxConfig"),
        "run_sandbox_smoke": ("onecode.kernel.sandbox", "run_sandbox_smoke"),
        "audit_self": ("onecode.self_audit", "audit_self"),
        "DEFAULT_VERIFIER_POLICY_PATH": ("onecode.kernel.verifier", "DEFAULT_VERIFIER_POLICY_PATH"),
        "load_verifier_policy": ("onecode.kernel.verifier", "load_verifier_policy"),
        "run_verifier": ("onecode.kernel.verifier", "run_verifier"),
        "validate_selected_verifiers": ("onecode.kernel.verifier", "validate_selected_verifiers"),
        "compare_benchmark_tasks": ("onecode.benchmark", "compare_benchmark_tasks"),
        "load_benchmark_tasks": ("onecode.benchmark", "load_benchmark_tasks"),
        "run_benchmark_tasks": ("onecode.benchmark", "run_benchmark_tasks"),
        "dispatch_read_only_command": ("onecode.cli_commands.read_only", "dispatch_read_only_command"),
        "register_read_only_commands": ("onecode.cli_commands.read_only", "register_read_only_commands"),
    }
    if name in runtime_exports or name in {"dispatch_read_only_command", "register_read_only_commands"}:
        from importlib import import_module

        module_name, export_name = runtime_exports.get(
            name,
            ("onecode.cli_commands.read_only", name),
        )
        return getattr(import_module(module_name), export_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _runtime_attr(module_name: str, name: str):
    from importlib import import_module

    return getattr(import_module(module_name), name)


def execute_plan(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.execution_engine", "execute_plan")(*args, **kwargs)


def execution_trace_to_dict(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.execution_plan_loader", "execution_trace_to_dict")(*args, **kwargs)


def load_execution_plan(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.execution_plan_loader", "load_execution_plan")(*args, **kwargs)


def run_task(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.runner", "run_task")(*args, **kwargs)


def PlannedAsset(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.task_resume", "PlannedAsset")(*args, **kwargs)


def classify_task_resume(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.task_resume", "classify_task_resume")(*args, **kwargs)


def build_provider(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.model_loop", "build_provider")(*args, **kwargs)


def execute_model_plan(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.model_loop", "execute_model_plan")(*args, **kwargs)


def is_patch_only_repair_plan(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.model_loop", "is_patch_only_repair_plan")(*args, **kwargs)


def run_model_task(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.model_loop", "run_model_task")(*args, **kwargs)


def api_key_from_env(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.model_provider", "api_key_from_env")(*args, **kwargs)


def build_provider_config(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.model_provider", "build_provider_config")(*args, **kwargs)


def SandboxConfig(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.sandbox", "SandboxConfig")(*args, **kwargs)


def run_sandbox_smoke(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.sandbox", "run_sandbox_smoke")(*args, **kwargs)


def audit_self(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.self_audit", "audit_self")(*args, **kwargs)


def load_verifier_policy(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.verifier", "load_verifier_policy")(*args, **kwargs)


def run_verifier(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.verifier", "run_verifier")(*args, **kwargs)


def validate_selected_verifiers(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.kernel.verifier", "validate_selected_verifiers")(*args, **kwargs)


def compare_benchmark_tasks(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.benchmark", "compare_benchmark_tasks")(*args, **kwargs)


def load_benchmark_tasks(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.benchmark", "load_benchmark_tasks")(*args, **kwargs)


def run_benchmark_tasks(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.benchmark", "run_benchmark_tasks")(*args, **kwargs)


def dispatch_read_only_command(*args: Any, **kwargs: Any):
    return _runtime_attr("onecode.cli_commands.read_only", "dispatch_read_only_command")(*args, **kwargs)


def verifier_dicts(*args: Any, **kwargs: Any):
    return getattr(_run_inspection, "verifier_dicts")(*args, **kwargs)


def verifier_failure(*args: Any, **kwargs: Any):
    return getattr(_run_inspection, "verifier_failure")(*args, **kwargs)


def write_result_ledger(*args: Any, **kwargs: Any):
    return getattr(_run_inspection, "write_result_ledger")(*args, **kwargs)


def align_counts_with_manifest(*args: Any, **kwargs: Any):
    return getattr(_run_inspection, "align_counts_with_manifest")(*args, **kwargs)


def apply_verifier_evidence_from_dicts(*args: Any, **kwargs: Any):
    return getattr(_run_inspection, "apply_verifier_evidence_from_dicts")(*args, **kwargs)


def apply_verifier_evidence(*args: Any, **kwargs: Any):
    return getattr(_run_inspection, "apply_verifier_evidence")(*args, **kwargs)


def apply_task_resume_evidence(*args: Any, **kwargs: Any):
    return getattr(_run_inspection, "apply_task_resume_evidence")(*args, **kwargs)


def halted_task_resume_result(*args: Any, **kwargs: Any):
    return getattr(_run_inspection, "halted_task_resume_result")(*args, **kwargs)


def cli_evidence_defaults() -> tuple[str, str]:
    profile = os.environ.get("ONECODE_EVIDENCE_PROFILE", "light").strip().lower()
    if profile in {"light", "wal", "wal-relaxed"}:
        return "wal", "relaxed"
    if profile in {"strict", "full", "full-strict"}:
        return "full", "strict"
    raise ValueError("ONECODE_EVIDENCE_PROFILE must be 'light' or 'strict'")


def build_parser(*, include_experimental: bool = False, prog: str = "onecode") -> argparse.ArgumentParser:
    from onecode import __version__
    from onecode.cli_commands.read_only import register_read_only_commands

    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("task")
    run_parser.add_argument("--workspace", default=".")
    run_parser.add_argument("--http-timeout-seconds", type=float, default=60)
    run_parser.add_argument("--run-id", default=None)
    run_parser.add_argument("--simulate-action-seconds", type=float, default=0)
    run_parser.add_argument("--write-path", default=None)
    run_parser.add_argument("--write-content", default=None)
    run_parser.add_argument("--write-text", action="append", default=None)
    run_parser.add_argument("--intent-type", default="noop")
    run_parser.add_argument("--command", dest="intent_command", default=None)
    run_parser.add_argument("--resume-from", default=None)
    run_parser.add_argument("--patch-path", default=None)
    run_parser.add_argument("--search-block", default=None)
    run_parser.add_argument("--replace-block", default=None)
    run_parser.add_argument("--max-task-chars", type=positive_int, default=100_000)
    run_parser.add_argument("--max-write-bytes", type=positive_int, default=5_000_000)
    run_parser.add_argument("--max-actions", type=positive_int, default=100)
    run_parser.add_argument("--max-trace-bytes", type=positive_int, default=5_000_000)
    run_parser.add_argument("--max-run-seconds", type=positive_float, default=600.0)
    run_parser.add_argument("--completed-evidence-mode", choices=["full", "wal"], default=None)
    run_parser.add_argument("--evidence-durability", choices=["strict", "relaxed"], default=None)

    run_plan_parser = subparsers.add_parser("run-plan")
    run_plan_parser.add_argument("--workspace", default=".")
    run_plan_parser.add_argument("--plan", required=True)
    run_plan_parser.add_argument("--http-timeout-seconds", type=float, default=60)
    run_plan_parser.add_argument("--run-id", default=None)
    run_plan_parser.add_argument("--resume-from", default=None)
    run_plan_parser.add_argument("--verifier-policy", default=None)
    run_plan_parser.add_argument("--verifier", action="append", default=None)
    run_plan_parser.add_argument("--sandbox-image", default="python:3.12-slim")
    run_plan_parser.add_argument("--sandbox-network", default="none")
    run_plan_parser.add_argument("--repair-model", default=None)
    run_plan_parser.add_argument("--repair-provider", default="responses")
    run_plan_parser.add_argument("--repair-endpoint", default=None)
    run_plan_parser.add_argument("--repair-api-key", default=None)
    run_plan_parser.add_argument("--max-repair-attempts", type=int, default=0)

    run_execution_plan_parser = subparsers.add_parser("run-execution-plan")
    run_execution_plan_parser.add_argument("--workspace", default=".")
    run_execution_plan_parser.add_argument("--plan", required=True)
    run_execution_plan_parser.add_argument("--run-id", default=None)
    run_execution_plan_parser.add_argument("--resume-from", default=None)
    run_execution_plan_parser.add_argument("--approve", action="store_true")

    run_model_parser = subparsers.add_parser("run-model")
    run_model_parser.add_argument("task")
    run_model_parser.add_argument("--workspace", default=".")
    run_model_parser.add_argument("--http-timeout-seconds", type=float, default=None)
    run_model_parser.add_argument("--run-id", default=None)
    run_model_parser.add_argument("--resume-from", default=None)
    run_model_parser.add_argument("--sandbox-image", default="python:3.12-slim")
    run_model_parser.add_argument("--sandbox-network", default="none")
    run_model_parser.add_argument("--model", default=None)
    run_model_parser.add_argument("--api-key", default=None)
    run_model_parser.add_argument(
        "--provider",
        choices=[
            "responses",
            "chat",
            "openai-compatible",
            "compatible",
            "qwen",
            "dashscope",
            "deepseek",
            "kimi",
            "moonshot",
            "zhipu",
            "glm",
        ],
        default=None,
    )
    run_model_parser.add_argument("--endpoint", default=None)
    run_model_parser.add_argument("--max-repair-attempts", type=int, default=0)
    run_model_parser.add_argument("--approve", action="store_true")
    run_model_parser.add_argument("--verifier-policy", default=None)
    run_model_parser.add_argument("--verifier", action="append", default=None)
    run_model_parser.add_argument(
        "--agent-mode",
        choices=["classic", "terminal", "phased_terminal"],
        default=None,
        help="Agent execution mode: terminal (stateful agent loop), phased_terminal, or classic",
    )
    run_model_parser.add_argument("--phased", action="store_true", help="Enable two-phase terminal orchestration")
    run_model_parser.add_argument(
        "--execution-scope",
        choices=["read_only", "patch_guarded", "full_terminal"],
        default=None,
        help="Tool execution scope capability policy",
    )
    run_model_parser.add_argument(
        "--rollback-on-failure",
        action="store_true",
        help="Revert modified files if session halts without completing",
    )
    run_model_parser.add_argument("--max-turns", type=int, default=15, help="Maximum terminal interaction turns")
    run_model_parser.add_argument("--max-model-tokens", type=positive_int, default=None)
    run_model_parser.add_argument("--max-model-cost-usd", type=positive_float, default=None)
    run_model_parser.add_argument("--max-model-seconds", type=positive_float, default=None)
    run_model_parser.add_argument("--max-model-requests", type=positive_int, default=128)
    run_model_parser.add_argument("--input-cost-per-million", type=positive_float, default=None)
    run_model_parser.add_argument("--output-cost-per-million", type=positive_float, default=None)

    register_read_only_commands(subparsers)
    register_workspace_recovery_commands(subparsers)

    register_configuration_commands(subparsers)
    register_approvals_commands(subparsers)
    register_release_commands(subparsers)

    audit_self_parser = subparsers.add_parser("audit-self")
    audit_self_parser.add_argument(
        "--no-unittest",
        action="store_true",
        help="Skip the unittest suite for a fast self-audit",
    )

    benchmark_parser = subparsers.add_parser("benchmark")
    benchmark_parser.add_argument("--tasks-dir", default="benchmarks/tasks")
    benchmark_parser.add_argument("--run", action="store_true")
    benchmark_parser.add_argument("--compare-baseline", action="store_true")
    benchmark_parser.add_argument("--workspace-root", default=None)
    benchmark_parser.add_argument("--report", default=None)

    sandbox_smoke_parser = subparsers.add_parser("sandbox-smoke")
    sandbox_smoke_parser.add_argument("--workspace", default=".")
    sandbox_smoke_parser.add_argument("--image", default="python:3.12-slim")
    sandbox_smoke_parser.add_argument("--network", default="none")
    sandbox_smoke_parser.add_argument("--memory", default="512m")
    sandbox_smoke_parser.add_argument("--cpus", default="1")
    sandbox_smoke_parser.add_argument("--timeout-seconds", type=int, default=60)
    sandbox_smoke_parser.add_argument("--report", default=None)

    mcp_parser = subparsers.add_parser("mcp")
    mcp_parser.add_argument("--config", action="store_true", help="Output MCP client configuration JSON")
    mcp_parser.add_argument("--target", default="claude", choices=["claude", "cursor", "goose"], help="Target client for config")

    register_local_interface_commands(subparsers)
    return parser

def build_run_plan_repair_prompt(
    task: str,
    result: dict,
    verifier_results: list[dict],
    planned_asset_paths: list[str],
) -> str:
    failed_verifiers = [verifier for verifier in verifier_results if verifier.get("status") != "passed"]
    verifier_lines = []
    precision_targets: list[str] = []
    for verifier in failed_verifiers:
        tail = str(verifier.get("stderr_tail") or "")
        m = re.search(r"(AssertionError: [^\n]+)", tail)
        if m and not precision_targets:
            label = "Precision assertion target"
            precision_targets.append(
                f"- {label}: {m.group(1).strip()}. Focus surgical edit directly on resolving this discrepancy; do not repeat previous values."
            )
        verifier_lines.append(
            "\n".join(
                [
                    f"- id: {verifier.get('id')}",
                    f"  status: {verifier.get('status')}",
                    f"  reason: {verifier.get('reason')}",
                    f"  exit_code: {verifier.get('exit_code')}",
                    f"  stdout_tail: {verifier.get('stdout_tail')}",
                    f"  stderr_tail: {verifier.get('stderr_tail')}",
                ]
            )
        )
    target_block = ("\n" + "\n".join(precision_targets) + "\n") if precision_targets else ""
    return (
        "Repair the OneCode run-plan verifier failure using patches only.\n"
        f"Original task: {task}\n"
        f"Run id: {result.get('run_id')}\n"
        f"Planned asset paths: {', '.join(planned_asset_paths)}\n"
        f"Task status code: {result.get('task_status_code')}\n"
        f"Task transition action: {result.get('task_transition_action')}\n"
        f"Task transition reason: {result.get('task_transition_reason')}\n"
        f"Task resume decisions: {json.dumps(result.get('task_resume_decisions', []), ensure_ascii=False)}\n"
        "Failed verifier evidence:\n"
        f"{chr(10).join(verifier_lines) if verifier_lines else '- unavailable'}\n"
        f"{target_block}"
        "Return JSON with patches only. Do not return assets or execution_plan."
    )


def repair_provider_for_args(args: Any) -> tuple[Any, str]:
    config = build_provider_config(args.repair_provider, endpoint=args.repair_endpoint, model=args.repair_model)
    api_key = args.repair_api_key if args.repair_api_key is not None else api_key_from_env(provider_kind=args.repair_provider)
    if api_key is None:
        raise ValueError(f"{config.env_key} is required for run-plan repair")
    return build_provider(api_key, args.repair_provider, args.repair_endpoint), config.model


def _run_plan_repair_assets(current_result: dict, repair_result: dict, workspace: Path) -> list[dict]:
    """Project latest successful per-path receipts; attempts remain in repair history."""
    assets: list[dict] = []
    positions: dict[str, int] = {}

    def path_key(path: str) -> str:
        return str((workspace / path).resolve())

    for asset in current_result.get("assets", []):
        payload = asset.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("path"), str):
            path = path_key(payload["path"])
            if path in positions:
                assets[positions[path]] = asset
                continue
            positions[path] = len(assets)
        assets.append(asset)
    for asset in repair_result.get("assets", []):
        if not isinstance(asset, dict) or asset.get("status") not in {"completed", "skipped"}:
            continue
        payload = asset.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("path"), str):
            continue
        if not isinstance(payload.get("sha256"), str):
            continue
        path = path_key(payload["path"])
        if path in positions:
            index = positions[path]
            retained_path = assets[index]["payload"]["path"]
            assets[index] = {**asset, "payload": {**payload, "path": retained_path}}
        else:
            positions[path] = len(assets)
            assets.append(asset)
    return assets


def apply_run_plan_repair(
    result: dict,
    task: str,
    workspace: Path,
    http_timeout_seconds: float,
    verifier_specs: list,
    planned_asset_paths: list[str],
    args: Any,
    sandbox_config: Any | None = None,
) -> dict:
    from onecode.kernel.run_inspection import repair_outcome
    from onecode.kernel.state_records import public_state_record

    initial_verifiers = verifier_dicts(result.get("verifier_results", []))
    if verifier_failure(initial_verifiers) is None or args.max_repair_attempts <= 0:
        return result

    provider, model = repair_provider_for_args(args)
    repair_results = []  # type: ignore
    repair_verifier_results = []  # type: ignore
    prompt_evidence = []
    current_result = {**result, "initial_assets": result.get("assets", [])}
    current_verifiers = initial_verifiers

    from onecode.kernel.model_repair import (
        compute_repair_cooldown_seconds,
        resolve_effective_repair_attempts,
    )
    effective_attempts = resolve_effective_repair_attempts(workspace, args.max_repair_attempts)

    for attempt in range(1, effective_attempts + 1):
        if attempt >= 2:
            cooldown_s = compute_repair_cooldown_seconds(attempt, status_code=47)
            if cooldown_s > 0:
                time.sleep(cooldown_s)
        prompt = build_run_plan_repair_prompt(task, current_result, current_verifiers, planned_asset_paths)
        prompt_evidence.append(
            {
                "attempt": attempt,
                "failed_verifier_ids": [
                    verifier.get("id") for verifier in current_verifiers if verifier.get("status") != "passed"
                ],
                "planned_asset_paths": planned_asset_paths,
            }
        )
        repair_plan = provider.create_plan(prompt, model=model, http_timeout_seconds=http_timeout_seconds)
        if not is_patch_only_repair_plan(repair_plan):
            rejected = {
                **current_result,
                "status": "halted",
                "partial": True,
                "repaired": False,
                "repair_attempt_count": attempt,
                "initial_verifier_results": initial_verifiers,
                "repair_verifier_results": repair_verifier_results,
                "repair_results": repair_results,
                "repair_rejected_reason": "repair_plan_must_use_patches_only",
                "repair_prompt_evidence": prompt_evidence,
            }
            return write_result_ledger(workspace, rejected)

        repair_result = execute_model_plan(
            repair_plan,
            _continue_run=True,
            workspace=workspace,
            http_timeout_seconds=http_timeout_seconds,
            run_id=current_result["run_id"],
            resume_from_run_id=current_result.get("resumed_from"),
            run_metadata={
                "repair_attempt": attempt,
                "governance_mode": "degraded" if attempt >= 2 else "autonomous",
            },
            approval_callback=lambda step: True,
        )
        repair_results.append(public_state_record(repair_result))
        latest_verifiers = [
            {**verifier.to_dict(), "required": True}
            for verifier in [run_verifier(workspace, spec, sandbox_config=sandbox_config) for spec in verifier_specs]
        ]
        repair_verifier_results.append(latest_verifiers)
        # Publish the repaired revision's effective receipts while preserving
        # immutable checkpoint/repair history and cumulative persisted counts.
        # A passing verifier cannot turn an incomplete repair into completion.
        current_revision = repair_outcome(align_counts_with_manifest(workspace, current_result), repair_result)
        effective_assets = _run_plan_repair_assets(current_revision, repair_result, workspace)
        primary_payload = current_result.get("payload")
        primary_fields = {}
        if isinstance(primary_payload, dict):
            for asset in effective_assets:
                payload = asset.get("payload")
                if isinstance(payload, dict) and payload.get("path") == primary_payload.get("path"):
                    primary_fields = {"payload": payload, "sha256": payload.get("sha256")}
                    break
        recheck = {
            **current_revision,
            **primary_fields,
            "assets": effective_assets,
        }
        current_result = apply_verifier_evidence_from_dicts(recheck, workspace, latest_verifiers)
        current_verifiers = latest_verifiers
        if current_result.get("delivery_status") == "deliverable":
            repaired = {
                **align_counts_with_manifest(workspace, current_result),
                "status": "completed",
                "reason": None,
                "partial": False,
                "delivery_status": "deliverable",
                "repaired": True,
                "repair_attempt_count": attempt,
                "initial_verifier_results": initial_verifiers,
                "repair_verifier_results": repair_verifier_results,
                "repair_results": repair_results,
                "repair_rejected_reason": None,
                "repair_prompt_evidence": prompt_evidence,
            }
            return write_result_ledger(workspace, repaired)

    exhausted = {
        **align_counts_with_manifest(workspace, current_result),
        "status": "halted",
        "delivery_status": "blocked",
        "partial": True,
        "repaired": False,
        "repair_attempt_count": args.max_repair_attempts,
        "initial_verifier_results": initial_verifiers,
        "repair_verifier_results": repair_verifier_results,
        "repair_results": repair_results,
        "repair_rejected_reason": None,
        "repair_prompt_evidence": prompt_evidence,
    }
    return write_result_ledger(workspace, exhausted)


def run_plan_verifier_policy_path(workspace: Path, explicit_policy: str | None) -> Path:
    if explicit_policy is not None:
        return Path(explicit_policy)
    return workspace / DEFAULT_VERIFIER_POLICY_PATH


def dispatch_service_command(args: Any, parser: argparse.ArgumentParser) -> int | None:
    if args.subcommand == "audit-self":
        from onecode.kernel.diagnostics import run_doctor

        result = audit_self(Path.cwd(), run_doctor, run_unittest=not bool(args.no_unittest))
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["status"] == "ok" else 1

    if args.subcommand == "benchmark":
        try:
            tasks = load_benchmark_tasks(Path(args.tasks_dir))
        except ValueError as exc:
            parser.error(str(exc))
        if args.compare_baseline:
            result = compare_benchmark_tasks(
                tasks,
                workspace_root=Path(args.workspace_root) if args.workspace_root is not None else None,
                report_path=Path(args.report) if args.report is not None else None,
            )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0 if result["status"] == "completed" else 1
        if args.run:
            result = run_benchmark_tasks(
                tasks,
                workspace_root=Path(args.workspace_root) if args.workspace_root is not None else None,
                report_path=Path(args.report) if args.report is not None else None,
            )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0 if result["status"] == "completed" else 1
        result = {
            "status": "ready",
            "task_count": len(tasks),
            "tasks": [
                {
                    "id": task.id,
                    "expected_status": task.expected_status,
                    "assertion_count": len(task.assertions),
                }
                for task in tasks
            ],
        }
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0

    if args.subcommand == "sandbox-smoke":
        try:
            sandbox_workspace = Path(args.workspace)
            if not sandbox_workspace.exists():
                sandbox_workspace.mkdir(parents=True)
            result = run_sandbox_smoke(
                SandboxConfig(
                    workspace=sandbox_workspace,
                    image=args.image,
                    network=args.network,
                    memory=args.memory,
                    cpus=args.cpus,
                    timeout_seconds=args.timeout_seconds,
                ),
                report_path=Path(args.report) if args.report is not None else None,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        if result["status"] == "completed":
            return 0
        if result["status"] == "blocked":
            return 2
        return 1

    if args.subcommand == "mcp":
        if getattr(args, "config", False):
            from onecode.kernel.mcp_server import generate_mcp_client_config

            cfg = generate_mcp_client_config(getattr(args, "target", "claude"))
            print(json.dumps(cfg, indent=2, ensure_ascii=False))
            return 0
        from onecode.kernel.mcp_server import serve_stdio

        serve_stdio()
        return 0

    return None


def _halt_missing_sandbox_for_model(
    args: Any,
    effective_model: Any,
    verifier_specs: list[Any],
    sandbox_probe: tuple[str, str],
) -> int:
    from onecode.kernel.checkpoint import write_global_wal
    from onecode.kernel.context import create_context
    from onecode.kernel.evidence_io import sha256_text
    from onecode.kernel.model_provider import empty_model_usage
    from onecode.kernel.model_shared import ledger_fields_for_state
    from onecode.kernel.rule_schema import NEUTRAL_RULE_SCHEMA
    from onecode.kernel.state_records import public_state_record

    infra_reason, infra_detail = sandbox_probe
    context = create_context(
        workspace_root=Path(args.workspace),
        run_id=args.run_id,
        resume_from_run_id=args.resume_from,
        new_run=True,
    )
    verifier_results = [
        {
            "id": spec.id,
            "status": "failed",
            "reason": infra_reason,
            "failure_kind": "exception",
            "exit_code": None,
            "duration_ms": 0,
            "stdout_tail": "",
            "stderr_tail": infra_detail,
            "stdout_sha256": sha256_text(""),
            "stderr_sha256": sha256_text(infra_detail),
            "cwd": spec.cwd,
            "command": list(spec.command),
            "required": True,
        }
        for spec in verifier_specs
    ]
    result: dict[str, Any] = {
        "run_id": context.run_id,
        "status": "halted",
        "reason": infra_reason,
        "detail": infra_detail,
        "partial": True,
        "delivery_status": "blocked",
        "next_action": "inspect",
        "verifier_passed": False,
        "verifier_results": verifier_results,
        "requested_count": 0,
        "completed_count": 0,
        "skipped_count": 0,
        "failed_count": 1,
        "assets": [],
        "evidence_mode": "wal",
        "sandbox_denied": True,
        "turns_completed": 0,
        "agent_mode": getattr(args, "agent_mode", None) or os.environ.get("ONECODE_AGENT_MODE") or "terminal",
        "resolved_model": effective_model.model,
        "model_usage": empty_model_usage(),
        "rule_schema": NEUTRAL_RULE_SCHEMA,
        **ledger_fields_for_state(40),
    }
    wal_path = write_global_wal(context, result)
    result["wal_path"] = str(wal_path)
    result["wal_write_status"] = "ok"
    result = public_state_record(result)
    print(json.dumps(attach_shell_projection(result), ensure_ascii=False, sort_keys=True))
    return process_exit_code(status=result["status"], reason=result["reason"])


def dispatch_run_model_command(args: Any, parser: argparse.ArgumentParser) -> int:
    try:
        from onecode.kernel.effective_model_config import model_timeout_seconds_from_env, resolve_effective_model_config
        from onecode.kernel.model_config import read_model_config
        from onecode.kernel.model_budget import ModelRuntimeBudget

        effective_model = resolve_effective_model_config(
            os.environ, read_model_config(include_secret=True),
            provider=args.provider, endpoint=args.endpoint, model=args.model, api_key=args.api_key,
        )
        timeout = args.http_timeout_seconds if args.http_timeout_seconds is not None else model_timeout_seconds_from_env()
        runtime_budget = ModelRuntimeBudget(
            max_total_tokens=getattr(args, "max_model_tokens", None), max_cost_usd=getattr(args, "max_model_cost_usd", None),
            max_wallclock_seconds=getattr(args, "max_model_seconds", None), max_requests=getattr(args, "max_model_requests", 128),
            input_cost_per_million=getattr(args, "input_cost_per_million", None),
            output_cost_per_million=getattr(args, "output_cost_per_million", None),
        )
        effective_agent_mode = str(getattr(args, "agent_mode", None) or os.environ.get("ONECODE_AGENT_MODE") or "terminal").strip().lower()
        effective_scope = str(getattr(args, "execution_scope", None) or os.environ.get("ONECODE_EXECUTION_SCOPE") or "full_terminal").strip().lower()
        sandbox_config = SandboxConfig(
            workspace=Path(args.workspace),
            image=args.sandbox_image,
            network=args.sandbox_network,
            workspace_read_only=effective_scope == "read_only",
        )
        verifier_specs = []
        if args.verifier:
            policy_path = run_plan_verifier_policy_path(Path(args.workspace), args.verifier_policy)
            policy = load_verifier_policy(policy_path)
            verifier_specs = validate_selected_verifiers(Path(args.workspace), policy, args.verifier)
            from onecode.kernel.sandbox import probe_sandbox_availability

            sandbox_probe = probe_sandbox_availability()
            if sandbox_probe is not None:
                return _halt_missing_sandbox_for_model(args, effective_model, verifier_specs, sandbox_probe)
        cli_rollback = bool(getattr(args, "rollback_on_failure", False))
        cli_snapshot: WorkspaceSnapshot | None = None
        cli_baseline: tuple[dict[str, str], dict[str, bytes], set[str]] | None = None
        if cli_rollback and verifier_specs:
            cli_snapshot = WorkspaceSnapshot(Path(args.workspace))
            try:
                cli_baseline = cli_snapshot.capture_workspace_baseline()
            except (OSError, ValueError) as exc:
                raise ValueError(f'rollback baseline unavailable before dispatch: {exc}') from exc
        result = run_model_task(
            args.task,
            workspace=Path(args.workspace),
            http_timeout_seconds=timeout,
            run_id=args.run_id,
            resume_from_run_id=args.resume_from,
            model=effective_model.model,
            api_key=effective_model.api_key,
            provider_kind=effective_model.provider,
            endpoint=effective_model.endpoint,
            max_repair_attempts=args.max_repair_attempts,
            execution_approval=(lambda step: True) if args.approve else None,
            sandbox_config=sandbox_config,
            agent_mode=effective_agent_mode,
            phased=getattr(args, "phased", False) or (effective_agent_mode == "phased_terminal"),
            execution_scope=effective_scope,
            rollback_on_failure=cli_rollback,
            max_turns=getattr(args, "max_turns", 15),
            verifier_specs=tuple(verifier_specs) if args.verifier else None,
            runtime_budget=runtime_budget,
        )
        from onecode.kernel.verifier_receipts import verifier_receipt_is_current

        if verifier_specs and result["status"] == "completed" and not verifier_receipt_is_current(
            result, Path(args.workspace), verifier_specs, sandbox_config,
        ):
            from onecode.kernel.model_shared import _run_explicit_verifiers

            verifier_results, integrity_error = _run_explicit_verifiers(
                Path(args.workspace), tuple(verifier_specs), sandbox_config, runner=run_verifier,
            )
            if integrity_error:
                result["verifier_integrity_error"] = integrity_error
            selected_ids = {spec.id for spec in verifier_specs}
            result = {**result, "verifier_results": [item for item in result.get("verifier_results", [])
                                                    if isinstance(item, dict) and item.get("id") not in selected_ids]}
            result = apply_verifier_evidence(result, Path(args.workspace), verifier_results, required=True)
        if (
            cli_snapshot is not None
            and cli_baseline is not None
            and (result.get("status") != "completed" or result.get("delivery_status") == "blocked")
            and "rollback" not in result
        ):
            observation_errors = []
            try:
                post_hashes, _, _ = cli_snapshot.capture_workspace_baseline(capture_bytes=False)
                pre_hashes, pre_bytes, pre_oversized = cli_baseline
                cli_snapshot.record_command_changes(pre_hashes, pre_bytes, pre_oversized, post_hashes)
            except (OSError, ValueError) as exc:
                observation_errors.append(f'rollback changes unavailable: {exc}')
                result.update(status='halted', reason='read_error', verifier_integrity_error='read_error',
                              delivery_status='blocked', partial=True)
            result["rollback"] = cli_snapshot.rollback()
            if observation_errors:
                result['rollback']['rolled_back'] = False
                result['rollback']['errors'].extend(observation_errors)
            from onecode.kernel.run_inspection import refresh_rollback_receipts

            refresh_rollback_receipts(Path(args.workspace), result)
            if "run_id" in result:
                write_result_ledger(Path(args.workspace), result)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(attach_shell_projection(result), ensure_ascii=False, sort_keys=True))
    return process_exit_code(status=result["status"], reason=result["reason"])


def dispatch_run_command(args: Any, parser: argparse.ArgumentParser) -> int | None:
    if args.subcommand == "run-plan":
        from onecode.kernel.task_plan import load_task_plan_actions

        try:
            # SandboxConfig validates the workspace, so a missing directory must
            # surface as a usage error (exit 2), not as a bare ValueError traceback.
            sandbox_config = SandboxConfig(
                workspace=Path(args.workspace),
                image=args.sandbox_image,
                network=args.sandbox_network,
            )
            task, actions, plan_evidence = load_task_plan_actions(Path(args.plan), workspace=Path(args.workspace))
            if args.max_repair_attempts < 0:
                parser.error("--max-repair-attempts must be non-negative")
            if args.max_repair_attempts > 0 and not args.verifier:
                parser.error("--max-repair-attempts requires --verifier")
            verifier_specs = []
            if args.verifier:
                policy_path = run_plan_verifier_policy_path(Path(args.workspace), args.verifier_policy)
                policy = load_verifier_policy(policy_path)
                verifier_specs = validate_selected_verifiers(Path(args.workspace), policy, args.verifier)
            resume_summary = None
            if args.resume_from is not None:
                planned_assets = [
                    PlannedAsset(path=action["path"], content=action["content"]) for action in actions
                ]
                resume_summary = classify_task_resume(
                    workspace=Path(args.workspace),
                    source_run_id=args.resume_from,
                    planned_assets=planned_assets,
                    verifier_specs=verifier_specs,
                )
                if any(decision.kind == "halt" for decision in resume_summary.decisions):
                    result = halted_task_resume_result(
                        Path(args.workspace),
                        args.run_id,
                        args.resume_from,
                        resume_summary,
                    )
                    print(json.dumps(attach_shell_projection(result), ensure_ascii=False, sort_keys=True))
                    return process_exit_code(status=result["status"], reason=result["reason"])
            result = run_task(
                task,
                workspace=Path(args.workspace),
                http_timeout_seconds=args.http_timeout_seconds,
                run_id=args.run_id,
                plan_actions=actions,
                resume_from_run_id=args.resume_from,
                run_metadata=plan_evidence,
            )
            if verifier_specs and result["status"] == "completed":
                verifier_results = [run_verifier(Path(args.workspace), spec, sandbox_config=sandbox_config) for spec in verifier_specs]
                result = apply_verifier_evidence(result, Path(args.workspace), verifier_results, required=True)
                result = apply_run_plan_repair(
                    result=result,
                    task=task,
                    workspace=Path(args.workspace),
                    http_timeout_seconds=args.http_timeout_seconds,
                    verifier_specs=verifier_specs,
                    planned_asset_paths=[action["path"] for action in actions],
                    sandbox_config=sandbox_config,
                    args=args,
                )
            result = apply_task_resume_evidence(result, Path(args.workspace), resume_summary)
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(attach_shell_projection(result), ensure_ascii=False, sort_keys=True))
        return process_exit_code(status=result["status"], reason=result["reason"])

    if args.subcommand == "run-execution-plan":
        try:
            plan = load_execution_plan(Path(args.plan))
            trace = execute_plan(
                plan,
                workspace=Path(args.workspace),
                run_id=args.run_id,
                resume_from_run_id=args.resume_from,
                approval_callback=(lambda step: True) if args.approve else None,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(execution_trace_to_dict(trace), ensure_ascii=False, sort_keys=True))
        return 0 if trace.success else 1

    if args.subcommand == "run-model":
        return dispatch_run_model_command(args, parser)

    if args.subcommand == "run":
        if args.write_text and (args.write_path is not None or args.write_content is not None):
            parser.error("cannot combine --write-text with --write-path or --write-content")
        if args.write_text and (
            args.patch_path is not None or args.search_block is not None or args.replace_block is not None
        ):
            parser.error("cannot combine --write-text with patch arguments")
        try:
            default_evidence_mode, default_evidence_durability = cli_evidence_defaults()
            result = run_task(
                args.task,
                workspace=Path(args.workspace),
                http_timeout_seconds=args.http_timeout_seconds,
                run_id=args.run_id,
                simulated_action_seconds=args.simulate_action_seconds,
                write_path=args.write_path,
                write_content=args.write_content,
                write_texts=args.write_text,
                intent_type=args.intent_type,
                command=args.intent_command,
                resume_from_run_id=args.resume_from,
                patch_path=args.patch_path,
                search_block=args.search_block,
                replace_block=args.replace_block,
                max_task_chars=args.max_task_chars,
                max_write_bytes=args.max_write_bytes,
                max_actions=args.max_actions,
                max_trace_bytes=args.max_trace_bytes,
                max_run_seconds=args.max_run_seconds,
                completed_evidence_mode=args.completed_evidence_mode or default_evidence_mode,
                evidence_durability=args.evidence_durability or default_evidence_durability,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(attach_shell_projection(result), ensure_ascii=False, sort_keys=True))
        return process_exit_code(status=result["status"], reason=result["reason"])

    parser.error(f"unknown command: {args.subcommand}")
    return 2


def main(
    argv: list[str] | None = None,
    *,
    include_experimental: bool = False,
    prog: str = "onecode",
) -> int:
    parser = build_parser(include_experimental=include_experimental, prog=prog)
    args = parser.parse_args(argv)
    recovery_exit = dispatch_workspace_recovery_command(args, parser)
    if recovery_exit is not None:
        return recovery_exit

    read_only_exit_code = dispatch_read_only_command(args)
    if read_only_exit_code is not None:
        return read_only_exit_code

    local_interface_exit_code = dispatch_local_interface_command(args, parser)
    if local_interface_exit_code is not None:
        return local_interface_exit_code

    configuration_exit_code = dispatch_configuration_command(args, parser)
    if configuration_exit_code is not None:
        return configuration_exit_code

    approvals_exit_code = dispatch_approvals_command(args)
    if approvals_exit_code is not None:
        return approvals_exit_code

    release_exit_code = dispatch_release_command(args, parser)
    if release_exit_code is not None:
        return release_exit_code

    service_exit = dispatch_service_command(args, parser)
    if service_exit is not None:
        return service_exit
    return dispatch_run_command(args, parser)  # type: ignore
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

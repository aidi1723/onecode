"""Pure shared helpers at the root of the ``model_*`` DAG (zero sibling imports)."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from onecode.kernel.verifier import VerifierSpec

from onecode.kernel.core_state_policy import delivery_decision
from onecode.kernel.execution_state_policy import (
    classify_outcome,
    dispatch_decision,
    action_reason,
    transition_for_state,
)

_RELATIVE_PYTHON = r"((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.py)"
_ANY_RELATIVE_PYTHON = r"((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.py)"
_NAMED_PYTHON_FILE = re.compile(rf"(?<![\w./-]){_RELATIVE_PYTHON}\b")
_OUTPUT_DATA_FILE = re.compile(
    r"(?<![\w./-])([A-Za-z0-9_.-]+\.(?:csv|tsv|parquet|feather|jsonl))\b",
    re.IGNORECASE,
)
_DO_NOT_FILE = re.compile(
    rf"(?:do not|don't|never)\s+(?:modify|change|patch|edit|touch|rewrite)\s+`?{_ANY_RELATIVE_PYTHON}`?"
    rf"|((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.py)\s*(?:不要改|别改|不要动|别动|严禁修改|不可修改|无需修改|不修改|不能修改|禁止修改)"
    rf"|(?:不要改|别改|不修改|不能修改|禁止修改|不要修改|严禁修改)\s*((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.py)",
    re.IGNORECASE,
)
_ONLY_FILE = re.compile(rf"\bonly\s+{_RELATIVE_PYTHON}", re.IGNORECASE)
_NEW_TESTS = re.compile(
    r"只补测试|只写测试|仅测试|只添加测试|只新增测试|只补\s*tests|只在\s*tests"
    r"|主逻辑先别动|先别动主逻辑|补一组回归测试"
    r"|tests only|only write tests|only add tests|modify tests only|test task",
    re.IGNORECASE,
)
_REPAIR_SKIP = frozenset(
    {
        ".git",
        ".github",
        ".onecode",
        "tests",
        "venv",
        ".venv",
        "__pycache__",
        "node_modules",
        "docs",
        "dist",
        "build",
    }
)


def _accepted_relative_python(path: str) -> str | None:
    relative = path.replace("\\", "/")
    parts = relative.split("/")
    if any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
        return None
    return relative


def named_python_files(task: str) -> list[str]:
    found: list[str] = []
    for match in _NAMED_PYTHON_FILE.findall(task):
        cleaned = _accepted_relative_python(match)
        if cleaned is not None and cleaned not in found:
            found.append(cleaned)
    return found


def asks_for_new_tests(task: str) -> bool:
    """True when the task asks for new tests and the implementation should stay put."""
    return _NEW_TESTS.search(task) is not None


def protected_python_files(task: str) -> list[str]:
    found: list[str] = []
    for match in _DO_NOT_FILE.findall(task):
        items = [match] if isinstance(match, str) else [m for m in match if m]
        for item in items:
            cleaned = _accepted_relative_python(item)
            if cleaned is not None and cleaned not in found:
                found.append(cleaned)
    only = [cleaned for match in _ONLY_FILE.findall(task) if (cleaned := _accepted_relative_python(match))]
    if only:
        allowed = set(only)
        for path in named_python_files(task):
            if path not in allowed and path not in found:
                found.append(path)
    return found


def required_python_files(task: str) -> list[str]:
    protected = set(protected_python_files(task))
    return [path for path in named_python_files(task) if path not in protected]


def _same_step_retry(failure: dict[str, Any] | None) -> bool:
    if not isinstance(failure, dict) or failure.get("failure_kind") != "invalid_model_plan":
        return False
    detail = str(failure.get("detail") or "")
    return (
        "model response was not valid JSON" in detail
        or "no_action cannot be combined with actions" in detail
        or "task must be a non-empty string" in detail
    )


def _repair_source_block(failed_result: dict[str, Any]) -> str:
    files = failed_result.get("workspace_files")
    if not isinstance(files, dict):
        return ""
    blocks: list[str] = []
    for path in sorted(files):
        if not isinstance(path, str) or not path.endswith(".py") or path.startswith("tests/"):
            continue
        content = files.get(path)
        if not isinstance(content, str) or content == "":
            continue
        blocks.append(f"## {path}\n{content}")
    if not blocks:
        return ""
    return "Current source:\n" + "\n".join(blocks) + "\n"


def _is_test_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    return normalized == "tests" or normalized.startswith("tests/")


def _detail_mentions_tests(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    path = payload.get("path")
    return isinstance(path, str) and _is_test_path(path)


def ledger_fields_for_state(code: int) -> dict[str, Any]:
    """Build compatible outcome fields from the neutral execution-state policy."""
    transition = transition_for_state(code)
    reason = action_reason(transition.reason_id)
    return {
        "status_code": code,
        "outcome_status_code": code,
        "global_status_code": code,
        "transition_action": transition.action,
        "transition_reason": reason,
        "global_transition_action": transition.action,
        "global_transition_reason": reason,
        "dispatch_decision": dispatch_decision(transition.action),
    }


def _execution_rule_fields(
    trace: Any,
    *,
    status: str,
    requested_count: int,
    completed_count: int,
    skipped_count: int,
    failed_count: int,
) -> dict[str, Any]:
    outcome_code = classify_outcome(status, trace.reason)
    transition = transition_for_state(outcome_code)
    transition_reason = action_reason(transition.reason_id)
    fields: dict[str, Any] = {
        "global_status_code": trace.global_status_code,
        "outcome_status_code": outcome_code,
        "transition_status_code": transition.target_state,
        "global_transition_action": trace.global_transition.action if trace.global_transition is not None else None,
        "global_transition_reason": trace.global_transition.reason if trace.global_transition is not None else None,
        "global_entropy": trace.global_entropy,
        "global_entropy_decision": trace.global_entropy_decision,
        "global_entropy_reason": trace.global_entropy_reason,
        "status_code": transition.source_state,
        "next_status_code": transition.target_state,
        "transition_action": transition.action,
        "transition_reason": transition_reason,
        "dispatch_decision": dispatch_decision(transition.action),
    }
    return fields | delivery_decision(
        status, requested_count, completed_count, skipped_count, failed_count
    )


def _with_sandbox_tests(
    result: dict[str, Any], workspace: Path, sandbox_config: Any | None,
    *, verifier_specs: tuple[VerifierSpec, ...] | None = None,
) -> dict[str, Any]:
    if result.get("status") != "completed":
        return result
    from onecode.kernel.preset_tests import preset_test_hashes
    from onecode.kernel.run_inspection import apply_verifier_evidence
    from onecode.kernel.verifier import VerifierSpec, run_verifier

    if verifier_specs is not None:
        from onecode.kernel.verifier_receipts import issue_verifier_receipt, verifier_receipt_is_current
        from onecode.kernel.verifier_inputs import snapshot_verifier_inputs

        if verifier_receipt_is_current(result, workspace, verifier_specs, sandbox_config):
            return result
        try:
            revision = snapshot_verifier_inputs(workspace)
        except (OSError, ValueError):
            revision = None
        # Each candidate replaces earlier verdicts: an old failed attempt must
        # not remain a required gate after the implementation has been repaired.
        selected_results, integrity_error = _run_explicit_verifiers(workspace, verifier_specs, sandbox_config)
        current = {**result, "verifier_results": []}
        if integrity_error:
            current["verifier_integrity_error"] = integrity_error
        if selected_results and all(item.status == "passed" for item in selected_results):
            current["preset_test_hashes"] = preset_test_hashes(workspace)
        checked = apply_verifier_evidence(current, workspace, selected_results, required=True)
        if revision is not None and not integrity_error:
            receipt = issue_verifier_receipt(workspace, verifier_specs, sandbox_config, checked.get("verifier_results", []), revision)
            if receipt is not None:
                checked["verifier_receipt"] = receipt
        return checked

    if sandbox_config is None:
        return result

    from onecode.kernel.native_verifiers import (
        detect_default_workspace_verifier,
        should_fallback_to_python_unittest,
    )

    timeout_ms = max(1000, int(sandbox_config.timeout_seconds * 1000))
    spec = detect_default_workspace_verifier(workspace, timeout_ms=timeout_ms)
    if spec is None:
        if not should_fallback_to_python_unittest(workspace):
            return result
        spec = VerifierSpec(
            id="python-unittest",
            command=["python3", "-m", "unittest", "discover", "-s", "tests"],
            cwd=".",
            timeout_ms=timeout_ms,
        )

    verdict = run_verifier(workspace, spec, sandbox_config=sandbox_config)
    verified = {**result, "preset_test_hashes": preset_test_hashes(workspace)} if verdict.status == "passed" else result
    return apply_verifier_evidence(verified, workspace, [verdict])


def _run_explicit_verifiers(
    workspace: Path, specs: tuple[VerifierSpec, ...], sandbox_config: Any | None,
    *, runner: Callable[..., Any] | None = None,
) -> tuple[list, str | None]:
    """A passing process certifies only the unchanged inputs it actually tested."""
    from dataclasses import replace
    from onecode.kernel.verifier import VerifierResult, run_verifier
    from onecode.kernel.verifier_inputs import snapshot_verifier_inputs

    results = []
    execute = runner or run_verifier
    integrity_error = None
    initial: dict[str, str] | None = None
    for spec in specs:
        try:
            before = snapshot_verifier_inputs(workspace)
        except (OSError, ValueError) as exc:
            results.append(VerifierResult(spec.id, "failed", "read_error", "exception", None, 0, "",
                                          f"Verifier inputs could not be certified: {exc}", cwd=spec.cwd, command=list(spec.command)))
            # Before the first dispatch there are no verifier effects to lose.
            # Later scan failures leave already executed effects uncertain.
            integrity_error = "read_error" if initial is not None else None
            break
        if initial is None:
            initial = before
        elif before != initial:
            results.append(VerifierResult(spec.id, "failed", "asset_hash_mismatch", "command_failed", None, 0, "",
                                          "Workspace inputs changed between declared verifiers.", cwd=spec.cwd, command=list(spec.command)))
            integrity_error = "asset_hash_mismatch"
            break
        try:
            checked = execute(workspace, spec, sandbox_config=sandbox_config)
        except (OSError, ValueError, RuntimeError) as exc:
            checked = VerifierResult(spec.id, "failed", "read_error", "exception", None, 0, "",
                                     f"Verifier execution evidence unavailable: {exc}", cwd=spec.cwd, command=list(spec.command))
            integrity_error = "read_error"
        try:
            after = snapshot_verifier_inputs(workspace)
        except (OSError, ValueError) as exc:
            checked = replace(checked, status="failed", reason="read_error", failure_kind="exception",
                              stderr_tail=f"Verifier inputs could not be certified: {exc}", stderr_sha256="")
            results.append(checked)
            integrity_error = "read_error"
            break
        if initial != after:
            checked = replace(checked, status="failed", reason="asset_hash_mismatch", failure_kind="command_failed",
                              stderr_tail="Verifier changed workspace inputs; its verdict cannot certify the candidate.",
                              stderr_sha256="")
            results.append(checked)
            integrity_error = "asset_hash_mismatch"
            break
        results.append(checked)
        if integrity_error:
            break
    return results, integrity_error

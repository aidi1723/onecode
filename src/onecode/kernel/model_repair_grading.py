"""Verifier progress scoring, host grading, reason extraction, and repair prompt/safety helpers."""
from __future__ import annotations

import json
import re
import time

from onecode.kernel.model_provider import ModelPlan
from onecode.kernel.model_repair_helpers import (
    _compute_repair_cooldown,
    _extract_failing_checks,
    _is_new_test_asset_plan,
    _micro_line_limit,
    _micro_patch_too_wide,
    _numeric_reward,
    _src_files_for_repair,
    _testing_only_task,
    is_patch_only_repair_plan,
)
from onecode.kernel.model_shared import _is_test_path
from pathlib import Path
from typing import Any


def _verifier_progress_score(checked: dict[str, Any]) -> float | None:
    """Return [0.0, 1.0] progress score from host_reward or graded verifier test counts."""
    host_rew = _numeric_reward(checked.get("host_reward"))
    if host_rew is not None:
        return host_rew
    results = checked.get("verifier_results")
    if not isinstance(results, list) or not results:
        return None
    from onecode.kernel.run_inspection import is_ungraded_verifier_result

    graded = [v for v in results if isinstance(v, dict) and not is_ungraded_verifier_result(v)]
    if not graded:
        return None
    required = [v for v in results if isinstance(v, dict) and v.get("required") is True]
    if len(required) > 1:
        if any(is_ungraded_verifier_result(v) for v in required):
            return None
        scores = []
        for verifier in required:
            score = _verifier_progress_score({"verifier_results": [verifier]})
            scores.append(score if score is not None else float(verifier.get("status") == "passed"))
        return round(sum(scores) / len(scores), 6)
    for v in graded:
        combined = f"{v.get('stdout_tail') or ''}\n{v.get('stderr_tail') or ''}"
        m_ran = re.search(r"\bRan ([1-9]\d*) tests?\b", combined)
        if m_ran:
            total = int(m_ran.group(1))
            if v.get("status") == "passed":
                return 1.0
            failed_count = 0
            m_fail = re.search(r"FAILED\s*\(([^)]+)\)", combined)
            if m_fail:
                details = m_fail.group(1)
                for kind in ("failures", "errors"):
                    km = re.search(rf"{kind}=(\d+)", details)
                    if km:
                        failed_count += int(km.group(1))
            if failed_count == 0:
                failed_count = max(1, len(_extract_failing_checks(checked)))
            return round(max(0.0, float(total - min(total, failed_count)) / float(total)), 6)
        passed = sum(int(m.group(1)) for m in re.finditer(r"\b(\d+)\s+passed\b", combined))
        failed = sum(int(m.group(1)) for m in re.finditer(r"\b(\d+)\s+failed\b", combined))
        errors = sum(int(m.group(1)) for m in re.finditer(r"\b(\d+)\s+errors?\b", combined))
        total_pytest = passed + failed + errors
        if total_pytest > 0:
            return round(float(passed) / float(total_pytest), 6)
    return None

def _build_repair_prompt_context(
    task: str,
    workspace: Path,
    current_checked: dict[str, Any],
    attempt: int,
    run_metadata: dict[str, Any],
    format_error_guidance: str | None,
    stalled_progress: bool,
    posture: str = "patch",
    is_clash: bool = False,
    is_stagnant: bool = False,
    *,
    progress_score: Any | None = None,
) -> tuple[str, str, int, int]:
    from onecode.kernel.model_guidance import format_verifier_diagnostics, repair_prompt
    failed_status = current_checked.get("status_code") or current_checked.get("task_status_code")
    failed_code = int(failed_status) if failed_status is not None else 32
    if attempt >= 2:
        failed_code = 47
    cooldown_ms = _compute_repair_cooldown(run_metadata, attempt, failed_code, "verifier_failure")
    if cooldown_ms > 0:
        time.sleep(cooldown_ms / 1000.0)
    tails: list[str] = []
    comparison = current_checked.get("verification_comparison")
    comparison_note = ""
    if isinstance(comparison, dict) and (
        comparison.get("lost_passed")
        or comparison.get("unknown_previous_passes")
        or comparison.get("comparable") is False
    ):
        parts: list[str] = ["Per-case comparison rejected candidate regression:"]
        if comparison.get("lost_passed"):
            parts.append("lost_passed=" + ", ".join(str(tid) for tid in comparison["lost_passed"][:6]))
        if comparison.get("unknown_previous_passes"):
            parts.append("not_rerun=" + ", ".join(str(tid) for tid in comparison["unknown_previous_passes"][:6]))
        if comparison.get("reasons"):
            parts.append("reasons=" + ", ".join(str(r) for r in comparison["reasons"][:4]))
        comparison_note = " ".join(parts)
    for item in (current_checked.get("verifier_results") or []):
        if not isinstance(item, dict):
            continue
        err = str(item.get("stderr_tail") or "").strip()
        out = str(item.get("stdout_tail") or "").strip()
        diag = format_verifier_diagnostics(out, err)
        if diag:
            tails.append(diag)
        else:
            if err:
                tails.append(err[-600:])
            if out:
                tails.append(out[-600:])
    preview_limit = 20000 if posture == "macro" else None
    prompt = repair_prompt(
        task,
        {**current_checked, "workspace_files": _src_files_for_repair(workspace, preview_limit=preview_limit)},
        workspace=workspace,
    )
    if _testing_only_task(task):
        prompt = prompt.replace(
            "Do not patch any path under tests/.",
            "STRICT: Do NOT touch application source code. Modify tests only.",
        )
        prompt = prompt.replace(
            "Return JSON with patches only. Do not return assets, execution_plan, or no_action. ",
            "Return one new test asset, or patches to that new test file. Do not return execution_plan or no_action. ",
        )
        from onecode.kernel.model_guidance import protected_python_files

        protected = protected_python_files(task)
        if protected:
            prompt += "\nForbidden files: " + ", ".join(protected) + "."
    else:
        prompt += "\nDo not patch any path under tests/. Change the implementation so the existing tests pass."
    if tails and all(t not in prompt for t in tails):
        prompt += "\nVerifier output:\n" + "\n".join(tails)
    if comparison_note and comparison_note not in prompt:
        prompt += "\n" + comparison_note
    if format_error_guidance:
        prompt += f"\n\nCRITICAL FIX FROM PREVIOUS TURN FORMAT ERROR:\n{format_error_guidance}\nYou must output valid JSON with a 'patches' list only."
    if is_clash:
        prompt += (
            "\n\nCRITICAL HARD GATE - CONFLICT DETECTED (ROLLBACK REQUIRED):\n"
            "Conflicting edits caused contradictory failures or cross-module regression.\n"
            "The workspace has been rolled back to the best verified checkpoint.\n"
            "Pivot execution posture and apply isolated, defensive adjustments only."
        )
    elif is_stagnant:
        prompt += (
            "\n\nCRITICAL HARD GATE - STAGNATION DETECTED:\n"
            "Verification stagnated with identical failure. Execution posture has been pivoted.\n"
            "Do NOT repeat previous logic. Expand or refocus your search to root callers."
        )
    if stalled_progress and posture == "micro":
        prompt += (
            "\n\nNOTICE - STALLED MICRO PATCH:\n"
            "The previous repair did not raise the score. "
            "Stay inside the line limit and inspect a different edge: 0, None, empty collections, case, or int versus str."
        )
    elif stalled_progress and posture != "macro":
        prompt += (
            "\n\nNOTICE - STALLED PROGRESS MUTATION DIRECTIVE:\n"
            "The previous repair attempt made NO score progress and failed the exact same checks.\n"
            "Do NOT repeat minor variations of the same logic. Pivot and rethink core assumptions:\n"
            "1. Check scalar and object types: are numbers parsed as int/float instead of strings? Are structured sub-objects preserved as dicts instead of flattened?\n"
            "2. Check duplicate handling: are duplicate records being counted twice or merged incorrectly?\n"
            "3. Check default parameter values, missing edge-case returns, and error type constants.\n"
            "4. Check if a related helper function in another workspace file needs the fix instead."
        )
    if posture == "micro":
        limit = _micro_line_limit((progress_score or _verifier_progress_score)(current_checked))
        prompt += (
            "\n\nMICRO-PATCH ONLY: the current score is at least 0.85. "
            f"Keep every search_block and replace_block within {limit} lines. "
            "Focus on edges: 0, None, empty lists, case folding, and int versus str. "
            "Leave passing behavior in place."
        )
    elif posture == "macro":
        prompt += (
            "\n\nMACRO-REPLAN: the current score is below 0.40. "
            "Replace the whole implementation in one patch. "
            "search_block must be the complete current file and replace_block the rewritten file. "
            "Keep the public function names. Do not edit tests or protected files."
        )
    if _testing_only_task(task):
        prompt += (
            "\n\nCRITICAL: Do not modify implementation files. "
            "Every new assertion must pass against the current implementation. "
            "If the new test fails on unchanged code, fix the test.\n"
            "If the new test file does not exist, return one JSON asset under tests/. "
            'Format: {"task":"modify tests only","assets":[{"path":"tests/<new_test>.py","content":"<complete unittest file>"}]}. '
            "If that file already exists, return patches only for it."
        )
    else:
        prompt += (
            "\n\nCRITICAL: Return valid JSON with patches only. Do NOT include execution_plan or assets.\n"
            "If multiple modifications are needed in the same file, combine them into ONE single patch for that file to prevent patch offset conflicts.\n"
            'Format: {"task":"repair verifier failure","patches":[{"path":"<file>","search_block":"<exact lines>","replace_block":"<fixed lines>"}]}'
        )
    span_id = "model-repair-after-check" if attempt == 1 else f"model-repair-after-check-{attempt}"
    resolved_file = workspace / ".onecode" / "resolved_approvals.json"
    if resolved_file.is_file():
        try:
            resolved_data = json.loads(resolved_file.read_text(encoding="utf-8"))
            for entry in resolved_data:
                res_val = entry.get("resolution")
                if res_val:
                    prompt += f"\n\nEngineer specification resolution: {res_val}."
        except Exception:
            pass
    return prompt, span_id, cooldown_ms, failed_code

def _host_detail_from_stdout(stdout: str) -> dict:
    decoder = json.JSONDecoder()
    for index, char in enumerate(stdout):
        if char != "{":
            continue
        try:
            parsed, _ = decoder.raw_decode(stdout[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("tests"), list):
            return parsed
    return {}

def apply_sanitized_host_grade(result: dict[str, Any], reward: object, detail: dict) -> dict[str, Any]:
    """Record an external host score without placing the verifier or its expected answers in the workspace."""
    from onecode.kernel.model_guidance import sanitize_host_failure_summary

    updated = dict(result)
    if result.get("verifier_integrity_error"):
        updated.update(status="halted", reason=result["verifier_integrity_error"], delivery_status="blocked", partial=True)
        return updated
    if isinstance(reward, bool) or not isinstance(reward, (int, float)):
        return updated
    score = float(reward)
    updated["host_reward"] = score
    required = [item for item in result.get("verifier_results", [])
                if isinstance(item, dict) and item.get("required") is True]
    if score >= 1.0 - 1e-9:
        if not required or all(item.get("status") == "passed" for item in required):
            updated["status"] = "completed"
            updated["reason"] = None
        return updated
    summary = sanitize_host_failure_summary(detail if isinstance(detail, dict) else {})
    updated["status"] = "halted"
    updated["reason"] = "verifier_failed"
    updated["verifier_results"] = [*required,
        {
            "id": "host-verifier",
            "status": "failed",
            "reason": "verifier_failed",
            "stdout_tail": summary,
            "stderr_tail": "",
        }
    ]
    return updated

def _apply_external_host_grade(
    result: dict[str, Any],
    workspace: Path,
    run_metadata: dict[str, Any],
    *,
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    raw = str(run_metadata.get("host_verifier_path") or "").strip()
    if not raw:
        return result
    path = Path(raw).expanduser()
    try:
        resolved = path.resolve()
        root = workspace.resolve()
    except OSError:
        return result
    if not resolved.is_file() or resolved.is_relative_to(root):
        return result
    effective_sandbox = sandbox_config if sandbox_config is not None else run_metadata.get("sandbox_config")
    from onecode.kernel.verifier import run_host_verifier

    checked, reward = run_host_verifier(workspace, resolved, sandbox_config=effective_sandbox)
    detail = _host_detail_from_stdout(checked.stdout_tail)
    graded = apply_sanitized_host_grade(result, reward, detail)
    if checked.container_id:
        graded["container_id"] = checked.container_id
        graded["container_image"] = checked.container_image
        graded["container_arch"] = checked.container_arch
    return graded

def _contract_has_reason_enum(workspace: Path) -> bool:
    """Check if visible contract documents explicitly enumerate allowed reason slugs."""
    from onecode.kernel.model_guidance import _iter_contract_docs

    docs = _iter_contract_docs(workspace)
    if not docs:
        return False
    combined = "\n\n".join(doc.read_text(encoding="utf-8", errors="ignore") for doc in docs if doc.is_file())
    if not combined:
        return False
    lowered = combined.lower()
    if "reason" not in lowered and "decision" not in lowered:
        return True

    if re.search(r"(?i)(?:allowed|valid|possible|return|reject)?\s*reasons?[:\s]+(?:\n\s*[-*+]\s+[`'\"]?[a-z0-9_-]+[`'\"]?)+", combined):
        return True
    if re.search(r"(?i)\|\s*(?:reason|reason_code|code)\s*\|[^\n]+\|\n\|[-:\s|]+\|\n(?:\|\s*[`'\"]?[a-z0-9_-]+[`'\"]?\s*\|[^\n]+\|\n?)+", combined):
        return True
    if re.search(r"(?i)class\s+\w*Reason\w*\s*\(\s*(?:str,\s*)?Enum\s*\):", combined):
        return True
    if re.search(r"(?i)Literal\[(?:\s*['\"][a-z0-9_-]+['\"]\s*,?)+\]", combined):
        return True
    if re.search(r"(?i)reasons?\s+(?:are|can be|must be|include|one of)[:\s]+(?:\s*[`'\"][a-z0-9_-]+[`'\"]\s*,?)+", combined):
        return True

    return False

def _extract_emitted_reasons(workspace: Path, tested: dict[str, Any] | None = None) -> list[str]:
    """Extract model-emitted reason strings from decisions.json, python files, or verifier output."""
    emitted: list[str] = []
    decisions_candidates = [workspace / "decisions.json"]
    for p in sorted(workspace.glob("**/decisions.json")):
        if p not in decisions_candidates:
            decisions_candidates.append(p)
    for path in decisions_candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                items = data if isinstance(data, list) else data.get("decisions") or data.get("results") or [data]
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict):
                            r = it.get("reason")
                            if isinstance(r, str) and r and r not in emitted:
                                emitted.append(r)
            except Exception:
                pass

    skip_dirs = {".git", ".onecode", "__pycache__", ".venv", "tests"}
    for py_file in sorted(workspace.rglob("*.py")):
        if any(part in skip_dirs for part in py_file.relative_to(workspace).parts):
            continue
        try:
            content = py_file.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r'["\']reason["\']\s*:\s*["\']([a-z0-9_]+)["\']', content):
                val = m.group(1).strip()
                if val and val not in {"none", "unknown", "error", "reason", "null"} and val not in emitted:
                    emitted.append(val)
            for m in re.finditer(r'\breason\s*=\s*["\']([a-z0-9_]+)["\']', content):
                val = m.group(1).strip()
                if val and val not in {"none", "unknown", "error", "reason", "null"} and val not in emitted:
                    emitted.append(val)
        except Exception:
            pass

    if tested:
        for res in tested.get("verifier_results") or []:
            if isinstance(res, dict):
                text = str(res.get("stdout_tail") or "") + "\n" + str(res.get("stderr_tail") or "")
                for m in re.finditer(r"AssertionError:\s*['\"]([a-z0-9_]+)['\"]\s*!=", text):
                    val = m.group(1).strip()
                    if val and val not in emitted:
                        emitted.append(val)
    return emitted

def _select_target_slugs_to_replace(
    emitted_reasons: list[str],
    selected_slug: str,
    failing_checks: list[str] | None = None,
    explicit_target: str | None = None,
) -> list[str]:
    """Select the specific candidate reason slug(s) to replace rather than replacing all."""
    if explicit_target and explicit_target in emitted_reasons:
        return [explicit_target]
    if explicit_target:
        return [explicit_target]
    if not emitted_reasons:
        return []
    if len(emitted_reasons) == 1:
        return list(emitted_reasons)

    def _tokens(s: str) -> set[str]:
        return {w.lower() for w in re.findall(r"[a-zA-Z0-9]+", s)}

    slug_tokens = _tokens(selected_slug)
    check_tokens: set[str] = set()
    for c in (failing_checks or []):
        check_tokens.update(_tokens(c))

    scored: list[tuple[int, str]] = []
    for cand in emitted_reasons:
        cand_tokens = _tokens(cand)
        score = len(cand_tokens & slug_tokens) * 3 + len(cand_tokens & check_tokens) * 2
        scored.append((score, cand))

    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_cand = scored[0]
    if best_score > 0:
        return [best_cand]
    return list(emitted_reasons)

def _validate_repair_plan_safety(
    repair_plan: ModelPlan,
    task: str,
    *,
    micro_patch: bool = False,
    micro_line_limit: int = 40,
    is_patch_only: Any | None = None,
) -> tuple[str | None, str | None]:
    from onecode.kernel.model_guidance import asks_for_new_tests, protected_python_files, required_python_files
    is_testing_task = asks_for_new_tests(task) or any(_is_test_path(p) for p in required_python_files(task))
    if is_testing_task and _is_new_test_asset_plan(repair_plan):
        return None, None
    if not (is_patch_only or is_patch_only_repair_plan)(repair_plan):
        return (
            "repair_plan_must_use_patches_only",
            "repair_plan_must_use_patches_only: return valid JSON containing 'patches' only (do NOT return assets or execution_plan).",
        )
    if micro_patch and _micro_patch_too_wide(repair_plan, micro_line_limit):
        return (
            "repair_plan_exceeds_micro_patch",
            f"repair_plan_exceeds_micro_patch: the score is already high. Keep every patch within {micro_line_limit} lines.",
        )
    if not is_testing_task and any(_is_test_path(p.path) for p in repair_plan.patches):
        return (
            "repair_plan_cannot_modify_tests",
            "repair_plan_cannot_modify_tests: modifying paths under tests/ is forbidden. Patch implementation files only.",
        )
    protected_files = set(protected_python_files(task))
    if any(
        (p.path in protected_files or Path(p.path).name in protected_files)
        for p in repair_plan.patches
    ):
        return (
            "repair_plan_cannot_modify_protected_files",
            f"repair_plan_cannot_modify_protected_files: modifying protected files ({', '.join(protected_files)}) is forbidden.",
        )
    return None, None

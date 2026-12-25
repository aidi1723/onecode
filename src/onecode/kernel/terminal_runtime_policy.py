"""Scheduling and sampling decisions from observed edits and verification receipts."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from onecode.kernel.terminal_observations import (
    GUARD_AND_ENV_DENIAL_REASONS,
    _MUTATION_ACTIONS,
    _extract_step_fields,
    effective_history_fields,
    effective_mutation_paths,
    is_governance_enabled,
    is_immediate_post_mutation_verify,
    is_inspection_command,
    is_unavailable_pytest_observation,
    iter_workspace_impl_files,
    observed_mutation_paths,
)


def _error_tail_signature(stderr: str, stdout: str) -> str:
    combined = f"{stdout}\n{stderr}".strip()
    summaries = [line.strip() for line in combined.splitlines()
                 if re.search(r"\b\d+\s+(?:failed|passed|errors?)\b|^FAILED\s*\(|^Ran \d+ tests?", line)]
    return "\n".join(summaries)[-500:] if summaries else combined[-240:].strip()


def _extract_failed_test_count(stderr: str, stdout: str) -> int:
    combined = f"{stderr}\n{stdout}"
    failed = re.search(r"\b(\d+)\s+failed\b", combined, re.IGNORECASE)
    if failed:
        return int(failed.group(1))
    summary = re.search(r"FAILED\s*\(([^)]*)\)", combined)
    if summary:
        counts = [int(value) for value in re.findall(r"(?:failures|errors)=(\d+)", summary.group(1))]
        if counts:
            return sum(counts)
    if "AssertionError" in combined or "Traceback (most recent call last):" in combined:
        return max(1, combined.count("AssertionError"))
    return 0


def _test_run_size(fields: dict[str, Any]) -> int | None:
    text = f"{fields.get('stderr', '')}\n{fields.get('stdout', '')}"
    totals = re.findall(r"(?:Ran|collected)\s+(\d+)\s+(?:tests?|items?)\b", text, re.IGNORECASE)
    if totals:
        return int(totals[-1])
    for line in reversed(text.splitlines()):
        counts = re.findall(r"\b(\d+)\s+(passed|failed|skipped|xfailed|xpassed|errors?)\b", line)
        if any(label == "passed" for _, label in counts):
            return sum(int(count) for count, _ in counts)
    return None


def _comparable_verification_runs(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    previous_command = tuple(previous.get("command") or ())
    if not previous_command or previous_command != tuple(current.get("command") or ()):
        return False
    for run in (previous, current):
        if (is_unavailable_pytest_observation(run)
                or run.get("reason") in GUARD_AND_ENV_DENIAL_REASONS
                or run.get("status") in {"blocked", "halted"}
                or run.get("exit_code") is None
                or is_inspection_command(run.get("command"))):
            return False
    prev_size, curr_size = _test_run_size(previous), _test_run_size(current)
    return prev_size is None or curr_size is None or prev_size == curr_size


def _are_disjoint_surgical_patches(step_a: Any, step_b: Any) -> bool:
    def field(step: Any, key: str) -> str:
        action = step.get("action") if isinstance(step, dict) else getattr(step, "action", None)
        value = action.get(key) if isinstance(action, dict) else getattr(action, key, None)
        return str(value or "").strip()

    if any(field(step, "action_type").lower() != "patch" for step in (step_a, step_b)):
        return False
    first = field(step_a, "search_block")
    second = field(step_b, "search_block")
    replacement = field(step_a, "replace_block")
    return not (first in second or second in first or (replacement and (second in replacement or replacement in second)))


def stalled_edit(history: list[dict[str, Any]]) -> tuple[str, int] | None:
    commands = [idx for idx, item in enumerate(history)
                if item["action_type"] == "command" and not is_inspection_command(item["command"])]
    if len(commands) < 2 or commands[-1] < len(history) - 2:
        return None
    before, after = commands[-2:]
    previous, current = history[before], history[after]
    if not _comparable_verification_runs(previous, current):
        return None
    if not current["exit_code"] or current["exit_code"] != previous["exit_code"]:
        return None
    signature = _error_tail_signature(previous["stderr"], previous["stdout"])
    if not signature or signature != _error_tail_signature(current["stderr"], current["stdout"]):
        return None
    edits = [path for item in history[before + 1:after] for path in effective_mutation_paths(item)]
    return (edits[-1], current["exit_code"]) if edits else None


def edit_progress(steps: list[Any], *, sandbox_denied: bool = False) -> str:
    if len(steps) < 2:
        return "neutral"
    history = effective_history_fields(steps)[-6:]
    if len(history) < 2:
        return "neutral"
    denied = sandbox_denied or any(item.get("reason") == "sandbox_required"
                                   or str(item.get("stderr") or "").strip().startswith("sandbox_required")
                                   for item in history)
    previous, current = history[-2:]
    edits = set(effective_mutation_paths(previous))
    if edits.intersection(effective_mutation_paths(current)) and not (
            denied and _are_disjoint_surgical_patches(steps[-2], steps[-1])):
        return "repeated_edit"
    if (len(history) >= 3 and edits.intersection(effective_mutation_paths(history[-3]))
            and current["action_type"] == "command"
            and (current["status"] != "ok" or current["exit_code"] not in (None, 0))):
        return "repeated_edit"
    if stalled_edit(history):
        return "stalled"
    if edits and current["action_type"] == "command" and current["status"] == "ok" and current["exit_code"] == 0:
        return "verified"
    return "neutral"


def verification_regressed(steps: list[Any]) -> bool:
    history = effective_history_fields(steps)
    runs = [idx for idx, item in enumerate(history)
            if item["action_type"] == "command" and not effective_mutation_paths(item)
            and not is_inspection_command(item["command"]) and item["reason"] not in GUARD_AND_ENV_DENIAL_REASONS
            and item["status"] not in {"blocked", "halted"} and item["exit_code"] is not None]
    if len(runs) < 2:
        return False
    before, after = runs[-2:]
    previous, current = history[before], history[after]
    if not previous["exit_code"] or not current["exit_code"] or not _comparable_verification_runs(previous, current):
        return False
    if not any(effective_mutation_paths(item) for item in history[before + 1:after]):
        return False
    return (_extract_failed_test_count(current["stderr"], current["stdout"])
            > _extract_failed_test_count(previous["stderr"], previous["stdout"]) > 0)


def next_posture(steps: list[Any], progress: str, current: str) -> str:
    if progress == "stalled":
        return "macro" if current == "patch" else "patch"
    if verification_regressed(steps):
        return "micro"
    return "patch" if progress == "repeated_edit" else current


def workspace_budget_coordinates(workspace: Path, tier: int) -> tuple[int, int, int]:
    files = iter_workspace_impl_files(workspace, limit=400)
    root = workspace.resolve()
    depth = 0
    for path in files:
        try:
            depth = max(depth, len(path.resolve().relative_to(root).parts))
        except (OSError, ValueError):
            continue
    offset = 1 + min(12, max(1, len(files)))
    return (offset - min(11, depth)) % 12, (max(0, tier - 2) * 2) % 12, (offset + min(11, depth)) % 12


def command_intent(command: str) -> str:
    text = command.lower().strip()
    test_markers = ("pytest", "py.test", "unittest", "tox", "nox", "jest", "vitest", "rspec", "phpunit",
                    "go test", "cargo test", "npm test", "yarn test", "node --test")
    review_markers = ("git diff", "git status", "git log", "git show", "git blame", "git stash list", "diff ", "delta ")
    if any(marker in text for marker in test_markers):
        return "verification"
    if any(marker in text for marker in review_markers):
        return "review"
    return "generic"


def phase_factor(steps: list[Any], turn: int, limit: int, sandbox_denied: bool) -> float:
    fields = _extract_step_fields(steps[-1])
    action = fields["action_type"]
    if observed_mutation_paths(fields) or action in {"git_commit", "finish", "complete"}:
        intent = 3
    elif action in _MUTATION_ACTIONS:
        return 1.0
    elif action in {"git_status", "git_diff", "diff", "inspect"} or is_immediate_post_mutation_verify(
            steps[:-1], action, fields["path"]):
        intent = 1
    elif action in {"read_file", "read_text", "view_file", "list_files", "list_dir", "search_text", "glob_files",
                    "outline", "locate_symbol", "find_symbol", "find_file", "find_definition"}:
        intent = 0
    elif action in {"command", "run_command", "run_test"}:
        intent = 1 if command_intent(" ".join(fields["command"])) == "review" else 4
    else:
        intent = 2
    ratio = max(1, turn) / max(1, limit)
    phase = sum(ratio > threshold for threshold in (0.25, 0.42, 0.62, 0.85))
    if sandbox_denied and phase == 4:
        phase = 2
    return (1.4, 1.2, 0.5, 0.7, 0.9)[(intent - phase) % 5]


TEMPERATURE_MULTIPLIERS = {1.0: 1.0, 1.4: 0.70, 1.2: 0.85, 0.9: 1.10, 0.7: 1.40, 0.5: 1.80}


def sampling_policy(energy: float, momentum: float, turn: int, attempts: int,
                    stagnant: bool, factor: float) -> dict[str, Any]:
    enabled = is_governance_enabled()
    if not enabled:
        stagnant, factor = False, 1.0
    damping = round(max(0.40, 0.75 - 0.15 * max(0, attempts - 1)), 4) if stagnant else 1.0
    temperature = 0.20
    regime = "nominal" if enabled else "disabled_baseline"
    if enabled and (abs(momentum) > 0.35 or energy < 0.25):
        cooling = [0.15]
        if energy < 0.25:
            cooling.append(0.05 + 0.40 * max(0.0, energy))
        if abs(momentum) > 0.35:
            cooling.append(0.15 - 0.10 * min(1.0, abs(momentum) - 0.35))
        temperature = round(max(0.05, min(cooling)), 4)
        regime = "annealing_cooling"
    elif stagnant:
        temperature = round(temperature + 0.25 * damping, 4)
        regime = "stagnation_exploration"
    multiplier = TEMPERATURE_MULTIPLIERS[min(TEMPERATURE_MULTIPLIERS, key=lambda key: abs(key - factor))]
    return {
        "recommended_temperature": round(max(0.05, min(1.0, temperature * multiplier)), 4),
        "base_temperature": temperature,
        "phase_factor": round(factor, 4),
        "temperature_multiplier": multiplier,
        "stagnation_active": stagnant,
        "damping_factor": damping,
        "regime": regime,
        "turn_index": turn,
    }

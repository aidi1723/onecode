"""Side-effect-free progress signals for terminal prompts and optional diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from onecode.kernel.terminal_observations import (
    GUARD_AND_ENV_DENIAL_REASONS,
    _MUTATION_ACTIONS,
    effective_history_fields,
    observed_mutation_paths,
)


INSPECTION_ACTIONS = frozenset({"command", "read_file", "locate_symbol", "view_file", "list_dir"})
_READ_ACTIONS = frozenset({"read_file", "view_file"})


@dataclass(frozen=True)
class ProgressSignals:
    identical_commands: int = 0
    repeated_reads: bool = False
    consecutive_mutations: int = 0
    verification_needed: bool = False
    execution_unavailable: bool = False


def execution_unavailable(history: list[dict[str, Any]], sandbox_denied: bool = False) -> bool:
    return sandbox_denied or any(
        step.get("reason") == "sandbox_required" or str(step.get("stderr") or "").strip().startswith("sandbox_required")
        for step in history
    )


def repeated_reads(history: list[dict[str, Any]], action: str, path: str) -> bool:
    if action not in _READ_ACTIONS or not path:
        return False
    paths: list[str] = []
    count = 0
    for step in reversed(history):
        if step["action_type"] not in INSPECTION_ACTIONS:
            break
        count += 1
        if step["action_type"] in _READ_ACTIONS and step["path"]:
            paths.append(step["path"])
    distinct = set(paths)
    return count >= 3 and len(distinct) >= 2 and path in distinct and len(paths) + 1 - len(distinct) >= 2


def _command_repetitions(history: list[dict[str, Any]], command: str) -> int:
    count = 0
    for step in reversed(history):
        if observed_mutation_paths(step):
            break
        if (step["action_type"] == "command" and " ".join(step["command"]) == command
                and step["reason"] not in GUARD_AND_ENV_DENIAL_REASONS and step["status"] not in {"blocked", "halted"}):
            count += 1
    return count


def progress_signals(
    history_steps: list[Any],
    current_action_type: str,
    *,
    current_step: Any | None = None,
    current_command: tuple[str, ...] | list[str] | str | None = None,
    current_path: str = "",
    sandbox_denied: bool = False,
) -> ProgressSignals:
    """Apply rollbacks across the complete history before selecting the six-step window."""
    if not history_steps:
        return ProgressSignals()
    if current_step is not None:
        normalized = effective_history_fields([*history_steps, current_step])
        current_mutation = bool(observed_mutation_paths(normalized[-1]))
        history = normalized[:-1][-6:]
    else:
        current_mutation = current_action_type in {"patch", "write_file", "scratchpad", "scratch_eval"}
        history = effective_history_fields(history_steps)[-6:]
    command = (" ".join(current_command.split()) if isinstance(current_command, str)
               else " ".join(str(part) for part in (current_command or ())))
    duplicates = 0
    if current_action_type == "command" and command and not current_mutation:
        duplicates = _command_repetitions(history, command)
    changed = int(current_mutation)
    previous_path = None
    if current_mutation:
        for step in reversed(history):
            if observed_mutation_paths(step):
                changed += 1
                if previous_path is None:
                    previous_path = step["path"]
            elif step["action_type"] not in _MUTATION_ACTIONS:
                break
    unavailable = execution_unavailable(history, sandbox_denied)
    verify = changed >= 2
    if verify and unavailable and current_path and previous_path != current_path:
        verify = not any(step["action_type"] in _READ_ACTIONS and step["path"] == current_path for step in history)
    return ProgressSignals(duplicates, repeated_reads(history, current_action_type, current_path), changed, verify, unavailable)

"""Bounded multi-turn tool cycle controlled by the deterministic state policy."""

from __future__ import annotations

import os
import hashlib
import json
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from onecode.kernel.agent_memory import compact_agent_history, remember_turn
from onecode.kernel.cycle_approvals import consume_pending_approval, find_pending_approval, persist_pending_approval
from onecode.kernel.execution_tools import tool_requires_approval
from onecode.kernel.outcome_policy import agent_cycle_decision, agent_cycle_decision_for_tool
from onecode.kernel.path_guard import PathGuard


READ_ONLY_TOOLS = frozenset({"read_text", "list_files", "search_text", "git_status", "git_diff", "glob_files", "outline"})
ALL_TOOLS = READ_ONLY_TOOLS | frozenset({"write_text", "patch_text", "run_command", "git_commit"})
OUTPUT_LIMIT = 1_500
UNREACHABLE_NOTICE = "依赖或文件不存在，任务不可达"
Proposal = dict[str, Any]
Propose = Callable[[list[dict[str, Any]], frozenset[str]], list[Proposal]]
Execute = Callable[[str, dict[str, Any]], dict[str, Any]]
Approve = Callable[[str, dict[str, Any]], bool]


def _resolve_default_turns(workspace: Path | None, max_turns: int | None) -> int:
    if max_turns is None:
        if workspace is not None:
            try:
                from onecode.kernel.model_loop import resolve_task_envelope
                envelope = resolve_task_envelope(workspace)
                return int(envelope.get("turn_budget", 8))
            except (OSError, TypeError, ValueError, KeyError):
                return 8
        return 8
    if os.environ.get("ONECODE_WORKLOAD_BUDGET") == "1" and workspace is not None:
        try:
            from onecode.kernel.model_loop import resolve_task_envelope
            envelope = resolve_task_envelope(workspace)
            return min(max_turns, int(envelope.get("turn_budget", max_turns)))
        except (OSError, TypeError, ValueError, KeyError):
            return max_turns
    return max_turns


def run_agent_cycle(
    *,
    propose: Propose,
    execute: Execute,
    max_turns: int | None = None,
    task: str = "",
    max_history_chars: int | None = None,
    workspace: Path | None = None,
    remember: bool = False,
    approve: Approve | None = None,
    granted_approval_ids: frozenset[str] | None = None,
    admission: dict[str, Any] | None = None,
    verifier_runner: Callable[[Path, list[str]], dict[str, Any]] | None = None,
    write_runner: Callable[[Path, str, str], dict[str, Any]] | None = None,
    write_content: str | None = None,
    max_read_misses: int = 2,
    output_limit: int = OUTPUT_LIMIT,
) -> dict[str, Any]:
    effective_max_turns = _resolve_default_turns(workspace, max_turns)
    if isinstance(effective_max_turns, bool) or not isinstance(effective_max_turns, int) or effective_max_turns <= 0:
        raise ValueError("max_turns must be a positive integer")
    if isinstance(max_read_misses, bool) or not isinstance(max_read_misses, int) or max_read_misses <= 0:
        raise ValueError("max_read_misses must be a positive integer")
    if isinstance(output_limit, bool) or not isinstance(output_limit, int) or output_limit < 256:
        raise ValueError("output_limit must be an integer >= 256")
    if admission is not None:
        return _halt("admission_adapter_unavailable", [])
    if workspace is not None:
        PathGuard.discard_interrupted_writes(workspace)
    history: list[dict[str, Any]] = []
    allowed = ALL_TOOLS
    repeat = {
        "signature": None,
        "warned": False,
        "outcome": None,
        "miss_streak": 0,
        "read_miss_streak": 0,
        "max_read_misses": max_read_misses,
        "output_limit": output_limit,
        "progress_output": None,
        "retryable": False,
        "retry_streak": 0,
    }
    granted = granted_approval_ids or frozenset()
    for _turn in range(effective_max_turns):
        visible = _visible_history(task, history, max_history_chars)
        proposal = list(propose(visible, allowed) or [])
        if not proposal:
            if _stop_is_success(history):
                result = {
                    "status": "completed",
                    "reason": None,
                    "turn_count": len(history) + 1,
                    "turns": history,
                    "turn_budget": effective_max_turns,
                }
                _maybe_remember(workspace, remember, {"role": "task", "text": task}, "model_continue", result)
                return result
            return _halt("no_progress", history)
        observation = _run_proposal(proposal[:2], allowed, execute, repeat, approve, workspace, granted)
        history.append(observation)
        decision = agent_cycle_decision_for_tool(
            observation["status"],
            observation["reason"],
            retryable=observation.get("retryable") is True,
        )
        observation["cycle"] = decision
        if decision["cycle"] == "stop":
            return _halt(observation["reason"], history)
        if decision["cycle"] == "verify":
            return _halt(observation["reason"] or "action_exception", history)
        if decision["cycle"] == "read_only_continue":
            allowed = READ_ONLY_TOOLS
        else:
            allowed = ALL_TOOLS
    decision = agent_cycle_decision("halted", "resource_budget_exceeded")
    return {
        "status": "halted",
        "reason": "resource_budget_exceeded",
        "turn_count": len(history),
        "turns": history,
        "turn_budget": effective_max_turns,
        "cycle": decision,
    }


def _visible_history(task: str, history: list[dict[str, Any]], max_history_chars: int | None) -> list[dict[str, Any]]:
    if max_history_chars is None:
        return history
    return compact_agent_history(task, history, max_history_chars)


def _maybe_remember(
    workspace: Path | None,
    remember: bool,
    record: dict[str, Any],
    cycle: str,
    result: dict[str, Any],
) -> None:
    if workspace is None or not remember:
        return
    if remember_turn(workspace, record, confirmed=True, cycle=cycle):
        result["memory_path"] = str(workspace.resolve() / ".onecode" / "memory.jsonl")


def _run_proposal(
    proposal: list[Proposal],
    allowed: frozenset[str],
    execute: Execute,
    repeat: dict[str, Any],
    approve: Approve | None,
    workspace: Path | None,
    granted: frozenset[str],
) -> dict[str, Any]:
    calls = []  # type: ignore
    for call in proposal:
        tool_name = call.get("tool_name")
        params = call.get("params") if isinstance(call.get("params"), dict) else {}
        if not isinstance(tool_name, str) or not _tool_allowed(tool_name, allowed):
            return {
                "status": "halted",
                "reason": "permission_denied",
                "tool_name": tool_name if isinstance(tool_name, str) else "",
                "output": "",
                "calls": calls,
            }
        if repeat["miss_streak"] >= 2 or repeat["read_miss_streak"] >= repeat.get("max_read_misses", 2):
            return _no_progress(tool_name, calls)
        gate = _approval_gate(tool_name, params, approve, calls, workspace, granted)  # type: ignore
        if gate is not None:
            return gate
        signature = _call_signature(tool_name, params)  # type: ignore
        if signature == repeat["signature"] and not repeat["retryable"]:
            return _repeated_observation(repeat, calls)
        before = _workspace_fingerprint(workspace) if workspace is not None else None
        outcome = execute(tool_name, params)  # type: ignore
        output = _tool_output(outcome, limit=int(repeat.get("output_limit", OUTPUT_LIMIT)))
        record = {
            "tool_name": tool_name,
            "executed": True,
            "status": outcome.get("status", "completed"),
            "reason": outcome.get("reason"),
            "output": output,
        }
        if "returncode" in outcome:
            record["returncode"] = outcome["returncode"]
        calls.append(record)
        repeat["signature"] = signature
        repeat["warned"] = False
        repeat["outcome"] = record.copy()
        if outcome.get("retryable") is True:
            record["retryable"] = True
            repeat["retryable"] = True
            repeat["retry_streak"] += 1
            repeat["miss_streak"] = 0
            repeat["read_miss_streak"] = 0
            repeat["progress_output"] = output
            if repeat["retry_streak"] >= 3:
                record["retryable"] = False
                repeat["retryable"] = False
                return {**record, "status": "halted", "reason": "no_progress", "calls": calls}
        else:
            repeat["retryable"] = False
            repeat["retry_streak"] = 0
            changed: bool | None = True
            if workspace is not None:
                after = _workspace_fingerprint(workspace)
                changed = None if before is None or after is None else before != after
            _note_progress(repeat, record, changed)
        if record["status"] != "completed" or record["reason"] is not None:
            return {**_highest_severity(calls), "calls": calls}
    return {**_highest_severity(calls), "calls": calls}


def _repeated_observation(repeat: dict[str, Any], calls: list[dict[str, Any]]) -> dict[str, Any]:
    prior = dict(repeat["outcome"])
    observation = {
        **prior,
        "executed": False,
        "notice": "repeated_action",
        "prior_outcome": prior,
        "calls": calls,
    }
    if repeat["warned"]:
        observation.update(status="halted", reason="repeated_action")
    repeat["warned"] = True
    return observation


def _observation_rank(record: dict[str, Any]) -> int:
    from onecode.kernel.execution_state_policy import SOFT_MISS_REASONS

    reason = record.get("reason")
    if reason in {"permission_denied", "approval_required", "sovereignty_breach", "repeated_action", "no_progress"}:
        return 0
    if reason in {"action_exception", "run_exception", "http_timeout"}:
        return 1
    if reason in SOFT_MISS_REASONS:
        return 2
    if record.get("status") == "completed" and reason is None:
        return 3
    if record.get("status") != "completed":
        return 1
    return 2


def _highest_severity(calls: list[dict[str, Any]]) -> dict[str, Any]:
    chosen = calls[0]
    chosen_rank = _observation_rank(chosen)
    for call in calls[1:]:
        rank = _observation_rank(call)
        if rank <= chosen_rank:
            chosen = call
            chosen_rank = rank
    return chosen


def _no_progress(tool_name: str, calls: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "status": "halted",
        "reason": "no_progress",
        "tool_name": tool_name,
        "notice": "no_progress",
        "output": UNREACHABLE_NOTICE,
        "calls": calls,
    }


def _note_progress(repeat: dict[str, Any], record: dict[str, Any], fingerprint_changed: bool | None) -> None:
    if fingerprint_changed is None and record.get("tool_name") not in READ_ONLY_TOOLS:
        # An incomplete snapshot proves neither a stall nor progress.
        return
    if _unproductive(record, fingerprint_changed, repeat.get("progress_output")):
        if record.get("tool_name") in READ_ONLY_TOOLS:
            repeat["read_miss_streak"] = int(repeat.get("read_miss_streak", 0)) + 1
        else:
            repeat["miss_streak"] += 1
    else:
        repeat["miss_streak"] = 0
        repeat["read_miss_streak"] = 0
    repeat["progress_output"] = record.get("output")


def _unproductive(record: dict[str, Any], fingerprint_changed: bool | None, previous_output: object) -> bool:
    from onecode.kernel.execution_state_policy import SOFT_MISS_REASONS

    if record.get("reason") in SOFT_MISS_REASONS:
        return True
    if record.get("tool_name") in READ_ONLY_TOOLS and record.get("output") == "" and record.get("reason") is None:
        return True
    if record.get("tool_name") in READ_ONLY_TOOLS or fingerprint_changed:
        return False
    return previous_output is None or record.get("output") == previous_output


def _workspace_fingerprint(workspace: Path) -> str | None:
    """Hash all relevant regular files; None means coverage could not be proved."""
    rows: list[str] = []
    ignored_dirs = {".git", ".venv", "venv", "__pycache__", "node_modules", ".mypy_cache", ".ruff_cache", ".pytest_cache", ".onecode"}

    def walk_error(error: OSError) -> None:
        raise error

    try:
        for dirpath, dirnames, filenames in os.walk(workspace, onerror=walk_error):
            dirnames[:] = sorted(name for name in dirnames if name not in ignored_dirs)
            for filename in sorted(filenames):
                path = Path(dirpath) / filename
                if not stat.S_ISREG(path.lstat().st_mode):
                    continue
                relative = path.relative_to(workspace).as_posix()
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                rows.append(f"{relative}:{digest}")
    except OSError:
        return None
    rows.sort()
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


def _approval_gate(
    tool_name: str,
    params: dict[str, Any],
    approve: Approve | None,
    calls: list[dict[str, Any]],
    workspace: Path | None,
    granted: frozenset[str],
) -> dict[str, Any] | None:
    if not tool_requires_approval(tool_name):
        return None
    if workspace is not None:
        existing = find_pending_approval(workspace, tool_name, params)
        if existing is not None:
            if existing["id"] not in granted:
                return _pending_result(existing, calls)
            consume_pending_approval(workspace, tool_name, params)
            if approve is None or approve(tool_name, params):
                return None
            return {
                "status": "halted",
                "reason": "permission_denied",
                "tool_name": tool_name,
                "output": "",
                "calls": calls,
            }
    if approve is not None and approve(tool_name, params):
        return None
    if approve is not None:
        return {
            "status": "halted",
            "reason": "permission_denied",
            "tool_name": tool_name,
            "output": "",
            "calls": calls,
        }
    record = (
        persist_pending_approval(workspace, tool_name, params)
        if workspace is not None
        else {
            "id": "",
            "status": "PENDING_APPROVAL",
            "tool_name": tool_name,
            "params": params,
            "reason": "approval_required",
        }
    )
    return _pending_result(record, calls)


def _pending_result(record: dict[str, Any], calls: list[dict[str, Any]]) -> dict[str, Any]:
    pending = {"tool_name": record["tool_name"], "params": record["params"]}
    return {
        "status": "halted",
        "reason": "approval_required",
        "tool_name": record["tool_name"],
        "params": record["params"],
        "pending": pending,
        "pending_id": record.get("id", ""),
        "approval_status": record.get("status", "PENDING_APPROVAL"),
        "output": "",
        "calls": calls,
    }


def _call_signature(tool_name: str, params: dict[str, Any]) -> str:
    return json.dumps({"tool": tool_name, "params": params}, ensure_ascii=False, sort_keys=True, default=str)


def _tool_output(outcome: dict[str, Any], *, limit: int = OUTPUT_LIMIT) -> str:
    chunks: list[str] = []
    for key in ("stdout", "stderr", "diff"):
        value = outcome.get(key)
        if isinstance(value, str) and value:
            chunks.append(value)
    content = outcome.get("content")
    if isinstance(content, str) and content:
        chunks.append(content)
    entries = outcome.get("entries")
    if isinstance(entries, list) and entries:
        chunks.append("\n".join(str(item) for item in entries[:40]))
    paths = outcome.get("paths")
    if isinstance(paths, list) and paths:
        chunks.append("\n".join(str(item) for item in paths[:40]))
    symbols = outcome.get("symbols")
    if isinstance(symbols, list) and symbols:
        names = [str(item.get("name")) for item in symbols if isinstance(item, dict) and item.get("name")]
        if names:
            chunks.append(", ".join(names))
    matches = outcome.get("matches")
    if isinstance(matches, list) and matches:
        lines = []
        for item in matches[:40]:
            if isinstance(item, dict):
                lines.append(f"{item.get('path', '')}:{item.get('line', '')}:{item.get('text', '')}")
            else:
                lines.append(str(item))
        chunks.append("\n".join(lines))
    text = "\n".join(chunks)
    return _truncate(text, limit=limit)


def _truncate(text: str, *, limit: int = OUTPUT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    tail_len = 480
    for _ in range(4):
        omitted = len(text) - (limit - tail_len)
        marker = f"\n[truncated remaining={max(omitted, 0)}]\n"
        head_len = limit - len(marker) - tail_len
        if head_len < 80:
            tail_len = max(120, tail_len - 80)
            continue
        omitted = len(text) - head_len - tail_len
        marker = f"\n[truncated remaining={omitted}]\n"
        head_len = limit - len(marker) - tail_len
        if omitted == len(text) - head_len - tail_len and head_len > 0:
            break
    head = text[:head_len]
    tail = text[-tail_len:]
    omitted = len(text) - len(head) - len(tail)
    marker = f"\n[truncated remaining={omitted}]\n"
    if len(head) + len(marker) + len(tail) > limit:
        head = text[: limit - len(marker) - len(tail)]
        omitted = len(text) - len(head) - len(tail)
        marker = f"\n[truncated remaining={omitted}]\n"
        head = text[: limit - len(marker) - len(tail)]
    return head + marker + tail


def _stop_is_success(history: list[dict[str, Any]]) -> bool:
    from onecode.kernel.execution_state_policy import SOFT_MISS_REASONS

    if not history:
        return False
    last = history[-1]
    if last.get("executed") is False:
        prior = last.get("prior_outcome")
        if not isinstance(prior, dict):
            return False
        last = prior
    if last.get("retryable") is True or last.get("status") != "completed":
        return False
    if last.get("returncode") not in {None, 0}:
        return False
    return last.get("reason") in {None} | SOFT_MISS_REASONS


def _tool_allowed(tool_name: str, allowed: frozenset[str]) -> bool:
    if tool_name in allowed:
        return True
    if allowed != ALL_TOOLS or not tool_name.startswith("mcp."):
        return False
    server, dot, remote = tool_name.removeprefix("mcp.").partition(".")
    return bool(dot) and _mcp_segment(server) and _mcp_segment(remote)


def _mcp_segment(value: str) -> bool:
    return bool(value) and len(value) <= 64 and value.replace("-", "").replace("_", "").isalnum()


def _halt(reason: str | None, history: list[dict[str, Any]]) -> dict[str, Any]:
    result = {
        "status": "halted",
        "reason": reason,
        "turn_count": len(history),
        "turns": history,
        "cycle": history[-1].get("cycle") if history else None,
    }
    pending = history[-1].get("pending") if history else None
    if isinstance(pending, dict):
        result["pending"] = pending
    if history and history[-1].get("pending_id"):
        result["pending_id"] = history[-1]["pending_id"]
        result["approval_status"] = history[-1].get("approval_status", "PENDING_APPROVAL")
    return result

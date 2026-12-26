"""At most three read-only subagents, merged with the existing status aggregate."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import re
from pathlib import Path
from typing import Any

from onecode.kernel.agent_cycle import READ_ONLY_TOOLS, Execute, Proposal, run_agent_cycle
from onecode.kernel.evidence_io import ensure_private_file
from onecode.kernel.execution_scope import ExecutionScope
from onecode.kernel.execution_state_policy import aggregate_state, classify_outcome


MAX_SUBAGENTS = 3
_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
ProposeAgent = Callable[[str, list[dict[str, Any]], frozenset[str]], list[Proposal]]


@dataclass(frozen=True)
class SubagentSpec:
    """Bounded read-only terminal subagent assignment."""

    agent_id: str
    task: str


def _valid_agent_id(agent_id: object) -> bool:
    return isinstance(agent_id, str) and _AGENT_ID.fullmatch(agent_id) is not None


def run_read_only_subagents(
    *,
    workspace: Path,
    agents: list[dict[str, str]],
    propose: ProposeAgent,
    execute: Execute,
    max_turns: int = 4,
) -> dict[str, Any]:
    if len(agents) > MAX_SUBAGENTS:
        return _stopped("resource_budget_exceeded")
    identities = [agent.get("id") for agent in agents]
    if any(not isinstance(agent_id, str) or _AGENT_ID.fullmatch(agent_id) is None for agent_id in identities):
        return _stopped("malformed_input")
    if len(set(identities)) != len(identities):
        return _stopped("malformed_input")
    records = [
        _run_one(workspace, str(agent["id"]), str(agent.get("task", "")), propose, execute, max_turns)
        for agent in agents
    ]
    halted = next((record for record in records if record["status"] != "completed"), None)
    return {
        "status": "halted" if halted is not None else "completed",
        "reason": None if halted is None else halted["reason"],
        "status_code": aggregate_state([record["status_code"] for record in records]),
        "subagents": records,
    }


def _run_one(
    workspace: Path,
    agent_id: str,
    task: str,
    propose: ProposeAgent,
    execute: Execute,
    max_turns: int,
) -> dict[str, Any]:
    def agent_propose(history: list[dict[str, Any]], allowed: frozenset[str], task: str = task) -> list[Proposal]:
        return propose(task, history, allowed)

    result = run_agent_cycle(
        propose=agent_propose,
        execute=_read_only_execute(execute),
        max_turns=max_turns,
        task=task,
        workspace=workspace,
        remember=False,
        approve=lambda tool_name, params: False,
    )
    status_code = classify_outcome(result["status"], result.get("reason"))
    evidence_dir = workspace.resolve() / ".onecode" / "subagents" / agent_id
    payload = {
        "id": agent_id,
        "status": result["status"],
        "reason": result.get("reason"),
        "status_code": status_code,
        "turn_count": result.get("turn_count"),
    }
    path = evidence_dir / "result.json"
    ensure_private_file(path)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    return {**payload, "evidence_dir": str(evidence_dir)}


def _read_only_execute(execute: Execute) -> Execute:
    def wrapped(tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
        if tool_name not in READ_ONLY_TOOLS:
            return {"status": "halted", "reason": "permission_denied"}
        return execute(tool_name, params)

    return wrapped


def _stopped(reason: str) -> dict[str, Any]:
    return {
        "status": "halted",
        "reason": reason,
        "status_code": classify_outcome("halted", reason),
        "subagents": [],
    }


def _normalize_terminal_specs(agents: Sequence[SubagentSpec | dict[str, str]]) -> list[SubagentSpec] | None:
    specs: list[SubagentSpec] = []
    seen_ids: set[str] = set()
    for item in agents:
        if isinstance(item, SubagentSpec):
            spec = item
        elif isinstance(item, dict):
            raw_id = item.get("agent_id") if "agent_id" in item else item.get("id")
            if not _valid_agent_id(raw_id):
                return None
            spec = SubagentSpec(agent_id=str(raw_id), task=str(item.get("task") or ""))
        else:
            return None
        if not _valid_agent_id(spec.agent_id) or spec.agent_id in seen_ids:
            return None
        seen_ids.add(spec.agent_id)
        specs.append(spec)
    return specs


def _run_one_terminal_subagent(
    workspace: Path,
    spec: SubagentSpec,
    provider: Any,
    max_turns: int,
    *,
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    from onecode.kernel.hypercube_vector import StateVector6D
    from onecode.kernel.terminal_loop import run_terminal_session
    from onecode.kernel.terminal_observations import _extract_phase1_inspected_files

    bounded_turns = min(max(1, int(max_turns)), 6)
    result = run_terminal_session(
        spec.task,
        workspace,
        provider,
        max_turns=bounded_turns,
        require_modification=False,
        approval_mode="scoped_auto",
        auto_approved_for_eval=True,
        execution_scope=ExecutionScope.READ_ONLY,
        sandbox_config=sandbox_config,
    )
    steps = list(result.get("steps") or [])
    inspected_files = sorted(_extract_phase1_inspected_files(steps))
    scope_violations = sum(
        1
        for s in steps
        if isinstance(s, dict) and (s.get("observation") or {}).get("reason") == "scope_violation"
    )
    last_evidence = steps[-1].get("evidence") if steps and isinstance(steps[-1], dict) else None
    vec = (
        StateVector6D.from_evidence(last_evidence)
        if isinstance(last_evidence, dict)
        else StateVector6D.from_discrete_code(63 if result.get("status") == "completed" else 39)
    )
    discrete_code = vec.to_discrete_status_code()
    status = str(result.get("status") or "halted")
    reason = result.get("reason")
    if status != "completed" and scope_violations > 0 and reason in {None, "turn_limit_exhausted"}:
        reason = "scope_violation"
    status_code = classify_outcome(status, reason)
    evidence_dir = workspace / ".onecode" / "subagents" / spec.agent_id
    payload: dict[str, Any] = {
        "id": spec.agent_id,
        "agent_id": spec.agent_id,
        "status": status,
        "reason": reason,
        "explanation": str(result.get("explanation") or ""),
        "status_code": status_code,
        "turns_completed": int(result.get("turns_completed") or len(steps)),
        "inspected_files": inspected_files,
        "scope_violations": scope_violations,
        "spatial_vector": {
            "coords": [round(x, 6) for x in vec.coords],
            "project_3d": [round(x, 4) for x in vec.project_3d()],
            "task_energy": round(vec.task_energy(), 6),
            "discrete_status_code": discrete_code,
        },
    }
    out_path = evidence_dir / "result.json"
    ensure_private_file(out_path)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    return {**payload, "evidence_dir": str(evidence_dir)}


def run_terminal_subagents(
    workspace: Path,
    agents: Sequence[SubagentSpec | dict[str, str]],
    provider: Any,
    *,
    max_turns: int = 4,
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    """Run bounded second-generation READ_ONLY terminal subagents and aggregate alignment."""
    empty_alignment = {"consensus_files": [], "union_files": [], "alignment_score": 0.0}
    if not agents or len(agents) > MAX_SUBAGENTS:
        reason = "resource_budget_exceeded"
        return {
            "status": "halted",
            "reason": reason,
            "status_code": classify_outcome("halted", reason),
            "results": [],
            "alignment_summary": empty_alignment,
        }
    specs = _normalize_terminal_specs(agents)
    if specs is None:
        reason = "malformed_input"
        return {
            "status": "halted",
            "reason": reason,
            "status_code": classify_outcome("halted", reason),
            "results": [],
            "alignment_summary": empty_alignment,
        }

    resolved_ws = workspace.resolve()
    records = [
        _run_one_terminal_subagent(resolved_ws, spec, provider, max_turns, sandbox_config=sandbox_config)
        for spec in specs
    ]

    counts: Counter[str] = Counter()
    for rec in records:
        for path in set(rec["inspected_files"]):
            counts[path] += 1
    union_files = sorted(counts.keys())
    if len(records) == 1:
        consensus_files = list(union_files)
    else:
        consensus_files = sorted(p for p, cnt in counts.items() if cnt >= 2)
    alignment_score = (
        0.0
        if not union_files
        else (1.0 if len(records) == 1 else round(len(consensus_files) / len(union_files), 4))
    )

    halted = next((r for r in records if r["status"] != "completed"), None)
    return {
        "status": "halted" if halted is not None else "completed",
        "reason": None if halted is None else halted["reason"],
        "status_code": aggregate_state([int(r["status_code"]) for r in records]),
        "results": records,
        "alignment_summary": {
            "consensus_files": consensus_files,
            "union_files": union_files,
            "alignment_score": alignment_score,
        },
    }

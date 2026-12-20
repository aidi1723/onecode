"""Pure, opt-in plans for long-task experiments; no execution or gate authority.

These are engineering experiments on bounded terminal loops.
Consumers retain raw traces, permissions, budgets and disk state. A shadow hit
only describes the observed request, not its counterfactual effect on success.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from onecode.kernel.execution_scope import ExecutionScope, ToolCapabilityPolicy
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.verification_evidence import VerificationComparison


def delivered_file_reads(steps: Sequence[Mapping[str, Any]]) -> Iterator[tuple[str, str, set[int]]]:
    """Yield versioned lines actually projected, not merely requested or fetched."""
    for step in steps:
        if (step.get("action") or {}).get("action_type") != "read_file":
            continue
        for event in (step.get("observation") or {}).get("read_events") or ():
            path = event.get("path")
            version = event.get("content_sha256")
            if not event.get("delivered") or not path or not isinstance(version, str) or len(version) != 64:
                continue
            lines = {line for line in event.get("delivered_lines") or () if isinstance(line, int) and line > 0}
            if lines:
                yield path, version, lines


def phased_effort_metrics(
    steps: Sequence[Mapping[str, Any]], *, phase1_turns: int, verified_finish: bool,
) -> dict[str, Any]:
    """Observe actual actions, not inferred savings. Only explicit finish receipts prove acceptance."""
    seen: dict[tuple[str, str], set[int]] = {}
    reads = repeats = 0
    for path, version, lines in delivered_file_reads(steps):
        previous = seen.setdefault((path, version), set())
        reads += 1
        repeats += int(lines <= previous)
        previous.update(lines)

    first_edit = first_acceptance = verified_turn = None
    for turn, step in enumerate(steps[phase1_turns:], start=phase1_turns + 1):
        action = (step.get("action") or {}).get("action_type")
        observation = step.get("observation") or {}
        if first_edit is None and action in {"patch", "write_file"} and observation.get("status") == "ok":
            changes = observation.get("content_changes") or {}
            if any(change.get("before_sha256") != change.get("after_sha256") for change in changes.values()):
                first_edit = turn
        if action != "finish":
            continue
        if verified_finish and turn == len(steps) and observation.get("status") == "ok":
            verified_turn = turn
        if first_acceptance is None and (verified_turn or observation.get("reason") == "target_verification_required"):
            first_acceptance = turn
    return {
        "first_effective_edit_turn": first_edit,
        "versioned_file_reads": reads,
        "repeated_file_reads": repeats,
        "repeated_read_ratio": repeats / reads if reads else None,
        "first_acceptance_turn": first_acceptance,
        "first_acceptance_passed": first_acceptance == verified_turn if first_acceptance else None,
        "verified_finish_turn": verified_turn,
        "verification_to_completion_turns": len(steps) - verified_turn if verified_turn else None,
    }


@dataclass(frozen=True)
class CompactionPlan:
    should_compact: bool
    triggers: tuple[str, ...]
    semantic_progress: bool
    target_chars: int
    preserve: tuple[str, ...]
    rollback_workspace: bool = False
    reset_budgets: bool = False


def plan_prompt_compaction(
    *, prompt_chars: int, capacity_chars: int, reserve_chars: int,
    comparison: VerificationComparison | None = None,
) -> CompactionPlan:
    """Distinguish capacity maintenance from evidence-backed stage progress.

    Character capacity is explicitly a caller-supplied projection budget, not a
    tokenizer estimate. The plan does not truncate text or mutate any session.
    """
    if prompt_chars < 0 or capacity_chars <= 0 or not 0 < reserve_chars < capacity_chars:
        raise ValueError("Require nonnegative prompt and 0 < reserve < capacity")
    target = capacity_chars - reserve_chars
    triggers = []
    progress = bool(comparison and comparison.comparable and comparison.progress)
    if progress:
        triggers.append("verified_stage_progress")
    if prompt_chars >= target:
        triggers.append("capacity_maintenance")
    return CompactionPlan(bool(triggers), tuple(triggers), progress, target,
                          ("user_constraints", "current_hypotheses_and_versions", "failure_details",
                           "evidence_links", "pending_actions", "next_validation_plan", "safety_state",
                           "raw_trace", "global_budgets", "permissions", "read_history"))


@dataclass(frozen=True)
class FailureFocusPlan:
    observed_failure_paths: tuple[str, ...]
    candidate_paths: tuple[str, ...]
    components: tuple[tuple[str, ...], ...]
    unknown_dependency_paths: tuple[str, ...]
    dependency_graph_complete: bool
    root_cause_proven: bool = False
    restrict_edits: bool = False


def plan_failure_focus(
    observed_failure_paths: set[str], dependencies: Mapping[str, set[str]], *, graph_complete: bool = False,
) -> FailureFocusPlan:
    """SCC/topology within observed failures' dependency closure (A depends B).

    Dependency-first ordering assists investigation; it does not prove root
    causes, forbid edits outside a slice or replace affected regression tests.
    """
    graph: dict[str, set[str]] = {}
    pending = list(sorted(observed_failure_paths))
    while pending:
        node = pending.pop()
        if node in graph:
            continue
        graph[node] = set(dependencies.get(node, set()))
        pending.extend(sorted(graph[node] - graph.keys()))
    # Iterative Kosaraju avoids recursion limits for large generated projects.
    visited: set[str] = set()
    finish: list[str] = []
    for start in sorted(graph):
        if start in visited:
            continue
        stack = [(start, False)]
        while stack:
            node, expanded = stack.pop()
            if expanded:
                finish.append(node)
            elif node not in visited:
                visited.add(node)
                stack.append((node, True))
                stack.extend((child, False) for child in sorted(graph[node], reverse=True) if child not in visited)
    reverse: dict[str, set[str]] = {node: set() for node in graph}
    for node, children in graph.items():
        for child in children:
            reverse[child].add(node)
    components: list[tuple[str, ...]] = []
    assigned: set[str] = set()
    for start in reversed(finish):
        if start in assigned:
            continue
        component: set[str] = set()
        stack_nodes = [start]
        while stack_nodes:
            node = stack_nodes.pop()
            if node in assigned:
                continue
            assigned.add(node)
            component.add(node)
            stack_nodes.extend(reverse[node] - assigned)
        components.append(tuple(sorted(component)))
    # Kosaraju returns source-first for A -> dependency; reverse for dependencies first.
    components.reverse()
    unknown = tuple(sorted(set(graph) - set(dependencies)))
    return FailureFocusPlan(tuple(sorted(observed_failure_paths)), tuple(sorted(graph)), tuple(components), unknown,
                            graph_complete and not unknown)


@dataclass(frozen=True)
class ShadowReadDecision:
    request: Mapping[str, Any]
    candidates: tuple[Mapping[str, Any], ...]
    shadow_would_block: bool
    reason: str
    scope_compatible_alternatives: tuple[Mapping[str, Any], ...]
    no_scope_compatible_alternative: bool
    observed_new_line_count: int
    enforced: bool = False
    alternatives_authorized: bool = False
    policy_version: str = "same-version-read-shadow-v1"


def _scope_alternatives(
    alternatives: Sequence[Mapping[str, Any]], scope: ExecutionScope, workspace: Path | None,
) -> tuple[Mapping[str, Any], ...]:
    allowed: list[Mapping[str, Any]] = []
    for action in alternatives:
        kind = str(action.get("action_type", ""))
        if kind not in {"read_file", "locate_symbol", "patch", "write_file", "command", "finish"}:
            continue
        raw_command = action.get("command")
        if raw_command is not None and not isinstance(raw_command, (list, tuple)):
            continue
        command = [str(part) for part in raw_command] if raw_command else None
        decision = ToolCapabilityPolicy.evaluate(scope, kind, command, workspace=workspace)
        if not decision.allowed:
            continue
        paths = list(action.get("paths") or ())
        if action.get("path") and kind != "locate_symbol":
            paths.append(action["path"])
        if kind in {"read_file", "patch", "write_file"}:
            if any(not isinstance(path, str) or Path(path).is_absolute() or ".." in Path(path).parts for path in paths):
                continue
            if workspace is not None:
                try:
                    for path in paths:
                        PathGuard.resolve_read_target(workspace, path)
                except (PathGuardError, OSError, ValueError):
                    continue
        allowed.append(dict(action))
    return tuple(allowed)


def shadow_read_request(
    request: Mapping[str, Any], read_events: Sequence[Mapping[str, Any]], *,
    scope: ExecutionScope | str, alternatives: Sequence[Mapping[str, Any]] = (), workspace: Path | None = None,
) -> ShadowReadDecision:
    """Classify only versioned observed read instances; mixed batches stay allowed.

    Scope compatibility is a necessary condition, not full authorization:
    protected paths, current gates and approvals must still validate alternatives.
    Recovery/pagination/version changes never qualify merely for being reads.
    """
    try:
        active_scope = ExecutionScope(scope)
    except ValueError:
        return ShadowReadDecision(dict(request), (), False, "unknown_execution_scope", (), True, 0)
    compatible = _scope_alternatives(alternatives, active_scope, workspace)
    candidates = []
    new_lines = 0
    for event in read_events:
        new_count = event.get("new_line_count")
        if isinstance(new_count, int) and new_count > 0:
            new_lines += new_count
        start, end = event.get("start_line"), event.get("end_line")
        version = event.get("content_sha256")
        if (request.get("action_type") == "read_file" and event.get("kind") == "same_version_repeat"
                and isinstance(event.get("path"), str) and bool(event["path"])
                and isinstance(version, str) and len(version) == 64 and all(c in "0123456789abcdef" for c in version)
                and isinstance(start, int) and isinstance(end, int) and 1 <= start <= end and new_count == 0):
            candidates.append(dict(event))
    raw_paths = request.get("paths") or ([request["path"]] if request.get("path") else [])
    request_paths: set[str] = set()
    paths_known = isinstance(raw_paths, (list, tuple)) and bool(raw_paths)
    if paths_known:
        for raw_path in raw_paths:
            if not isinstance(raw_path, str) or not raw_path or Path(raw_path).is_absolute() or ".." in Path(raw_path).parts:
                paths_known = False
                break
            try:
                rel = (PathGuard.resolve_read_target(workspace, raw_path).resolve().relative_to(workspace.resolve()).as_posix()
                       if workspace is not None else Path(raw_path).as_posix())
            except (PathGuardError, OSError, ValueError):
                paths_known = False
                break
            request_paths.add(rel)
    covered_paths = {str(event.get("path")) for event in read_events}
    ranges_match = all((request.get("start_line") is None or request["start_line"] == event.get("start_line"))
                       and (request.get("end_line") is None or request["end_line"] == event.get("end_line"))
                       for event in read_events)
    would_block = (bool(candidates) and len(candidates) == len(read_events)
                   and paths_known and request_paths == covered_paths and ranges_match)
    reason = "all_observed_reads_repeat_same_version_without_new_lines" if would_block else "request_not_proven_redundant"
    return ShadowReadDecision(dict(request), tuple(candidates), would_block, reason, compatible, not compatible, new_lines)

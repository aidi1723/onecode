"""Prompt projection, read-window folding, file-change manifest, and advisory filtering."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
import hashlib
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from types import SimpleNamespace

from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.terminal_progress_advisories import progress_signals
from onecode.kernel.terminal_restoration_view import RestorationView, restoration_directive
from onecode.kernel.terminal_observations import (
    effective_history_fields,
    effective_mutation_paths,
    get_governance_mode,
    is_governance_enabled,
    is_inspection_command as _is_inspection_command,
    is_substantive_execution_failure,
    is_unavailable_pytest_observation,
    iter_workspace_impl_files,
    observed_mutation_paths,
)
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.terminal_governance_hook import compute_terminal_workload_envelope


def _resolved_line_range(target: Path, start_line: int | None, end_line: int | None) -> tuple[int, int, int]:
    lines = target.read_text(encoding="utf-8").splitlines()
    total_lines = len(lines)
    start = max(1, start_line or 1)
    end = min(total_lines, end_line or (start + 300))
    return start, end, total_lines


def _is_valid_read_pagination(
    seen_lines: set[int],
    start: int,
    end: int,
    total_lines: int,
    consecutive_reads: int,
) -> bool:
    """Allow meaningful non-overlapping pagination while guarding against tiny sliding loops."""
    if total_lines <= 0 or start > end or end > total_lines or consecutive_reads >= 8:
        return False
    requested = set(range(start, end + 1))
    new_lines = len(requested - seen_lines)
    if new_lines == 0:
        return False
    overlap_ratio = len(requested & seen_lines) / len(requested)
    if overlap_ratio >= 0.5:
        return False
    if new_lines >= 15:
        return True
    return end == total_lines and len(seen_lines) >= 15 and start > max(seen_lines, default=0)


def _read_file_excerpt(target: Path, path: str, start_line: int | None, end_line: int | None) -> str:
    lines = target.read_text(encoding="utf-8").splitlines()
    total_lines = len(lines)
    start = max(1, start_line or 1)
    end = min(total_lines, end_line or (start + 300))
    selected = lines[start - 1 : end]
    numbered = [f"{i + start:4d} | {line}" for i, line in enumerate(selected)]
    return f"## {path} (lines {start}-{end} of {total_lines})\n" + "\n".join(numbered)



def _read_file_snapshot(target: Path, path: str, start_line: int | None, end_line: int | None) -> tuple[int, int, int, str, str]:
    """Bind text, range and content identity to one filesystem read."""
    raw = target.read_bytes()
    lines = raw.decode("utf-8").splitlines()
    total = len(lines)
    start = max(1, start_line or 1)
    end = min(total, end_line or (start + 300))
    excerpt = f"## {path} (lines {start}-{end} of {total})\n" + "\n".join(
        f"{i + start:4d} | {line}" for i, line in enumerate(lines[start - 1:end])
    )
    return start, end, total, excerpt, hashlib.sha256(raw).hexdigest()


def _verified_projected_read_lines(
    recent_steps: Sequence[Any], rendered: Mapping[int, str],
) -> dict[tuple[str, str], set[int]]:
    """Match complete rows to current eligible read or writer source snapshots."""
    from onecode.kernel.terminal_source_view import capture_source_view

    snapshot = capture_source_view(recent_steps)
    by_slot = {(file.anchor_index, file.path): file for file in snapshot.files if file.version}
    visible: dict[tuple[str, str], set[int]] = {}
    for index, text in rendered.items():
        for path, section in _split_batch_read_sections(text):
            source = by_slot.get((index, path))
            if source is None:
                continue
            lines = dict(source.lines)
            for line in section.splitlines():
                match = _NUMBERED_LINE_RE.match(line)
                if match and lines.get(int(match.group(1))) == line:
                    visible.setdefault((path, source.version), set()).add(int(match.group(1)))
    return visible


@dataclass(frozen=True)
class ReadProjectionReceipt:
    """A planned, version-bound projection; it is not proof of provider delivery."""

    visible: tuple[tuple[str, str, frozenset[int]], ...]
    fragments: tuple[str, ...]
    step_count: int
    prompt_sha256: str = ""
    source_origins: tuple[tuple[str, str, str, frozenset[int]], ...] = ()
    wire_body_sha256: str = ""


def _record_projected_read_delivery(
    session: Any, recent_steps: Sequence[Any], rendered: Mapping[int, str],
) -> None:
    """Prepare a receipt without changing delivery or consuming recovery allowance."""
    visible = _verified_projected_read_lines(recent_steps, rendered)
    session._pending_prompt_receipt = ReadProjectionReceipt(
        tuple((path, version, frozenset(lines)) for (path, version), lines in visible.items()),
        tuple(text for text in rendered.values() if text),
        len(recent_steps),
    )
    session._last_prompt_delivery_receipt = None


def bind_prompt_delivery(session: Any, prompt: str) -> bool:
    """Bind the prepared read view to the final request, including added guidance."""
    receipt = getattr(session, "_pending_prompt_receipt", None)
    if not isinstance(receipt, ReadProjectionReceipt):
        return False
    if any(fragment not in prompt for fragment in receipt.fragments):
        session._pending_prompt_receipt = None
        return False
    session._pending_prompt_receipt = replace(
        receipt, prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
    )
    return True


def commit_prompt_delivery(session: Any, prompt: str, *, wire_body_sha256: str | None = None) -> bool:
    """Publish exact complete lines only after the caller confirms a provider response."""
    receipt = getattr(session, "_pending_prompt_receipt", None)
    if not isinstance(receipt, ReadProjectionReceipt) or receipt.prompt_sha256 != hashlib.sha256(prompt.encode("utf-8")).hexdigest():
        return False
    if wire_body_sha256:
        receipt = replace(receipt, wire_body_sha256=wire_body_sha256)
    session._pending_prompt_receipt = None
    session._last_prompt_delivery_receipt = receipt
    previous = {identity: set(history["lines"]) for identity, history in
                getattr(session, "_versioned_file_read_history", {}).items()}
    previous.update({(path, history["version"]): set(history["lines"])
                     for path, history in session.file_read_history.items()})
    current_versions = refresh_read_versions(session, extra_paths=(path for path, _, _ in receipt.visible))
    visible = {(path, version): set(lines) for path, version, lines in receipt.visible}
    from onecode.kernel.terminal_read_effort import record_confirmed_read_coverage
    # Writer-confirmed rows are source facts, not another read or a new free
    # read-effort epoch on top of the already measured revision change.
    applied: dict[tuple[str, str], set[int]] = {}
    for path, version, origin, origin_lines in receipt.source_origins:
        if origin == 'applied_patch':
            applied.setdefault((path, version), set()).update(origin_lines)
    record_confirmed_read_coverage(session, {identity: lines - applied.get(identity, set())
                                            for identity, lines in visible.items()})
    record_confirmed_read_coverage(session, applied, count_progress=False)
    session._delivered_prompt_read_lines = visible
    # Folding may expose older fetched lines for the first time. Attribute new
    # coverage to the latest request containing each line, without double count.
    for step in reversed(session.steps[:receipt.step_count]):
        for event in getattr(step.observation, "read_events", ()):
            rel = event.get("path")
            identity = (rel, event.get("content_sha256"))
            if identity not in visible or not event.get("projection_eligible"):
                continue
            history = _version_read_history(session, rel, identity[1])
            start, end = event.get("start_line"), event.get("end_line")
            requested = set(range(start, end + 1)) if start is not None and end is not None else set()
            delivered = visible[identity] & requested
            old_delivered = set(event.get("delivered_lines", ()))
            added = delivered - old_delivered
            event["delivered_lines"] = sorted(old_delivered | delivered)
            event["delivered"] = bool(event["delivered_lines"])
            if delivered:
                event["delivery_prompt_sha256"] = receipt.prompt_sha256
                event["delivery_confirmation_count"] = int(event.get("delivery_confirmation_count", 0)) + 1
            prior_lines = previous.setdefault(identity, set())
            event["new_line_count"] += len(added - prior_lines)
            if history is not None and history["version"] == identity[1]:
                if event.get("kind") != "repair_recovery":
                    history["recovered_lines"].update(added & set(event.get("_recovery_missing", ())) & prior_lines)
                if event.get("targeted_recovery"):
                    history["targeted_recovered_lines"].update(added)
            prior_lines.update(delivered)
    for (rel, version), lines in visible.items():
        history = _version_read_history(session, rel, version)
        history["lines"].update(lines)
        history["delivered"] = bool(history["lines"])
        # Delivered old bytes remain historical facts after an external edit;
        # only the measured current revision becomes the active coverage entry.
        if rel not in session.file_read_history:
            session.file_read_history[rel] = _version_read_history(session, rel, current_versions[rel])
    for rel, history in session.file_read_history.items():
        lines = visible.get((rel, history["version"]), set())
        session.file_read_lines[rel] = set(lines)
        history["lines"].update(lines)
        history["delivered"] = bool(history["lines"])
    if session.last_read_signature in session.file_read_lines:
        session.last_read_lines &= session.file_read_lines[session.last_read_signature]
    return True


def confirmed_prompt_delivery(session: Any) -> dict[str, Any]:
    """Consume a bounded, versioned acknowledgment summary for append-only logs."""
    receipt = getattr(session, "_last_prompt_delivery_receipt", None)
    if not isinstance(receipt, ReadProjectionReceipt):
        return {}
    session._last_prompt_delivery_receipt = None
    reads = []
    for path, version, lines in receipt.visible:
        ranges: list[list[int]] = []
        for line in sorted(lines):
            if ranges and ranges[-1][1] + 1 == line:
                ranges[-1][1] = line
            else:
                ranges.append([line, line])
        reads.append({"path": path, "content_sha256": version, "line_ranges": ranges})
    origins = [{"path": path, "content_sha256": version, "origin": origin,
                "line_ranges": [list(span) for span in _line_ranges(set(lines))]}
               for path, version, origin, lines in receipt.source_origins]
    return {"prompt_sha256": receipt.prompt_sha256, "read_views": reads,
            **({"source_views": origins} if origins else {}),
            **({"wire_body_sha256": receipt.wire_body_sha256} if receipt.wire_body_sha256 else {}),
            "source_step_count": receipt.step_count, "status": "response_confirmed"}


def _project_pending_read_lines(session: Any, action: Any, observation: Any) -> dict[str, set[int]]:
    """Preview maximum-capacity candidates; only an admitted receipt proves delivery."""
    pending = SimpleNamespace(action=action, observation=observation, turn_index=len(session.steps) + 1)
    all_steps = [*session.steps, pending]
    window_start = max(0, len(all_steps) - _RECENT_HISTORY_WINDOW)
    current_versions = _current_read_versions(session)
    # Preserve the just-fetched immutable snapshot as the candidate. A later
    # render invalidates it if the file changed concurrently after that read.
    current_versions.update({event["path"]: event["content_sha256"] for event in observation.read_events
                             if event.get("path") and event.get("content_sha256")})
    rendered = _build_merged_read_projection(
        all_steps, history_window_start=window_start, current_versions=current_versions,
    )
    visible = _verified_projected_read_lines(all_steps, {len(all_steps) - 1: rendered.get(len(all_steps) - 1, "")})
    return {event["path"]: visible.get((event["path"], event.get("content_sha256")), set())
            for event in observation.read_events if event.get("path")}


def _classify_projected_recoveries(session: Any, action: Any, reads: list[tuple[dict[str, Any], str]]) -> None:
    """Separate current-view facts from candidate feasibility and paging policy.

    The maximum-capacity preview is not the admitted next request. It can rule
    out indivisible lines, but cannot prove delivery or turn missing facts into
    a same-version repeat. Actual coverage is committed from a bound receipt.
    """
    progress_kinds = {"initial", "changed_version", "pagination"}
    for read, excerpt in reads:
        read["targeted_overlap"] = bool(read["requested"] & read["history"]["targeted_recovered_lines"])
        lines, total, _ = _parse_numbered_excerpt(excerpt)
        if (read["kind"] == "context_recovery" and read["missing"] & read["history"]["recovered_lines"]
                and len(reads) == 1 and not getattr(action, "paths", ())
                and getattr(action, "start_line", None) is not None
                and getattr(action, "end_line", None) is not None
                and total is not None and len(read["requested"]) < total):
            read["targeted_recovery"] = True  # Accounting only; never an eligibility veto.
        useful = read["new_lines"] | read["missing"]
        feasible = {number for number in useful if number in lines
                    and len(_format_merged_file_excerpt(read["path"], {number: lines[number]}, total,
                                                       last_slice_clipped=False)) <= _GLOBAL_READ_PROMPT_BUDGET}
        read["visible_new_lines"] = feasible & read["new_lines"]  # Candidate, not delivered.
        read["suppressed"] = False
        if read["kind"] in progress_kinds | {"context_recovery"} and useful and not feasible:
            read["kind"] = "projection_limited"
            read["suppressed"] = True
        elif read["kind"] in progress_kinds and not read["visible_new_lines"] and feasible & read["missing"]:
            read["kind"] = "context_recovery"
    has_candidate = any(read["kind"] in progress_kinds | {"context_recovery", "repair_recovery"}
                        for read, _ in reads)
    for read, _ in reads:
        if has_candidate and read["kind"] == "same_version_repeat" and session.file_redundant_reads.get(read["path"], 0) + 1 >= 2:
            read["suppressed"] = True


def _is_repair_read_target(session: Any, target: Path) -> bool:
    """Match failed-patch aliases using the same path guard as actual reads."""
    exemption = session.repair_read_exemption
    if not exemption:
        return False
    try:
        return PathGuard.resolve_read_target(session.workspace, exemption).resolve() == target.resolve()
    except (PathGuardError, OSError, ValueError):
        return False


def _finalize_read_recoveries(session: Any, action: Any, observation: Any) -> None:
    """Describe projected availability without publishing delivery or charging recovery."""
    visible = _project_pending_read_lines(session, action, observation)
    for event in observation.read_events:
        rel = event.get("path")
        history = session.file_read_history.get(rel)
        if history is None or event.get("content_sha256") != history["version"]:
            continue
        start, end = event.get("start_line"), event.get("end_line")
        requested = set(range(start, end + 1)) if start is not None and end is not None else set()
        projected = visible.get(rel, set()) & requested if event.get("projection_eligible") else set()
        event["projection_preview_only"] = True
        event["projection_preview_capacity"] = _GLOBAL_READ_PROMPT_BUDGET
        event["projected_lines"] = sorted(projected)
        event["projected_new_line_count"] = len(projected - history["lines"])


def _version_read_history(session: Any, rel: str, version: str) -> dict[str, Any]:
    """Retain confirmed coverage for every observed revision for this bounded run."""
    archive = getattr(session, "_versioned_file_read_history", None)
    if archive is None:
        archive = {}
        session._versioned_file_read_history = archive
    active = session.file_read_history.get(rel)
    if active is not None:
        archive[(rel, active["version"])] = active
    recorded = archive.get((rel, version))
    if recorded is not None and recorded.get("version") != version:
        # A caller may replace an active entry's version in place. Its old
        # archive key must never alias the newly labelled active object.
        archive.pop((rel, version))
    entry = archive.setdefault((rel, version), {
        "version": version, "lines": set(), "fetched_lines": set(), "recovered_lines": set(),
        "targeted_recovered_lines": set(), "recovered_ranges": set(), "delivered": False,
    })
    return entry


def _prepare_read_history(session: Any, target: Path, requested: set[int], version: str) -> dict[str, Any]:
    """Classify a read against content history; prompt eviction never creates progress."""
    rel = target.resolve().relative_to(session.workspace.resolve()).as_posix()
    history = session.file_read_history
    prior = history.get(rel)
    changed = prior is not None and prior["version"] != version
    if prior is None or changed:
        prior = _version_read_history(session, rel, version)
        history[rel] = prior
        if changed:
            session.file_read_lines.pop(rel, None)
            session.file_redundant_reads.pop(rel, None)
            if session.last_read_signature == rel:
                session.last_read_signature = ""
                session.last_read_lines.clear()
                session.consecutive_file_reads = 0
                session.consecutive_read_stalls = 0
    prior.setdefault("fetched_lines", set(prior["lines"]))
    prior.setdefault("targeted_recovered_lines", set())
    _sync_visible_read_lines(session, rel)
    new_lines = requested - prior["lines"]
    missing = (requested & prior["lines"]) - session.file_read_lines.get(rel, set())
    # Historical recovery charges do not establish current visibility.
    recoverable = bool(missing)
    if changed and new_lines:
        kind = "changed_version"
    elif not prior["delivered"]:
        kind = "initial"
    elif new_lines:
        kind = "pagination"
    elif recoverable:
        kind = "context_recovery"
    else:
        kind = "same_version_repeat"
    return {"path": rel, "version": version, "kind": kind, "requested": requested,
            "new_lines": new_lines, "fetched_new_lines": requested - prior["fetched_lines"],
            "missing": missing, "visible": requested & session.file_read_lines.get(rel, set()), "history": prior}


def _line_ranges(numbers: Sequence[int] | set[int]) -> list[list[int]]:
    ranges: list[list[int]] = []
    for number in sorted(numbers):
        if ranges and ranges[-1][1] + 1 == number:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return ranges


def _read_history_event(session: Any, read: dict[str, Any], *, delivered: bool) -> dict[str, Any]:
    """Keep fetched coverage distinct from visible progress and recovery allowance."""
    requested = read["requested"]
    read["history"]["fetched_lines"].update(requested)
    event = {"path": read["path"], "content_sha256": read["version"], "kind": read["kind"],
             "start_line": min(requested) if requested else None,
             "end_line": max(requested) if requested else None,
             "new_line_count": 0,
             "fetched_new_line_count": len(read["fetched_new_lines"]),
             "projection_eligible": delivered, "delivered": False, "delivered_lines": [],
             "visible_line_ranges": _line_ranges(read.get("visible", set())),
             "missing_line_ranges": _line_ranges(read["missing"]),
             "unseen_line_ranges": _line_ranges(read["new_lines"])}
    if read.get("read_effort"):
        event["read_effort"] = dict(read["read_effort"])
    if read.get("targeted_recovery"):
        event["targeted_recovery"] = True
    if delivered and read["kind"] != "repair_recovery":
        event["_recovery_missing"] = sorted(read["missing"])
    return event


def _current_read_versions(session: Any, extra_paths: Iterable[str] = ()) -> dict[str, str]:
    """Snapshot identities without changing fetched or delivered history."""
    current: dict[str, str] = {}
    paths = set(session.file_read_history) | set(extra_paths)
    paths.update(source.path for step in getattr(session, 'steps', ())
                 for source in getattr(step.observation, 'applied_sources', ()))
    for relative in sorted(paths):
        try:
            with PathGuard.open_read_target(session.workspace, relative) as handle:
                hasher = hashlib.sha256()
                while chunk := handle.read(1024 * 1024):
                    hasher.update(chunk)
                digest = hasher.hexdigest()
        except (OSError, ValueError):
            digest = "unavailable"
        current[relative] = digest
    return current


def refresh_read_versions(session: Any, extra_paths: Iterable[str] = ()) -> dict[str, str]:
    """Invalidate fetched/delivered allowances when the actual file revision changes."""
    current = _current_read_versions(session, extra_paths)
    for relative, entry in list(session.file_read_history.items()):
        digest = current[relative]
        if digest == entry.get("version"):
            continue
        session.file_read_history[relative] = _version_read_history(session, relative, digest)
        session.file_read_lines.pop(relative, None)
        session.file_redundant_reads.pop(relative, None)
        if session.last_read_signature == relative:
            session.last_read_signature = ""
            session.last_read_lines.clear()
            session.consecutive_file_reads = session.consecutive_read_stalls = 0
    return current


def _observed_read_paths(step: Any) -> tuple[str, ...]:
    events = getattr(step.observation, "read_events", ()) or ()
    if events:
        return tuple(str(event["path"]) for event in events if event.get("path") and event.get("delivered"))
    return tuple(dict.fromkeys(str(path) for path in (getattr(step.action, "paths", ()) or (step.action.path,)) if path))


def _read_history_summary(session: Any, *, projected_reads: Mapping[int, str] | None = None, compact: bool = False) -> str:
    """Retain bounded source identities outside the text window, not invented visible text."""
    items = list(session.file_read_history.items())[-16:]
    visible_map = getattr(session, "file_read_lines", {}) or {}
    if projected_reads is not None:
        planned = _verified_projected_read_lines(session.steps, projected_reads)
        visible_map = {rel: planned.get((rel, history["version"]), set())
                       for rel, history in session.file_read_history.items()}
    rows = []
    has_any_omitted = False
    for rel, entry in items:
        if not entry["delivered"]:
            continue
        spans = _line_ranges(entry["lines"])
        span_text = ", ".join(f"{lo}-{hi}" for lo, hi in spans[:6]) or "(empty)"
        omitted = entry["lines"] - set(visible_map.get(rel, ()))
        has_any_omitted = has_any_omitted or bool(omitted)
        if compact:
            note = f"{len(omitted)} omitted" if omitted else "visible; do not re-read"
            rows.append(f"- {rel} @{entry['version'][:12]}: {span_text}; {note}.")
        else:
            note = (f" ({len(omitted)} previously read line(s) omitted from the current view)" if omitted
                    else " (currently visible in prompt; do not re-read)")
            rows.append(f"- {rel} @{entry['version'][:12]}: previously read lines {span_text}."
                        + (" Additional ranges retained." if len(spans) > 6 else "") + note)
    if not rows:
        return ""
    if not has_any_omitted:
        history_text = ("Read history (source identity and ranges; all listed lines are currently visible in the prompt "
                        "— do not re-read unchanged files):\n" + "\n".join(rows))
    else:
        guidance = ("\nMissing historical lines permit context recovery, not new exploration; "
                    "a separate finite paging budget applies. Only a fully visible requested range is a repeat.")
        history_text = "Read history (confirmed source ranges; current view may omit text):\n" + "\n".join(rows) + guidance
    if compact:
        return history_text
    if os.environ.get("ONECODE_SEMANTIC_SUMMARY") != "1":
        return history_text

    # This optional view carries no execution authority and never refreshes the
    # persistent read ledger, visible-line cache, recovery allowance, or budgets.
    from dataclasses import replace
    import io
    import tokenize

    from onecode.kernel.semantic_summary import format_summaries, summarize_source

    try:
        summary_budget = max(0, min(3000, int(os.environ.get("ONECODE_SEMANTIC_SUMMARY_MAX_CHARS", "3000"))))
    except ValueError:
        summary_budget = 3000
    if not summary_budget or not getattr(session, "workspace", None):
        return history_text
    all_steps = getattr(session, "steps", ())
    window_start = max(0, len(all_steps) - _RECENT_HISTORY_WINDOW)
    projected = projected_reads if projected_reads is not None else _build_merged_read_projection(
        all_steps, history_window_start=window_start, current_versions=_current_read_versions(session),
    )
    visible_lines: dict[str, dict[int, str]] = {}
    for rendered in projected.values():
        for rel, text in _split_batch_read_sections(rendered):
            visible_lines.setdefault(rel, {}).update(
                (int(match.group(1)), line[match.end():].removeprefix(" "))
                for line in text.splitlines() if (match := _NUMBERED_LINE_RE.match(line))
            )

    def signature_is_visible(rel: str, definition: Any) -> bool:
        lines = visible_lines.get(rel, {})
        snippet: list[str] = []
        for number in range(definition.start_line, definition.end_line + 1):
            if number not in lines:
                break
            snippet.append(lines[number])
        depth = 0
        try:
            for token in tokenize.generate_tokens(io.StringIO("\n".join(snippet)).readline):
                if token.type != tokenize.OP:
                    continue
                if token.string in {"(", "[", "{"}:
                    depth += 1
                elif token.string in {")", "]", "}"}:
                    depth -= 1
                elif token.string == ":" and depth == 0:
                    return True
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
        return False

    summaries = []
    for rel, entry in items:
        if not entry["delivered"] or not entry["lines"]:
            continue
        summary = summarize_source(session.workspace, rel)
        if not summary.content_sha256 or summary.content_sha256 != entry["version"]:
            continue
        if summary.status != "ok":
            # Unknown coverage is useful only for a completely observed file;
            # no unseen parse location or partial declarations are inferred.
            if summary.line_count is not None and all(
                line in entry["lines"] for line in range(1, summary.line_count + 1)
            ):
                summaries.append(summary)
            continue
        eligible = []
        eligible_names: set[str] = set()
        for definition in summary.signatures:
            parent, _, _ = definition.qualified_name.rpartition(".")
            if parent and parent not in eligible_names:
                continue
            # Conservatively require the whole original definition span,
            # including decorators and multiline arguments, to have been read.
            if all(line in entry["lines"] for line in range(definition.start_line, definition.end_line + 1)):
                eligible_names.add(definition.qualified_name)
                if not signature_is_visible(rel, definition):
                    eligible.append(definition)
        if eligible:
            summaries.append(replace(summary, signatures=tuple(eligible), coverage="read_definition_spans_only"))
    semantic_text = format_summaries(summaries, max_chars=summary_budget)
    return history_text + ("\n\n" + semantic_text if semantic_text else "")

def _src_prefix_hint(workspace: Path, path: str) -> str | None:
    if path.startswith("/") or ".." in Path(path).parts:
        return None
    if (workspace / path).is_file():
        return None
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized.startswith("src/"):
        return None
    alternative = normalized[4:]
    if alternative == "" or alternative.startswith("/") or ".." in Path(alternative).parts:
        return None
    if not (workspace / alternative).is_file():
        return None
    return (
        f"File '{path}' does not exist, but '{alternative}' exists in the workspace. "
        f"Did you mean '{alternative}'? Do not add a 'src/' prefix."
    )


def _missing_read_path_hint(workspace: Path, path: str) -> str | None:
    """Suggest the closest existing workspace file when read_file misses a path."""
    src_hint = _src_prefix_hint(workspace, path)
    if src_hint is not None:
        return src_hint
    if not path or path.startswith("/") or ".." in Path(path).parts:
        return None
    target_name = Path(path.replace("\\", "/")).name
    if not target_name:
        return None
    candidates: list[str] = []
    for candidate in sorted(workspace.rglob(target_name)):
        if not candidate.is_file():
            continue
        try:
            rel = candidate.relative_to(workspace).as_posix()
        except ValueError:
            continue
        if _is_internal_evidence_path(rel) or ".git/" in rel or rel.startswith(".git"):
            continue
        candidates.append(rel)
    if not candidates:
        return None
    if len(candidates) == 1:
        return (
            f"File '{path}' does not exist, but '{candidates[0]}' exists in the workspace. "
            f"Did you mean '{candidates[0]}'?"
        )
    return (
        f"File '{path}' does not exist. Matching workspace files: {', '.join(candidates[:5])}."
    )


_STRUCTURAL_SIG_LINE_RE = re.compile(
    r"^\s*\d+\s*\|\s*(?:@|class\b|def\b|async def\b|func\b|fn\b|pub\b|export\b|interface\b|type\b)"
)


_STEP_EXCERPT_RANGE_RE = re.compile(r"^##\s+.+?\(lines\s+(\d+)-(\d+)\s+of\s+\d+\)")


def _step_read_line_range(step: Any, *, char_limit: int | None = None) -> tuple[int, int] | None:
    text = step.observation.output or ""
    if char_limit is not None and len(text) > char_limit:
        clipped = _render_read_slot_content(
            text,
            is_latest=(char_limit > 4000),
            in_full=True,
            in_struct=False,
        )
        numbered = [int(m.group(1)) for ln in clipped.splitlines() if (m := re.match(r"^\s*(\d+)\s*\|", ln))]
        if numbered:
            return numbered[0], numbered[-1]
    m = _STEP_EXCERPT_RANGE_RE.match(text)
    if m:
        return int(m.group(1)), int(m.group(2))
    if isinstance(step.action.start_line, int) and isinstance(step.action.end_line, int):
        return step.action.start_line, step.action.end_line
    return None


def _ranges_mostly_disjoint(existing: list[tuple[int, int]], candidate: tuple[int, int]) -> bool:
    c_lo, c_hi = candidate
    span = max(1, c_hi - c_lo + 1)
    covered = sum(1 for ln in range(c_lo, c_hi + 1) if any(lo <= ln <= hi for lo, hi in existing))
    return (covered / span) < 0.5


def _classify_read_window_slots(recent_steps: Sequence[Any]) -> tuple[set[int], set[int]]:
    """Classify read_file steps in recent_steps into 4000-char full slots and structural overview slots.

    Short implementation reads (<= 2200 chars) render verbatim inside ``structural_1500`` without
    consuming one of the 2 long-file ``full_4000`` slots. The top 2 distinct long impl files
    (plus non-overlapping slices) get ``full_4000``, the next 2 distinct long files get
    ``structural_1500``, and recent 1 test file gets ``full_4000`` (2nd test gets ``structural_1500``).
    Redundant/overlapping older reads of the same file always collapse to 400 chars.
    """
    full_4000: set[int] = set()
    structural_1500: set[int] = set()
    seen_impl: list[str] = []
    seen_long_impl: list[str] = []
    seen_test: list[str] = []
    impl_ranges: dict[str, list[tuple[int, int]]] = {}
    test_ranges: dict[str, list[tuple[int, int]]] = {}

    for idx in range(len(recent_steps) - 1, -1, -1):
        step = recent_steps[idx]
        if step.action.action_type != "read_file" or not step.action.path or not step.observation.output:
            continue
        is_latest = idx == len(recent_steps) - 1
        if step.observation.status != "ok":
            if is_latest:
                full_4000.add(idx)
            continue
        rel = strip_relative_prefix(step.action.path)
        rng = _step_read_line_range(step, char_limit=(6000 if is_latest else 4000))
        is_short = len(step.observation.output) <= 2200
        if is_any_test_path(rel):
            if rel in seen_test:
                if (
                    seen_test.index(rel) == 0
                    and rng is not None
                    and test_ranges.get(rel)
                    and _ranges_mostly_disjoint(test_ranges[rel], rng)
                ):
                    full_4000.add(idx)
                    test_ranges[rel].append(rng)
                continue
            seen_test.append(rel)
            if rng is not None:
                test_ranges.setdefault(rel, []).append(rng)
            if len(seen_test) == 1:
                full_4000.add(idx)
            elif len(seen_test) == 2:
                structural_1500.add(idx)
        else:
            if rel in seen_impl:
                if (
                    rel in seen_long_impl
                    and seen_long_impl.index(rel) < 2
                    and rng is not None
                    and impl_ranges.get(rel)
                    and _ranges_mostly_disjoint(impl_ranges[rel], rng)
                ):
                    full_4000.add(idx)
                    impl_ranges[rel].append(rng)
                elif (
                    not is_short
                    and rel not in seen_long_impl
                    and len(seen_long_impl) < 2
                    and rng is not None
                    and impl_ranges.get(rel)
                    and _ranges_mostly_disjoint(impl_ranges[rel], rng)
                ):
                    seen_long_impl.append(rel)
                    full_4000.add(idx)
                    impl_ranges[rel].append(rng)
                elif is_short and seen_impl.index(rel) < 4 and rng is not None and impl_ranges.get(rel) and _ranges_mostly_disjoint(impl_ranges[rel], rng):
                    structural_1500.add(idx)
                    impl_ranges[rel].append(rng)
                continue
            seen_impl.append(rel)
            if rng is not None:
                impl_ranges.setdefault(rel, []).append(rng)
            if is_short:
                if len(seen_impl) <= 4:
                    structural_1500.add(idx)
            else:
                seen_long_impl.append(rel)
                if len(seen_long_impl) <= 2:
                    full_4000.add(idx)
                elif len(seen_long_impl) <= 4:
                    structural_1500.add(idx)
    return full_4000, structural_1500


def _render_structural_read_overview(output: str, limit: int = 2200) -> str:
    """Render a compact structural overview within ``limit`` chars preserving header and definitions."""
    if len(output) <= limit:
        return output
    lines = output.splitlines()
    if len(lines) <= 2:
        kept: list[str] = []
        used = 0
        for line in lines:
            need = len(line) + bool(kept)
            if used + need > limit:
                break
            kept.append(line)
            used += need
        return "\n".join(kept)

    footer = "\n  ... [structural overview]"
    budget = max(120, limit - len(footer) - 4)
    sig_indices = [i for i in range(1, len(lines)) if _STRUCTURAL_SIG_LINE_RE.match(lines[i])]
    priority: list[int] = [0, *sig_indices, *range(1, min(6, len(lines)))]
    for idx in sig_indices:
        if idx + 1 < len(lines):
            priority.append(idx + 1)
    priority.extend(range(len(lines)))

    selected: set[int] = set()
    used_chars = 0
    for idx in priority:
        if idx in selected:
            continue
        gap_cost = 4 if (idx > 0 and (idx - 1) not in selected) else 0
        need = len(lines[idx]) + 1 + gap_cost
        if selected and used_chars + need > budget:
            continue
        selected.add(idx)
        used_chars += need

    out_lines: list[str] = []
    prev_idx = -1
    for idx in sorted(selected):
        if prev_idx >= 0 and idx > prev_idx + 1:
            out_lines.append("  ...")
        out_lines.append(lines[idx])
        prev_idx = idx
    body = "\n".join(out_lines)
    if len(selected) < len(lines) or len(body) > limit:
        max_body = max(0, limit - len(footer))
        if len(body) > max_body:
            clipped = body[:max_body]
            if "\n" in clipped:
                clipped = clipped.rsplit("\n", 1)[0]
            body = clipped
        return f"{body}{footer}"
    return body


_RECENT_HISTORY_WINDOW = 8
_GLOBAL_READ_PROMPT_BUDGET = 15500
_SINGLE_SLICE_FULL_CAP = 6000
_STEP_EXCERPT_TOTAL_RE = re.compile(r"^##\s+.+?\(lines\s+\d+-\d+\s+of\s+(\d+)\)")
_BATCH_READ_HEADER_RE = re.compile(r"^##\s+(.+?)\s+\((?:merged\s+)?lines\s+\d+-\d+(?:,\s*\d+-\d+)*\s+of\s+(\d+)\)\s*$")
_NUMBERED_LINE_RE = re.compile(r"^\s*(\d+)\s*\|")


def _split_batch_read_sections(output: str) -> list[tuple[str, str]]:
    """Split a batch read_file output into ``(rel_path, section_text)`` pairs."""
    sections: list[tuple[str, str]] = []
    cur_rel = ""
    cur_lines: list[str] = []
    for line in output.splitlines():
        m = _BATCH_READ_HEADER_RE.match(line)
        if m:
            if cur_rel and cur_lines:
                sections.append((cur_rel, "\n".join(cur_lines)))
            cur_rel = strip_relative_prefix(m.group(1).strip())
            cur_lines = [line]
        elif cur_rel:
            cur_lines.append(line)
    if cur_rel and cur_lines:
        sections.append((cur_rel, "\n".join(cur_lines)))
    return sections


def _parse_numbered_excerpt(text: str, *, slice_cap: int = _SINGLE_SLICE_FULL_CAP) -> tuple[dict[int, str], int | None, bool]:
    """Parse complete fetched lines; apply display limits only after merging slices."""
    m_tot = _STEP_EXCERPT_TOTAL_RE.match(text)
    total_lines = int(m_tot.group(1)) if m_tot else None
    lines_by_no: dict[int, str] = {}
    for line in text.splitlines():
        match = _NUMBERED_LINE_RE.match(line)
        if match:
            lines_by_no[int(match.group(1))] = line
    return lines_by_no, total_lines, False


def _read_truncation_notice(last_line: int | None = None, total_lines: int | None = None) -> str:
    """Describe missing text without promising session-specific recovery eligibility."""
    detail = "lines omitted for prompt budget"
    if last_line is not None:
        total_note = f" of {total_lines}" if total_lines is not None else ""
        detail = f"truncated at line {last_line}{total_note}"
    return (f"\n  ... [{detail}; only if read history permits, "
            "request a single-file explicit range]")


def read_projection_limit_message(excerpt: str) -> str:
    """Do not propose line pagination when the indivisible source line cannot fit."""
    lines, _, _ = _parse_numbered_excerpt(excerpt)
    if lines and all(len(line) + 200 > _GLOBAL_READ_PROMPT_BUDGET for line in lines.values()):
        return ("A single source line exceeds the complete-line prompt budget; a smaller line range cannot expose it. "
                "Use a read-only command to inspect a bounded character slice or locate a relevant symbol; "
                "partial character output is not complete-line delivery evidence.")
    return "Fetched lines do not fit as complete new lines in the prompt budget; request a smaller targeted range."


def _clip_assembled_excerpt(
    header: str,
    body_lines: Sequence[str],
    total_lines: int | None,
    *,
    max_chars: int,
    prioritize_tail: bool,
    priority_lines: set[int] | None = None,
) -> str:
    """Legacy helper with the same fixed-marker, no-skip prefix contract."""
    limit = max(0, max_chars)
    marker = "\n[... omitted]"
    indexed = [(index, line) for index, line in enumerate(body_lines) if _NUMBERED_LINE_RE.match(line)]
    preferred = [(index, line) for index, line in indexed
                 if (match := _NUMBERED_LINE_RE.match(line)) and int(match.group(1)) in (priority_lines or set())]
    preferred_indices = {index for index, _ in preferred}
    ordered = (preferred + [(index, line) for index, line in indexed if index not in preferred_indices]
               if prioritize_tail else indexed)
    charged = len(header) + len(marker)
    selected: list[tuple[int, str]] = []
    for index, line in ordered:
        if charged + 1 + len(line) > limit:
            break
        selected.append((index, line))
        charged += 1 + len(line)
    if not selected:
        return ""
    return header + "\n" + "\n".join(line for _, line in sorted(selected)) + marker


def _format_merged_file_excerpt(
    rel_path: str,
    lines_by_no: dict[int, str],
    total_lines: int | None,
    *,
    last_slice_clipped: bool,
    max_chars: int | None = None,
    prioritize_tail: bool = False,
    priority_lines: set[int] | None = None,
) -> str:
    """Format deduplicated stitched line spans for a single file."""
    sorted_nums = sorted(lines_by_no)
    if not sorted_nums:
        return ""
    spans: list[tuple[int, int]] = []
    body_lines: list[str] = []
    prev_no: int | None = None
    span_start: int | None = None
    for no in sorted_nums:
        if prev_no is None:
            span_start = no
        elif no > prev_no + 1:
            assert span_start is not None
            spans.append((span_start, prev_no))
            body_lines.append(f"  ... [lines {prev_no + 1}-{no - 1} not read]")
            span_start = no
        body_lines.append(lines_by_no[no])
        prev_no = no
    if span_start is not None and prev_no is not None:
        spans.append((span_start, prev_no))

    span_desc = ", ".join(f"{lo}-{hi}" for lo, hi in spans)
    total_desc = str(total_lines) if total_lines is not None else str(sorted_nums[-1])
    header = (
        f"## {rel_path} (lines {span_desc} of {total_desc})"
        if len(spans) == 1
        else f"## {rel_path} (merged lines {span_desc} of {total_desc})"
    )
    assembled = header + "\n" + "\n".join(body_lines)
    if max_chars is not None and len(assembled) > max_chars:
        return _clip_assembled_excerpt(
            header, body_lines, total_lines, max_chars=max_chars, prioritize_tail=prioritize_tail,
            priority_lines=priority_lines,
        )
    if last_slice_clipped and (total_lines is None or sorted_nums[-1] < total_lines):
        return assembled + _read_truncation_notice(sorted_nums[-1], total_lines)
    return assembled


def _build_merged_read_projection(
    recent_steps: Sequence[Any], *, global_budget_chars: int = _GLOBAL_READ_PROMPT_BUDGET,
    history_window_start: int = 0, current_versions: Mapping[str, str] | None = None,
    fair_allocation: bool = True,
) -> dict[int, str]:
    """Compatibility entry for the immutable, capacity-independent source plan."""
    from onecode.kernel.terminal_source_view import capture_source_view, allocate_source_view

    snapshot = capture_source_view(recent_steps, current_versions, history_window_start=history_window_start)
    return dict(allocate_source_view(snapshot, global_budget_chars, include_notes=True).slots)


def build_truncation_record(
    *,
    truncated: bool,
    original_length: int,
    rendered_length: int,
    truncated_at_offset: int | None = None,
    last_line: int | None = None,
    total_lines: int | None = None,
    reason: str = "prompt_budget",
) -> dict[str, Any]:
    """Return structured truncation metadata so analysis never relies on text regexes."""
    return {
        "truncated": bool(truncated),
        "original_length": int(original_length),
        "rendered_length": int(rendered_length),
        "truncated_at_offset": truncated_at_offset,
        "last_line": last_line,
        "total_lines": total_lines,
        "reason": reason if truncated else "none",
    }


def render_read_slot_with_metadata(
    text: str,
    *,
    is_latest: bool,
    in_full: bool,
    in_struct: bool,
) -> tuple[str, dict[str, Any]]:
    """Render a read_file output slot and return both text and structured truncation metadata."""
    if in_full:
        limit = 6000 if is_latest else 4000
        if len(text) <= limit:
            return text, build_truncation_record(
                truncated=False,
                original_length=len(text),
                rendered_length=len(text),
            )
        cutoff = max(200, limit - 160)
        clipped = text[:cutoff]
        if "\n" in clipped:
            clipped = clipped.rsplit("\n", 1)[0]
        last_line: int | None = None
        for ln in reversed(clipped.splitlines()):
            m_ln = re.match(r"^\s*(\d+)\s*\|", ln)
            if m_ln:
                last_line = int(m_ln.group(1))
                break
        m_tot = _STEP_EXCERPT_TOTAL_RE.match(text)
        total_lines = int(m_tot.group(1)) if m_tot else None
        footer = _read_truncation_notice(last_line, total_lines)
        rendered = f"{clipped}{footer}"
        return rendered, build_truncation_record(
            truncated=True,
            original_length=len(text),
            rendered_length=len(rendered),
            truncated_at_offset=len(clipped),
            last_line=last_line,
            total_lines=total_lines,
            reason="prompt_read_slot_full_limit",
        )
    if in_struct:
        rendered = _render_structural_read_overview(text, limit=2200)
        return rendered, build_truncation_record(
            truncated=len(rendered) < len(text),
            original_length=len(text),
            rendered_length=len(rendered),
            truncated_at_offset=2200 if len(rendered) < len(text) else None,
            reason="prompt_read_slot_structural",
        )
    rendered = text[:400]
    return rendered, build_truncation_record(
        truncated=len(text) > 400,
        original_length=len(text),
        rendered_length=len(rendered),
        truncated_at_offset=400 if len(text) > 400 else None,
        reason="prompt_read_slot_compact_limit",
    )


def _render_read_slot_content(
    text: str,
    *,
    is_latest: bool,
    in_full: bool,
    in_struct: bool,
) -> str:
    """Render a read_file output slot with explicit truncation notices when clipped."""
    rendered, _ = render_read_slot_with_metadata(
        text, is_latest=is_latest, in_full=in_full, in_struct=in_struct,
    )
    return rendered


def _sync_visible_read_lines(session: Any, rel_path: str) -> None:
    """Use the last confirmed projection; speculative rendering is not visibility."""
    norm_rel = strip_relative_prefix(rel_path)
    visible = getattr(session, "_delivered_prompt_read_lines", None)
    if visible is None:
        return
    version = session.file_read_history.get(norm_rel, {}).get("version")
    visible_lines = visible.get((norm_rel, version), set())
    session.file_read_lines[norm_rel] = visible_lines
    if strip_relative_prefix(getattr(session, "last_read_signature", "")) == norm_rel:
        session.last_read_lines &= visible_lines


_COLLECTION_RETURN = re.compile(r"return\s+(?:\{|\[|set\(|list\()")


_SCALAR_RETURN = re.compile(r"""return\s+(?:'[^']*'|"[^"]*"|None|True|False|[A-Za-z_][A-Za-z0-9_]*)""")

def _patch_widens_return_to_collection(action: Any) -> bool:
    search = action.search_block
    replace = action.replace_block
    if not _COLLECTION_RETURN.search(replace) or _COLLECTION_RETURN.search(search):
        return False
    return _SCALAR_RETURN.search(search) is not None


def _patch_replaces_equality_with_membership(action: Any) -> bool:
    return "==" in action.search_block and " in " in action.replace_block


def _command_reports_missing_test(observation: Any) -> bool:
    if observation.exit_code == 4:
        return True
    text = f"{observation.stdout}\n{observation.stderr}".lower()
    return "no tests ran" in text


_IGNORED_ARTIFACT_DIRS = frozenset({
    ".onecode",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "node_modules",
})


def _is_internal_evidence_path(rel_path: str) -> bool:
    normalized = rel_path.strip().strip('"').replace("\\", "/").removeprefix("./").rstrip("/")
    if not normalized:
        return True
    parts = normalized.split("/")
    if any(part in _IGNORED_ARTIFACT_DIRS for part in parts):
        return True
    return normalized.endswith(".pyc")


def _git_status_lines(workspace: Path) -> frozenset[str]:
    try:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "status",
                "--porcelain",
                "--no-optional-locks",
            ],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return frozenset(line for line in proc.stdout.splitlines() if line.strip())
    except Exception:
        pass
    return frozenset()


def _session_has_modifications(
    workspace: Path,
    steps: Sequence[Any],
    initial_git_status: frozenset[str] | None = None,
) -> bool:
    if any(effective_mutation_paths(s) for s in effective_history_fields(steps)):
        return True
    baseline = initial_git_status or frozenset()
    for line in _git_status_lines(workspace):
        if line in baseline:
            continue
        target_rel = line[3:].strip()
        if " -> " in target_rel:
            target_rel = target_rel.split(" -> ", 1)[1].strip()
        if _is_internal_evidence_path(target_rel) or is_any_test_path(target_rel):
            continue
        return True
    return False


_RECOGNIZED_SOURCE_EXTENSIONS = (
    ".py", ".go", ".rs", ".ts", ".js", ".json", ".c", ".cpp", ".h"
)


def _collect_workspace_manifest_paths(
    workspace: Path,
    *,
    impl_limit: int = 16,
    test_limit: int = 6,
    scan_limit: int = 400,
) -> tuple[list[str], list[str]]:
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    manifest = bounded_workspace_manifest(workspace, impl_limit=impl_limit, test_limit=test_limit, scan_limit=scan_limit)
    return manifest["implementation"], manifest["tests"]


def _workspace_file_manifest(
    workspace: Path,
    modified_files: tuple[str, ...] | set[str] | list[str] = (),
) -> str:
    """Format a compact read-only workspace file manifest."""
    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    manifest = bounded_workspace_manifest(workspace)
    impl_files, test_files = manifest["implementation"], manifest["tests"]
    if not impl_files and not test_files and not manifest["scan_truncated"]:
        return ""
    details = manifest["file_details"]

    def _fmt(relative: str) -> str:
        info = details.get(relative)
        if not info:
            return relative
        count = str(info["lines"]) + ("+" if info["lines_truncated"] else "")
        return f"{relative}({count}L/{info['bytes']}B)"

    parts = [f"impl=[{', '.join(_fmt(p) for p in impl_files) or 'none'}]"]
    if test_files:
        parts.append(f"tests=[{', '.join(_fmt(p) for p in test_files)}]")
    if manifest["scan_truncated"]:
        parts.append("scan truncated; unlisted files and tests may exist")
    elif manifest["listing_truncated"]:
        parts.append("listing truncated")
    mod_sorted = sorted({strip_relative_prefix(str(p)) for p in modified_files if p})
    if mod_sorted:
        parts.append(f"modified=[{', '.join(mod_sorted)}]")
    heading = "Workspace Files"
    return f"{heading}: {'; '.join(parts)}"


def _detect_workspace_unittest_hint(workspace: Path) -> str:
    """Infer unittest only from explicit TestCase inheritance, never mock imports."""
    import ast

    from onecode.kernel.workspace_observation import bounded_workspace_manifest

    manifest = bounded_workspace_manifest(workspace, impl_limit=400, test_limit=16)
    if manifest['scan_truncated'] or manifest['listing_truncated']:
        return ""
    test_files = manifest['tests']
    saw_unittest = False
    for rel in test_files:
        if not rel.endswith(".py"):
            continue
        try:
            with PathGuard.open_read_target(workspace, rel) as handle:
                raw = handle.read(131073)
            if len(raw) > 131072:
                return ""
            tree = ast.parse(raw.decode("utf-8"))
        except (OSError, ValueError, UnicodeError, SyntaxError):
            return ""
        if any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
               for node in tree.body):
            return ""
        modules: set[str] = {"unittest"}
        bases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "pytest":
                        return ""
                    if alias.name == "unittest":
                        modules.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module == "pytest":
                    return ""
                if node.module == "unittest":
                    bases.update(alias.asname or alias.name for alias in node.names if alias.name == "TestCase")
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and any(
                isinstance(base, ast.Name) and base.id in bases or
                isinstance(base, ast.Attribute) and base.attr == "TestCase" and
                isinstance(base.value, ast.Name) and base.value.id in modules for base in node.bases
            ):
                saw_unittest = True
    if not saw_unittest:
        return ""
    return "python3 -m unittest discover -s tests" if (workspace / "tests").is_dir() else "python3 -m unittest discover"


def _last_applied_write_from_steps(steps: Sequence[Any]) -> Any | None:
    """Most recent write that landed, from a plain step list."""
    for step, fields in reversed(list(zip(steps, effective_history_fields(steps)))):
        if effective_mutation_paths(fields):
            return step
    return None


_TEST_CONTRACT_LINE_RE = re.compile(
    r"^\s*(?:assert\b|assert(?:_[A-Za-z_]\w*)?!?\s*\(|"
    r"(?:self\.|assert\.)assert\w*\s*\(|self\.fail\s*\(|"
    r"(?:with\s+)?pytest\.(?:raises|warns|fail)\s*\(|"
    r"(?:await\s+)?expect\s*\(|assert\.\w+\s*\(|"
    r"(?:t|b)\.(?:Errorf?|Fatalf?|FailNow|Fail)\s*\()"
)


def _has_verified_test_contract(
    steps: Sequence[Any],
    *,
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None = None,
) -> bool:
    """Whether limited test-contract evidence was delivered; never an acceptance verdict."""
    delivered_history = delivered_lines_by_version or {}
    # Keep current versions even when their delivery sets are empty: they
    # invalidate earlier content without rewriting per-action read events.
    latest_versions: dict[str, Any] = {path: version for path, version in delivered_history}
    for step in reversed(steps):
        observation = step.observation
        if step.action.action_type == "command":
            executed = tuple(getattr(observation, "executed_command", ()) or ())
            logical = tuple(getattr(observation, "logical_command", ()) or executed or step.action.command)
            if (
                observation.status in {"ok", "error"}
                and observation.exit_code is not None
                and not observation.reason
                and executed
                and _test_command_runner(logical) is not None
                and (observation.stdout.strip() or observation.stderr.strip())
                and not observation.stderr.strip().startswith("sandbox_required")
            ):
                counts = _parse_test_assertion_counts(
                    logical, observation.stdout, observation.stderr, observation.exit_code,
                )
                if counts is not None and counts[1] > 0:
                    return True
        if step.action.action_type != "read_file" and not getattr(step.observation, "read_events", ()):
            continue
        sections = dict(_split_batch_read_sections(observation.output or ""))
        for event in getattr(observation, "read_events", ()) or ():
            path = str(event.get("path") or "").removeprefix("./")
            if not is_any_test_path(path):
                continue
            version = event.get("content_sha256")
            latest_versions.setdefault(path, version)
            if version != latest_versions[path] or observation.status != "ok":
                continue
            delivered_lines = set(event.get("delivered_lines") or ()) if event.get("delivered") else set()
            delivered_lines.update(delivered_history.get((path, version), ()))
            for line in sections.get(path, "").splitlines():
                match = _NUMBERED_LINE_RE.match(line)
                if match and int(match.group(1)) in delivered_lines:
                    if _TEST_CONTRACT_LINE_RE.match(line[match.end():]):
                        return True
    return False


def _verified_finish_directive(steps: Sequence[Any], max_turns: int | None) -> str:
    final = max_turns is not None and len(steps) + 1 >= max_turns
    return ("Status Directive: " + (f"CRITICAL FINAL TURN (Turn {len(steps) + 1} of {max_turns}). " if final else "")
            + "Current-version target verification passed. Submit 'finish'" + (" NOW" if final else "")
            + " with the verified changes and any remaining limitations.")


def _broad_read_eviction_hint(steps: Sequence[Any]) -> str:
    if not steps:
        return ""
    latest = steps[-1]
    if getattr(latest.action, "action_type", None) != "read_file":
        return ""
    if getattr(latest.observation, "status", None) != "ok":
        return ""
    events = getattr(latest.observation, "read_events", ()) or ()
    pairs: list[tuple[Any, Any]] = [(ev.get("start_line"), ev.get("end_line")) for ev in events]
    if not pairs:
        pairs = [(getattr(latest.action, "start_line", None), getattr(latest.action, "end_line", None))]
    spans = [hi - lo + 1 for lo, hi in pairs if type(lo) is int and type(hi) is int and hi >= lo]
    if not spans:
        return ""
    if max(spans) > 32 or (len(spans) >= 2 and sum(spans) > 64):
        return (
            f" Your last read requested wide spans (up to {max(spans)} lines across {len(spans)} file(s)), "
            "which evicts earlier code and disqualifies <=32-line local retention. "
            "Inspect ONE target file in a <=32-line slice, then apply a targeted 'patch' immediately."
        )
    return ""


def _post_failure_convergence_hint(steps: Sequence[Any], failure: Any, max_turns: int | None) -> str:
    trailing_reads = 0
    for step in reversed(steps):
        if step is failure or getattr(step.action, "action_type", None) != "read_file":
            break
        trailing_reads += 1
    remaining_turns = (max_turns - len(steps)) if max_turns is not None else None
    if remaining_turns is not None and remaining_turns <= 1:
        return (" Do not spend the final turn re-reading files: apply your targeted 'patch' now "
                "or report remaining failures honestly with 'finish'.")
    if trailing_reads >= 2 and remaining_turns is not None and remaining_turns <= 3:
        return (f" You have spent {trailing_reads} consecutive turns reading without patching, "
                f"and only {remaining_turns} turns remain. Stop re-reading files already in view: "
                "apply a targeted 'patch' now and reserve at least 1 turn to re-run verification.")
    if trailing_reads >= 2:
        return (f" You have spent {trailing_reads} consecutive turns reading since the failure without patching. "
                "Stop re-reading files already in view and apply a targeted 'patch' next.")
    if remaining_turns is not None and remaining_turns <= 3:
        return (f" Only {remaining_turns} turns remain: apply a targeted 'patch' immediately "
                "and reserve at least 1 turn to re-run verification.")
    return ""


def _status_directive_post_edit(
    steps: Sequence[Any],
    *,
    max_turns: int | None,
    last_mod_idx: int,
    command_modified_files: list[str] | None,
    sandbox_denied: bool,
    pending_targets: Sequence[str],
    unavailable_runners: frozenset[str] | set[str],
    verification_current: bool = False,
    target_declared: bool = True,
    finish_runs_verifiers: bool = False,
    execution_scope: Any = "full_terminal",
) -> str:
    """Compute Status Directive after implementation edits have landed."""
    steps_after = steps[last_mod_idx + 1 :] if last_mod_idx >= 0 else []
    final_turn = max_turns is not None and len(steps) + 1 >= max_turns
    final_note = f"CRITICAL FINAL TURN (Turn {len(steps) + 1} of {max_turns}). " if final_turn else ""
    if verification_current:
        return _verified_finish_directive(steps, max_turns)
    # A failed operation may itself be the last physical mutation. Include that
    # boundary when checking failures rather than losing it in steps_after.
    failure = _post_edit_operation_failure(steps[max(0, last_mod_idx):])
    if failure is not None:
        obs = failure.observation
        if failure.action.action_type == "command" and obs.exit_code not in (None, 0):
            latest_cmd = next((s for s in reversed(steps_after) if s.action.action_type == "command"), None)
            if latest_cmd is None or latest_cmd is failure:
                detail = f"Your latest command exited with code {obs.exit_code}. "
            else:
                detail = f"An earlier post-edit command (Turn {failure.turn_index}) exited with code {obs.exit_code}. "
        else:
            detail = "The latest operation failed; its result does not establish acceptance. "
        convergence_hint = _post_failure_convergence_hint(steps, failure, max_turns)
        # A repair/closure directive owns the next action. Read-first advice is
        # useful during inspection but contradicts an immediate patch/finish.
        broad_hint = "" if convergence_hint else _broad_read_eviction_hint(steps)
        return (
            f"Status Directive: {final_note}{detail}Latest verification command failed or an operation remains unresolved. "
            "Inspect the failure output, adjust the implementation with 'patch' for targeted fixes. "
            "Then run verification tests on the current source version before finishing. "
            f"If the remaining budget cannot cover this, report the task as incomplete.{convergence_hint}{broad_hint}"
        )
    target_note = (
        f" Remaining pending contract targets: [{', '.join(pending_targets[:3])}]."
        if pending_targets
        else ""
    )

    eff_sandbox_denied = sandbox_denied or any(
        s.action.action_type == "command"
        and (s.observation.reason == "sandbox_required" or s.observation.stderr.strip().startswith("sandbox_required"))
        for s in steps
    )
    cmds_after = [s for s in steps_after if s.action.action_type == "command"]
    denied_after = [
        s
        for s in cmds_after
        if s.observation.reason == "sandbox_required" or s.observation.stderr.strip().startswith("sandbox_required")
    ]
    if (denied_after and len(denied_after) == len(cmds_after)) or (eff_sandbox_denied and not cmds_after):
        changed = _last_applied_write_from_steps(steps)
        target = changed.action.path if changed is not None else "the implementation file"
        mod_set = {path for s in effective_history_fields(steps) for path in effective_mutation_paths(s)}
        if command_modified_files:
            mod_set.update(strip_relative_prefix(p) for p in command_modified_files if p)
        inspected_unmod = sorted({
            strip_relative_prefix(path)
            for s in steps
            if s.action.action_type == "read_file" and s.observation.status == "ok"
            for path in _observed_read_paths(s)
            if not is_any_test_path(path) and strip_relative_prefix(path) not in mod_set
        })
        scope_note = ""
        if inspected_unmod:
            scope_note = (
                f" (modified so far: [{', '.join(sorted(mod_set))}]; "
                f"inspected but unmodified: [{', '.join(inspected_unmod[:6])}]; "
                "patch any remaining buggy modules before finishing)"
            )
        return (
            f"Status Directive: Your change to '{target}' has landed.{scope_note} Automated verification is "
            "impossible on this host (no sandbox), so no test result is available - that is an "
            "environment limit, not a failure of your patch. Do not retry 'command' and do not re-read "
            f"files you already patched cleanly.{target_note} Once all remaining targets are fixed, submit 'finish' now; "
            "the run will be recorded as completed but unverified."
        )

    if final_turn:
        if not target_declared:
            return (
                f"Status Directive: {final_note}No acceptance target was declared. "
                "Report the checks actually run and remaining limitations; any 'finish' remains unverified. "
                "Do not claim complete acceptance from a successful local command."
            )
        if finish_runs_verifiers:
            return (f"Status Directive: {final_note}Submit 'finish' to execute all declared acceptance verifiers "
                    "on the current revision. Any failure keeps the task incomplete.")
        return (
            f"Status Directive: {final_note}Current-version acceptance has not been established. "
            "Run the required verification if the remaining budget allows it. "
            "Otherwise report the task as incomplete; the turn budget does not establish acceptance."
        )

    if finish_runs_verifiers:
        return ("Status Directive: Submit 'finish' to execute all declared acceptance verifiers on the current revision. "
                "If a verifier fails, inspect its feedback and repair within the remaining budget.")
    if cmds_after:
        latest_cmd = cmds_after[-1]
        if latest_cmd.observation.exit_code == 0 and not _command_reports_missing_test(latest_cmd.observation):
            if _is_inspection_command(latest_cmd.action.command):
                runner_ex = (
                    "an explicitly selected available runner or permitted reproduction command"
                    if "pytest" in unavailable_runners
                    else "pytest, python -c"
                )
                return (
                    "Status Directive: Inspection command completed (exit code 0). "
                    "If you need to make further adjustments, apply them with 'patch' or 'write_file'. "
                    "Once changes are complete, run a verification test or reproduction command "
                    f"(e.g. {runner_ex}) to verify your fix before submitting 'finish'."
                )
            return (
                "Status Directive: Your latest command succeeded (exit code 0) after your changes. "
                "Confirm the declared acceptance checks passed on the current source version before submitting 'finish'. "
                "A successful command alone does not establish complete acceptance."
            )
        if is_unavailable_pytest_observation(latest_cmd):
            return (
                "Status Directive: The requested pytest runner is unavailable. No tests were verified. "
                "Keep the original diagnostic and explicitly choose an available validation method "
                "for the intended scope; a different runner is not automatically equivalent."
            )
        if latest_cmd.observation.exit_code is not None and latest_cmd.observation.exit_code != 0:
            return (
                f"Status Directive: Your latest command exited with code {latest_cmd.observation.exit_code}. "
                "Inspect the failure output, adjust the implementation with 'patch' for targeted fixes. "
                "Do not rewrite the entire file with 'write_file' if only a small targeted fix is needed. "
                "Then run verification tests to confirm your fix."
            )
    verify_phrase = (
        "with an explicitly selected available runner or permitted reproduction command"
        if "pytest" in unavailable_runners
        else "with 'command'"
    )
    late_note = ""
    if max_turns is not None and 2 <= max_turns - len(steps) <= 3:
        late_note = f" Only {max_turns - len(steps)} turns remain; run verification now."
    return (
        "Status Directive: You have already applied a code change. "
        f"Avoid redundant re-reading of the same file.{target_note} "
        f"Proceed to run verification tests {verify_phrase} on the current source version before finishing.{late_note}"
    )


def _post_edit_operation_failures(steps: Sequence[Any]) -> list[Any]:
    """Resolve only matching current-revision failures; mutation starts a new revision."""
    from onecode.kernel.verification_failure import (
        step_verification_run, success_resolves_failure, successful_restoration_boundary, valid_complete_run,
    )

    successful_commands: list[Any] = []
    unresolved: list[Any] = []
    for step, fields in reversed(list(zip(steps, effective_history_fields(steps)))):
        if step.action.action_type not in {"command", "patch", "write_file"}:
            continue
        obs = step.observation
        logical = tuple(getattr(obs, "logical_command", ()) or step.action.command)
        unknown_execution = obs.reason == "command_execution_error" and getattr(obs, "command_attempted", False)
        if step.action.action_type == "command" and _is_inspection_command(step.action.command) and not unknown_execution:
            if obs.status == "ok" and obs.exit_code == 0:
                successful_commands.append(step)
            continue
        unavailable = (obs.reason in {"sandbox_required", "tool_not_found",
                                     "scope_violation", "approval_required", "approval_denied"}
                       or (obs.reason == "command_execution_error" and not getattr(obs, "command_attempted", False))
                       or obs.stderr.strip().startswith("sandbox_required")
                       or (obs.exit_code in {4, 5} and _test_command_runner(logical) is not None))
        if (unavailable or is_unavailable_pytest_observation(step)) and not observed_mutation_paths(fields):
            continue
        if successful_restoration_boundary(step):
            break  # Regression alerts separately require the restored selection to be re-executed.
        if is_substantive_execution_failure(step):
            if step.action.action_type == "command" and any(success_resolves_failure(step, later) for later in successful_commands):
                continue
            unresolved.append(step)
            if effective_mutation_paths(fields):
                break
            continue
        if effective_mutation_paths(fields):
            break
        if step.action.action_type == "command" and obs.status == "ok" and obs.exit_code == 0:
            evidence = getattr(step, 'evidence', None) or {}
            run = step_verification_run(step)
            if 'verification_run' in evidence:
                if run is None or not valid_complete_run(run) or run.passed_ids != frozenset(run.collected_ids):
                    continue
            elif _test_command_runner(logical) is not None:
                counts = _parse_test_assertion_counts(logical, obs.stdout, obs.stderr, obs.exit_code)
                if not counts or counts[1] <= 0 or counts[0] != counts[1]:
                    continue
            successful_commands.append(step)
    return unresolved



def _post_edit_operation_failure(steps: Sequence[Any]) -> Any | None:
    """Preserve the acceptance gate's latest unresolved failure selection."""
    unresolved = _post_edit_operation_failures(steps)
    return unresolved[0] if unresolved else None


def _status_current_verification(session: Any) -> bool:
    """Project current verification facts; this helper never grants completion."""
    return session.goal_acceptance_passed()


def _collection_advice_reviewed(steps: Sequence[Any], index: int, action: Any,
                               delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None = None) -> bool:
    """A semantic hint expires after relevant review; it never requires syntax edits."""
    names = set(re.findall(r"\b(?:def|class)\s+(\w+)", action.search_block + "\n" + action.replace_block))
    module = Path(action.path).stem
    for step in steps[index + 1:]:
        obs = step.observation
        if obs.status != "ok":
            continue
        if step.action.action_type == "read_file" and action.path not in _observed_read_paths(step):
            # A bounded consumer excerpt is sufficient to discharge advice, not acceptance.
            sections = dict(_split_batch_read_sections(obs.output or ""))
            visible = []
            for event in obs.read_events:
                path, version = event.get('path', ''), event.get('content_sha256', '')
                lines = set(event.get('delivered_lines', ())) if event.get('delivered') else set()
                lines.update((delivered_lines_by_version or {}).get((path, version), ()))
                for line in sections.get(path, '').splitlines():
                    match = _NUMBERED_LINE_RE.match(line)
                    if match and int(match.group(1)) in lines:
                        visible.append(line[match.end():])
            text = '\n'.join(visible)
            if any(re.search(r"\b" + re.escape(name) + r"\b", text) for name in names | {module}):
                return True
        if step.action.action_type == "command" and obs.exit_code == 0 and obs.command_attempted:
            logical = obs.logical_command or step.action.command
            counts = _parse_test_assertion_counts(logical, obs.stdout, obs.stderr, obs.exit_code)
            mentions_affected = any(re.search(r"\b" + re.escape(name) + r"\b", ' '.join(logical))
                                    for name in names | {module})
            if mentions_affected and counts is not None and counts[1] > 0 and counts[0] == counts[1]:
                return True
    return False


def _pre_edit_urgency_note(reads_without_edit: int, step_count: int, max_turns: int | None) -> str:
    note = " Fix one file/failure at a time rather than holding all files in view at once."
    if reads_without_edit >= 6:
        note += " Continuing to read without patching risks hitting exploration_budget_exhausted."
    if max_turns is not None:
        rem = max_turns - step_count
        if rem <= 1:
            note += " CRITICAL FINAL TURN: do not re-read; apply a targeted 'patch' now or submit 'finish' honestly."
        elif rem <= 3:
            note += f" Only {rem} turns remain: apply a targeted 'patch' now and reserve at least 1 turn to verify."
        else:
            note += f" ({rem} turns remaining; patch first, then verify.)"
    return note


def _status_directive_pre_edit(
    steps: Sequence[Any],
    workspace: Path | None,
    *,
    pending_targets: Sequence[str],
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None = None,
    max_turns: int | None = None,
) -> str:
    """Advise from delivered reads since mutation, independently of exploration gates."""
    def delivered_read(s: Any) -> bool:
        if (s.action.action_type != "read_file" and not getattr(s.observation, "read_events", ())) or s.observation.status != "ok":
            return False
        events = getattr(s.observation, "read_events", ()) or ()
        if not events:
            return True  # Legacy observations have no read provenance.
        return any(
            event.get("delivered")
            and event.get("kind") in {
                "initial", "pagination", "changed_version", "context_recovery", "repair_recovery", "same_version_repeat",
            }
            and ("delivered_lines" not in event or bool(event["delivered_lines"]))
            for event in events
        )

    since_mutation: list[Any] = []
    for step in reversed(steps):
        measured = getattr(step.observation, "changed_paths", None)
        physical_change = bool(measured) if measured is not None else bool(effective_mutation_paths(step))
        if physical_change:
            break
        since_mutation.append(step)
    reads_without_edit = sum(1 for step in since_mutation if delivered_read(step))
    inspect_count = reads_without_edit + sum(
        1 for step in since_mutation
        if step.action.action_type == "command"
        and step.observation.status in {"ok", "error"}
        and bool(getattr(step.observation, "executed_command", ()))
    )
    if inspect_count < 2:
        return ""
    has_contract = _has_verified_test_contract(steps, delivered_lines_by_version=delivered_lines_by_version)
    if workspace is not None and not has_contract:
        _, test_files = _collect_workspace_manifest_paths(workspace, impl_limit=1, test_limit=6)
        if test_files:
            return (
                "Status Directive: Before editing implementation code, read the workspace test contract ("
                + ", ".join(test_files[:2])
                + ") with 'read_file' to obtain the relevant assertions, or run the tests for usable results. "
                "A requested path or an import/header alone does not establish the relevant constraints. "
                "If runner output cannot confirm them, inspect only the missing relevant test lines; "
                "this advisory does not change tool permissions."
            )
    target_note = (
        f" Next target file(s) to patch per test contracts: [{', '.join(pending_targets[:3])}]."
        if pending_targets
        else ""
    )
    if reads_without_edit >= 3:
        focus_target = pending_targets[0] if pending_targets else ""
        focus_note = (
            f" Lock onto single target '{focus_target}' now: patch its current implementation lines directly and run targeted verification."
            if focus_target
            else " Lock onto a single implementation target now: patch its current implementation lines and run targeted verification."
        )
        evidence_note = (
            "Test-contract evidence is available; check any remaining relevant constraints."
            if has_contract
            else "Usable test-contract evidence is not established; use the task requirements and verify explicitly."
        )
        urgency = _pre_edit_urgency_note(reads_without_edit, len(steps), max_turns)
        return (
            f"Status Directive: ACTION REQUIRED — {reads_without_edit} successful read/recovery turns "
            f"since the last source mutation. {evidence_note}"
            f"{focus_note} Stop scanning unrelated files.{urgency}{target_note}"
        )
    broad_hint = _broad_read_eviction_hint(steps)
    return (
        "Status Directive: "
        + ("Test-contract evidence is available. " if has_contract else "Initial inspection is underway. ")
        + "Check any remaining relevant constraints and current implementation lines, then apply a targeted 'patch'. "
        + f"Avoid redundant inspection.{broad_hint}{target_note}"
    )


def _completion_horizon_facts(
    steps: Sequence[Any], *, unavailable_runners: frozenset[str] | set[str],
    restoration_view: RestorationView | None,
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None,
) -> str:
    """Preserve diagnostic authority while selecting a shorter feasible action chain."""
    facts: list[str] = []
    boundary = -1
    if restoration_view is not None:
        for row in restoration_view.rows[:2]:
            facts.append(row.context() if row.restored else 'Restoration/current-revision relation is not established.')
        if restoration_view.rows:
            facts.append(f'{len(restoration_view.rows)} open regression identities remain in the regression block. '
                         'Reverification requires the same selection, cwd and environment; '
                         'all case IDs and reasons remain authoritative there. Restoration is not acceptance.')
        if restoration_view.restored_rows:
            boundary = max(row.restoration_index for row in restoration_view.restored_rows)
        if restoration_view.current_declared_failures:
            facts.append(f'Current declared verification failed for {len(restoration_view.current_declared_failures)} '
                         'verifier(s); retain their diagnostics and identities in the verification evidence.')
    failures = _post_edit_operation_failures(steps[boundary + 1:])
    for failure in failures[:1]:
        obs = failure.observation
        if failure.action.action_type == 'command' and obs.exit_code is not None:
            latest_command = next((s for s in reversed(steps) if s.action.action_type == 'command'), None)
            detail = (f'Your latest command exited with code {obs.exit_code}. ' if latest_command is failure else
                      f'An earlier post-edit command (Turn {failure.turn_index}) exited with code {obs.exit_code}. ')
            facts.append(detail + 'Its failure or incomplete evidence remains unresolved.')
        else:
            facts.append(f'Operation at Turn {failure.turn_index} remains unresolved: '
                         f'{failure.action.action_type}, reason={obs.reason or obs.status}.')
    if failures:
        facts.append(f'{len(failures)} unresolved operation(s); their bound diagnostics and verification identities '
                     'remain in the obligations/history blocks.')
        trailing_reads = 0
        for step in reversed(steps):
            if step is failures[0] or step.action.action_type != 'read_file':
                break
            trailing_reads += 1
        if trailing_reads >= 2:
            facts.append(f'{trailing_reads} consecutive turns reading have followed the unresolved failure without repair.')
    if unavailable_runners:
        facts.append('Unavailable runner(s): ' + ', '.join(sorted(unavailable_runners))
                     + '. Do not retry unavailable runners; a different check is not automatically equivalent.')
    if steps and steps[-1].action.action_type == 'command':
        last = steps[-1]
        logical = tuple(last.observation.logical_command or last.action.command)
        runner = _test_command_runner(logical)
        output = f'{last.observation.stdout}\n{last.observation.stderr}'.lower()
        if is_unavailable_pytest_observation(last):
            facts.append('The requested pytest runner is unavailable. No tests were verified.')
        elif runner is not None and ('no tests ran' in output
                or (runner in {'pytest', 'py.test'} and last.observation.exit_code == 5)
                or (runner == 'unittest' and 'ran 0 tests' in output)):
            facts.append('The latest test command produced no usable test results (zero collection); '
                         'this is not evidence of an implementation defect.')
        elif runner in {'pytest', 'py.test'} and last.observation.exit_code == 4:
            facts.append('The pytest invocation failed with exit code 4 before usable verification; '
                         'the invocation diagnostic does not establish a code defect.')
    if steps and steps[-1].observation.status in {'blocked', 'halted'}:
        facts.append(f'The latest action was {steps[-1].observation.status}: '
                     f'{steps[-1].observation.reason or "permission or execution restriction"}. '
                     'Existing scope, approval and action permissions remain binding; this advice grants no permission.')
    if not _has_verified_test_contract(steps, delivered_lines_by_version=delivered_lines_by_version):
        facts.append('Usable test-contract evidence is not established; do not guess a repair.')
    return ' '.join(facts)


def _completion_horizon_directive(
    steps: Sequence[Any], *, max_turns: int | None, verification_current: bool,
    target_declared: bool, finish_runs_verifiers: bool, execution_scope: Any,
    sandbox_denied: bool, unavailable_runners: frozenset[str] | set[str],
    current_modified_paths: Sequence[str] | None,
    restoration_view: RestorationView | None,
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None,
) -> str | None:
    """Advice only: command verification needs a later explicit finish action."""
    if max_turns is None or max_turns - len(steps) > 3:
        return None
    remaining = max_turns - len(steps)
    prefix = ('Status Directive: ' + (f'CRITICAL FINAL TURN (Turn {len(steps) + 1} of {max_turns}). '
              if remaining <= 1 else f'Only {remaining} turns remain. '))
    if getattr(execution_scope, 'value', execution_scope) == 'read_only':
        if remaining > 1:
            return None
        return (prefix + "Submit 'finish' with findings and remaining uncertainty. "
                'Do not modify files or run execution commands. Finishing does not certify unexecuted checks.')
    if verification_current:
        return _verified_finish_directive(steps, max_turns)
    facts = _completion_horizon_facts(steps, unavailable_runners=unavailable_runners,
        restoration_view=restoration_view, delivered_lines_by_version=delivered_lines_by_version)
    current_paths = None if current_modified_paths is None else set(current_modified_paths)
    last_mutation = max((i for i, fields in enumerate(effective_history_fields(steps))
        if observed_mutation_paths(fields) and (current_paths is None
            or current_paths.intersection(observed_mutation_paths(fields)))), default=-1)
    commands_after = [s for s in steps[last_mutation + 1:] if s.action.action_type == 'command']
    denied = lambda s: (s.observation.reason == 'sandbox_required'
                        or s.observation.stderr.strip().startswith('sandbox_required'))
    no_sandbox = (bool(commands_after) and all(denied(s) for s in commands_after)) or (
        not commands_after and (sandbox_denied or any(denied(s) for s in steps if s.action.action_type == 'command')))
    restored = bool(restoration_view and restoration_view.restored_rows)
    restoration_boundary = max((row.restoration_index for row in restoration_view.restored_rows), default=-1) if restoration_view else -1
    restoration_first = restored and not (restoration_view and restoration_view.current_declared_failures) and not (
        _post_edit_operation_failures(steps[restoration_boundary + 1:]))
    if no_sandbox:
        facts += ' Automated verification is unavailable on this host (no sandbox); do not retry commands. '
    if not target_declared:
        facts += (" No acceptance target was declared; any 'finish' remains unverified. "
                  'Successful local checks do not establish complete acceptance. ')
    if remaining <= 1:
        closure = ('There is no subsequent model turn to consume another read or verification result. '
                   'Do not spend the final turn re-reading files or starting a repair/verify sequence. ')
        if finish_runs_verifiers and not no_sandbox:
            closure += ("Submit 'finish' to execute all declared acceptance verifiers on the current revision; "
                        'any failure keeps the task incomplete. Report actual evidence, including unresolved obligations.')
        else:
            closure += ("Submit 'finish' with an honest incomplete/unverified report and remaining failures. "
                        'This is an explicit closeout attempt, not acceptance; existing finish checks may reject it.')
    elif no_sandbox:
        closure = ("Submit 'finish' with actual evidence and incomplete/unverified limitations; "
                   'do not claim success or invent an acceptance check to consume the remaining budget.')
    elif restoration_first:
        closure = (("Submit 'finish' to execute all declared acceptance verifiers" if finish_runs_verifiers
                    else "Run verification with 'command', then submit 'finish' after consuming its result")
                   + ' before making further repairs. Reverify the original identity with the same selection, cwd '
                     'and environment; restoration does not establish acceptance. '
                     'If this cannot fit, report incomplete work and preserve the open obligations.')
    elif not target_declared:
        repair = ("If a targeted repair is supported by the user requirements and available source, apply one 'patch' "
                  'and reserve two actions: ' if remaining == 3 else 'Reserve the remaining two actions: ')
        closure = (repair + "a permitted limited behavioral check, then submit 'finish' with the actual evidence "
                   'and unverified acceptance limitations. Do not invent an official acceptance target or guess '
                   'missing requirements. If the sequence cannot fit, report incomplete work.')
    elif finish_runs_verifiers:
        closure = ("If a targeted repair is already supported by available evidence, apply one 'patch', "
                   "then submit 'finish' to execute all declared acceptance verifiers. Otherwise submit 'finish' "
                   'on the current revision with actual limitations. Any failure keeps the task incomplete.')
    else:
        repair = ("If a targeted repair is already supported by available evidence, apply one 'patch' now and "
                  'reserve two actions: ' if remaining == 3 else 'The remaining two actions are: ')
        closure = (repair + "verification with 'command' on the current revision, then submit 'finish' "
                   'after consuming its result. If repair or missing evidence cannot fit this sequence, '
                   "submit 'finish' reporting incomplete work; do not assume acceptance. "
                   'Use the declared available verification and preserve original selection/identity requirements.')
    return (prefix + facts + ' ' + closure
            + ' Avoid redundant re-reading. The remaining budget and all action permissions are unchanged.')


def _status_directive(
    steps: Sequence[Any],
    workspace: Path | None = None,
    max_turns: int | None = None,
    *,
    command_modified_files: list[str] | None = None,
    last_command_mod_turn: int | None = None,
    initial_git_status: frozenset[str] | None = None,
    sandbox_denied: bool = False,
    pending_targets: Sequence[str] = (),
    unavailable_runners: frozenset[str] | set[str] = frozenset(),
    current_modified_paths: Sequence[str] | None = None,
    delivered_lines_by_version: Mapping[tuple[str, str], set[int]] | None = None,
    verification_current: bool = False,
    target_declared: bool = True,
    finish_runs_verifiers: bool = False,
    execution_scope: Any = "full_terminal",
    restoration_view: RestorationView | None = None,
) -> str:
    horizon = _completion_horizon_directive(steps, max_turns=max_turns,
        verification_current=verification_current, target_declared=target_declared,
        finish_runs_verifiers=finish_runs_verifiers, execution_scope=execution_scope,
        sandbox_denied=sandbox_denied, unavailable_runners=unavailable_runners,
        current_modified_paths=current_modified_paths,
        restoration_view=restoration_view, delivered_lines_by_version=delivered_lines_by_version)
    if horizon is not None:
        return horizon
    if getattr(execution_scope, "value", execution_scope) == "read_only":
        return ("Status Directive: Continue read-only inspection of relevant evidence, or submit 'finish' "
                "with findings and remaining uncertainty. Do not modify files or run execution commands.")
    if verification_current:
        return _verified_finish_directive(steps, max_turns)
    pending_membership = False
    applied_patch = False
    last_mod_idx = -1
    current_paths = None if current_modified_paths is None else set(current_modified_paths)
    for i, (step, fields) in enumerate(zip(steps, effective_history_fields(steps))):
        action = step.action
        physical_paths = set(observed_mutation_paths(fields))
        if not physical_paths or (current_paths is not None and not physical_paths.intersection(current_paths)):
            continue
        applied_patch = True
        last_mod_idx = i
        if effective_mutation_paths(fields) and _patch_widens_return_to_collection(action):
            pending_membership = not _collection_advice_reviewed(steps, i, action, delivered_lines_by_version)
        elif effective_mutation_paths(fields):
            pending_membership = False  # A later revision expires this old, advisory-only observation.
    if not applied_patch and workspace is not None:
        has_modifications = bool(current_paths) if current_paths is not None else bool(
            command_modified_files or _session_has_modifications(workspace, steps, initial_git_status)
        )
        if has_modifications:
            applied_patch = True
            for i, step in enumerate(steps):
                if last_command_mod_turn is not None and step.turn_index == last_command_mod_turn:
                    last_mod_idx = max(last_mod_idx, i)
                elif last_command_mod_turn is None and step.action.action_type == "command" and step.observation.status == "ok":
                    last_mod_idx = max(last_mod_idx, i)
    latest = steps[-1] if steps else None
    if latest is not None and latest.action.action_type == "command" and not observed_mutation_paths(latest):
        logical = tuple(getattr(latest.observation, "logical_command", ()) or latest.action.command)
        runner = _test_command_runner(logical)
        output = f"{latest.observation.stdout}\n{latest.observation.stderr}".lower()
        if is_unavailable_pytest_observation(latest):
            return (
                "Status Directive: The requested pytest runner is unavailable. No tests were verified. "
                "Keep the original diagnostic and explicitly choose an available validation method "
                "for the intended scope; a different runner is not automatically equivalent. "
                "Within current tool permissions, derive a minimal executable behavioral assertion "
                "from the public task requirements using an available tool; exercise the affected "
                "behavior against an explicit expected result. An import-only check is not behavioral "
                "validation. For each expected result, cite a short exact excerpt and its source "
                "from the public requirements or contract, and state the applicable boundary; "
                "do not invent a quote or treat a citation alone as proof. If the contract is unclear, "
                "report the uncertainty rather than enforce a guessed expectation. "
                "If a check fails, compare its expected result, setup and actual result with that "
                "contract before editing. Briefly identify whether the expectation, check setup, "
                "implementation, or an unresolved issue explains the failure. Change only the side "
                "supported by that evidence, then rerun the same contract check; change an expected "
                "result in your own unprotected check only when the public contract contradicts "
                "that expectation. "
                "Report the actual result and limited coverage. Do not change protected tests, "
                "force code to fit an unsupported expectation, or treat a self-authored check "
                "as the official acceptance test."
            )
        zero_collection = (
            "no tests ran" in output
            or (runner in {"pytest", "py.test"} and latest.observation.exit_code == 5)
            or (runner == "unittest" and "ran 0 tests" in output)
        )
        if runner is not None and zero_collection:
            return (
                "Status Directive: That test command produced no usable test results (zero collection). "
                "Check the requested test selection and available validation methods. "
                "This does not establish implementation correctness or a specific code defect; "
                "choose an explicit check within the current tool permissions."
            )
        if runner in {"pytest", "py.test"} and latest.observation.exit_code == 4:
            return (
                "Status Directive: The pytest invocation failed with exit code 4 before usable verification. "
                "Inspect the original diagnostic and correct the arguments or test selection as indicated; "
                "this result does not establish a code defect."
            )
    if restoration_view is not None and restoration_view.restored_rows and not sandbox_denied:
        boundary = max(row.restoration_index for row in restoration_view.restored_rows)
        # This boundary only scopes advice. Historical obligations and acceptance
        # still use their unchanged authority, including failures before a finish restore.
        if not _post_edit_operation_failures(steps[boundary + 1:]):
            return restoration_directive(restoration_view, steps=steps, max_turns=max_turns,
                                         finish_runs_verifiers=finish_runs_verifiers)
    if pending_membership and not verification_current and (max_turns is None or len(steps) < max_turns - 1) and _post_edit_operation_failure(steps) is None:
        return (
            "Status Directive: The applied patch changes a return expression to collection syntax. "
            "Check affected consumers against their required return contract before verification. "
            "Collection equality and element membership are not interchangeable; preserve the intended semantics."
        )
    if applied_patch:
        return _status_directive_post_edit(
            steps,
            max_turns=max_turns,
            last_mod_idx=last_mod_idx,
            command_modified_files=sorted(current_paths) if current_paths is not None else command_modified_files,
            sandbox_denied=sandbox_denied,
            pending_targets=pending_targets,
            unavailable_runners=unavailable_runners,
            verification_current=verification_current,
            target_declared=target_declared,
            finish_runs_verifiers=finish_runs_verifiers,
        )
    return _status_directive_pre_edit(
        steps, workspace, pending_targets=pending_targets,
        delivered_lines_by_version=delivered_lines_by_version,
        max_turns=max_turns,
    )


def _last_applied_write(session: Any) -> Any | None:
    """The most recent write that actually landed."""
    return _last_applied_write_from_steps(session.steps)


def _modified_paths_set(session: Any) -> set[str]:
    if hasattr(session, "_mutation_baselines"):
        return {strip_relative_prefix(p) for p in session._evidence_state.get("modified", set()) if p}
    return (
        {strip_relative_prefix(p) for p in session._evidence_state.get("modified", set()) if p}
        | {strip_relative_prefix(p) for p in session.command_modified_files if p}
        | {path for step in effective_history_fields(session.steps) for path in effective_mutation_paths(step)}
    )


_PYTEST_PASSED_RE = re.compile(r"\b(\d+)\s+passed\b")
_PYTEST_FAILED_RE = re.compile(r"\b(\d+)\s+(?:failed|errors?)\b")
_UNITTEST_BAD_RE = re.compile(r"\b(?:failures|errors)=(\d+)")
_PYTEST_COUNTS_RE = re.compile(r"\b(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b")
_UNITTEST_RAN_RE = re.compile(r"^\s*Ran\s+(\d+)\s+tests?\b", re.MULTILINE)
_UNITTEST_SUMMARY_RE = re.compile(r"^\s*(OK|FAILED)(?:\s*\(([^\n]*)\))?\s*$", re.MULTILINE)
_UNITTEST_NONPASS_RE = re.compile(r"(?:failures|errors|skipped|expected failures|unexpected successes)=(\d+)")
_TEST_RUNNER_TOKENS = frozenset({"pytest", "py.test", "unittest", "nosetests", "jest", "vitest"})


_DIM_ADVISORY_NAMES = (
    "AST syntax validity (q0)",
    "test assertions (q1)",
    "patch locality (q2)",
    "turn budget headroom (q3)",
    "sandbox boundary (q4)",
    "goal completion (q5)",
)


def _test_command_runner(command: tuple[str, ...]) -> str | None:
    """Recognize runner argv positions, never words embedded in script strings."""
    if not command:
        return None
    head = Path(command[0]).name.lower()
    if head in _TEST_RUNNER_TOKENS:
        return head
    if head in {"go", "cargo", "npm"} and command[1:2] == ("test",):
        return head
    if not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", head):
        return None
    args = list(command[1:])
    while args and args[0] in {"-B", "-I", "-P", "-u"}:
        args.pop(0)
    if len(args) >= 2 and args[0] == "-m" and args[1] in _TEST_RUNNER_TOKENS:
        return args[1]
    return None


_CONSTANT_CALL_BUILTINS = frozenset({
    "bool", "int", "float", "str", "len", "list", "tuple", "set", "dict", "abs", "min", "max", "sum",
})


def _is_constant_ast_expr(expr: Any, *, bound_constants: frozenset[str] = frozenset()) -> bool:
    """Return True if expr is constructed solely from literals, bound constants, and pure operators."""
    import ast

    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.Name):
        return expr.id in bound_constants
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant_ast_expr(elt, bound_constants=bound_constants) for elt in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(
            k is not None
            and _is_constant_ast_expr(k, bound_constants=bound_constants)
            and _is_constant_ast_expr(v, bound_constants=bound_constants)
            for k, v in zip(expr.keys, expr.values, strict=True)
        )
    if isinstance(expr, ast.UnaryOp):
        return _is_constant_ast_expr(expr.operand, bound_constants=bound_constants)
    if isinstance(expr, ast.BinOp):
        return (
            _is_constant_ast_expr(expr.left, bound_constants=bound_constants)
            and _is_constant_ast_expr(expr.right, bound_constants=bound_constants)
        )
    if isinstance(expr, ast.BoolOp):
        return all(_is_constant_ast_expr(val, bound_constants=bound_constants) for val in expr.values)
    if isinstance(expr, ast.Compare):
        return (
            _is_constant_ast_expr(expr.left, bound_constants=bound_constants)
            and all(_is_constant_ast_expr(comp, bound_constants=bound_constants) for comp in expr.comparators)
        )
    if isinstance(expr, ast.IfExp):
        return (
            _is_constant_ast_expr(expr.test, bound_constants=bound_constants)
            and _is_constant_ast_expr(expr.body, bound_constants=bound_constants)
            and _is_constant_ast_expr(expr.orelse, bound_constants=bound_constants)
        )
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in _CONSTANT_CALL_BUILTINS:
        return (
            all(_is_constant_ast_expr(arg, bound_constants=bound_constants) for arg in expr.args)
            and all(kw.arg is not None and _is_constant_ast_expr(kw.value, bound_constants=bound_constants) for kw in expr.keywords)
        )
    return False


def _is_tautological_assert_node(node: Any, *, bound_constants: frozenset[str] = frozenset()) -> bool:
    """Return True when an ast.Assert checks only truthy constants, containers, reflexive names, or constant ops."""
    import ast

    test = node.test
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, (ast.Tuple, ast.List, ast.Set)):
        return len(test.elts) > 0
    if isinstance(test, ast.Dict):
        return len(test.keys) > 0
    if (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and len(test.ops) == 1
        and isinstance(test.ops[0], (ast.Eq, ast.Is, ast.LtE, ast.GtE))
        and isinstance(test.comparators[0], ast.Name)
        and test.left.id == test.comparators[0].id
    ):
        return True
    return _is_constant_ast_expr(test, bound_constants=bound_constants)


def _has_inline_python_assert(command: tuple[str, ...]) -> bool:
    import ast

    if not command or not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", Path(command[0]).name.lower()):
        return False
    args = list(command[1:])
    while args and args[0] in {"-B", "-I", "-P", "-u"}:
        args.pop(0)
    if len(args) != 2 or args[0] != "-c":
        return False
    try:
        tree = ast.parse(args[1])
    except SyntaxError:
        return False
    # Reject constant/tautological asserts (`assert True`, `assert 2 + 2 == 4`, `assert [1]`,
    # `x = 1; assert x == 1`) while keeping real runtime checks (`assert solve() == 42`) and `assert False`.
    bound_constants: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target_name = stmt.targets[0].id
            if _is_constant_ast_expr(stmt.value, bound_constants=frozenset(bound_constants)):
                bound_constants.add(target_name)
            else:
                bound_constants.discard(target_name)
        elif isinstance(stmt, ast.Assert) and not _is_tautological_assert_node(
            stmt, bound_constants=frozenset(bound_constants)
        ):
            return True
    return False


def _is_test_command(command: tuple[str, ...]) -> bool:
    """Recognize a runner invocation or a direct inline Python assertion."""
    return _test_command_runner(command) is not None or _has_inline_python_assert(command)


def _parse_test_assertion_counts(
    command: tuple[str, ...],
    stdout: str,
    stderr: str,
    exit_code: int | None,
) -> tuple[int, int] | None:
    """Return observed pass/total counts, preserving zero and unknown outcomes."""
    if exit_code is None or not _is_test_command(command):
        return None
    runner = _test_command_runner(command)
    if runner is None:
        return (1, 1) if exit_code == 0 else (0, 1)
    text = f"{stdout}\n{stderr}"
    if exit_code == 0 and re.search(r"^\s*(?:FAIL:|ERROR:|FAILED\s|ERROR\s)", text, re.MULTILINE):
        return None
    if runner == "unittest":
        from onecode.kernel.verifier import parse_unittest_assertion_counts

        return parse_unittest_assertion_counts(stdout, stderr, exit_code)
    if runner in {"cargo", "go", "npm"}:
        from onecode.kernel.runner_counts import parse_native_test_counts

        return parse_native_test_counts(runner, stdout, stderr, exit_code)
    if runner in {"pytest", "py.test"}:
        summaries = [line for line in text.splitlines()
                     if re.match(r"^\s*=*\s*\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b", line)]
        if len(summaries) != 1:
            return None
        counts = _PYTEST_COUNTS_RE.findall(summaries[0])
        passed = sum(int(n) for n, status in counts if status == "passed")
        total = sum(int(n) for n, status in counts if status != "deselected")
        failed = sum(int(n) for n, status in counts if status in {"failed", "error", "errors", "xpassed"})
        if (exit_code != 0 and failed == 0) or (exit_code == 0 and failed > 0):
            return None
        return passed, total
    return None

_DEDUP_SINGLETON_FAMILIES = frozenset({
    "Oscillation Alert",
    "Degenerate Loop Rejection",
    "Deterministic Causality Enforcement",
    "Stagnation",
    "Cross-Module Coupling Alert",
    "Public Contract Alert",
    "Phase Alignment Drift Alert",
    "Causal Origin",
})


def _deduplicate_advisories(advisories: Sequence[str]) -> list[str]:
    """Deduplicate identical and redundant singleton-family advisories preserving first-seen order."""
    out: list[str] = []
    seen_exact: set[str] = set()
    seen_families: set[str] = set()
    for raw in advisories:
        norm = " ".join(str(raw).split())
        if not norm or norm in seen_exact:
            continue
        family = norm.split("(", 1)[0].split(":", 1)[0].strip()
        if family in _DEDUP_SINGLETON_FAMILIES:
            if family in seen_families:
                continue
            seen_families.add(family)
        seen_exact.add(norm)
        out.append(str(raw).strip())
    return out

_RULE_TELEMETRY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("Stagnation", "stagnation"),
    ("Oscillation", "oscillation"),
    ("Degenerate Loop Rejection", "degenerate_loop_rejection"),
    ("Deterministic Causality Enforcement", "degenerate_loop_rejection"),
    ("Cross-Module Coupling Alert", "cross_module_coupling"),
    ("Public Contract Alert", "public_contract_alert"),
    ("Phase Alignment Drift Alert", "phase_alignment_drift"),
    ("Overwrite Alert", "overwrite_guard"),
    ("Line Dynamics (", "line_dynamics"),
    ("Pattern Breaking", "pattern_breaking"),
    ("Relief", "relief"),
    ("Topology ", "topology_fallback"),
    ("Hard Gate", "hard_gate"),
    ("Repeated-Edit", "repeated_edit"),
    ("Causal Origin", "causal_origin"),
    ("Post-Initial Focus", "phase_focus"),
    ("Dual Alert", "dual_alert"),
)


def _classify_advisory_rule_keys(advisories: Sequence[str], directive: str = "") -> list[str]:
    """Map emitted prompt advisories and directives to canonical telemetry rule keys."""
    keys: list[str] = []
    seen: set[str] = set()
    for adv in advisories:
        for marker, rule_key in _RULE_TELEMETRY_PATTERNS:
            if marker in adv and rule_key not in seen:
                seen.add(rule_key)
                keys.append(rule_key)
    if directive:
        if (
            "Next target file(s) to patch" in directive
            or "Remaining pending contract targets" in directive
        ) and "contract_next_target" not in seen:
            seen.add("contract_next_target")
            keys.append("contract_next_target")
        if "ACTION REQUIRED" in directive and "read_to_patch_nudge" not in seen:
            seen.add("read_to_patch_nudge")
            keys.append("read_to_patch_nudge")
        if "read the workspace test contract" in directive and "test_contract_first" not in seen:
            seen.add("test_contract_first")
            keys.append("test_contract_first")
    return keys

def resolve_adaptive_turn_budget(
    workspace: Path,
    requested_max_turns: int,
    *,
    auto_expand: bool | None = None,
) -> int:
    """Scale initial turns only under explicit caller or environment opt-in."""
    base = max(1, int(requested_max_turns))
    if auto_expand is None and base < 10:
        return base
    expand = (
        os.environ.get("ONECODE_ADAPTIVE_TURN_BUDGET", "0").strip() == "1"
        if auto_expand is None
        else bool(auto_expand)
    )
    if not expand:
        return base
    env = compute_terminal_workload_envelope(workspace)
    rec = int(env.get("recommended_min_turns", base))
    return max(base, min(24, rec))


_L2_ADVISORY_SPLIT_RE = re.compile(r"$^")
_L2_FLAVOR_PREFIXES: tuple[str, ...] = ()
_MINIMAL_L1_KEEP_MARKERS: tuple[str, ...] = ()


def _filter_comp_directive_for_prompt(
    directive: str,
    *,
    substantive_error: bool,
    density: str,
    has_behavioral_hazard: bool | None = None,
) -> str:
    """Filter L2 auxiliary advisory clauses out of prompt directives when density != 'full'."""
    text = directive.strip()
    if not text or density == "full":
        return text
    beh = substantive_error if has_behavioral_hazard is None else bool(has_behavioral_hazard)
    clauses = [c.strip() for c in _L2_ADVISORY_SPLIT_RE.split(text) if c.strip()]
    kept: list[str] = []
    for clause in clauses:
        if any(clause.startswith(pfx) for pfx in _L2_FLAVOR_PREFIXES):
            if density == "compact" and substantive_error:
                kept.append(clause)
            continue
        if clause.startswith("State Transition ") and (not substantive_error or density == "minimal"):
            continue
        if (clause.startswith("Pattern Breaking ") or clause.startswith("Relief ")) and not beh:
            continue
        kept.append(clause)
    return " ".join(kept)

def _collect_operation_facts(latest: dict[str, Any], latest_step: Any | None) -> list[str]:
    """Physical failures and executed rollback remain visible in every projection mode."""
    parts: list[str] = []
    if latest_step is not None:
        obs = latest_step.observation
        if obs.status != "ok":
            reason = str(obs.reason or obs.stderr or obs.status).splitlines()[0][:240]
            parts.append(
                f"Operation Error ({latest_step.action.action_type} · {reason}): "
                "Inspect the operation result before retrying."
            )
    rollback = latest.get("hard_gate_rollback")
    if isinstance(rollback, dict) and rollback.get("triggered"):
        reverted = [*(rollback.get("restored_files") or ()), *(rollback.get("removed_files") or ())]
        parts.append(
            f"Rollback Executed: reverted [{', '.join(map(str, reverted)) or 'none'}]; "
            "previous verification evidence for these files no longer applies."
        )
    return parts


def _collect_evidence_advisories(session: Any, latest_step: Any | None) -> list[str]:
    """Render observed rule results as structured engineering advisories.

    These are projections of the existing predicates, not a second decision
    surface: permissions, state transitions and execution remain unchanged.
    """
    parts: list[str] = []
    if latest_step is not None:
        signals = progress_signals(
            session.steps[:-1], latest_step.action.action_type,
            current_step=latest_step, current_command=latest_step.action.command,
            current_path=latest_step.action.path, sandbox_denied=session.sandbox_denied,
        )
        if signals.verification_needed:
            parts.append(
                f"Verification Needed: {signals.consecutive_mutations} consecutive observed "
                "workspace mutations without intervening verification. Inspect changed contracts "
                "if execution is unavailable; otherwise verify before further edits."
            )
        if signals.identical_commands or signals.repeated_reads:
            parts.append(
                "Repeated Inspection: the existing repetition rule detected unchanged work. "
                "Use the operation result and currently visible source to choose a targeted next step; "
                "obtain missing necessary text before editing."
            )
    if session.signature_drifts:
        summary = "; ".join(f"{path} [{', '.join(changes)}]" for path, changes in sorted(session.signature_drifts.items()))
        parts.append(f"Public Contract Changed: {summary}. Check callers and restore unintended signature changes.")
    broken = getattr(session, "broken_exports", {})
    if isinstance(broken, dict):
        missing = [f"{path}: {', '.join(names[:2])}" for path, names in sorted(broken.items()) if names]
        if missing:
            parts.append(f"Missing Exports: {'; '.join(missing[:3])}. Restore or alias required exports before finishing.")
    return parts


def _collect_execution_advisories(
    session: Any,
    latest: dict[str, Any],
    latest_step: Any | None,
    *,
    pending_targets: Sequence[str] = (),
) -> list[str]:
    """Collect neutral execution advisories in deterministic order."""
    del pending_targets
    facts = _collect_operation_facts(latest, latest_step)
    mode = get_governance_mode()
    if mode == "off":
        return facts
    parts: list[str] = [*facts, *_collect_evidence_advisories(session, latest_step)]
    if mode == "full":
        if (
            latest_step is not None
            and latest_step.action.action_type == "write_file"
            and latest_step.observation.status == "ok"
            and (latest_step.action.path or "") in session.existed_before_write
        ):
            parts.append(
                f"Overwrite Alert: Full-file 'write_file' overwrote existing file "
                f"'{latest_step.action.path}'. Prefer targeted 'patch' to preserve invariants."
            )
        ld = latest.get("line_dynamics") if isinstance(latest, dict) else None
        if session._pending_regime_shift_recheck and not session.sandbox_denied:
            parts.append("State Transition Check: k >= 4 changed bits detected; run verification before finishing.")
        elif isinstance(ld, dict) and ld.get("effective_escalation") == "conservative_inspect":
            parts.append("State Alignment Check: inspect modified diff and verify before finishing.")
    return _deduplicate_advisories(parts)


def _spatial_dynamics_directive(session: Any) -> str:
    """Generate a gated closed-loop spatial advisory from 6D/12D task potential dynamics and Cl(6,0) spinors."""
    if not is_governance_enabled():
        return ""
    from onecode.kernel.clifford_algebra import (
        compute_trivector_entanglement,
        synthesize_spinor_decoupling_rotor,
    )
    from onecode.kernel.hypercube_vector import StateVector6D, is_high_dim_enabled

    if not is_high_dim_enabled() or not session.spatial_trajectory:
        return ""

    latest = session.spatial_trajectory[-1]
    coords = latest["coords"]

    # Spatial counts describe local progress; completion requires the current declared target.
    latest_step = session.steps[-1] if session.steps else None
    has_modified = not session.require_modification or bool(_modified_paths_set(session))
    if latest_step and latest_step.observation.status == "ok" and has_modified:
        act = latest_step.action
        if (act.action_type == "command" and latest_step.observation.exit_code == 0
                and coords[1] >= 1.0 and coords[0] >= 0.0):
            target_passed = getattr(session, "target_verification_passed", None)
            if callable(target_passed) and target_passed():
                return (
                    "Spatial Dynamics Advisory: The declared target verification passed on the current source version "
                    "with valid syntax. Submit the result and converge immediately with action_type='finish'."
                )

    vec = StateVector6D(
        coords[0],
        coords[1],
        coords[2],
        coords[3],
        coords[4],
        coords[5],
        confidence=latest.get("confidence", (1.0, 1.0, 1.0, 1.0, 1.0, 1.0)),
    )
    grad = vec.task_gradient()
    dims: tuple[int, ...] = (0, 2, 3, 4, 5) if session.sandbox_denied else (0, 1, 2, 3, 4, 5)
    best_dim = max(dims, key=lambda i: -grad[i])

    # 2. Phase-space angular momentum, 2D precession oscillation & Cl(6,0) Grade-3 trivector entanglement
    parts: list[str] = []
    if len(session.spatial_trajectory) >= 3:
        c_now = session.spatial_trajectory[-1]["coords"]
        c_prev = session.spatial_trajectory[-2]["coords"]
        c_prev2 = session.spatial_trajectory[-3]["coords"]
        p_now = [(c_now[k] - c_prev[k]) for k in range(6)]
        p_prev = [(c_prev[k] - c_prev2[k]) for k in range(6)]
        for (i, j) in ((0, 1), (1, 2)):
            l_ij = c_now[i] * p_now[j] - c_now[j] * p_now[i]
            reversal = (p_now[i] * p_prev[i] < -0.05) or (p_now[j] * p_prev[j] < -0.05)
            if abs(l_ij) > 0.35 and reversal:
                parts.append(
                    f"Spatial Dynamics Advisory: Precessional oscillation detected between {_DIM_ADVISORY_NAMES[i]} "
                    f"and {_DIM_ADVISORY_NAMES[j]} (|L_{{{i}{j}}}|={abs(l_ij):.2f}). Apply orthogonal damping: "
                    f"freeze edits on {_DIM_ADVISORY_NAMES[j]} and focus strictly on resolving {_DIM_ADVISORY_NAMES[i]}."
                )
                break

        tri = compute_trivector_entanglement(c_now, p_now, p_prev)
        if tri["is_entangled"]:
            dom_dims = tri["dominant_dims"]
            worst_axis = max(dom_dims, key=lambda idx: 1.0 - c_now[idx])
            cand_dims = [d for d in dom_dims if not session.sandbox_denied or d != 1] or list(dom_dims)
            best_axis = max(cand_dims, key=lambda idx: -grad[idx])
            if best_axis == worst_axis:
                best_axis = best_dim if best_dim != worst_axis else (worst_axis + 1) % 6
            rotor_info = synthesize_spinor_decoupling_rotor(c_now, best_axis=best_axis, worst_axis=worst_axis)
            parts.append(str(rotor_info["advisory"]))

        has_orbital_alert = bool(parts)
    else:
        has_orbital_alert = False

    if not has_orbital_alert:
        energies = [entry["task_energy"] for entry in session.spatial_trajectory[-3:]]
        plateaued = len(energies) >= 2 and energies[-1] >= energies[-2]
        low_headroom = coords[3] <= -0.5

        # -grad[i] is steepest descent direction toward goal vertex (+1,...,+1)
        if plateaued:
            parts.append(
                f"Spatial Dynamics Advisory: Task potential stalled across the last {len(energies)} turns "
                f"(V_task={energies[-1]:.2f}). Highest-leverage improvement axis: {_DIM_ADVISORY_NAMES[best_dim]}."
            )
        if low_headroom:
            if session.sandbox_denied:
                parts.append(
                    "Budget headroom is below 25%; prioritize reviewing current edits statically and converging to 'finish'."
                )
            else:
                parts.append(
                    "Budget headroom is below 25%; prioritize verifying current edits and converging to 'finish'."
                )

    return " ".join(parts)


def _count_workspace_impl_files_bounded(workspace: Path, limit: int = 2000) -> int:
    """Count non-test implementation files in workspace up to a bounded cap."""
    return len(iter_workspace_impl_files(workspace, limit=limit))


"""Read-window folding, delivery receipts, history versioning, and merged read projections."""
from __future__ import annotations

import hashlib
import os
import re

from collections.abc import (
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import (
    dataclass,
    replace,
)
from onecode.kernel.path_guard import (
    PathGuard,
    PathGuardError,
)
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.symbol_locator import is_any_test_path
from pathlib import Path
from types import SimpleNamespace
from typing import Any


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

MAX_SINGLE_READ_FILE_BYTES = 4 * 1024 * 1024


def _read_file_snapshot(
    target: Path,
    path: str,
    start_line: int | None,
    end_line: int | None,
    *,
    workspace_root: Path | None = None,
) -> tuple[int, int, int, str, str]:
    """Bind text, range and content identity to one filesystem read."""
    if workspace_root is not None:
        with PathGuard.open_contained(target, workspace_root) as handle:
            raw = handle.read(MAX_SINGLE_READ_FILE_BYTES + 1)
    else:
        raw = target.read_bytes()
    if len(raw) > MAX_SINGLE_READ_FILE_BYTES:
        raise ValueError(f"file exceeds {MAX_SINGLE_READ_FILE_BYTES} byte read limit")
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

def commit_prompt_delivery(session: Any, prompt: str, *, wire_body_sha256: str | None = None, refresh_versions: Any | None = None) -> bool:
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
    current_versions = (refresh_versions or refresh_read_versions)(session, extra_paths=(path for path, _, _ in receipt.visible))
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

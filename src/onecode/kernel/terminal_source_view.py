"""Immutable source snapshots and deterministic complete-line prefix allocation.

Capture consumes observations, never the filesystem. The fixed atom order and
fixed per-file wrappers do not depend on capacity. Admission stops at the first
unfit atom; unused space cannot skip it or choose a different source line.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
import hashlib
import json
import re
from typing import Any

from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.terminal_revision import revision_snapshot

_HEADER = re.compile(r'^##\s+(.+?)\s+\((?:merged\s+)?lines\s+([\d,\s-]+)\s+of\s+(\d+)\)\s*$')
_LINE = re.compile(r'^\s*(\d+)\s*\|')
_OMITTED = '[... omitted]'
_COMPLETE = '[all fetched]'
assert len(_OMITTED) == len(_COMPLETE) <= 24


@dataclass(frozen=True)
class SourceFileView:
    path: str
    version: str
    anchor_index: int
    header: str
    lines: tuple[tuple[int, str], ...]
    focus_lines: frozenset[int]
    total_lines: int
    origins: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class SourceNote:
    slot: int
    path: str
    reason: str
    raw: str = ''


@dataclass(frozen=True)
class SourceViewSnapshot:
    files: tuple[SourceFileView, ...]
    atoms: tuple[tuple[int, int], ...]
    notes: tuple[SourceNote, ...]
    slot_indices: tuple[int, ...]
    capacity_breakpoints: tuple[int, ...]
    focus_atom_count: int
    focus_cost: int
    minimum_focus_cost: int
    full_cost: int
    digest: str
    current_versions: tuple[tuple[str, str | None], ...] = ()
    pin_digest: str = ''


@dataclass(frozen=True)
class SourceViewAllocation:
    slots: tuple[tuple[int, str], ...]
    visible: tuple[tuple[str, str, frozenset[int]], ...]
    selected_atom_count: int
    focus_complete: bool
    focus_cost: int
    minimum_focus_cost: int
    full_cost: int
    charged_chars: int
    omissions: tuple[tuple[str, str, frozenset[int]], ...]
    requested_focus: tuple[tuple[str, str, frozenset[int]], ...]
    origins: tuple[tuple[str, str, str, frozenset[int]], ...] = ()


def _sections(text: str) -> tuple[tuple[str, int, tuple[tuple[int, str], ...]], ...]:
    result: list[tuple[str, int, tuple[tuple[int, str], ...]]] = []
    path, total = '', 0
    rows: list[tuple[int, str]] = []
    for line in text.splitlines():
        if match := _HEADER.fullmatch(line):
            if path:
                result.append((path, total, tuple(rows)))
            path, total, rows = strip_relative_prefix(match[1]), int(match[3]), []
        elif path and (match := _LINE.match(line)):
            number = int(match[1])
            if 1 <= number <= total:
                rows.append((number, line))
    if path:
        result.append((path, total, tuple(rows)))
    return tuple(result)


def _round_robin(groups: Sequence[tuple[int, tuple[int, ...]]]) -> list[tuple[int, int]]:
    return [(index, rows[offset]) for offset in range(max((len(rows) for _, rows in groups), default=0))
            for index, rows in groups if offset < len(rows)]


def capture_source_view(
    steps: Sequence[Any], current_versions: Mapping[str, str] | None = None, *, history_window_start: int = 0,
) -> SourceViewSnapshot:
    """Freeze eligible source lines and the latest successful resolved read intent."""
    revisions = revision_snapshot(steps, current_versions)
    records: dict[str, list[tuple[int, int, tuple[tuple[int, str], ...], str, bool, str]]] = {}
    notes: list[SourceNote] = []
    slots: list[int] = []
    latest_focus = -1
    for index, step in enumerate(steps):
        observation, action = step.observation, step.action
        events = getattr(observation, 'read_events', ())
        applied = getattr(observation, 'applied_sources', ())
        if applied:
            from onecode.kernel.terminal_applied_source import AppliedPatchSource
            rollback = (getattr(step, 'evidence', None) or {}).get('hard_gate_rollback') or {}
            reverted = set([*(rollback.get('restored_files') or ()), *(rollback.get('removed_files') or ())])
            for fragment in applied:
                if not isinstance(fragment, AppliedPatchSource) or observation.status != 'ok':
                    continue
                path = strip_relative_prefix(fragment.path)
                change = (getattr(observation, 'content_changes', None) or {}).get(path, {})
                fact = revisions.for_path(path)
                if (fragment.origin != 'applied_patch' or not fragment.after_sha256
                        or change.get('after_sha256') != fragment.after_sha256
                        or (rollback.get('triggered') and path in reverted)
                        or fact is None or not fact.permits(fragment.after_sha256, index)):
                    continue
                rows = tuple((number, f'{number:4d} | {text}') for number, text in fragment.rows
                             if type(number) is int and 1 <= number <= fragment.total_lines)
                if not rows:
                    continue
                if index not in slots:
                    slots.append(index)
                records.setdefault(path, []).append((index, fragment.total_lines, rows,
                    fragment.after_sha256, False, 'applied_patch'))
        if action.action_type != 'read_file' and not events:
            continue
        if index not in slots:
            slots.append(index)
        by_path = {strip_relative_prefix(str(event['path'])): event for event in events if event.get('path')}
        output = getattr(observation, 'output', '') or ''
        sections = _sections(output)
        if not sections and getattr(action, 'path', None) and output:
            path = strip_relative_prefix(action.path)
            fact = revisions.for_path(path)
            event = by_path.get(path, {})
            if fact is not None and not fact.permits(event.get('content_sha256'), index):
                if index >= history_window_start:
                    reason = (f'superseded by modification at Turn {fact.cause_turn}'
                              if fact.cause_index is not None and fact.cause_index > index
                              else 'modification source unknown')
                    notes.append(SourceNote(index, path, reason))
            elif index >= history_window_start:
                # Unnumbered legacy data is diagnostic only, never source atoms.
                notes.append(SourceNote(index, path, '', output))
            continue
        for path, total, rows in sections:
            event = by_path.get(path, {})
            version = str(event.get('content_sha256') or '')
            fact = revisions.for_path(path)
            if fact is not None and not fact.permits(version or None, index):
                if index >= history_window_start:
                    reason = (f'superseded by modification at Turn {fact.cause_turn}'
                              if fact.cause_index is not None and fact.cause_index > index
                              else 'modification source unknown')
                    notes.append(SourceNote(index, path, reason))
                continue
            eligible = event.get('projection_eligible')
            if eligible is False or (observation.status != 'ok' and eligible is not True):
                continue
            # Do not upgrade old hashless rows through a later versioned anchor.
            if fact is not None and fact.current_sha256 is not None and not version:
                continue
            explicit = (getattr(action, 'start_line', None) is not None
                        and getattr(action, 'end_line', None) is not None)
            resolved = (bool(version) and event.get('projection_eligible') is True
                        and type(event.get('start_line')) is int and type(event.get('end_line')) is int)
            successful_intent = observation.status == 'ok' or event.get('status') == 'ok'
            focused = bool(rows) and successful_intent and ((action.action_type == 'read_file' and explicit) or resolved)
            if focused:
                latest_focus = max(latest_focus, index)
            records.setdefault(path, []).append((index, total, rows, version, focused, 'read_file'))
    files: list[SourceFileView] = []
    for path, source in sorted(records.items(), key=lambda item: (-item[1][-1][0], item[0])):
        rows_by_number: dict[int, str] = {}
        origins: dict[int, str] = {}
        focus: set[int] = set()
        for index, _, rows, _, focused, origin in source:
            rows_by_number.update(rows)
            origins.update((number, origin) for number, _ in rows)
            if index == latest_focus and focused:
                focus.update(number for number, _ in rows)
        if not rows_by_number:
            continue
        anchor, total, _, version, _, _ = source[-1]
        for index, _, prior_rows, prior_version, _, _ in source[:-1]:
            if index >= history_window_start and prior_rows:
                lo, hi = prior_rows[0][0], prior_rows[-1][0]
                identity = f"'{path}' @{prior_version[:12]}" if prior_version else f"'{path}'"
                text = f"  (merged into Turn {steps[anchor].turn_index} view; {identity}, lines {lo}-{hi})"
                notes.append(SourceNote(index, path, '', text))
        numbers = sorted(rows_by_number)
        # A stable fetched-span header never changes as selected rows change.
        spans: list[tuple[int, int]] = []
        for number in numbers:
            if spans and spans[-1][1] + 1 == number:
                spans[-1] = spans[-1][0], number
            else:
                spans.append((number, number))
        ranges = ', '.join(f'{start}-{end}' for start, end in spans)
        label = 'merged lines' if len(spans) > 1 else 'lines'
        header = f'## {path} ({label} {ranges} of {total})'
        files.append(SourceFileView(path, version, anchor, header, tuple(sorted(rows_by_number.items())),
                                    frozenset(focus), total, tuple(sorted(origins.items()))))
    focus_groups = [(index, tuple(sorted(file.focus_lines))) for index, file in enumerate(files) if file.focus_lines]
    focus_atoms = _round_robin(focus_groups)
    other_groups = [(index, tuple(number for number, _ in file.lines if number not in file.focus_lines))
                    for index, file in enumerate(files)]
    atoms = tuple([*focus_atoms, *_round_robin(other_groups)])
    return _assemble_snapshot(tuple(files), atoms, tuple(notes), tuple(slots), len(focus_atoms),
        len(focus_groups), tuple((fact.path, fact.current_sha256) for fact in revisions.facts))


def _assemble_snapshot(
    files: tuple[SourceFileView, ...], atoms: tuple[tuple[int, int], ...], notes: tuple[SourceNote, ...],
    slots: tuple[int, ...], focus_count: int, minimum_count: int,
    current_versions: tuple[tuple[str, str | None], ...], pin_digest: str = '',
) -> SourceViewSnapshot:
    """One fixed complete-line cost model, shared by ordinary and pinned queues."""
    activated: set[int] = set()
    charge = 0
    breakpoints: list[int] = []
    dictionaries = [dict(file.lines) for file in files]
    for index, number in atoms:
        if index not in activated:
            # Reserve separators even for separate history slots. Never lend
            # that small residual to another atom as rendering shape changes.
            charge += len(files[index].header) + 1 + len(_OMITTED) + 2
            activated.add(index)
        charge += 1 + len(dictionaries[index][number])
        breakpoints.append(charge)
    focus_cost = breakpoints[focus_count - 1] if focus_count else 0
    minimum = breakpoints[minimum_count - 1] if minimum_count else 0
    payload = {
        'files': [(file.path, file.version, file.anchor_index, file.header, file.lines,
                   sorted(file.focus_lines), file.total_lines, file.origins) for file in files],
        'atoms': atoms, 'notes': [(note.slot, note.path, note.reason, note.raw) for note in notes],
        'slot_indices': slots, 'capacity_breakpoints': breakpoints,
        'focus_atom_count': focus_count, 'focus_cost': focus_cost,
        'minimum_focus_cost': minimum, 'full_cost': charge,
        'current_versions': current_versions, 'pin_digest': pin_digest,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return SourceViewSnapshot(tuple(files), atoms, tuple(notes), tuple(slots), tuple(breakpoints),
                              focus_count, focus_cost, minimum, charge, digest, current_versions, pin_digest)


def apply_dependency_pins(snapshot: SourceViewSnapshot, dependencies: Any) -> SourceViewSnapshot:
    """Freeze F -> qualified quota-selected pins -> ordinary L2 without reselecting."""
    indices = {(file.path, file.version): index for index, file in enumerate(snapshot.files)}
    focus = snapshot.atoms[:snapshot.focus_atom_count]
    seen = set(focus)
    pins: list[tuple[int, int]] = []
    for path, version, number in dependencies.pin_atoms:
        index = indices.get((path, version))
        if index is None:
            continue
        eligible = {number for number, _ in snapshot.files[index].lines}
        atom = index, number
        if number in eligible and atom not in seen:
            pins.append(atom)
            seen.add(atom)
    atoms = (*focus, *pins, *(atom for atom in snapshot.atoms if atom not in seen))
    return _assemble_snapshot(snapshot.files, atoms, snapshot.notes, snapshot.slot_indices,
        snapshot.focus_atom_count, sum(bool(file.focus_lines) for file in snapshot.files),
        snapshot.current_versions, dependencies.digest)


def render_source_notes(snapshot: SourceViewSnapshot, allocation: SourceViewAllocation) -> tuple[tuple[int, str], ...]:
    """Optional navigation/provenance only; callers classify failures separately.

    Body state words have equal length. They describe this candidate's visible
    rows, not a new read or confirmation, and do not alter source allocation.
    """
    visible = {(path, version): lines for path, version, lines in allocation.visible}
    files = {file.path: file for file in snapshot.files}
    rendered: list[tuple[int, str]] = []
    for note in snapshot.notes:
        if note.raw:
            if '(merged into Turn ' in note.raw:
                rendered.append((note.slot, note.raw))
            continue
        file = files.get(note.path)
        shown = visible.get((note.path, file.version), frozenset()) if file is not None else frozenset()
        state = ('visible' if file is not None and len(shown) == file.total_lines else
                 'partial' if shown else 'omitted')
        rendered.append((note.slot, f"  ({note.reason}; '{note.path}': body {state})"))
    return tuple(rendered)


def partition_source_slot(snapshot: SourceViewSnapshot, slot: int, text: str) -> tuple[tuple[int, str], ...]:
    """Annotate existing source bytes as focus L1 or context L2 without reflow.

    Joining returned texts with one newline reconstructs the original slot
    exactly. Headers and fixed markers follow their file's focus membership;
    numbered rows use their individual membership rather than the whole file.
    """
    files = {file.path: file for file in snapshot.files if file.anchor_index == slot}
    current: SourceFileView | None = None
    blocks: list[tuple[int, str]] = []
    for line in text.split('\n'):
        if match := _HEADER.fullmatch(line):
            current = files.get(strip_relative_prefix(match[1]))
        level = 1 if current is not None and current.focus_lines else 2
        if match := _LINE.match(line):
            level = 1 if current is not None and int(match[1]) in current.focus_lines else 2
        if blocks and blocks[-1][0] == level:
            blocks[-1] = level, blocks[-1][1] + '\n' + line
        else:
            blocks.append((level, line))
    return tuple(blocks)


def allocate_source_view(snapshot: SourceViewSnapshot, capacity: int, *, include_notes: bool = False) -> SourceViewAllocation:
    """Admit a fixed atom prefix; optional notes never reclaim or displace rows."""
    if type(capacity) is not int or capacity < 0:
        raise ValueError('source capacity must be a nonnegative integer')
    count = 0
    for bound in snapshot.capacity_breakpoints:
        if bound > capacity:
            break
        count += 1
    selected: dict[int, set[int]] = {}
    for index, number in snapshot.atoms[:count]:
        selected.setdefault(index, set()).add(number)
    slots: dict[int, str] = dict.fromkeys(snapshot.slot_indices, '')
    visible: list[tuple[str, str, frozenset[int]]] = []
    omissions: list[tuple[str, str, frozenset[int]]] = []
    requested: list[tuple[str, str, frozenset[int]]] = []
    origins: list[tuple[str, str, str, frozenset[int]]] = []
    for index, file in enumerate(snapshot.files):
        chosen = selected.get(index, set())
        if chosen:
            rows = [line for number, line in file.lines if number in chosen]
            marker = _COMPLETE if len(chosen) == len(file.lines) else _OMITTED
            text = '\n'.join([file.header, *rows, marker])
            old = slots[file.anchor_index]
            slots[file.anchor_index] = old + ('\n\n' if old else '') + text
            if file.version:
                visible.append((file.path, file.version, frozenset(chosen)))
                by_origin: dict[str, set[int]] = {}
                source_origins = dict(file.origins)
                for number in chosen:
                    by_origin.setdefault(source_origins.get(number, 'read_file'), set()).add(number)
                origins.extend((file.path, file.version, origin, frozenset(lines))
                               for origin, lines in sorted(by_origin.items()))
        missing = frozenset(number for number, _ in file.lines if number not in chosen)
        if missing:
            omissions.append((file.path, file.version, missing))
        if file.focus_lines:
            requested.append((file.path, file.version, file.focus_lines))
    charged = snapshot.capacity_breakpoints[count - 1] if count else 0
    result = SourceViewAllocation(tuple(sorted(slots.items())), tuple(visible), count, count >= snapshot.focus_atom_count,
        snapshot.focus_cost, snapshot.minimum_focus_cost, snapshot.full_cost, charged,
        tuple(omissions), tuple(requested), tuple(origins))
    if include_notes:
        remaining = capacity - sum(map(len, slots.values()))
        notes = [*render_source_notes(snapshot, result),
                 *((note.slot, note.raw) for note in snapshot.notes if note.raw and '(merged into Turn ' not in note.raw)]
        for slot, text in notes:
            cost = len(text) + (2 if slots.get(slot) else 0)
            if cost <= remaining:
                old = slots.get(slot, '')
                slots[slot] = text + ('\n\n' if old else '') + old
                remaining -= cost
    return replace(result, slots=tuple(sorted(slots.items())))

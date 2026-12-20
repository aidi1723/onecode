"""Pure, bounded facts about confirmed source-view changes.

These observations neither authorize reads nor classify progress, charge effort,
grant pin residency, or stop a session. A candidate view is never an input.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from onecode.kernel.path_identity import strip_relative_prefix

ReadIntent = tuple[tuple[str, str, int, int], ...]
VisibleLines = tuple[tuple[str, str, frozenset[int]], ...]


@dataclass(frozen=True)
class ConfirmedWorkingView:
    source_step_count: int
    prompt_sha256: str
    visible: VisibleLines
    intent: ReadIntent = ()
    versions: tuple[tuple[str, str], ...] = ()
    activity_epoch: int = 0
    revision_epochs: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class ViewOmission:
    path: str
    version: str
    lines: frozenset[int]
    visible_at: int
    omitted_at: int


@dataclass(frozen=True)
class ViewRecovery:
    path: str
    version: str
    lines: frozenset[int]
    omitted_at: int
    recovered_at: int


@dataclass(frozen=True)
class ViewABACycle:
    source_steps: tuple[int, int, int]
    returned_intent: ReadIntent
    intervening_intent: ReadIntent
    recovered_lines: VisibleLines


@dataclass(frozen=True)
class WorkingSetObservation:
    view_count: int
    source_steps: tuple[int, ...]
    omissions: tuple[ViewOmission, ...]
    recoveries: tuple[ViewRecovery, ...]
    aba_cycles: tuple[ViewABACycle, ...]


def observe_working_set(views: Sequence[ConfirmedWorkingView], *, window: int = 8) -> WorkingSetObservation:
    """Observe a bounded chronological confirmed sequence, never inferred delivery.

Changing a path's measured version clears its pending omission episodes, even
when it later returns to an old hash. Verification/mutation epochs break intent
ABA detection; physical same-version recovery facts remain independent of them.
    """
    if type(window) is not int or not 1 <= window <= 8:
        raise ValueError('working-set observations allow one to eight confirmed views')
    distinct: list[ConfirmedWorkingView] = []
    seen: dict[tuple[int, str], ConfirmedWorkingView] = {}
    for view in views:
        receipt_identity = view.source_step_count, view.prompt_sha256
        if receipt_identity in seen:
            if view != seen[receipt_identity]:
                raise ValueError('conflicting confirmed working-view identity')
            continue
        if distinct and view.source_step_count < distinct[-1].source_step_count:
            raise ValueError('confirmed working views must be chronological')
        seen[receipt_identity] = view
        distinct.append(view)
    selected = distinct[-window:]
    versions: dict[str, str] = {}
    revision_epochs: dict[str, int] = {}
    previous: dict[tuple[str, str], frozenset[int]] = {}
    missing: dict[tuple[str, str, int], int] = {}
    omissions: list[ViewOmission] = []
    recoveries: list[ViewRecovery] = []
    cycles: list[ViewABACycle] = []
    intents: list[ConfirmedWorkingView] = []
    previous_step = 0
    for view in selected:
        measured = dict(view.versions)
        measured.update((path, version) for path, version, _ in view.visible)
        changed = {path for path, version in measured.items()
                   if path in versions and versions[path] != version}
        changed.update(path for path, epoch in view.revision_epochs
                       if path in revision_epochs and revision_epochs[path] != epoch)
        if changed:
            previous = {identity: lines for identity, lines in previous.items() if identity[0] not in changed}
            missing = {missing_id: step for missing_id, step in missing.items() if missing_id[0] not in changed}
        versions.update(measured)
        revision_epochs.update(view.revision_epochs)
        current = {(path, version): lines for path, version, lines in view.visible}
        for identity, lines in previous.items():
            lost = lines - current.get(identity, frozenset())
            if lost:
                omissions.append(ViewOmission(*identity, frozenset(lost), previous_step, view.source_step_count))
                for line in lost:
                    missing[(*identity, line)] = view.source_step_count
        recovered_now: dict[tuple[str, str], set[int]] = {}
        for identity, lines in current.items():
            groups: dict[int, set[int]] = {}
            for line in lines:
                omitted = missing.pop((*identity, line), None)
                if omitted is not None:
                    groups.setdefault(omitted, set()).add(line)
                    recovered_now.setdefault(identity, set()).add(line)
            for omitted, regained in sorted(groups.items()):
                recoveries.append(ViewRecovery(*identity, frozenset(regained), omitted, view.source_step_count))
        if not view.intent or intents and intents[-1].activity_epoch != view.activity_epoch:
            intents.clear()
        if view.intent and (not intents or intents[-1].intent != view.intent):
            intents.append(view)
            intents = intents[-3:]
            if len(intents) == 3 and intents[0].intent == view.intent:
                relevant = []
                for path, version, start, end in view.intent:
                    rows = frozenset(line for line in recovered_now.get((path, version), ()) if start <= line <= end)
                    if rows:
                        relevant.append((path, version, rows))
                if relevant:
                    cycles.append(ViewABACycle((intents[0].source_step_count, intents[1].source_step_count,
                                               intents[2].source_step_count),
                        view.intent, intents[1].intent, tuple(relevant)))
        previous, previous_step = current, view.source_step_count
    return WorkingSetObservation(len(selected), tuple(view.source_step_count for view in selected),
                                 tuple(omissions), tuple(recoveries), tuple(cycles))


def _measured_context(steps: Sequence[Any]) -> tuple[ReadIntent, tuple[tuple[str, str], ...], int, tuple[tuple[str, int], ...]]:
    versions: dict[str, str] = {}
    revisions: dict[str, int] = {}
    intent: ReadIntent = ()
    epoch = 0
    for step in steps:
        observation = step.observation
        successful = []
        for event in getattr(observation, 'read_events', ()):
            path, version = event.get('path'), event.get('content_sha256')
            if path and version:
                path = strip_relative_prefix(path)
                if path in versions and versions[path] != version:
                    revisions[path] = revisions.get(path, 0) + 1
                versions[path] = version
                revisions.setdefault(path, 0)
                start, end = event.get('start_line'), event.get('end_line')
                if (event.get('projection_eligible') is True
                        and (observation.status == 'ok' or event.get('status') == 'ok')
                        and type(start) is int and type(end) is int and 1 <= start <= end):
                    successful.append((path, version, start, end))
        if successful:
            intent = tuple(sorted(set(successful)))
        changes = getattr(observation, 'content_changes', None) or {}
        mutated = False
        for path, change in changes.items():
            before = change.get('before_sha256', change.get('pre_sha256'))
            after = change.get('after_sha256', change.get('post_sha256'))
            if before != after:
                normalized = strip_relative_prefix(path)
                versions[normalized] = after or 'unavailable'
                revisions[normalized] = revisions.get(normalized, 0) + 1
                mutated = True
        for path in getattr(observation, 'changed_paths', ()) or ():
            if path not in changes:
                normalized = strip_relative_prefix(path)
                versions[normalized] = 'unavailable'
                revisions[normalized] = revisions.get(normalized, 0) + 1
                mutated = True
        evidence = getattr(step, 'evidence', None) or {}
        declared = evidence.get('declared_verification_runs', ())
        has_declared_execution = isinstance(declared, (list, tuple)) and any(
            isinstance(record, Mapping) and isinstance(record.get('verification_run'), Mapping)
            for record in declared)
        if mutated or isinstance(evidence.get('verification_run'), Mapping) or has_declared_execution:
            epoch += 1
    return intent, tuple(sorted(versions.items())), epoch, tuple(sorted(revisions.items()))


def capture_working_set(steps: Sequence[Any], latest_confirmed: Any = None) -> WorkingSetObservation:
    """Read existing acknowledgments without consuming the latest receipt.

The optional typed receipt must be the caller's already-confirmed, unconsumed
receipt. The adapter never looks at the pending candidate receipt.
    """
    from onecode.kernel.terminal_prompt_projection import ReadProjectionReceipt

    receipts = [(getattr(step, 'evidence', None) or {}).get('prompt_delivery') for step in steps]
    if isinstance(latest_confirmed, ReadProjectionReceipt):
        receipts.append({'status': 'response_confirmed', 'source_step_count': latest_confirmed.step_count,
                         'prompt_sha256': latest_confirmed.prompt_sha256,
                         'visible': latest_confirmed.visible})
    elif isinstance(latest_confirmed, Mapping):
        receipts.append(latest_confirmed)
    views: list[ConfirmedWorkingView] = []
    for receipt in receipts:
        if not isinstance(receipt, Mapping) or receipt.get('status') != 'response_confirmed':
            continue
        count, prompt = receipt.get('source_step_count'), receipt.get('prompt_sha256')
        if type(count) is not int or not 0 <= count <= len(steps) or not isinstance(prompt, str) or not prompt:
            continue
        visible: dict[tuple[str, str], set[int]] = {}
        if 'visible' in receipt:
            for path, version, lines in receipt['visible']:
                visible.setdefault((strip_relative_prefix(path), version), set()).update(lines)
        else:
            for item in receipt.get('read_views', ()):
                path, version = item.get('path'), item.get('content_sha256')
                if not path or not version:
                    continue
                lines = visible.setdefault((strip_relative_prefix(path), version), set())
                for start, end in item.get('line_ranges', ()):
                    if type(start) is int and type(end) is int and 1 <= start <= end:
                        lines.update(range(start, end + 1))
        intent, versions, epoch, revisions = _measured_context(steps[:count])
        views.append(ConfirmedWorkingView(count, prompt,
            tuple((path, version, frozenset(lines)) for (path, version), lines in sorted(visible.items()) if lines),
            intent, versions, epoch, revisions))
    return observe_working_set(views)


def _ranges(lines: frozenset[int]) -> str:
    spans: list[list[int]] = []
    for line in sorted(lines):
        if spans and spans[-1][1] + 1 == line:
            spans[-1][1] = line
        else:
            spans.append([line, line])
    return ','.join(str(start) if start == end else f'{start}-{end}' for start, end in spans)


def format_working_set(observation: WorkingSetObservation) -> str:
    """Optional objective view facts; no authorization, progress or stop advice."""
    if not observation.recoveries:
        return ''
    rows = [f'Working-set observations ({observation.view_count} confirmed views): '
            f'{len(observation.recoveries)} same-version recovery episode(s); '
            f'{len(observation.aba_cycles)} A-B-A intent cycle(s) with actual recovery.']
    rows.extend(f'- {row.path} @{row.version[:12]} lines {_ranges(row.lines)}: '
                f'omitted after source step {row.omitted_at}, recovered after source step {row.recovered_at}.'
                for row in observation.recoveries)
    return '\n'.join(rows)

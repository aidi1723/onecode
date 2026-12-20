"""Logical local dependencies and fixed-budget residency, without I/O or authority writes.

Diagnosis establishes a need, never source bytes or permission to acquire them.
Only immutable, current source rows can occupy pins. Candidate selection is
frozen before any capacity search and never changes acceptance or read effort.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import PurePosixPath
import posixpath
import re
from typing import Any

from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.terminal_diagnostics import decode_diagnostic_stream
from onecode.kernel.terminal_source_view import SourceViewSnapshot, SourceViewAllocation, _sections
from onecode.kernel.verification_evidence import VerificationRun
from onecode.kernel.verification_failure import step_verification_run, valid_complete_run
from onecode.kernel.verification_identity import normalized_verification_command, normalized_verification_selection


@dataclass(frozen=True)
class PinPolicy:
    pin_cap_bytes: int = 0
    max_local_range_lines: int = 32
    version: str = 'p3-local-pin-v1'

    def __post_init__(self) -> None:
        if type(self.pin_cap_bytes) is not int or not 0 <= self.pin_cap_bytes <= 65536:
            raise ValueError('pin byte cap must be an integer between 0 and 65536')
        if self.max_local_range_lines != 32:
            raise ValueError('local pin range policy is fixed at 32 lines')

    @classmethod
    def from_value(cls, value: Any) -> PinPolicy:
        try:
            count = int(value) if type(value) in (str, int) else 0
        except (ValueError, TypeError, OverflowError):
            count = 0
        return cls(min(65536, max(0, count)))


@dataclass(frozen=True)
class ContextDependency:
    dependency_id: str
    authority: str
    path: str
    revision: str
    lines: frozenset[int]
    created_turn: int
    evidence_refs: tuple[str, ...]
    release_predicate: str
    released_by: str = ''


@dataclass(frozen=True)
class DependencySnapshot:
    policy: PinPolicy
    dependencies: tuple[ContextDependency, ...]
    pin_lines: tuple[tuple[str, str, frozenset[int]], ...]
    pin_cost_bytes: int
    decisions: tuple[tuple[str, str], ...]
    digest: str
    pin_atoms: tuple[tuple[str, str, int], ...] = ()


def _identity(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _local_dependencies(steps: Any, policy: PinPolicy) -> list[ContextDependency]:
    result: dict[str, ContextDependency] = {}
    for index, step in enumerate(steps):
        action, obs = step.action, step.observation
        if action.action_type != 'read_file':
            continue
        range_by_path = {
            strip_relative_prefix(str(item.get('path', ''))): (item.get('start_line'), item.get('end_line'))
            for item in (getattr(action, 'read_ranges', ()) or ())
            if isinstance(item, dict) and item.get('path')
        }
        events = {strip_relative_prefix(str(event.get('path', ''))): event
                  for event in getattr(obs, 'read_events', ())}
        for path, total, rows in _sections(obs.output or ''):
            req_start, req_end = range_by_path.get(path, (action.start_line, action.end_line))
            if (type(req_start) is not int or type(req_end) is not int
                    or not 1 <= req_end - req_start + 1 <= policy.max_local_range_lines):
                continue
            event = events.get(path, {})
            start, end = event.get('start_line'), event.get('end_line')
            version = event.get('content_sha256')
            if (not isinstance(version, str) or not re.fullmatch(r'[0-9a-f]{64}', version)
                    or event.get('projection_eligible') is not True
                    or not (obs.status == 'ok' or event.get('status') == 'ok')
                    or type(start) is not int or type(end) is not int
                    or not 1 <= end - start + 1 <= policy.max_local_range_lines
                    or start < 1 or end > total or (start == 1 and end == total)):
                continue
            lines = frozenset(range(start, end + 1))
            if not lines <= {number for number, _ in rows}:
                continue
            key = _identity(('explicit_local_range', path, version, sorted(lines)))
            result.setdefault(key, ContextDependency(key, 'explicit_local_range', path, version, lines,
                step.turn_index, (f'read:{index}:{step.turn_index}',), 'task_end'))
    return list(result.values())


def _frame_path(path: str, run: VerificationRun, workspace: str) -> str | None:
    """Lexical mapping to the recorded manifest; never resolve/read a new path."""
    identities = {**run.source_hashes, **run.test_hashes}
    root = PurePosixPath(workspace)
    raw = PurePosixPath(path)
    candidates: set[str] = set()
    bases = [raw] if raw.is_absolute() else [PurePosixPath(run.cwd) / raw, raw]
    for candidate in bases:
        normalized = PurePosixPath(posixpath.normpath(str(candidate)))
        if normalized.is_absolute():
            try:
                normalized = normalized.relative_to(root)
            except ValueError:
                continue
        name = strip_relative_prefix(str(normalized))
        if '..' not in normalized.parts and name in identities:
            candidates.add(name)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _covering_pass(previous: VerificationRun, current: VerificationRun) -> bool:
    # This releases a repair need, not a current-revision acceptance receipt.
    # Source bytes may change during repair; immutable test/environment identity
    # and completed coverage of every former failure may not.
    return bool(valid_complete_run(current) and current.returncode == 0
        and current.passed_ids == frozenset(current.collected_ids)
        and previous.failed_ids and previous.failed_ids <= current.passed_ids
        and previous.cwd == current.cwd and previous.environment_id == current.environment_id
        and dict(previous.test_hashes) == dict(current.test_hashes))


def _recorded_runs(steps: Any) -> list[tuple[int, Any, VerificationRun, bool, str]]:
    """Consume recorded executor evidence, never the mutable acceptance gate."""
    result: list[tuple[int, Any, VerificationRun, bool, str]] = []
    for index, step in enumerate(steps):
        evidence = getattr(step, 'evidence', None) or {}
        if run := step_verification_run(step):
            result.append((index, step, run, evidence.get('verification_run_current') is not False, 'command'))
        declared = evidence.get('declared_verification_runs', ())
        if not isinstance(declared, (list, tuple)):
            continue
        for row in declared:
            if not isinstance(row, dict) or not isinstance(row.get('verification_run'), dict):
                continue
            try:
                run = VerificationRun.from_dict(row['verification_run'])
            except (ValueError, TypeError, KeyError):
                continue
            expected = 'passed' if run.returncode == 0 else 'failed'
            if row.get('status') != expected or not row.get('verifier_id'):
                continue
            result.append((index, step, run, row.get('revision_current') is True,
                           'declared:' + str(row['verifier_id'])))
    return result


def _failure_dependencies(session: Any) -> list[ContextDependency]:
    runs = _recorded_runs(session.steps)
    result: list[ContextDependency] = []
    for index, step, run, _, origin in runs:
        if not valid_complete_run(run) or not run.failed_ids:
            continue
        stream = decode_diagnostic_stream(run.stderr)
        hashes = {**run.source_hashes, **run.test_hashes}
        run_identity = _identity((run.run_id, normalized_verification_command(run.command),
            normalized_verification_selection(run.command, run.selection), run.cwd, run.environment_id,
            dict(run.source_hashes), dict(run.test_hashes), run.evidence_origin))
        released = next((later.run_id for later_index, _, later, current, _ in runs
            if later_index > index and current
            and _covering_pass(run, later)), '')
        for frame in stream.frames:
            path = _frame_path(frame.path, run, str(getattr(session, 'workspace', '')))
            if path is None or frame.line_number <= 0:
                continue
            version = hashes[path]
            if not isinstance(version, str) or not re.fullmatch(r'[0-9a-f]{64}', version):
                continue
            key = _identity(('verified_failure', run_identity, stream.raw_sha256, path,
                             version, frame.line_number, sorted(run.failed_ids)))
            result.append(ContextDependency(key, 'verified_failure', path, version,
                frozenset({frame.line_number}), step.turn_index,
                (f'run:{run.run_id}', f'run_identity:{run_identity}', origin, f'stderr:{stream.raw_sha256}',
                 'failures:' + _identity(sorted(run.failed_ids))), 'covering_verified_pass', released))
    return result


def _json_bytes(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode('utf-8')) - 2


def capture_dependencies(session: Any, source: SourceViewSnapshot, *, policy: PinPolicy | None = None) -> DependencySnapshot:
    """Derive all logical needs, then freeze one quota-qualified local pin prefix."""
    policy = policy if policy is not None else getattr(session, 'context_pin_policy', PinPolicy())
    if not isinstance(policy, PinPolicy):
        raise TypeError('context pin policy must be captured before dependency planning')
    unique = {dep.dependency_id: dep for dep in [*_local_dependencies(session.steps, policy), *_failure_dependencies(session)]}
    dependencies = tuple(sorted(unique.values(), key=lambda dep: (dep.created_turn, dep.dependency_id, dep.path)))
    files = {(file.path, file.version): file for file in source.files}
    versions = dict(source.current_versions)
    selected: dict[tuple[str, str], set[int]] = {}
    charged_files: set[tuple[str, str]] = set()
    decisions: list[tuple[str, str]] = []
    pin_atoms: list[tuple[str, str, int]] = []
    cost = 0
    quota_stopped = False
    for dep in dependencies:
        identity = dep.path, dep.revision
        file = files.get(identity)
        reason = ''
        if dep.released_by:
            reason = 'released'
        elif not policy.pin_cap_bytes:
            reason = 'disabled'
        elif dep.path in versions and versions[dep.path] != dep.revision:
            reason = 'stale'
        elif file is None or not dep.lines <= {number for number, _ in file.lines}:
            reason = 'pending'
        elif quota_stopped:
            reason = 'quota_exceeded'
        if reason:
            decisions.append((dep.dependency_id, reason))
            continue
        assert file is not None
        known = selected.get(identity, set())
        added = dep.lines - known - file.focus_lines
        rows = dict(file.lines)
        increase = sum(_json_bytes('\n' + rows[number]) for number in added)
        if added and identity not in charged_files and not file.focus_lines:
            increase += _json_bytes(file.header + '\n[... omitted]\n\n')
        if cost + increase > policy.pin_cap_bytes:
            quota_stopped = True
            decisions.append((dep.dependency_id, 'quota_exceeded'))
            continue
        cost += increase
        if added:
            charged_files.add(identity)
            pin_atoms.extend((dep.path, dep.revision, number) for number in sorted(added))
        selected.setdefault(identity, set()).update(dep.lines)
        decisions.append((dep.dependency_id, 'selected'))
    pins = tuple((path, version, frozenset(lines)) for (path, version), lines in selected.items())
    payload = {'policy': asdict(policy), 'dependencies': [
        {**asdict(dep), 'lines': sorted(dep.lines)} for dep in dependencies],
        'pins': [(path, version, sorted(lines)) for path, version, lines in pins],
        'cost': cost, 'decisions': decisions, 'source_digest': source.digest, 'pin_atoms': pin_atoms}
    return DependencySnapshot(policy, dependencies, pins, cost, tuple(decisions), _identity(payload), tuple(pin_atoms))


def render_dependency_residency(dependencies: DependencySnapshot, allocation: SourceViewAllocation) -> str:
    """Fixed-width per-candidate counts; residency never clears logical needs."""
    if not dependencies.policy.pin_cap_bytes or not dependencies.dependencies:
        return ''
    decisions = dict(dependencies.decisions)
    visible = {(path, version): lines for path, version, lines in allocation.visible}
    rows = ['Local dependencies:']
    for dep in dependencies.dependencies:
        if dep.released_by:
            continue
        seen = len(dep.lines & visible.get((dep.path, dep.revision), frozenset()))
        missing = len(dep.lines) - seen
        state = decisions[dep.dependency_id]
        if state == 'selected':
            state = 'visible' if missing == 0 else 'missing'
        ranges = ','.join(map(str, sorted(dep.lines)))
        rows.append(f'- {dep.dependency_id[:8]} {dep.path} @{dep.revision[:8]} L={ranges} {state:14} vis={seen:06d} mis={missing:06d}')
    return '\n'.join(rows) if len(rows) > 1 else ''


def _line_ranges(lines: frozenset[int] | set[int]) -> list[list[int]]:
    ranges: list[list[int]] = []
    for number in sorted(lines):
        if ranges and ranges[-1][1] + 1 == number:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return ranges


def dependency_plan_evidence(
    dependencies: DependencySnapshot,
    visible: tuple[tuple[str, str, frozenset[int]], ...],
) -> dict[str, Any]:
    """Serialize policy and actual candidate residency, never source or delivery.

    Fixed-pool selection and this candidate's visibility remain separate facts:
    ordinary L2 can display a quota-rejected dependency. Only the caller's
    response-confirmation event may establish that a planned view was delivered.
    """
    decisions = dict(dependencies.decisions)
    shown: dict[tuple[str, str], set[int]] = {}
    for path, version, lines in visible:
        shown.setdefault((path, version), set()).update(lines)
    records: list[dict[str, Any]] = []
    for dep in dependencies.dependencies:
        selected = decisions[dep.dependency_id]
        present = dep.lines & shown.get((dep.path, dep.revision), set())
        missing = dep.lines - present
        records.append({
            'dependency_id': dep.dependency_id, 'authority': dep.authority,
            'path': dep.path, 'revision': dep.revision, 'created_turn': dep.created_turn,
            'required_ranges': _line_ranges(dep.lines), 'evidence_refs': list(dep.evidence_refs),
            'release_predicate': dep.release_predicate, 'released_by': dep.released_by,
            'selection_reason': selected, 'selected_for_pin': selected == 'selected',
            'visible_ranges': _line_ranges(present), 'missing_ranges': _line_ranges(missing),
            'residency': 'visible' if not missing else 'partial' if present else 'missing',
        })
    return {
        'schema_version': 1,
        'policy': asdict(dependencies.policy),
        'dependency_snapshot_sha256': dependencies.digest,
        'pin_cost_bytes': dependencies.pin_cost_bytes,
        'pin_ranges': [{'path': path, 'revision': version, 'ranges': _line_ranges(lines)}
                       for path, version, lines in dependencies.pin_lines],
        'pin_atom_order': [[path, version, number] for path, version, number in dependencies.pin_atoms],
        'dependencies': records,
    }

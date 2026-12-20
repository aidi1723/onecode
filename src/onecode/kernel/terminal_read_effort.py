"""Bound read cost independently from current viewport facts and acceptance."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from onecode.kernel.terminal_progress import selection_key
from onecode.kernel.verification_evidence import VerificationRun, compare_verification_runs
from onecode.kernel.verification_failure import valid_complete_run

# One existing eight-turn read-history/pagination window without confirmed
# progress is available for paging. This is independent of total task limits.
READ_EFFORT_LIMIT = 8


@dataclass
class _ReadEffort:
    coverage: dict[tuple[str, str], set[int]] = field(default_factory=dict)
    revisions: set[tuple[str, str]] = field(default_factory=set)
    runs: dict[str, VerificationRun] = field(default_factory=dict)
    outcomes: set[tuple[Any, ...]] = field(default_factory=set)
    progress_epoch: int = 0
    charged_epoch: int = 0
    total_cost: int = 0
    paging_cost: int = 0
    exploration_cost: int = 0


def _ledger(session: Any) -> _ReadEffort:
    state = getattr(session, '_read_effort', None)
    if state is None:
        state = _ReadEffort()
        state.revisions.update((path, version) for path, version
                               in getattr(session, '_initial_source_hashes', {}).items() if version)
        session._read_effort = state
    return state


def record_confirmed_read_coverage(session: Any, visible: Mapping[tuple[str, str], set[int]], *,
                                  count_progress: bool = True) -> None:
    """Record only complete lines from a confirmed provider response."""
    state = _ledger(session)
    gained = False
    for identity, lines in visible.items():
        if not lines:
            continue
        known = state.coverage.setdefault(identity, set())
        gained = gained or bool(lines - known)
        known.update(lines)
        state.revisions.add(identity)
    if gained and count_progress:
        state.progress_epoch += 1


def record_measured_read_revisions(session: Any, changes: Mapping[str, Mapping[str, str | None]]) -> None:
    """Record measured content changes, retaining every old identity."""
    state = _ledger(session)
    gained = False
    for path, hashes in changes.items():
        before, after = hashes.get('before_sha256'), hashes.get('after_sha256')
        if before:
            state.revisions.add((path, before))
        if after and before != after:
            gained = gained or (path, after) not in state.revisions
            state.revisions.add((path, after))
    if gained:
        state.progress_epoch += 1


def _record_comparable_diagnostic(session: Any, state: _ReadEffort) -> None:
    current = getattr(session, '_evidence_state', {}).get('latest_verification_run')
    if not isinstance(current, VerificationRun) or not valid_complete_run(current):
        return
    key = selection_key(current)
    # Ignore run IDs, timestamps, source revision and traceback prose. A repeated
    # result is not new diagnostic evidence even when executed again.
    signature = (key, tuple(sorted((row.test_id, row.status, row.parent_id) for row in current.outcomes)))
    previous = state.runs.get(key)
    if (signature not in state.outcomes and previous is not None
            and compare_verification_runs(previous, current).comparable):
        state.progress_epoch += 1
    state.outcomes.add(signature)
    state.runs[key] = current


def charge_read_effort(session: Any, reads: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Charge once per action; callers retain the one-shot repair and read facts."""
    if not reads:
        return None
    state = _ledger(session)
    _record_comparable_diagnostic(session, state)
    if state.charged_epoch != state.progress_epoch:
        state.total_cost = state.paging_cost = state.exploration_cost = 0
        state.charged_epoch = state.progress_epoch
    charged = [read for read in reads if read['kind'] != 'repair_recovery']
    action_cost = int(bool(charged))
    state.total_cost += action_cost
    state.paging_cost += int(any(read.get('missing') or read['kind'] in {'context_recovery', 'same_version_repeat'}
                                 for read in charged))
    state.exploration_cost += int(any(read.get('new_lines') or read['kind'] in {'initial', 'changed_version', 'pagination'}
                                      for read in charged))
    exhausted = bool(charged) and state.total_cost > READ_EFFORT_LIMIT
    reason = 'exploration_budget_exhausted' if exhausted else ''
    cost = {'action_cost': action_cost, 'total_cost': state.total_cost,
            'paging_cost': state.paging_cost, 'exploration_cost': state.exploration_cost,
            'limit': READ_EFFORT_LIMIT, 'reason': reason, 'progress_epoch': state.progress_epoch}
    for read in reads:
        read['read_effort'] = dict(cost)
    if not exhausted:
        return None
    return {'status': 'halted', 'reason': reason,
            'stderr': (f'Read effort exhausted after {READ_EFFORT_LIMIT} actions without new confirmed coverage, '
                       'an unseen measured revision, or a new comparable verification outcome. '
                       'Requested missing lines remain missing; recovery is not new exploration.')}

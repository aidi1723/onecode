"""Pure, selection-bound projection of open regression and restoration facts.

No acceptance decisions, evidence mutation or filesystem access belongs here.
The caller supplies a complete verifier-input revision, never a read-view hash.
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any

from onecode.kernel.terminal_progress import selection_key
from onecode.kernel.verification_evidence import VerificationRun
from onecode.kernel.verification_failure import step_verification_run


@dataclass(frozen=True)
class RegressionView:
    key: str
    identity: str
    lost: tuple[str, ...]
    unrerun: tuple[str, ...]
    new_errors: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    observed_revision: str = ''
    restored_revision: str = ''
    current_relation: str = 'unknown'
    restoration_index: int = -1

    @property
    def restored(self) -> bool:
        return bool(self.restored_revision and self.restoration_index >= 0)

    def context(self) -> str:
        if not self.restored:
            return ''
        if self.current_relation == 'restored':
            current = 'Current inputs match the restored candidate; not yet reverified for this identity.'
        elif self.current_relation == 'changed':
            current = 'Inputs changed after restoration; the current revision needs verification for this identity.'
        else:
            current = 'Current input revision is unknown; equality with the restored candidate is not established.'
        return (f'Regression was measured on earlier revision {self.observed_revision[:12]}; '
                f'candidate restoration reached {self.restored_revision[:12]}. {current}')


@dataclass(frozen=True)
class RestorationView:
    rows: tuple[RegressionView, ...] = ()
    current_declared_failures: tuple[str, ...] = ()

    @property
    def restored_rows(self) -> tuple[RegressionView, ...]:
        return tuple(row for row in self.rows if row.restored)


def _restoration(comparison: Mapping[str, Any]) -> Mapping[str, Any] | None:
    value = comparison.get('restoration')
    if not isinstance(value, Mapping):
        return None
    if (value.get('rolled_back') is not True or value.get('errors') != []
            or value.get('requires_reverification') is not True
            or value.get('current_verification_state') != 'unverified_after_restoration'):
        return None
    before, after = value.get('observed_command_revision'), value.get('current_revision')
    if not all(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest)
               for digest in (before, after)) or before == after:
        return None
    return value


def _bound_event(steps: Sequence[Any], key: str,
                 restoration: Mapping[str, Any]) -> tuple[int, VerificationRun | None]:
    for index in range(len(steps) - 1, -1, -1):
        step = steps[index]
        evidence = getattr(step, 'evidence', None) or {}
        event = (evidence.get('candidate_restorations') or {}).get(key)
        if step.action.action_type == 'finish' and isinstance(event, Mapping):
            if event.get('restoration') == restoration:
                try:
                    declared_run = VerificationRun.from_dict(event['verification_run'])
                    if selection_key(declared_run) == key:
                        return index, declared_run
                except (KeyError, TypeError, ValueError):
                    pass
        comparison = evidence.get('verification_comparison') or {}
        if not isinstance(comparison, Mapping) or comparison.get('restoration') != restoration:
            continue
        if step.action.action_type == 'command':
            run = step_verification_run(step)
            if evidence.get('verification_run_current') is False and run is not None and selection_key(run) == key:
                return index, run
    return -1, None


def _identity(key: str, run: VerificationRun | None) -> str:
    if run is None:
        return json.dumps({'selection_key': key, 'identity': 'unknown'}, sort_keys=True, separators=(',', ':'))
    return json.dumps({'selection_key': key, 'command': list(run.command), 'cwd': run.cwd,
        'environment': run.environment_id, 'selection': list(run.selection),
        'test_inputs_digest': hashlib.sha256(json.dumps(dict(run.test_hashes), sort_keys=True).encode()).hexdigest()},
        ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def build_restoration_view(steps: Sequence[Any], evidence_state: Mapping[str, Any],
                           current_revision: str | None, *, declared_results: Sequence[Mapping[str, Any]] = (),
                           declared_revision: str | None = None) -> RestorationView:
    """Only open alert entries are obligations; historical latest is not authority."""
    rows = []
    candidates = evidence_state.get('best_candidates', {})
    for key, comparison in evidence_state.get('regression_alerts', {}).items():
        if not isinstance(comparison, Mapping):
            continue
        lost = tuple(str(value) for value in comparison.get('lost_passed', ()))
        unrerun = tuple(str(value) for value in comparison.get('unknown_previous_passes', ()))
        new_errors = tuple(str(value) for value in comparison.get('new_errors', ()))
        reasons = tuple(str(value) for value in comparison.get('reasons', ()))
        candidate = candidates.get(key)
        run = getattr(candidate, 'run', None)
        if not isinstance(run, VerificationRun) or selection_key(run) != key:
            run = None
        restoration = _restoration(comparison)
        index, observed = (-1, None) if restoration is None else _bound_event(
            steps, key, restoration)
        if index < 0 or restoration is None:
            rows.append(RegressionView(key, _identity(key, run), lost, unrerun, new_errors, reasons))
            continue
        relation = ('unknown' if current_revision is None else
                    'restored' if current_revision == restoration['current_revision'] else 'changed')
        rows.append(RegressionView(key, _identity(key, observed or run), lost, unrerun, new_errors, reasons,
            restoration['observed_command_revision'], restoration['current_revision'], relation, index))
    failures = tuple(str(result.get('id', 'unknown')) for result in declared_results
                     if result.get('status') != 'passed') if (
        current_revision is not None and declared_revision == current_revision) else ()
    return RestorationView(tuple(rows), failures)


def restoration_directive(view: RestorationView, *, steps: Sequence[Any], max_turns: int | None,
                          finish_runs_verifiers: bool) -> str:
    rows = view.restored_rows
    if not rows:
        return ''
    final = (f'CRITICAL FINAL TURN (Turn {len(steps) + 1} of {max_turns}). '
             if max_turns is not None and len(steps) + 1 >= max_turns else '')
    if view.current_declared_failures:
        return (f'Status Directive: {final}Current declared verification failed '
                f'[{", ".join(view.current_declared_failures)}]. Inspect the current diagnostic and apply a targeted '
                "'patch' if supported by that evidence, then submit 'finish' to re-run all declared verifiers "
                'within the remaining budget. Other historical regression identities remain open; '
                'if the budget cannot cover repair and verification, report the task as incomplete.')
    contexts = list(dict.fromkeys(row.context() for row in rows))
    action = ("Submit 'finish' to execute all declared acceptance verifiers"
              if finish_runs_verifiers else 'Re-run the original verification command with the same selection, cwd and environment')
    return ('Status Directive: ' + final + ' '.join(contexts)
            + f' {action} within the remaining budget; the regression alert retains each identity. '
              'Restoration does not establish acceptance. If verification is unavailable or cannot fit, report the task as incomplete.')


def regression_messages(view: RestorationView) -> tuple[str, ...]:
    messages = []
    for row in view.rows:
        cases = f'lost=[{", ".join(row.lost)}], unrerun=[{", ".join(row.unrerun)}]'
        if row.new_errors:
            cases += f', new_errors=[{", ".join(row.new_errors)}]'
        if row.reasons:
            cases += f', reasons=[{", ".join(row.reasons)}]'
        if row.restored:
            messages.append(f'Verification regression alert: {row.context()} '
                f'Historical obligations ({cases}); re-run this identity within the remaining budget: {row.identity}.')
        else:
            messages.append('Verification regression alert: restoration/current-revision relation not established; '
                f'unresolved cases ({cases}). Inspect the bound diagnostic and verify this identity: {row.identity}.')
    return tuple(messages)

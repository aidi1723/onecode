"""Per-selection best snapshots; restoration never substitutes for re-verification."""
from dataclasses import dataclass, replace
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from typing import Any

from onecode.kernel.path_guard import PathGuard
from onecode.kernel.verification_evidence import VerificationRun, compare_verification_runs, snapshot_verification_files
from onecode.kernel.verification_identity import normalized_verification_command, normalized_verification_selection
from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.repair_comparison import compare_checked_results, comparison_to_dict


@dataclass
class BestCandidate:
    run: VerificationRun
    hashes: dict[str, str]
    contents: dict[str, bytes]
    modes: dict[str, int]


@dataclass
class BestExplicitCandidate:
    runs: dict[str, VerificationRun]
    snapshot: BestCandidate


def validate_baseline_handoff(session: Any, run: VerificationRun | None) -> dict[str, Any]:
    """Validate historical diagnostics without forging a current execution receipt.

    The outer controlled observer and terminal guarded runner have different
    environment identities. Only a normal guarded replay may seed the terminal's
    candidate frontier; matching local file hashes alone never establishes that.
    """
    if run is None:
        return {}
    from onecode.kernel.repair_comparison import _unittest_selection_from_command
    from onecode.kernel.verification_failure import valid_complete_run

    sources, tests = snapshot_verification_files(session.workspace)
    specs = session.verifier_specs if session.verifier_specs is not None else (session.verifier_spec,)
    matching = [spec for spec in specs if spec is not None
                and normalized_verification_command(run.command) == normalized_verification_command(spec.command)
                and (session.workspace / run.cwd).resolve() == (session.workspace / spec.cwd).resolve()]
    reasons = []
    if not valid_complete_run(run) or run.evidence_origin not in {'controlled_unittest_observer', 'guarded_unittest_receipt'}:
        reasons.append('untrusted_or_incomplete_baseline')
    if not matching or normalized_verification_selection(run.command, run.selection) != normalized_verification_selection(
            run.command, _unittest_selection_from_command(run.command)):
        reasons.append('baseline_selection_mismatch')
    if dict(run.source_hashes) != sources or dict(run.test_hashes) != tests:
        reasons.append('baseline_revision_mismatch')
    if reasons:
        return {'status': 'rejected', 'reasons': reasons, 'replay_status': 'not_requested'}
    return {'status': 'validated_historical', 'run_id': run.run_id, 'environment_id': run.environment_id,
            'evidence_origin': run.evidence_origin, 'passed': len(run.passed_ids), 'total': len(run.collected_ids),
            'failed_ids': sorted(run.failed_ids), 'command': list(run.command), 'cwd': matching[0].cwd,
            'observed_cwd': run.cwd,
            'replay_status': 'not_requested', 'current_acceptance': False}


def baseline_prompt_summary(session: Any) -> str:
    record = session.baseline_handoff
    if record.get('status') != 'validated_historical':
        return ''
    failures = ', '.join(record['failed_ids'][:8])[:700]
    return (f"Historical baseline (validated initial inputs; external environment, not current acceptance): "
            f"{record['passed']}/{record['total']} passed; failing cases: {failures or 'none'}. "
            f"Guarded setup replay: {record['replay_status']}. Inspect these failures before selecting relevant reads; "
            "verify the edited revision with the declared target.")


def replay_session_baseline(session: Any, on_step: Any = None) -> Any:
    """Explicit setup work consumes an ordinary turn and obeys ordinary tool guards."""
    from onecode.kernel.terminal_loop import TerminalAction

    record = session.baseline_handoff
    if record.get('status') != 'validated_historical':
        record['replay_status'] = 'rejected_handoff'
        return None
    if session.execution_scope.value == 'read_only':
        record['replay_status'] = 'read_only'
        return None
    if record['cwd'] != '.' or session.verifier_specs is not None:
        record['replay_status'] = 'unsupported_execution_context'
        return None
    # Validation is repeated immediately before dispatch. A setup caller cannot
    # swap inputs between constructor capture and execution.
    rechecked = validate_baseline_handoff(session, session.baseline_verification)
    if rechecked.get('status') != 'validated_historical':
        session.baseline_handoff = {**rechecked, 'replay_status': 'rejected_handoff'}
        return None
    observation = session.execute_action(TerminalAction('command', command=tuple(record['command']),
        explanation='Explicit baseline replay before editing; consumes one configured turn.'))
    step = session.steps[-1]
    step.evidence['setup_operation'] = 'baseline_replay'
    run = session._evidence_state.get('latest_verification_run')
    record['replay_status'] = 'recorded' if isinstance(run, VerificationRun) else observation.reason or 'no_structured_evidence'
    record['replay_turn'] = step.turn_index
    if isinstance(run, VerificationRun):
        record['replay_environment_id'] = run.environment_id
    if on_step is not None:
        on_step(step)
    return observation


def selection_key(run: VerificationRun) -> str:
    identity = [normalized_verification_command(run.command), run.cwd,
                normalized_verification_selection(run.command, run.selection),
                dict(run.test_hashes), run.environment_id]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def capture_candidate(workspace: Path, run: VerificationRun) -> BestCandidate | None:
    try:
        hashes = snapshot_verifier_inputs(workspace)
        contents: dict[str, bytes] = {}
        modes: dict[str, int] = {}
        size = 0
        for relative, digest in hashes.items():
            if is_any_test_path(relative, workspace=workspace) or PathGuard.is_control_plane_path(relative):
                continue
            target = PathGuard.resolve_target(workspace, relative)
            with PathGuard.open_read_target(workspace, relative) as handle:
                raw = handle.read(2 * 1024 * 1024 + 1)
            size += len(raw)
            if len(raw) > 2 * 1024 * 1024 or size > 32 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != digest:
                return None
            contents[relative], modes[relative] = raw, target.stat().st_mode & 0o777
        if snapshot_verifier_inputs(workspace) != hashes:
            return None
        return BestCandidate(run, hashes, contents, modes)
    except (OSError, ValueError):
        return None


def restore_candidate(workspace: Path, best: BestCandidate, owned: dict[str, str | None]) -> dict[str, Any]:
    current = snapshot_verifier_inputs(workspace)
    changes = {p for p in set(current) | set(best.hashes) if current.get(p) != best.hashes.get(p)}
    if any(path not in owned or current.get(path) != owned[path] for path in changes):
        return {'rolled_back': False, 'reason': 'unowned_workspace_change', 'errors': []}
    for path in changes:
        PathGuard.resolve_target(workspace, path)
        if is_any_test_path(path, workspace=workspace) or (path in best.hashes and path not in best.contents):
            return {'rolled_back': False, 'errors': ['Best-candidate snapshot does not cover changed protected inputs.']}
    snapshot = WorkspaceSnapshot(workspace)
    snapshot._original_contents = {p: best.contents[p] for p in changes if p in best.contents}
    snapshot._original_modes = {p: best.modes[p] for p in snapshot._original_contents}
    snapshot._created_files = changes - set(best.hashes)
    result = snapshot.rollback()
    restored = snapshot_verifier_inputs(workspace)
    digest = lambda values: hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    result.update({'observed_command_revision': digest(current), 'current_revision': digest(restored),
                   'current_verification_state': 'unverified_after_restoration',
                   'requires_reverification': True})
    if restored != best.hashes:
        result['rolled_back'] = False
        result.setdefault('errors', []).append('Best-candidate restoration differs from its complete input revision.')
    return result


def _reconcile_restored_candidate(session: Any, best: BestCandidate, restoration: dict[str, Any]) -> None:
    from onecode.kernel.terminal_loop import _net_modified_paths, _reset_stall_memory
    from onecode.kernel.terminal_prompt_projection import refresh_read_versions
    from onecode.kernel.terminal_static_contracts import refresh_broken_export_contracts

    session._owned_content_hashes = {p: best.hashes.get(p) for p in session._owned_content_hashes}
    session._evidence_state['passed'] = session._evidence_state['total'] = 0
    session._evidence_state['latest_verification_run'] = None
    session._evidence_state['modified'] = _net_modified_paths(session)
    session._evidence_state['last_candidate_restoration'] = dict(restoration)
    session._target_verification = None
    if session._explicit_verifiers is not None:
        session._explicit_verifiers.invalidate()
    changed = sorted(set(restoration.get('restored_files', ())) | set(restoration.get('removed_files', ())))
    for path in changed:
        _reset_stall_memory(session, modified_path=path)
    refresh_read_versions(session)
    session._symbol_index = None
    refresh_broken_export_contracts(session)
    session._pending_regime_shift_recheck = False
    session._gate_snapshot.commit()
    session._last_write_undo.clear()


def record_terminal_candidate(session: Any, run: VerificationRun) -> dict[str, Any] | None:
    candidates = session._evidence_state.setdefault('best_candidates', {})
    alerts = session._evidence_state.setdefault('regression_alerts', {})
    key = selection_key(run)
    best = candidates.get(key)
    comparison = compare_verification_runs(best.run, run) if best else None
    if comparison is not None and comparison.comparable and not comparison.lost_passed:
        alerts.pop(key, None)
    if best is None or comparison is not None and comparison.progress:
        candidate = capture_candidate(session.workspace, run)
        if candidate is not None:
            candidates[key] = candidate
        return None if comparison is None else comparison_to_dict(comparison)
    assert comparison is not None
    result = comparison_to_dict(comparison)
    if comparison.lost_passed or comparison.unknown_previous_passes:
        alerts[key] = result
    if comparison.comparable and comparison.lost_passed:
        try:
            result['restoration'] = restore_candidate(session.workspace, best, session._owned_content_hashes)
        except (OSError, ValueError) as exc:
            result['restoration'] = {'rolled_back': False, 'errors': [str(exc)]}
        result['requires_reverification'] = True
        alerts[key] = result
        if result['restoration'].get('rolled_back'):
            _reconcile_restored_candidate(session, best, result['restoration'])
        elif result['restoration'].get('errors'):
            session._candidate_restore_error = True
    return result


def _complete_explicit_runs(session: Any, results: list[dict[str, Any]]) -> dict[str, VerificationRun] | None:
    """Admit a complete declared group without mutating candidate or alert state."""
    specs = {spec.id: spec for spec in session.verifier_specs or ()}
    if not specs or len(results) != len(specs):
        return None
    runs: dict[str, VerificationRun] = {}
    for row in results:
        identity = row.get('id')
        if not isinstance(identity, str) or identity not in specs or identity in runs or row.get('required') is not True:
            return None
        raw = row.get('verification_run')
        if not isinstance(raw, dict):
            # Non-structured verifiers still control acceptance in the gate;
            # their structured subset cannot establish a joint repair frontier.
            return None
        try:
            run = VerificationRun.from_dict(raw)
        except (ValueError, TypeError, KeyError):
            return None
        if not compare_verification_runs(run, run).comparable:
            return None
        spec = specs[identity]
        if (normalized_verification_command(run.command) != normalized_verification_command(spec.command)
                or run.cwd != spec.cwd
                or row.get('status') != ('passed' if run.returncode == 0 else 'failed')):
            return None
        runs[identity] = run
    try:
        sources, tests = snapshot_verification_files(session.workspace)
    except (OSError, ValueError):
        return None
    if any(run.source_hashes != sources or run.test_hashes != tests for run in runs.values()):
        return None
    return dict(sorted(runs.items()))


def _restore_explicit_candidate(session: Any, best: BestExplicitCandidate,
                                comparisons: dict[str, Any], runs: dict[str, VerificationRun]) -> None:
    """Restore the common accepted revision once, preserving every rejected result."""
    alerts = session._evidence_state.setdefault('regression_alerts', {})
    try:
        restoration = restore_candidate(session.workspace, best.snapshot, session._owned_content_hashes)
    except (OSError, ValueError) as exc:
        restoration = {'rolled_back': False, 'errors': [str(exc)]}
    # Carry this executed group's rejected results across gate invalidation.
    # This is historical evidence only, never a current verifier receipt.
    session.__dict__['_pending_candidate_restorations'] = {
        selection_key(run): {'verifier_id': identity, 'verification_run': run.to_dict(),
                             'restoration': deepcopy(restoration)}
        for identity, run in runs.items()}
    for identity, comparison in comparisons.items():
        if comparison['regressed']:
            result = {**comparison, 'restoration': restoration, 'requires_reverification': True}
            alerts[selection_key(best.runs[identity])] = result
            session._evidence_state['latest_verification_comparison'] = result
    session._evidence_state['passed'] = session._evidence_state['total'] = 0
    session._evidence_state['latest_verification_run'] = None
    if restoration.get('rolled_back'):
        _reconcile_restored_candidate(session, best.snapshot, restoration)
    elif restoration.get('errors'):
        session._candidate_restore_error = True


def record_explicit_candidates(session: Any, results: list[dict[str, Any]]) -> bool:
    """Compare a whole declared group, then commit it or restore its common revision.

    Unsupported/incomplete evidence never promotes a structured subset. Return
    True only when restoration was attempted; current receipts then need revalidation.
    """
    state = session._evidence_state
    best: BestExplicitCandidate | None = state.get('best_explicit_candidate')
    runs = _complete_explicit_runs(session, results)
    if runs is None or best is not None and best.runs.keys() != runs.keys():
        if best is not None:
            alerts = state.setdefault('regression_alerts', {})
            for run in best.runs.values():
                alerts[selection_key(run)] = {'comparable': False, 'progress': False, 'regressed': True,
                    'reasons': ['incomplete_declared_candidate_batch'], 'new_passed': [], 'lost_passed': [],
                    'unknown_previous_passes': sorted(run.passed_ids)}
        return False
    joint = (compare_checked_results(
        {'verifier_results': [{'id': identity, 'verification_run': run.to_dict()}
                              for identity, run in best.runs.items()]},
        {'verifier_results': [{'id': identity, 'verification_run': run.to_dict()}
                              for identity, run in runs.items()]}) if best is not None else None)
    comparisons = joint['per_verifier'] if joint is not None else {}
    if joint is not None and not joint['comparable']:
        alerts = state.setdefault('regression_alerts', {})
        assert best is not None
        for identity, comparison in comparisons.items():
            if not comparison['comparable']:
                alerts[selection_key(best.runs[identity])] = comparison
        return False
    if joint is not None and joint['regressed']:
        assert best is not None
        _restore_explicit_candidate(session, best, comparisons, runs)
        return True

    # Prepare the single physical snapshot before publishing any member. A
    # failed capture leaves the prior joint and per-selection candidates intact.
    if best is None or joint is not None and joint['progress']:
        first = next(iter(runs.values()))
        snapshot = capture_candidate(session.workspace, first)
        if snapshot is None:
            return False
        try:
            sources, tests = snapshot_verification_files(session.workspace)
        except (OSError, ValueError):
            return False
        gate_revision = getattr(session._explicit_verifiers, '_revision', None)
        if (sources != first.source_hashes or tests != first.test_hashes
                or gate_revision is not None and snapshot.hashes != gate_revision):
            return False
        candidates = dict(state.get('best_candidates', {}))
        candidates.update({selection_key(run): replace(snapshot, run=run) for run in runs.values()})
        state['best_candidates'] = candidates
        state['best_explicit_candidate'] = BestExplicitCandidate(runs, snapshot)
    alerts = state.setdefault('regression_alerts', {})
    for run in runs.values():
        alerts.pop(selection_key(run), None)
    state['passed'] = sum(len(run.passed_ids) for run in runs.values())
    state['total'] = sum(len(run.collected_ids) for run in runs.values())
    state['latest_verification_run'] = next(reversed(runs.values()))
    state['latest_verification_comparison'] = joint
    return False

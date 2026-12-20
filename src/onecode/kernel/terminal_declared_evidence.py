"""Append declared-verifier observations without borrowing mutable gate history."""
from copy import deepcopy
from typing import Any

from onecode.kernel.verification_evidence import VerificationRun, snapshot_verification_files
from onecode.kernel.verification_failure import valid_complete_run
from onecode.kernel.verification_identity import normalized_verification_command


def capture_declared_runs(session: Any) -> list[dict[str, Any]]:
    """Capture only this finish attempt's structured, input-bound executions."""
    gate = session._explicit_verifiers
    if gate is None or gate.integrity_error:
        return []
    try:
        sources, tests = snapshot_verification_files(session.workspace)
    except (OSError, ValueError):
        return []
    specs = {spec.id: spec for spec in gate.specs}
    captured = []
    for result in gate.results:
        spec = specs.get(result.get('id'))
        raw = result.get('verification_run')
        if spec is None or not isinstance(raw, dict):
            continue
        try:
            run = VerificationRun.from_dict(raw)
        except (ValueError, TypeError, KeyError):
            continue
        if (not valid_complete_run(run)
                or normalized_verification_command(run.command) != normalized_verification_command(spec.command)
                or run.returncode != result.get('exit_code')
                or (session.workspace / run.cwd).resolve() != (session.workspace / spec.cwd).resolve()):
            continue
        current = dict(run.source_hashes) == sources and dict(run.test_hashes) == tests
        captured.append({'verifier_id': spec.id, 'status': result['status'], 'revision_current': current,
                         'verification_run': deepcopy(raw)})
    return captured


def append_declared_evidence(session: Any, action: Any, evidence: dict[str, Any]) -> None:
    """Transfer a one-attempt snapshot; later gate invalidation cannot erase it."""
    if action.action_type != 'finish':
        return
    records = session.__dict__.pop('_pending_declared_verification_runs', [])
    if records:
        evidence['declared_verification_runs'] = records
    restorations = session.__dict__.pop('_pending_candidate_restorations', {})
    if restorations:
        evidence['candidate_restorations'] = deepcopy(restorations)

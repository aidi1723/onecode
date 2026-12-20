"""Interpret measured contracts separately from continuous geometric signs."""
from typing import Any, Mapping, Sequence


def projection_diagnostics(evidence: Mapping[str, Any], coords: Sequence[float],
                           confidence: Sequence[float], code: int) -> dict[str, Any]:
    states = ['unmeasured'] * 6
    for index, passed_key, total_key in ((0, 'ast_valid_files', 'total_files'),
                                          (1, 'passed_assertions', 'total_assertions')):
        passed, total = evidence.get(passed_key), evidence.get(total_key)
        if type(passed) is int and type(total) is int and 0 <= passed <= total and total > 0:
            states[index] = 'satisfied' if passed == total else 'confirmed_defect'
    if type(evidence.get('workspace_files')) is int and evidence['workspace_files'] > 0:
        states[2] = 'locality_observation'
    if type(evidence.get('max_turns')) is int and evidence['max_turns'] > 0:
        states[3] = 'resource_observation'
    breaches = evidence.get('boundary_breaches')
    if type(breaches) is int and breaches >= 0:
        states[4] = 'satisfied' if breaches == 0 else 'confirmed_defect'
    certified = evidence.get('verification_certified') is True
    if certified:
        states[5] = 'verified_goal'
    elif evidence.get('goal_progress') is not None:
        states[5] = 'progress_observation'
    return {'status_code': code, 'semantics': 'coordinate_signs_not_contract_verdicts',
            'authority': 'advisory_only', 'verification_certified': certified,
            'dimensions': [{'line': index, 'coordinate': coords[index],
                            'confidence': confidence[index], 'positive_projection': bool(code & (1 << index)),
                            'state': state} for index, state in enumerate(states)]}


def evidence_remediation_step(code: int, evidence: Mapping[str, Any], *, verifier_available: bool) -> dict[str, object]:
    from onecode.kernel.hypercube_vector import StateVector6D

    vector = StateVector6D.from_evidence(evidence)
    diagnosis = projection_diagnostics(evidence, vector.coords, vector.confidence, code)
    states = [item['state'] for item in diagnosis['dimensions']]
    target: int | None = next((index for index in (4, 0, 1) if states[index] == 'confirmed_defect'), None)
    actions = {4: 'restore_boundary', 0: 'repair_syntax', 1: 'run_verification'}
    if target is None:
        target = next((index for index in (0, 1, 4) if states[index] == 'unmeasured'), None)
        actions = {0: 'measure_syntax', 1: 'run_verification', 4: 'inspect_boundary'}
    if target is None:
        target = next((index for index in (2, 3) if not code & (1 << index)), None)
        actions = {2: 'inspect_workspace', 3: 'inspect_budget'}
    if target is None and states[5] != 'verified_goal':
        target, actions = 5, {5: 'measure_progress'}
    action = actions[target] if target is not None else 'report_verified_evidence'
    if target == 1 and not verifier_available:
        action = 'static_contract_recheck'
    return {'source_code': code, 'target_line': target, 'zhi_gua_code': code,
            'remediation_action': action, 'measurement_state': states[target] if target is not None else 'verified_goal',
            'authority': 'advisory_only', 'projection_is_verdict': False,
            'unsatisfied_count': 6 - code.bit_count(), 'unsatisfied_after': 6 - code.bit_count(),
            'confirmed_defect_count': states.count('confirmed_defect')}

"""Explicit audited adoption of a reviewed workspace after unresolved effects.

This is a new operator-approved baseline, never a claim that rollback or tests
succeeded. Historical integrity failures remain in the authenticated WAL.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from onecode.kernel.context import create_context
from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
from onecode.kernel.wal import read_validated_global_wal_entries, wal_entry_hash


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def recovery_preview(workspace: Path) -> dict[str, Any]:
    entries = read_validated_global_wal_entries(workspace)
    inputs = snapshot_verifier_inputs(workspace)
    return {'wal_head': entries[-1]['hash'] if entries else None, 'input_sha256': _digest(inputs),
            'input_files': len(inputs), 'action': 'adopt_reviewed_baseline', 'verified': False}


def adopt_workspace_baseline(workspace: Path, *, expected_wal_head: str, expected_input_sha256: str,
                             reason: str) -> dict[str, Any]:
    from onecode.kernel.checkpoint import atomic_write_json, write_global_wal

    if not reason.strip():
        raise ValueError('recovery requires an operator reason')
    preview = recovery_preview(workspace)
    if preview['wal_head'] != expected_wal_head or preview['input_sha256'] != expected_input_sha256:
        raise ValueError('recovery baseline changed; review a new preview')
    inputs = snapshot_verifier_inputs(workspace)
    if _digest(inputs) != expected_input_sha256:
        raise ValueError('recovery inputs changed during adoption')
    run_id = 'recovery-' + uuid4().hex
    context = create_context(workspace, run_id=run_id)
    evidence = {'version': 1, 'kind': 'operator_baseline_adoption', 'wal_head': expected_wal_head,
                'input_sha256': expected_input_sha256, 'inputs': inputs, 'reason': reason.strip()[:2000]}
    evidence['hash'] = wal_entry_hash(evidence)
    evidence_path = context.evidence_root / 'recovery-baseline.json'
    atomic_write_json(evidence_path, evidence)
    result: dict[str, Any] = {'run_id': run_id, 'status': 'completed', 'reason': None, 'partial': False, 'evidence_mode': 'wal',
              'intent_type': 'noop', 'requested_count': 0, 'completed_count': 0, 'skipped_count': 0, 'failed_count': 0,
              'assets': [], 'delivery_status': 'unverified', 'next_action': 'verify', 'verifier_passed': False,
              'workspace_recovery': {'version': 1, 'kind': evidence['kind'], 'wal_head': expected_wal_head,
                                     'input_sha256': expected_input_sha256,
                                     'evidence_path': evidence_path.relative_to(workspace.resolve()).as_posix()}}
    write_global_wal(context, result, expected_wal_head=expected_wal_head)
    return result


def recovered_workspace_matches(workspace: Path, entry: dict[str, Any]) -> bool:
    from onecode.kernel.path_guard import PathGuard

    recovery = entry.get('wr')
    if not isinstance(recovery, dict) or recovery.get('version') != 1 or recovery.get('kind') != 'operator_baseline_adoption':
        return False
    try:
        relative = recovery['evidence_path']
        if not isinstance(relative, str) or not relative.startswith('.onecode/runs/recovery-'):
            return False
        target = PathGuard.resolve_contained(workspace, relative)
        with PathGuard.open_contained(target, workspace.resolve()) as handle:
            evidence = json.loads(handle.read(4 * 1024 * 1024))
        if not isinstance(evidence, dict) or not isinstance(evidence.get('hash'), str):
            return False
        if not hmac.compare_digest(evidence['hash'], wal_entry_hash(evidence)):
            return False
        inputs = evidence.get('inputs')
        return (isinstance(inputs, dict) and evidence.get('kind') == recovery['kind']
                and evidence.get('wal_head') == recovery.get('wal_head')
                and evidence.get('input_sha256') == recovery.get('input_sha256') == _digest(inputs)
                and inputs == snapshot_verifier_inputs(workspace))
    except (OSError, ValueError, KeyError, TypeError):
        return False

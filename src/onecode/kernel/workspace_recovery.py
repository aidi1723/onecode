"""Explicit audited adoption of a reviewed workspace after unresolved effects.

This is a new operator-approved baseline, never a claim that rollback or tests
succeeded. Historical integrity failures remain in the authenticated WAL.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from onecode.kernel.context import create_context
from onecode.kernel.evidence_io import atomic_write_bytes, file_lock
from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
from onecode.kernel.wal import (
    inspect_global_wal_tail_corruption,
    read_validated_global_wal_entries,
    wal_entry_hash,
)
from onecode.kernel.workspace_lock import workspace_execution_lock

MAX_RECOVERY_EVIDENCE_BYTES = 64 * 1024 * 1024


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _wal_head_token(tail_info: dict[str, Any]) -> str:
    last_valid = tail_info.get('last_valid_hash')
    if isinstance(last_valid, str) and last_valid:
        return last_valid
    return f"corrupt-tail:{str(tail_info['corrupt_tail_sha256'])[:16]}"


def recovery_preview(workspace: Path) -> dict[str, Any]:
    try:
        entries = read_validated_global_wal_entries(workspace)
    except ValueError:
        tail_info = inspect_global_wal_tail_corruption(workspace)
        if tail_info is None:
            raise
        inputs = snapshot_verifier_inputs(workspace)
        return {
            'wal_head': _wal_head_token(tail_info),
            'wal_corrupt_tail': True,
            'valid_entry_count': tail_info['valid_entry_count'],
            'corrupt_tail_bytes': tail_info['corrupt_tail_bytes'],
            'corrupt_tail_sha256': tail_info['corrupt_tail_sha256'],
            'input_sha256': _digest(inputs),
            'input_files': len(inputs),
            'action': 'repair_wal_tail_and_adopt_baseline',
            'verified': False,
        }
    inputs = snapshot_verifier_inputs(workspace)
    return {'wal_head': entries[-1]['hash'] if entries else None, 'input_sha256': _digest(inputs),
            'input_files': len(inputs), 'action': 'adopt_reviewed_baseline', 'verified': False}


def adopt_workspace_baseline(workspace: Path, *, expected_wal_head: str, expected_input_sha256: str,
                             reason: str) -> dict[str, Any]:
    from onecode.kernel.checkpoint import atomic_write_json, write_global_wal

    if not reason.strip():
        raise ValueError('recovery requires an operator reason')
    with workspace_execution_lock(workspace):
        preview = recovery_preview(workspace)
        if preview['wal_head'] != expected_wal_head or preview['input_sha256'] != expected_input_sha256:
            raise ValueError('recovery baseline changed; review a new preview')
        inputs = snapshot_verifier_inputs(workspace)
        if _digest(inputs) != expected_input_sha256:
            raise ValueError('recovery inputs changed during adoption')
        evidence: dict[str, Any] = {
            'version': 1,
            'kind': 'operator_baseline_adoption',
            'wal_head': expected_wal_head,
            'input_sha256': expected_input_sha256,
            'inputs': inputs,
            'reason': reason.strip()[:2000],
        }
        evidence['hash'] = wal_entry_hash(evidence)
        encoded_size = len(json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')) + 1
        if encoded_size > MAX_RECOVERY_EVIDENCE_BYTES:
            raise ValueError('recovery baseline exceeds maximum size')

        run_id = 'recovery-' + uuid4().hex
        context = create_context(workspace, run_id=run_id)
        evidence_path = context.evidence_root / 'recovery-baseline.json'
        atomic_write_json(evidence_path, evidence, compact=True)
        recovery_meta: dict[str, Any] = {
            'version': 1,
            'kind': evidence['kind'],
            'wal_head': expected_wal_head,
            'input_sha256': expected_input_sha256,
            'evidence_path': evidence_path.relative_to(workspace.resolve()).as_posix(),
        }
        result: dict[str, Any] = {
            'run_id': run_id, 'status': 'completed', 'reason': None, 'partial': False, 'evidence_mode': 'wal',
            'intent_type': 'noop', 'requested_count': 0, 'completed_count': 0, 'skipped_count': 0, 'failed_count': 0,
            'assets': [], 'delivery_status': 'unverified', 'next_action': 'verify', 'verifier_passed': False,
            'workspace_recovery': recovery_meta,
        }
        if preview.get('wal_corrupt_tail'):
            wal_path = workspace.resolve() / '.onecode' / 'global-ledger.jsonl'
            with file_lock(wal_path.with_suffix('.lock')):
                tail_info = inspect_global_wal_tail_corruption(workspace)
                if tail_info is None or _wal_head_token(tail_info) != expected_wal_head:
                    raise ValueError('recovery baseline changed; review a new preview')
                if tail_info['corrupt_tail_sha256'] != preview['corrupt_tail_sha256']:
                    raise ValueError('recovery baseline changed; review a new preview')
                quarantine_path = context.evidence_root / 'wal-corrupt-tail.bin'
                atomic_write_bytes(quarantine_path, tail_info['corrupt_tail_raw'], mode=0o600)
                with wal_path.open('r+b') as wal_handle:
                    wal_handle.truncate(tail_info['valid_prefix_bytes'])
                    wal_handle.flush()
                    os.fsync(wal_handle.fileno())
                recovery_meta['repaired_corrupt_tail_sha256'] = tail_info['corrupt_tail_sha256']
                recovery_meta['repaired_corrupt_tail_bytes'] = tail_info['corrupt_tail_bytes']
                recovery_meta['quarantine_path'] = quarantine_path.relative_to(workspace.resolve()).as_posix()
                post_repair_head = tail_info['last_valid_hash']
            write_global_wal(context, result, expected_wal_head=post_repair_head)
        else:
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
            raw = handle.read(MAX_RECOVERY_EVIDENCE_BYTES + 1)
        if len(raw) > MAX_RECOVERY_EVIDENCE_BYTES:
            return False
        evidence = json.loads(raw)
        if not isinstance(evidence, dict) or not isinstance(evidence.get('hash'), str):
            return False
        if not hmac.compare_digest(evidence['hash'].encode('utf-8'), wal_entry_hash(evidence).encode('utf-8')):
            return False
        inputs = evidence.get('inputs')
        return (isinstance(inputs, dict) and evidence.get('kind') == recovery['kind']
                and evidence.get('wal_head') == recovery.get('wal_head')
                and evidence.get('input_sha256') == recovery.get('input_sha256') == _digest(inputs)
                and inputs == snapshot_verifier_inputs(workspace))
    except (OSError, ValueError, KeyError, TypeError):
        return False

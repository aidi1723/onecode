"""Authenticated current-revision verifier reuse across terminal/wrapper/CLI."""
from dataclasses import asdict
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any, Sequence

from onecode.kernel.verifier import VerifierSpec, is_non_certifying_verifier_result
from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
from onecode.kernel.wal import wal_entry_hash


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def _identity(workspace: Path, specs: Sequence[VerifierSpec], sandbox: Any) -> dict[str, Any]:
    return {'workspace': str(workspace.resolve()), 'specs': [asdict(spec) for spec in specs],
            'sandbox': asdict(sandbox) if sandbox is not None else None}


def issue_verifier_receipt(workspace: Path, specs: Sequence[VerifierSpec], sandbox: Any,
                           results: list[dict], revision: dict[str, str]) -> dict | None:
    if (not specs or len(results) != len(specs)
            or [item.get('id') for item in results] != [spec.id for spec in specs]
            or any(item.get('status') != 'passed' for item in results)
            or all(is_non_certifying_verifier_result(item) for item in results)):
        return None
    try:
        if snapshot_verifier_inputs(workspace) != revision:
            return None
    except (OSError, ValueError):
        return None
    receipt = {'version': 1, 'identity': _hash(_identity(workspace, specs, sandbox)),
               'inputs': _hash(revision), 'results': _hash(results)}
    receipt['hash'] = wal_entry_hash(receipt)
    return receipt


def verifier_receipt_is_current(result: dict, workspace: Path, specs: Sequence[VerifierSpec], sandbox: Any) -> bool:
    receipt = result.get('verifier_receipt')
    results = result.get('verifier_results')
    if result.get('verifier_integrity_error') or not isinstance(receipt, dict) or not isinstance(results, list):
        return False
    if (not specs or len(results) != len(specs)
            or any(item.get('status') != 'passed' for item in results)
            or all(is_non_certifying_verifier_result(item) for item in results)):
        return False
    try:
        return (receipt.get('version') == 1 and isinstance(receipt.get('hash'), str)
                and hmac.compare_digest(receipt['hash'], wal_entry_hash(receipt))
                and receipt.get('identity') == _hash(_identity(workspace, specs, sandbox))
                and receipt.get('results') == _hash(results)
                and receipt.get('inputs') == _hash(snapshot_verifier_inputs(workspace)))
    except (OSError, ValueError, TypeError):
        return False

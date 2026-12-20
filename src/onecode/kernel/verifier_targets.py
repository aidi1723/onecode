"""Validate explicit public verifier policies before model execution begins."""
from collections.abc import Sequence
from pathlib import Path

from onecode.kernel.verifier import VerifierSpec, resolve_verifier_cwd, verifier_command_allowed


def normalize_verifier_specs(workspace: Path, specs: Sequence[VerifierSpec]) -> tuple[VerifierSpec, ...]:
    normalized = []
    seen: set[str] = set()
    for spec in specs:
        if not isinstance(spec, VerifierSpec):
            raise ValueError("explicit verifier must be a VerifierSpec")
        if spec.id in seen:
            raise ValueError(f"duplicate verifier id: {spec.id}")
        if not verifier_command_allowed(spec.command):
            raise ValueError(f"verifier command is not allowed: {spec.id}")
        resolve_verifier_cwd(workspace, spec.cwd)
        seen.add(spec.id)
        normalized.append(VerifierSpec(spec.id, list(spec.command), spec.cwd, spec.timeout_ms))
    return tuple(normalized)

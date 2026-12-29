"""Revision-bound execution of explicitly declared verifier contracts."""
from __future__ import annotations

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable, Sequence

from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_verification import format_failure_output
from onecode.kernel.verifier import VerifierSpec, is_non_certifying_verifier_result, run_verifier
from onecode.kernel.verifier_targets import normalize_verifier_specs


def _failed_result(spec: VerifierSpec, reason: str, detail: str) -> dict[str, Any]:
    return {'id': spec.id, 'status': 'failed', 'reason': reason, 'exit_code': None,
            'stdout_tail': '', 'stderr_tail': detail, 'required': True,
            'command': list(spec.command), 'cwd': spec.cwd}


class ExplicitVerifierGate:
    """A nonempty collection must pass together on one unchanged local revision."""

    def __init__(self, workspace: Path, specs: Sequence[VerifierSpec], sandbox_config: SandboxConfig | None,
                 *, read_only: bool = False) -> None:
        self.workspace = workspace.resolve()
        self.specs = normalize_verifier_specs(self.workspace, specs)
        if sandbox_config is not None and sandbox_config.workspace.resolve() != self.workspace:
            raise ValueError('verifier sandbox workspace mismatch')
        self.sandbox_config = (replace(sandbox_config, workspace_read_only=True)
                               if sandbox_config is not None and read_only else sandbox_config)
        self.results: list[dict[str, Any]] = []
        self.previous_results: list[dict[str, Any]] = []
        self.integrity_error: str | None = None
        self._revision: dict[str, str] | None = None
        self._passed = False
        self.execution_generation = 0

    def invalidate(self) -> None:
        if self.results:
            self.previous_results = self.results
        self.results = ([row for row in self.results if row.get('status') != 'passed']
                        if self.integrity_error else [])
        self._passed = False
        self._revision = None

    def current(self) -> bool:
        if self.integrity_error or not self.specs or self._revision is None:
            return False
        try:
            from onecode.kernel.verifier_inputs import snapshot_verifier_inputs

            if self._revision == snapshot_verifier_inputs(self.workspace):
                return self._passed
        except (OSError, ValueError):
            pass
        self.invalidate()
        return False

    def run(self, after_each: Callable[[], str | None] | None = None) -> bool:
        from onecode.kernel.verifier_inputs import snapshot_verifier_inputs

        if self.integrity_error:
            return False
        if self.current():
            return True
        self.execution_generation += 1
        self.invalidate()
        self.results = []
        if not self.specs:
            return False
        try:
            before = snapshot_verifier_inputs(self.workspace)
        except (OSError, ValueError, RuntimeError):
            self.results.append(_failed_result(self.specs[0], 'read_error',
                'Workspace inputs could not be observed before verifier dispatch.'))
            return False
        for index, spec in enumerate(self.specs):
            if index:
                try:
                    same_revision = snapshot_verifier_inputs(self.workspace) == before
                except (OSError, ValueError, RuntimeError):
                    self.integrity_error = 'read_error'
                else:
                    if not same_revision:
                        self.integrity_error = 'asset_hash_mismatch'
                if self.integrity_error:
                    self.results.append(_failed_result(spec, self.integrity_error,
                        'Workspace inputs changed or could not be observed between declared verifiers.'))
                    return False
            try:
                verdict = run_verifier(self.workspace, spec, sandbox_config=self.sandbox_config)
                result = {**asdict(verdict), 'required': True}
            except (OSError, ValueError, RuntimeError):
                self.integrity_error = 'read_error'
                result = _failed_result(spec, 'read_error',
                    'Verifier dispatch outcome could not be observed; no receipt was issued.')
            try:
                guard_reason = after_each() if after_each is not None else None
            except (OSError, ValueError, RuntimeError):
                guard_reason = 'read_error'
            try:
                after = snapshot_verifier_inputs(self.workspace)
            except (OSError, ValueError, RuntimeError):
                after = None
            if after is None or guard_reason == 'read_error':
                self.integrity_error = 'read_error'
                result.update(status='failed', reason='read_error',
                              stderr_tail='Verifier integrity could not be observed after dispatch; no receipt was issued.')
            if after is not None and after != before:
                self.integrity_error = 'asset_hash_mismatch'
                result.update(status='failed', reason='verifier_failed',
                              stderr_tail='Verifier changed workspace inputs; no current-revision receipt was issued.')
            if guard_reason and guard_reason != 'read_error':
                self.integrity_error = 'asset_hash_mismatch'
                result.update(status='failed', reason=guard_reason,
                              stderr_tail='Declared verifier violated a workspace integrity boundary.')
            self.results.append(result)
            if self.integrity_error:
                return False
        self._passed = bool(len(self.results) == len(self.specs)
                            and all(result['status'] == 'passed' for result in self.results))
        self._revision = before
        return self._passed

    def prompt(self) -> str:
        self.current()  # External edits and rollbacks also invalidate published passes.
        rows = ['Declared acceptance targets (all required on the current revision; submit finish to run them):']
        rows.extend(f'- {spec.id}: command={spec.command!r}; cwd={spec.cwd!r}; timeout_ms={spec.timeout_ms!r}'
                    for spec in self.specs)
        groups = [('Latest declared acceptance results:', self.results)]
        if self.previous_results and (not self.results or len(self.results) < len(self.specs)):
            groups.append(('Historical acceptance attempt (invalidated; not evidence for the current revision):',
                           self.previous_results))
        for label, results in groups:
            if not results:
                continue
            rows.append(label)
            for result in results:
                rows.append(f"- {result['id']}: status={result['status']}; reason={result.get('reason')}; "
                            f"exit_code={result.get('exit_code')}")
                feedback = format_failure_output(result.get('stdout_tail', ''), result.get('stderr_tail', ''), 1600)
                if feedback:
                    rows.append(feedback)
        return '\n'.join(rows)

    def failure_summary(self) -> str:
        failed = [result for result in self.results if result.get('status') != 'passed']
        return 'Cannot finish: declared acceptance is incomplete.\n' + '\n'.join(
            f"{result['id']}: reason={result.get('reason')}; exit_code={result.get('exit_code')}\n"
            + format_failure_output(result.get('stdout_tail', ''), result.get('stderr_tail', ''), 1800)
            for result in failed)

    def is_certifying_pass(self) -> bool:
        return self.current() and any(not is_non_certifying_verifier_result(item) for item in self.results)

    def receipt(self) -> dict[str, Any] | None:
        from onecode.kernel.verifier_receipts import issue_verifier_receipt

        if not self.current() or self._revision is None:
            return None
        return issue_verifier_receipt(self.workspace, self.specs, self.sandbox_config, self.results, self._revision)

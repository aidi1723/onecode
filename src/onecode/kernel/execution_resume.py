"""Durable, input-bound receipts for execution-plan calls.

Started calls are not proof of non-execution. Failed/unfinished effectful calls
require reconciliation; completed calls can be reused only for the same plan.
"""

import hashlib
import json
import os
import secrets
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import RLock
from typing import Any, Iterator

from onecode.kernel.evidence_io import canonical_json_line
from onecode.kernel.execution_contracts import ExecutionPlan, ExecutionStep, ToolCallSpec
from onecode.kernel.path_guard import PathGuard, _write_parent_fd
from onecode.kernel.run_id import validate_run_id
from onecode.kernel.wal import wal_entry_hash


READ_TOOLS = frozenset({'read_text', 'list_files', 'search_text', 'glob_files', 'outline', 'git_status', 'git_diff'})


class ExecutionResumeError(ValueError):
    def __init__(self, reason: str, detail: str = '') -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(detail or reason)


def _digest(value: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json_line(value).encode()).hexdigest()


def _call_digest(call: ToolCallSpec) -> str:
    return _digest({'tool_name': call.tool_name, 'params': call.params})


def _artifact_digest(workspace: Path, relative: str) -> str:
    digest = hashlib.sha256()
    with PathGuard.open_read_target(workspace, relative) as handle:
        for block in iter(lambda: handle.read(1_048_576), b''):
            digest.update(block)
    return digest.hexdigest()


def _plan_digest(plan: ExecutionPlan) -> str:
    return _digest({'task': plan.task, 'steps': [
        {'id': step.id, 'description': step.description, 'depends_on': step.depends_on, 'mode': step.mode,
         'calls': [{'tool': call.tool_name, 'input_sha256': _call_digest(call)} for call in step.tool_calls]}
        for step in plan.steps
    ]})


def _effective_artifacts(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    latest = deepcopy(data.get('prior_artifacts', {}))
    for record in sorted(data['operations'].values(), key=lambda row: row['sequence']):
        if record.get('state') == 'completed' and isinstance(record.get('artifact'), dict):
            artifact = record['artifact']
            latest[artifact['path']] = dict(artifact)
    return latest


def _validate_artifact_set(workspace: Path, artifacts: dict[str, dict[str, Any]]) -> None:
    for path, artifact in artifacts.items():
        if (not isinstance(path, str) or not isinstance(artifact, dict) or artifact.get('path') != path
                or not isinstance(artifact.get('sha256'), str)):
            raise ExecutionResumeError('source_evidence_corrupt', 'invalid artifact receipt')
        try:
            digest = _artifact_digest(workspace, path)
        except (OSError, ValueError) as exc:
            raise ExecutionResumeError('resume_artifact_mismatch', path) from exc
        if digest != artifact['sha256']:
            raise ExecutionResumeError('resume_artifact_mismatch', path)


@contextmanager
def execution_lease(workspace: Path, run_id: str, *, create: bool = True) -> Iterator[None]:
    """Refuse simultaneous execution/resumption of the same run identity."""
    import fcntl

    if create:
        workspace.mkdir(parents=True, exist_ok=True)
    root = workspace.resolve() / '.onecode' / 'runs' / validate_run_id(run_id)
    entered = False
    try:
        with _write_parent_fd(workspace.resolve(), (root / '.execution.lock').relative_to(workspace.resolve()),
                              create=create) as directory_fd:
            fd = os.open('.execution.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ExecutionResumeError('source_run_active', run_id) from exc
                entered = True
                yield
            finally:
                os.close(fd)
    except OSError as exc:
        if entered:
            raise
        raise ExecutionResumeError('source_evidence_corrupt' if not create else 'unsafe_evidence_path', str(exc)) from exc


def _read_journal(path: Path, workspace: Path, source: str, seen: frozenset[str] = frozenset()) -> dict[str, Any]:
    try:
        with PathGuard.open_contained(path, workspace.resolve()) as handle:
            data = json.loads(handle.read())
        if (not isinstance(data, dict) or data.get('version') != 1 or data.get('run_id') != source
                or data.get('workspace') != str(workspace.resolve()) or not isinstance(data.get('operations'), dict)
                or data.get('domain') != 'execution-operations-v1'
                or data.get('hash') != wal_entry_hash(data)):
            raise ValueError('invalid operation journal')
        previous = data.get('previous_revision')
        if previous is not None:
            if (not isinstance(previous, str) or len(previous) != 64
                    or any(c not in '0123456789abcdef' for c in previous) or previous in seen or len(seen) >= 100):
                raise ValueError('invalid operation archive chain')
            archived = _read_journal(path.with_name('execution-operations-' + previous + '.json'),
                                     workspace, source, seen | {previous})
            if archived['hash'] != previous:
                raise ValueError('operation archive digest mismatch')
        # A normal finalized run also has checkpoint evidence. Do not let the
        # journal bypass corruption there; an interrupted pre-finalization run
        # may legitimately have only the durable operation journal.
        manifest = path.parent / 'manifest.json'
        if not manifest.exists() and (data.get('finalized') is True or (path.parent / 'ledger.json').exists()):
            raise ValueError('missing finalized source manifest')
        if manifest.exists():
            from onecode.kernel.run_inspection import inspect_run

            code, inspected = inspect_run(workspace, source)
            if code != 0 or inspected.get('status') in {'missing', 'corrupt'}:
                raise ValueError(str(inspected.get('corrupt_reason') or 'invalid source evidence'))
        return data
    except (OSError, ValueError, UnicodeError) as exc:
        raise ExecutionResumeError('source_evidence_corrupt', str(exc)) from exc


class ExecutionJournal:
    def __init__(self, workspace: Path, run_id: str, plan: ExecutionPlan, source: str | None) -> None:
        self.workspace = workspace.resolve()
        self.run_id = validate_run_id(run_id)
        self.path = self.workspace / '.onecode' / 'runs' / self.run_id / 'execution-operations.json'
        self.lock = RLock()
        self.plan_sha256 = _plan_digest(plan)
        self.source = source
        self.source_operations: dict[str, Any] = {}
        self.prior_artifacts: dict[str, dict[str, Any]] = {}
        self.expected = {
            f'{step.id}:{index}': (step, index, call)
            for step in plan.steps for index, call in enumerate(step.tool_calls)
        }
        previous_hash = None
        if self.path.exists():
            previous = _read_journal(self.path, self.workspace, self.run_id)
            if source is not None or previous.get('plan_sha256') == self.plan_sha256:
                raise ExecutionResumeError('run_id_already_used')
            if any(record.get('state') != 'completed' and record.get('tool_name') not in READ_TOOLS
                   for record in previous['operations'].values()):
                raise ExecutionResumeError('run_id_already_used', 'unresolved effects in previous revision')
            previous_hash = previous['hash']
            self.prior_artifacts = _effective_artifacts(previous)
            _validate_artifact_set(self.workspace, self.prior_artifacts)
            archive = self.path.with_name('execution-operations-' + previous_hash + '.json')
            self._write_data(previous, archive)
        if source is not None:
            source = validate_run_id(source, field_name='resume_from_run_id')
            if source == run_id:
                raise ExecutionResumeError('resume_plan_mismatch', 'source and destination run IDs must differ')
            source_path = self.workspace / '.onecode' / 'runs' / source / 'execution-operations.json'
            previous = _read_journal(source_path, self.workspace, source)
            if previous.get('plan_sha256') != self.plan_sha256:
                raise ExecutionResumeError('resume_plan_mismatch')
            self.source_operations = previous['operations']
            prior = previous.get('prior_artifacts', {})
            if not isinstance(prior, dict):
                raise ExecutionResumeError('source_evidence_corrupt', 'invalid retained artifacts')
            self.prior_artifacts = deepcopy(prior)
            self._validate_source()
        self.data: dict[str, Any] = {
            'version': 1, 'domain': 'execution-operations-v1', 'run_id': self.run_id, 'workspace': str(self.workspace),
            'plan_sha256': self.plan_sha256, 'source_run_id': source,
            'operations': deepcopy(self.source_operations), 'finalized': False,
            'previous_revision': previous_hash,
            'prior_artifacts': self.prior_artifacts,
        }
        self._save()

    def _validate_source(self) -> None:
        for key, record in self.source_operations.items():
            expected = self.expected.get(key)
            if expected is None or not isinstance(record, dict):
                raise ExecutionResumeError('source_evidence_corrupt', 'unknown operation identity')
            step, index, call = expected
            if (record.get('step_id') != step.id or type(record.get('call_index')) is not int
                    or record['call_index'] != index or record.get('input_sha256') != _call_digest(call)
                    or record.get('tool_name') != call.tool_name or record.get('state') not in {'started', 'completed', 'failed'}
                    or type(record.get('sequence')) is not int):
                raise ExecutionResumeError('source_evidence_corrupt', 'invalid operation receipt')
            if record['state'] != 'completed' and call.tool_name not in READ_TOOLS:
                raise ExecutionResumeError('resume_effect_unresolved', key)
            artifact = record.get('artifact')
            if record['state'] == 'completed' and call.tool_name in {'write_text', 'patch_text'}:
                if (not isinstance(artifact, dict) or not isinstance(artifact.get('path'), str)
                        or not isinstance(artifact.get('sha256'), str) or len(artifact['sha256']) != 64):
                    raise ExecutionResumeError('source_evidence_corrupt', 'missing artifact receipt')
        self.validate_artifacts(self.source_operations)

    def validate_artifacts(self, operations: dict[str, Any] | None = None) -> None:
        data = {'prior_artifacts': self.prior_artifacts,
                'operations': self.data['operations'] if operations is None else operations}
        _validate_artifact_set(self.workspace, _effective_artifacts(data))

    def finalize(self) -> None:
        with self.lock:
            self.data['finalized'] = True
            self._save()

    def _save(self) -> None:
        self.data['hash'] = wal_entry_hash(self.data)
        self._write_data(self.data, self.path)

    def _write_data(self, data: dict[str, Any], path: Path) -> None:
        encoded = (json.dumps(data, ensure_ascii=False, sort_keys=True) + '\n').encode()
        with _write_parent_fd(self.workspace, path.relative_to(self.workspace), create=True) as directory_fd:
            name = '.operations-' + secrets.token_hex(12)
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
            try:
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(name, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
                os.fsync(directory_fd)
            finally:
                try:
                    os.unlink(name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass

    def reuse(self, step: ExecutionStep, index: int, call: ToolCallSpec) -> dict[str, Any] | None:
        key = f'{step.id}:{index}'
        record = self.source_operations.get(key)
        if not isinstance(record, dict) or record['state'] != 'completed' or call.tool_name in READ_TOOLS:
            return None
        with self.lock:
            self.validate_artifacts()
            copied = deepcopy(record)
            copied['source_run_id'] = self.source
            copied['source_operation'] = key
            self.data['operations'][key] = copied
            self._save()
        payload = dict(record.get('artifact') or {})
        payload.update(source_run_id=self.source, source_operation=key)
        asset = {'index': index + 1, 'status': 'completed', 'intent_type': call.tool_name,
                 'payload': payload, 'reason': None}
        return {'status': 'skipped', 'reason': 'resumed_operation_complete', 'intent_type': call.tool_name,
                'payload': payload, 'assets': [asset] if record.get('artifact') else [],
                'operation_identity': {'step_id': step.id, 'call_index': index, 'input_sha256': _call_digest(call)}}

    def effective_assets(self) -> list[dict[str, Any]]:
        return [{'index': index, 'status': 'completed', 'reason': None,
                 'intent_type': 'write_text', 'payload': artifact}
                for index, artifact in enumerate(_effective_artifacts(self.data).values(), 1)]

    def start(self, step: ExecutionStep, index: int, call: ToolCallSpec) -> None:
        with self.lock:
            sequence = max([r['sequence'] for r in self.source_operations.values()]
                           + [r['sequence'] for r in self.data['operations'].values()] + [0]) + 1
            self.data['operations'][f'{step.id}:{index}'] = {
                'step_id': step.id, 'call_index': index, 'input_sha256': _call_digest(call),
                'tool_name': call.tool_name, 'state': 'started', 'sequence': sequence,
            }
            self._save()

    def finish(self, step: ExecutionStep, index: int, call: ToolCallSpec, result: dict[str, Any]) -> None:
        with self.lock:
            record = self.data['operations'].get(f'{step.id}:{index}')
            if record is None:
                return  # Validation failed before dispatch and before intent publication.
            record['state'] = 'completed' if result['status'] in {'completed', 'skipped'} else 'failed'
            if record['state'] == 'completed' and call.tool_name in {'write_text', 'patch_text'}:
                payload = result.get('payload', {})
                digest = payload.get('sha256') or result.get('sha256')
                target = PathGuard.resolve_target(self.workspace, call.params['path'])
                relative = str(target.relative_to(self.workspace))
                actual = _artifact_digest(self.workspace, relative)
                if digest != actual:
                    raise ExecutionResumeError('resume_artifact_mismatch', relative)
                record['artifact'] = {'path': relative, 'sha256': digest}
            self._save()

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from onecode.cli import main
from onecode.kernel.run_inspection import apply_verifier_evidence_from_dicts, inspect_run
from onecode.kernel.runner import run_task


class TaskLifecycleTests(unittest.TestCase):
    def test_legacy_wal_run_is_reserved_on_first_write_after_upgrade(self):
        from onecode.kernel.checkpoint import write_global_wal
        from onecode.kernel.context import create_context

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            old = create_context(workspace, run_id='old', create_evidence_dirs=False)
            write_global_wal(old, {'run_id': 'old', 'status': 'completed', 'evidence_mode': 'wal'})
            run_task('new', workspace, run_id='new', completed_evidence_mode='wal')
            with self.assertRaisesRegex(ValueError, 'run_id_already_exists'):
                run_task('old', workspace, run_id='old', write_path='a', write_content='must not write')
            self.assertFalse((workspace / 'a').exists())

    def test_legacy_wal_duplicate_cannot_expose_an_older_full_verdict(self):
        from onecode.kernel.checkpoint import write_global_wal
        from onecode.kernel.context import create_context

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            first = run_task('first', workspace, run_id='same', write_path='a', write_content='one')
            verdict = [{'id': 'offline', 'status': 'passed', 'required': True, 'reason': None}]
            apply_verifier_evidence_from_dicts(first, workspace, verdict)
            (workspace / 'a').write_text('two')
            old = create_context(workspace, run_id='same', create_evidence_dirs=False)
            write_global_wal(old, {
                'run_id': 'same', 'status': 'completed', 'evidence_mode': 'wal',
                'requested_count': 1, 'completed_count': 1, 'failed_count': 0, 'skipped_count': 0,
            })
            code, inspected = inspect_run(workspace, 'same')
            self.assertEqual(code, 0)
            self.assertEqual(inspected['evidence_mode'], 'wal')
            self.assertEqual(inspected['delivery_status'], 'unverified')

    def test_model_rejects_reserved_id_before_calling_provider(self):
        from onecode.kernel.model_loop import run_model_task
        from onecode.kernel.model_provider import ModelPlan

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            run_task('first', workspace, run_id='same', completed_evidence_mode='wal')
            provider = Mock()
            provider.create_plan.return_value = ModelPlan(task='second', assets=[])
            with self.assertRaisesRegex(ValueError, 'run_id_already_exists'):
                run_model_task('second', workspace, run_id='same', provider=provider)
            self.assertEqual(provider.mock_calls, [])

    def test_execution_plan_cannot_reuse_direct_task_id(self):
        from onecode.kernel.execution_contracts import ExecutionPlan, ExecutionStep, ToolCallSpec
        from onecode.kernel.execution_engine import execute_plan

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            run_task('first', workspace, run_id='same', write_path='a', write_content='first')
            step = ExecutionStep(id='write', description='write', tool_calls=[
                ToolCallSpec(tool_name='write_text', params={'path': 'a', 'content': 'second'}),
            ])
            trace = execute_plan(ExecutionPlan('second', [step]), workspace, run_id='same', approval_callback=lambda _: True)
            self.assertFalse(trace.success)
            self.assertEqual(trace.reason, 'run_id_already_used')
            self.assertEqual((workspace / 'a').read_text(), 'first')

    def test_duplicate_run_never_replaces_verified_file_or_receipt(self):
        for first_mode in ('full', 'wal'):
            for next_mode in ('full', 'wal'):
                with self.subTest(first=first_mode, second=next_mode), tempfile.TemporaryDirectory() as directory:
                    workspace = Path(directory)
                    original = run_task('first', workspace, run_id='same', write_path='a.py',
                                        write_content='value=1', completed_evidence_mode=first_mode)
                    verdict = [{'id': 'offline', 'status': 'passed', 'required': True, 'reason': None}]
                    checked = apply_verifier_evidence_from_dicts(original, workspace, verdict)
                    self.assertEqual(checked['delivery_status'], 'deliverable')
                    before = inspect_run(workspace, 'same')
                    with self.assertRaisesRegex(ValueError, 'run_id_already_exists'):
                        run_task('second', workspace, run_id='same', write_path='a.py',
                                 write_content='value=2', completed_evidence_mode=next_mode)
                    self.assertEqual((workspace / 'a.py').read_text(), 'value=1')
                    self.assertEqual(inspect_run(workspace, 'same'), before)

    def test_concurrent_run_id_is_claimed_before_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            rendezvous = Barrier(2)

            def contender(mode):
                rendezvous.wait(timeout=5)
                try:
                    run_task('race', workspace, run_id='race', write_path=mode, write_content='ok',
                             completed_evidence_mode=mode)
                except ValueError as exc:
                    return str(exc)
                return 'completed'

            with ThreadPoolExecutor(max_workers=2) as executor:
                outcomes = list(executor.map(contender, ('wal', 'full')))
            self.assertCountEqual(outcomes, ['completed', 'run_id_already_exists'])
            self.assertEqual(sum((workspace / mode).exists() for mode in ('wal', 'full')), 1)
            self.assertEqual(inspect_run(workspace, 'race')[0], 0)

    def test_plan_preserves_equals_in_file_name_and_content_on_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            plan = workspace / 'task.json'
            (workspace / 'config').write_text('original')
            content = 'first=second\n'
            plan.write_text(json.dumps({'assets': [{'path': 'config=dev.json', 'content': content}]}))
            args = ['run-plan', '--workspace', directory, '--plan', str(plan)]
            with patch('builtins.print') as output:
                self.assertEqual(main([*args, '--run-id', 'source']), 0)
                self.assertEqual((workspace / 'config').read_text(), 'original')
                self.assertEqual((workspace / 'config=dev.json').read_text(), content)
                self.assertEqual(main([*args, '--run-id', 'resumed', '--resume-from', 'source']), 0)
                result = json.loads(output.call_args.args[0])
            self.assertEqual(result['skipped_count'], 1)
            self.assertEqual(result['assets'][0]['payload']['path'], 'config=dev.json')

    def test_duplicate_plan_alias_fails_before_any_write(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            plan = workspace / 'task.json'
            plan.write_text(json.dumps({'assets': [
                {'path': 'first', 'content': 'first'},
                {'path': 'src/a.py', 'content': 'a'},
                {'path': './src//a.py', 'content': 'b'},
            ]}))
            with patch('sys.stderr'), patch('builtins.print'), self.assertRaises(SystemExit) as exc:
                main(['run-plan', '--workspace', directory, '--plan', str(plan)])
            self.assertEqual(exc.exception.code, 2)
            self.assertEqual(list(workspace.iterdir()), [plan])

    def test_verifier_failure_publishes_new_profile_in_both_modes(self):
        for mode in ('full', 'wal'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory)
                original = run_task('first', workspace, run_id='gate', write_path='a.py',
                                    write_content='value=1', completed_evidence_mode=mode)
                verdict = [{'id': 'offline', 'status': 'failed', 'reason': 'verifier_failed', 'required': True}]
                checked = apply_verifier_evidence_from_dicts(original, workspace, verdict)
                self.assertEqual(checked['delivery_status'], 'blocked')
                self.assertEqual(checked['state_profile']['status_code'], checked['status_code'])
                self.assertEqual(checked['state_profile']['transition']['action'], 'halt')
                self.assertEqual(checked['state_profile']['dispatch_decision'], 'stop')
                code, inspected = inspect_run(workspace, 'gate')
                self.assertEqual(code, 0)
                self.assertEqual(inspected['status_code'], checked['status_code'])
                self.assertEqual(inspected['delivery_status'], 'blocked')

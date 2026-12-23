"""Failure obligations survive unrelated success; evidence keeps selection identity."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_loop import run_model_task
from onecode.kernel.run_inspection import inspect_run
from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep
from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failure
from onecode.kernel.verification_evidence import TestOutcome, VerificationRun, compare_verification_runs


def run_record(command=('python3', '-m', 'unittest', 'tests.test_app'), *, passed=False, ids=('test_app.value',), **updates):
    record = VerificationRun('run', tuple(command), '.', tuple(command[3:]), {'app.py': 'revision'},
        {'tests/test_app.py': 'tests'}, 'host-env', tuple(ids),
        tuple(TestOutcome(identity, 'passed' if passed else 'failed') for identity in ids),
        0 if passed else 1, True, True)
    return replace(record, **updates)


def command_step(run, index=1):
    return TerminalStep(index, TerminalAction('command', command=run.command), TerminalObservation(
        'command', 'ok' if run.returncode == 0 else 'error', exit_code=run.returncode,
        stderr=f'Ran {len(run.collected_ids)} tests\n' + ('OK' if run.returncode == 0 else 'FAILED (failures=1)'),
        changed_paths=(), logical_command=run.command, executed_command=run.command, command_attempted=True),
        evidence={'verification_run': run.to_dict(), 'verification_run_current': True})


class FailureResolutionTests(unittest.TestCase):
    def test_public_unrelated_pass_cannot_publish_failed_goal(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td); root = base / 'workspace'; root.mkdir()
            (root / 'app.py').write_text('VALUE = 1\n')
            (root / 'tests').mkdir()
            (root / 'tests/test_smoke.py').write_text('import unittest\nclass Smoke(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n')
            actions = iter([
                {'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 2\n'},
                {'action_type': 'command', 'command': [sys.executable, '-c', 'from app import VALUE; assert VALUE == 3']},
                {'action_type': 'command', 'command': [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']},
                {'action_type': 'finish'},
            ])
            class Provider:
                def complete(self, prompt, **kwargs):
                    return json.dumps(next(actions))
            with patch.dict(os.environ, {'ONECODE_HOME': str(base / 'settings'), 'ONECODE_GOVERNANCE_MODE': 'off',
                    'ONECODE_RUN_COMMAND_SANDBOX': 'host', 'ONECODE_PHASED_SESSION': '0', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0'}):
                result = run_model_task('Set VALUE to 3', root, run_id='obligation', provider=Provider(), api_key='offline-fixture',
                    model='offline', agent_mode='terminal', approval_mode='scoped_auto', max_turns=4)
                code, inspection = inspect_run(root, 'obligation')
            self.assertEqual(result['terminal_steps'][-1]['observation']['reason'], 'failing_verification_tests')
            finish_stderr = result['terminal_steps'][-1]['observation']['stderr']
            self.assertIn('T2 (', finish_stderr)
            self.assertIn('assert VALUE == 3', finish_stderr)
            self.assertNotEqual(result['status'], 'completed')
            self.assertNotEqual(result['delivery_status'], 'deliverable')
            self.assertNotEqual(inspection['delivery_status'], 'deliverable')
            self.assertEqual(code, 0)
            self.assertEqual(result['wal_write_status'], 'ok')
            self.assertEqual((root / 'app.py').read_text(), 'VALUE = 2\n')

    def test_complete_covering_run_resolves_failed_subset(self):
        old = command_step(run_record())
        newer = command_step(run_record(('python3', '-m', 'unittest', 'discover'), passed=True,
            ids=('test_app.value', 'test_other.ok')), 2)
        self.assertIsNone(_post_edit_operation_failure([old, newer]))

    def test_unrelated_or_different_context_cannot_cover_failure(self):
        old = command_step(run_record())
        for changes in ({'ids': ('test_other.ok',)}, {'environment_id': 'sandbox-env'},
                        {'test_hashes': {'tests/test_app.py': 'changed'}}, {'cwd': 'nested'},
                        {'source_hashes': {'app.py': 'different'}}, {'completed': False}, {'trusted_runner': False}):
            with self.subTest(changes=changes):
                newer = command_step(run_record(('python3', '-m', 'unittest', 'discover'), passed=True, **changes), 2)
                self.assertIs(_post_edit_operation_failure([old, newer]), old)

    def test_same_command_requires_complete_valid_test_success(self):
        old = command_step(run_record())
        for changes in ({'collected_ids': (), 'outcomes': ()}, {'completed': False}, {'errors': ('lost receipt',)},
                        {'environment_id': 'different'}, {'test_hashes': {'tests/test_app.py': 'changed'}}):
            with self.subTest(changes=changes):
                newer = command_step(run_record(passed=True, **changes), 2)
                self.assertIs(_post_edit_operation_failure([old, newer]), old)
        self.assertIsNone(_post_edit_operation_failure([old, command_step(run_record(passed=True), 2)]))

    def test_noop_or_denied_edit_cannot_remove_failure(self):
        old = command_step(run_record())
        for status, paths in [('ok', ()), ('blocked', ())]:
            newer = TerminalStep(2, TerminalAction('patch', path='app.py', search_block='x', replace_block='x'),
                TerminalObservation('patch', status, reason='approval_denied' if status == 'blocked' else None, changed_paths=paths))
            self.assertIs(_post_edit_operation_failure([old, newer]), old)
        edit = TerminalStep(2, TerminalAction('write_file', path='app.py', content='VALUE = 3'),
            TerminalObservation('write_file', 'ok', changed_paths=('app.py',)))
        self.assertIsNone(_post_edit_operation_failure([old, edit]))

    def test_explicit_pass_cannot_resolve_same_argv_in_another_environment(self):
        from onecode.kernel.terminal_loop import _explicit_verifiers_resolve_failure
        from onecode.kernel.verifier import VerifierSpec
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prior = command_step(run_record())
            spec = VerifierSpec('target', list(prior.action.command), '.', 1000)
            session = TerminalSession(root, 'Inspect', require_modification=False, verifier_specs=(spec,))
            session._explicit_verifiers.results = [{'status': 'passed', 'verification_run':
                run_record(passed=True, environment_id='sandbox-env').to_dict()}]
            with patch.object(session._explicit_verifiers, 'current', return_value=True):
                self.assertFalse(_explicit_verifiers_resolve_failure(session, prior))
                session._explicit_verifiers.results = [{'status': 'passed', 'verification_run': run_record(passed=True).to_dict()}]
                self.assertTrue(_explicit_verifiers_resolve_failure(session, prior))

    def test_restored_candidate_needs_matching_reverification_before_finish(self):
        from onecode.kernel.verifier import VerifierSpec
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            root = Path(td); (root / 'app.py').write_text('VALUE = 0\n'); (root / 'tests').mkdir()
            (root / 'tests/test_app.py').write_text('import unittest\nfrom app import VALUE\nclass App(unittest.TestCase):\n    def test_value(self): self.assertEqual(VALUE, 0)\n')
            (root / 'tests/test_smoke.py').write_text('import unittest\nclass Smoke(unittest.TestCase):\n    def test_smoke(self): self.assertTrue(True)\n')
            command = (sys.executable, '-m', 'unittest', 'discover', '-s', 'tests')
            session = TerminalSession(root, 'Keep correct value', require_modification=False,
                verifier_spec=VerifierSpec('target', list(command), '.', 1000))
            session.execute_action(TerminalAction('command', command=command))
            session.execute_action(TerminalAction('write_file', path='app.py', content='VALUE = 1\n'))
            session.execute_action(TerminalAction('command', command=command))
            historical = session.steps[-1].evidence
            self.assertFalse(historical['verification_run_current'])
            self.assertEqual((root / 'app.py').read_text(), 'VALUE = 0\n')
            self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'error')
            session.execute_action(TerminalAction('command', command=(*command, '-p', 'test_smoke.py')))
            self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'error')
            session.execute_action(TerminalAction('command', command=command))
            self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'ok')
            self.assertNotEqual(historical['verification_run']['source_hashes'], session.steps[-2].evidence['verification_run']['source_hashes'])

    def test_unknown_environment_cannot_inherit_prior_restoration(self):
        from onecode.kernel import terminal_loop as loop
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            root = Path(td); (root / 'app.py').write_text('VALUE = 0\n'); (root / 'tests').mkdir()
            (root / 'tests/test_app.py').write_text('import unittest\nfrom app import VALUE\nclass App(unittest.TestCase):\n    def test_value(self): self.assertEqual(VALUE, 0)\n')
            (root / 'tests/test_failure.py').write_text('import unittest\nclass Failure(unittest.TestCase):\n    def test_unresolved(self): self.fail("still unresolved")\n')
            base = (sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-p')
            session = TerminalSession(root, 'Inspect', require_modification=False)
            session.execute_action(TerminalAction('command', command=(*base, 'test_app.py')))
            session.execute_action(TerminalAction('write_file', path='app.py', content='VALUE = 1\n'))
            session.execute_action(TerminalAction('command', command=(*base, 'test_app.py')))
            self.assertTrue(session.steps[-1].evidence['verification_comparison']['restoration']['rolled_back'])
            execute = loop._run_command_with_runner_adaptation
            def without_identity(*args, **kwargs):
                result, banner = execute(*args, **kwargs)
                result.pop('environment_id', None)
                return result, banner
            with patch.object(loop, '_run_command_with_runner_adaptation', side_effect=without_identity):
                session.execute_action(TerminalAction('command', command=(*base, 'test_failure.py')))
            current = session.steps[-1]
            self.assertEqual(current.observation.exit_code, 1)
            self.assertIs(_post_edit_operation_failure(session.steps), current)
            self.assertNotIn('verification_comparison', current.evidence)
            self.assertFalse(current.evidence['verification_run_current'])
            self.assertIsNone(session._evidence_state['latest_verification_run'])
            self.assertIsNone(session._evidence_state['latest_verification_comparison'])

    def test_structured_run_is_attached_only_to_its_actual_command(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            root = Path(td); (root / 'tests').mkdir()
            (root / 'tests/test_smoke.py').write_text('import unittest\nclass Smoke(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n')
            session = TerminalSession(root, 'Inspect', require_modification=False)
            session.execute_action(TerminalAction('command', command=(sys.executable, '-m', 'unittest', 'discover', '-s', 'tests')))
            self.assertIn('verification_run', session.steps[-1].evidence)
            session.execute_action(TerminalAction('command', command=(sys.executable, '-c', 'print(123)')))
            self.assertNotIn('verification_run', session.steps[-1].evidence)


class VerificationIdentityTests(unittest.TestCase):
    def test_verbosity_does_not_fragment_comparison_or_resolution(self):
        old = run_record(passed=True)
        for flag in ('-v', '--verbose'):
            changed = run_record((*old.command, flag), passed=False)
            comparison = compare_verification_runs(old, changed)
            self.assertTrue(comparison.comparable, comparison)
            self.assertEqual(comparison.lost_passed, ('test_app.value',))
            failed = command_step(run_record())
            self.assertIsNone(_post_edit_operation_failure([failed, command_step(run_record((*old.command, flag), passed=True), 2)]))

    def test_verbosity_token_used_as_option_value_is_not_removed(self):
        base = ('python3', '-m', 'unittest', 'discover', '-k')
        self.assertFalse(compare_verification_runs(run_record((*base, '-v')), run_record(base)).comparable)
        self.assertFalse(compare_verification_runs(run_record((*base, '--verbose')), run_record(base)).comparable)
        self.assertFalse(compare_verification_runs(run_record(('python3', '-m', 'unittest', '--', '-v')),
            run_record(('python3', '-m', 'unittest', '--'))).comparable)

    def test_semantic_arguments_and_context_stay_distinct(self):
        old = run_record()
        for args in (('-k', 'one'), ('-p', 'test_one.py'), ('-s', 'other'), ('-t', 'top'), ('-f',), ('tests.other',)):
            self.assertFalse(compare_verification_runs(old, run_record((*old.command, *args))).comparable)
        for changes in ({'cwd': 'other'}, {'environment_id': 'sandbox'}, {'test_hashes': {'tests/test_app.py': 'new'}}):
            self.assertFalse(compare_verification_runs(old, run_record(**changes)).comparable)

class CommandEnvironmentIdentityTests(unittest.TestCase):
    def test_same_environment_success_resolves_same_plain_command_only(self):
        command = ('python3', '-c', 'assert external_service_ready()')
        failed = TerminalStep(1, TerminalAction('command', command=command), TerminalObservation(
            'command', 'error', exit_code=1, logical_command=command, environment_id='host:one', changed_paths=()))
        success = TerminalStep(2, failed.action, TerminalObservation(
            'command', 'ok', exit_code=0, logical_command=command, environment_id='host:one', changed_paths=()))
        self.assertIsNone(_post_edit_operation_failure([failed, success]))
        for identity in ('', None, 'docker:one'):
            unknown = replace(success, observation=replace(success.observation, environment_id=identity))
            self.assertIs(_post_edit_operation_failure([failed, unknown]), failed)

    def test_tool_receipt_is_scoped_and_unknown_dispatch_cannot_reuse_it(self):
        from onecode.kernel.execution_tools import RunCommandTool
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            root = Path(td); tool = RunCommandTool()
            result = tool.execute({'argv': [sys.executable, '-c', 'print(1)']}, root)
            self.assertTrue(result['environment_id'].startswith('host:'))
            with patch('onecode.kernel.execution_tools._run_command', return_value=(0, '', '')):
                unknown = tool.execute({'argv': [sys.executable, '-c', 'print(1)']}, root)
            self.assertEqual(unknown['environment_id'], '')

    def test_timeout_retains_dispatched_environment_but_pre_dispatch_timeout_is_unknown(self):
        import subprocess
        from onecode.kernel.command_execution_identity import record_command_environment
        from onecode.kernel.execution_tools import RunCommandTool
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); tool = RunCommandTool()
            command = ['python3', '-c', 'wait_for_service()']
            def timed_out(*args, **kwargs):
                record_command_environment('host', {'fixture': 'same'})
                raise subprocess.TimeoutExpired(command, 1)
            with patch('onecode.kernel.execution_tools._run_command', side_effect=timed_out):
                result = tool.execute({'argv': command}, root)
            self.assertTrue(result.get('environment_id', '').startswith('host:'))
            with patch('onecode.kernel.execution_tools._run_command') as runner:
                before_dispatch = tool.execute({'argv': command}, root, deadline=0)
            runner.assert_not_called()
            self.assertEqual(before_dispatch.get('environment_id', ''), '')

    def test_decoding_exception_preserves_its_dispatch_identity_for_retry(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            root = Path(td); (root / 'sample.bin').write_bytes(b'\xff')
            session = TerminalSession(root, 'Inspect', require_modification=False)
            command = TerminalAction('command', command=('cat', 'sample.bin'))
            failed = session.execute_action(command)
            self.assertEqual(failed.reason, 'command_execution_error')
            self.assertTrue((failed.environment_id or '').startswith('host:'))
            (root / 'sample.bin').write_bytes(b'readable\n')
            passed = session.execute_action(command)
            self.assertEqual(failed.environment_id, passed.environment_id)
            self.assertIsNone(_post_edit_operation_failure(session.steps))

    def test_same_command_different_host_environment_does_not_clear_failure(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            root = Path(td)
            session = TerminalSession(root, 'Inspect', require_modification=False)
            command = (sys.executable, '-c', 'import os; assert os.getenv("TERM") == "expected"')
            with patch.dict(os.environ, {'TERM': 'unexpected'}):
                session.execute_action(TerminalAction('command', command=command))
            failed = session.steps[-1]
            with patch.dict(os.environ, {'TERM': 'expected'}):
                session.execute_action(TerminalAction('command', command=command))
            self.assertIs(_post_edit_operation_failure(session.steps), failed)


if __name__ == '__main__':
    unittest.main()

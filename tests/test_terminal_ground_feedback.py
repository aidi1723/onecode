"""Facts and diagnostics survive the terminal observation/projection boundary."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import onecode.kernel.terminal_loop as loop
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.run_inspection import inspect_run, read_global_wal_run_entry
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import VerifierResult, VerifierSpec


class TerminalGroundFeedbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / 'app.py').write_text('VALUE = 1\n')
        env = patch.dict(os.environ, {'ONECODE_HOME': str(self.root.parent / 'ground-settings'),
            'ONECODE_ADAPTIVE_TURN_BUDGET': '0', 'ONECODE_GOVERNANCE_MODE': 'off',
            'ONECODE_RUN_COMMAND_SANDBOX': 'host', 'ONECODE_EXECUTION_SCOPE': '',
            'ONECODE_PHASED_SESSION': '0', 'ONECODE_ROLLBACK_ON_FAILURE': '0'})
        env.start()
        self.addCleanup(env.stop)

    def test_unparsed_file_edit_is_not_a_failed_syntax_measurement(self):
        for filename, content in [('note.md', '# Note\n'), ('query.sql', 'select 1;\n'),
                                  ('script.sh', 'echo hello\n'), ('config.yaml', 'value: 1\n'),
                                  ('Component.tsx', 'export const X = () => <div />;\n')]:
            with self.subTest(filename=filename):
                session = loop.TerminalSession(self.root, 'Create file', hard_gate_rollback=True)
                observed = session.execute_action(loop.TerminalAction('write_file', path=filename, content=content))
                self.assertEqual(observed.status, 'ok')
                self.assertTrue((self.root / filename).exists(), session.steps[-1].evidence)
                self.assertEqual((self.root / filename).read_text(), content)
                self.assertNotIn('hard_gate_rollback', session.steps[-1].evidence)

    def test_supported_syntax_failure_still_rolls_back_among_unparsed_files(self):
        session = loop.TerminalSession(self.root, 'Edit', hard_gate_rollback=True)
        session.execute_action(loop.TerminalAction('write_file', path='note.md', content='# Safe\n'))
        session.execute_action(loop.TerminalAction('write_file', path='app.py', content='def broken(:\n'))
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 1\n')
        self.assertEqual(session.steps[-1].evidence['hard_gate_rollback']['reason'],
                         'syntax_regression_forces_single_step_rollback')

    def test_finish_and_action_failures_are_visible_in_next_prompt(self):
        session = loop.TerminalSession(self.root, 'Edit')
        actions = [loop.TerminalAction('finish'), loop.TerminalAction('parse_failure'),
                   loop.TerminalAction('invalid_action', validation_error='patches must contain objects'),
                   loop.TerminalAction('made_up')]
        for action in actions:
            with self.subTest(action=action.action_type):
                observation = session.execute_action(action)
                prompt = session.render_turn_prompt(include_fault_hints=False)
                self.assertIn(observation.reason, prompt)
                self.assertIn(observation.stderr, prompt)

    def test_command_timeout_and_platform_reason_are_preserved_in_history(self):
        for reason in ('command_timeout', 'image_platform_mismatch'):
            with self.subTest(reason=reason):
                session = loop.TerminalSession(self.root, 'Inspect', require_modification=False)
                result = {'returncode': None, 'status': 'halted', 'reason': reason, 'stdout': '', 'stderr': ''}
                with patch.object(loop, '_run_command_with_runner_adaptation', return_value=(result, '')):
                    observed = session.execute_action(loop.TerminalAction('command', command=('python3', '-c', 'print(1)')))
                self.assertEqual(observed.reason, reason)
                self.assertEqual(observed.status, 'halted')
                self.assertIn(reason, session.render_turn_prompt(include_fault_hints=False))

    def assert_rejected_finish_does_not_publish_pass(self, last_action, *, rollback=False):
        actions = iter([{'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 2\n'},
                        {'action_type': 'finish'},
                        last_action])

        class Provider:
            def complete(self, prompt, **kwargs):
                return json.dumps(next(actions))

        spec = VerifierSpec('target', ['python3', '-m', 'unittest'], '.', 1000)
        verdict = VerifierResult(spec.id, 'passed', None, None, 0, 1, '', '', cwd='.', command=spec.command)
        with patch('onecode.kernel.terminal_acceptance.run_verifier', return_value=verdict), \
                patch('onecode.kernel.terminal_prompt_projection._post_edit_operation_failure', return_value=loop.TerminalStep(
                    turn_index=1, action=loop.TerminalAction('command', command=('false',)),
                    observation=loop.TerminalObservation('command', 'error', exit_code=1, stderr='probe failed'),
                    state_code=39, timestamp_ns=0)):
            result = run_model_task('Update app', self.root, provider=Provider(), agent_mode='terminal',
                max_turns=3, approval_mode='scoped_auto', verifier_specs=(spec,),
                sandbox_config=SandboxConfig(self.root), run_id='stale-verdict', rollback_on_failure=rollback)
        self.assertEqual(result['status'], 'halted')
        self.assertFalse(result['verifier_passed'], result)
        self.assertFalse(any(row['status'] == 'passed' for row in result.get('verifier_results', [])))
        entry, _, error = read_global_wal_run_entry(self.root, result['run_id'])
        self.assertIsNone(error)
        self.assertFalse(entry['te']['verifier_passed'])
        code, inspected = inspect_run(self.root, result['run_id'])
        self.assertEqual(code, 0, inspected)
        self.assertFalse(inspected['verifier_passed'])

    def test_pass_then_rejected_finish_then_mutation_cannot_publish_old_verdict(self):
        self.assert_rejected_finish_does_not_publish_pass(
            {'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 3\n'})

    def test_pass_then_rejected_finish_then_test_tamper_attempt_cannot_publish_old_verdict(self):
        self.assert_rejected_finish_does_not_publish_pass(
            {'action_type': 'write_file', 'path': 'tests/test_contract.py', 'content': 'PASS = True\n'})

    def test_rollback_of_tested_revision_cannot_publish_old_verdict(self):
        self.assert_rejected_finish_does_not_publish_pass(
            {'action_type': 'read_file', 'path': 'app.py'}, rollback=True)

    def test_finalizer_retains_only_valid_current_raw_verifier_outcomes(self):
        spec = VerifierSpec('target', ['python3', '-m', 'unittest'], '.', 1000)
        verdict = VerifierResult(spec.id, 'passed', None, None, 0, 1, '', '', cwd='.', command=spec.command)
        for boundary in ('test_attempt', 'test_integrity', 'restore_error', 'verifier_integrity',
                         'external_revision', 'external_test', 'observer_error'):
            with self.subTest(boundary=boundary):
                session = loop.TerminalSession(self.root, 'Inspect', require_modification=False,
                                               verifier_specs=(spec,))
                gate = session._explicit_verifiers
                with patch('onecode.kernel.terminal_acceptance.run_verifier', return_value=verdict):
                    self.assertTrue(gate.run())
                # A regression alert short-circuits the goal predicate; stale
                # target state must still be inspected independently.
                session._evidence_state['regression_alerts'] = {'test': {'lost_passed': ['old']}}
                if boundary == 'test_attempt': session.test_mutation_attempted = True
                elif boundary == 'test_integrity': session.test_integrity_broken = True
                elif boundary == 'restore_error': session._candidate_restore_error = True
                elif boundary == 'verifier_integrity': gate.integrity_error = 'read_error'
                elif boundary == 'external_revision': (self.root / 'app.py').write_text('VALUE = 9\n')
                elif boundary == 'external_test':
                    (self.root / 'tests').mkdir(exist_ok=True)
                    (self.root / 'tests/test_new.py').write_text('PASS = True\n')
                with patch.object(session, '_test_file_tamper_reason', **(
                        {'side_effect': OSError('unreadable')} if boundary == 'observer_error'
                        else {'wraps': session._test_file_tamper_reason})):
                    result = loop._finalize_terminal_session(session, {'status': 'halted'},
                        rollback_on_failure=False, shadow_enabled=False, long_task_shadow=[], turn_extensions=[])
                self.assertFalse(result['verifier_passed'])
                self.assertFalse(any(row['status'] == 'passed' for row in result.get('verifier_results', [])))
                self.assertNotIn('verifier_receipt', result)

    def test_external_change_invalidates_exported_pass_and_explicit_invalidate_clears_it(self):
        from onecode.kernel.terminal_acceptance import ExplicitVerifierGate

        spec = VerifierSpec('target', ['python3', '-m', 'unittest'], '.', 1000)
        gate = ExplicitVerifierGate(self.root, (spec,), None)
        verdict = VerifierResult(spec.id, 'passed', None, None, 0, 1, '', '', cwd='.', command=spec.command)
        with patch('onecode.kernel.terminal_acceptance.run_verifier', return_value=verdict):
            self.assertTrue(gate.run())
            gate.invalidate()
            self.assertEqual(gate.results, [])
            self.assertTrue(gate.run())
            (self.root / 'app.py').write_text('VALUE = 8\n')
            self.assertFalse(gate.current())
            self.assertFalse(any(row['status'] == 'passed' for row in gate.results))

    def test_failed_multi_target_attempt_is_labeled_historical_after_external_edit(self):
        from onecode.kernel.terminal_acceptance import ExplicitVerifierGate

        specs = tuple(VerifierSpec(name, ['python3', '-m', 'unittest'], '.', 1000) for name in ('first', 'second'))
        gate = ExplicitVerifierGate(self.root, specs, None)

        def verdict(workspace, spec, **kwargs):
            passed = spec.id == 'first'
            return VerifierResult(spec.id, 'passed' if passed else 'failed', None if passed else 'verifier_failed',
                                  None, 0 if passed else 1, 1, '', '' if passed else 'AssertionError: second target',
                                  cwd='.', command=spec.command)

        with patch('onecode.kernel.terminal_acceptance.run_verifier', side_effect=verdict):
            self.assertFalse(gate.run())
        (self.root / 'app.py').write_text('VALUE = 9\n')
        prompt = gate.prompt()
        self.assertIn('Historical acceptance attempt', prompt)
        self.assertIn('AssertionError: second target', prompt)
        self.assertEqual(gate.results, [])
        with patch('onecode.kernel.verifier_inputs.snapshot_verifier_inputs', side_effect=OSError('scan failed')):
            self.assertFalse(gate.run())
        prompt = gate.prompt()
        self.assertIn('read_error', prompt)
        self.assertIn('Historical acceptance attempt', prompt)
        self.assertIn('AssertionError: second target', prompt)


if __name__ == '__main__':
    unittest.main()

"""Safety precedes approval; optional advice cannot manufacture authority."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, run_terminal_session


class TerminalAuthorityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'app.py').write_text('VALUE = 1\n')
        env = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0'})
        env.start()
        self.addCleanup(env.stop)

    def test_unsafe_paths_and_commands_never_reach_approval(self):
        for action in [TerminalAction('write_file', path='../outside.py', content='X=1'),
                       TerminalAction('patch', path='pyproject.toml', search_block='1', replace_block='2'),
                       TerminalAction('command', command=('cat', '.env')),
                       TerminalAction('command', command=('sh', '-c', 'echo x > pyproject.toml'))]:
            with self.subTest(action=action):
                approve = Mock(return_value=True)
                session = TerminalSession(self.root, 'Edit', approval_mode='strict', execution_approval=approve)
                observation = session.execute_action(action)
                approve.assert_not_called()
                self.assertEqual(observation.status, 'blocked')
                self.assertGreater(session._evidence_state['breaches_total'], 0)

    def test_command_string_shell_quotes_and_unused_nulls_preserved(self):
        action = TerminalAction.from_dict({'action_type':'command', 'command':"python3 -c 'assert 1 == 1'", 'path':None})
        self.assertEqual(action.command, ('python3', '-c', 'assert 1 == 1'))
        self.assertFalse(action.validation_error)
        self.assertTrue(TerminalAction.from_dict({'action_type':'write_file','path':'x.py','content':None}).validation_error)
        self.assertTrue(TerminalAction.from_dict({'action_type':'command','command':"python3 -c 'unterminated"}).validation_error)

    def test_consecutive_invalid_actions_have_a_bound_and_clear_output_recovery_hint(self):
        class Provider:
            calls = 0
            def complete(self, prompt):
                self.calls += 1
                return 'not a JSON action'
        provider = Provider()
        result = run_terminal_session('Inspect', self.root, provider, max_turns=10, require_modification=False)
        self.assertEqual(provider.calls, 3)
        self.assertEqual(result['reason'], 'resource_budget_exceeded')

    def test_governance_off_cannot_expand_budget_or_produce_optional_advice(self):
        session = TerminalSession(self.root, 'Inspect', require_modification=False)
        session.execute_action(TerminalAction('read_file', path='app.py'))
        prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertNotIn('Causal Origin', prompt)
        self.assertNotIn('remediation_step', session.steps[-1].evidence)
        self.assertEqual(session.active_posture, 'patch')

    def test_expired_response_cannot_dispatch_an_action(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget
        budget = ModelRuntimeBudget(max_wallclock_seconds=10)
        class Provider:
            manages_model_budget = True
            def complete(self, prompt):
                budget.started_at -= 20
                return '{"action_type":"write_file","path":"app.py","content":"VALUE = 99"}'
        result = run_terminal_session('Update', self.root, Provider(), max_turns=2, runtime_budget=budget)
        self.assertEqual(result['reason'], 'resource_budget_exceeded')
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 1\n')

    def test_initial_snapshot_failure_is_visible_without_provider_call(self):
        provider = Mock()
        with patch.object(TerminalSession, '_snapshot_test_files', side_effect=ValueError('unreadable test input')):
            result = run_terminal_session('Update', self.root, provider)
        provider.complete.assert_not_called()
        self.assertEqual(result['reason'], 'read_error')
        self.assertFalse(result['verifier_passed'])

    def test_post_dispatch_snapshot_failure_stops_with_unknown_effects(self):
        session = TerminalSession(self.root, 'Update', hard_gate_rollback=True)
        with patch('onecode.kernel.terminal_loop._record_command_rollback_changes', side_effect=OSError('read failed')), \
                patch('onecode.kernel.terminal_loop._run_command_with_runner_adaptation',
                      return_value=({'returncode': 0, 'stdout': '', 'stderr': ''}, '')):
            observation = session.execute_action(TerminalAction('command', command=('python3', '-c', 'print(1)')))
        self.assertEqual((observation.status, observation.reason), ('halted', 'read_error'))
        self.assertFalse(session.target_verification_passed())

    def test_finish_observation_failure_stops_and_invalidates_evidence(self):
        session = TerminalSession(self.root, 'Inspect', require_modification=False)
        session._evidence_state.update(passed=5, total=5)
        with patch('onecode.kernel.terminal_loop._snapshot_non_test_hashes', side_effect=OSError('unreadable input')):
            observed = session.execute_action(TerminalAction('finish'))
        self.assertEqual((observed.status, observed.reason), ('halted', 'read_error'))
        self.assertEqual(session._evidence_state['passed'], 0)
        self.assertEqual(session.steps[-1].evidence['observation_state'], 'unknown')

    def test_simple_command_reads_join_the_same_current_revision_ledger(self):
        session = TerminalSession(self.root, 'Inspect', require_modification=False)
        with patch.dict(os.environ, {'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            observation = session.execute_action(TerminalAction('command', command=('cat', 'app.py')))
        self.assertEqual(observation.status, 'ok')
        self.assertEqual(observation.read_events[0]['path'], 'app.py')
        self.assertIn('app.py', session.file_read_history)
        (self.root / 'app.py').write_text('VALUE = 99\n')
        prompt = session.render_turn_prompt()
        self.assertNotIn('VALUE = 1', prompt)

    def test_unreadable_protected_directory_cannot_be_an_empty_snapshot(self):
        from onecode.kernel.protected_test_snapshot import snapshot_protected_tests
        def unreadable(*args, **kwargs):
            kwargs['onerror'](PermissionError('cannot enumerate tests'))
            return iter(())
        with patch('onecode.kernel.protected_test_snapshot.os.walk', side_effect=unreadable):
            with self.assertRaises(PermissionError):
                snapshot_protected_tests(self.root)

    def test_lost_final_receipt_still_honors_rollback_on_failure(self):
        from onecode.kernel.terminal_loop import _finalize_terminal_session
        from onecode.kernel.verifier import VerifierSpec
        session = TerminalSession(self.root, 'Update', verifier_specs=(VerifierSpec('v', ['python3','-m','unittest'], '.', 1000),))
        session.execute_action(TerminalAction('write_file', path='app.py', content='VALUE = 2\n'))
        with patch('onecode.kernel.terminal_loop._target_verification_passed', return_value=True), \
                patch.object(session._explicit_verifiers, 'receipt', return_value=None):
            result = _finalize_terminal_session(session, {'status':'completed'}, rollback_on_failure=True,
                shadow_enabled=False, long_task_shadow=[], turn_extensions=[])
        self.assertEqual(result['status'], 'halted')
        self.assertTrue(result['rollback']['rolled_back'])
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 1\n')
        self.assertFalse(result['verifier_passed'])

    def test_callback_time_cannot_publish_a_completed_run_after_deadline(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget
        budget = ModelRuntimeBudget(max_wallclock_seconds=10)
        class Provider:
            manages_model_budget = True
            def complete(self, prompt):
                return '{"action_type":"finish"}'
        def consume_time(step):
            budget.started_at -= 20
        result = run_terminal_session('Inspect', self.root, Provider(), require_modification=False,
            max_turns=1, runtime_budget=budget, on_step=consume_time)
        self.assertEqual(result['status'], 'halted')
        self.assertEqual(result['reason'], 'resource_budget_exceeded')

    def test_invalidated_required_target_cannot_finalize_completed(self):
        from onecode.kernel.terminal_loop import _finalize_terminal_session
        from onecode.kernel.verifier import VerifierSpec
        session = TerminalSession(self.root, 'Inspect', require_modification=False,
            verifier_specs=(VerifierSpec('v', ['python3', '-m', 'unittest'], '.', 1000),))
        result = _finalize_terminal_session(session, {'status':'completed'}, rollback_on_failure=False,
            shadow_enabled=False, long_task_shadow=[], turn_extensions=[])
        self.assertEqual(result['status'], 'halted')
        self.assertEqual(result['reason'], 'target_verification_required')
        self.assertFalse(result['verifier_passed'])


if __name__ == '__main__':
    unittest.main()

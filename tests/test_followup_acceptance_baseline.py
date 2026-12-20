"""Advice, goal acceptance and baseline provenance retain distinct authority."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, run_terminal_session
from onecode.kernel.terminal_prompt_projection import _status_current_verification, _status_directive
from onecode.kernel.verification_evidence import run_verified_unittest
from onecode.kernel.verifier import VerifierSpec
from onecode.kernel.sandbox import SandboxConfig
from tests.sandbox_test_harness import install_sandbox_docker_stub
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.run_inspection import inspect_run
from tests.read_delivery_harness import acknowledge_prompt


class FollowupAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.base = Path(temp.name); self.root = self.base / 'workspace'; self.root.mkdir()
        (self.root / 'app.py').write_text('VALUE = 1\n')
        (self.root / 'helper.py').write_text('VALUE = 7\n')
        (self.root / 'tests').mkdir()
        (self.root / 'tests/test_app.py').write_text(
            'import unittest, app, helper\nclass T(unittest.TestCase):\n'
            '    def test_value(self): self.assertEqual(app.VALUE, 2)\n'
            '    def test_helper(self): self.assertEqual(helper.VALUE, 7)\n')
        self.command = (sys.executable, '-m', 'unittest', 'discover', '-s', 'tests')
        self.spec = VerifierSpec('target', list(self.command), '.', 10000)
        env = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0',
                                     'ONECODE_RUN_COMMAND_SANDBOX': 'host'})
        env.start(); self.addCleanup(env.stop)

    def directive(self, session):
        return next(line for line in session.render_turn_prompt().splitlines() if line.startswith('Status Directive:'))

    def test_authoritative_pass_overrides_untouched_static_targets(self):
        session = TerminalSession(self.root, 'Fix app and preserve helper', max_turns=3, verifier_spec=self.spec)
        session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 1', replace_block='VALUE = 2'))
        session.execute_action(TerminalAction('command', command=self.command))
        self.assertTrue(session.target_verification_passed())
        directive = _status_directive(session.steps, self.root, max_turns=3,
            pending_targets=('helper.py:VALUE',), verification_current=_status_current_verification(session))
        self.assertIn("Submit 'finish'", directive)

    def test_plural_target_advice_matches_the_finish_gate(self):
        install_sandbox_docker_stub(self)
        session = TerminalSession(self.root, 'Fix app', verifier_specs=(self.spec,), sandbox_config=SandboxConfig(self.root))
        session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 1', replace_block='VALUE = 2'))
        self.assertIn("'finish'", self.directive(session))
        self.assertIn('declared', self.directive(session))
        self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'ok')
        self.assertTrue(_status_current_verification(session))

    def test_smoke_target_cannot_certify_an_unresolved_goal_failure(self):
        session = TerminalSession(self.root, 'Set VALUE=3', verifier_spec=self.spec)
        session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 1', replace_block='VALUE = 2'))
        session.execute_action(TerminalAction('command', command=(sys.executable, '-c', 'from app import VALUE; assert VALUE == 3')))
        session.execute_action(TerminalAction('command', command=self.command))
        self.assertTrue(session.target_verification_passed())
        self.assertFalse(_status_current_verification(session))
        self.assertFalse(session.steps[-1].evidence['verification_certified'])
        self.assertTrue(session.steps[-1].evidence['local_verification_passed'])

    def test_public_failed_goal_projects_false_verifier_and_consistent_wal(self):
        actions = iter([
            {'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 2\n'},
            {'action_type': 'command', 'command': [sys.executable, '-c', 'from app import VALUE; assert VALUE == 3']},
            {'action_type': 'command', 'command': self.command}, {'action_type': 'finish'},
        ])
        class Provider:
            def complete(inner, prompt, **kwargs): return json.dumps(next(actions))
        with patch.dict(os.environ, {'ONECODE_HOME': str(self.base / 'settings'), 'ONECODE_PHASED_SESSION': '0'}):
            result = run_model_task('Set VALUE to 3', self.root, provider=Provider(), api_key='offline-fixture',
                model='offline', agent_mode='terminal', approval_mode='scoped_auto', max_turns=4, run_id='goal-truth')
            code, inspection = inspect_run(self.root, 'goal-truth')
        self.assertEqual(result['status'], 'halted')
        self.assertEqual(code, 0)
        self.assertEqual(inspection['delivery_status'], 'blocked')
        self.assertFalse(result['verifier_passed'])
        self.assertTrue(result['local_verification_passed'])
        self.assertFalse(result['terminal_evidence']['verifier_passed'])
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 2\n')

    def test_plural_raw_pass_survives_blocked_goal_without_completion_receipt(self):
        install_sandbox_docker_stub(self)
        actions = iter([
            {'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 2\n'},
            {'action_type': 'command', 'command': [sys.executable, '-c', 'assert False']},
            {'action_type': 'finish'},
        ])
        class Provider:
            def complete(inner, prompt, **kwargs): return json.dumps(next(actions))
        with patch.dict(os.environ, {'ONECODE_HOME': str(self.base / 'settings'), 'ONECODE_PHASED_SESSION': '0'}):
            result = run_model_task('Fix app', self.root, provider=Provider(), api_key='offline-fixture',
                model='offline', agent_mode='terminal', approval_mode='scoped_auto', max_turns=3,
                run_id='plural-goal-truth', verifier_specs=(self.spec,), sandbox_config=SandboxConfig(self.root))
            code, inspection = inspect_run(self.root, 'plural-goal-truth')
        self.assertEqual(result['status'], 'halted')
        self.assertEqual(result['terminal_steps'][-1]['observation']['reason'], 'failing_verification_tests')
        self.assertEqual([row['status'] for row in result['verifier_results']], ['passed'])
        self.assertEqual(result['verifier_results'][0]['verification_run']['returncode'], 0)
        self.assertNotIn('verifier_receipt', result)
        self.assertTrue(result['local_verification_passed'])
        self.assertFalse(result['verifier_passed'])
        self.assertEqual(code, 0)
        self.assertEqual(inspection['delivery_status'], 'blocked')

    def test_unscoped_local_assertion_cannot_certify_goal(self):
        session = TerminalSession(self.root, 'Inspect', require_modification=False)
        session.execute_action(TerminalAction('command', command=(sys.executable, '-c', 'assert True')))
        session.execute_action(TerminalAction('finish'))
        self.assertTrue(session.steps[-1].evidence['session_completed'])
        self.assertFalse(session.steps[-1].evidence['verification_certified'])
        self.assertIsNone(session.steps[-1].evidence['goal_progress'])

    def test_collection_hint_expires_after_consumer_review_or_behavior(self):
        (self.root / 'app.py').write_text('def convert(value):\n    return value\n')
        (self.root / 'caller.py').write_text('from app import convert\ndef use(value):\n    return convert(value)[0]\n')
        for action in (TerminalAction('read_file', path='caller.py'), TerminalAction('command', command=(
                sys.executable, '-c', 'from app import convert; from caller import use; assert convert(1) == [1]; assert use(1) == 1'))):
            (self.root / 'app.py').write_text('def convert(value):\n    return value\n')
            session = TerminalSession(self.root, 'Return a list', max_turns=10)
            session.execute_action(TerminalAction('patch', path='app.py', search_block='return value', replace_block='return [value]'))
            self.assertIn('collection syntax', self.directive(session))
            session.execute_action(action)
            if action.action_type == 'read_file':
                self.assertIn('collection syntax', self.directive(session))
                acknowledge_prompt(session)
            self.assertNotIn('collection syntax', self.directive(session))

    def test_unrelated_smoke_does_not_discharge_consumer_advice(self):
        (self.root / 'app.py').write_text('def convert(value):\n    return value\n')
        session = TerminalSession(self.root, 'Return a list', max_turns=10)
        session.execute_action(TerminalAction('patch', path='app.py', search_block='return value', replace_block='return [value]'))
        session.execute_action(TerminalAction('command', command=(sys.executable, '-c', 'assert True')))
        self.assertIn('collection syntax', self.directive(session))

    def baseline(self):
        return run_verified_unittest(self.root, self.command, evidence_path=self.base / 'baseline.json')

    def test_baseline_is_diagnostic_without_environment_relabeling(self):
        baseline = self.baseline()
        session = TerminalSession(self.root, 'Fix app', verifier_spec=self.spec, baseline_verification=baseline)
        self.assertEqual(session.baseline_handoff['status'], 'validated_historical')
        self.assertEqual(session.baseline_handoff['environment_id'], baseline.environment_id)
        self.assertFalse(session._evidence_state.get('best_candidates'))
        self.assertFalse(session.target_verification_passed())
        self.assertIn('Historical baseline', session.render_turn_prompt())

    def test_stale_or_unbound_baseline_is_rejected(self):
        baseline = self.baseline()
        for changes in ({'source_hashes': {}}, {'test_hashes': {}}, {'environment_id': ''},
                        {'command': (*self.command, '-p', 'test_other.py')}, {'selection': ('other',)},
                        {'evidence_origin': 'model_claim'}, {'trusted_runner': False}):
            with self.subTest(changes=changes):
                session = TerminalSession(self.root, 'Fix app', verifier_spec=self.spec,
                                          baseline_verification=replace(baseline, **changes))
                self.assertEqual(session.baseline_handoff['status'], 'rejected')
                self.assertNotIn('Historical baseline', session.render_turn_prompt())
                self.assertFalse(session._evidence_state.get('best_candidates'))

    def test_explicit_replay_seeds_real_environment_and_counts_setup_turn(self):
        baseline = self.baseline()
        class Provider:
            calls = 0
            def complete(inner, prompt):
                inner.calls += 1
                return json.dumps({'action_type': 'patch', 'path': 'helper.py', 'search_block': 'VALUE = 7', 'replace_block': 'VALUE = 8'}) if inner.calls == 1 else json.dumps({'action_type': 'command', 'command': self.command})
        provider = Provider(); steps = []
        result = run_terminal_session('Repair', self.root, provider, max_turns=3, approval_mode='scoped_auto',
            verifier_spec=self.spec, baseline_verification=baseline, replay_baseline=True, on_step=steps.append)
        self.assertEqual(provider.calls, 2)
        self.assertEqual(result['turns_completed'], 3)
        self.assertEqual(len(steps), 3)
        self.assertEqual(result['baseline_handoff']['replay_status'], 'recorded')
        observed = result['steps'][0]['evidence']['verification_run']
        self.assertNotEqual(observed['environment_id'], baseline.environment_id)
        self.assertEqual((self.root / 'helper.py').read_text(), 'VALUE = 7\n')
        self.assertTrue(result['steps'][-1]['evidence']['verification_comparison']['lost_passed'])
        self.assertFalse(result['verifier_passed'])

    def test_read_only_and_rejected_handoffs_never_execute_setup(self):
        baseline = self.baseline()
        class Provider:
            def complete(inner, prompt): return '{"action_type":"finish"}'
        for kwargs in ({'execution_scope': 'read_only'}, {'baseline_verification': replace(baseline, source_hashes={})}):
            options = dict(baseline_verification=baseline, replay_baseline=True, verifier_spec=self.spec,
                           max_turns=1, require_modification=False)
            options.update(kwargs)
            result = run_terminal_session('Inspect', self.root, Provider(), **options)
            self.assertTrue(all(row['action']['action_type'] != 'command' for row in result['steps']))

    def test_setup_respects_approval_and_elapsed_time_without_model_call(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget

        baseline = self.baseline()
        class Provider:
            calls = 0
            def complete(inner, prompt):
                inner.calls += 1
                return '{"action_type":"finish"}'
        provider = Provider()
        denied = run_terminal_session('Repair', self.root, provider, max_turns=1,
            verifier_spec=self.spec, baseline_verification=baseline, replay_baseline=True, approval_mode='strict')
        self.assertEqual(provider.calls, 0)
        self.assertFalse(denied['steps'][0]['observation'].get('command_attempted', False))
        budget = ModelRuntimeBudget(max_wallclock_seconds=10)
        def consume_time(step): budget.started_at -= 20
        expired = run_terminal_session('Repair', self.root, provider, max_turns=3,
            verifier_spec=self.spec, baseline_verification=baseline, replay_baseline=True,
            approval_mode='scoped_auto', runtime_budget=budget, on_step=consume_time)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(expired['reason'], 'resource_budget_exceeded')
        self.assertEqual(expired['turns_completed'], 1)

    def test_unreadable_setup_returns_inspectable_failure(self):
        baseline = self.baseline()
        with patch('onecode.kernel.terminal_progress.replay_session_baseline', side_effect=OSError('cannot observe')):
            result = run_terminal_session('Repair', self.root, object(), max_turns=3,
                verifier_spec=self.spec, baseline_verification=baseline, replay_baseline=True)
        self.assertEqual(result['reason'], 'read_error')
        self.assertEqual(result['status'], 'halted')
        self.assertFalse(result['verifier_passed'])

    def test_zero_turn_budget_cannot_execute_explicit_setup(self):
        baseline = self.baseline()
        with patch('onecode.kernel.terminal_progress.replay_session_baseline', return_value=None) as replay:
            result = run_terminal_session('Repair', self.root, object(), max_turns=0,
                verifier_spec=self.spec, baseline_verification=baseline, replay_baseline=True)
        replay.assert_not_called()
        self.assertEqual(result['reason'], 'turn_limit_exhausted')
        self.assertEqual(result['turns_completed'], 0)
        self.assertEqual(result['steps'], [])


if __name__ == '__main__':
    unittest.main()

"""Restoration guidance consumes real terminal evidence without granting acceptance."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel import model_provider
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider
from onecode.kernel.model_terminal import _TerminalProviderAdapter
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, _complete_planned_turn
from onecode.kernel.terminal_progress import record_terminal_candidate
from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
from onecode.kernel.verification_evidence import TestOutcome, VerificationRun
from onecode.kernel.verifier import VerifierSpec


COMMAND = (sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-v')
MATCHED = 'Current inputs match the restored candidate'
CHANGED = 'Inputs changed after restoration'
TEST_SOURCE = ('import unittest\nfrom app import VALUE\nclass Thresholds(unittest.TestCase):\n'
               + ''.join(f'    def test_{i}(self): self.assertGreaterEqual(VALUE, {i})\n'
                         for i in range(1, 7)))


class RestorationGuidanceIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        (cls.root / 'app.py').write_text('VALUE = 0\n')
        (cls.root / 'tests').mkdir()
        (cls.root / 'tests/test_thresholds.py').write_text(TEST_SOURCE)
        cls.original_tests = (cls.root / 'tests/test_thresholds.py').read_bytes()
        environment = patch.dict(os.environ, {
            'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_RUN_COMMAND_SANDBOX': 'host',
            'ONECODE_ADAPTIVE_TURN_BUDGET': '0', 'ONECODE_SEMANTIC_SUMMARY': '0',
            'ONECODE_LONG_TASK_SHADOW': '0', 'PYTHONDONTWRITEBYTECODE': '1',
        })
        environment.start()
        cls.addClassCleanup(environment.stop)
        session = TerminalSession(cls.root, 'Make every threshold pass', max_turns=15,
            auto_approved_for_eval=True, hard_gate_rollback=False,
            verifier_spec=VerifierSpec('thresholds', list(COMMAND), '.', 30000))
        read = session.execute_action(TerminalAction('read_file', paths=('app.py', 'tests/test_thresholds.py')))
        if read.status != 'ok':
            raise AssertionError(read)
        for old, value in ((0, 5), (5, 2)):
            changed = session.execute_action(TerminalAction('patch', path='app.py',
                search_block=f'VALUE = {old}', replace_block=f'VALUE = {value}'))
            if changed.status != 'ok':
                raise AssertionError(changed)
            observation = session.execute_action(TerminalAction('command', command=COMMAND))
            if observation.exit_code != 1:
                raise AssertionError(observation)
        if (cls.root / 'app.py').read_text() != 'VALUE = 5\n':
            raise AssertionError('Real regression did not restore the five-of-six candidate bytes')
        cls.seed = session

    def setUp(self):
        (self.root / 'app.py').write_text('VALUE = 5\n')
        self.session = deepcopy(self.seed)

    def tearDown(self):
        self.assertEqual((self.root / 'tests/test_thresholds.py').read_bytes(), self.original_tests)

    def view(self, session=None):
        return render_prompt_snapshot(capture_prompt_snapshot(session or self.session,
            include_fault_hints=False), 15500, True, 'full')

    def block(self, view, key):
        block = next(block for block in view.blocks if block.key == key)
        self.assertEqual(block.level, 0)
        return block.text

    def assert_restored_unverified(self, view):
        for key in ('status', 'regressions'):
            with self.subTest(block=key):
                text = self.block(view, key)
                self.assertIn(MATCHED, text)
                self.assertIn('not yet reverified', text.lower())
                self.assertNotIn('fix lost/unrerun', text.lower())
                self.assertNotIn('adjust the implementation', text.lower())
        status = self.block(view, 'status').lower()
        self.assertIn('same selection', status)
        self.assertIn('remaining budget', status)
        regression = self.block(view, 'regressions')
        self.assertIn('historical', regression.lower())
        for number in (3, 4, 5):
            self.assertIn(f'test_thresholds.Thresholds.test_{number}', regression)

    def test_real_regression_restores_bytes_but_keeps_failed_run_historical(self):
        commands = [step for step in self.session.steps if step.action.action_type == 'command']
        runs = [VerificationRun.from_dict(step.evidence['verification_run']) for step in commands]
        self.assertEqual([(len(run.passed_ids), len(run.collected_ids)) for run in runs], [(5, 6), (2, 6)])
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 5\n')
        self.assertFalse(commands[-1].evidence['verification_run_current'])
        restoration = commands[-1].evidence['verification_comparison']['restoration']
        self.assertTrue(restoration['rolled_back'])
        self.assertNotEqual(restoration['observed_command_revision'], restoration['current_revision'])
        historical = deepcopy(commands[-1])
        self.assert_restored_unverified(self.view())
        self.assertEqual(commands[-1], historical)
        self.assertFalse(self.session.target_verification_passed())
        self.assertEqual((self.session._evidence_state['passed'], self.session._evidence_state['total']), (0, 0))

    def test_read_preserves_restoration_guidance_and_original_obligation(self):
        before = deepcopy(self.session._evidence_state['regression_alerts'])
        read = self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=1))
        self.assertEqual(read.status, 'ok', read.stderr)
        self.assert_restored_unverified(self.view())
        self.assertEqual(self.session._evidence_state['regression_alerts'], before)
        self.assertFalse(self.session.target_verification_passed())

    def test_restore_to_initial_bytes_bypasses_pre_edit_advice_without_granting_acceptance(self):
        session = TerminalSession(self.root, 'Make every threshold pass', max_turns=15,
            auto_approved_for_eval=True, hard_gate_rollback=False,
            verifier_spec=VerifierSpec('thresholds', list(COMMAND), '.', 30000))
        observation = session.execute_action(TerminalAction('command', command=COMMAND))
        self.assertEqual(observation.exit_code, 1, observation.stderr)
        observation = session.execute_action(TerminalAction('patch', path='app.py',
            search_block='VALUE = 5', replace_block='VALUE = 2'))
        self.assertEqual(observation.status, 'ok', observation.stderr)
        observation = session.execute_action(TerminalAction('command', command=COMMAND))
        self.assertEqual(observation.exit_code, 1, observation.stderr)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 5\n')
        self.assertFalse(session._evidence_state['modified'])
        self.assert_restored_unverified(self.view(session))
        self.assertFalse(session.target_verification_passed())

    def test_unavailable_current_input_snapshot_preserves_unknown_and_open_obligation(self):
        before = deepcopy(self.session._evidence_state['regression_alerts'])
        with patch('onecode.kernel.verifier_inputs.snapshot_verifier_inputs',
                   side_effect=OSError('controlled input measurement failure')):
            view = self.view()
        for key in ('status', 'regressions'):
            text = self.block(view, key)
            self.assertIn('unknown', text.lower())
            self.assertNotIn(MATCHED, text)
            self.assertNotIn(CHANGED, text)
        self.assertEqual(self.session._evidence_state['regression_alerts'], before)
        self.assertFalse(self.session.target_verification_passed())

    def test_last_turn_uses_restored_reverification_guidance_without_free_turn(self):
        self.session.max_turns = len(self.session.steps) + 1
        before = deepcopy((self.session.steps, self.session.max_turns))
        self.assert_restored_unverified(self.view())
        self.assertEqual((self.session.steps, self.session.max_turns), before)
        self.assertFalse(self.session.target_verification_passed())

    def test_edit_or_observed_external_drift_invalidates_current_restored_label(self):
        for mutation in ('patch', 'external'):
            with self.subTest(mutation=mutation):
                (self.root / 'app.py').write_text('VALUE = 5\n')
                session = deepcopy(self.seed)
                before = deepcopy(session._evidence_state['regression_alerts'])
                if mutation == 'patch':
                    observation = session.execute_action(TerminalAction('patch', path='app.py',
                        search_block='VALUE = 5', replace_block='VALUE = 4'))
                    self.assertEqual(observation.status, 'ok', observation.stderr)
                else:
                    (self.root / 'app.py').write_text('VALUE = 4\n')
                # Capture is the existing I/O boundary that observes external changes.
                view = self.view(session)
                for key in ('status', 'regressions'):
                    text = self.block(view, key)
                    self.assertIn(CHANGED, text)
                    self.assertNotIn(MATCHED, text)
                self.assertEqual(session._evidence_state['regression_alerts'], before)
                self.assertFalse(session.target_verification_passed())

    def test_different_selection_success_cannot_clear_restored_obligation(self):
        before = deepcopy(self.session._evidence_state['regression_alerts'])
        observation = self.session.execute_action(TerminalAction('command', command=(*COMMAND, '-k', 'test_1')))
        self.assertEqual(observation.exit_code, 0, observation.stderr)
        self.assertEqual(self.session._evidence_state['regression_alerts'], before)
        self.assert_restored_unverified(self.view())
        self.assertFalse(self.session.target_verification_passed())
        finish = self.session.execute_action(TerminalAction('finish'))
        self.assertEqual(finish.reason, 'failing_verification_tests')

    def test_other_environment_or_incomplete_receipt_cannot_clear_original_obligation(self):
        baseline = VerificationRun.from_dict(self.seed.steps[2].evidence['verification_run'])
        successful = replace(baseline, run_id='adversarial-followup', returncode=0,
            outcomes=tuple(TestOutcome(identity, 'passed') for identity in baseline.collected_ids))
        for changes in ({'environment_id': 'different-environment'}, {'completed': False},
                        {'errors': ('missing final receipt',)}, {'trusted_runner': False}):
            with self.subTest(changes=changes):
                session = deepcopy(self.seed)
                original_keys = set(session._evidence_state['regression_alerts'])
                # Exercise the existing comparison authority with controlled malformed
                # followup evidence; no synthetic run is installed as a current receipt.
                record_terminal_candidate(session, replace(successful, **changes))
                self.assertTrue(original_keys <= set(session._evidence_state['regression_alerts']))
                self.assert_restored_unverified(self.view(session))
                self.assertFalse(session.target_verification_passed())

    def test_matching_complete_reverification_clears_regression_but_keeps_current_failure(self):
        observation = self.session.execute_action(TerminalAction('command', command=COMMAND))
        self.assertEqual(observation.exit_code, 1, observation.stderr)
        self.assertFalse(self.session._evidence_state['regression_alerts'])
        current = VerificationRun.from_dict(self.session.steps[-1].evidence['verification_run'])
        self.assertEqual((len(current.passed_ids), len(current.collected_ids)), (5, 6))
        self.assertTrue(self.session.steps[-1].evidence['verification_run_current'])
        view = self.view()
        self.assertNotIn(MATCHED, self.block(view, 'status'))
        self.assertNotIn('not yet reverified', self.block(view, 'status').lower())
        obligations = [block for block in view.blocks if block.key.startswith('obligation:')]
        self.assertTrue(any('test_thresholds.Thresholds.test_6' in block.text for block in obligations))
        self.assertFalse(self.session.target_verification_passed())

    def test_new_current_failure_remains_actionable_while_original_reverification_is_pending(self):
        before = deepcopy(self.session._evidence_state['regression_alerts'])
        observation = self.session.execute_action(TerminalAction('command', command=(*COMMAND, '-k', 'test_6')))
        self.assertEqual(observation.exit_code, 1, observation.stderr)
        self.assertEqual(self.session._evidence_state['regression_alerts'], before)
        view = self.view()
        status = self.block(view, 'status')
        self.assertIn('patch', status.lower())
        obligations = [block for block in view.blocks if block.key.startswith('obligation:')]
        self.assertTrue(any('test_thresholds.Thresholds.test_6' in block.text for block in obligations))
        self.assertFalse(self.session.target_verification_passed())

    def test_matching_complete_success_after_repair_uses_existing_acceptance_gate(self):
        observation = self.session.execute_action(TerminalAction('patch', path='app.py',
            search_block='VALUE = 5', replace_block='VALUE = 6'))
        self.assertEqual(observation.status, 'ok', observation.stderr)
        self.assertTrue(self.session._evidence_state['regression_alerts'])
        self.assertFalse(self.session.target_verification_passed())
        observation = self.session.execute_action(TerminalAction('command', command=COMMAND))
        self.assertEqual(observation.exit_code, 0, observation.stderr)
        self.assertFalse(self.session._evidence_state['regression_alerts'])
        self.assertTrue(self.session.target_verification_passed())
        self.assertEqual(self.session.execute_action(TerminalAction('finish')).status, 'ok')

    def test_frozen_views_preserve_restoration_facts_without_io_or_delivery_receipts(self):
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        before = deepcopy((self.session.steps, self.session._evidence_state,
            self.session.file_read_history, self.session.rule_telemetry))
        self.assertIsNone(getattr(self.session, '_last_prompt_delivery_receipt', None))
        # A frozen view cannot inspect later disk bytes or silently update its facts.
        (self.root / 'app.py').write_text('VALUE = 4\n')
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('render disk read')), \
                patch.object(Path, 'read_text', side_effect=AssertionError('render disk read')), \
                patch('builtins.open', side_effect=AssertionError('render disk read')), \
                patch('subprocess.run', side_effect=AssertionError('render subprocess')):
            mandatory = None
            for capacity, auxiliary, stage in ((15500, True, 'full'), (15500, False, 'no_aux'),
                                               (0, False, 'shrink_l1')):
                with self.subTest(stage=stage):
                    view = render_prompt_snapshot(snapshot, capacity, auxiliary, stage)
                    self.assert_restored_unverified(view)
                    facts = [(block.key, block.text) for block in view.blocks
                             if block.key in {'status', 'regressions'}]
                    if mandatory is None:
                        mandatory = facts
                    self.assertEqual(facts, mandatory)
                    if capacity == 0:
                        self.assertFalse(view.source_origins)
        self.assertEqual((self.session.steps, self.session._evidence_state,
            self.session.file_read_history, self.session.rule_telemetry), before)
        self.assertIsNone(getattr(self.session, '_last_prompt_delivery_receipt', None))
        self.assertFalse(any(history['lines'] for history in self.session.file_read_history.values()))

    def test_refused_restoration_preserves_external_bytes_and_never_claims_current_match(self):
        observation = self.session.execute_action(TerminalAction('patch', path='app.py',
            search_block='VALUE = 5', replace_block='VALUE = 2'))
        self.assertEqual(observation.status, 'ok', observation.stderr)
        (self.root / 'app.py').write_text('VALUE = 3\n')
        observation = self.session.execute_action(TerminalAction('command', command=COMMAND))
        self.assertEqual(observation.exit_code, 1, observation.stderr)
        restoration = self.session.steps[-1].evidence['verification_comparison']['restoration']
        self.assertFalse(restoration['rolled_back'])
        self.assertEqual(restoration['reason'], 'unowned_workspace_change')
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 3\n')
        view = self.view()
        for key in ('status', 'regressions'):
            self.assertNotIn(MATCHED, self.block(view, key))
        self.assertTrue(self.session._evidence_state['regression_alerts'])
        self.assertFalse(self.session.target_verification_passed())

    def test_frozen_wire_confirms_only_delivered_guidance_without_changing_obligations(self):
        for delivered in (True, False):
            with self.subTest(delivered=delivered):
                session = deepcopy(self.seed)
                provider = OpenAIChatCompletionsProvider('offline-fixture')
                adapter = _TerminalProviderAdapter(provider, 'deepseek-chat', 15.0)
                seen_wire = []
                before = deepcopy(session._evidence_state['regression_alerts'])

                def open_wire(request, session=session, delivered=delivered, seen_wire=seen_wire, **kwargs):
                    seen_wire.append(bytes(request.data))
                    self.assertIsNone(session._last_prompt_delivery_receipt)
                    self.assertFalse(any(history['lines'] for history in session.file_read_history.values()))
                    if not delivered:
                        raise ValueError('controlled request failure before confirmation')
                    payload = {'usage': {'prompt_tokens': 20, 'completion_tokens': 10, 'total_tokens': 30},
                        'choices': [{'finish_reason': 'stop', 'message': {'content': '{"action_type":"finish"}'}}]}
                    return io.BytesIO(json.dumps(payload).encode())

                with patch.dict(os.environ, {'ONECODE_STREAM_CHAT': '0'}), \
                        model_budget_scope(ModelRuntimeBudget(max_total_tokens=50000)), \
                        patch.object(model_provider._SAFE_OPENER, 'open', side_effect=open_wire):
                    prompt, text, error = _complete_planned_turn(adapter, session)
                self.assertEqual(len(seen_wire), 1)
                self.assertEqual(json.loads(seen_wire[0])['messages'][0]['content'], prompt)
                self.assert_restored_unverified(session._last_view_plan)
                if delivered:
                    self.assertIsNone(error)
                    self.assertIn('finish', text)
                    self.assertEqual(session._last_prompt_delivery_receipt.prompt_sha256,
                        hashlib.sha256(prompt.encode()).hexdigest())
                    dispatch = session._request_planning['wire_dispatch']
                    self.assertEqual(dispatch['status'], 'confirmed')
                    self.assertEqual(dispatch['body_sha256'], hashlib.sha256(seen_wire[0]).hexdigest())
                else:
                    self.assertIsNotNone(error)
                    self.assertIsNone(text)
                    self.assertIsNone(session._last_prompt_delivery_receipt)
                    self.assertFalse(any(history['lines'] for history in session.file_read_history.values()))
                self.assertEqual(session._evidence_state['regression_alerts'], before)
                self.assertFalse(session.target_verification_passed())

    def test_missing_or_failed_restoration_identity_does_not_infer_success(self):
        complete = self.seed.steps[-1].evidence['verification_comparison']['restoration']
        variants = (None, {'rolled_back': False, 'errors': ['partial restore']},
                    {'rolled_back': True, 'requires_reverification': True},
                    {**complete, 'errors': ['restore was only partial']})
        for restoration in variants:
            with self.subTest(restoration=restoration):
                session = deepcopy(self.seed)
                comparisons = [session.steps[-1].evidence['verification_comparison'],
                    session._evidence_state['latest_verification_comparison'],
                    *session._evidence_state['regression_alerts'].values()]
                for comparison in comparisons:
                    comparison.pop('restoration', None)
                    if restoration is not None:
                        comparison['restoration'] = dict(restoration)
                session._evidence_state.pop('last_candidate_restoration', None)
                if restoration is not None:
                    session._evidence_state['last_candidate_restoration'] = dict(restoration)
                view = self.view(session)
                for key in ('status', 'regressions'):
                    self.assertNotIn(MATCHED, self.block(view, key))
                self.assertTrue(session._evidence_state['regression_alerts'])
                self.assertFalse(session.target_verification_passed())


if __name__ == '__main__':
    unittest.main()

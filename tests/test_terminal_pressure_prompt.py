"""Pressure compaction preserves authority and unresolved historical obligations."""
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep
from tests.test_batch1_failure_identity import command_step, run_record


class PressurePromptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.session = TerminalSession(Path(temporary.name), 'Repair the declared behavior', max_turns=20)

    def test_pressure_folds_static_heuristics_but_keeps_scope_and_action_protocol(self):
        static = 'Code Contracts: ' + 'static inference ' * 250
        with patch('onecode.kernel.terminal_loop._build_code_contract_checklist', return_value=static):
            full = self.session.render_turn_prompt()
            compact = self.session.render_turn_prompt(compact_auxiliary=True)
        self.assertIn(static, full)
        self.assertLess(len(compact), len(full) - 2500)
        self.assertNotIn('static inference', compact)
        for fact in ('Repair the declared behavior', 'Anti-tamper', 'strictly immutable', 'action_type', 'finish'):
            self.assertIn(fact, compact)
        self.assertFalse(self.session.is_finished)

    def test_all_unresolved_selections_survive_history_window_compaction(self):
        first = command_step(run_record(('python3', '-m', 'unittest', 'tests.alpha'), ids=('alpha.failed',)), 1)
        second = command_step(run_record(('python3', '-m', 'unittest', 'tests.beta'), ids=('beta.failed',)), 2)
        self.session.steps = [first, second] + [
            TerminalStep(i, TerminalAction('locate_symbol', path=f'symbol_{i}'),
                         TerminalObservation('locate_symbol', 'ok', output='No matching symbol'))
            for i in range(3, 13)
        ]
        prompt = self.session.render_turn_prompt(compact_auxiliary=True)
        self.assertIn('alpha.failed', prompt)
        self.assertIn('beta.failed', prompt)
        self.assertIn('Unresolved execution obligations', prompt)
        self.assertEqual(first.evidence['verification_run']['returncode'], 1)
        self.assertFalse(self.session.goal_acceptance_passed())

    def test_all_regression_ids_survive_pressure_not_only_first_four(self):
        lost = [f'test.lost_{i}' for i in range(9)]
        unknown = [f'test.unknown_{i}' for i in range(9)]
        self.session._evidence_state['regression_alerts'] = {
            'selection': {'lost_passed': lost, 'unknown_previous_passes': unknown}}
        prompt = self.session.render_turn_prompt(compact_auxiliary=True)
        for identity in lost + unknown:
            self.assertIn(identity, prompt)

    def test_read_only_scope_survives_pressure(self):
        from onecode.kernel.execution_scope import ExecutionScope
        self.session.execution_scope = ExecutionScope.READ_ONLY
        prompt = self.session.render_turn_prompt(compact_auxiliary=True)
        self.assertIn('All workspace files are read-only', prompt)
        self.assertNotIn('3. Write File:', prompt)

    def test_observed_interface_defects_survive_folding_static_advisories(self):
        self.session.broken_exports = {'app.py': ['mandatory_missing_export']}
        self.session.signature_drifts = {'app.py': ['public_api: parameter token removed/renamed']}
        prompt = self.session.render_turn_prompt(compact_auxiliary=True)
        self.assertIn('mandatory_missing_export', prompt)
        self.assertIn('public_api: parameter token removed/renamed', prompt)

    def test_current_explicit_covering_verifier_retires_matching_prompt_obligation(self):
        from onecode.kernel.verifier import VerifierSpec
        failed = command_step(run_record())
        spec = VerifierSpec('target', list(failed.action.command), '.', 1000)
        session = TerminalSession(self.session.workspace, 'Inspect', require_modification=False, verifier_specs=(spec,))
        session.steps = [failed]
        session._explicit_verifiers.results = [{'id': 'target', 'status': 'passed', 'verification_run': run_record(passed=True).to_dict()}]
        with patch.object(session._explicit_verifiers, 'current', return_value=True):
            prompt = session.render_turn_prompt(compact_auxiliary=True)
        self.assertNotIn('Unresolved execution obligations', prompt)


class PartialReadFailurePressureTests(unittest.TestCase):
    def _assert_failure_visible(self, *, capacity, later_read, failure_kind):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / 'a.py').write_text('VALUE = 1\n')
            if failure_kind == 'empty_file':
                (workspace / 'empty.py').write_text('')
                failed_path = 'empty.py'
            elif failure_kind == 'decode_error':
                (workspace / 'bad.bin').write_bytes(b'\xff')
                failed_path = 'bad.bin'
            else:
                failed_path = 'missing.py'
            session = TerminalSession(workspace, 'Inspect the batch and report unavailable evidence', max_turns=5)
            observation = session.execute_action(TerminalAction(
                'read_file', path='a.py', paths=('a.py', failed_path)))
            self.assertEqual(observation.status, 'ok')
            self.assertTrue(any(event.get('kind') == 'failure' and event['path'] == failed_path
                                for event in observation.read_events))
            if later_read:
                session.execute_action(TerminalAction('read_file', path='a.py', start_line=1, end_line=1))
            before_events = deepcopy(observation.read_events)
            before_stderr = observation.stderr
            prompt = session.render_turn_prompt(global_read_budget_chars=capacity, compact_auxiliary=True)
            history = prompt[prompt.index('Execution History:'):]
            self.assertIn(failed_path, history, 'pressure projection must retain each failed batch item')
            if failure_kind == 'empty_file':
                self.assertIn('empty_file', history)
            elif failure_kind == 'decode_error':
                self.assertIn("Error reading 'bad.bin'", history)
            else:
                self.assertIn("File 'missing.py' does not exist.", history)
            self.assertEqual(observation.read_events, before_events)
            self.assertEqual(observation.stderr, before_stderr)
            receipt = session._pending_prompt_receipt
            visible_paths = {path for path, _, lines in receipt.visible if lines}
            self.assertNotIn(failed_path, visible_paths)
            if capacity == 0:
                self.assertEqual(visible_paths, set())
            else:
                expected = hashlib.sha256((workspace / 'a.py').read_bytes()).hexdigest()
                self.assertIn(('a.py', expected, frozenset({1})), receipt.visible)
            self.assertFalse(session.file_read_history['a.py']['lines'], 'rendering is not delivery')

    def test_successful_partial_batch_retains_failure_at_zero_and_full_capacity(self):
        for capacity in (0, 15500):
            for failure_kind in ('missing_file', 'empty_file', 'decode_error'):
                with self.subTest(capacity=capacity, failure=failure_kind):
                    self._assert_failure_visible(capacity=capacity, later_read=False, failure_kind=failure_kind)

    def test_merged_old_read_stub_retains_its_partial_failure(self):
        for capacity in (0, 15500):
            with self.subTest(capacity=capacity):
                self._assert_failure_visible(capacity=capacity, later_read=True, failure_kind='missing_file')

    def test_projection_limited_sibling_keeps_identity_and_capacity_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / 'ok.py').write_text('VALUE = 1\n')
            (workspace / 'huge.py').write_text('PAYLOAD = "' + 'x' * 17000 + '"\n')
            session = TerminalSession(workspace, 'Inspect both files', max_turns=10)
            observation = session.execute_action(TerminalAction('read_file', paths=('ok.py', 'huge.py')))
            self.assertEqual(observation.status, 'ok')
            limited = next(event for event in observation.read_events if event['path'] == 'huge.py')
            self.assertEqual(limited['kind'], 'projection_limited')
            self.assertFalse(limited['projection_eligible'])
            events_before = deepcopy(observation.read_events)
            for later_read in (False, True):
                if later_read:
                    session.execute_action(TerminalAction('read_file', path='ok.py', start_line=1, end_line=1))
                for capacity in (0, 15500):
                    with self.subTest(capacity=capacity, later_read=later_read):
                        prompt = session.render_turn_prompt(global_read_budget_chars=capacity, compact_auxiliary=True)
                        history = prompt[prompt.index('Execution History:'):]
                        self.assertIn('huge.py', history)
                        self.assertIn('projection_limited', history)
                        self.assertIn(observation.stderr, history)
                        self.assertNotIn('failed_items', history)
                        self.assertNotIn('huge.py', {path for path, _, _ in session._pending_prompt_receipt.visible})
                        self.assertEqual(observation.read_events, events_before)

    def test_exhausted_sibling_is_withheld_without_labeling_the_repair_as_failed(self):
        from onecode.kernel.terminal_read_effort import READ_EFFORT_LIMIT, charge_read_effort
        from onecode.kernel.terminal_prompt_projection import commit_prompt_delivery
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            for path in ('repair.py', 'sibling.py'):
                (workspace / path).write_text('VALUE = 1\n')
            session = TerminalSession(workspace, 'Repair one file', max_turns=20)
            batch = TerminalAction('read_file', paths=('repair.py', 'sibling.py'))
            session.execute_action(batch)
            self.assertTrue(commit_prompt_delivery(session, session.render_turn_prompt()))
            for _ in range(READ_EFFORT_LIMIT):
                self.assertIsNone(charge_read_effort(session, [{'kind': 'context_recovery', 'missing': {1}}]))
            failed = session.execute_action(TerminalAction('patch', path='repair.py',
                search_block='MISSING = 0', replace_block='VALUE = 2'))
            self.assertEqual(failed.status, 'error')
            observation = session.execute_action(batch)
            self.assertEqual(observation.status, 'ok')
            repair, sibling = observation.read_events
            self.assertEqual(repair['kind'], 'repair_recovery')
            self.assertTrue(repair['projection_eligible'])
            self.assertFalse(sibling['projection_eligible'])
            self.assertEqual(sibling['read_effort']['reason'], 'exploration_budget_exhausted')
            events_before = deepcopy(observation.read_events)
            for capacity in (0, 15500):
                with self.subTest(capacity=capacity):
                    prompt = session.render_turn_prompt(global_read_budget_chars=capacity, compact_auxiliary=True)
                    history = prompt[prompt.index('Execution History:'):]
                    self.assertIn('sibling.py', history)
                    self.assertIn('exploration_budget_exhausted', history)
                    self.assertIn(observation.stderr, history)
                    self.assertNotIn('failed_items', history)
                    self.assertEqual(observation.read_events, events_before)

    def test_successful_pending_delivery_is_not_a_failed_or_withheld_read_item(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / 'ok.py').write_text('VALUE = 1\n')
            session = TerminalSession(workspace, 'Inspect', max_turns=3)
            observation = session.execute_action(TerminalAction('read_file', path='ok.py'))
            self.assertFalse(observation.read_events[0]['delivered'])
            self.assertTrue(observation.read_events[0]['projection_eligible'])
            for capacity in (0, 15500):
                prompt = session.render_turn_prompt(global_read_budget_chars=capacity, compact_auxiliary=True)
                self.assertNotIn('Partial read results', prompt)
                self.assertNotIn('failed_items', prompt)
                self.assertNotIn('withheld_items', prompt)


if __name__ == '__main__':
    unittest.main()

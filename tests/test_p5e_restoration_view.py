"""Selection/event identity cannot be inferred from scores or carried advice."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import unittest

from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
from onecode.kernel.terminal_progress import selection_key
from onecode.kernel.terminal_restoration_view import build_restoration_view, regression_messages
from tests.test_batch1_failure_identity import command_step, run_record


class RestorationViewTests(unittest.TestCase):
    def setUp(self):
        self.run = run_record()
        self.key = selection_key(self.run)
        self.restoration = {'rolled_back': True, 'errors': [], 'requires_reverification': True,
            'current_verification_state': 'unverified_after_restoration',
            'observed_command_revision': 'a' * 64, 'current_revision': 'b' * 64}
        self.comparison = {'lost_passed': ['test_app.value'], 'unknown_previous_passes': [],
                           'restoration': self.restoration}
        self.step = command_step(self.run)
        self.step.evidence.update(verification_comparison=self.comparison, verification_run_current=False)
        self.state = {'regression_alerts': {self.key: self.comparison}}

    def view(self, steps=None, state=None, revision='b' * 64):
        return build_restoration_view(steps or [self.step], state or self.state, revision)

    def test_full_identity_and_immutable_view_are_bound_to_execution_not_read_copy(self):
        read = TerminalStep(2, TerminalAction('read_file', path='app.py'),
            TerminalObservation('read_file', 'ok'), evidence=deepcopy(self.step.evidence))
        state = deepcopy(self.state)
        view = self.view([self.step, read], state)
        self.assertEqual(view.rows[0].restoration_index, 0)
        self.assertEqual(view.rows[0].current_relation, 'restored')
        self.assertIn('host-env', view.rows[0].identity)
        state['regression_alerts'][self.key]['lost_passed'].clear()
        self.assertEqual(view.rows[0].lost, ('test_app.value',))
        self.assertFalse(self.view([read]).restored_rows)

    def test_changed_and_unknown_revisions_never_claim_current_restored(self):
        for revision, expected in [(None, 'unknown'), ('c' * 64, 'changed')]:
            with self.subTest(revision=revision):
                view = self.view(revision=revision)
                self.assertEqual(view.rows[0].current_relation, expected)
                self.assertNotIn('Current inputs match', ''.join(regression_messages(view)))

    def test_equal_run_id_different_selection_or_environment_cannot_borrow_restore(self):
        for run in (replace(self.run, environment_id='sandbox-env'),
                    run_record(('python3', '-m', 'unittest', 'tests.other'))):
            with self.subTest(run=run):
                key = selection_key(run)
                state = {'regression_alerts': {self.key: self.comparison, key: self.comparison},
                         'best_candidates': {key: SimpleNamespace(run=run)}}
                view = self.view(state=state)
                self.assertEqual(len(view.restored_rows), 1)
                self.assertEqual(view.restored_rows[0].key, self.key)
                other = next(row for row in view.rows if row.key == key)
                self.assertIn(run.environment_id, other.identity)

    def test_retired_alert_is_not_recreated_from_latest_historical_comparison(self):
        view = self.view(state={'regression_alerts': {}, 'latest_verification_comparison': self.comparison})
        self.assertFalse(view.rows)

    def test_unproven_restoration_reports_unknown_and_keeps_selection_identity(self):
        for changes in ({'errors': ['partial']}, {'rolled_back': False},
                        {'current_revision': ''}, {'requires_reverification': False}):
            with self.subTest(changes=changes):
                state = deepcopy(self.state)
                state['regression_alerts'][self.key]['restoration'].update(changes)
                state['best_candidates'] = {self.key: SimpleNamespace(run=self.run)}
                view = self.view(state=state)
                self.assertFalse(view.restored_rows)
                text = ''.join(regression_messages(view))
                self.assertIn(self.key, text)
                self.assertIn('not established', text)
                self.assertIn('host-env', text)

    def test_missing_event_keeps_unknown_even_with_matching_candidate(self):
        self.state['best_candidates'] = {self.key: SimpleNamespace(run=self.run)}
        read = TerminalStep(2, TerminalAction('read_file', path='app.py'),
            TerminalObservation('read_file', 'ok'), evidence=deepcopy(self.step.evidence))
        view = self.view([read])
        self.assertFalse(view.restored_rows)
        self.assertIn('not established', ''.join(regression_messages(view)))


if __name__ == '__main__':
    unittest.main()

"""Writer-proven source shares confirmation while retaining its distinct origin."""
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, _complete_planned_turn
from onecode.kernel.terminal_prompt_projection import commit_prompt_delivery, confirmed_prompt_delivery


class AppliedSourceDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'app.py').write_text('HEAD = 0\nVALUE = 1\nTAIL = 3\n')
        self.session = TerminalSession(self.root, 'Set VALUE to 2', max_turns=20)

    def apply(self):
        observation = self.session.execute_action(TerminalAction('patch', path='app.py',
            search_block='VALUE = 1', replace_block='VALUE = 2'))
        self.assertEqual(observation.status, 'ok', observation)
        return observation

    def test_patch_without_read_projects_only_final_changed_line_after_confirmation(self):
        observation = self.apply()
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertIn('   2 | VALUE = 2', prompt)
        self.assertNotIn('   1 | HEAD', prompt)
        self.assertNotIn('   3 | TAIL', prompt)
        self.assertFalse(observation.read_events)
        self.assertFalse(self.session.file_read_history.get('app.py', {}).get('lines'))
        epoch = self.session._read_effort.progress_epoch
        self.assertTrue(commit_prompt_delivery(self.session, prompt))
        self.assertEqual(self.session.file_read_history['app.py']['lines'], {2})
        self.assertEqual(self.session.file_read_lines['app.py'], {2})
        self.assertEqual(self.session._read_effort.progress_epoch, epoch)
        self.assertEqual(self.session._read_effort.coverage[(
            'app.py', self.session.file_read_history['app.py']['version'])], {2})
        receipt = confirmed_prompt_delivery(self.session)
        self.assertEqual(receipt['source_views'][0]['origin'], 'applied_patch')
        self.assertEqual(receipt['source_views'][0]['line_ranges'], [[2, 2]])
        self.assertEqual(len(self.session.steps), 1)

    def test_discarded_full_candidate_and_zero_view_do_not_confirm_patch_lines(self):
        self.apply()
        full = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertIn('   2 | VALUE = 2', full)
        reduced = self.session.render_turn_prompt(include_fault_hints=False, global_read_budget_chars=0)
        self.assertFalse(commit_prompt_delivery(self.session, full))
        self.assertTrue(commit_prompt_delivery(self.session, reduced))
        self.assertFalse(self.session.file_read_history.get('app.py', {}).get('lines'))

    def test_external_drift_between_planning_and_confirmation_archives_old_source_only(self):
        self.apply()
        expected = hashlib.sha256((self.root / 'app.py').read_bytes()).hexdigest()
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertIn('   2 | VALUE = 2', prompt)
        (self.root / 'app.py').write_text('EXTERNAL = 9\n')
        current = hashlib.sha256((self.root / 'app.py').read_bytes()).hexdigest()
        self.assertTrue(commit_prompt_delivery(self.session, prompt))
        self.assertEqual(self.session._versioned_file_read_history[('app.py', expected)]['lines'], {2})
        self.assertEqual(self.session.file_read_history['app.py']['version'], current)
        self.assertFalse(self.session.file_read_history['app.py']['lines'])
        self.assertFalse(self.session.file_read_lines.get('app.py'))
        next_prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertNotIn('   2 | VALUE = 2', next_prompt)
        self.assertNotIn('EXTERNAL = 9', next_prompt)

    def test_provider_failure_confirms_nothing_and_input_length_response_confirms_origin(self):
        from onecode.kernel.model_provider import ModelOutputError, ModelProviderError
        for output in ('http_error', 'length'):
            with self.subTest(output=output):
                (self.root / 'app.py').write_text('HEAD = 0\nVALUE = 1\nTAIL = 3\n')
                self.session = TerminalSession(self.root, 'fix', max_turns=5)
                self.apply()
                class Provider:
                    def complete(inner, prompt, output=output):
                        if output == 'http_error':
                            raise ModelProviderError('controlled failure', status_code=401)
                        raise ModelOutputError('output_truncated')
                with patch('onecode.kernel.terminal_loop._model_retry_backoff'):
                    prompt, _, error = _complete_planned_turn(Provider(), self.session)
                self.assertIn('   2 | VALUE = 2', prompt)
                self.assertIsNotNone(error)
                self.assertEqual(bool(self.session.file_read_history.get('app.py', {}).get('lines')), output == 'length')

    def test_patch_snapshot_render_pure_after_capture(self):
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
        self.apply()
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        before = deepcopy((self.session.steps, self.session.file_read_history, self.session.rule_telemetry))
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('live read')), \
                patch.object(Path, 'read_text', side_effect=AssertionError('live read')):
            view = render_prompt_snapshot(snapshot, 439, False, 'shrink_l1')
        self.assertIn('   2 | VALUE = 2', view.serialize())
        self.assertEqual(before, (self.session.steps, self.session.file_read_history, self.session.rule_telemetry))

    def test_projection_verifier_accepts_writer_rows_only_at_current_anchor(self):
        from onecode.kernel.terminal_prompt_projection import _verified_projected_read_lines
        self.session.execute_action(TerminalAction('read_file', path='app.py'))
        old_text = self.session.steps[-1].observation.output
        observation = self.apply()
        self.session.render_turn_prompt(include_fault_hints=False)
        view = self.session._last_view_plan
        verified = _verified_projected_read_lines(self.session.steps, dict(view.source_slots))
        expected = observation.applied_sources[0].after_sha256
        self.assertEqual(verified[('app.py', expected)], {2})
        self.assertEqual(_verified_projected_read_lines(self.session.steps, {0: old_text}), {})

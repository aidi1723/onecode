"""Rule closure across observed outcomes, visible evidence and final feedback."""
from pathlib import Path
import hashlib
import os
import tempfile
import unittest
import sys
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, TerminalSession, TerminalStep,
    _append_execution_history, _read_file_observation,
)
from onecode.kernel.terminal_prompt_projection import _build_merged_read_projection
from tests.read_delivery_harness import acknowledge_prompt


class FoundationDeliveryRulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)
        (self.ws / 'a.py').write_text('VALUE = 1\n')
        self.session = TerminalSession(self.ws, 'correct source using observed evidence', max_turns=40)

    def test_patch_failure_never_claims_success_and_reason_survives_off(self):
        with patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off'}):
            self.session.execute_action(TerminalAction('read_file', path='a.py'))
            obs = self.session.execute_action(TerminalAction('patch', path='a.py', search_block='absent', replace_block='VALUE = 2'))
            self.assertEqual(obs.status, 'error')
            self.assertEqual(obs.changed_paths, ())
            self.assertNotIn('Successfully', obs.output)
            prompt = self.session.render_turn_prompt(include_fault_hints=False)
            self.assertIn('patch_mismatch', prompt)
            self.assertNotIn('Successfully patched', prompt)

    def test_failure_history_keeps_reason_even_with_nonempty_tool_summary(self):
        step = TerminalStep(1, TerminalAction('patch', path='a.py'), TerminalObservation(
            'patch', 'error', output='tool stopped after partial work', reason='fixture_failure', stderr='disk error', changed_paths=('a.py',)))
        sections = []
        _append_execution_history(sections, [step])
        text = '\n'.join(sections)
        self.assertIn('fixture_failure', text)
        self.assertIn('disk error', text)
        self.assertIn('a.py', text)

    def exhausted(self):
        text = ''.join(f'VALUE_{i:03d} = {i}\n' for i in range(1, 91))
        (self.ws / 'a.py').write_text(text)
        self.session.file_read_history['a.py'] = {
            'version': hashlib.sha256(text.encode()).hexdigest(), 'lines': set(range(1, 91)),
            'fetched_lines': set(range(1, 91)), 'recovered_lines': set(range(1, 91)),
            'recovered_ranges': set(), 'delivered': True,
        }
        self.session.file_read_lines['a.py'] = set()
        self.session.file_redundant_reads['a.py'] = 2

    def take(self, action):
        obs = _read_file_observation(self.session, action)
        self.session.steps.append(TerminalStep(len(self.session.steps) + 1, action, obs))
        acknowledge_prompt(self.session)
        return obs

    def test_targeted_currently_missing_range_recovers_without_new_progress(self):
        self.exhausted()
        original_quota = set(self.session.file_read_history['a.py']['recovered_lines'])
        obs = self.take(TerminalAction('read_file', path='a.py', start_line=20, end_line=25))
        self.assertEqual(obs.status, 'ok', obs.stderr)
        self.assertEqual(obs.read_events[0]['kind'], 'context_recovery')
        self.assertEqual(obs.read_events[0]['new_line_count'], 0)
        self.assertEqual(obs.read_events[0]['delivered_lines'], list(range(20, 26)))
        self.assertEqual(self.session.file_read_history['a.py']['recovered_lines'], original_quota)
        self.assertEqual(self.session.file_redundant_reads['a.py'], 2)
        again = self.take(TerminalAction('read_file', path='a.py', start_line=20, end_line=25))
        self.assertNotEqual(again.status, 'ok')

    def test_previously_recovered_full_file_is_recoverable_when_currently_missing(self):
        self.exhausted()
        obs = self.take(TerminalAction('read_file', path='a.py', start_line=1, end_line=90))
        self.assertEqual(obs.status, 'ok', obs.stderr)
        self.assertEqual(obs.read_events[0]['kind'], 'context_recovery')
        self.assertEqual(obs.read_events[0]['missing_line_ranges'], [[1, 90]])
        self.assertEqual(obs.read_events[0]['new_line_count'], 0)
        self.assertFalse(obs.read_events[0].get('targeted_recovery'))
        again = self.take(TerminalAction('read_file', path='a.py', start_line=1, end_line=90))
        self.assertNotEqual(again.status, 'ok')
        self.assertEqual(again.read_events[0]['kind'], 'same_version_repeat')

    def test_batch_recovers_missing_lines_without_spending_a_single_file_exception(self):
        self.exhausted()
        (self.ws / 'b.py').write_text((self.ws / 'a.py').read_text())
        self.session.file_read_history['b.py'] = {k: set(v) if isinstance(v, set) else v for k, v in self.session.file_read_history['a.py'].items()}
        self.session.file_redundant_reads['b.py'] = 2
        obs = self.take(TerminalAction('read_file', paths=('a.py', 'b.py'), start_line=20, end_line=25))
        self.assertEqual(obs.status, 'ok', obs.stderr)
        for event in obs.read_events:
            self.assertEqual(event['kind'], 'context_recovery')
            self.assertEqual(event['missing_line_ranges'], [[20, 25]])
            self.assertEqual(event['new_line_count'], 0)
            self.assertEqual(event['read_effort']['total_cost'], 1)
            self.assertFalse(event.get('targeted_recovery'))

    def test_error_read_shares_one_versioned_source_projection(self):
        version = hashlib.sha256(b'VALUE = 1\n').hexdigest()
        output = '## a.py (lines 1-1 of 1)\n   1 | VALUE = 1'
        steps = [TerminalStep(i, TerminalAction('read_file', path='a.py'), TerminalObservation(
            'read_file', status, output=output, reason=reason,
            read_events=({'path': 'a.py', 'content_sha256': version, 'delivered': True},)))
            for i, status, reason in [(1, 'ok', None), (2, 'error', 'repeated_read')]]
        rendered = _build_merged_read_projection(steps)
        self.assertEqual('\n'.join(rendered.values()).count('   1 | VALUE = 1'), 1)
        self.assertLessEqual(sum(map(len, rendered.values())), 15500)

    def test_failed_command_partial_write_invalidates_old_read_projection(self):
        with patch.dict(os.environ, {'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            self.session.execute_action(TerminalAction('read_file', path='a.py'))
            obs = self.session.execute_action(TerminalAction('command', command=(
                sys.executable, '-c', "from pathlib import Path; Path('a.py').write_text('VALUE = 2\\n'); raise SystemExit(1)")))
            self.assertEqual(obs.status, 'error')
            self.assertEqual(obs.changed_paths, ('a.py',))
            rendered = _build_merged_read_projection(self.session.steps)
            self.assertNotIn('VALUE = 1', '\n'.join(rendered.values()))
            self.assertIn('superseded', '\n'.join(rendered.values()))

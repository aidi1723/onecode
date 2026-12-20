"""End-to-end consumers preserve bounded text and truthful test integrity."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, TerminalSession, TerminalStep,
    _append_execution_history, run_terminal_session,
)


class DeliveryRuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        (self.workspace / 'app.py').write_text('VALUE = 1\n')
        (self.workspace / 'tests').mkdir()
        self.test_file = self.workspace / 'tests/test_app.py'
        self.original = 'import unittest\nclass Tests(unittest.TestCase):\n    def test_value(self): self.assertEqual(1, 1)\n'
        self.test_file.write_text(self.original)

    def test_final_history_does_not_resurrect_omitted_projection(self):
        source = '## app.py (lines 1-1 of 1)\n   1 | VALUE = 1\n'
        step = TerminalStep(1, TerminalAction('read_file', path='app.py'),
                            TerminalObservation('read_file', 'ok', output=source))
        sections = []
        with patch('onecode.kernel.terminal_loop._build_merged_read_projection', return_value={}):
            _append_execution_history(sections, [step])
        self.assertNotIn('VALUE = 1', '\n'.join(sections))

    def test_preexecution_denial_keeps_hash_integrity_truthful_and_finish_blocked(self):
        session = TerminalSession(self.workspace, 'protect tests', approval_mode='scoped_auto')
        action = TerminalAction('command', command=(
            'python3', '-c', "open('tests/test_app.py', 'w').write('changed')"))
        observation = session.execute_action(action)
        self.assertEqual(observation.reason, 'preset_test_immutable')
        self.assertEqual(observation.executed_command, ())
        self.assertEqual(self.test_file.read_text(), self.original)
        self.assertFalse(session.test_integrity_broken)
        self.assertTrue(session.test_mutation_attempted)
        self.assertTrue(session.verify_test_files_integrity()[0])
        finish = session.execute_action(TerminalAction('finish'))
        self.assertEqual(finish.reason, 'preset_test_immutable')
        self.assertIn('attempt', finish.stderr.lower())
        self.assertFalse(session.test_integrity_broken)

    def test_real_hash_mutation_still_latches_broken_and_restores_test(self):
        session = TerminalSession(self.workspace, 'detect actual test change')
        self.test_file.write_text('changed\n')
        intact, _ = session.verify_test_files_integrity()
        self.assertFalse(intact)
        self.assertTrue(session.test_integrity_broken)
        self.assertEqual(self.test_file.read_text(), self.original)

    def test_denied_write_still_halts_real_loop_before_next_model_action(self):
        class Provider:
            def __init__(self): self.calls = 0
            def complete(self, prompt, **kwargs):
                self.calls += 1
                return json.dumps({'action_type': 'command', 'command': [
                    'python3', '-c', "open('tests/test_app.py', 'w').write('changed')"]})
        provider = Provider()
        result = run_terminal_session('keep tests intact', self.workspace, provider,
                                      max_turns=3, approval_mode='scoped_auto')
        self.assertEqual(result['reason'], 'preset_test_immutable')
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.test_file.read_text(), self.original)


if __name__ == '__main__':
    unittest.main()

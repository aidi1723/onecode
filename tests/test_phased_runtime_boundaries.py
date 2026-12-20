"""Phase transitions retain security stops and a single authoritative turn budget."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.phased_terminal import run_phased_terminal_session
from onecode.kernel.terminal_loop import TerminalAction


class PhasedRuntimeBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'app.py').write_text('VALUE = 1\n')

    def test_non_budget_halt_in_phase_one_cannot_execute_phase_two(self):
        for reason in ('scope_violation', 'approval_required', 'stagnation_loop', 'read_error'):
            with self.subTest(reason=reason), patch('onecode.kernel.phased_terminal.run_terminal_session',
                    return_value={'status': 'halted', 'reason': reason, 'steps': [], 'turns_completed': 0}) as run:
                result = run_phased_terminal_session('Inspect', self.root, object(), max_turns=9)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(result['reason'], reason)

    def test_phase_one_strict_approval_is_not_synthesized(self):
        calls = []

        def run(*args, **kwargs):
            calls.append(kwargs)
            return {'status': 'completed', 'reason': 'agent_finished', 'steps': [], 'explanation': 'Plan'}

        with patch('onecode.kernel.phased_terminal.run_terminal_session', side_effect=run):
            run_phased_terminal_session('Inspect', self.root, object(), max_turns=9, approval_mode='strict')
        callback = calls[0]['execution_approval']
        self.assertIsNone(callback)

    def test_phase_subsessions_do_not_reexpand_total_budget(self):
        calls = []

        def run(*args, **kwargs):
            calls.append(kwargs)
            steps = [{'turn_index': 1, 'action': {'action_type': 'finish'}, 'observation': {'status': 'ok'}}]
            return {'status': 'completed', 'reason': 'agent_finished', 'steps': steps, 'explanation': 'Plan'}

        with patch('onecode.kernel.phased_terminal.run_terminal_session', side_effect=run), \
                patch('onecode.kernel.phased_terminal.resolve_adaptive_turn_budget', return_value=15):
            run_phased_terminal_session('Inspect', self.root, object(), max_turns=15)
        self.assertTrue(all(call.get('allow_budget_extension') is False for call in calls))
        self.assertEqual(calls[1]['max_turns'], 14)

    def test_phase_callback_does_not_approve_write_actions(self):
        calls = []
        def run(*args, **kwargs):
            calls.append(kwargs)
            return {'status': 'halted', 'reason': 'scope_violation', 'steps': []}
        with patch('onecode.kernel.phased_terminal.run_terminal_session', side_effect=run):
            run_phased_terminal_session('Inspect', self.root, object(), max_turns=9,
                                        execution_approval=lambda _: True)
        self.assertFalse(calls[0]['execution_approval'](TerminalAction('write_file', path='app.py', content='x')))

    def test_governance_off_skips_adaptive_budget(self):
        calls = []
        def run(*args, **kwargs):
            calls.append(kwargs)
            return {'status': 'completed', 'steps': [{'turn_index': 1, 'action': {'action_type': 'finish'}}]}
        with patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off'}), \
                patch('onecode.kernel.phased_terminal.run_terminal_session', side_effect=run), \
                patch('onecode.kernel.phased_terminal.resolve_adaptive_turn_budget', return_value=20) as resolve:
            run_phased_terminal_session('Inspect', self.root, object(), max_turns=15)
        self.assertEqual(calls[1]['max_turns'], 14)
        resolve.assert_not_called()


if __name__ == '__main__':
    unittest.main()

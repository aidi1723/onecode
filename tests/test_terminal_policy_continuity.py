"""Policy state follows the logical task across phase handoffs and projections."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.phased_terminal import run_phased_terminal_session
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from tests.read_delivery_harness import acknowledge_prompt


class TerminalPolicyContinuityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        (self.workspace / 'app.py').write_text('VALUE = 1\n')
        (self.workspace / 'tests').mkdir()
        (self.workspace / 'tests/test_app.py').write_text('VALUE = 1\n')
        self.command = ('python3', '-c', "for line in open('tests/test_app.py').readlines(): print(line)")

    def run_phased(self, actions):
        queue = iter(actions)
        with patch('subprocess.run', side_effect=AssertionError('refused commands must not execute')):
            return run_phased_terminal_session(
                'Inspect only', self.workspace, lambda prompt: json.dumps(next(queue)),
                max_turns=7, plan_turns=2, require_modification=False, approval_mode='scoped_auto',
            )

    def test_consecutive_refusals_span_phase_handoff(self):
        result = self.run_phased([
            {'action_type': 'read_file', 'path': 'app.py'},
            {'action_type': 'command', 'command': self.command},
            {'action_type': 'command', 'command': self.command},
            {'action_type': 'finish'},
        ])
        self.assertEqual(result['reason'], 'repeated_unproven_test_command')
        self.assertEqual(result['status'], 'halted')
        self.assertEqual(result['turns_completed'], 3)

    def test_structured_read_breaks_consecutive_refusals_across_handoff(self):
        result = self.run_phased([
            {'action_type': 'read_file', 'path': 'app.py'},
            {'action_type': 'command', 'command': self.command},
            {'action_type': 'read_file', 'path': 'tests/test_app.py'},
            {'action_type': 'command', 'command': self.command},
            {'action_type': 'finish'},
        ])
        self.assertEqual(result['status'], 'completed', result)

    def test_unproven_refusal_does_not_claim_actual_boundary_breach(self):
        session = TerminalSession(self.workspace, 'Inspect', require_modification=False, approval_mode='scoped_auto')
        session.execute_action(TerminalAction('command', command=self.command))
        first = session.steps[-1].evidence
        self.assertEqual(first['boundary_breaches'], 0)
        self.assertTrue(first['outcome_classification']['step_recoverable'])
        self.assertEqual(first['outcome_classification']['session_action'], 'continue')
        session.execute_action(TerminalAction('read_file', path='tests/test_app.py'))
        self.assertEqual(session.steps[-1].evidence['boundary_breaches'], 0)
        self.assertNotEqual(session.steps[-1].evidence['remediation_step']['remediation_action'], 'restore_boundary')

    def test_explicit_write_refusal_remains_a_boundary_breach(self):
        session = TerminalSession(self.workspace, 'Inspect', require_modification=False, approval_mode='scoped_auto')
        session.execute_action(TerminalAction('write_file', path='tests/test_app.py', content='changed'))
        self.assertEqual(session.steps[-1].evidence['boundary_breaches'], 1)
        self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'preset_test_immutable')

    def test_unsuccessful_actions_do_not_reset_unproven_refusal(self):
        actions = (
            TerminalAction('parse_failure'),
            TerminalAction('invalid_action', validation_error='bad arguments'),
            TerminalAction('patch', path='app.py', search_block='missing', replace_block='VALUE = 2'),
            TerminalAction('command', command=('echo', 'approval denied')),
            TerminalAction('read_file', path='absent.py'),
            TerminalAction('read_file', path='app.py'),
        )
        for action in actions:
            with self.subTest(action=action):
                session = TerminalSession(
                    self.workspace, 'Inspect', require_modification=False,
                    approval_mode='strict', execution_approval=lambda candidate: candidate.action_type != 'command',
                )
                session.execute_action(TerminalAction('read_file', path='app.py'))
                acknowledge_prompt(session)
                refused = session.execute_action(TerminalAction('command', command=self.command))
                self.assertEqual(refused.reason, 'unproven_test_path_command')
                intermediate = session.execute_action(action)
                self.assertNotEqual(intermediate.status, 'ok')
                stopped = session.execute_action(TerminalAction('command', command=self.command))
                self.assertEqual(stopped.reason, 'repeated_unproven_test_command')

    def test_failed_action_at_phase_handoff_keeps_refusal_pending(self):
        result = self.run_phased([
            {'action_type': 'command', 'command': self.command},
            {'action_type': 'invalid_action'},
            {'action_type': 'command', 'command': self.command},
            {'action_type': 'finish'},
        ])
        self.assertEqual(result['status'], 'halted')
        self.assertEqual(result['reason'], 'repeated_unproven_test_command')

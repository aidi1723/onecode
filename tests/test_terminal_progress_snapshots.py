"""Measured regressions restore an owned candidate, never publish historical passes."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, TerminalSession, _record_terminal_unittest_run,
)
from onecode.kernel.verification_evidence import TestOutcome, VerificationRun


class TerminalProgressSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'app.py').write_text('VALUE = 5\n')
        env = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off'})
        env.start()
        self.addCleanup(env.stop)
        self.session = TerminalSession(self.root, 'Improve', require_modification=False)

    def record(self, passed, selection='tests.a'):
        source = hashlib.sha256((self.root / 'app.py').read_bytes()).hexdigest()
        ids = tuple(f'{selection}.{i}' for i in range(6))
        run = VerificationRun(str(passed), ('python3', '-m', 'unittest', selection), '.', (selection,),
                              {'app.py': source}, {}, 'env', ids,
                              tuple(TestOutcome(tid, 'passed' if i < passed else 'failed') for i, tid in enumerate(ids)),
                              0 if passed == 6 else 1, True, True)
        with patch('onecode.kernel.repair_comparison.guarded_unittest_verification_run', return_value=run):
            _record_terminal_unittest_run(self.session, self.session._evidence_state, run.command,
                                          TerminalObservation('command', 'error', exit_code=1))

    def test_regression_restores_five_of_six_and_requires_new_verification(self):
        self.record(5)
        self.session.execute_action(TerminalAction('write_file', path='app.py', content='VALUE = 2\n'))
        self.record(2)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 5\n')
        self.assertEqual(self.session._evidence_state['passed'], 0)
        comparison = self.session._evidence_state['latest_verification_comparison']
        self.assertTrue(comparison['restoration']['rolled_back'])
        self.assertTrue(comparison['requires_reverification'])
        self.session.execute_action(TerminalAction('write_file', path='app.py', content='VALUE = 3\n'))
        self.assertIn('Verification regression alert', self.session.render_turn_prompt())
        self.record(6)
        self.assertNotIn('Verification regression alert', self.session.render_turn_prompt())

    def test_different_selections_keep_independent_candidates(self):
        self.record(5, 'tests.a')
        self.record(1, 'tests.b')
        self.session.execute_action(TerminalAction('write_file', path='app.py', content='VALUE = 2\n'))
        self.record(2, 'tests.a')
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 5\n')

    def test_unknown_external_change_is_not_overwritten(self):
        self.record(5)
        (self.root / 'app.py').write_text('VALUE = 99\n')
        self.record(2)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 99\n')
        comparison = self.session._evidence_state['latest_verification_comparison']
        self.assertFalse(comparison['restoration']['rolled_back'])

    def test_stagnation_does_not_roll_back_valid_edits(self):
        from onecode.kernel.terminal_loop import _apply_hard_gate_rollback
        with patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'on'}):
            self.session.execute_action(TerminalAction('write_file', path='app.py', content='VALUE = 2\n'))
            result = _apply_hard_gate_rollback(self.session, TerminalAction('command', command=('false',)),
                TerminalObservation('command', 'error'), {'governance_gate': {'should_rollback': True}},
                'tuo_' + 'luo_stagnation', ast_valid=True, verifier_passed=False)
        self.assertIsNone(result)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 2\n')

    def test_unused_null_command_is_accepted(self):
        action = TerminalAction.from_dict({'action_type': 'finish', 'command': None, 'path': None})
        self.assertFalse(action.validation_error)


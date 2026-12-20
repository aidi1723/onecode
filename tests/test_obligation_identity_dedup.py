"""Regression tests for identical repeated verification runs with diagnostic jitter."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    TerminalStep,
)
from onecode.kernel.terminal_prompt_snapshot import (
    _obligation_blocks,
    capture_prompt_snapshot,
    render_prompt_snapshot,
)
from onecode.kernel.terminal_view_plan import ContextBlock, ViewPlan
from tests.test_batch1_failure_identity import run_record


def _failed_run_step(turn_index: int, elapsed: str, extra_tail: str = '') -> TerminalStep:
    cmd = ['python3', '-m', 'unittest', 'discover', '-s', 'tests']
    run = run_record(
        tuple(cmd),
        passed=False,
        ids=('test_ledger.T.test_fail',),
        source_hashes={'ledger.py': 'src_hash_1'},
        test_hashes={'tests/test_ledger.py': 'test_hash_1'},
        environment_id='env_1',
        run_id='34f626488d5f3861feecd334',
    )
    stderr = (
        'FAIL: test_fail (test_ledger.T.test_fail)\n'
        'AssertionError: 1 != 2\n'
        + extra_tail
        + f'Ran 7 tests in {elapsed}\n\nFAILED (failures=1)\n'
    )
    return TerminalStep(
        turn_index,
        TerminalAction('command', command=tuple(cmd)),
        TerminalObservation(
            'command',
            'error',
            exit_code=1,
            stderr=stderr,
            environment_id='env_1',
            executed_command=tuple(cmd),
        ),
        evidence={'verification_run': run.to_dict(), 'local_verification_passed': False},
    )


class ObligationIdentityDedupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'tests').mkdir()
        (self.root / 'tests' / 'test_ledger.py').write_text('assert True\n', encoding='utf-8')
        (self.root / 'ledger.py').write_text('X = 1\n', encoding='utf-8')
        env = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0'})
        env.start()
        self.addCleanup(env.stop)

    def test_repeated_unchanged_failure_with_timing_jitter_does_not_crash_view_plan(self):
        session = TerminalSession(self.root, 'Fix ledger', max_turns=15, auto_approved_for_eval=True)
        session.steps.append(_failed_run_step(1, '0.004s'))
        session.steps.append(_failed_run_step(5, '0.002s'))

        blocks, refs = _obligation_blocks(session)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(refs[1], blocks[0].key)
        self.assertEqual(refs[5], blocks[0].key)
        self.assertIn('<time>', blocks[0].text)
        self.assertNotIn('0.004s', blocks[0].text)
        self.assertNotIn('0.002s', blocks[0].text)

        snap = capture_prompt_snapshot(session, include_fault_hints=False)
        view = render_prompt_snapshot(snap, 15500, True, 'full')
        prompt = view.serialize()
        self.assertEqual(prompt.count(blocks[0].key[:23]), 2)
        self.assertIn('Turn 1: Action=command Status=error', prompt)
        self.assertIn('Turn 5: Action=command Status=error', prompt)

    def test_obligation_blocks_dedup_keeps_latest_while_view_plan_remains_strict(self):
        session = TerminalSession(self.root, 'Fix ledger', max_turns=15, auto_approved_for_eval=True)
        session.steps.append(_failed_run_step(1, '0.004s', extra_tail='note-alpha\n'))
        session.steps.append(_failed_run_step(5, '0.009s', extra_tail='note-beta\n'))

        blocks, refs = _obligation_blocks(session)
        self.assertEqual(len(blocks), 1)
        self.assertIn('note-beta', blocks[0].text)
        self.assertNotIn('note-alpha', blocks[0].text)
        self.assertEqual(refs[1], refs[5])

        # ViewPlan itself continues to enforce strict anti-conflict invariants.
        with self.assertRaisesRegex(ValueError, 'conflicting context identity'):
            ViewPlan(
                'r',
                'p',
                (
                    ContextBlock('obligation:abc', 0, 'first'),
                    ContextBlock('obligation:abc', 0, 'second'),
                ),
            )

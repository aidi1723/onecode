"""Progress and certification from real guarded unittest runs on a small local suite."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from benchmarks.holdout.run_holdout import extract_task_run_metrics
from onecode.kernel import verifier
from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, TerminalSession, _update_session_evidence_state,
)
from onecode.kernel.terminal_governance_hook import maybe_extend_turn_budget


class GuardedUnittestProgressTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        (self.workspace / 'tests').mkdir()
        self.module = self.workspace / 'tests/test_local.py'
        self.command = [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']

    def suite(self, methods):
        self.module.write_text('import unittest\nclass Local(unittest.TestCase):\n' + methods)

    def run_guard(self, *flags):
        return subprocess.run(verifier.guarded_unittest_command([*self.command, *flags]), cwd=self.workspace,
                              capture_output=True, text=True, timeout=15)

    def test_partial_method_counts_visible_in_session_without_target_certification(self):
        self.suite('    def test_a(self): pass\n    def test_b(self): pass\n'
                   '    def test_c(self): self.fail("one failure")\n'
                   '    def test_d(self): raise ValueError("one error")\n'
                   '    def test_e(self): self.skipTest("unavailable")\n')
        spec = verifier.VerifierSpec('local', self.command, '.', 15000)
        with patch.dict(os.environ, {'ONECODE_RUN_COMMAND_SANDBOX': 'host', 'ONECODE_GOVERNANCE_MODE': 'off'}):
            session = TerminalSession(self.workspace, 'Validate the local implementation.', max_turns=8,
                                      verifier_spec=spec, auto_approved_for_eval=True, hard_gate_rollback=False)
            obs = session.execute_action(TerminalAction('command', command=tuple(self.command)))
        self.assertEqual(obs.exit_code, 1)
        self.assertFalse(session.target_verification_passed())
        evidence = session.steps[-1].evidence
        self.assertEqual((evidence['passed_assertions'], evidence['total_assertions']), (2, 5))

    def test_accounted_expected_outcomes_and_skips_are_not_passes(self):
        for method, progress, rc in [
            ('    def test_b(self): self.skipTest("later")', (1, 2), 0),
            ('    @unittest.expectedFailure\n    def test_b(self): self.fail("expected")', (1, 2), 0),
            ('    @unittest.expectedFailure\n    def test_b(self): pass', (1, 2), 1),
            ('    def test_b(self): self.fail("mismatch")', (1, 2), 1),
            ('    def test_b(self): raise ValueError("error")', (1, 2), 1),
        ]:
            with self.subTest(method=method):
                self.suite('    def test_a(self): pass\n' + method + '\n')
                result = self.run_guard()
                self.assertEqual(result.returncode, rc)
                self.assertFalse(verifier.unittest_completion_matches(result.stdout, result.stderr, rc))
                self.assertEqual(verifier.guarded_unittest_progress(result.stdout, result.stderr, rc), progress)

    def test_complete_run_separates_zero_passes_from_unknown(self):
        self.suite('    def test_a(self): self.fail("first")\n    def test_b(self): self.fail("second")\n')
        self.assert_progress(self.run_guard(), (0, 2))
        self.assert_progress(self.run_guard('-f'), None)
        self.module.write_text('raise ImportError("discovery incomplete")\n')
        self.assert_progress(self.run_guard(), None)

    def test_unattributed_subtest_and_fixture_errors_leave_progress_unknown(self):
        for body in [
            '    def test_a(self):\n        with self.subTest(case=1): self.fail()\n',
            '    @classmethod\n    def setUpClass(cls): raise RuntimeError("setup failed")\n',
        ]:
            with self.subTest(body=body):
                self.suite(body + '    def test_b(self): pass\n')
                self.assert_progress(self.run_guard(), None)

    def test_inconsistent_or_missing_partial_receipts_are_unknown(self):
        self.suite('    def test_a(self): pass\n    def test_b(self): self.fail("mismatch")\n')
        result = self.run_guard()
        prefix = 'ONECODE_UNITTEST_COMPLETE='
        lines = result.stderr.splitlines()
        marker = next(line for line in lines if line.startswith(prefix))
        base = '\n'.join(line for line in lines if line != marker) + '\n'
        receipt = json.loads(marker[len(prefix):])
        def replace(**changes):
            return base + prefix + json.dumps({**receipt, **changes}, sort_keys=True, separators=(',', ':'))
        legacy = {k: v for k, v in receipt.items() if k not in {'expected_succeeded_ids', 'outcomes_accounted', 'outcomes'}}
        legacy['version'] = 1
        for text in [base, base + marker + '\n' + marker, replace(integrity=False),
                     base + prefix + json.dumps(legacy, sort_keys=True, separators=(',', ':')),
                     replace(started_ids='0' * 64), replace(succeeded_ids='a' * 64),
                     replace(nonpass=0), replace(stopped=1), base.replace('failures=1', 'unknown=1') + marker,
                     base.replace('failures=1', 'errors=1') + marker]:
            with self.subTest(summary=text[-80:]):
                self.assertIsNone(verifier.guarded_unittest_progress(result.stdout, text, result.returncode))

    def test_partial_progress_requires_the_corresponding_guarded_execution(self):
        self.suite('    def test_a(self): pass\n    def test_b(self): self.fail("mismatch")\n')
        result = self.run_guard()
        argv = tuple(self.command)
        observed = TerminalObservation(action_type='command', status='error', stdout=result.stdout,
                                       stderr=result.stderr, exit_code=1, logical_command=argv,
                                       executed_command=tuple(result.args))
        session = TerminalSession(self.workspace, 'Validate local tests.', max_turns=4)
        action = TerminalAction('command', command=argv)
        for observation in [replace(observed, executed_command=()), replace(observed, executed_command=argv),
                            replace(observed, logical_command=(*argv, '-k', 'one'))]:
            with self.subTest(executed=len(observation.executed_command)):
                evidence = _update_session_evidence_state(session, action, observation)
                self.assertEqual((evidence['passed_assertions'], evidence['total_assertions']), (0, 0))

    def test_explicit_python_isolation_flag_keeps_the_same_verified_target(self):
        self.command.insert(1, '-I')
        action = TerminalAction('command', command=tuple(self.command))
        for body, counts, certified in [('self.fail("mismatch")', (1, 2), False), ('pass', (2, 2), True)]:
            with self.subTest(body=body):
                self.suite(f'    def test_a(self): pass\n    def test_b(self): {body}\n')
                result = self.run_guard()
                observed = TerminalObservation(action_type='command', status='ok' if certified else 'error',
                                               stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode,
                                               logical_command=action.command, executed_command=tuple(result.args))
                session = TerminalSession(self.workspace, 'Validate local tests.', max_turns=4)
                evidence = _update_session_evidence_state(session, action, observed)
                self.assertEqual((evidence['passed_assertions'], evidence['total_assertions']), counts)
                self.assertEqual(verifier.unittest_completion_matches(result.stdout, result.stderr, result.returncode), certified)

    def test_four_of_five_partial_pass_feeds_budget_without_certifying_delivery(self):
        (self.workspace / 'app.py').write_text('X = 0\n', encoding='utf-8')
        self.suite(
            '    def test_1(self): pass\n'
            '    def test_2(self): pass\n'
            '    def test_3(self): pass\n'
            '    def test_4(self): pass\n'
            '    def test_5(self): self.fail("remaining edge case")\n'
        )
        spec = verifier.VerifierSpec('local', self.command, '.', 15000)
        with patch.dict(os.environ, {
            'ONECODE_RUN_COMMAND_SANDBOX': 'host',
            'ONECODE_GOVERNANCE_MODE': 'evidence',
            'ONECODE_ADAPTIVE_TURN_BUDGET': '1',
        }):
            session = TerminalSession(
                self.workspace, 'Fix 4 of 5 tests.', max_turns=22,
                verifier_spec=spec, auto_approved_for_eval=True, hard_gate_rollback=False,
            )
            session.execute_action(TerminalAction('read_file', path='app.py'))
            session.execute_action(TerminalAction('patch', path='app.py', search_block='X = 0', replace_block='X = 1'))
            obs = session.execute_action(TerminalAction('command', command=tuple(self.command)))
        self.assertEqual(obs.exit_code, 1)
        self.assertFalse(session.target_verification_passed())
        self.assertEqual(session._evidence_state['passed'], 4)
        self.assertEqual(session._evidence_state['total'], 5)
        self.assertEqual(session._evidence_state['max_passed'], 4)
        evidence = session.steps[-1].evidence
        self.assertEqual((evidence['passed_assertions'], evidence['total_assertions']), (4, 5))

        metrics = extract_task_run_metrics(
            'pipegraph_like', 1,
            {'status': 'halted', 'reason': 'turn_limit_exhausted', 'verifier_passed': False, 'steps': []},
            {'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150},
            passed=False, test_files_untampered=True, elapsed_seconds=1.0, unittest_returncode=1,
        )
        self.assertFalse(metrics['deliverable'])

        # One partial run alone is not comparable progress and cannot expand the budget.
        session.steps.extend([session.steps[-1]] * (21 - len(session.steps)))
        session.consecutive_stalls = 0
        session.consecutive_read_stalls = 0
        session._evidence_state['workload_envelope'] = {'complexity_tier': 6}
        with patch.dict(os.environ, {'ONECODE_ADAPTIVE_TURN_BUDGET': '1'}):
            ext = maybe_extend_turn_budget(session)
        self.assertIsNone(ext)
        self.assertEqual(session.max_turns, 22)

    def assert_progress(self, result, expected):
        self.assertFalse(verifier.unittest_completion_matches(result.stdout, result.stderr, result.returncode))
        self.assertEqual(verifier.guarded_unittest_progress(result.stdout, result.stderr, result.returncode), expected)

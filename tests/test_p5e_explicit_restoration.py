"""Declared-verifier restoration events stay bound to the finish that measured them."""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import subprocess
import sys
import unittest
from unittest.mock import patch

from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_progress import restore_candidate, selection_key
from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
from onecode.kernel.verification_evidence import VerificationRun
from onecode.kernel.verifier import VerifierSpec
from tests import test_explicit_candidate_atomicity as fixture
from tests.test_p5e_restoration_guidance import COMMAND, TEST_SOURCE


MATCHED = 'Current inputs match the restored candidate'


class ExplicitRestorationGuidanceTests(unittest.TestCase):
    """Use the two real verifier fixture and its host adapter, without duplicating setup."""

    def setUp(self):
        fixture.ExplicitCandidateAtomicityTests.setUp(self)

    def write(self, value):
        fixture.ExplicitCandidateAtomicityTests.write(self, value)

    @contextmanager
    def _real_host_verifiers(self):
        root = self.root

        def local(config, command, **kwargs):
            cwd = root / config.workdir.removeprefix('/workspace').lstrip('/')
            return subprocess.run([sys.executable, *command[1:]], cwd=cwd,
                                  capture_output=True, text=True, timeout=10)

        with patch('onecode.kernel.verifier.with_runnable_image', side_effect=lambda config: config), \
                patch('onecode.kernel.verifier.image_platform_mismatch', return_value=False), \
                patch('onecode.kernel.verifier.run_in_sandbox', side_effect=local):
            yield

    def _regressed_finish(self):
        with self._real_host_verifiers():
            first = self.session.execute_action(TerminalAction('finish'))
            self.assertEqual(first.status, 'error', first)
            self.write(1)
            second = self.session.execute_action(TerminalAction('finish'))
        self.assertEqual(second.status, 'error', second)
        self.assertEqual(second.reason, 'target_verification_required')
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 0\n')
        return self.session.steps[-1]

    def _view(self):
        return render_prompt_snapshot(capture_prompt_snapshot(self.session, include_fault_hints=False),
                                      15500, True, 'full')

    def test_finish_step_carries_each_rejected_verifier_restoration_and_status(self):
        restored = self._regressed_finish()
        self.assertEqual(restored.action.action_type, 'finish')
        event = restored.evidence.get('candidate_restorations')
        with self.subTest(boundary='immutable_event'):
            self.assertIsInstance(event, dict, 'finish must retain the actual group restoration event')
            best = self.session._evidence_state['best_explicit_candidate']
            self.assertEqual(set(event), {selection_key(run) for run in best.runs.values()})
            for key, record in event.items():
                run = VerificationRun.from_dict(record['verification_run'])
                self.assertEqual(key, selection_key(run))
                self.assertNotEqual(run.source_hashes, best.runs[record['verifier_id']].source_hashes)
                self.assertEqual(run.source_hashes['app.py'], hashlib.sha256(b'VALUE = 1\n').hexdigest())
                self.assertEqual(len(run.passed_ids), 2 if record['verifier_id'] == 'A' else 1)
                self.assertTrue(record['restoration']['rolled_back'])
                self.assertTrue(record['restoration']['requires_reverification'])
            self.assertEqual(set(self.session._evidence_state['regression_alerts']),
                             {selection_key(best.runs['B'])})
            self.assertFalse(self.session._evidence_state['latest_verification_run'])
        view = self._view()
        for key in ('status', 'regressions'):
            with self.subTest(block=key):
                text = next((block.text for block in view.blocks if block.key == key), '')
                self.assertIn(MATCHED, text)
                self.assertIn('not yet reverified', text)
                self.assertNotIn('fix lost/unrerun', text)
        self.assertFalse(self.session.target_verification_passed())

    def test_read_and_patch_do_not_copy_or_rebind_one_finish_restoration_event(self):
        restored = self._regressed_finish()
        original_event = deepcopy(restored.evidence.get('candidate_restorations'))
        self.assertIsInstance(original_event, dict, 'finish must retain the actual group restoration event')
        read = self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=1))
        self.assertEqual(read.status, 'ok', read.stderr)
        self.assertNotIn('candidate_restorations', self.session.steps[-1].evidence)
        self.assertEqual(restored.evidence.get('candidate_restorations'), original_event)
        self.assertIn(MATCHED, self._view().serialize())
        patched = self.session.execute_action(TerminalAction('patch', path='app.py',
            search_block='VALUE = 0', replace_block='VALUE = 1'))
        self.assertEqual(patched.status, 'ok', patched.stderr)
        self.assertNotIn('candidate_restorations', self.session.steps[-1].evidence)
        self.assertEqual(restored.evidence.get('candidate_restorations'), original_event)
        read = self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=1))
        self.assertEqual(read.status, 'ok', read.stderr)
        self.assertNotIn('candidate_restorations', self.session.steps[-1].evidence)
        view = self._view()
        self.assertNotIn(MATCHED, view.serialize())
        self.assertIn('Inputs changed after restoration', view.serialize())
        self.assertEqual(sum('candidate_restorations' in step.evidence for step in self.session.steps), 1)

    def test_real_finish_reverify_clears_alert_without_promoting_mixed_candidates(self):
        with patch('onecode.kernel.terminal_progress.restore_candidate', wraps=restore_candidate) as restore:
            restored = self._regressed_finish()
        self.assertEqual(restore.call_count, 1)
        first_event = deepcopy(restored.evidence.get('candidate_restorations'))
        self.assertIsInstance(first_event, dict, 'finish must retain the actual group restoration event')
        self.assertTrue(all(candidate.contents['app.py'] == b'VALUE = 0\n'
            for candidate in self.session._evidence_state['best_candidates'].values()))
        self.assertTrue(self.session._evidence_state['regression_alerts'])
        generation = self.session._explicit_verifiers.execution_generation
        with self._real_host_verifiers(), \
                patch('onecode.kernel.terminal_progress.restore_candidate', wraps=restore_candidate) as restore:
            repeated = self.session.execute_action(TerminalAction('finish'))
        self.assertEqual(repeated.status, 'error', repeated)
        self.assertEqual(self.session._explicit_verifiers.execution_generation, generation + 1)
        self.assertEqual(restore.call_count, 0)
        self.assertFalse(self.session._evidence_state['regression_alerts'])
        self.assertNotIn('candidate_restorations', self.session.steps[-1].evidence)
        self.assertEqual(restored.evidence['candidate_restorations'], first_event)
        self.assertFalse(self.session.target_verification_passed())
        self.write(2)
        with self._real_host_verifiers():
            successful = self.session.execute_action(TerminalAction('finish'))
        self.assertEqual(successful.status, 'ok', successful)
        self.assertTrue(self.session.target_verification_passed())
        self.assertEqual((self.session._evidence_state['passed'], self.session._evidence_state['total']), (4, 4))
        self.assertTrue(all(candidate.contents['app.py'] == b'VALUE = 2\n'
            for candidate in self.session._evidence_state['best_candidates'].values()))

    def test_new_distinct_declared_failure_keeps_current_repair_priority(self):
        (self.root / 'tests').mkdir()
        (self.root / 'tests/test_thresholds.py').write_text(TEST_SOURCE)
        (self.root / 'app.py').write_text('VALUE = 5\n')
        command_selection = (*COMMAND, '-p', 'test_thresholds.py')
        self.session = TerminalSession(self.root, 'Make all thresholds pass',
            require_modification=False, verifier_specs=(VerifierSpec('thresholds', list(COMMAND), '.', 10000),),
            sandbox_config=SandboxConfig(self.root))
        baseline = self.session.execute_action(TerminalAction('command', command=command_selection))
        self.assertEqual(baseline.exit_code, 1, baseline.stderr)
        self.write(2)
        regression = self.session.execute_action(TerminalAction('command', command=command_selection))
        self.assertEqual(regression.exit_code, 1, regression.stderr)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 5\n')
        alerts = deepcopy(self.session._evidence_state['regression_alerts'])
        with self._real_host_verifiers():
            declared = self.session.execute_action(TerminalAction('finish'))
        self.assertEqual(declared.status, 'error', declared)
        rows = self.session.steps[-1].evidence['declared_verification_runs']
        self.assertEqual(len(rows), 1)
        current_run = VerificationRun.from_dict(rows[0]['verification_run'])
        self.assertTrue(rows[0]['revision_current'])
        self.assertEqual((len(current_run.passed_ids), len(current_run.collected_ids)), (5, 6))
        self.assertNotIn(selection_key(current_run), alerts)
        self.assertEqual(self.session._evidence_state['regression_alerts'], alerts)
        view = self._view()
        status = next((block.text for block in view.blocks if block.key == 'status'), '')
        self.assertNotIn('not yet reverified', status)
        self.assertIn('patch', status.lower())
        self.assertIn('current', status.lower())
        self.assertIn('fail', status.lower())
        self.assertIn('test_thresholds.Thresholds.test_6', view.serialize())
        self.assertTrue(any(block.key == 'regressions' for block in view.blocks))
        self.assertFalse(self.session.target_verification_passed())

    def test_failure_becoming_error_retains_restoration_and_new_error_identity(self):
        (self.root / 'A/tests/test_app.py').write_text(
            'import unittest\nfrom pathlib import Path\nclass App(unittest.TestCase):\n'
            '    def test_always(self): self.assertTrue(True)\n'
            '    def test_value(self):\n'
            '        value = int(Path("../app.py").read_text().split("=")[1])\n'
            '        if value == 1: raise RuntimeError("new controlled error")\n'
            '        self.fail("existing assertion failure")\n')
        (self.root / 'B/tests/test_app.py').write_text(
            'import unittest\nclass App(unittest.TestCase):\n'
            '    def test_always(self): self.assertTrue(True)\n'
            '    def test_value(self): self.assertTrue(True)\n')
        # Establish the immutable test contract after constructing the fixture.
        self.session = TerminalSession(self.root, 'Repair failure without introducing errors',
            require_modification=False, verifier_specs=self.specs, sandbox_config=SandboxConfig(self.root))
        with self._real_host_verifiers():
            baseline = self.session.execute_action(TerminalAction('finish'))
            self.assertEqual(baseline.status, 'error', baseline)
            self.write(1)
            regressed = self.session.execute_action(TerminalAction('finish'))
        self.assertEqual(regressed.status, 'error', regressed)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 0\n')
        alerts = deepcopy(self.session._evidence_state['regression_alerts'])
        self.assertEqual(len(alerts), 1)
        key, comparison = next(iter(alerts.items()))
        self.assertEqual(comparison['lost_passed'], [])
        self.assertEqual(comparison['unknown_previous_passes'], [])
        self.assertEqual(comparison['new_errors'], ['test_app.App.test_value'])
        self.assertTrue(comparison['restoration']['rolled_back'])
        event = self.session.steps[-1].evidence['candidate_restorations'][key]
        rejected = VerificationRun.from_dict(event['verification_run'])
        self.assertEqual({row.test_id: row.status for row in rejected.outcomes}['test_app.App.test_value'], 'error')
        view = self._view()
        for block_key in ('status', 'regressions'):
            with self.subTest(block=block_key):
                text = next((block.text for block in view.blocks if block.key == block_key), '')
                self.assertIn(MATCHED, text)
                self.assertIn('not yet reverified', text)
                if block_key == 'regressions':
                    self.assertIn('test_app.App.test_value', text)
                    self.assertIn('error', text.lower())
        self.assertEqual(self.session._evidence_state['regression_alerts'], alerts)
        self.assertFalse(self.session.target_verification_passed())

    def test_command_failure_before_restore_is_historical_but_later_failure_is_current(self):
        failed_command = (sys.executable, '-c', 'from app import VALUE; assert VALUE==0')
        with self._real_host_verifiers():
            baseline = self.session.execute_action(TerminalAction('finish'))
            self.assertEqual(baseline.status, 'error', baseline)
            self.write(1)
            failed = self.session.execute_action(TerminalAction('command', command=failed_command))
            self.assertEqual(failed.exit_code, 1, failed.stderr)
            restored = self.session.execute_action(TerminalAction('finish'))
        self.assertEqual(restored.status, 'error', restored)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 0\n')
        self.assertTrue(self.session.steps[-1].evidence['candidate_restorations'])
        alerts = deepcopy(self.session._evidence_state['regression_alerts'])
        view = self._view()
        for key in ('status', 'regressions'):
            with self.subTest(boundary='before_restoration', block=key):
                text = next((block.text for block in view.blocks if block.key == key), '')
                self.assertIn(MATCHED, text)
                self.assertIn('not yet reverified', text)
        # Force the same command to fail after the restoration on a new current
        # revision; the historical restoration must not hide this diagnosis.
        self.write(1)
        failed = self.session.execute_action(TerminalAction('command', command=failed_command))
        self.assertEqual(failed.exit_code, 1, failed.stderr)
        view = self._view()
        status = next((block.text for block in view.blocks if block.key == 'status'), '')
        self.assertNotIn('not yet reverified', status)
        self.assertIn('patch', status.lower())
        self.assertTrue(any(block.key.startswith('obligation:') for block in view.blocks))
        self.assertEqual(self.session._evidence_state['regression_alerts'], alerts)
        self.assertFalse(self.session.target_verification_passed())


if __name__ == '__main__':
    unittest.main()

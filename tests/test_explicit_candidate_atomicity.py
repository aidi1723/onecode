"""A declared verifier group advances or restores one coherent workspace."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_progress import record_explicit_candidates, restore_candidate
from onecode.kernel.verification_evidence import TestOutcome, VerificationRun, snapshot_verification_files
from onecode.kernel.verifier import VerifierSpec


class ExplicitCandidateAtomicityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'app.py').write_text('VALUE = 0\n')
        env = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off',
                                     'ONECODE_RUN_COMMAND_SANDBOX': 'host'})
        env.start()
        self.addCleanup(env.stop)
        self.specs = tuple(VerifierSpec(name, [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'],
                                       name, 10000) for name in ('A', 'B'))
        for spec, accepted in zip(self.specs, (1, 0)):
            folder = self.root / spec.cwd / 'tests'
            folder.mkdir(parents=True)
            (folder / 'test_app.py').write_text(
                'import unittest\nfrom pathlib import Path\nclass App(unittest.TestCase):\n'
                '    def test_always(self): self.assertTrue(True)\n'
                '    def test_value(self): self.assertIn('
                f'int(Path("../app.py").read_text().split("=")[1]), ({accepted}, 2))\n')
        self.session = TerminalSession(self.root, 'Set VALUE to 2', require_modification=False,
            verifier_specs=self.specs, sandbox_config=SandboxConfig(self.root))

    def write(self, value):
        observation = self.session.execute_action(TerminalAction('write_file', path='app.py',
                                                                content=f'VALUE = {value}\n'))
        self.assertEqual(observation.status, 'ok', observation)

    def rows(self, passed=(1, 2)):
        sources, tests = snapshot_verification_files(self.root)
        rows = []
        for spec, count in zip(self.specs, passed):
            ids = (spec.id + '.always', spec.id + '.value')
            run = VerificationRun(spec.id, tuple(spec.command), spec.cwd, tuple(spec.command[3:]),
                sources, tests, 'environment-' + spec.id, ids,
                tuple(TestOutcome(identity, 'passed' if index < count else 'failed')
                      for index, identity in enumerate(ids)), 0 if count == 2 else 1, True, True)
            rows.append({'id': spec.id, 'required': True, 'status': 'passed' if count == 2 else 'failed',
                         'verification_run': run.to_dict()})
        return rows

    def candidates(self):
        return {key: (value.contents['app.py'], value.run.passed_ids)
                for key, value in self.session._evidence_state.get('best_candidates', {}).items()}

    def test_real_compatible_verifiers_restore_once_and_reverification_is_stable(self):
        def local(config, command, **kwargs):
            cwd = self.root / config.workdir.removeprefix('/workspace').lstrip('/')
            return subprocess.run([sys.executable, *command[1:]], cwd=cwd,
                                  capture_output=True, text=True, timeout=10)

        with patch('onecode.kernel.verifier.with_runnable_image', side_effect=lambda config: config), \
             patch('onecode.kernel.verifier.image_platform_mismatch', return_value=False), \
             patch('onecode.kernel.verifier.run_in_sandbox', side_effect=local), \
             patch('onecode.kernel.terminal_progress.restore_candidate', wraps=restore_candidate) as restore:
            self.assertEqual(self.session.execute_action(TerminalAction('finish')).status, 'error')
            self.write(1)
            self.assertEqual(self.session.execute_action(TerminalAction('finish')).status, 'error')
            self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 0\n')
            self.assertTrue(all(content == b'VALUE = 0\n' for content, _ in self.candidates().values()))
            self.assertEqual(self.session._evidence_state['passed'], 0)
            for _ in range(3):
                self.assertEqual(self.session.execute_action(TerminalAction('finish')).status, 'error')
                self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 0\n')
            self.assertEqual(restore.call_count, 1)
            self.write(2)
            self.assertEqual(self.session.execute_action(TerminalAction('finish')).status, 'ok')
            self.assertTrue(self.session.target_verification_passed())
            self.assertEqual((self.session._evidence_state['passed'], self.session._evidence_state['total']), (4, 4))
            self.assertTrue(all(content == b'VALUE = 2\n' for content, _ in self.candidates().values()))

    def test_incomplete_or_incomparable_batch_never_partially_promotes(self):
        for fault in ('missing', 'duplicate', 'malformed', 'incomplete', 'environment', 'collection',
                      'mixed_revision', 'unstructured'):
            with self.subTest(fault=fault):
                (self.root / 'app.py').write_text('VALUE = 0\n')
                self.session = TerminalSession(self.root, 'Set VALUE to 2', require_modification=False,
                    verifier_specs=self.specs, sandbox_config=SandboxConfig(self.root))
                self.assertFalse(record_explicit_candidates(self.session, self.rows()))
                before = self.candidates()
                self.write(1)
                rows = self.rows((2, 2))
                if fault == 'missing':
                    rows.pop()
                elif fault == 'duplicate':
                    rows[1] = rows[0]
                elif fault == 'malformed':
                    rows[1]['verification_run'] = {'schema_version': -1}
                elif fault == 'unstructured':
                    rows[1].pop('verification_run')
                else:
                    run = VerificationRun.from_dict(rows[1]['verification_run'])
                    changes = {
                        'incomplete': {'completed': False},
                        'environment': {'environment_id': 'different-environment'},
                        'collection': {'collected_ids': (run.collected_ids[0],), 'outcomes': (run.outcomes[0],)},
                        'mixed_revision': {'source_hashes': {**run.source_hashes, 'app.py': 'stale'}},
                    }[fault]
                    rows[1]['verification_run'] = replace(run, **changes).to_dict()
                record_explicit_candidates(self.session, rows)
                self.assertEqual(self.candidates(), before)
                self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 1\n')
                self.assertTrue(self.session._evidence_state.get('regression_alerts'))

    def test_unknown_prior_coverage_blocks_finish_even_if_gate_passes(self):
        record_explicit_candidates(self.session, self.rows())
        self.write(2)
        gate = self.session._explicit_verifiers

        def incomplete_pass(**kwargs):
            gate.results = self.rows((2, 2))
            gate.results[1].pop('verification_run')
            return True

        with patch.object(gate, 'run', side_effect=incomplete_pass):
            observation = self.session.execute_action(TerminalAction('finish'))
        self.assertEqual(observation.reason, 'failing_verification_tests')
        self.assertFalse(self.session.is_finished)

    def test_result_order_does_not_change_joint_frontier(self):
        record_explicit_candidates(self.session, self.rows())
        self.write(1)
        with patch('onecode.kernel.terminal_progress.restore_candidate', wraps=restore_candidate) as restore:
            self.assertTrue(record_explicit_candidates(self.session, list(reversed(self.rows((2, 1))))))
        self.assertEqual(restore.call_count, 1)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 0\n')
        self.assertTrue(all(content == b'VALUE = 0\n' for content, _ in self.candidates().values()))

    def test_snapshot_failure_does_not_commit_any_candidate(self):
        record_explicit_candidates(self.session, self.rows())
        before = self.candidates()
        self.write(2)
        with patch('onecode.kernel.terminal_progress.capture_candidate', return_value=None):
            record_explicit_candidates(self.session, self.rows((2, 2)))
        self.assertEqual(self.candidates(), before)

    def test_external_change_cannot_be_overwritten_by_joint_restore(self):
        record_explicit_candidates(self.session, self.rows())
        (self.root / 'app.py').write_text('VALUE = 99\n')
        self.assertTrue(record_explicit_candidates(self.session, self.rows((2, 1))))
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 99\n')
        self.assertTrue(self.session._evidence_state['regression_alerts'])

    def test_failure_to_error_blocks_another_verifiers_improvement(self):
        record_explicit_candidates(self.session, self.rows((1, 1)))
        before = self.candidates()
        self.write(1)
        rows = self.rows((2, 1))
        run = VerificationRun.from_dict(rows[1]['verification_run'])
        rows[1]['verification_run'] = replace(run, outcomes=(run.outcomes[0],
            TestOutcome(run.outcomes[1].test_id, 'error'))).to_dict()
        self.assertTrue(record_explicit_candidates(self.session, rows))
        self.assertEqual(self.candidates(), before)
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE = 0\n')

    def test_full_session_rollback_forgets_joint_candidate(self):
        self.write(2)
        record_explicit_candidates(self.session, self.rows((2, 2)))
        self.assertIn('best_explicit_candidate', self.session._evidence_state)
        self.session.rollback()
        self.assertNotIn('best_explicit_candidate', self.session._evidence_state)


if __name__ == '__main__':
    unittest.main()

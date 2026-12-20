"""Candidate records keep selection identity and post-restoration revisions explicit."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.terminal_loop import TerminalSession
from onecode.kernel.terminal_progress import record_terminal_candidate
from onecode.kernel.verification_evidence import TestOutcome, VerificationRun, snapshot_verification_files
from onecode.kernel.verifier import VerifierSpec


class TerminalCandidateReconciliationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'app.py').write_text('VALUE = 1\n')
        self.session = TerminalSession(self.root, 'Repair')
        self.run = VerificationRun('run', ('python', '-m', 'unittest'), '.', (), {}, {}, 'env',
            ('test_one', 'test_two'), (TestOutcome('test_one', 'passed'), TestOutcome('test_two', 'failed')),
            1, True, True)

    def test_collection_shrink_cannot_escape_existing_selection_baseline(self):
        record_terminal_candidate(self.session, self.run)
        subset = replace(self.run, collected_ids=('test_two',), outcomes=(TestOutcome('test_two', 'passed'),), returncode=0)
        comparison = record_terminal_candidate(self.session, subset)
        self.assertFalse(comparison['comparable'])
        self.assertIn('test_one', comparison['unknown_previous_passes'])
        self.assertTrue(self.session._evidence_state['regression_alerts'])

    def test_explicit_candidates_require_a_declared_group(self):
        from onecode.kernel.terminal_progress import record_explicit_candidates
        self.session._evidence_state['passed'] = self.session._evidence_state['total'] = 0
        halted = record_explicit_candidates(self.session, [
            {'verification_run': self.run.to_dict()}, {'verification_run': self.run.to_dict()}])
        self.assertFalse(halted)
        self.assertFalse(self.session._evidence_state.get('best_candidates'))
        self.assertEqual(self.session._evidence_state['passed'], 0)

    def test_explicit_results_sum_current_counts_without_clearing_other_selection_alert(self):
        from onecode.kernel.terminal_progress import record_explicit_candidates
        spec = VerifierSpec('target', list(self.run.command), '.', 1000)
        self.session = TerminalSession(self.root, 'Repair', verifier_specs=(spec,))
        sources, tests = snapshot_verification_files(self.root)
        self.run = replace(self.run, source_hashes=sources, test_hashes=tests)
        self.session._evidence_state['regression_alerts'] = {'command-identity': {'lost_passed': ['other']}}
        self.assertFalse(record_explicit_candidates(self.session, [{'id': 'target', 'required': True,
            'status': 'failed', 'verification_run': self.run.to_dict()}]))
        self.assertEqual((self.session._evidence_state['passed'], self.session._evidence_state['total']), (1, 2))
        self.assertIn('command-identity', self.session._evidence_state['regression_alerts'])


if __name__ == '__main__':
    unittest.main()

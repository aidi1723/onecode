"""Prompt-only compaction retains verification identities and failure obligations."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import unittest

from onecode.kernel.terminal_history import compact_verification_history
from onecode.kernel.verification_evidence import TestOutcome, VerificationRun


class HistoryCompactionTests(unittest.TestCase):
    def run_evidence(self, *, revision='r1', environment='host', selection=('discover',), passed=False):
        return VerificationRun('run-' + revision, ('python', '-m', 'unittest', *selection), '/work', selection,
            {'impl.py': revision}, {'tests/test_impl.py': 'immutable'}, environment, ('test.a', 'test.b'),
            (TestOutcome('test.a', 'passed'), TestOutcome('test.b', 'passed' if passed else 'failed')),
            0 if passed else 1, True, True)

    def step(self, run, turn):
        return SimpleNamespace(turn_index=turn, action=SimpleNamespace(action_type='command', command=run.command),
            observation=SimpleNamespace(logical_command=run.command, exit_code=run.returncode,
                stdout='OLD TRACEBACK ' * 300),
            evidence={'verification_run': run.to_dict(), 'verification_run_current': True})

    def test_comparable_old_trace_keeps_failure_ids_and_pass_counts_with_raw_evidence(self):
        old = self.step(self.run_evidence(), 1)
        new = self.step(self.run_evidence(revision='r2', passed=True), 3)
        original = old.observation.stdout
        evidence = deepcopy(old.evidence)
        result = compact_verification_history([old, new])
        self.assertEqual(set(result), {0})
        for expected in ('test.b', 'failed=1', 'passed=1', 'run-r1', 'turn 1', 'run-r2', 'turn 3', 'historical'):
            self.assertIn(expected, result[0])
        self.assertNotIn('test.a', result[0])
        self.assertEqual(old.observation.stdout, original)
        self.assertEqual(old.evidence, evidence)
        self.assertIn('test.a', {row['test_id'] for row in evidence['verification_run']['outcomes']})

    def test_many_unchanged_passes_have_small_summary_and_full_audit_evidence(self):
        ids = tuple(f'tests.test_large.LargeSuite.test_case_{index:03}' for index in range(200))
        run = replace(self.run_evidence(passed=True), run_id='a' * 32, collected_ids=ids,
                      outcomes=tuple(TestOutcome(test_id, 'passed') for test_id in ids))
        old = self.step(run, 1)
        new = self.step(replace(run, run_id='b' * 32, source_hashes={'impl.py': 'r2'}), 3)
        original = deepcopy([old.evidence, new.evidence])
        summary = compact_verification_history([old, new])[0]
        self.assertLessEqual(len(summary), 200)
        self.assertIn('passed=200', summary)
        self.assertIn('failed=0', summary)
        self.assertRegex(summary, r'src=[0-9a-f]{12}\b')
        self.assertNotIn(ids[0], summary)
        self.assertEqual([old.evidence, new.evidence], original)

    def test_failure_and_lost_pass_ids_are_never_truncated_to_length_target(self):
        ids = tuple(f'tests.test_large.LargeSuite.test_case_{index:03}' for index in range(80))
        old_run = replace(self.run_evidence(), collected_ids=ids,
                          outcomes=tuple(TestOutcome(test_id, 'passed' if index < 40 else 'failed')
                                         for index, test_id in enumerate(ids)))
        current_run = replace(old_run, run_id='run-r2', source_hashes={'impl.py': 'r2'},
                              outcomes=tuple(TestOutcome(test_id, 'failed') for test_id in ids))
        summary = compact_verification_history([self.step(old_run, 1), self.step(current_run, 3)])[0]
        self.assertIn('passed=40', summary)
        self.assertIn('failed=40', summary)
        self.assertIn('lost_passed', summary)
        self.assertGreater(len(summary), 200)
        for test_id in ids:
            self.assertIn(test_id, summary)

    def test_unverified_or_missing_previous_passes_keep_the_old_trace(self):
        old_run = self.run_evidence(passed=True)
        for outcomes in ((TestOutcome('test.a', 'passed'),),
                         (TestOutcome('test.a', 'passed'), TestOutcome('test.b', 'unknown')),
                         (TestOutcome('test.a', 'passed'), TestOutcome('test.b', 'skipped'))):
            with self.subTest(outcomes=outcomes):
                old = self.step(old_run, 1)
                current = self.step(replace(old_run, run_id='run-r2', outcomes=outcomes), 3)
                original = old.observation.stdout
                self.assertEqual(compact_verification_history([old, current]), {})
                self.assertEqual(old.observation.stdout, original)

    def test_other_nonpassing_statuses_keep_counts_and_test_identities(self):
        outcomes = tuple(TestOutcome('test.' + status, status)
                         for status in ('passed', 'failed', 'error', 'unexpected_success', 'skipped', 'xfail'))
        run = replace(self.run_evidence(), collected_ids=tuple(row.test_id for row in outcomes), outcomes=outcomes)
        old = self.step(run, 1)
        current = self.step(replace(run, run_id='run-r2'), 3)
        summary = compact_verification_history([old, current])[0]
        for row in outcomes:
            self.assertIn(row.status + '=1', summary)
            if row.status != 'passed':
                self.assertIn(row.test_id, summary)

    def test_other_selection_environment_test_hash_or_incomplete_run_keeps_trace(self):
        old = self.step(self.run_evidence(), 1)
        for new in (self.run_evidence(selection=('test.smoke',)), self.run_evidence(environment='sandbox'),
                    replace(self.run_evidence(), test_hashes={'tests/test_impl.py': 'changed'}),
                    replace(self.run_evidence(), completed=False)):
            with self.subTest(new=new):
                self.assertEqual(compact_verification_history([old, self.step(new, 2)]), {})

    def test_restored_or_unbound_run_cannot_replace_current_history(self):
        old = self.step(self.run_evidence(), 1)
        restored = self.step(self.run_evidence(revision='r2'), 2)
        restored.evidence['verification_run_current'] = False
        self.assertEqual(compact_verification_history([old, restored]), {})
        restored.evidence.clear()
        self.assertEqual(compact_verification_history([old, restored]), {})

    def test_regression_summary_preserves_lost_pass_ids(self):
        old = self.step(self.run_evidence(passed=True), 1)
        current = self.step(self.run_evidence(revision='r2'), 3)
        summary = compact_verification_history([old, current])[0]
        self.assertIn('lost_passed', summary)
        self.assertIn('test.b', summary)

    def test_history_renderer_keeps_latest_body_and_can_disable_compaction(self):
        from onecode.kernel.terminal_loop import _append_execution_history
        steps = [self.step(self.run_evidence(), 1), self.step(self.run_evidence(revision='r2'), 3)]
        for step in steps:
            step.observation.status = 'ok'
            step.observation.reason = ''
            step.observation.stderr = ''
            step.observation.read_events = ()
        steps[1].observation.stdout = 'LATEST TRACEBACK'
        sections = []
        _append_execution_history(sections, steps, merged_reads={})
        self.assertNotIn('OLD TRACEBACK', '\n'.join(sections))
        self.assertIn('LATEST TRACEBACK', '\n'.join(sections))
        sections = []
        _append_execution_history(sections, steps, merged_reads={}, compact_history=False)
        self.assertIn('OLD TRACEBACK', '\n'.join(sections))

    def test_history_renderer_preserves_all_failure_ids_above_trace_clip_limit(self):
        from onecode.kernel.terminal_loop import _append_execution_history
        ids = tuple(f'tests.test_large.LargeSuite.test_case_{index:03}' for index in range(100))
        old_run = replace(self.run_evidence(), collected_ids=ids,
                          outcomes=tuple(TestOutcome(test_id, 'failed') for test_id in ids))
        current_run = replace(old_run, run_id='run-r2', returncode=0,
                              outcomes=tuple(TestOutcome(test_id, 'passed') for test_id in ids))
        steps = [self.step(old_run, 1), self.step(current_run, 3)]
        for step in steps:
            step.observation.status = 'ok'
            step.observation.reason = ''
            step.observation.stderr = ''
            step.observation.read_events = ()
        sections = []
        _append_execution_history(sections, steps, merged_reads={})
        rendered = '\n'.join(sections)
        for test_id in ids:
            self.assertIn(test_id, rendered)


if __name__ == '__main__':
    unittest.main()

class PatchViewTests(unittest.TestCase):
    def test_applied_patch_keeps_bounded_replacement_with_revision_identity(self):
        from onecode.kernel.terminal_history import patch_change_summary
        from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
        step = TerminalStep(1, TerminalAction('patch', path='app.py', search_block='old', replace_block='new' * 500),
            TerminalObservation('patch', 'ok', changed_paths=('app.py',),
                content_changes={'app.py': {'before_sha256': 'before', 'after_sha256': 'after'}}))
        text = patch_change_summary(step)
        self.assertLessEqual(len(text), 1200)
        self.assertIn('after', text)
        self.assertIn('newnew', text)
        self.assertIn('fragment', text)
        self.assertIn('historical', text)
        self.assertFalse(patch_change_summary(replace(step, observation=replace(step.observation, status='error'))))
        self.assertFalse(patch_change_summary(replace(step, observation=replace(step.observation, content_changes={}))))

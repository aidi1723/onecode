"""Read effort is bounded independently from factual viewport recovery."""
from dataclasses import replace
from types import SimpleNamespace
import unittest

from onecode.kernel.terminal_read_effort import (
    READ_EFFORT_LIMIT, charge_read_effort, record_confirmed_read_coverage, record_measured_read_revisions,
)
from onecode.kernel.verification_evidence import TestOutcome, VerificationRun


class ReadEffortTests(unittest.TestCase):
    def session(self):
        return SimpleNamespace(_evidence_state={}, steps=[], file_read_history={},
                               _initial_source_hashes={'app.py': 'v1'})

    def read(self, path='app.py', version='v1', kind='context_recovery'):
        return {'path': path, 'version': version, 'kind': kind, 'requested': {1},
                'new_lines': set(), 'missing': {1}, 'visible': set()}

    def spend(self, session, count=READ_EFFORT_LIMIT):
        for _ in range(count):
            self.assertIsNone(charge_read_effort(session, [self.read()]))

    def verification_run(self):
        return VerificationRun('run', ('python', '-m', 'unittest', 'discover'), '/work', ('discover',),
                               {'app.py': 'v1'}, {'tests.py': 'immutable'}, 'host', ('test.a', 'test.b'),
                               (TestOutcome('test.a', 'failed'), TestOutcome('test.b', 'failed')), 1, True, True)

    def test_recovery_stops_with_accurate_reason_without_reclassifying_missing_lines(self):
        session = self.session()
        self.spend(session)
        read = self.read()
        stopped = charge_read_effort(session, [read])
        self.assertEqual(stopped['reason'], 'exploration_budget_exhausted')
        self.assertEqual(stopped['status'], 'halted')
        self.assertEqual(read['kind'], 'context_recovery')
        self.assertEqual(read['read_effort']['paging_cost'], READ_EFFORT_LIMIT + 1)
        self.assertEqual(read['read_effort']['exploration_cost'], 0)

    def test_file_aliases_sliding_ranges_locate_and_history_pruning_do_not_renew(self):
        session = self.session()
        for index in range(READ_EFFORT_LIMIT):
            session.steps[:] = []
            session.file_read_history.clear()
            session.last_read_signature = ''
            read = self.read(path=('./app.py', 'other.py')[index % 2])
            read['requested'] = {index + 1}
            self.assertIsNone(charge_read_effort(session, [read]))
        self.assertIsNotNone(charge_read_effort(session, [self.read()]))

    def test_mixed_batch_costs_one_action_with_separate_cost_categories(self):
        session = self.session()
        recovery, new = self.read(), self.read(path='other.py', kind='pagination')
        new['new_lines'] = {2}
        for _ in range(READ_EFFORT_LIMIT):
            self.assertIsNone(charge_read_effort(session, [recovery, new]))
        self.assertEqual(new['read_effort']['total_cost'], READ_EFFORT_LIMIT)
        self.assertEqual(new['read_effort']['paging_cost'], READ_EFFORT_LIMIT)
        self.assertEqual(new['read_effort']['exploration_cost'], READ_EFFORT_LIMIT)
        self.assertIsNotNone(charge_read_effort(session, [recovery, new]))

    def test_only_new_confirmed_coverage_renews_not_fetched_or_candidate_lines(self):
        session = self.session()
        record_confirmed_read_coverage(session, {('app.py', 'v1'): {1}})
        self.spend(session)
        candidate = self.read(kind='pagination')
        candidate.update(new_lines={2}, visible_new_lines={2})
        self.assertIsNotNone(charge_read_effort(session, [candidate]))
        record_confirmed_read_coverage(session, {('app.py', 'v1'): {1, 2}})
        read = self.read()
        self.assertIsNone(charge_read_effort(session, [read]))
        self.assertEqual(read['read_effort']['total_cost'], 1)

    def test_repeated_confirmed_views_and_old_version_oscillation_do_not_renew(self):
        session = self.session()
        for version in ('v1', 'v2'):
            record_confirmed_read_coverage(session, {('app.py', version): {1}})
        self.spend(session)
        for version in ('v1', 'v2', 'v1'):
            record_confirmed_read_coverage(session, {('app.py', version): {1}})
            self.assertIsNotNone(charge_read_effort(session, [self.read(version=version)]))

    def test_only_unseen_measured_revision_renews_not_noop_or_raw_version(self):
        session = self.session()
        self.spend(session)
        self.assertIsNotNone(charge_read_effort(session, [self.read(version='fetched-only', kind='changed_version')]))
        record_measured_read_revisions(session, {'app.py': {'before_sha256': 'v1', 'after_sha256': 'v1'}})
        self.assertIsNotNone(charge_read_effort(session, [self.read()]))
        record_measured_read_revisions(session, {'app.py': {'before_sha256': 'v1', 'after_sha256': 'v2'}})
        self.spend(session)
        for before, after in (('v2', 'v1'), ('v1', 'v2')):
            record_measured_read_revisions(session, {'app.py': {'before_sha256': before, 'after_sha256': after}})
            self.assertIsNotNone(charge_read_effort(session, [self.read(version=after)]))

    def test_unseen_comparable_outcome_change_renews_but_run_ids_details_do_not(self):
        session = self.session()
        baseline = self.verification_run()
        session._evidence_state['latest_verification_run'] = baseline
        self.spend(session)
        repeated = replace(baseline, run_id='other', source_hashes={'app.py': 'v2'},
                           outcomes=tuple(replace(row, detail='timestamp changed') for row in baseline.outcomes))
        session._evidence_state['latest_verification_run'] = repeated
        self.assertIsNotNone(charge_read_effort(session, [self.read()]))
        improved = replace(repeated, outcomes=(TestOutcome('test.a', 'passed'), TestOutcome('test.b', 'failed')))
        session._evidence_state['latest_verification_run'] = improved
        self.spend(session)
        session._evidence_state['latest_verification_run'] = baseline
        self.assertIsNotNone(charge_read_effort(session, [self.read()]))

    def test_incomplete_or_other_selection_cannot_renew(self):
        for change in ({'completed': False}, {'environment_id': 'other'}, {'selection': ('test.smoke',)}):
            session = self.session()
            session._evidence_state['latest_verification_run'] = self.verification_run()
            self.spend(session)
            session._evidence_state['latest_verification_run'] = replace(self.verification_run(), **change)
            self.assertIsNotNone(charge_read_effort(session, [self.read()]))

    def test_one_shot_repair_is_exempt_without_renewing_budget(self):
        session = self.session()
        self.spend(session)
        repair = self.read(kind='repair_recovery')
        self.assertIsNone(charge_read_effort(session, [repair]))
        self.assertEqual(repair['read_effort']['action_cost'], 0)
        self.assertIsNotNone(charge_read_effort(session, [self.read()]))

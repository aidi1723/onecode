"""Viewport observations use confirmed versions; they never control execution."""
from copy import deepcopy
from dataclasses import FrozenInstanceError
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


A, B, V2 = 'a' * 64, 'b' * 64, 'c' * 64


class WorkingSetTests(unittest.TestCase):
    def api(self):
        self.assertIsNotNone(importlib.util.find_spec('onecode.kernel.terminal_workingset'),
                             'P3 requires pure confirmed-view observations')
        from onecode.kernel import terminal_workingset
        return terminal_workingset

    def view(self, count, visible, intent='a.py', versions=None, epoch=0):
        api = self.api()
        rows = tuple((path, version, frozenset(lines)) for path, version, lines in visible)
        return api.ConfirmedWorkingView(count, f'{count:064x}', rows,
            ((intent, A if intent == 'a.py' else B, 1, 2),),
            tuple(versions or [('a.py', A), ('b.py', B)]), epoch)

    def test_actual_same_version_loss_and_recovery_with_aba(self):
        api = self.api()
        views = [self.view(1, [('a.py', A, {1, 2})]),
                 self.view(2, [('b.py', B, {1, 2})], 'b.py'),
                 self.view(3, [('a.py', A, {1, 2})])]
        observed = api.observe_working_set(views)
        self.assertEqual(len(observed.recoveries), 1)
        self.assertEqual(observed.recoveries[0].lines, frozenset({1, 2}))
        self.assertEqual((observed.recoveries[0].omitted_at, observed.recoveries[0].recovered_at), (2, 3))
        self.assertEqual(len(observed.aba_cycles), 1)
        self.assertEqual(observed.aba_cycles[0].source_steps, (1, 2, 3))
        self.assertIn('same-version', api.format_working_set(observed))

    def test_aba_intent_without_actual_eviction_is_not_a_cycle(self):
        api = self.api()
        rows = [('a.py', A, {1, 2}), ('b.py', B, {1, 2})]
        observed = api.observe_working_set([self.view(1, rows), self.view(2, rows, 'b.py'), self.view(3, rows)])
        self.assertEqual(observed.recoveries, ())
        self.assertEqual(observed.aba_cycles, ())
        self.assertEqual(api.format_working_set(observed), '')

    def test_first_delivery_and_unconfirmed_candidate_do_not_count(self):
        api = self.api()
        def receipt(status, count, path):
            return {'status': status, 'source_step_count': count, 'prompt_sha256': f'{count:064x}',
                    'read_views': [{'path': path, 'content_sha256': A, 'line_ranges': [[1, 2]]}]}
        steps = [SimpleNamespace(evidence={'prompt_delivery': receipt('response_confirmed', 0, 'a.py')},
                                 observation=SimpleNamespace(read_events=(), content_changes={}),
                                 action=SimpleNamespace(action_type='command')),
                 SimpleNamespace(evidence={'prompt_delivery': receipt('planned', 1, 'b.py')},
                                 observation=SimpleNamespace(read_events=(), content_changes={}),
                                 action=SimpleNamespace(action_type='command'))]
        result = api.capture_working_set(steps)
        self.assertEqual(result.view_count, 1)
        self.assertEqual(result.omissions, ())
        self.assertEqual(result.recoveries, ())

    def test_version_churn_and_return_to_old_hash_are_not_recovery(self):
        api = self.api()
        rows = [self.view(1, [('a.py', A, {1})]),
                self.view(2, [('b.py', B, {1})], 'b.py', [('a.py', V2), ('b.py', B)]),
                self.view(3, [('a.py', A, {1})])]
        result = api.observe_working_set(rows)
        self.assertEqual(result.recoveries, ())
        self.assertEqual(result.aba_cycles, ())

    def test_partial_lines_and_repeated_omission_record_exact_ranges_once(self):
        api = self.api()
        rows = [self.view(1, [('a.py', A, {1, 2, 3})]), self.view(2, [('a.py', A, {1})]),
                self.view(3, [('a.py', A, {1})]), self.view(4, [('a.py', A, {1, 3})])]
        result = api.observe_working_set(rows)
        self.assertEqual(len(result.omissions), 1)
        self.assertEqual(result.omissions[0].lines, frozenset({2, 3}))
        self.assertEqual(result.recoveries[0].lines, frozenset({3}))
        self.assertEqual(result.recoveries[0].omitted_at, 2)

    def test_verification_boundary_keeps_physical_recovery_but_breaks_aba(self):
        api = self.api()
        result = api.observe_working_set([self.view(1, [('a.py', A, {1})]),
            self.view(2, [('b.py', B, {1})], 'b.py', epoch=1), self.view(3, [('a.py', A, {1})], epoch=1)])
        self.assertEqual(len(result.recoveries), 1)
        self.assertEqual(result.aba_cycles, ())

    def test_window_is_bounded_to_eight_confirmed_views(self):
        api = self.api()
        views = [self.view(0, [('a.py', A, {1})])]
        views.extend(self.view(index, [('b.py', B, {1})], 'b.py') for index in range(1, 9))
        views.append(self.view(9, [('a.py', A, {1})]))
        result = api.observe_working_set(views)
        self.assertEqual(result.view_count, 8)
        self.assertEqual(result.recoveries, ())
        with self.assertRaises(ValueError):
            api.observe_working_set(views, window=9)

    def test_latest_receipt_deduplicates_without_consuming_or_mutating(self):
        api = self.api()
        from onecode.kernel.terminal_prompt_projection import ReadProjectionReceipt
        receipt = {'status': 'response_confirmed', 'source_step_count': 0, 'prompt_sha256': A,
                   'read_views': [{'path': './a.py', 'content_sha256': A, 'line_ranges': [[1, 1]]}]}
        steps = [SimpleNamespace(evidence={'prompt_delivery': receipt},
                 observation=SimpleNamespace(read_events=(), content_changes={}),
                 action=SimpleNamespace(action_type='command'))]
        latest = ReadProjectionReceipt((('a.py', A, frozenset({1})),), (), 0, A)
        before = deepcopy((steps, latest))
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('no disk')), \
                patch('subprocess.run', side_effect=AssertionError('no commands')):
            result = api.capture_working_set(steps, latest)
        self.assertEqual(result.view_count, 1)
        self.assertEqual((steps, latest), before)
        with self.assertRaises(FrozenInstanceError):
            result.view_count = 9

    def test_intent_normalizes_paths_order_and_only_successful_resolved_reads(self):
        api = self.api()
        from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
        steps = []
        for index, path, version, status in [(1, './a.py', A, 'ok'), (2, 'b.py', B, 'ok'), (3, 'a.py', A, 'ok')]:
            prior = {'status': 'response_confirmed', 'source_step_count': index,
                     'prompt_sha256': f'{index:064x}', 'read_views': [
                         {'path': path, 'content_sha256': version, 'line_ranges': [[1, 2]]}]}
            steps.append(TerminalStep(index, TerminalAction('read_file', path=path),
                TerminalObservation('read_file', status, read_events=[{'path': path, 'content_sha256': version,
                    'projection_eligible': True, 'start_line': 1, 'end_line': 2}]),
                evidence={'prompt_delivery': prior}))
        result = api.capture_working_set(steps)
        self.assertEqual(len(result.aba_cycles), 1)
        self.assertEqual(result.recoveries[0].path, 'a.py')

    def test_version_round_trip_between_confirmed_views_is_not_recovery(self):
        api = self.api()
        from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
        def received(count, path, version):
            return {'status': 'response_confirmed', 'source_step_count': count, 'prompt_sha256': f'{count:064x}',
                    'read_views': [{'path': path, 'content_sha256': version, 'line_ranges': [[1, 1]]}]}
        def read(index, path, version, evidence=None):
            return TerminalStep(index, TerminalAction('read_file', path=path),
                TerminalObservation('read_file', 'ok', read_events=[{'path': path, 'content_sha256': version,
                    'projection_eligible': True, 'start_line': 1, 'end_line': 1}]), evidence=evidence)
        steps = [read(1, 'a.py', A), read(2, 'b.py', B, {'prompt_delivery': received(1, 'a.py', A)})]
        for index, before, after in [(3, A, V2), (4, V2, A)]:
            steps.append(TerminalStep(index, TerminalAction('patch', path='a.py'),
                TerminalObservation('patch', 'ok', content_changes={'a.py': {
                    'before_sha256': before, 'after_sha256': after}}),
                evidence={'prompt_delivery': received(2, 'b.py', B)} if index == 3 else {}))
        steps.append(read(5, 'a.py', A))
        result = api.capture_working_set(steps, received(5, 'a.py', A))
        self.assertEqual(result.recoveries, ())
        self.assertEqual(result.aba_cycles, ())

    def test_conflicting_receipts_fail_explicitly_and_output_has_no_thresholds(self):
        api = self.api()
        from dataclasses import replace
        first = self.view(1, [('a.py', A, {1})])
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            api.observe_working_set([first, replace(first, visible=())])
        observation = api.observe_working_set([first, self.view(2, []), self.view(3, [('a.py', A, {1})])])
        shown = api.format_working_set(observation).lower()
        for directive in ('must', 'stop', 'halt', 'budget', 'progress', 'allow'):
            self.assertNotIn(directive, shown)

    def test_fresh_declared_verification_breaks_intent_cycle_only(self):
        api = self.api()
        from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
        from tests.test_batch1_failure_identity import run_record
        steps = []
        for index, path, version in [(1, 'a.py', A), (2, 'b.py', B), (4, 'a.py', A)]:
            if index == 4:
                run = run_record().to_dict()
                steps.append(TerminalStep(3, TerminalAction('finish'), TerminalObservation('finish', 'error'),
                    evidence={'declared_verification_runs': [{'verifier_id': 'target',
                        'revision_current': True, 'verification_run': run}]}))
            receipt = {'status': 'response_confirmed', 'source_step_count': index,
                'prompt_sha256': f'{index:064x}', 'read_views': [
                    {'path': path, 'content_sha256': version, 'line_ranges': [[1, 2]]}]}
            steps.append(TerminalStep(index, TerminalAction('read_file', path=path),
                TerminalObservation('read_file', 'ok', read_events=[{'path': path, 'content_sha256': version,
                    'projection_eligible': True, 'start_line': 1, 'end_line': 2}]),
                evidence={'prompt_delivery': receipt}))
        observed = api.capture_working_set(steps)
        self.assertEqual(len(observed.recoveries), 1)
        self.assertEqual(observed.aba_cycles, ())


if __name__ == '__main__':
    unittest.main()

"""Regression tests for content-aware read history and benchmark accounting."""
from pathlib import Path
import tempfile
import unittest

from benchmarks.holdout.run_holdout import extract_task_run_metrics
from onecode.kernel.terminal_batch_actions import execute_batch_read_observation
from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
from tests.read_delivery_harness import AcknowledgedTerminalSession as TerminalSession, acknowledge_prompt
from onecode.kernel.terminal_prompt_projection import _sync_visible_read_lines
from onecode.kernel.terminal_read_effort import READ_EFFORT_LIMIT


def metrics(steps):
    return extract_task_run_metrics('offline', 0, {'steps': steps}, {}, passed=False,
                                   test_files_untampered=True, elapsed_seconds=0, unittest_returncode=0)


class ReadHistoryRemediationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)

    def make_files(self, count=6, long=False):
        for i in range(count):
            body = ''.join(f'def f{i}_{j:03}(x):\n    return x + {j}  # unchanged_{i}_{j:03}\n'
                           for j in range(75)) if long else f'VALUE_{i} = {i}\n'
            (self.ws / f'mod_{i}.py').write_text(body)

    def batch(self, *ids):
        return TerminalAction.from_dict({'action_type': 'read_file', 'paths': [f'mod_{i}.py' for i in ids],
                                         'start_line': 1, 'end_line': 150})

    def test_five_long_files_cannot_launder_repeats_through_prompt_clipping(self):
        self.make_files(5, long=True)
        session = TerminalSession(self.ws, 'offline long read replay', max_turns=80)
        observations = []
        for turn in range(59):
            obs = session.execute_action(TerminalAction('read_file', path=f'mod_{turn % 5}.py', start_line=1, end_line=150))
            observations.append(obs)
            if obs.status == 'halted':
                break
        self.assertLessEqual(len(observations), 5 + READ_EFFORT_LIMIT + 1)
        self.assertEqual(observations[-1].reason, 'exploration_budget_exhausted')
        self.assertEqual(observations[-1].read_events[0]['kind'], 'context_recovery')
        self.assertEqual(observations[-1].read_events[0]['new_line_count'], 0)
        self.assertEqual(observations[-1].read_events[0]['read_effort']['total_cost'], READ_EFFORT_LIMIT + 1)
        result = metrics([s.to_dict() for s in session.steps])
        # Omitted lines are recovery facts; the independent cost ledger bounds
        # cycling without misreporting missing text as a redundant read.
        self.assertGreater(result['context_recovery_read_count'], 0)
        self.assertEqual(result['initial_read_count'], 5)

    def test_visibility_sync_does_not_erase_same_version_repeat_history(self):
        self.make_files(6, long=True)
        session = TerminalSession(self.ws, 'retain history', max_turns=20)
        for i in range(5):
            session.execute_action(TerminalAction('read_file', path=f'mod_{i}.py', start_line=1, end_line=150))
        session.file_redundant_reads['mod_0.py'] = 2
        _sync_visible_read_lines(session, 'mod_0.py')
        self.assertLess(len(session.file_read_lines['mod_0.py']), 150)
        self.assertEqual(len(session.file_read_history['mod_0.py']['lines']), 150)
        self.assertEqual(session.file_redundant_reads['mod_0.py'], 2)

    def test_mixed_batch_counts_each_unchanged_file_and_keeps_new_results(self):
        self.make_files()
        session = TerminalSession(self.ws, 'mixed batch', max_turns=20)
        outputs = [session.execute_action(self.batch(0, i)) for i in range(1, 6)]
        self.assertTrue(all(o.status == 'ok' for o in outputs))
        self.assertEqual(session.file_redundant_reads['mod_0.py'], 4)
        self.assertIn('VALUE_5', outputs[-1].output)
        self.assertNotIn('VALUE_0', outputs[-1].output)
        self.assertIn('mod_0.py', outputs[-1].stderr)

    def test_first_no_progress_batch_does_not_reset_its_own_stall(self):
        self.make_files()
        session = TerminalSession(self.ws, 'disjoint batch', max_turns=20)
        out = []
        for ids in [(0, 1), (2, 3), (4, 5)] * 2:
            action = self.batch(*ids)
            obs = execute_batch_read_observation(session, action, obs_cls=TerminalObservation)
            session.steps.append(TerminalStep(len(session.steps) + 1, action, obs))
            acknowledge_prompt(session)
            out.append(obs)
        self.assertEqual(session.consecutive_read_stalls, 3)
        self.assertEqual(out[-1].status, 'halted')

    def test_manifest_gate_covers_secondary_batch_paths(self):
        self.make_files(10)
        session = TerminalSession(self.ws, 'all ten modules read', max_turns=20)
        # Five genuine exploration turns, including secondary batch paths,
        # reach the manifest gate; repeated-only turns do not advance it.
        out = [session.execute_action(self.batch(*ids)) for ids in [(0, 1), (2, 3), (4, 5), (6, 7), (8, 9), (0, 1)]]
        self.assertEqual(out[-1].reason, 'read_to_patch_gate')

    def test_changed_content_is_a_new_version_even_without_a_patch_action(self):
        self.make_files(1)
        session = TerminalSession(self.ws, 'external content update', max_turns=10)
        action = TerminalAction('read_file', path='mod_0.py')
        self.assertEqual(session.execute_action(action).status, 'ok')
        (self.ws / 'mod_0.py').write_text('VALUE_0 = 99\n')
        obs = session.execute_action(action)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        self.assertIn('99', obs.output)
        result = metrics([s.to_dict() for s in session.steps])
        self.assertEqual(result['repeated_read_count'], 0)
        self.assertEqual(result['changed_version_read_count'], 1)

    def test_metrics_do_not_confuse_pages_changes_or_errors_with_repeats(self):
        steps = [
            {'action': {'action_type': 'read_file', 'path': 'a.py', 'start_line': 1, 'end_line': 100}, 'observation': {'status': 'ok'}},
            {'action': {'action_type': 'read_file', 'path': 'a.py', 'start_line': 101, 'end_line': 200}, 'observation': {'status': 'ok'}},
            {'action': {'action_type': 'patch', 'path': 'a.py'}, 'observation': {'status': 'ok'}},
            {'action': {'action_type': 'read_file', 'path': 'a.py', 'start_line': 1, 'end_line': 100}, 'observation': {'status': 'ok'}},
            {'action': {'action_type': 'read_file', 'path': 'missing.py'}, 'observation': {'status': 'error', 'reason': 'file_not_found'}},
            {'action': {'action_type': 'read_file', 'path': 'missing.py'}, 'observation': {'status': 'error', 'reason': 'file_not_found'}},
        ]
        result = metrics(steps)
        self.assertEqual(result['repeated_read_count'], 0)
        self.assertEqual(result['pagination_read_count'], 1)
        self.assertEqual(result['changed_version_read_count'], 1)
        self.assertEqual(result['failed_read_count'], 2)
        self.assertNotIn('missing.py', result['reads_per_file'])

    def test_alias_paths_share_repeat_budget(self):
        self.make_files(1)
        session = TerminalSession(self.ws, 'canonical source', max_turns=10)
        first = session.execute_action(TerminalAction('read_file', path='mod_0.py'))
        second = session.execute_action(TerminalAction('read_file', path='./mod_0.py'))
        third = session.execute_action(TerminalAction('read_file', path='././mod_0.py'))
        self.assertEqual(first.status, 'ok')
        self.assertEqual(second.reason, 'repeated_read')
        self.assertEqual(third.reason, 'stagnation_loop')
        self.assertEqual(set(session.file_read_history), {'mod_0.py'})

    def test_large_clipped_tail_is_first_delivered_in_multiple_targeted_pages(self):
        (self.ws / 'large.py').write_text(''.join(f'LINE_{i:03} = {i}  # ' + 'x' * 90 + '\n' for i in range(1, 221)))
        session = TerminalSession(self.ws, 'targeted tail recovery', max_turns=10)
        self.assertEqual(session.execute_action(TerminalAction('read_file', path='large.py', start_line=1, end_line=220)).status, 'ok')
        missing = set(range(1, 221)) - session.file_read_history['large.py']['lines']
        self.assertTrue(missing)
        for _ in range(5):
            if not missing:
                break
            start = min(missing)
            end = min(start + 49, 220)
            obs = session.execute_action(TerminalAction('read_file', path='large.py', start_line=start, end_line=end))
            self.assertEqual(obs.status, 'ok', obs.stderr)
            self.assertEqual(obs.read_events[0]['kind'], 'pagination')
            self.assertGreater(obs.read_events[0]['new_line_count'], 0)
            self.assertFalse(session.file_read_history['large.py']['recovered_lines'])
            self.assertTrue(set(range(start, end + 1)) <= session.file_read_history['large.py']['lines'])
            missing = set(range(1, 221)) - session.file_read_history['large.py']['lines']
        self.assertFalse(missing)

    def test_new_version_projection_does_not_keep_old_unread_lines(self):
        (self.ws / 'mod.py').write_text('OLD_FIRST = 1\nOLD_TAIL = 2\n')
        session = TerminalSession(self.ws, 'content version invalidation', max_turns=10)
        session.execute_action(TerminalAction('read_file', path='mod.py', start_line=1, end_line=2))
        (self.ws / 'mod.py').write_text('NEW_FIRST = 3\nNEW_TAIL = 4\n')
        session.execute_action(TerminalAction('read_file', path='mod.py', start_line=1, end_line=1))
        prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertNotIn('OLD_TAIL', prompt)
        self.assertIn('NEW_FIRST', prompt)

    def test_partial_batch_projection_has_correct_path_and_metrics(self):
        self.make_files(4)
        session = TerminalSession(self.ws, 'partial batch', max_turns=10)
        for i in (1, 2, 3):
            session.execute_action(self.batch(0, i))
        from onecode.kernel.terminal_prompt_projection import _build_merged_read_projection
        projection = _build_merged_read_projection(session.steps)
        self.assertIn('mod_3.py', projection[2])
        self.assertIn('VALUE_3', projection[2])
        result = metrics([s.to_dict() for s in session.steps])
        self.assertEqual(result['repeated_read_count'], 2)
        self.assertEqual(result['initial_read_count'], 4)
        self.assertEqual(result['reads_per_file']['mod_0.py'], 2)

    def test_repeating_an_oversized_clipped_range_has_bounded_recovery(self):
        (self.ws / 'large.py').write_text(''.join(f'LINE_{i} = ' + 'x' * 150 + '\n' for i in range(220)))
        session = TerminalSession(self.ws, 'same clipped range', max_turns=30)
        outcomes = []
        for _ in range(12):
            obs = session.execute_action(TerminalAction('read_file', path='large.py', start_line=1, end_line=220))
            outcomes.append(obs)
            if obs.status == 'halted':
                break
        self.assertLessEqual(len(outcomes), 1 + READ_EFFORT_LIMIT + 1)
        self.assertEqual(outcomes[-1].reason, 'exploration_budget_exhausted')
        self.assertTrue(outcomes[-1].read_events[0]['unseen_line_ranges'])
        self.assertEqual(outcomes[-1].read_events[0]['read_effort']['total_cost'], READ_EFFORT_LIMIT + 1)
        self.assertFalse(outcomes[-1].read_events[0]['delivered'])

    def test_snapshot_hash_and_output_come_from_the_same_read(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        import hashlib
        from onecode.kernel.path_guard import PathGuard
        self.make_files(1)
        path = self.ws / 'mod_0.py'
        session = TerminalSession(self.ws, 'snapshot identity', max_turns=5)
        original_open = PathGuard.open_contained
        old = path.read_bytes()
        snapshot_opens = []

        @contextmanager
        def racing_open(candidate, root):
            with original_open(candidate, root) as handle:
                orig_read = handle.read
                class _RacingHandle:
                    def read(self, size=-1):
                        raw = orig_read(size)
                        if candidate.resolve() == path.resolve() and not snapshot_opens:
                            snapshot_opens.append(candidate)
                            candidate.write_text('CHANGED_AFTER_SNAPSHOT = True\n')
                        return raw
                yield _RacingHandle()

        with patch.object(PathGuard, 'open_contained', side_effect=racing_open):
            from onecode.kernel.terminal_loop import _read_file_observation
            obs = _read_file_observation(session, TerminalAction('read_file', path='mod_0.py'))
        self.assertEqual(len(snapshot_opens), 1)
        self.assertEqual(obs.read_events[0]['content_sha256'], hashlib.sha256(old).hexdigest())
        self.assertIn('VALUE_0', obs.output)
        self.assertNotIn('CHANGED_AFTER', obs.output)

    def test_failed_patch_repair_consumes_its_exemption_before_projection_recovery(self):
        self.make_files(5, long=True)
        session = TerminalSession(self.ws, 'repair exemption', max_turns=20)
        for i in range(5):
            session.execute_action(TerminalAction('read_file', path=f'mod_{i}.py', start_line=1, end_line=150))
        session.repair_read_exemption = 'mod_0.py'
        obs = session.execute_action(TerminalAction('read_file', path='mod_0.py', start_line=1, end_line=150))
        self.assertEqual(obs.status, 'ok')
        self.assertEqual(obs.read_events[0]['kind'], 'repair_recovery')
        self.assertEqual(session.repair_read_exemption, '')


    def test_merged_recovery_cannot_repeat_visible_text_by_shrinking_the_end(self):
        (self.ws / 'large.py').write_text(''.join(
            f'LINE_{i:03} = {i}  # ' + 'x' * 90 + '\n' for i in range(1, 221)))
        session = TerminalSession(self.ws, 'merged recovery accounting', max_turns=20)
        session.execute_action(TerminalAction('read_file', path='large.py', start_line=1, end_line=220))
        first = session.execute_action(TerminalAction('read_file', path='large.py', start_line=101, end_line=220))
        self.assertEqual(first.read_events[0]['kind'], 'pagination')
        self.assertGreater(first.read_events[0]['new_line_count'], 0)
        self.assertIn('LINE_101', session.render_turn_prompt(include_fault_hints=False))
        self.assertIn(101, session.file_read_history['large.py']['lines'])
        self.assertNotIn(101, session.file_read_history['large.py']['recovered_lines'])
        repeated = session.execute_action(TerminalAction('read_file', path='large.py', start_line=101, end_line=219))
        self.assertEqual(repeated.read_events[0]['kind'], 'same_version_repeat')
        self.assertEqual(repeated.reason, 'repeated_read')
        halted = session.execute_action(TerminalAction('read_file', path='large.py', start_line=101, end_line=218))
        self.assertEqual(halted.reason, 'stagnation_loop')

    def test_failed_patch_batch_recovery_delivers_target_once_with_exhausted_siblings(self):
        self.make_files(2)
        session = TerminalSession(self.ws, 'batch repair recovery', max_turns=20)
        batch = self.batch(0, 1)
        for _ in range(3):
            session.execute_action(batch)
        failed = session.execute_action(TerminalAction(
            'patch', path='mod_0.py', search_block='MISSING = 0', replace_block='VALUE_0 = 2'))
        self.assertEqual(failed.status, 'error')
        repaired = session.execute_action(batch)
        self.assertEqual(repaired.status, 'ok', repaired.stderr)
        self.assertIn('VALUE_0', repaired.output)
        self.assertNotIn('VALUE_1', repaired.output)
        self.assertEqual(repaired.read_events[0]['kind'], 'repair_recovery')
        self.assertEqual(session.repair_read_exemption, '')
        self.assertEqual(session.execute_action(batch).reason, 'stagnation_loop')

    def test_failed_patch_batch_repair_survives_exhausted_independent_read_effort(self):
        from onecode.kernel.terminal_read_effort import charge_read_effort
        self.make_files(2)
        session = TerminalSession(self.ws, 'repair at exhausted paging limit', max_turns=20)
        session.execute_action(self.batch(0, 1))
        for _ in range(READ_EFFORT_LIMIT):
            self.assertIsNone(charge_read_effort(session, [{'kind': 'context_recovery', 'missing': {1}}]))
        failed = session.execute_action(TerminalAction(
            'patch', path='mod_0.py', search_block='MISSING = 0', replace_block='VALUE_0 = 2'))
        self.assertEqual(failed.status, 'error')
        repaired = session.execute_action(self.batch(0, 1))
        self.assertEqual(repaired.status, 'ok', repaired.stderr)
        self.assertIn('VALUE_0', repaired.output)
        self.assertNotIn('VALUE_1', repaired.output)
        self.assertEqual(repaired.read_events[0]['kind'], 'repair_recovery')
        self.assertEqual(session.repair_read_exemption, '')
        self.assertEqual(session.execute_action(self.batch(0, 1)).reason, 'exploration_budget_exhausted')

    def test_failed_patch_alias_keeps_single_repair_read_available(self):
        self.make_files(1)
        session = TerminalSession(self.ws, 'canonical repair recovery', max_turns=20)
        for _ in range(2):
            session.execute_action(TerminalAction('read_file', path='mod_0.py'))
        failed = session.execute_action(TerminalAction(
            'patch', path='./mod_0.py', search_block='MISSING = 0', replace_block='VALUE_0 = 2'))
        self.assertEqual(failed.status, 'error')
        repaired = session.execute_action(TerminalAction('read_file', path='./mod_0.py'))
        self.assertEqual(repaired.status, 'ok', repaired.stderr)
        self.assertEqual(repaired.read_events[0]['kind'], 'repair_recovery')
        self.assertEqual(session.repair_read_exemption, '')
        self.assertEqual(session.execute_action(TerminalAction('read_file', path='mod_0.py')).reason, 'repeated_read')


    def test_atomic_patch_recovery_targets_failed_hunk_after_rollback(self):
        self.make_files(3)
        session = TerminalSession(self.ws, 'atomic repair target', max_turns=20)
        for _ in range(2):
            session.execute_action(TerminalAction('read_file', path='mod_1.py'))
        session.execute_action(TerminalAction(
            'patch', path='mod_2.py', search_block='MISSING = 0', replace_block='VALUE_2 = 9'))
        failed = session.execute_action(TerminalAction.from_dict({
            'action_type': 'patch', 'patches': [
                {'path': 'mod_0.py', 'search_block': 'VALUE_0 = 0', 'replace_block': 'VALUE_0 = 9'},
                {'path': './mod_1.py', 'search_block': 'MISSING = 0', 'replace_block': 'VALUE_1 = 9'},
            ],
        }))
        self.assertEqual(failed.status, 'error')
        self.assertEqual((self.ws / 'mod_0.py').read_text(), 'VALUE_0 = 0\n')
        recovered = session.execute_action(TerminalAction('read_file', path='mod_1.py'))
        self.assertEqual(recovered.status, 'ok', recovered.stderr)
        self.assertEqual(recovered.read_events[0]['kind'], 'repair_recovery')
        self.assertEqual(session.repair_read_exemption, '')

    def test_new_failed_patch_replaces_stale_repair_target(self):
        self.make_files(2)
        session = TerminalSession(self.ws, 'fresh failed patch target', max_turns=20)
        for path in ('mod_0.py', 'mod_1.py'):
            failed = session.execute_action(TerminalAction(
                'patch', path=path, search_block='MISSING = 0', replace_block='VALUE = 9'))
            self.assertEqual(failed.status, 'error')
            self.assertEqual(session.repair_read_exemption, path)


if __name__ == '__main__':
    unittest.main()

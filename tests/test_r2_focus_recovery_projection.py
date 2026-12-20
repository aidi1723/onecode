"""R2 source focus and recovery facts are independent of paging policy."""
import hashlib
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep
from onecode.kernel import terminal_prompt_projection as projection
from tests.read_delivery_harness import acknowledge_prompt


class R2FocusRecoveryProjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session = TerminalSession(self.root, 'inspect source', max_turns=80)

    def add_read(self, path, start, end, *, count=100, width=60):
        target = self.root / path
        if not target.exists():
            target.write_text(''.join(f'def item_{i}(): return {i}  # ' + 'x' * width + '\n'
                                      for i in range(1, count + 1)))
        _, _, _, excerpt, version = projection._read_file_snapshot(target, path, start, end)
        event = {'path': path, 'content_sha256': version, 'start_line': start, 'end_line': end,
                 'projection_eligible': True, 'new_line_count': 0}
        self.session.steps.append(TerminalStep(len(self.session.steps) + 1,
            TerminalAction('read_file', path=path, start_line=start, end_line=end),
            TerminalObservation('read_file', 'ok', output=excerpt, read_events=(event,))))
        return version

    def visible(self, budget):
        rendered = projection._build_merged_read_projection(self.session.steps, global_budget_chars=budget)
        self.assertLessEqual(sum(map(len, rendered.values())), budget)
        return rendered, projection._verified_projected_read_lines(self.session.steps, rendered)

    def test_complete_focus_range_precedes_old_prefix(self):
        version = self.add_read('app.py', 1, 60)
        self.add_read('app.py', 81, 100)
        _, visible = self.visible(2400)
        self.assertTrue(set(range(81, 101)).issubset(visible[('app.py', version)]))

    def test_nonfocus_files_cannot_steal_capacity_needed_by_explicit_focus(self):
        version = self.add_read('focus.py', 1, 60)
        for name in ('a.py', 'b.py', 'c.py'):
            self.add_read(name, 1, 20)
        self.add_read('focus.py', 81, 100)
        rendered, visible = self.visible(2800)
        self.assertTrue(set(range(81, 101)).issubset(visible[('focus.py', version)]))
        # Residual capacity may now replace outlines with complete source lines;
        # those neighbors must retain their exact content identity and bounds.
        for (path, digest), lines in visible.items():
            self.assertEqual(digest, hashlib.sha256((self.root / path).read_bytes()).hexdigest())
            if path != 'focus.py':
                self.assertTrue(lines.issubset(set(range(1, 21))))
        self.assertLessEqual(sum(map(len, rendered.values())), 2800)

    def test_focus_survives_a_following_nonread_action(self):
        version = self.add_read('app.py', 1, 60)
        self.add_read('app.py', 81, 100)
        self.session.steps.append(TerminalStep(3, TerminalAction('locate_symbol', path='item_81'),
            TerminalObservation('locate_symbol', 'ok', output='item_81')))
        _, visible = self.visible(2400)
        self.assertTrue(set(range(81, 101)).issubset(visible[('app.py', version)]))

    def test_consumed_recovery_lines_stay_missing_facts_after_eviction(self):
        version = self.add_read('app.py', 1, 10)
        history = {'version': version, 'lines': set(range(1, 11)), 'fetched_lines': set(range(1, 11)),
                   'recovered_lines': set(range(1, 11)), 'targeted_recovered_lines': set(range(1, 11)),
                   'recovered_ranges': set(), 'delivered': True}
        self.session.file_read_history['app.py'] = history
        acknowledge_prompt(self.session, global_read_budget_chars=0)
        read = projection._prepare_read_history(self.session, self.root / 'app.py', set(range(5, 11)), version)
        self.assertEqual(read['kind'], 'context_recovery')
        projection._classify_projected_recoveries(self.session, self.session.steps[-1].action,
                                                [(read, self.session.steps[-1].observation.output)])
        self.assertEqual(read['kind'], 'context_recovery')
        self.assertFalse(read['new_lines'])
        event = projection._read_history_event(self.session, read, delivered=True)
        self.assertEqual(event['new_line_count'], 0)
        self.assertEqual(event['missing_line_ranges'], [[5, 10]])
        self.assertEqual(history['lines'], set(range(1, 11)))

    def test_mixed_visible_missing_range_reports_both_without_overlap_poisoning(self):
        version = self.add_read('app.py', 1, 10)
        self.session.file_read_history['app.py'] = {
            'version': version, 'lines': set(range(1, 11)), 'fetched_lines': set(range(1, 11)),
            'recovered_lines': set(range(1, 11)), 'targeted_recovered_lines': {5},
            'recovered_ranges': set(), 'delivered': True}
        self.session._delivered_prompt_read_lines = {('app.py', version): {5, 6}}
        read = projection._prepare_read_history(self.session, self.root / 'app.py', set(range(5, 11)), version)
        self.assertEqual(read['kind'], 'context_recovery')
        event = projection._read_history_event(self.session, read, delivered=True)
        self.assertEqual(event['visible_line_ranges'], [[5, 6]])
        self.assertEqual(event['missing_line_ranges'], [[7, 10]])

    def test_compact_history_reports_missing_facts_without_recovery_exhaustion_claim(self):
        version = self.add_read('app.py', 1, 10)
        self.session.file_read_history['app.py'] = {
            'version': version, 'lines': set(range(1, 11)), 'recovered_lines': set(range(1, 11)),
            'delivered': True}
        self.session.file_read_lines['app.py'] = {1, 2}
        text = projection._read_history_summary(self.session, compact=True)
        self.assertIn('8 omitted', text)
        self.assertIn('@' + version[:12], text)
        self.assertNotIn('recovery exhausted', text)
        self.assertLess(len(text), 450)

    def test_returning_to_seen_content_version_does_not_create_new_coverage(self):
        target = self.root / 'app.py'
        target.write_text('A = 1\n')
        version_a = hashlib.sha256(target.read_bytes()).hexdigest()
        first = projection._prepare_read_history(self.session, target, {1}, version_a)
        first['history']['lines'].add(1)
        first['history']['delivered'] = True
        target.write_text('A = 2\n')
        version_b = hashlib.sha256(target.read_bytes()).hexdigest()
        projection._prepare_read_history(self.session, target, {1}, version_b)
        target.write_text('A = 1\n')
        returned = projection._prepare_read_history(self.session, target, {1}, version_a)
        self.assertFalse(returned['new_lines'])
        self.assertEqual(returned['history']['lines'], {1})
        self.assertEqual(returned['missing'], {1})

    def test_refresh_version_then_return_preserves_confirmed_history(self):
        target = self.root / 'app.py'
        target.write_text('A = 1\n')
        version = hashlib.sha256(target.read_bytes()).hexdigest()
        first = projection._prepare_read_history(self.session, target, {1}, version)
        first['history']['lines'].add(1)
        first['history']['delivered'] = True
        target.write_text('A = 2\n')
        projection.refresh_read_versions(self.session)
        target.write_text('A = 1\n')
        projection.refresh_read_versions(self.session)
        self.assertEqual(self.session.file_read_history['app.py']['lines'], {1})

    def test_plural_failures_preserve_all_unresolved_and_singular_gate_selection(self):
        from tests.test_batch1_failure_identity import command_step, run_record
        old = command_step(run_record(ids=('test_app.one',)), 1)
        latest = command_step(run_record(ids=('test_app.two',)), 2)
        self.assertEqual(projection._post_edit_operation_failures([old, latest]), [latest, old])
        self.assertIs(projection._post_edit_operation_failure([old, latest]), latest)

    def test_single_line_that_fits_global_capacity_is_not_conservatively_denied(self):
        self.add_read('app.py', 1, 1, count=1, width=15280)
        step = self.session.steps[-1]
        version = step.observation.read_events[0]['content_sha256']
        read = projection._prepare_read_history(self.session, self.root / 'app.py', {1}, version)
        projection._classify_projected_recoveries(self.session, step.action, [(read, step.observation.output)])
        self.assertEqual(read['kind'], 'initial')
        self.assertEqual(read['visible_new_lines'], {1})

    def test_late_old_revision_receipt_does_not_populate_current_revision(self):
        version_a = self.add_read('app.py', 1, 3, count=3)
        projection._prepare_read_history(self.session, self.root / 'app.py', {1, 2, 3}, version_a)
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        (self.root / 'app.py').write_text('CHANGED = 2\n')
        version_b = hashlib.sha256((self.root / 'app.py').read_bytes()).hexdigest()
        self.assertTrue(projection.commit_prompt_delivery(self.session, prompt))
        self.assertEqual(self.session.file_read_history['app.py']['version'], version_b)
        self.assertFalse(self.session.file_read_history['app.py']['lines'])
        self.assertEqual(self.session._versioned_file_read_history[('app.py', version_a)]['lines'], {1, 2, 3})

    def test_merged_history_notices_cannot_starve_a_fitting_focus_line(self):
        for index in range(1, 9):
            version = self.add_read('app.py', index, index, count=20, width=0)
        rendered, visible = self.visible(300)
        self.assertIn(8, visible.get(('app.py', version), set()), rendered)

    def test_short_focus_line_fits_without_unneeded_truncation_reserve(self):
        version = self.add_read('app.py', 1, 20, count=20, width=0)
        self.add_read('app.py', 20, 20)
        rendered, visible = self.visible(90)
        self.assertIn(20, visible.get(('app.py', version), set()), rendered)

    def test_minimum_useful_piece_survives_short_capacity(self):
        version = self.add_read('app.py', 1, 20, count=20, width=0)
        rendered, visible = self.visible(90)
        self.assertTrue(visible.get(('app.py', version)), rendered)
        self.assertIn('omitted', '\n'.join(rendered.values()))

    def test_unrenderable_new_neighbor_does_not_veto_recoverable_historical_line(self):
        target = self.root / 'app.py'
        target.write_text('KNOWN = 1\nGIANT = "' + 'x' * 20000 + '"\n')
        version = hashlib.sha256(target.read_bytes()).hexdigest()
        read = projection._prepare_read_history(self.session, target, {1}, version)
        read['history']['lines'].add(1)
        read['history']['delivered'] = True
        observation = self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=2))
        self.assertEqual(observation.status, 'ok', observation.stderr)
        self.assertEqual(observation.read_events[0]['kind'], 'context_recovery')
        self.assertEqual(observation.read_events[0]['unseen_line_ranges'], [[2, 2]])
        self.assertEqual(observation.read_events[0]['new_line_count'], 0)


if __name__ == '__main__':
    unittest.main()

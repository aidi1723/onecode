"""Immutable source planning has one capacity-independent complete-line prefix."""
from copy import deepcopy
from dataclasses import replace
import unittest

from onecode.kernel import terminal_prompt_projection as projection
from tests.test_read_modification_provenance import read, mutation, digest
from tests.test_focus_read_backfill import batch


class PureSourceViewTests(unittest.TestCase):
    def api(self):
        from onecode.kernel.terminal_source_view import capture_source_view, allocate_source_view
        return capture_source_view, allocate_source_view

    def test_old_220_character_counterexample_is_monotonic(self):
        # The legacy multi-file allocator drops rows within the 100..240 boundary sweep.
        steps = [batch([read(1, ('x' * 8 + '\n') * 8, path='a.py'),
                        read(1, ('x' * 8 + '\n') * 8, path='b.py')], 1)]
        prior = set()
        for capacity in range(100, 241):
            view = projection._build_merged_read_projection(steps, global_budget_chars=capacity)
            now = {(path, version, line) for (path, version), lines in
                   projection._verified_projected_read_lines(steps, view).items() for line in lines}
            self.assertLessEqual(prior, now, capacity)
            prior = now

    def test_partial_batch_uses_each_members_eligibility_not_global_status(self):
        capture, allocate = self.api()
        good = read(1, 'GOOD = 1\n', path='good.py')
        combined = replace(good, observation=replace(good.observation, status='error',
            read_events=({**good.observation.read_events[0], 'status': 'ok'}, {'path': 'missing.py', 'kind': 'failure',
                         'reason': 'not_found', 'projection_eligible': False})))
        snap = capture([combined], None)
        view = allocate(snap, 439)
        self.assertIn('GOOD = 1', str(view.slots))
        self.assertEqual(view.requested_focus, (('good.py', digest('GOOD = 1\n'), frozenset({1})),))

    def test_legacy_clip_entry_also_has_no_14_to_160_marker_switch(self):
        header = '## app.py (lines 1-20 of 20)'
        rows = [f'{n:4} | X = {n}' for n in range(1, 21)]
        previous = set()
        for capacity in range(0, 350):
            text = projection._clip_assembled_excerpt(header, rows, 20, max_chars=capacity, prioritize_tail=False)
            visible = {int(match[1]) for line in text.splitlines()
                       if (match := projection._NUMBERED_LINE_RE.match(line))}
            self.assertLessEqual(previous, visible, capacity)
            self.assertLessEqual(len(text), capacity)
            previous = visible

    def test_failed_repeat_does_not_take_focus_from_last_successful_intent(self):
        capture, allocate = self.api()
        text = ''.join(f'VALUE_{n} = {n}\n' for n in range(1, 101))
        prior = read(1, text, start=81, end=100)
        repeat = read(2, text, start=1, end=20)
        repeat = replace(repeat, observation=replace(repeat.observation, status='error', reason='repeated_read'))
        snapshot = capture([prior, repeat], None)
        result = allocate(snapshot, snapshot.focus_cost)
        self.assertEqual(result.requested_focus, (('app.py', digest(text), frozenset(range(81, 101))),))
        self.assertTrue(set(range(81, 101)).issubset(result.visible[0][2]))

    def test_exact_220_boundary_preserves_all_previous_complete_rows(self):
        # Header49 + newline1 + first row10 + old reserve160 switched at220.
        header = '## ' + 'a' * 24 + '.py (lines 1-20 of 20)'
        self.assertEqual(len(header), 49)
        rows = [f'{n:4} | X={n}' for n in range(1, 21)]
        old = projection._clip_assembled_excerpt(header, rows, 20, max_chars=219, prioritize_tail=False)
        new = projection._clip_assembled_excerpt(header, rows, 20, max_chars=220, prioritize_tail=False)
        before = {int(m[1]) for line in old.splitlines() if (m := projection._NUMBERED_LINE_RE.match(line))}
        after = {int(m[1]) for line in new.splitlines() if (m := projection._NUMBERED_LINE_RE.match(line))}
        self.assertTrue(before)
        self.assertLessEqual(before, after)

    def test_snapshot_digest_binds_provenance_notes_and_slots(self):
        from onecode.kernel.terminal_loop import TerminalObservation, TerminalStep
        capture, _ = self.api()
        first = read(1, 'OLD = 1\n')
        one = mutation(2, 'OLD = 1\n', 'NEW = 2\n')
        two = replace(one, turn_index=20)
        left = capture([first, one], {'app.py': digest('NEW = 2\n')})
        right = capture([first, two], {'app.py': digest('NEW = 2\n')})
        self.assertEqual(left.files, right.files)
        self.assertNotEqual(left.notes, right.notes)
        self.assertNotEqual(left.digest, right.digest)
        empty = replace(first, observation=TerminalObservation('read_file', 'error'))
        extra = capture([first, one, TerminalStep(3, empty.action, empty.observation)],
                        {'app.py': digest('NEW = 2\n')})
        self.assertNotEqual(left.slot_indices, extra.slot_indices)
        self.assertNotEqual(left.digest, extra.digest)

    def test_source_slot_partition_keeps_exact_bytes_and_typed_focus_membership(self):
        from onecode.kernel.terminal_source_view import partition_source_slot
        capture, allocate = self.api()
        text = 'FIRST = 1\nSECOND = 2\nTHIRD = 3\n'
        snapshot = capture([read(1, text), read(2, text, start=3, end=3)], None)
        allocation = allocate(snapshot, 15500)
        slot, rendered = next((slot, value) for slot, value in allocation.slots if value)
        blocks = partition_source_slot(snapshot, slot, rendered)
        self.assertEqual('\n'.join(value for _, value in blocks), rendered)
        for level, value in blocks:
            for line in value.splitlines():
                if match := projection._NUMBERED_LINE_RE.match(line):
                    self.assertEqual(level, 1 if int(match[1]) == 3 else 2)
        self.assertTrue(any(level == 1 for level, _ in blocks))
        self.assertTrue(any(level == 2 for level, _ in blocks))

    def test_snapshot_and_allocation_never_mutate_inputs(self):
        capture, allocate = self.api()
        steps = [read(1, 'A = 1\nB = 2\n'), read(2, 'OTHER = 3\n', path='other.py')]
        before = deepcopy(steps)
        versions = {'app.py': digest('A = 1\nB = 2\n')}
        snapshot = capture(steps, versions)
        one = allocate(snapshot, 439)
        two = allocate(snapshot, 439)
        self.assertEqual(one, two)
        self.assertEqual(steps, before)
        self.assertEqual(versions, {'app.py': digest('A = 1\nB = 2\n')})
        self.assertEqual(one.visible, two.visible)
        with self.assertRaises((AttributeError, TypeError)):
            snapshot.atoms = ()

    def test_multifile_prefix_never_skips_unfit_long_atomic_row(self):
        capture, allocate = self.api()
        focus = batch([read(1, 'SHORT = 1\n' + 'LONG = "' + 'x' * 800 + '"\n', path='a.py'),
                       read(1, 'SHORT = 2\nTAIL = 3\n', path='b.py')], 1)
        snapshot = capture([focus], None)
        prior = set()
        for capacity in range(0, snapshot.full_cost + 2):
            result = allocate(snapshot, capacity)
            current = {(path, version, line) for path, version, lines in result.visible for line in lines}
            self.assertLessEqual(prior, current, capacity)
            self.assertLessEqual(sum(len(text) for _, text in result.slots), capacity)
            self.assertLessEqual(result.charged_chars, capacity)
            self.assertEqual(result.selected_atom_count, len(current))
            prior = current
        low = allocate(snapshot, 400)
        self.assertNotIn(('b.py', digest('SHORT = 2\nTAIL = 3\n'), 2),
                         {(p, h, n) for p, h, lines in low.visible for n in lines})

    def test_exact_prefix_costs_include_unicode_titles_and_fixed_markers(self):
        capture, allocate = self.api()
        steps = [read(1, '名字 = "引号\\"\n第二 = 2\n', path='目录/代码.py')]
        snapshot = capture(steps, None)
        self.assertTrue(snapshot.capacity_breakpoints)
        for boundary in snapshot.capacity_breakpoints:
            below, at = allocate(snapshot, boundary - 1), allocate(snapshot, boundary)
            self.assertLess(below.selected_atom_count, at.selected_atom_count)
            self.assertLessEqual(sum(len(text) for _, text in at.slots), boundary)
        full = allocate(snapshot, snapshot.full_cost)
        self.assertTrue(full.focus_complete)
        self.assertEqual(full.selected_atom_count, 2)

    def test_sparse_fetched_spans_have_exact_capacity_independent_header(self):
        capture, allocate = self.api()
        text = ''.join(f'VALUE_{n} = {n}\n' for n in range(1, 9))
        snapshot = capture([read(1, text, start=1, end=2), read(2, text, start=7, end=8)], None)
        header = '## app.py (merged lines 1-2, 7-8 of 8)'
        self.assertEqual(snapshot.files[0].header, header)
        first = allocate(snapshot, snapshot.capacity_breakpoints[0])
        full = allocate(snapshot, snapshot.full_cost)
        first_text = next(value for _, value in first.slots if value)
        full_text = next(value for _, value in full.slots if value)
        self.assertEqual(first_text.splitlines()[0], header)
        self.assertEqual(full_text.splitlines()[0], header)
        self.assertEqual(full.visible, (('app.py', digest(text), frozenset({1, 2, 7, 8})),))
        self.assertEqual(snapshot.atoms, ((0, 7), (0, 8), (0, 1), (0, 2)))
        old_header = '## app.py (lines 1-8 of 8)'
        header_increase = len(header) - len(old_header)
        self.assertEqual(header_increase, 12)
        old_wrapper_cost = len(old_header) + 1 + len('[... omitted]') + 2
        row_cost = sum(1 + len(row) for _, row in snapshot.files[0].lines)
        self.assertEqual(snapshot.full_cost, old_wrapper_cost + row_cost + header_increase)
        self.assertEqual(snapshot.full_cost, len(full_text) + 2)

    def test_focus_metadata_protects_batch_minimum_union(self):
        capture, allocate = self.api()
        focus = batch([read(1, 'A = 1\nB = 2\n', path='a.py'), read(1, 'C = 3\nD = 4\n', path='b.py')], 1)
        snapshot = capture([focus], None)
        minimum = allocate(snapshot, snapshot.minimum_focus_cost)
        self.assertEqual({p for p, _, rows in minimum.visible if rows}, {'a.py', 'b.py'})
        complete = allocate(snapshot, snapshot.focus_cost)
        self.assertTrue(complete.focus_complete)
        self.assertFalse(allocate(snapshot, snapshot.focus_cost - 1).focus_complete)

    def test_superseded_and_hashless_rows_cannot_enter_current_snapshot(self):
        capture, allocate = self.api()
        old = read(1, 'OLD = 1\nOLD_SECOND = 2\n')
        old = replace(old, observation=replace(old.observation, read_events=()))
        new = read(2, 'NEW = 3\nNEW_SECOND = 4\n', end=1)
        snap = capture([old, new], None)
        result = allocate(snap, 15500)
        self.assertNotIn('OLD_SECOND', str(result.slots))
        self.assertIn('NEW = 3', str(result.slots))

    def test_shorter_notice_does_not_reallocate_source(self):
        capture, allocate = self.api()
        old, new = 'OLD = 1\n', 'NEW = 2\n' * 30
        snap = capture([read(1, old), mutation(2, old, new), read(3, new)], {'app.py': digest(new)})
        reduced = replace(snap, notes=())
        for capacity in (0, 90, 220, 439, 7750, 15500):
            self.assertEqual(allocate(snap, capacity).visible, allocate(reduced, capacity).visible)

    def test_explicit_tail_precedes_historical_prefix_at_439(self):
        capture, allocate = self.api()
        text = ''.join(f'VALUE_{n} = {n}\n' for n in range(1, 41))
        snap = capture([read(1, text, end=30), read(2, text, start=39, end=40)], None)
        result = allocate(snap, 439)
        rows = next(rows for p, _, rows in result.visible if p == 'app.py')
        self.assertTrue({39, 40}.issubset(rows))
        self.assertTrue(result.focus_complete)


if __name__ == '__main__':
    unittest.main()

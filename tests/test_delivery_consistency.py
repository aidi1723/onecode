"""The final read projection is the authority for delivery, visibility and budget."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, TerminalSession, TerminalStep,
    _append_execution_history, _read_file_observation,
)
from onecode.kernel import terminal_prompt_projection as projection
from tests.read_delivery_harness import acknowledge_prompt, acknowledge_projection


class DeliveryConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)
        self.session = TerminalSession(self.ws, 'offline delivery consistency', max_turns=80)

    def source(self, name, *, count=160, padding=90):
        target = self.ws / name
        target.parent.mkdir(parents=True, exist_ok=True)
        text = ''.join(f'VALUE_{i:03} = {i}  # ' + 'x' * padding + '\n' for i in range(1, count + 1))
        target.write_text(text)
        return text

    def take(self, **kwargs):
        action = TerminalAction.from_dict({'action_type': 'read_file', **kwargs})
        obs = _read_file_observation(self.session, action)
        self.session.steps.append(TerminalStep(len(self.session.steps) + 1, action, obs))
        acknowledge_prompt(self.session)
        return obs

    def visible(self, rendered=None):
        rendered = rendered if rendered is not None else projection._build_merged_read_projection(self.session.steps[-8:])
        result = {}
        for text in rendered.values():
            for path, section in projection._split_batch_read_sections(text):
                result.setdefault(path, set()).update(
                    int(match.group(1)) for line in section.splitlines()
                    if (match := projection._NUMBERED_LINE_RE.match(line))
                )
        return result

    def crowd_out_test(self):
        paths = ['one.py', 'two.py', 'three.py', 'tests/test_hidden.py']
        for path in paths:
            self.source(path)
        # Explicitly suppress the whole unsent read view; fairness may now keep
        # fragments of every batch member when a full request is acknowledged.
        action = TerminalAction('read_file', paths=tuple(paths), start_line=1, end_line=160)
        obs = _read_file_observation(self.session, action)
        self.session.steps.append(TerminalStep(len(self.session.steps) + 1, action, obs))
        acknowledge_prompt(self.session, global_read_budget_chars=0)
        return obs

    def test_suppressed_batch_item_is_fetched_but_never_previously_delivered(self):
        obs = self.crowd_out_test()
        event = next(event for event in obs.read_events if event['path'] == 'tests/test_hidden.py')
        self.assertFalse(event['delivered'])
        history = self.session.file_read_history['tests/test_hidden.py']
        self.assertEqual(history['lines'], set())
        self.assertEqual(history.get('fetched_lines'), set(range(1, 161)))
        self.assertFalse(history['delivered'])
        self.assertNotIn('tests/test_hidden.py', projection._read_history_summary(self.session))

    def test_first_delivery_after_suppression_is_new_information_without_recovery_charge(self):
        self.crowd_out_test()
        obs = self.take(path='tests/test_hidden.py', start_line=1, end_line=5)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        event = obs.read_events[0]
        self.assertEqual(event['new_line_count'], 5)
        self.assertEqual(event['kind'], 'initial')
        self.assertEqual(event.get('delivered_lines'), [1, 2, 3, 4, 5])
        self.assertFalse(self.session.file_read_history['tests/test_hidden.py']['recovered_lines'])

    def test_partial_delivery_retains_only_complete_visible_lines(self):
        self.source('large.py', count=220)
        obs = self.take(path='large.py', start_line=1, end_line=220)
        shown = self.visible()['large.py']
        self.assertLess(len(shown), 220)
        history = self.session.file_read_history['large.py']
        self.assertEqual(history['lines'], shown)
        self.assertEqual(history.get('fetched_lines'), set(range(1, 221)))
        self.assertEqual(obs.read_events[0].get('delivered_lines'), sorted(shown))
        hidden_start = min(set(range(1, 221)) - shown)
        obs = self.take(path='large.py', start_line=hidden_start, end_line=hidden_start + 4)
        self.assertEqual(obs.read_events[0]['kind'], 'pagination')
        self.assertEqual(obs.read_events[0]['new_line_count'], 5)
        self.assertFalse(history['recovered_lines'])

    def test_every_read_slot_is_explicit_even_when_budget_is_zero(self):
        self.source('a.py', count=1)
        self.take(path='a.py')
        for budget in (0, 1, 25, 100):
            with self.subTest(budget=budget):
                rendered = projection._build_merged_read_projection(self.session.steps, global_budget_chars=budget)
                self.assertEqual(set(rendered), {0})
                self.assertLessEqual(sum(map(len, rendered.values())), budget)
                sections = []
                with patch('onecode.kernel.terminal_loop._build_merged_read_projection', return_value=rendered):
                    _append_execution_history(sections, self.session.steps)
                body = '\n'.join(sections)
                self.assertNotIn('VALUE_001', body)

    def test_missing_projection_slot_never_revives_raw_output(self):
        self.source('a.py', count=1)
        self.take(path='a.py')
        sections = []
        with patch('onecode.kernel.terminal_loop._build_merged_read_projection', return_value={}):
            _append_execution_history(sections, self.session.steps)
        self.assertNotIn('VALUE_001', '\n'.join(sections))

    def test_old_batch_has_path_specific_merge_references_and_unique_fragments(self):
        for name in ('a.py', 'b.py', 'c.py'):
            self.source(name, count=6, padding=0)
        self.take(paths=['a.py', 'b.py', 'c.py'], start_line=1, end_line=2)
        self.take(path='a.py', start_line=3, end_line=4)
        self.take(path='b.py', start_line=5, end_line=6)
        rendered = projection._build_merged_read_projection(self.session.steps)
        self.assertIn('a.py', rendered[0])
        self.assertIn('b.py', rendered[0])
        self.assertIn('Turn 2', rendered[0])
        self.assertIn('Turn 3', rendered[0])
        self.assertIn('lines 1-2', rendered[0])
        self.assertEqual(self.visible(rendered), {'a.py': {1, 2, 3, 4}, 'b.py': {1, 2, 5, 6}, 'c.py': {1, 2}})
        counts = {}
        for text in rendered.values():
            for path, section in projection._split_batch_read_sections(text):
                for line in section.splitlines():
                    if projection._NUMBERED_LINE_RE.match(line):
                        counts[path, line] = counts.get((path, line), 0) + 1
        self.assertTrue(all(count == 1 for count in counts.values()))

    def test_mixed_version_batch_keeps_unique_file_and_invalidates_old_page(self):
        (self.ws / 'a.py').write_text('OLD_FIRST = 1\nOLD_TAIL = 2\n')
        (self.ws / 'b.py').write_text('UNIQUE = 3\n')
        self.take(paths=['a.py', 'b.py'], start_line=1, end_line=2)
        (self.ws / 'a.py').write_text('NEW_FIRST = 4\nNEW_TAIL = 5\n')
        self.take(path='a.py', start_line=1, end_line=1)
        rendered = projection._build_merged_read_projection(self.session.steps)
        text = '\n'.join(rendered.values())
        self.assertNotIn('OLD_', text)
        self.assertIn('UNIQUE = 3', text)
        self.assertIn('NEW_FIRST = 4', text)
        self.assertNotIn('NEW_TAIL', text)
        self.assertEqual(self.session.file_read_history['a.py']['lines'], {1})

    def test_confirmed_larger_projection_registers_newly_exposed_old_fetched_lines(self):
        self.source('large.py', count=160)
        self.take(path='large.py', start_line=1, end_line=160)
        history = self.session.file_read_history['large.py']
        before = set(history['lines'])
        self.assertLess(len(before), 160)
        self.session.render_turn_prompt(include_fault_hints=False, global_read_budget_chars=30000)
        self.assertEqual(history['lines'], before)  # Planning is not a delivery receipt.
        acknowledge_prompt(self.session, global_read_budget_chars=30000)
        shown = self.session.file_read_lines['large.py']
        self.assertTrue(shown - before)
        self.assertTrue(shown <= history['lines'])
        self.assertFalse(history['recovered_lines'])

    def _append_budget_eviction(self, batch_id: int) -> None:
        paths = [f'_evict_{batch_id}_{idx}.py' for idx in range(4)]
        for idx, path in enumerate(paths):
            text = ''.join(f'EVICT_{batch_id}_{idx}_{line:03} = {line}  # ' + 'x' * 55 + '\n' for line in range(1, 61))
            (self.ws / path).write_text(text)
        obs = self.take(paths=paths, start_line=1, end_line=60)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        acknowledge_prompt(self.session, global_read_budget_chars=0)

    def test_mixed_pagination_charges_only_previously_delivered_recovered_lines(self):
        self.source('mixed.py', count=20, padding=0)
        self.take(path='mixed.py', start_line=1, end_line=10)
        self._append_budget_eviction(1)
        obs = self.take(path='mixed.py', start_line=1, end_line=11)
        self.assertEqual(obs.read_events[0]['kind'], 'pagination')
        self.assertEqual(obs.read_events[0]['new_line_count'], 1)
        self.assertEqual(self.session.file_read_history['mixed.py']['recovered_lines'], set(range(1, 11)))
        self._append_budget_eviction(2)
        repeat = self.take(path='mixed.py', start_line=1, end_line=10)
        self.assertEqual(repeat.read_events[0]['kind'], 'context_recovery')
        self.assertTrue(repeat.read_events[0]['targeted_recovery'])
        self.assertEqual(repeat.read_events[0]['new_line_count'], 0)
        self.assertEqual(self.session.file_read_history['mixed.py']['recovered_lines'], set(range(1, 11)))

    def test_final_delivery_rejects_truncated_lines_and_wrong_versions(self):
        text = self.source('large.py', count=2)
        obs = self.take(path='large.py', start_line=1, end_line=1)
        version = hashlib.sha256(text.encode()).hexdigest()
        history = self.session.file_read_history['large.py']
        history['lines'].clear()
        history['delivered'] = False
        line = obs.output.splitlines()[1]
        self.assertTrue(callable(getattr(projection, '_record_projected_read_delivery', None)))
        acknowledge_projection(self.session, {0: obs.output.splitlines()[0] + '\n' + line[:25]})
        self.assertFalse(history['lines'])
        history['version'] = 'different-version'
        with patch.object(projection, 'refresh_read_versions', return_value={}):
            acknowledge_projection(self.session, {0: obs.output})
        self.assertFalse(history['lines'])
        history['version'] = version
        acknowledge_projection(self.session, {0: obs.output})
        self.assertEqual(history['lines'], {1})


    def test_shared_line_text_in_an_old_slot_cannot_establish_new_version_delivery(self):
        (self.ws / 'a.py').write_text('SHARED = 1\nOLD = 2\n')
        old = self.take(path='a.py', start_line=1, end_line=2)
        (self.ws / 'a.py').write_text('SHARED = 1\nNEW = 3\n')
        self.take(path='a.py', start_line=1, end_line=2)
        history = self.session.file_read_history['a.py']
        history['lines'].clear()
        history['delivered'] = False
        acknowledge_projection(self.session, {0: old.output})
        self.assertFalse(history['lines'])
        self.assertFalse(self.session.file_read_lines['a.py'])

    def test_stale_error_excerpt_is_invalidated_by_new_content_version(self):
        (self.ws / 'a.py').write_text('OLD = 2\n')
        old = self.take(path='a.py', start_line=1, end_line=1)
        self.session.steps.append(TerminalStep(2, TerminalAction('read_file', path='a.py'),
            TerminalObservation('read_file', 'error', output=old.output, read_events=old.read_events)))
        (self.ws / 'a.py').write_text('NEW = 3\n')
        self.take(path='a.py', start_line=1, end_line=1)
        rendered = projection._build_merged_read_projection(self.session.steps)
        self.assertNotIn('OLD = 2', '\n'.join(rendered.values()))
        self.assertIn('NEW = 3', '\n'.join(rendered.values()))

    def test_visibility_sync_uses_versioned_complete_lines(self):
        self.source('a.py', count=1)
        self.take(path='a.py', start_line=1, end_line=1)
        self.session.file_read_history['a.py']['version'] = 'different-version'
        projection._sync_visible_read_lines(self.session, 'a.py')
        self.assertFalse(self.session.file_read_lines['a.py'])


if __name__ == '__main__':
    unittest.main()

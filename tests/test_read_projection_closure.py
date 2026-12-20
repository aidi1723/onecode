"""Read projection closes classification, delivery, and recovery against real visible lines."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, TerminalSession, TerminalStep,
    _read_file_observation, _reads_since_last_edit,
)
from onecode.kernel.terminal_prompt_projection import (
    _build_merged_read_projection, _NUMBERED_LINE_RE, _prepare_read_history,
    _read_history_summary, _split_batch_read_sections,
)
from tests.read_delivery_harness import acknowledge_prompt


class ReadProjectionClosureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)
        self.session = TerminalSession(self.ws, 'offline projection closure', max_turns=80)

    def source(self, name='m0.py', *, lines=90, padding=25):
        text = ''.join(f'VALUE_{i:03} = {i}  # ' + 'x' * padding + '\n' for i in range(1, lines + 1))
        (self.ws / name).write_text(text)
        return text

    def take(self, **kwargs):
        action = TerminalAction.from_dict({'action_type': 'read_file', **kwargs})
        obs = _read_file_observation(self.session, action)
        self.session.steps.append(TerminalStep(len(self.session.steps) + 1, action, obs))
        acknowledge_prompt(self.session)
        return obs

    def visible(self):
        result = {}
        for text in _build_merged_read_projection(self.session.steps[-8:]).values():
            for path, section in _split_batch_read_sections(text):
                result.setdefault(path, set()).update(
                    int(m.group(1)) for line in section.splitlines() if (m := _NUMBERED_LINE_RE.match(line))
                )
        return result

    def seed_history(self, path, text, recovered=()):
        self.session.file_read_history[path] = {
            'version': hashlib.sha256(text.encode()).hexdigest(),
            'lines': set(range(1, len(text.splitlines()) + 1)), 'recovered_lines': set(recovered),
            'recovered_ranges': set(), 'delivered': True,
        }
        self.session.file_read_lines[path] = set()

    def evict(self):
        seq = getattr(self, '_evict_seq', 0) + 1
        self._evict_seq = seq
        paths = [f'_evict_{seq}_{idx}.py' for idx in range(4)]
        for idx, path in enumerate(paths):
            text = ''.join(f'EVICT_{seq}_{idx}_{line:03d} = {line}  # ' + 'y' * 60 + '\n' for line in range(1, 86))
            (self.ws / path).write_text(text)
        obs = self.take(paths=paths, start_line=1, end_line=85)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        # Force a confirmed eviction independently of the file-allocation policy.
        acknowledge_prompt(self.session, global_read_budget_chars=0)

    def test_partial_range_marker_does_not_veto_unrecovered_lines(self):
        text = self.source()
        self.seed_history('m0.py', text, range(1, 41))
        entry = self.session.file_read_history['m0.py']
        entry['recovered_ranges'].add((1, 90))
        read = _prepare_read_history(self.session, self.ws / 'm0.py', set(range(1, 91)), entry['version'])
        self.assertEqual(read['kind'], 'context_recovery')
        obs = self.take(path='m0.py', start_line=1, end_line=90)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        self.assertEqual(entry['recovered_lines'], set(range(1, 91)))

    def test_used_recovery_accounting_does_not_suppress_missing_batch_neighbors(self):
        for name in ('m1.py', 'm2.py', 'm0.py'):
            text = self.source(name, padding=80)
            self.seed_history(name, text, range(1, 41) if name == 'm0.py' else range(1, 91))
        self.session.file_redundant_reads.update({'m1.py': 2, 'm2.py': 2})
        obs = self.take(paths=['m1.py', 'm2.py', 'm0.py'], start_line=1, end_line=90)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        events = {e['path']: e for e in obs.read_events}
        self.assertEqual(events['m0.py']['kind'], 'context_recovery')
        self.assertEqual(events['m1.py']['kind'], 'context_recovery')
        self.assertEqual(events['m2.py']['kind'], 'context_recovery')
        self.assertTrue(events['m1.py']['delivered'])
        self.assertTrue(events['m2.py']['delivered'])
        self.assertIn('## m1.py', obs.output)
        self.assertTrue(all(event['new_line_count'] == 0 for event in events.values()))
        self.assertGreater(len(self.session.file_read_history['m0.py']['recovered_lines']), 40)

    def test_overlap_page_is_progress_but_identical_page_is_rejected(self):
        self.source()
        self.take(path='m0.py', start_line=1, end_line=40)
        page = self.take(path='m0.py', start_line=1, end_line=80)
        self.assertEqual(page.status, 'ok', page.stderr)
        self.assertEqual(page.read_events[0]['new_line_count'], 40)
        self.assertEqual(self.take(path='m0.py', start_line=1, end_line=80).reason, 'repeated_read')

    def test_empty_and_out_of_range_do_not_create_history_or_progress(self):
        self.source()
        (self.ws / 'empty.py').write_text('')
        for _ in range(2):
            for path, start, reason in [('m0.py', 135, 'range_out_of_bounds'), ('empty.py', 1, 'empty_file')]:
                obs = self.take(path=path, start_line=start, end_line=186)
                self.assertEqual(obs.reason, reason)
        self.assertFalse(self.session.file_read_history)
        self.assertFalse(self.session.file_redundant_reads)
        self.assertEqual(self.session.consecutive_read_stalls, 0)
        self.assertEqual(_reads_since_last_edit(self.session)[0], 0)

    def test_batch_empty_item_keeps_valid_source_and_explicit_failure(self):
        self.source()
        (self.ws / 'empty.py').write_text('')
        obs = self.take(paths=['empty.py', 'm0.py'], start_line=1, end_line=90)
        self.assertEqual(obs.status, 'ok')
        events = {e['path']: e for e in obs.read_events}
        self.assertEqual(events['empty.py'].get('reason'), 'empty_file')
        self.assertFalse(events['empty.py']['delivered'])
        self.assertNotIn('empty.py', self.session.file_read_history)
        self.assertEqual(self.visible()['m0.py'], set(range(1, 91)))

    def test_merge_happens_before_clipping_and_new_line_reaches_next_prompt(self):
        self.source(lines=120, padding=62)
        self.take(path='m0.py', start_line=1, end_line=100)
        delivered_before = set(self.session.file_read_history['m0.py']['lines'])
        obs = self.take(path='m0.py', start_line=1, end_line=101)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        self.assertEqual(obs.read_events[0]['new_line_count'], len(self.visible()['m0.py'] - delivered_before))
        self.assertEqual(obs.read_events[0]['fetched_new_line_count'], 1)
        self.assertIn(101, self.visible()['m0.py'])
        self.assertIn('VALUE_101', self.session.render_turn_prompt(include_fault_hints=False))

    def test_unrenderable_new_line_is_not_progress_or_repetition(self):
        (self.ws / 'giant.py').write_text('GIANT = "' + 'x' * 20000 + '"\n')
        obs = self.take(path='giant.py', start_line=1, end_line=1)
        self.assertEqual(obs.reason, 'read_projection_limited')
        self.assertEqual(obs.read_events[0]['new_line_count'], 0)
        self.assertEqual(self.session.file_read_history['giant.py']['lines'], set())
        self.assertEqual(self.session.file_read_history['giant.py']['fetched_lines'], {1})
        self.assertFalse(self.session.file_read_history['giant.py']['delivered'])
        self.assertFalse(self.visible().get('giant.py'))
        self.assertFalse(self.session.file_redundant_reads)
        self.assertEqual(_reads_since_last_edit(self.session)[0], 0)

    def test_all_latest_batch_respects_global_budget_and_recovery_charges_visible_only(self):
        for index in range(4):
            name = f'm{index}.py'
            text = self.source(name, lines=150, padding=90)
            self.seed_history(name, text)
        obs = self.take(paths=[f'm{i}.py' for i in range(4)], start_line=1, end_line=150)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        projection = _build_merged_read_projection(self.session.steps[-8:])
        self.assertLessEqual(sum(map(len, projection.values())), 15500)
        visible = self.visible()
        for event in obs.read_events:
            self.assertEqual(self.session.file_read_history[event['path']]['recovered_lines'], visible.get(event['path'], set()))
        for budget in (0, 25, 100, 500, 1500, 15500):
            with self.subTest(budget=budget):
                bounded = _build_merged_read_projection(self.session.steps[-8:], global_budget_chars=budget)
                self.assertLessEqual(sum(map(len, bounded.values())), budget)

    def test_latest_three_files_are_full_when_budget_allows(self):
        for index in range(3):
            self.source(f'm{index}.py')
        self.take(paths=[f'm{i}.py' for i in range(3)], start_line=1, end_line=90)
        self.assertEqual({k: len(v) for k, v in self.visible().items()}, {f'm{i}.py': 90 for i in range(3)})

    def test_repeated_eviction_preserves_recovery_facts_without_new_coverage(self):
        self.source()
        self.take(path='m0.py', start_line=1, end_line=90)
        self.evict()
        self.assertEqual(self.take(path='m0.py', start_line=1, end_line=90).read_events[0]['kind'], 'context_recovery')
        self.evict()
        obs1 = self.take(path='m0.py', start_line=1, end_line=90)
        self.assertEqual(obs1.read_events[0]['kind'], 'context_recovery')
        self.assertEqual(obs1.read_events[0]['new_line_count'], 0)
        self.evict()
        obs2 = self.take(path='m0.py', start_line=1, end_line=90)
        self.assertEqual(obs2.read_events[0]['kind'], 'context_recovery')
        self.assertEqual(obs2.read_events[0]['new_line_count'], 0)
        self.assertEqual(self.session.file_read_history['m0.py']['lines'], set(range(1, 91)))

    def test_partial_visible_summary_supplements_only_missing_read_proven_signatures(self):
        text = 'def shown(a):\n    return a\n' + '\n'.join(f'PAD_{i} = 1' for i in range(100)) + '\ndef hidden(b):\n    return b\n'
        (self.ws / 'm0.py').write_text(text)
        self.seed_history('m0.py', text)
        obs = TerminalObservation('read_file', 'ok', output='## m0.py (lines 1-2 of 104)\n   1 | def shown(a):\n   2 |     return a',
                                  read_events=({'path': 'm0.py', 'content_sha256': hashlib.sha256(text.encode()).hexdigest()},))
        self.session.steps.append(TerminalStep(1, TerminalAction('read_file', path='m0.py', start_line=1, end_line=2), obs))
        with patch.dict(os.environ, {'ONECODE_SEMANTIC_SUMMARY': '1'}):
            summary = _read_history_summary(self.session)
        self.assertIn('def hidden(b):', summary)
        self.assertNotIn('def shown(a):', summary)


    def test_partial_visible_signature_is_not_duplicated_when_body_is_missing(self):
        text = 'def shown(a):\n    return a\n\ndef hidden(b):\n    return b\n'
        (self.ws / 'm0.py').write_text(text)
        self.seed_history('m0.py', text)
        obs = TerminalObservation('read_file', 'ok', output='## m0.py (lines 1-1 of 5)\n   1 | def shown(a):',
                                  read_events=({'path': 'm0.py', 'content_sha256': hashlib.sha256(text.encode()).hexdigest()},))
        self.session.steps.append(TerminalStep(1, TerminalAction('read_file', path='m0.py'), obs))
        with patch.dict(os.environ, {'ONECODE_SEMANTIC_SUMMARY': '1'}):
            summary = _read_history_summary(self.session)
        self.assertIn('def hidden(b):', summary)
        self.assertNotIn('def shown(a):', summary)

    def test_error_projection_does_not_count_a_partially_clipped_source_line(self):
        prefix = '   1 | GIANT = '
        output = '## giant.py (lines 1-1 of 1)\n' + prefix + 'x' * 20000
        self.session.steps.append(TerminalStep(1, TerminalAction('read_file', path='giant.py'),
                                               TerminalObservation('read_file', 'error', output=output)))
        self.assertFalse(self.visible().get('giant.py'))


    def test_structural_projection_keeps_only_complete_numbered_lines(self):
        from onecode.kernel.terminal_prompt_projection import _render_structural_read_overview
        text = '## giant.py (lines 1-1 of 1)\n   1 | GIANT = ' + 'x' * 20000
        rendered = _render_structural_read_overview(text, limit=2200)
        self.assertLessEqual(len(rendered), 2200)
        self.assertFalse(any(_NUMBERED_LINE_RE.match(line) for line in rendered.splitlines()))

    def test_partly_visible_multiline_signature_is_supplemented(self):
        text = 'def shown(\n    a: int,\n):\n    return a\n'
        (self.ws / 'm0.py').write_text(text)
        self.seed_history('m0.py', text)
        self.session.steps.append(TerminalStep(1, TerminalAction('read_file', path='m0.py'),
            TerminalObservation('read_file', 'ok', output='## m0.py (lines 1-1 of 4)\n   1 | def shown(')))
        with patch.dict(os.environ, {'ONECODE_SEMANTIC_SUMMARY': '1'}):
            self.assertIn('def shown(a: int):', _read_history_summary(self.session))


    def test_noop_patch_does_not_reset_reads_since_last_edit(self):
        self.source()
        self.take(path='m0.py', start_line=1, end_line=20)
        self.take(path='m0.py', start_line=21, end_line=40)
        noop = TerminalObservation('patch', 'ok', changed_paths=())
        self.session.steps.append(TerminalStep(3, TerminalAction('patch', path='m0.py'), noop))
        self.assertEqual(_reads_since_last_edit(self.session), (2, False))

    def test_failed_command_real_mutation_is_last_physical_edit(self):
        self.source()
        self.take(path='m0.py', start_line=1, end_line=20)
        changed = TerminalObservation('command', 'error', exit_code=1, changed_paths=('m0.py',))
        self.session.steps.append(TerminalStep(2, TerminalAction('command', command=('python3', '-c', 'pass')), changed))
        self.take(path='m0.py', start_line=21, end_line=40)
        self.assertEqual(_reads_since_last_edit(self.session), (1, True))


    def test_never_visible_line_stays_projection_limited_without_repeat_penalties(self):
        (self.ws / 'giant.py').write_text('GIANT = "' + 'x' * 20000 + '"\n')
        for _ in range(4):
            obs = self.take(path='giant.py', start_line=1, end_line=1)
            self.assertEqual(obs.reason, 'read_projection_limited')
            self.assertEqual(obs.read_events[0]['kind'], 'projection_limited')
            self.assertEqual(obs.read_events[0]['new_line_count'], 0)
        self.assertFalse(self.session.file_redundant_reads)
        self.assertEqual(self.session.consecutive_read_stalls, 0)
        self.assertEqual(len(self.session.steps), 4)

    def test_noop_patch_does_not_supersede_visible_source(self):
        self.source()
        self.take(path='m0.py', start_line=1, end_line=20)
        self.session.steps.append(TerminalStep(2, TerminalAction('patch', path='m0.py'),
                                               TerminalObservation('patch', 'ok', changed_paths=())))
        self.assertEqual(self.visible().get('m0.py', set()), set(range(1, 21)))


    def test_recovery_turns_do_not_reach_exploration_gate_but_repeat_is_rejected(self):
        self.source()
        first = self.take(path='m0.py', start_line=1, end_line=90)
        for kind in ('context_recovery', 'repair_recovery', 'same_version_repeat') * 2:
            event = {**first.read_events[0], 'kind': kind, 'new_line_count': 0}
            self.session.steps.append(TerminalStep(len(self.session.steps) + 1,
                TerminalAction('read_file', path='m0.py', start_line=1, end_line=90),
                TerminalObservation('read_file', 'ok', output=first.output, read_events=(event,))))
        self.assertEqual(_reads_since_last_edit(self.session), (1, False))
        self.assertEqual(len(self.session.steps), 7)
        repeated = self.take(path='m0.py', start_line=1, end_line=90)
        self.assertEqual(repeated.reason, 'repeated_read')
        self.assertEqual(self.take(path='m0.py', start_line=1, end_line=90).reason, 'stagnation_loop')
        self.assertEqual(len(self.session.steps), 9)

    def test_mixed_new_and_recovery_turn_counts_once_only_if_new_is_delivered(self):
        for delivered in (False, True):
            self.session.steps.append(TerminalStep(len(self.session.steps) + 1,
                TerminalAction('read_file', path='m0.py'),
                TerminalObservation('read_file', 'ok', read_events=(
                    {'kind': 'context_recovery', 'delivered': True, 'new_line_count': 0},
                    {'kind': 'pagination', 'delivered': delivered, 'new_line_count': 1},
                ))))
        self.assertEqual(_reads_since_last_edit(self.session), (1, False))


if __name__ == '__main__':
    unittest.main()

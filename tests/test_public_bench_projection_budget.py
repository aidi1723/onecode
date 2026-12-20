"""Budgeted read projection preserves fetched evidence without renewing recovery."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, TerminalSession, TerminalStep, _read_file_observation,
)
from onecode.kernel.terminal_prompt_projection import (
    _build_merged_read_projection, _format_merged_file_excerpt, _NUMBERED_LINE_RE,
    _render_read_slot_content,
    _verified_projected_read_lines,
)
from tests.read_delivery_harness import acknowledge_prompt, acknowledge_projection, AcknowledgedTerminalSession
from onecode.kernel.terminal_read_effort import READ_EFFORT_LIMIT, record_confirmed_read_coverage


class PublicBenchProjectionBudgetTests(unittest.TestCase):
    maxDiff = 1200

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)
        self.session = TerminalSession(self.ws, 'offline synthetic read budget', max_turns=80)

    @staticmethod
    def excerpt(path, count, width=34, start=1, end=None):
        end = count if end is None else end
        body = {n: f'{n:4d} | ' + f'VALUE_{n:03d} = {n:03d} # '.ljust(width, 'x')
                for n in range(start, end + 1)}
        return f'## {path} (lines {start}-{end} of {count})\n' + '\n'.join(body.values())

    def step(self, excerpts, *, version='version-1', status='ok'):
        paths = [path for path, _ in excerpts]
        step = TerminalStep(len(self.session.steps) + 1,
                            TerminalAction('read_file', path=paths[0] if len(paths) == 1 else '',
                                           paths=tuple(paths) if len(paths) > 1 else ()),
                            TerminalObservation('read_file', status, output='\n\n'.join(text for _, text in excerpts),
                                                read_events=tuple({'path': path, 'content_sha256': version}
                                                                  for path in paths)))
        self.session.steps.append(step)
        return step

    def evict(self, count=8):
        for _ in range(count):
            self.session.steps.append(TerminalStep(
                len(self.session.steps) + 1, TerminalAction('locate_symbol', path='offline'),
                TerminalObservation('locate_symbol', 'ok', output='fixture'),
            ))

    def visible(self, projection=None):
        recent = self.session.steps[-8:]
        if projection is None:
            projection = _build_merged_read_projection(recent)
        return _verified_projected_read_lines(recent, projection)

    def take(self, **kwargs):
        action = TerminalAction.from_dict({'action_type': 'read_file', **kwargs})
        obs = _read_file_observation(self.session, action)
        self.session.steps.append(TerminalStep(len(self.session.steps) + 1, action, obs))
        acknowledge_prompt(self.session)
        return obs

    def test_eight_files_330_lines_fit_without_initial_short_or_long_downgrade(self):
        shapes = [('DESIGN.md', 5, 89), ('__init__.py', 1, 57), ('emitter.py', 41, 31),
                  ('events.py', 46, 34), ('gc.py', 44, 43), ('merger.py', 32, 39),
                  ('sessions.py', 87, 34), ('types.py', 74, 22)]
        for prefix in ('app/', 'tests/test_'):
            with self.subTest(prefix=prefix):
                self.session.steps.clear()
                excerpts = [(prefix + name, self.excerpt(prefix + name, count, width))
                            for name, count, width in shapes]
                expected_chars = sum(len(text) for _, text in excerpts) + 12
                self.assertGreater(expected_chars, 13500)
                self.assertLess(expected_chars, 15000)
                self.step(excerpts[:4])
                self.step(excerpts[4:])
                self.evict(1)  # The latest action need not itself be a read.
                projection = _build_merged_read_projection(self.session.steps[-8:])
                self.assertLessEqual(sum(map(len, projection.values())), 15500)
                for path, text in excerpts:
                    self.assertIn(text, '\n\n'.join(projection.values()), path)
                self.assertEqual(sum(map(len, self.visible(projection).values())), 330)

    def test_large_latest_batch_has_explicit_omission_and_stable_hard_limit(self):
        paths = [f'large{i}.py' for i in range(4)]
        self.step([(path, self.excerpt(path, 120, 72)) for path in paths])
        for budget in (0, 25, 100, 500, 1500, 15500):
            with self.subTest(budget=budget):
                first = _build_merged_read_projection(self.session.steps[-8:], global_budget_chars=budget)
                second = _build_merged_read_projection(self.session.steps[-8:], global_budget_chars=budget)
                self.assertEqual(first, second)
                self.assertLessEqual(sum(map(len, first.values())), budget)
                for nums in self.visible(first).values():
                    self.assertTrue(nums.issubset(set(range(1, 121))))
        projection = _build_merged_read_projection(self.session.steps[-8:])
        text = '\n'.join(projection.values())
        self.assertIn(paths[-1], text)
        self.assertTrue('omitted' in text or 'truncated' in text)
        self.assertNotIn('call read_file', text)
        self.assertLess(sum(map(len, self.visible(projection).values())), 480)

    def test_single_file_uses_global_capacity_with_complete_lines_and_short_marker(self):
        text = self.excerpt('large.py', 150, 72)
        self.step([('large.py', text)])
        projection = _build_merged_read_projection(self.session.steps[-8:])
        rendered = '\n'.join(projection.values())
        self.assertLessEqual(len(rendered), 15500)
        nums = self.visible(projection)[('large.py', 'version-1')]
        self.assertGreater(len(nums), 0)
        self.assertEqual(nums, set(range(1, 151)))
        self.assertIn('[all fetched]', rendered)
        self.assertNotIn('only if read history permits', rendered)
        self.assertNotIn('call read_file', rendered)
        original_lines = text.splitlines()
        self.assertTrue(all(line in original_lines for line in rendered.splitlines()
                            if _NUMBERED_LINE_RE.match(line)))

    def test_legacy_and_merged_truncation_do_not_promise_recovery(self):
        rendered = _render_read_slot_content(self.excerpt('large.py', 150, 72),
                                             is_latest=True, in_full=True, in_struct=False)
        merged = _format_merged_file_excerpt('part.py', {1: '   1 | first = 1'}, 10,
                                             last_slice_clipped=True)
        for text in (rendered, merged):
            with self.subTest(text=text[-160:]):
                self.assertNotIn('call read_file', text)
                self.assertIn('only if read history permits', text)

    def test_window_eviction_and_repeat_without_body_do_not_invent_delivery(self):
        self.step([('old.py', self.excerpt('old.py', 12))])
        self.evict()
        self.step([('old.py', '')], status='rejected')
        self.assertFalse(self.visible())
        self.assertNotIn('VALUE_001', '\n'.join(_build_merged_read_projection(self.session.steps[-8:]).values()))

    def test_new_version_and_partial_slices_do_not_resurrect_old_lines(self):
        self.step([('part.py', self.excerpt('part.py', 20))], version='old')
        self.step([('part.py', self.excerpt('part.py', 20, start=7, end=10))], version='new')
        self.step([('part.py', self.excerpt('part.py', 20, start=15, end=17))], version='new')
        self.assertEqual(self.visible(), {('part.py', 'new'): {7, 8, 9, 10, 15, 16, 17}})

    def evict_by_budget(self, tag='b'):
        paths = []
        for batch_idx in range(3):
            batch_paths = [f'_evict_{tag}_{batch_idx}_{idx}.py' for idx in range(4)]
            for p_idx, path in enumerate(batch_paths):
                content = ''.join(
                    f'FILL_{batch_idx}_{p_idx}_{line:03d} = {line}  # ' + 'x' * 100 + '\n'
                    for line in range(1, 25)
                )
                (self.ws / path).write_text(content)
            obs = self.take(paths=batch_paths, start_line=1, end_line=24)
            self.assertEqual(obs.status, 'ok', obs.stderr)
            paths.extend(batch_paths)
        acknowledge_prompt(self.session, global_read_budget_chars=0)
        return paths

    def test_repeated_eviction_preserves_recovery_facts_and_exhausts_independent_cost(self):
        source = '\n'.join(f'VALUE_{n:03d} = {n:03d} # ' + 'x' * 150 for n in range(1, 151)) + '\n'
        (self.ws / 'large.py').write_text(source)
        version = hashlib.sha256(source.encode()).hexdigest()
        self.session.file_read_history['large.py'] = {
            'version': version, 'lines': set(range(1, 151)), 'recovered_lines': set(),
            'recovered_ranges': set(), 'targeted_recovered_lines': set(), 'delivered': True,
        }
        # The fixture represents earlier confirmed full delivery, not a fetch.
        record_confirmed_read_coverage(self.session, {('large.py', version): set(range(1, 151))})
        obs = self.take(path='large.py', start_line=1, end_line=150)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        visible = self.visible()[('large.py', version)]
        history = self.session.file_read_history['large.py']
        self.assertEqual(history['recovered_lines'], visible)
        self.assertLess(len(visible), 150)
        acknowledge_projection(self.session, _build_merged_read_projection(self.session.steps))
        lo, hi = min(visible), min(visible) + 4
        # Pure budget eviction does not create new coverage, unlike reading
        # newly generated filler files on every cycle.
        for _ in range(READ_EFFORT_LIMIT - 1):
            acknowledge_prompt(self.session, global_read_budget_chars=0)
            recovered = self.take(path='large.py', start_line=lo, end_line=hi)
            self.assertEqual(recovered.status, 'ok', recovered.stderr)
            self.assertEqual(recovered.read_events[0]['kind'], 'context_recovery')
            self.assertEqual(recovered.read_events[0]['missing_line_ranges'], [[lo, hi]])
            self.assertEqual(recovered.read_events[0]['new_line_count'], 0)
            self.assertTrue(recovered.read_events[0]['targeted_recovery'])
            self.assertEqual(history['targeted_recovered_lines'], set(range(lo, hi + 1)))
        acknowledge_prompt(self.session, global_read_budget_chars=0)
        denied = self.take(path='large.py', start_line=lo, end_line=hi)
        self.assertEqual(denied.reason, 'exploration_budget_exhausted')
        self.assertEqual(denied.read_events[0]['kind'], 'context_recovery')
        self.assertEqual(denied.read_events[0]['read_effort']['total_cost'], READ_EFFORT_LIMIT + 1)
        self.assertFalse(denied.read_events[0]['delivered'])
        full_proj = _build_merged_read_projection(
            self.session.steps,
            history_window_start=max(0, len(self.session.steps) - 8),
        )
        # Fairness may keep a carried line from an earlier acknowledged read;
        # it does not turn the rejected action into delivered recovery.
        self.assertTrue(_verified_projected_read_lines(self.session.steps, full_proj).get(('large.py', version), set())
                        <= history['lines'])
        self.assertFalse(denied.read_events[0]['delivered_lines'])

    def test_unmodified_small_working_set_survives_past_history_window(self):
        app_dir = self.ws / 'app'
        app_dir.mkdir()
        files = {
            'app/DESIGN.md': '# Session Window Design\n' + 'Rule 1\n' * 4,
            'app/__init__.py': '__all__ = ["types"]\n',
            'app/types.py': ''.join(f'FIELD_{i:02d} = {i}\n' for i in range(1, 75)),
            'app/events.py': ''.join(f'EVENT_{i:02d} = {i}\n' for i in range(1, 47)),
            'app/gc.py': ''.join(f'GC_{i:02d} = {i}\n' for i in range(1, 45)),
            'app/merger.py': ''.join(f'MERGE_{i:02d} = {i}\n' for i in range(1, 33)),
            'app/emitter.py': ''.join(f'EMIT_{i:02d} = {i}\n' for i in range(1, 42)),
            'app/sessions.py': ''.join(f'SESS_{i:02d} = {i}\n' for i in range(1, 88)),
        }
        for rel, body in files.items():
            (self.ws / rel).write_text(body)

        sess = AcknowledgedTerminalSession(self.ws, 'fix session window bugs', max_turns=30, approval_mode='scoped_auto')
        self.assertEqual(sess.execute_action(TerminalAction(
            'read_file', paths=['app/DESIGN.md', 'app/types.py', 'app/sessions.py', 'app/events.py'],
            start_line=1, end_line=120,
        )).status, 'ok')
        self.assertEqual(sess.execute_action(TerminalAction(
            'read_file', paths=['app/emitter.py', 'app/gc.py', 'app/merger.py', 'app/__init__.py'],
            start_line=1, end_line=120,
        )).status, 'ok')
        # Patch events.py and sessions.py so pre-patch reads must be invalidated cleanly.
        self.assertEqual(sess.execute_action(TerminalAction(
            'patch', path='app/events.py', search_block='EVENT_01 = 1', replace_block='EVENT_01 = 999',
        )).status, 'ok')
        self.assertEqual(sess.execute_action(TerminalAction(
            'patch', path='app/sessions.py', search_block='SESS_01 = 1', replace_block='SESS_01 = 999',
        )).status, 'ok')
        # Push initial reads well outside the 8-turn execution history window via distinct locate_symbol calls.
        for idx in range(1, 17):
            sym_step = TerminalStep(
                len(sess.steps) + 1,
                TerminalAction('locate_symbol', path=f'FIELD_{idx:02d}'),
                TerminalObservation('locate_symbol', 'ok', output=f'app/types.py:{idx}: FIELD_{idx:02d} = {idx}'),
            )
            sess.steps.append(sym_step)
        prompt = acknowledge_prompt(sess)
        self.assertIn('Carried Read Files', prompt)
        self.assertIn('app/types.py', prompt)
        self.assertIn('FIELD_74 = 74', prompt)
        self.assertIn('app/DESIGN.md', prompt)
        self.assertIn('Rule 1', prompt)
        self.assertNotIn('EVENT_01 = 1', prompt)
        self.assertNotIn('SESS_01 = 1', prompt)
        self.assertEqual(sess.file_read_lines['app/types.py'], set(range(1, 75)))
        self.assertEqual(sess.file_read_lines['app/DESIGN.md'], set(range(1, 6)))
        # Deliberate repeated reads of an already-visible carried file still trigger stagnation_loop.
        r1 = sess.execute_action(TerminalAction('read_file', path='app/types.py', start_line=1, end_line=74))
        self.assertEqual(r1.status, 'ok')
        r2 = sess.execute_action(TerminalAction('read_file', path='app/types.py', start_line=1, end_line=74))
        self.assertEqual(r2.reason, 'repeated_read')
        r3 = sess.execute_action(TerminalAction('read_file', path='app/types.py', start_line=1, end_line=74))
        self.assertEqual(r3.reason, 'stagnation_loop')


if __name__ == '__main__':
    unittest.main()

"""P5b: per-file batch read ranges, 12-hunk atomic multi-patch, and post-failure read-loop warnings."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_dependencies import PinPolicy, capture_dependencies
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    TerminalStep,
)
from onecode.kernel.terminal_prompt_projection import _status_directive
from onecode.kernel.terminal_source_view import capture_source_view
from tests.test_batch1_failure_identity import command_step, run_record


class P5bToolErgonomicsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'short.py').write_text(
            ''.join(f'SHORT_{i} = {i}\n' for i in range(1, 11)), encoding='utf-8'
        )
        (self.root / 'mid.py').write_text(
            ''.join(f'MID_{i} = {i}\n' for i in range(1, 51)), encoding='utf-8'
        )
        (self.root / 'long.py').write_text(
            ''.join(f'LONG_{i} = {i}\n' for i in range(1, 121)), encoding='utf-8'
        )
        (self.root / 'extra.py').write_text(
            ''.join(f'EXTRA_{i} = {i}\n' for i in range(1, 21)), encoding='utf-8'
        )
        env = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0'})
        env.start()
        self.addCleanup(env.stop)

    def test_batch_read_file_supports_per_file_ranges_and_mixed_items(self):
        session = TerminalSession(self.root, 'Inspect multi-length files', max_turns=15, auto_approved_for_eval=True)
        payload = {
            'action_type': 'read_file',
            'paths': [
                {'path': 'short.py', 'start_line': 1, 'end_line': 10},
                {'path': 'mid.py', 'start_line': 20, 'end_line': 35},
                {'path': 'long.py', 'start_line': 90, 'end_line': 115},
            ],
            'explanation': 'Inspect distinct line slices',
        }
        action = TerminalAction.from_dict(payload)
        self.assertEqual(action.action_type, 'read_file')
        self.assertEqual(action.paths, ('short.py', 'mid.py', 'long.py'))
        self.assertEqual(len(action.read_ranges), 3)
        self.assertEqual(TerminalAction.from_dict(action.to_dict()), action)

        obs = session.execute_action(action)
        self.assertEqual(obs.status, 'ok', obs.stderr)
        self.assertNotIn('range_out_of_bounds', obs.stderr or '')
        self.assertIn('SHORT_10 = 10', obs.output)
        self.assertIn('MID_20 = 20', obs.output)
        self.assertIn('MID_35 = 35', obs.output)
        self.assertIn('LONG_90 = 90', obs.output)
        self.assertIn('LONG_115 = 115', obs.output)
        self.assertNotIn('LONG_1 = 1', obs.output)
        events = {e['path']: (e['start_line'], e['end_line']) for e in obs.read_events}
        self.assertEqual(events, {
            'short.py': (1, 10),
            'mid.py': (20, 35),
            'long.py': (90, 115),
        })

        # Mixed string + dict items inherit top-level start_line/end_line only for strings
        mixed = TerminalAction.from_dict({
            'action_type': 'read_file',
            'paths': ['short.py', {'path': 'long.py', 'start_line': 90, 'end_line': 105}],
            'start_line': 1,
            'end_line': 8,
        })
        self.assertEqual(mixed.paths, ('short.py', 'long.py'))
        obs_mixed = session.execute_action(mixed)
        self.assertEqual(obs_mixed.status, 'ok', obs_mixed.stderr)
        mixed_events = {e['path']: (e.get('start_line'), e.get('end_line')) for e in obs_mixed.read_events}
        self.assertEqual(mixed_events['short.py'], (1, 8))
        self.assertEqual(mixed_events['long.py'], (90, 105))

        # Single-item object list populates start_line/end_line cleanly
        single_obj = TerminalAction.from_dict({
            'action_type': 'read_file',
            'paths': [{'path': 'long.py', 'start_line': 90, 'end_line': 105}],
        })
        self.assertEqual(single_obj.path, 'long.py')
        self.assertEqual((single_obj.start_line, single_obj.end_line), (90, 105))

        # Reject invalid per-file objects
        for bad in (
            {'action_type': 'read_file', 'paths': [{'path': 'short.py', 'start_line': 5, 'end_line': 2}]},
            {'action_type': 'read_file', 'paths': [{'path': 'short.py', 'start_line': 0, 'end_line': 5}]},
            {'action_type': 'read_file', 'paths': [{'path': 'short.py', 'start_line': True, 'end_line': 5}]},
            {'action_type': 'read_file', 'paths': [{'path': '', 'start_line': 1, 'end_line': 5}]},
            {'action_type': 'read_file', 'paths': ['short.py', 'mid.py', 'long.py', 'extra.py', 'a.py']},
        ):
            self.assertEqual(TerminalAction.from_dict(bad).action_type, 'invalid_action', bad)

        # PathGuard still blocks escaping paths inside per-file range objects
        escape = TerminalAction.from_dict({
            'action_type': 'read_file',
            'paths': ['short.py', {'path': '../secret.py', 'start_line': 1, 'end_line': 5}],
        })
        obs_escape = session.execute_action(escape)
        self.assertEqual(obs_escape.status, 'blocked')
        self.assertEqual(obs_escape.reason, 'sensitive_read_denied')

    def test_per_file_narrow_batch_read_qualifies_for_local_dependency_pin_without_broad_leak(self):
        session = TerminalSession(self.root, 'Inspect with pin policy', max_turns=15, auto_approved_for_eval=True)
        session.context_pin_policy = PinPolicy(4096)

        batch = TerminalAction.from_dict({
            'action_type': 'read_file',
            'paths': [
                {'path': 'mid.py', 'start_line': 20, 'end_line': 30},
                {'path': 'long.py', 'start_line': 1, 'end_line': 80},
                {'path': 'short.py', 'start_line': 5, 'end_line': 500},
            ],
        })
        self.assertEqual(session.execute_action(batch).status, 'ok')
        # Add another focus read so the previous batch becomes pin-eligible historical context
        self.assertEqual(session.execute_action(TerminalAction('read_file', path='extra.py', start_line=1, end_line=10)).status, 'ok')

        source = capture_source_view(session.steps)
        deps = capture_dependencies(session, source)
        dep_paths = {(d.path, tuple(sorted(d.lines))) for d in deps.dependencies}
        self.assertIn(('mid.py', tuple(range(20, 31))), dep_paths)
        self.assertNotIn('long.py', {d.path for d in deps.dependencies})
        self.assertNotIn('short.py', {d.path for d in deps.dependencies})

    def test_atomic_multi_patch_allows_up_to_12_hunks_and_rolls_back_atomically_on_10th(self):
        session = TerminalSession(self.root, 'Patch four files atomically', max_turns=15, auto_approved_for_eval=True)
        hunks_10 = [
            {'path': 'short.py', 'search_block': 'SHORT_1 = 1', 'replace_block': 'SHORT_1 = 101'},
            {'path': 'short.py', 'search_block': 'SHORT_2 = 2', 'replace_block': 'SHORT_2 = 102'},
            {'path': 'mid.py', 'search_block': 'MID_1 = 1', 'replace_block': 'MID_1 = 201'},
            {'path': 'mid.py', 'search_block': 'MID_2 = 2', 'replace_block': 'MID_2 = 202'},
            {'path': 'mid.py', 'search_block': 'MID_3 = 3', 'replace_block': 'MID_3 = 203'},
            {'path': 'long.py', 'search_block': 'LONG_1 = 1', 'replace_block': 'LONG_1 = 301'},
            {'path': 'long.py', 'search_block': 'LONG_2 = 2', 'replace_block': 'LONG_2 = 302'},
            {'path': 'long.py', 'search_block': 'LONG_3 = 3', 'replace_block': 'LONG_3 = 303'},
            {'path': 'extra.py', 'search_block': 'EXTRA_1 = 1', 'replace_block': 'EXTRA_1 = 401'},
            {'path': 'extra.py', 'search_block': 'EXTRA_2 = 2', 'replace_block': 'EXTRA_2 = 402'},
        ]
        act_10 = TerminalAction.from_dict({'action_type': 'patch', 'patches': hunks_10})
        self.assertEqual(act_10.action_type, 'patch')
        self.assertEqual(len(act_10.patches), 10)
        obs_10 = session.execute_action(act_10)
        self.assertEqual(obs_10.status, 'ok', obs_10.stderr)
        self.assertIn('SHORT_1 = 101', (self.root / 'short.py').read_text())
        self.assertIn('MID_3 = 203', (self.root / 'mid.py').read_text())
        self.assertIn('LONG_3 = 303', (self.root / 'long.py').read_text())
        self.assertIn('EXTRA_2 = 402', (self.root / 'extra.py').read_text())

        # 12 hunks succeed; 13 rejected
        hunks_12 = [
            {'path': 'long.py', 'search_block': f'LONG_{i} = {i}', 'replace_block': f'LONG_{i} = {500 + i}'}
            for i in range(10, 22)
        ]
        act_12 = TerminalAction.from_dict({'action_type': 'patch', 'patches': hunks_12})
        self.assertEqual(act_12.action_type, 'patch')
        self.assertEqual(session.execute_action(act_12).status, 'ok')

        hunks_13 = [
            {'path': 'long.py', 'search_block': f'LONG_{i} = {i}', 'replace_block': f'LONG_{i} = {600 + i}'}
            for i in range(30, 43)
        ]
        act_13 = TerminalAction.from_dict({'action_type': 'patch', 'patches': hunks_13})
        self.assertEqual(act_13.action_type, 'invalid_action')
        self.assertIn('1 to 12', act_13.validation_error)

        # Atomic rollback when 10th hunk fails
        before_short = (self.root / 'short.py').read_text()
        before_extra = (self.root / 'extra.py').read_text()
        failing_10 = [
            {'path': 'short.py', 'search_block': f'SHORT_{i} = {i}', 'replace_block': f'SHORT_{i} = {700 + i}'}
            for i in range(3, 11)
        ] + [
            {'path': 'extra.py', 'search_block': 'EXTRA_3 = 3', 'replace_block': 'EXTRA_3 = 703'},
            {'path': 'extra.py', 'search_block': 'NONEXISTENT_LINE = 999', 'replace_block': 'NOPE'},
        ]
        obs_fail = session.execute_action(TerminalAction.from_dict({'action_type': 'patch', 'patches': failing_10}))
        self.assertEqual(obs_fail.status, 'error')
        self.assertEqual((self.root / 'short.py').read_text(), before_short)
        self.assertEqual((self.root / 'extra.py').read_text(), before_extra)

        # Anti-tamper still blocks test file at hunk #10
        (self.root / 'tests').mkdir(exist_ok=True)
        (self.root / 'tests/test_x.py').write_text('X = 1\n')
        tamper_10 = [
            {'path': 'short.py', 'search_block': f'SHORT_{i} = {i}', 'replace_block': f'SHORT_{i} = {800 + i}'}
            for i in range(3, 12)
        ][:9] + [{'path': 'tests/test_x.py', 'search_block': 'X = 1', 'replace_block': 'X = 2'}]
        obs_tamper = session.execute_action(TerminalAction.from_dict({'action_type': 'patch', 'patches': tamper_10}))
        self.assertEqual(obs_tamper.status, 'blocked')
        self.assertEqual(obs_tamper.reason, 'preset_test_immutable')

    def test_post_failure_status_directive_warns_against_read_loops_and_late_turns(self):
        session = TerminalSession(self.root, 'Fix bug', max_turns=15, auto_approved_for_eval=True)
        session.execute_action(TerminalAction('patch', path='short.py', search_block='SHORT_1 = 1', replace_block='SHORT_1 = 9'))

        cmd_run = run_record((sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'), passed=False, ids=('t.fail',))
        # Turn 10 failure (5 turns left out of 15)
        steps: list[TerminalStep] = list(session.steps)
        while len(steps) < 9:
            steps.append(TerminalStep(len(steps) + 1, TerminalAction('locate_symbol', path='x'), TerminalObservation('locate_symbol', 'ok')))
        steps.append(command_step(cmd_run, 10))
        d0 = _status_directive(steps, self.root, max_turns=15, current_modified_paths=('short.py',), verification_current=False)
        self.assertNotIn('consecutive turns reading', d0)
        self.assertNotIn('turns remain', d0)

        # Add 2 consecutive trailing reads -> Turn 12 done, 3 turns remain? No, 15 - 12 = 3; first test 4 remaining (max_turns=16 or len=11)
        read_obs = TerminalObservation('read_file', 'ok', output='## mid.py\n   1 | MID_1 = 1')
        steps.append(TerminalStep(11, TerminalAction('read_file', path='mid.py', start_line=1, end_line=10), read_obs))
        steps.append(TerminalStep(12, TerminalAction('read_file', path='long.py', start_line=1, end_line=10), read_obs))
        # With max_turns=16: remaining = 4 -> warns about 2 consecutive turns reading, without <=3 remaining clause
        d_reads = _status_directive(steps, self.root, max_turns=16, current_modified_paths=('short.py',), verification_current=False)
        self.assertIn('2 consecutive turns reading', d_reads)
        self.assertIn('Stop re-reading', d_reads)

        # With max_turns=15: remaining = 3 -> mentions both 2 consecutive turns AND only 3 turns remain
        d_late = _status_directive(steps, self.root, max_turns=15, current_modified_paths=('short.py',), verification_current=False)
        self.assertIn('2 consecutive turns reading', d_late)
        self.assertIn('3 turns remain', d_late)
        self.assertIn('reserve two actions', d_late)
        self.assertIn("then submit 'finish'", d_late)

        # Turn 15 of 15 (len(steps) == 14, remaining == 1 -> CRITICAL FINAL TURN)
        steps.append(TerminalStep(13, TerminalAction('read_file', path='short.py', start_line=1, end_line=10), read_obs))
        steps.append(TerminalStep(14, TerminalAction('read_file', path='extra.py', start_line=1, end_line=10), read_obs))
        d_final = _status_directive(steps, self.root, max_turns=15, current_modified_paths=('short.py',), verification_current=False)
        self.assertIn('CRITICAL FINAL TURN', d_final)
        self.assertIn('Do not spend the final turn re-reading files', d_final)

        prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertIn('{"path":"c.py","start_line":1,"end_line":120}', prompt)
        self.assertIn('<=12', prompt)
        session.context_pin_policy = PinPolicy(4096)
        pinned_prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertIn('{"path":"b.py","start_line":1,"end_line":32}', pinned_prompt)

    def test_batch_read_coalesces_adjacent_and_preserves_disjoint_same_file_ranges(self):
        session = TerminalSession(self.root, 'Inspect multi-range file', max_turns=15, auto_approved_for_eval=True)
        # Adjacent ranges coalesce cleanly into one contiguous 1-120 view
        adj = TerminalAction.from_dict({
            'action_type': 'read_file',
            'paths': [
                {'path': 'long.py', 'start_line': 1, 'end_line': 40},
                {'path': 'long.py', 'start_line': 41, 'end_line': 80},
                {'path': 'long.py', 'start_line': 81, 'end_line': 120},
            ],
        })
        obs_adj = session.execute_action(adj)
        self.assertEqual(obs_adj.status, 'ok', obs_adj.stderr)
        self.assertIn('## long.py (lines 1-120 of 120)', obs_adj.output)
        for num in (1, 41, 81, 120):
            self.assertIn(f'LONG_{num} = {num}', obs_adj.output)
        self.assertEqual(len(obs_adj.read_events), 1)
        self.assertEqual((obs_adj.read_events[0]['start_line'], obs_adj.read_events[0]['end_line']), (1, 120))

        # Overlapping + ./ normalized same-file ranges coalesce cleanly
        session_ov = TerminalSession(self.root, 'Overlap test', max_turns=15, auto_approved_for_eval=True)
        ov = TerminalAction.from_dict({
            'action_type': 'read_file',
            'paths': [
                {'path': 'long.py', 'start_line': 1, 'end_line': 50},
                {'path': './long.py', 'start_line': 40, 'end_line': 90},
            ],
        })
        obs_ov = session_ov.execute_action(ov)
        self.assertEqual(obs_ov.status, 'ok', obs_ov.stderr)
        self.assertIn('## long.py (lines 1-90 of 120)', obs_ov.output)
        self.assertEqual(len(obs_ov.read_events), 1)
        self.assertEqual((obs_ov.read_events[0]['start_line'], obs_ov.read_events[0]['end_line']), (1, 90))

        # Disjoint same-file ranges preserve both spans via merged header
        session_dis = TerminalSession(self.root, 'Disjoint test', max_turns=15, auto_approved_for_eval=True)
        dis = TerminalAction.from_dict({
            'action_type': 'read_file',
            'paths': [
                {'path': 'long.py', 'start_line': 1, 'end_line': 15},
                {'path': 'long.py', 'start_line': 100, 'end_line': 115},
            ],
        })
        obs_dis = session_dis.execute_action(dis)
        self.assertEqual(obs_dis.status, 'ok', obs_dis.stderr)
        self.assertIn('## long.py (merged lines 1-15, 100-115 of 120)', obs_dis.output)
        self.assertIn('LONG_15 = 15', obs_dis.output)
        self.assertIn('LONG_100 = 100', obs_dis.output)
        self.assertNotIn('LONG_50 = 50', obs_dis.output)
        src = capture_source_view(session_dis.steps)
        self.assertEqual(len(src.files), 1)
        self.assertEqual(len(src.files[0].lines), 31)

        # PathGuard still blocks escaping paths alongside valid same-file ranges
        escape = TerminalAction.from_dict({
            'action_type': 'read_file',
            'paths': [
                {'path': 'long.py', 'start_line': 1, 'end_line': 20},
                {'path': '../secret.py', 'start_line': 1, 'end_line': 5},
            ],
        })
        obs_escape = session_dis.execute_action(escape)
        self.assertEqual(obs_escape.status, 'blocked')
        self.assertEqual(obs_escape.reason, 'sensitive_read_denied')


if __name__ == '__main__':
    unittest.main()

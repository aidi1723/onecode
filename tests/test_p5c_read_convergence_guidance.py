"""P5c: pre-edit read-loop escalation, broad-read eviction hints, and narrow-read L3 guidance."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    TerminalStep,
)
from onecode.kernel.terminal_prompt_projection import (
    _broad_read_eviction_hint,
    _status_directive,
    _status_directive_pre_edit,
)
from onecode.kernel.terminal_prompt_snapshot import (
    capture_prompt_snapshot,
    render_prompt_snapshot,
)
from onecode.kernel.verifier import VerifierSpec
from tests.test_batch1_failure_identity import command_step, run_record


def _read_step(
    turn: int,
    *,
    path: str = 'tests/test_app.py',
    events: tuple[dict[str, object], ...] | None = None,
    start_line: int = 1,
    end_line: int = 20,
    kind: str = 'initial',
) -> TerminalStep:
    read_events = events or (
        {
            'path': path,
            'kind': kind,
            'delivered': True,
            'delivered_lines': list(range(start_line, end_line + 1)),
            'content_sha256': 'rev1',
            'start_line': start_line,
            'end_line': end_line,
            'new_line_count': end_line - start_line + 1,
        },
    )
    return TerminalStep(
        turn,
        TerminalAction('read_file', path=path, start_line=start_line, end_line=end_line),
        TerminalObservation(
            'read_file',
            'ok',
            output=f'## {path} (lines 7-7 of 10)\n   7 |     self.assertEqual(calc(1), 2)\n',
            read_events=read_events,
        ),
    )


class P5cReadConvergenceGuidanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'tests').mkdir()
        (self.root / 'tests' / 'test_app.py').write_text('assert True\n', encoding='utf-8')
        (self.root / 'app.py').write_text('X = 1\n', encoding='utf-8')
        env = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0'})
        env.start()
        self.addCleanup(env.stop)

    def test_pre_edit_escalates_at_three_reads_with_countdown_and_exploration_warning(self):
        test_read = _read_step(1, path='tests/test_app.py', start_line=1, end_line=10)
        read2 = _read_step(2, path='app.py', start_line=1, end_line=16)
        directive_two = _status_directive_pre_edit(
            [test_read, read2], self.root, pending_targets=('app.py',), max_turns=15,
        )
        self.assertNotIn('ACTION REQUIRED', directive_two)

        read3 = _read_step(3, path='app.py', start_line=17, end_line=32)
        directive_three = _status_directive_pre_edit(
            [test_read, read2, read3], self.root, pending_targets=('app.py',), max_turns=15,
        )
        self.assertIn('ACTION REQUIRED', directive_three)
        self.assertIn("Lock onto single target 'app.py'", directive_three)
        self.assertIn('12 turns remaining', directive_three)
        self.assertNotIn('exploration_budget_exhausted', directive_three)
        self.assertNotIn('is blocked', directive_three)
        self.assertNotIn('new exploration', directive_three)

        six_reads = [test_read] + [_read_step(i, path='app.py', start_line=1, end_line=16) for i in range(2, 7)]
        directive_six = _status_directive_pre_edit(
            six_reads, self.root, pending_targets=('app.py',), max_turns=9,
        )
        self.assertIn('ACTION REQUIRED', directive_six)
        self.assertIn('exploration_budget_exhausted', directive_six)
        self.assertIn('Only 3 turns remain', directive_six)
        self.assertNotIn('is blocked', directive_six)
        self.assertNotIn('new exploration', directive_six)

        # Missing test contract still blocks ACTION REQUIRED even with >=3 reads.
        no_contract = [_read_step(i, path='app.py', start_line=1, end_line=16, kind='context_recovery') for i in range(1, 5)]
        missing_directive = _status_directive_pre_edit(
            no_contract, self.root, pending_targets=('app.py',), max_turns=15,
        )
        self.assertIn('read the workspace test contract', missing_directive)
        self.assertNotIn('ACTION REQUIRED', missing_directive)

    def test_broad_read_eviction_hint_triggers_only_on_wide_spans(self):
        narrow = _read_step(2, path='app.py', start_line=1, end_line=32)
        self.assertEqual(_broad_read_eviction_hint([narrow]), '')

        wide_single = _read_step(2, path='app.py', start_line=1, end_line=120)
        hint_single = _broad_read_eviction_hint([wide_single])
        self.assertIn('wide spans', hint_single)
        self.assertIn('120 lines across 1 file(s)', hint_single)
        self.assertIn('<=32-line', hint_single)

        wide_batch = _read_step(
            3,
            path='app.py',
            events=(
                {'path': 'app.py', 'kind': 'initial', 'delivered': True, 'start_line': 1, 'end_line': 32, 'delivered_lines': list(range(1, 33))},
                {'path': 'b.py', 'kind': 'initial', 'delivered': True, 'start_line': 1, 'end_line': 32, 'delivered_lines': list(range(1, 33))},
                {'path': 'c.py', 'kind': 'initial', 'delivered': True, 'start_line': 1, 'end_line': 20, 'delivered_lines': list(range(1, 21))},
            ),
        )
        hint_batch = _broad_read_eviction_hint([wide_batch])
        self.assertIn('wide spans', hint_batch)
        self.assertIn('3 file(s)', hint_batch)

        # Verify broad-read hint integrates into both pre-edit and post-edit failing directives.
        pre_dir = _status_directive_pre_edit(
            [_read_step(1, path='tests/test_app.py'), wide_single],
            self.root, pending_targets=('app.py',), max_turns=15,
        )
        self.assertIn('wide spans', pre_dir)

        patch_step = TerminalStep(
            2,
            TerminalAction('patch', path='app.py', search_block='X = 1', replace_block='X = 2'),
            TerminalObservation('patch', 'ok', changed_paths=('app.py',)),
        )
        fail_cmd = command_step(
            run_record(('python3', '-m', 'unittest', 'discover', '-s', 'tests'), passed=False, ids=('test_app.T.t1',)),
            3,
        )
        post_dir = _status_directive(
            [patch_step, fail_cmd, _read_step(4, path='app.py', start_line=1, end_line=90)],
            self.root,
            max_turns=15,
            current_modified_paths=('app.py',),
        )
        self.assertIn('wide spans', post_dir)

    def test_snapshot_read_rule_and_i09_fixed_width_under_p5c(self):
        spec = VerifierSpec('target', ['python3', '-m', 'unittest', 'discover', '-s', 'tests'], '.', 10000)
        session = TerminalSession(self.root, 'Fix app', verifier_spec=spec, max_turns=15)
        snap = capture_prompt_snapshot(session, include_fault_hints=False)
        full_prompt = render_prompt_snapshot(snap, 15500, True, 'full').serialize()
        self.assertIn('prefer <=32 lines/file', full_prompt)
        self.assertIn('one target file at a time', full_prompt)
        self.assertIn('when pinning is enabled', full_prompt)

        lengths = [
            len(render_prompt_snapshot(snap, cap, cap > 0, 'full').serialize())
            for cap in (15500, 4096, 1024)
        ]
        self.assertEqual(len(set(lengths)), 1)

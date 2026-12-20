"""Focus priority must not strand space while valid working-set bodies are absent."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from onecode.kernel import terminal_prompt_projection as projection
from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep
from tests.test_terminal_latest_read_focus import read_step


def batch(steps, turn):
    return TerminalStep(turn, TerminalAction('read_file', paths=tuple(s.action.path for s in steps)),
        TerminalObservation('read_file', 'ok', output='\n\n'.join(s.observation.output for s in steps),
                            read_events=tuple(s.observation.read_events[0] for s in steps)))


def render(steps, capacity=15500, **kwargs):
    views = projection._build_merged_read_projection(steps, global_budget_chars=capacity, **kwargs)
    assert sum(map(len, views.values())) <= capacity
    return views, projection._verified_projected_read_lines(steps, views)


class FocusReadBackfillTests(unittest.TestCase):
    def history(self):
        return batch([read_step(path, 1, count=100, width=75)
                      for path in ('a.py', 'b.py', 'c.py', 'tests/test_x.py')], 1)

    def test_small_single_focus_keeps_bodies_of_all_four_neighbors(self):
        latest = read_step('d.py', 2, count=35)
        steps = [self.history(), latest]
        before = deepcopy([step.to_dict() for step in steps])
        views, visible = render(steps)
        for event in steps[0].observation.read_events:
            self.assertGreater(len(visible.get((event['path'], event['content_sha256']), ())), 10)
        focus = latest.observation.read_events[0]
        self.assertEqual(visible[(focus['path'], focus['content_sha256'])], set(range(1, 36)))
        self.assertEqual(views[1], render([latest])[0][0], 'backfill cannot alter focus text')
        self.assertEqual([step.to_dict() for step in steps], before)

    def test_batch_focus_remains_complete_while_neighbors_share_remaining_space(self):
        latest = batch([read_step(path, 2, count=15) for path in ('d.py', 'e.py')], 2)
        views, visible = render([self.history(), latest])
        for event in latest.observation.read_events:
            self.assertEqual(visible[(event['path'], event['content_sha256'])], set(range(1, 16)))
        for event in self.history().observation.read_events:
            self.assertGreater(len(visible.get((event['path'], event['content_sha256']), ())), 10)
        self.assertEqual(views[1], render([latest])[0][0])

    def test_tight_capacity_does_not_trade_focus_for_old_bodies(self):
        latest = read_step('d.py', 2, count=35)
        views, visible = render([self.history(), latest], capacity=3200)
        focus = latest.observation.read_events[0]
        self.assertEqual(visible[(focus['path'], focus['content_sha256'])], set(range(1, 36)))
        self.assertEqual(views[1], render([latest], capacity=3200)[0][0])

    def test_unused_atomic_share_reaches_another_complete_line(self):
        huge = read_step('huge.py', 1, count=1, width=17000)
        atomic = read_step('atomic.py', 1, count=1, width=7000)
        second = read_step('second.py', 1, count=1, width=7000)
        latest = read_step('d.py', 2, count=20)
        _, visible = render([batch([huge, atomic, second], 1), latest], capacity=10000)
        self.assertNotIn(('huge.py', huge.observation.read_events[0]['content_sha256']), visible)
        self.assertEqual(visible.get(('atomic.py', atomic.observation.read_events[0]['content_sha256'])), {1})

    def test_backfill_never_revives_a_stale_source_version(self):
        history = self.history()
        latest = read_step('d.py', 2, count=35)
        _, visible = render([history, latest], current_versions={'a.py': 'changed'})
        self.assertFalse(any(path == 'a.py' for path, _ in visible))
        self.assertTrue(any(path == 'b.py' for path, _ in visible))

    def test_short_body_can_replace_a_larger_outline(self):
        tiny = read_step('tiny.py', 2, count=1, width=0)
        focus = read_step('focus.py', 3, count=35)
        _, visible = render([self.history(), tiny, focus])
        self.assertEqual(visible.get(('tiny.py', tiny.observation.read_events[0]['content_sha256'])), {1})

    def test_sparse_merged_body_cannot_spend_gap_overhead_from_focus(self):
        sparse = []
        for turn, residues in ((1, {0, 1}), (2, {2, 3})):
            step = read_step('sparse.py', turn, count=150, width=90)
            header, *body = step.observation.output.splitlines()
            chosen = [line for line in body
                      if int(projection._NUMBERED_LINE_RE.match(line).group(1)) % 5 in residues]
            sparse.append(replace(step, observation=replace(step.observation, output=header + '\n' + '\n'.join(chosen))))
        focus = read_step('focus.py', 4, count=35)
        steps = sparse + [read_step('other.py', 3, count=100, width=85), focus]
        for capacity in (3300, 3499, 4096, 7750, 10000, 15500):
            with self.subTest(capacity=capacity):
                views, visible = render(steps, capacity=capacity)
                self.assertEqual(views[3], render([focus], capacity=capacity)[0][0])
                for (path, _), lines in visible.items():
                    if path == 'sparse.py':
                        self.assertTrue(all(number % 5 != 4 for number in lines))

    def test_confirmed_receipt_includes_backfilled_lines_without_early_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            for path in ('a.py', 'b.py', 'c.py', 'd.py'):
                (workspace / path).write_text(''.join(f'VALUE_{n} = {n} # ' + 'x' * 80 + '\n' for n in range(100)))
            (workspace / 'focus.py').write_text('VALUE = 1\n')
            session = TerminalSession(workspace, 'Inspect', max_turns=5)
            session.execute_action(TerminalAction('read_file', paths=('a.py', 'b.py', 'c.py', 'd.py')))
            session.execute_action(TerminalAction('read_file', path='focus.py'))
            prompt = session.render_turn_prompt()
            visible = {(path, version): set(lines) for path, version, lines in session._pending_prompt_receipt.visible}
            for path in ('a.py', 'b.py', 'c.py', 'd.py'):
                self.assertFalse(session.file_read_history[path]['lines'])
                self.assertTrue(any(p == path and lines for (p, _), lines in visible.items()))
            self.assertTrue(projection.commit_prompt_delivery(session, prompt))
            for (path, _), lines in visible.items():
                self.assertEqual(session.file_read_history[path]['lines'], lines)


if __name__ == '__main__':
    unittest.main()

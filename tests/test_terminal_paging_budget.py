"""Missing current views remain recovery facts while resource use stays bounded."""
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_prompt_projection import commit_prompt_delivery


class PagingBudgetTests(unittest.TestCase):
    def test_repeated_eviction_remains_missing_recovery_but_eventually_halts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'app.py').write_text('VALUE = 1\n')
            session = TerminalSession(root, 'Inspect', max_turns=40, execution_scope='read_only')
            first = session.execute_action(TerminalAction('read_file', path='app.py'))
            self.assertEqual(first.status, 'ok')
            commit_prompt_delivery(session, session.render_turn_prompt())
            observations = []
            for _ in range(12):
                commit_prompt_delivery(session, session.render_turn_prompt(global_read_budget_chars=0))
                observation = session.execute_action(TerminalAction('read_file', path='./app.py'))
                observations.append(observation)
                self.assertEqual(observation.read_events[0]['kind'], 'context_recovery')
                self.assertEqual(observation.read_events[0]['new_line_count'], 0)
                if observation.status == 'halted':
                    break
                commit_prompt_delivery(session, session.render_turn_prompt())
            self.assertEqual(observations[-1].reason, 'exploration_budget_exhausted')
            self.assertEqual(len(observations), 9)
            self.assertFalse(session.goal_acceptance_passed())
            outcome = session.steps[-1].evidence['outcome_classification']
            self.assertEqual(outcome['session_action'], 'halt')
            self.assertFalse(outcome.get('unmapped_reason'))

    def test_batch_paging_charges_once_and_preserves_each_missing_identity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ('a.py', 'b.py'):
                (root / name).write_text('VALUE = 1\n')
            session = TerminalSession(root, 'Inspect', max_turns=40, execution_scope='read_only')
            action = TerminalAction('read_file', paths=('a.py', 'b.py'))
            session.execute_action(action)
            commit_prompt_delivery(session, session.render_turn_prompt())
            for iteration in range(9):
                commit_prompt_delivery(session, session.render_turn_prompt(global_read_budget_chars=0))
                observation = session.execute_action(action)
                self.assertEqual({event['kind'] for event in observation.read_events}, {'context_recovery'})
                self.assertEqual({event['read_effort']['total_cost'] for event in observation.read_events}, {iteration + 1})
                if iteration < 8:
                    self.assertEqual(observation.status, 'ok')
                    commit_prompt_delivery(session, session.render_turn_prompt())
            self.assertEqual(observation.reason, 'exploration_budget_exhausted')


if __name__ == '__main__':
    unittest.main()

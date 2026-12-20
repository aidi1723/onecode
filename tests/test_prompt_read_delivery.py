"""Delivery facts require acknowledgment of the exact versioned prompt."""
from pathlib import Path
import hashlib
import tempfile
import unittest

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel import terminal_prompt_projection as projection


class PromptReadDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        (self.workspace / 'a.py').write_text('VALUE = 1\n')
        self.session = TerminalSession(self.workspace, 'inspect', max_turns=20)

    def read(self, path='a.py', **kwargs):
        return self.session.execute_action(TerminalAction('read_file', path=path, **kwargs))

    def acknowledge(self, prompt):
        return projection.commit_prompt_delivery(self.session, prompt)

    def test_read_execution_and_repeated_render_do_not_claim_delivery(self):
        observation = self.read()
        for _ in range(2):
            self.session.render_turn_prompt(include_fault_hints=False)
        history = self.session.file_read_history['a.py']
        self.assertEqual(history['fetched_lines'], {1})
        self.assertFalse(history['lines'])
        self.assertFalse(history['delivered'])
        self.assertFalse(observation.read_events[0]['delivered'])
        self.assertFalse(self.session.file_read_lines.get('a.py'))

    def test_only_matching_confirmed_prompt_commits_once(self):
        observation = self.read()
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertFalse(self.acknowledge(prompt + '\nunsent variant'))
        self.assertTrue(self.acknowledge(prompt))
        self.assertFalse(self.acknowledge(prompt))
        self.assertEqual(self.session.file_read_history['a.py']['lines'], {1})
        self.assertEqual(observation.read_events[0]['delivered_lines'], [1])
        self.assertEqual(observation.read_events[0]['delivery_prompt_sha256'], hashlib.sha256(prompt.encode()).hexdigest())
        self.assertEqual(observation.read_events[0]['delivery_confirmation_count'], 1)

    def test_pending_projection_replacement_does_not_acknowledge_old_prompt(self):
        self.read()
        full = self.session.render_turn_prompt(include_fault_hints=False)
        reduced = self.session.render_turn_prompt(include_fault_hints=False, global_read_budget_chars=0)
        self.assertFalse(self.acknowledge(full))
        self.assertTrue(self.acknowledge(reduced))
        self.assertFalse(self.session.file_read_history['a.py']['lines'])

    def test_provider_recovery_suffix_can_bind_without_reprojecting(self):
        self.read()
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        prompt += '\nReturn one concise JSON action.'
        projection.bind_prompt_delivery(self.session, prompt)
        self.assertTrue(self.acknowledge(prompt))
        self.assertEqual(self.session.file_read_history['a.py']['lines'], {1})

    def test_changed_neighbor_cannot_reenter_recovery_projection(self):
        for name in ('a.py', 'b.py'):
            (self.workspace / name).write_text(''.join(f'LINE_{i} = {i}  # ' + 'x' * 80 + '\n' for i in range(1, 130)))
            self.read(name, start_line=1, end_line=129)
            self.acknowledge(self.session.render_turn_prompt(include_fault_hints=False))
        (self.workspace / 'b.py').write_text('CHANGED = True\n')
        confirmed = self.session.render_turn_prompt(include_fault_hints=False)
        self.acknowledge(confirmed)
        expected = set(self.session.file_read_lines['a.py'])
        projection._sync_visible_read_lines(self.session, 'a.py')
        self.assertEqual(self.session.file_read_lines['a.py'], expected)
        history = self.session.file_read_history['a.py']
        read = projection._prepare_read_history(self.session, self.workspace / 'a.py', expected, history['version'])
        self.assertFalse(read['missing'])
        self.assertEqual(read['kind'], 'same_version_repeat')

    def test_one_complete_line_above_slice_cap_is_readable_within_global_cap(self):
        line = 'PAYLOAD = "' + 'x' * 7000 + '"'
        (self.workspace / 'long.py').write_text(line + '\n')
        observation = self.read('long.py', start_line=1, end_line=1)
        self.assertEqual(observation.status, 'ok', observation.stderr)
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertIn(line, prompt)
        self.acknowledge(prompt)
        self.assertEqual(observation.read_events[0]['delivered_lines'], [1])

    def test_targeted_long_line_survives_previously_fetched_short_lines(self):
        line = 'PAYLOAD = "' + 'x' * 7000 + '"'
        (self.workspace / 'long.py').write_text('PREFIX = 1\n' + line + '\n')
        self.read('long.py', start_line=1, end_line=1)
        self.acknowledge(self.session.render_turn_prompt(include_fault_hints=False))
        observation = self.read('long.py', start_line=2, end_line=2)
        self.assertEqual(observation.status, 'ok', observation.stderr)
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertIn(line, prompt)
        self.acknowledge(prompt)
        self.assertEqual(observation.read_events[0]['delivered_lines'], [2])

    def test_targeted_long_line_precedes_old_prefix_when_read_capacity_is_reduced(self):
        line = 'PAYLOAD = "' + 'x' * 7000 + '"'
        prefix = ''.join(f'OLD_{i} = "' + 'x' * 75 + '"\n' for i in range(40))
        (self.workspace / 'long.py').write_text(prefix + line + '\n')
        (self.workspace / 'other.py').write_text(prefix * 3)
        for path, end in (('long.py', 40), ('other.py', 120)):
            self.read(path, start_line=1, end_line=end)
            self.acknowledge(self.session.render_turn_prompt(include_fault_hints=False))
        self.read('long.py', start_line=41, end_line=41)
        prompt = self.session.render_turn_prompt(include_fault_hints=False, global_read_budget_chars=10000)
        self.assertIn(line, prompt)

    def test_last_turn_read_is_fetched_but_never_delivered(self):
        from onecode.kernel.terminal_loop import run_terminal_session
        prompts = []
        class Provider:
            def complete(self, prompt):
                prompts.append(prompt)
                return '{"action_type":"read_file","path":"a.py"}'
        result = run_terminal_session('inspect', self.workspace, Provider(), max_turns=1,
                                      execution_scope='read_only')
        self.assertEqual(len(prompts), 1)
        event = result['steps'][0]['observation']['read_events'][0]
        self.assertFalse(event['delivered'])
        self.assertEqual(event['delivered_lines'], [])

    def test_recovery_is_not_charged_by_render_or_failed_ack(self):
        self.read()
        self.acknowledge(self.session.render_turn_prompt(include_fault_hints=False))
        self.acknowledge(self.session.render_turn_prompt(include_fault_hints=False, global_read_budget_chars=0))
        recovered = self.read()
        self.assertEqual(recovered.read_events[0]['kind'], 'context_recovery')
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertFalse(self.acknowledge(prompt + 'wrong'))
        self.assertFalse(self.session.file_read_history['a.py']['recovered_lines'])
        self.acknowledge(prompt)
        self.assertEqual(self.session.file_read_history['a.py']['recovered_lines'], {1})

    def test_confirmed_old_revision_remains_historical_delivery_after_external_change(self):
        observation = self.read()
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        (self.workspace / 'a.py').write_text('VALUE = 2\n')
        self.assertTrue(self.acknowledge(prompt))
        self.assertEqual(observation.read_events[0]['delivered_lines'], [1])
        self.assertFalse(self.session.file_read_history['a.py']['lines'])
        self.assertFalse(self.session.file_read_lines['a.py'])

    def test_append_only_receipt_uses_ranges_and_cannot_be_reused_after_failed_request(self):
        (self.workspace / 'a.py').write_text(''.join(f'VALUE_{i} = {i}\n' for i in range(20)))
        self.read(start_line=1, end_line=20)
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.acknowledge(prompt)
        receipt = projection.confirmed_prompt_delivery(self.session)
        self.assertEqual(receipt['read_views'][0]['line_ranges'], [[1, 20]])
        self.assertEqual(receipt['status'], 'response_confirmed')
        self.assertFalse(projection.confirmed_prompt_delivery(self.session))
        self.acknowledge(self.session.render_turn_prompt(include_fault_hints=False))
        self.session.render_turn_prompt(include_fault_hints=False)
        self.assertFalse(projection.confirmed_prompt_delivery(self.session))

    def test_oversized_line_reports_atomic_unit_limit_without_impossible_range_advice(self):
        (self.workspace / 'long.py').write_text('PAYLOAD = "' + 'x' * 20000 + '"\n')
        observation = self.read('long.py', start_line=1, end_line=1)
        self.assertEqual(observation.reason, 'read_projection_limited')
        self.assertIn('single source line', observation.stderr)
        self.assertNotIn('smaller targeted range', observation.stderr)
        self.assertFalse(observation.read_events[0]['delivered'])


if __name__ == '__main__':
    unittest.main()

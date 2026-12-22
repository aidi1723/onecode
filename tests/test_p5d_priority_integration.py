"""Priority survives snapshot degradation and the prepared-request delivery boundary."""
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel import model_provider
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider
from onecode.kernel.model_terminal import _TerminalProviderAdapter
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, _complete_planned_turn
from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
from tests.test_batch1_failure_identity import command_step, run_record


class P5dPriorityIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'app.py').write_text(''.join(f'VALUE_{i} = {i}\n' for i in range(1, 61)))
        env = patch.dict(os.environ, {
            'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0',
            'ONECODE_STREAM_CHAT': '0',
        })
        env.start()
        self.addCleanup(env.stop)

    def _failed_session(self, *, final_turn=True):
        session = TerminalSession(self.root, 'Fix app', max_turns=15, auto_approved_for_eval=True)
        changed = session.execute_action(TerminalAction(
            'patch', path='app.py', search_block='VALUE_1 = 1', replace_block='VALUE_1 = 2'))
        self.assertEqual(changed.status, 'ok', changed.stderr)
        run = run_record(ids=('test_app.correct_value',), source_hashes={
            'app.py': hashlib.sha256((self.root / 'app.py').read_bytes()).hexdigest(),
        })
        session.steps.append(command_step(run, len(session.steps) + 1))
        read = session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=40))
        self.assertEqual(read.status, 'ok', read.stderr)
        if final_turn:
            session.max_turns = len(session.steps) + 1
        return session

    def test_final_turn_priority_and_failure_obligation_survive_all_view_stages(self):
        session = self._failed_session()
        snapshot = capture_prompt_snapshot(session, include_fault_hints=False)
        before = deepcopy((session.steps, session.file_read_history, session.rule_telemetry))
        for capacity, auxiliary, stage in ((15500, True, 'full'), (15500, False, 'no_aux'),
                                           (0, False, 'shrink_l1')):
            with self.subTest(stage=stage):
                view = render_prompt_snapshot(snapshot, capacity, auxiliary, stage)
                status = next(block for block in view.blocks if block.key == 'status')
                self.assertEqual(status.level, 0)
                self.assertIn('Do not spend the final turn re-reading', status.text)
                self.assertNotIn('Inspect ONE target file', status.text)
                obligations = [block for block in view.blocks if block.key.startswith('obligation:')]
                self.assertEqual(len(obligations), 1)
                self.assertEqual(obligations[0].level, 0)
                self.assertIn('test_app.correct_value', obligations[0].text)
                self.assertIn('FAILED (failures=1)', obligations[0].text)
        self.assertEqual(before, (session.steps, session.file_read_history, session.rule_telemetry))
        self.assertFalse(session.target_verification_passed())

    def test_final_turn_priority_reaches_frozen_wire_without_upgrading_acceptance(self):
        session = self._failed_session()
        provider = OpenAIChatCompletionsProvider('offline-fixture')
        adapter = _TerminalProviderAdapter(provider, 'deepseek-chat', 15.0)
        seen_wire = []

        def open_wire(request, **kwargs):
            seen_wire.append(bytes(request.data))
            self.assertFalse(session.file_read_history['app.py']['lines'])
            payload = {'usage': {'prompt_tokens': 20, 'completion_tokens': 10, 'total_tokens': 30},
                       'choices': [{'finish_reason': 'stop', 'message': {
                           'content': json.dumps({'action_type': 'finish'})}}]}
            return io.BytesIO(json.dumps(payload).encode())

        with model_budget_scope(ModelRuntimeBudget(max_total_tokens=50000)), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=open_wire):
            prompt, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(error)
        self.assertIn('finish', text)
        self.assertEqual(len(seen_wire), 1)
        self.assertEqual(json.loads(seen_wire[0])['messages'][0]['content'], prompt)
        self.assertIn('Do not spend the final turn re-reading', prompt)
        self.assertNotIn('Inspect ONE target file', prompt)
        self.assertIn('test_app.correct_value', prompt)
        self.assertTrue(session.file_read_history['app.py']['lines'])
        dispatch = session._request_planning['wire_dispatch']
        self.assertEqual(dispatch['body_sha256'], hashlib.sha256(seen_wire[0]).hexdigest())
        self.assertEqual(dispatch['status'], 'confirmed')
        finish = session.execute_action(TerminalAction('finish'))
        self.assertEqual(finish.status, 'error')
        self.assertEqual(finish.reason, 'failing_verification_tests')
        self.assertFalse(session.target_verification_passed())

    def test_early_failure_inspection_still_allows_narrow_read_guidance(self):
        from onecode.kernel.terminal_dependencies import PinPolicy

        session = self._failed_session(final_turn=False)
        # Without pinning and well within the 15.5K window, avoid spurious eviction warnings.
        unpinned_snap = capture_prompt_snapshot(session, include_fault_hints=False)
        unpinned_view = render_prompt_snapshot(unpinned_snap, 15500, True, 'full')
        unpinned_status = next(block for block in unpinned_view.blocks if block.key == 'status')
        self.assertNotIn('Inspect ONE target file', unpinned_status.text)
        self.assertNotIn('Do not spend the final turn re-reading', unpinned_status.text)
        self.assertIn('test_app.correct_value', unpinned_view.serialize())

        # With active pinning, early failure inspection preserves narrow-read guidance.
        session.context_pin_policy = PinPolicy(4096)
        snapshot = capture_prompt_snapshot(session, include_fault_hints=False)
        view = render_prompt_snapshot(snapshot, 15500, True, 'full')
        status = next(block for block in view.blocks if block.key == 'status')
        self.assertIn('Inspect ONE target file', status.text)
        self.assertNotIn('Do not spend the final turn re-reading', status.text)
        self.assertIn('test_app.correct_value', view.serialize())

"""Tail source shrinking preserves output and confirms only the actual wire view."""
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from onecode.kernel import model_provider
from onecode.kernel.model_budget import (
    ModelRuntimeBudget,
    model_budget_scope,
    model_request_body_bound,
)
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider
from onecode.kernel.model_terminal import _TerminalProviderAdapter
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, _complete_planned_turn
from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
from onecode.kernel.terminal_request_planning import plan_terminal_view


class OutputReserveDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.environment = patch.dict(os.environ, {
            'ONECODE_HOME': str(self.root / 'home'),
            'ONECODE_MODEL_MAX_TOKENS': '4096',
            'ONECODE_STREAM_CHAT': '0',
            'ONECODE_GOVERNANCE_MODE': 'off',
        }, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        (self.root / 'app.py').write_text(''.join(
            f'VALUE_{index:03d} = ' + repr('x' * 90) + '\n' for index in range(120)))
        self.session = TerminalSession(self.root, 'Inspect the file precisely.', max_turns=5)
        observation = self.session.execute_action(TerminalAction(
            'read_file', path='app.py', start_line=1, end_line=120))
        self.assertEqual(observation.status, 'ok')
        self.provider = OpenAIChatCompletionsProvider('offline-key')
        self.adapter = _TerminalProviderAdapter(self.provider, 'deepseek-chat', 15.0)
        self.budget = ModelRuntimeBudget(max_total_tokens=13000)

    def snapshot(self):
        snapshot = capture_prompt_snapshot(self.session)
        bounds = []
        for capacity in (snapshot.source.minimum_focus_cost, snapshot.source.focus_cost):
            view = render_prompt_snapshot(snapshot, capacity, False, 'shrink_l1')
            view = view.with_output_allowance(4096, 4096, snapshot.source.focus_cost - capacity)
            body = self.adapter.prepare_complete_request(view.serialize()).body
            bounds.append(model_request_body_bound(body))
        self.assertLess(bounds[0] + 4096, self.budget.max_total_tokens)
        self.assertGreater(bounds[1] + 256, self.budget.max_total_tokens)
        return snapshot

    def assert_no_delivery(self):
        self.assertIsNone(getattr(self.session, '_last_prompt_delivery_receipt', None))
        self.assertFalse(self.session.file_read_history['app.py']['delivered'])
        self.assertFalse(self.session.file_read_history['app.py']['lines'])
        self.assertFalse(self.session.steps[0].observation.read_events[0]['delivered'])

    def test_unsent_tail_plan_keeps_output_without_confirming_preview_lines(self):
        self.assert_no_delivery()
        with model_budget_scope(self.budget), \
                patch.object(model_provider._SAFE_OPENER, 'open') as transport:
            snapshot = self.snapshot()
            before = deepcopy(self.session.file_read_history)
            planned = plan_terminal_view(
                self.adapter, lambda cap, aux, stage: render_prompt_snapshot(snapshot, cap, aux, stage),
                focus_capacity=snapshot.source.focus_cost,
                minimum_focus_capacity=snapshot.source.minimum_focus_cost,
            )
        transport.assert_not_called()
        self.assertEqual(self.budget.requests, 0)
        self.assertIsNone(self.budget._reservation)
        self.assertEqual(self.session.file_read_history, before)
        self.assert_no_delivery()
        self.assertEqual(planned.budget_plan.output_token_bound, 4096)
        self.assertGreaterEqual(planned.read_capacity, snapshot.source.minimum_focus_cost)
        self.assertLess(planned.read_capacity, snapshot.source.focus_cost)

    def test_confirmed_wire_receipt_contains_only_selected_tail_source_lines(self):
        seen = []

        def respond(request, **kwargs):
            self.assert_no_delivery()
            seen.append(bytes(request.data))
            return io.BytesIO(json.dumps({
                'usage': {'prompt_tokens': 20, 'completion_tokens': 10, 'total_tokens': 30},
                'choices': [{'finish_reason': 'stop', 'message': {
                    'content': '{"action_type":"finish","explanation":"incomplete"}'}}],
            }).encode())

        with model_budget_scope(self.budget), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=respond):
            self.snapshot()
            prompt, text, error = _complete_planned_turn(self.adapter, self.session)
        self.assertIsNone(error)
        self.assertIn('finish', text)
        self.assertEqual(len(seen), 1)
        body = json.loads(seen[0])
        view = self.session._last_view_plan
        receipt = self.session._last_prompt_delivery_receipt
        digest = hashlib.sha256(seen[0]).hexdigest()
        self.assertEqual(body['messages'][0]['content'], prompt)
        self.assertEqual(view.serialize(), prompt)
        self.assertEqual(receipt.prompt_sha256, hashlib.sha256(prompt.encode()).hexdigest())
        self.assertEqual(receipt.wire_body_sha256, digest)
        self.assertEqual(receipt.visible, view.visible)
        self.assertEqual(self.session._request_planning['body_sha256'], digest)
        self.assertEqual(self.session._request_planning['wire_dispatch']['body_sha256'], digest)
        self.assertEqual(self.session._request_planning['wire_dispatch']['status'], 'confirmed')
        selected = set().union(*(lines for _, _, lines in view.visible))
        self.assertTrue(selected)
        self.assertLess(len(selected), 120)
        self.assertEqual(selected, set(range(1, max(selected) + 1)))
        self.assertEqual(self.session.file_read_history['app.py']['lines'], selected)
        self.assertEqual(self.session.steps[0].observation.read_events[0]['delivered_lines'], sorted(selected))
        self.assertEqual(self.budget.requests, 1)
        self.assertEqual(self.budget.total_tokens, 30)
        self.assertEqual(body['max_tokens'], 4096)
        self.assertEqual(self.session._request_planning['output_token_bound'], 4096)
        self.assertIn('actual=000000004096', prompt)

    def test_failed_transport_does_not_confirm_tail_source_view(self):
        seen = []

        def reject(request, **kwargs):
            seen.append(bytes(request.data))
            raise urllib.error.HTTPError('https://offline.invalid', 401, 'unauthorized', None, io.BytesIO())

        with model_budget_scope(self.budget), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=reject):
            self.snapshot()
            prompt, text, error = _complete_planned_turn(self.adapter, self.session)
        self.assertIsNone(text)
        self.assertIsNotNone(error)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.budget.requests, 1)
        self.assertTrue(self.budget.usage_unresolved)
        self.assert_no_delivery()
        self.assertEqual(self.session._request_planning['wire_dispatch']['status'], 'failed')
        self.assertEqual(json.loads(seen[0])['messages'][0]['content'], prompt)
        self.assertEqual(json.loads(seen[0])['max_tokens'], 4096)


if __name__ == '__main__':
    unittest.main()

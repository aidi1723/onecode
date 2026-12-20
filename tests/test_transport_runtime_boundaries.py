"""Transport limits and adapters must not turn one action into unbounded requests."""
import io
import json
import os
from pathlib import Path
import threading
import time
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from onecode.kernel import model_provider as provider
from onecode.kernel.model_terminal import _TerminalProviderAdapter, _write_trace_and_notify_turn
from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep


class TransportRuntimeBoundaryTests(unittest.TestCase):
    def test_adapter_internal_typeerror_does_not_retry_or_drop_arguments(self):
        calls = []

        class Inner:
            def complete(self, prompt, **kwargs):
                calls.append(kwargs)
                raise TypeError('provider implementation failed after HTTP')

        with self.assertRaisesRegex(TypeError, 'implementation failed'):
            _TerminalProviderAdapter(Inner(), 'chosen', 3).complete('action')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['model'], 'chosen')

    def test_adapter_prompt_only_signature_is_called_once(self):
        calls = []

        class Inner:
            def complete(self, prompt):
                calls.append(prompt)
                return '{}'

        self.assertEqual(_TerminalProviderAdapter(Inner(), 'm', 3).complete('action'), '{}')
        self.assertEqual(calls, ['action'])

    def test_response_and_chat_payloads_honor_cap_with_supported_field_names(self):
        with patch.dict(os.environ, {'ONECODE_MODEL_MAX_TOKENS': '4096', 'ONECODE_REASONING_EFFORT': 'high'}, clear=True):
            response = provider.OpenAIResponsesProvider('key').request_payload('act', model='gpt-5.5')
            chat = provider.OpenAIChatCompletionsProvider('key').request_payload('act', model='gpt-5.5')
            compatible = provider.OpenAIChatCompletionsProvider('key', endpoint='https://compatible.test/chat/completions').request_payload('act', model='unknown')
        self.assertEqual(response.get('max_output_tokens'), 4096)
        self.assertEqual(response.get('reasoning'), {'effort': 'high'})
        self.assertEqual(chat.get('max_completion_tokens'), 4096)
        self.assertEqual(chat.get('reasoning_effort'), 'high')
        self.assertEqual(compatible.get('max_tokens'), 4096)
        self.assertNotIn('reasoning_effort', compatible)

    def test_done_marker_without_finish_reason_never_invents_stop(self):
        stream = [b'data: {"choices":[{"delta":{"content":"{}"}}]}\n', b'data: [DONE]\n']
        payload = provider._read_streaming_chat_response(stream)
        self.assertIsNone(payload['choices'][0]['finish_reason'])
        with self.assertRaises(provider.ModelOutputIncomplete):
            provider._chat_message_text(payload)

    def test_stream_has_byte_and_total_time_limits(self):
        with self.assertRaises(provider.ModelResourceBudgetExceeded):
            provider._read_streaming_chat_response([b'data: ' + b'x' * 50], max_bytes=32)
        with patch('onecode.kernel.model_provider.time.monotonic', return_value=11):
            with self.assertRaises(provider.ModelProviderTimeout):
                provider._read_streaming_chat_response([b'data: [DONE]\n'], deadline=10)

    def test_403_has_one_wire_attempt_and_no_fallback(self):
        error = urllib.error.HTTPError('https://x.test', 403, 'Forbidden', None, io.BytesIO(b''))
        with patch.object(provider._SAFE_OPENER, 'open', side_effect=error) as opener, \
                patch.object(provider, '_fallback_channel_config', return_value=('https://fallback.test', 'key', None)), \
                patch.object(provider.time, 'sleep'):
            with self.assertRaises(provider.ModelProviderError):
                provider._post_model_json('https://x.test', 'key', {'model': 'm'}, 1)
        self.assertEqual(opener.call_count, 1)

    def test_http_error_body_read_is_bounded_before_allocation(self):
        class Body(io.BytesIO):
            def read(self, size=-1):
                self.last_size = size
                return super().read(size)
        response = Body(b'x' * 10000)
        error = urllib.error.HTTPError('https://x.test', 403, 'Forbidden', None, response)
        with patch.object(provider._SAFE_OPENER, 'open', side_effect=error):
            with self.assertRaises(provider.ModelProviderError):
                provider._post_model_json_direct('https://x.test', 'key', {}, 1)
        self.assertGreater(response.last_size, 0)
        self.assertLessEqual(response.last_size, 4096)

    def test_http_error_dripping_body_obeys_total_deadline(self):
        class Body:
            def __init__(self): self.closed = threading.Event()
            def read(self, size=-1):
                self.closed.wait(1)
                return b''
            def close(self): self.closed.set()
        response = Body()
        error = urllib.error.HTTPError('https://x.test', 403, 'Forbidden', None, response)
        started = time.monotonic()
        with patch.object(provider._SAFE_OPENER, 'open', side_effect=error):
            with self.assertRaises(provider.ModelProviderError):
                provider._post_model_json_direct('https://x.test', 'key', {}, 0.05)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(response.closed.is_set())

    def test_backoff_does_not_sleep_past_shared_deadline(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
        budget = ModelRuntimeBudget(max_wallclock_seconds=0.05)
        error = urllib.error.HTTPError('https://x.test', 503, 'Unavailable', None, io.BytesIO(b''))
        started = time.monotonic()
        with model_budget_scope(budget), patch.object(provider._SAFE_OPENER, 'open', side_effect=error) as opener:
            with self.assertRaises(provider.ModelProviderError) as raised:
                provider._post_model_json_direct('https://x.test', 'key', {}, 1)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn('wallclock', raised.exception.budget_state['stop_reason'])

    def test_terminal_event_schema_keeps_outcome_distinct_from_discrete_state_and_sampling(self):
        step = TerminalStep(
            3, TerminalAction('read_file', path='app.py'),
            TerminalObservation('read_file', 'ok', output='VALUE = 2'),
            state_code=63, timestamp_ns=120,
            evidence={'discrete_status_code': 17, 'kinetic_sampling': {'recommended_temperature': 0.37}},
        )
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ):
            os.environ.pop('ONECODE_GOVERNANCE_MODE', None)
            trace = Path(directory) / 'trace.jsonl'
            adapter = _TerminalProviderAdapter(object(), 'model', 3)
            messages = []
            _write_trace_and_notify_turn(trace, step, messages.append, {'provider_adapter': adapter})
            self.assertEqual(adapter.recommended_temperature, 0.37)
            expected = {
                'action': step.action.to_dict(), 'observation': step.observation.to_dict(),
                'discrete_status_code': 17, 'event_schema_version': 2, 'outcome_status_code': 63,
            }
            self.assertEqual(messages, [{'turn': 3, **expected}])
            self.assertEqual(json.loads(trace.read_text(encoding='utf-8')), {
                'turn_index': 3, 'step_type': 'terminal_step', 'timestamp_ns': 120,
                **json.loads(json.dumps(expected)),
            })

    def test_model_output_error_notifies_without_physical_momentum_update(self):
        step = TerminalStep(1, TerminalAction('model_output_error'),
            TerminalObservation('model_output_error', 'error', reason='output_truncated'),
            evidence={'model_output': {'boundary': 'output_truncated'}})
        tracker = {'previous_coords': (1, 1, 1, 1, 1, 1)}
        with tempfile.TemporaryDirectory() as directory, \
                patch('onecode.kernel.model_terminal._compute_spatial_telemetry', return_value={}) as compute:
            messages = []
            _write_trace_and_notify_turn(Path(directory) / 'trace.jsonl', step, messages.append, tracker)
        compute.assert_not_called()
        self.assertNotIn('spatial_vector', messages[0])
        self.assertEqual(tracker, {'previous_coords': (1, 1, 1, 1, 1, 1)})

    def test_governance_off_telemetry_does_not_change_next_request_temperature(self):
        from onecode.kernel.model_terminal import _sync_adapter_sampling_telemetry
        adapter = _TerminalProviderAdapter(object(), 'model', 3)
        before = adapter.recommended_temperature
        with patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off'}):
            _sync_adapter_sampling_telemetry({'recommended_temperature': 0.99}, {'provider_adapter': adapter})
        self.assertEqual(adapter.recommended_temperature, before)

    def test_truncation_reduces_supported_reasoning_without_raising_output_cap(self):
        bodies = []
        def post(endpoint, key, body, timeout):
            bodies.append(body)
            return {'choices': [{'finish_reason': 'length' if len(bodies) == 1 else 'stop',
                                  'message': {'content': '{}'}}]}
        with patch.dict(os.environ, {'ONECODE_MODEL_MAX_TOKENS': '100', 'ONECODE_REASONING_EFFORT': 'high'}, clear=True), \
                patch.object(provider, '_post_model_json', side_effect=post):
            client = provider.OpenAIChatCompletionsProvider('key')
            with self.assertRaises(provider.ModelOutputTruncated):
                client.complete('act', model='gpt-5.5')
            self.assertEqual(client.complete('act', model='gpt-5.5'), '{}')
        self.assertEqual([body['max_completion_tokens'] for body in bodies], [100, 100])
        self.assertEqual([body['reasoning_effort'] for body in bodies], ['high', 'low'])

    def test_outer_retry_and_fallback_share_three_wire_attempts(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget, begin_model_turn, model_budget_scope
        error = urllib.error.HTTPError('https://x.test', 503, 'Unavailable', None, io.BytesIO(b''))
        budget = ModelRuntimeBudget(max_requests=50)
        with model_budget_scope(budget), begin_model_turn(), \
                patch.object(provider._SAFE_OPENER, 'open', side_effect=error) as opener, \
                patch.object(provider, '_fallback_channel_config', return_value=('https://fallback.test', 'key', None)), \
                patch.object(provider.time, 'sleep'):
            for _ in range(3):
                with self.assertRaises(provider.ModelProviderError):
                    provider._post_model_json('https://x.test', 'key', {'model': 'm'}, 1)
        self.assertEqual(opener.call_count, 3)

    def test_stream_single_line_read_is_bounded_before_allocation(self):
        class Stream(io.BytesIO):
            def readline(self, size=-1):
                self.last_size = size
                return super().readline(size)
        stream = Stream(b'data: ' + b'x' * 1000)
        with self.assertRaises(provider.ModelResourceBudgetExceeded):
            provider._read_streaming_chat_response(stream, max_bytes=32)
        self.assertLessEqual(stream.tell(), 33)

    def test_total_deadline_interrupts_a_body_that_never_finishes_a_line(self):
        class DrippingBody:
            headers = {'Content-Type': 'text/event-stream'}
            def __init__(self):
                self.closed = threading.Event()
            def readline(self, size=-1):
                self.closed.wait(1)
                return b''
            def close(self):
                self.closed.set()
        response = DrippingBody()
        start = time.monotonic()
        with self.assertRaises(provider.ModelProviderTimeout):
            provider._read_wire_response(response, start + 0.05)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertTrue(response.closed.is_set())

    def test_received_over_budget_usage_is_recorded_before_stop(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
        class Response(io.BytesIO):
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
        response = Response(b'{"usage":{"prompt_tokens":500,"completion_tokens":500,"total_tokens":1000}}')
        budget = ModelRuntimeBudget(max_total_tokens=500)
        token = provider.begin_model_usage()
        try:
            with model_budget_scope(budget), patch.object(provider._SAFE_OPENER, 'open', return_value=response):
                with self.assertRaises(provider.ModelResourceBudgetExceeded):
                    provider.OpenAIResponsesProvider('key').complete('action', model='gpt-5.5')
        finally:
            usage = provider.finish_model_usage(token)
        self.assertEqual(usage['total_tokens'], 1000)
        self.assertEqual(usage['call_count'], 1)

    def test_stream_estimated_usage_is_explicit_in_telemetry(self):
        payload = provider._read_streaming_chat_response([
            b'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n'])
        token = provider.begin_model_usage()
        try:
            provider.note_model_usage(payload)
        finally:
            usage = provider.finish_model_usage(token)
        self.assertEqual(usage.get('estimated_response_count'), 1)


if __name__ == '__main__':
    unittest.main()

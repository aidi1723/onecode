"""Prepared dispatch must preserve adapter settings and benchmark provenance."""
import unittest
from types import SimpleNamespace

from benchmarks.holdout.artifacts import RecordingProvider
from onecode.kernel.model_terminal import _TerminalProviderAdapter


class Inner:
    manages_model_budget = True
    supports_request_planning = True

    def __init__(self):
        self.calls = 0
        self.last_transmitted_temperature = None

    def prepare_complete_request(self, prompt, *, model=None, http_timeout_seconds=60):
        return SimpleNamespace(prompt=prompt, body={'model': model}, timeout_seconds=http_timeout_seconds)

    def complete_prepared(self, request):
        self.calls += 1
        return request.prompt + ':response'


class PreparedAdapterTests(unittest.TestCase):
    def test_terminal_adapter_pure_preparation_forwards_model_timeout_and_dispatches_once(self):
        inner = Inner()
        adapter = _TerminalProviderAdapter(inner, 'selected-model', 17)
        request = adapter.prepare_complete_request('action')
        self.assertEqual(request.body['model'], 'selected-model')
        self.assertEqual(request.timeout_seconds, 17)
        self.assertEqual(inner.calls, 0)
        self.assertEqual(adapter.temperature_transmission_status, 'not_called')
        self.assertEqual(adapter.complete_prepared(request), 'action:response')
        self.assertEqual(inner.calls, 1)
        self.assertEqual(adapter.temperature_transmission_status, 'unsupported_by_provider')

    def test_unknown_provider_does_not_advertise_a_guessed_request(self):
        adapter = _TerminalProviderAdapter(lambda prompt: '{}', 'm', 3)
        self.assertIsNone(adapter.prepare_complete_request('action'))
        self.assertEqual(adapter.complete('action'), '{}')

    def test_recording_adapter_prepared_dispatch_still_records_request_and_response(self):
        events = []
        archive = SimpleNamespace(event=lambda kind, payload: events.append((kind, payload)))
        inner = Inner()
        recording = RecordingProvider(inner, archive)
        request = recording.prepare_complete_request('exact prompt')
        self.assertEqual(events, [])
        self.assertEqual(recording.complete_prepared(request), 'exact prompt:response')
        self.assertEqual([kind for kind, _ in events], ['provider_request', 'provider_response'])
        self.assertEqual(events[0][1]['prompt'], request.prompt)
        self.assertEqual(events[0][1]['call_id'], events[1][1]['call_id'])
        self.assertEqual(inner.calls, 1)

    def test_recording_prepared_failure_preserves_cause(self):
        events = []
        archive = SimpleNamespace(event=lambda kind, payload: events.append((kind, payload)))
        inner = Inner()
        error = RuntimeError('original failure')
        def fail(request):
            raise error
        inner.complete_prepared = fail
        recording = RecordingProvider(inner, archive)
        with self.assertRaises(RuntimeError) as raised:
            recording.complete_prepared(inner.prepare_complete_request('p'))
        self.assertIs(raised.exception, error)
        self.assertEqual([kind for kind, _ in events], ['provider_request', 'provider_error'])


if __name__ == '__main__':
    unittest.main()

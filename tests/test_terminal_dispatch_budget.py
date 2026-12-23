"""Terminal dispatch couples truthful read delivery with conservative admission."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_budget import ModelRuntimeBudget, current_model_budget, model_budget_scope
from onecode.kernel.model_provider import ModelOutputError, ModelProviderError
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, run_terminal_session


class DispatchBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        (self.workspace / 'a.py').write_text('VALUE = 1\n')

    def test_exact_cap_response_finish_is_processed(self):
        class Provider:
            manages_model_budget = True
            def complete(self, prompt):
                budget = current_model_budget()
                budget.before_request({'max_tokens': 256}, 1)
                budget.after_response({'usage': {'total_tokens': 1000}})
                return '{"action_type":"finish"}'
        result = run_terminal_session('inspect', self.workspace, Provider(), execution_scope='read_only',
            max_turns=1, runtime_budget=ModelRuntimeBudget(max_total_tokens=1000))
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['model_budget']['total_tokens'], 1000)

    def test_pre_wire_replanning_does_not_charge_or_deliver_discarded_full_view(self):
        from onecode.kernel.terminal_loop import _complete_planned_turn
        session = TerminalSession(self.workspace, 'inspect', max_turns=3)
        (self.workspace / 'a.py').write_text(''.join(f'VALUE_{i} = {i}\n' for i in range(500)))
        session.execute_action(TerminalAction('read_file', path='a.py', start_line=1, end_line=300))
        prompts = []
        class Provider:
            manages_model_budget = True
            def complete(self, prompt):
                prompts.append(prompt)
                budget = current_model_budget()
                budget.before_request({'messages': [{'content': prompt}], 'max_tokens': 256}, 1)
                budget.after_response({'usage': {'total_tokens': 100}})
                return '{"action_type":"finish"}'
        minimal = session.render_turn_prompt(global_read_budget_chars=0, include_fault_hints=False)
        limit = len(json.dumps({'messages': [{'content': minimal}], 'max_tokens': 256}).encode()) + 650
        budget = ModelRuntimeBudget(max_total_tokens=limit)
        with model_budget_scope(budget):
            prompt, text, error = _complete_planned_turn(Provider(), session)
        self.assertIsNone(error)
        self.assertIn('finish', text)
        self.assertGreater(len(prompts), 1)
        self.assertEqual(budget.requests, 1)
        self.assertEqual(session.provider_retry_count, 0)
        self.assertEqual(prompt, prompts[-1])
        self.assertFalse(session.file_read_history['a.py']['lines'])
        self.assertIn('remaining_tokens', prompt)

    def test_only_received_response_commits_prompt_read_receipt(self):
        from onecode.kernel.terminal_loop import _complete_planned_turn
        for outcome in ('ok', 'http_error', 'truncated'):
            with self.subTest(outcome=outcome):
                session = TerminalSession(self.workspace, 'inspect', max_turns=3)
                session.execute_action(TerminalAction('read_file', path='a.py'))
                class Provider:
                    def complete(self, prompt, outcome=outcome):
                        if outcome == 'http_error':
                            error = ModelProviderError('not sent', status_code=401)
                            raise error
                        if outcome == 'truncated':
                            raise ModelOutputError('output_truncated')
                        return '{"action_type":"finish"}'
                with patch('onecode.kernel.terminal_loop._model_retry_backoff'):
                    _complete_planned_turn(Provider(), session)
                self.assertEqual(bool(session.file_read_history['a.py']['lines']), outcome != 'http_error')

    def test_builtin_adapter_plans_intermediate_view_and_records_only_one_wire(self):
        import io
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel import model_provider
        from onecode.kernel.terminal_loop import _complete_planned_turn
        session = TerminalSession(self.workspace, 'inspect', max_turns=3)
        (self.workspace / 'a.py').write_text(''.join(f'VALUE_{i} = {i}\n' for i in range(500)))
        session.execute_action(TerminalAction('read_file', path='a.py', start_line=1, end_line=300))
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 13)
        wire_prompts = []
        response = {'usage': {'total_tokens': 100}, 'choices': [{'finish_reason': 'stop',
                    'message': {'content': '{"action_type":"finish"}'}}]}
        def open_wire(request, **kwargs):
            body = json.loads(request.data)
            self.assertEqual(body['model'], 'chosen')
            wire_prompts.append(body['messages'][0]['content'])
            return io.BytesIO(json.dumps(response).encode())
        budget = ModelRuntimeBudget(max_total_tokens=6500)
        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), model_budget_scope(budget), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=open_wire), \
                patch('onecode.kernel.terminal_loop._classify_advisory_rule_keys', return_value=['fixture_rule']):
            prompt, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(error)
        self.assertIn('finish', text)
        self.assertEqual(wire_prompts, [prompt])
        self.assertEqual(budget.requests, 1)
        self.assertEqual(session.provider_retry_count, 0)
        self.assertTrue(session.file_read_history['a.py']['lines'])
        self.assertGreater(session._request_planning['read_capacity'], 0)
        self.assertLess(session._request_planning['read_capacity'], 7750)
        self.assertLessEqual(session._request_planning['search_attempts'], 18)
        self.assertLessEqual(session._request_planning['output_cap_checks'], session._request_planning['search_attempts'])
        self.assertEqual(session._request_planning['planning_attempts'],
                         session._request_planning['search_attempts'] + session._request_planning['output_cap_checks'])
        self.assertLessEqual(session._request_planning['planning_attempts'], 36)
        self.assertEqual(session.rule_telemetry['fixture_rule']['triggers'], 1)

    def test_callback_archive_contains_confirmed_delivery_as_separate_next_step_fact(self):
        events = []
        actions = iter(({'action_type': 'read_file', 'path': 'a.py'}, {'action_type': 'finish'}))
        class Provider:
            def complete(self, prompt):
                return json.dumps(next(actions))
        result = run_terminal_session('inspect', self.workspace, Provider(), execution_scope='read_only',
            max_turns=2, on_step=lambda step: events.append(json.loads(json.dumps(step.to_dict()))))
        self.assertEqual(result['status'], 'completed')
        self.assertFalse(events[0]['observation']['read_events'][0]['delivered'])
        delivered = events[1]['evidence']['prompt_delivery']
        self.assertEqual(delivered['status'], 'response_confirmed')
        self.assertEqual(delivered['read_views'][0]['path'], 'a.py')
        self.assertEqual(delivered['read_views'][0]['line_ranges'], [[1, 1]])
        self.assertEqual(len(delivered['prompt_sha256']), 64)

    def test_unfit_source_line_preserves_zero_view_and_reports_limit(self):
        import io
        from onecode.kernel import model_provider
        from onecode.kernel.terminal_loop import _complete_planned_turn
        (self.workspace / 'a.py').write_text('PAYLOAD = "' + 'x' * 9000 + '"\n')
        session = TerminalSession(self.workspace, 'inspect', max_turns=3)
        session.execute_action(TerminalAction('read_file', path='a.py', start_line=1, end_line=1))
        payload = {'choices': [{'message': {'content': '{"action_type":"finish"}'}, 'finish_reason': 'stop'}],
                   'usage': {'total_tokens': 100}}
        with model_budget_scope(ModelRuntimeBudget(max_total_tokens=6000)), \
                patch.object(model_provider._SAFE_OPENER, 'open', return_value=io.BytesIO(json.dumps(payload).encode())):
            prompt, _, error = _complete_planned_turn(model_provider.OpenAIChatCompletionsProvider('offline'), session)
        self.assertIsNone(error)
        self.assertEqual(session._request_planning['read_capacity'], 0)
        self.assertFalse(session.file_read_history['a.py']['lines'])
        self.assertIn('No source view fits', prompt)

    def test_planning_provider_uses_36k_read_budget_and_env_override_without_affecting_legacy(self):
        import io
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import (
            DEFAULT_PLANNED_READ_BUDGET_CHARS,
            _complete_planned_turn,
            _effective_read_budget_chars,
        )

        class LegacyProvider:
            pass

        class PlanningProvider:
            supports_request_planning = True

        with patch.dict('os.environ', {}, clear=True):
            self.assertEqual(_effective_read_budget_chars(LegacyProvider()), 15500)
            self.assertEqual(_effective_read_budget_chars(PlanningProvider()), DEFAULT_PLANNED_READ_BUDGET_CHARS)
            self.assertEqual(DEFAULT_PLANNED_READ_BUDGET_CHARS, 36000)
        with patch.dict('os.environ', {'ONECODE_READ_BUDGET_CHARS': '24000'}):
            self.assertEqual(_effective_read_budget_chars(LegacyProvider()), 24000)
        with patch.dict('os.environ', {'ONECODE_READ_BUDGET_CHARS': '999999'}):
            self.assertEqual(_effective_read_budget_chars(PlanningProvider()), 131072)

        # ~25K-char 5-file workspace fits completely with 0 omissions under planning provider.
        for idx in range(5):
            (self.workspace / f'mod_{idx}.py').write_text(
                ''.join(f'LINE_{idx}_{n} = "{idx}-' + 'x' * 40 + '"\n' for n in range(100))
            )
        session = TerminalSession(self.workspace, 'inspect', max_turns=6)
        for idx in range(5):
            obs = session.execute_action(TerminalAction('read_file', path=f'mod_{idx}.py'))
            self.assertEqual(obs.status, 'ok')
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        payload = {'choices': [{'message': {'content': '{"action_type":"finish"}'}, 'finish_reason': 'stop'}],
                   'usage': {'total_tokens': 200}}
        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                patch.object(model_provider._SAFE_OPENER, 'open', return_value=io.BytesIO(json.dumps(payload).encode())):
            _, _, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(error)
        self.assertEqual(session._request_planning['read_capacity'], 36000)
        self.assertEqual(session._last_view_plan.omissions, ())

        # Under a tight ModelRuntimeBudget, the planner still shrinks cleanly below 36000.
        tight_session = TerminalSession(self.workspace, 'inspect', max_turns=6)
        for idx in range(5):
            tight_session.execute_action(TerminalAction('read_file', path=f'mod_{idx}.py'))
        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=16000)), \
                patch.object(model_provider._SAFE_OPENER, 'open', return_value=io.BytesIO(json.dumps(payload).encode())):
            _, _, error = _complete_planned_turn(adapter, tight_session)
        self.assertIsNone(error)
        self.assertLess(tight_session._request_planning['read_capacity'], 36000)

    def test_unspecified_end_line_reads_260_line_file_in_one_turn(self):
        (self.workspace / 'long_test.py').write_text(''.join(f'row_{i} = {i}\n' for i in range(1, 261)))
        session = TerminalSession(self.workspace, 'inspect', max_turns=3)
        obs = session.execute_action(TerminalAction('read_file', path='long_test.py'))
        self.assertEqual(obs.status, 'ok')
        self.assertEqual(obs.read_events[0]['start_line'], 1)
        self.assertEqual(obs.read_events[0]['end_line'], 260)
        self.assertIn('row_260 = 260', obs.output)

    def test_inner_wire_retries_counted_in_provider_retry_count(self):
        import io
        import urllib.error
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import _complete_planned_turn

        ok_payload = {
            'choices': [{'message': {'content': '{"action_type":"finish"}'}, 'finish_reason': 'stop'}],
            'usage': {'total_tokens': 50},
        }
        attempts = {'n': 0}

        def flake_503_once(req, **kwargs):
            attempts['n'] += 1
            if attempts['n'] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, 'Service Unavailable', None, io.BytesIO(b'busy'))
            return io.BytesIO(json.dumps(ok_payload).encode())

        session = TerminalSession(self.workspace, 'inspect', max_turns=3)
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                model_budget_scope(ModelRuntimeBudget(max_requests=20)), \
                patch.object(model_provider, '_model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=flake_503_once):
            _, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(error)
        self.assertIn('finish', text)
        self.assertEqual(session.provider_retry_count, 1)
        self.assertEqual(session._request_planning['wire_dispatch']['attempts'], 2)

        fail_session = TerminalSession(self.workspace, 'inspect', max_turns=3)
        err_503 = urllib.error.HTTPError('https://x.test', 503, 'Service Unavailable', None, io.BytesIO(b'down'))
        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                model_budget_scope(ModelRuntimeBudget(max_requests=20)), \
                patch.object(model_provider, '_model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=err_503):
            _, text, error = _complete_planned_turn(adapter, fail_session)
        self.assertIsNone(text)
        self.assertIsNotNone(error)
        self.assertEqual(fail_session.provider_retry_count, 2)
        self.assertEqual(fail_session._request_planning['wire_dispatch']['attempts'], 3)

    def _five_file_session(self):
        for idx in range(5):
            (self.workspace / f'mod_{idx}.py').write_text(
                ''.join(f'LINE_{idx}_{n} = "{idx}-' + 'x' * 40 + '"\n' for n in range(100))
            )
        session = TerminalSession(self.workspace, 'inspect', max_turns=6)
        for idx in range(5):
            session.execute_action(TerminalAction('read_file', path=f'mod_{idx}.py'))
        return session

    def test_frozen_http_524_triggers_adaptive_read_capacity_downgrade_and_persists_session_cap(self):
        import io
        import urllib.error
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import _complete_planned_turn, _effective_read_budget_chars

        session = self._five_file_session()
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        ok_payload = {
            'choices': [{'message': {'content': '{"action_type":"finish"}'}, 'finish_reason': 'stop'}],
            'usage': {'total_tokens': 200},
        }
        wire_bodies: list[bytes] = []

        def timeout_first_then_ok(req, **kwargs):
            wire_bodies.append(bytes(req.data))
            if len(wire_bodies) == 1:
                raise urllib.error.HTTPError(req.full_url, 524, 'Origin Time-out', None, io.BytesIO(b''))
            return io.BytesIO(json.dumps(ok_payload).encode())

        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                model_budget_scope(ModelRuntimeBudget(max_requests=20)), \
                patch('onecode.kernel.terminal_loop._model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=timeout_first_then_ok):
            _, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(error)
        self.assertIn('finish', text)
        self.assertEqual(session.provider_retry_count, 1)
        self.assertEqual(len(wire_bodies), 2)
        self.assertLess(len(wire_bodies[1]), len(wire_bodies[0]))
        rp = session._request_planning
        self.assertEqual(rp['read_capacity'], 20000)
        self.assertEqual(rp['wire_dispatch']['body_sha256'], rp['body_sha256'])
        self.assertEqual(rp['timeout_downgrades'][0]['status_code'], 524)
        self.assertEqual(_effective_read_budget_chars(adapter, session), 20000)

    def test_frozen_http_524_under_hard_token_budget_does_not_retry(self):
        import io
        import urllib.error
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import _complete_planned_turn

        session = self._five_file_session()
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        wire_bodies: list[bytes] = []

        def always_524(req, **kwargs):
            wire_bodies.append(bytes(req.data))
            raise urllib.error.HTTPError(req.full_url, 524, 'Origin Time-out', None, io.BytesIO(b''))

        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=50000)), \
                patch('onecode.kernel.terminal_loop._model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=always_524):
            _, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(text)
        self.assertIsNotNone(error)
        self.assertEqual(len(wire_bodies), 1)
        self.assertEqual(session.provider_retry_count, 0)
        rp = session._request_planning
        self.assertEqual(rp['wire_dispatch']['body_sha256'], rp['body_sha256'])

    def test_frozen_http_524_exhausts_at_three_total_wire_attempts(self):
        import io
        import urllib.error
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import _complete_planned_turn

        session = self._five_file_session()
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        wire_bodies: list[bytes] = []

        def always_524(req, **kwargs):
            wire_bodies.append(bytes(req.data))
            raise urllib.error.HTTPError(req.full_url, 524, 'Origin Time-out', None, io.BytesIO(b''))

        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                model_budget_scope(ModelRuntimeBudget(max_requests=20)), \
                patch('onecode.kernel.terminal_loop._model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=always_524):
            _, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(text)
        self.assertIsNotNone(error)
        self.assertEqual(len(wire_bodies), 3)
        self.assertLess(len(wire_bodies[1]), len(wire_bodies[0]))
        self.assertLess(len(wire_bodies[2]), len(wire_bodies[1]))
        self.assertEqual(session.provider_retry_count, 2)
        rp = session._request_planning
        self.assertEqual(rp['read_capacity'], 12000)
        self.assertEqual([d['to_read_capacity'] for d in rp['timeout_downgrades']], [20000, 12000])
        self.assertEqual(rp['wire_dispatch']['body_sha256'], rp['body_sha256'])

    def test_non_timeout_503_without_budget_does_not_double_retry_or_downgrade_read_capacity(self):
        import io
        import urllib.error
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import _complete_planned_turn, _effective_read_budget_chars

        session = self._five_file_session()
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        wire_bodies: list[bytes] = []

        def always_503(req, **kwargs):
            wire_bodies.append(bytes(req.data))
            raise urllib.error.HTTPError(req.full_url, 503, 'Service Unavailable', None, io.BytesIO(b'busy'))

        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                patch.object(model_provider, '_model_retry_backoff'), \
                patch('onecode.kernel.terminal_loop._model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=always_503):
            _, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(text)
        self.assertIsNotNone(error)
        self.assertEqual(len(wire_bodies), 3)
        self.assertEqual(session.provider_retry_count, 2)
        self.assertNotIn('timeout_downgrades', session._request_planning)
        self.assertEqual(_effective_read_budget_chars(adapter, session), 36000)

    def test_stream_disconnect_without_budget_does_not_multiply_inner_and_outer_retries(self):
        import http.client
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import _complete_planned_turn

        session = self._five_file_session()
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        wire_bodies: list[bytes] = []

        def always_disconnect(req, **kwargs):
            wire_bodies.append(bytes(req.data))
            raise http.client.RemoteDisconnected('closed')

        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                patch.object(model_provider, '_model_retry_backoff'), \
                patch('onecode.kernel.terminal_loop._model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=always_disconnect):
            _, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(text)
        self.assertIsNotNone(error)
        self.assertEqual(len(wire_bodies), 3)
        self.assertEqual(session.provider_retry_count, 2)

    def test_timeout_read_ladder_skips_negligible_step_and_preserves_session_floor(self):
        import io
        import urllib.error
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import (
            _complete_planned_turn,
            _effective_read_budget_chars,
            _next_timeout_read_capacity,
        )

        self.assertEqual(_next_timeout_read_capacity(36000, 21000), 12000)

        session = self._five_file_session()
        setattr(session, '_adaptive_read_budget_chars', 12000)
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        ok_payload = {
            'choices': [{'message': {'content': '{"action_type":"finish"}'}, 'finish_reason': 'stop'}],
            'usage': {'total_tokens': 200},
        }
        wire_bodies: list[bytes] = []

        def timeout_once_then_ok(req, **kwargs):
            wire_bodies.append(bytes(req.data))
            if len(wire_bodies) == 1:
                raise urllib.error.HTTPError(req.full_url, 524, 'Origin Time-out', None, io.BytesIO(b''))
            return io.BytesIO(json.dumps(ok_payload).encode())

        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                patch('onecode.kernel.terminal_loop._model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=timeout_once_then_ok):
            _, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(error)
        self.assertIn('finish', text)
        self.assertEqual(len(wire_bodies), 2)
        self.assertEqual(session._request_planning['read_capacity'], 6000)
        self.assertEqual(_effective_read_budget_chars(adapter, session), 12000)

    def test_adaptive_read_budget_recovers_after_two_clean_turns(self):
        import io
        import urllib.error
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import (
            _complete_planned_turn,
            _effective_read_budget_chars,
            _maybe_recover_adaptive_read_budget,
        )

        session = self._five_file_session()
        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        ok_payload = {
            'choices': [{'message': {'content': '{"action_type":"finish"}'}, 'finish_reason': 'stop'}],
            'usage': {'total_tokens': 200},
        }
        calls = 0

        def timeout_first_then_ok(req, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise urllib.error.HTTPError(req.full_url, 524, 'Origin Time-out', None, io.BytesIO(b''))
            return io.BytesIO(json.dumps(ok_payload).encode())

        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                patch('onecode.kernel.terminal_loop._model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=timeout_first_then_ok):
            _, _, err1 = _complete_planned_turn(adapter, session)
            self.assertIsNone(err1)
            self.assertEqual(_effective_read_budget_chars(adapter, session), 20000)
            _, _, err2 = _complete_planned_turn(adapter, session)
            self.assertIsNone(err2)
            self.assertEqual(_effective_read_budget_chars(adapter, session), 20000)
            _, _, err3 = _complete_planned_turn(adapter, session)
            self.assertIsNone(err3)
            self.assertEqual(_effective_read_budget_chars(adapter, session), 36000)

        # Direct step-up check from 12000 -> 20000 -> 36000
        setattr(session, '_adaptive_read_budget_chars', 12000)
        _maybe_recover_adaptive_read_budget(session, had_timeout_downgrade=False)
        self.assertEqual(_effective_read_budget_chars(adapter, session), 12000)
        _maybe_recover_adaptive_read_budget(session, had_timeout_downgrade=False)
        self.assertEqual(_effective_read_budget_chars(adapter, session), 20000)
        _maybe_recover_adaptive_read_budget(session, had_timeout_downgrade=False)
        self.assertEqual(_effective_read_budget_chars(adapter, session), 20000)
        _maybe_recover_adaptive_read_budget(session, had_timeout_downgrade=False)
        self.assertEqual(_effective_read_budget_chars(adapter, session), 36000)

    def test_timeout_from_36k_never_persists_session_cap_below_20k(self):
        import io
        import urllib.error
        from onecode.kernel import model_provider
        from onecode.kernel.model_terminal import _TerminalProviderAdapter
        from onecode.kernel.terminal_loop import (
            _complete_planned_turn,
            _effective_read_budget_chars,
            _next_timeout_read_capacity,
        )
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot

        for idx in range(3):
            (self.workspace / f'mid_{idx}.py').write_text(
                ''.join(f'LINE_{idx}_{n} = "{idx}-' + 'x' * 40 + '"\n' for n in range(100))
            )
        session = TerminalSession(self.workspace, 'inspect', max_turns=6)
        for idx in range(3):
            session.execute_action(TerminalAction('read_file', path=f'mid_{idx}.py'))
        full_cost = capture_prompt_snapshot(session, include_fault_hints=False).source.full_cost
        self.assertEqual(_next_timeout_read_capacity(36000, full_cost), 12000)

        adapter = _TerminalProviderAdapter(model_provider.OpenAIChatCompletionsProvider('offline-key'), 'chosen', 15.0)
        ok_payload = {
            'choices': [{'message': {'content': '{"action_type":"finish"}'}, 'finish_reason': 'stop'}],
            'usage': {'total_tokens': 200},
        }
        calls = 0

        def timeout_first_then_ok(req, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise urllib.error.HTTPError(req.full_url, 524, 'Origin Time-out', None, io.BytesIO(b''))
            return io.BytesIO(json.dumps(ok_payload).encode())

        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}), \
                patch('onecode.kernel.terminal_loop._model_retry_backoff'), \
                patch.object(model_provider._SAFE_OPENER, 'open', side_effect=timeout_first_then_ok):
            _, text, error = _complete_planned_turn(adapter, session)
        self.assertIsNone(error)
        self.assertIn('finish', text)
        self.assertEqual(session._request_planning['read_capacity'], 12000)
        self.assertEqual(_effective_read_budget_chars(adapter, session), 20000)


if __name__ == '__main__':
    unittest.main()

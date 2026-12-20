"""Admission must not erase received results or the cause of failed wire attempts."""
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from onecode.kernel import model_provider as provider
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope


class BudgetAdmissionLifecycleTests(unittest.TestCase):
    def test_exact_token_cap_settles_received_response_before_next_admission_stops(self):
        budget = ModelRuntimeBudget(max_total_tokens=1000)
        budget.before_request({'max_tokens': 100}, 10)
        budget.after_response({'usage': {'prompt_tokens': 900, 'completion_tokens': 100, 'total_tokens': 1000}})
        budget.check_processing()
        with self.assertRaises(provider.ModelResourceBudgetExceeded):
            budget.before_request({'max_tokens': 100}, 10)
        self.assertEqual(budget.requests, 1)
        self.assertEqual(budget.total_tokens, 1000)

    def test_exact_reported_cost_is_usable_but_excess_remains_blocked(self):
        budget = ModelRuntimeBudget(max_cost_usd=0.001, input_cost_per_million=1, output_cost_per_million=1)
        budget.before_request({'max_tokens': 100}, 10)
        budget.after_response({'usage': {'total_tokens': 10, 'cost_usd': 0.001}})
        budget.check_processing()
        with self.assertRaises(provider.ModelResourceBudgetExceeded):
            budget.check()
        excess = ModelRuntimeBudget(max_total_tokens=1000)
        excess.before_request({'max_tokens': 100}, 10)
        with self.assertRaises(provider.ModelResourceBudgetExceeded):
            excess.after_response({'usage': {'total_tokens': 1001}})
        self.assertEqual(excess.total_tokens, 1001)

    def test_processing_still_enforces_elapsed_deadline(self):
        with patch('onecode.kernel.model_budget.time.monotonic', return_value=10):
            budget = ModelRuntimeBudget(max_wallclock_seconds=1)
        with patch('onecode.kernel.model_budget.time.monotonic', return_value=11):
            with self.assertRaises(provider.ModelResourceBudgetExceeded):
                budget.check_processing()

    def test_tiny_implicit_action_cap_is_rejected_before_any_wire(self):
        body = {'messages': [{'content': 'x' * 300}], 'max_tokens': 4096}
        budget = ModelRuntimeBudget(max_total_tokens=len(json.dumps(body).encode()) + 1)
        with self.assertRaises(provider.ModelResourceBudgetExceeded) as raised:
            budget.before_request(body, 10)
        error = raised.exception
        self.assertEqual(type(error).__name__, 'ModelRequestAdmissionError')
        self.assertTrue(error.compactable)
        self.assertEqual(error.planning_facts['minimum_output_tokens'], 256)
        self.assertLess(error.planning_facts['max_prompt_bytes'], error.planning_facts['prompt_token_bound'])
        self.assertEqual(budget.requests, 0)
        self.assertIsNone(budget._reservation)

    def test_explicit_small_output_cap_is_respected(self):
        budget = ModelRuntimeBudget(max_total_tokens=1000)
        body, _ = budget.before_request({'max_tokens': 16}, 10)
        self.assertEqual(body['max_tokens'], 16)

    def test_pure_planner_and_replanning_do_not_charge_requests(self):
        body = {'messages': [{'content': 'x' * 600}], 'max_tokens': 4096}
        budget = ModelRuntimeBudget(max_total_tokens=600)
        with self.assertRaises(provider.ModelResourceBudgetExceeded):
            budget.plan_request(body, 10)
        plan = budget.plan_request({'messages': [], 'max_tokens': 4096}, 10)
        self.assertGreaterEqual(plan.output_token_bound, 256)
        self.assertEqual(plan.max_prompt_bytes, 344)
        self.assertEqual(plan.remaining_tokens, 600)
        self.assertEqual(body['max_tokens'], 4096)
        self.assertEqual(budget.requests, 0)
        self.assertIsNone(budget._reservation)

    def test_planner_keeps_utf8_byte_reserve_without_observed_token_ratio(self):
        body = {'messages': [{'content': '汉字' * 300}], 'max_tokens': 256}
        budget = ModelRuntimeBudget(max_total_tokens=1000)
        with self.assertRaises(provider.ModelResourceBudgetExceeded) as raised:
            budget.plan_request(body, 10)
        self.assertGreater(raised.exception.planning_facts['prompt_token_bound'], len(json.dumps(body, ensure_ascii=False)))

    def test_http_cause_survives_unknown_usage_and_never_retries_or_falls_back(self):
        for status in (401, 429, 503):
            with self.subTest(status=status):
                wire_error = urllib.error.HTTPError('https://x.test', status, 'original failure', None,
                                                   io.BytesIO(b'original provider detail'))
                budget = ModelRuntimeBudget(max_total_tokens=10000)
                with model_budget_scope(budget), \
                        patch.object(provider._SAFE_OPENER, 'open', side_effect=wire_error) as opener, \
                        patch.object(provider, '_fallback_channel_config', return_value=('https://fallback.test', 'key', None)), \
                        patch.object(provider.time, 'sleep') as sleep:
                    with self.assertRaises(provider.ModelProviderError) as raised:
                        provider._post_model_json('https://x.test', 'key', {'max_tokens': 256}, 1)
                error = raised.exception
                self.assertNotIsInstance(error, provider.ModelResourceBudgetExceeded)
                self.assertEqual(error.status_code, status)
                self.assertEqual(error.response_text, 'original provider detail')
                self.assertIs(error.__cause__, wire_error)
                self.assertFalse(error.retryable)
                self.assertTrue(error.budget_state['usage_unresolved'])
                self.assertGreater(budget.total_tokens, 0)
                self.assertEqual(opener.call_count, 1)
                sleep.assert_not_called()
                with self.assertRaises(provider.ModelResourceBudgetExceeded):
                    budget.before_request({'max_tokens': 256}, 1)

    def test_malformed_wire_response_keeps_conservative_unknown_usage_charge(self):
        budget = ModelRuntimeBudget(max_total_tokens=10000)
        with model_budget_scope(budget), patch.object(provider._SAFE_OPENER, 'open', return_value=io.BytesIO(b'{broken')):
            with self.assertRaisesRegex(provider.ModelProviderError, 'not valid JSON'):
                provider._post_model_json_direct('https://x.test', 'key', {'max_tokens': 256}, 1)
        self.assertTrue(budget.usage_unresolved)
        self.assertGreaterEqual(budget.total_tokens, 256)
        self.assertEqual(budget.requests, 1)

    def test_http_cause_survives_error_body_timeout(self):
        wire_error = urllib.error.HTTPError('https://x.test', 503, 'original failure', None, io.BytesIO(b'detail'))
        budget = ModelRuntimeBudget(max_total_tokens=10000)
        with model_budget_scope(budget), patch.object(provider._SAFE_OPENER, 'open', side_effect=wire_error), \
                patch.object(provider, '_read_http_error_body', side_effect=provider.ModelProviderTimeout('body timed out')):
            with self.assertRaises(provider.ModelProviderError) as raised:
                provider._post_model_json_direct('https://x.test', 'key', {'max_tokens': 256}, 1)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIs(raised.exception.__cause__, wire_error)
        self.assertFalse(raised.exception.retryable)

    def test_settled_wire_response_at_exact_cap_reaches_caller_once(self):
        budget = ModelRuntimeBudget(max_total_tokens=1000)
        payload = {'usage': {'prompt_tokens': 990, 'completion_tokens': 10, 'total_tokens': 1000},
                   'choices': [{'finish_reason': 'stop', 'message': {'content': '{"action":"finish"}'}}]}
        with model_budget_scope(budget), patch.object(provider._SAFE_OPENER, 'open', return_value=io.BytesIO(json.dumps(payload).encode())) as opener:
            result = provider._post_model_json_direct('https://x.test', 'key', {'max_tokens': 256}, 1)
            self.assertEqual(provider._chat_message_text(result), '{"action":"finish"}')
            with self.assertRaises(provider.ModelResourceBudgetExceeded):
                provider._post_model_json_direct('https://x.test', 'key', {'max_tokens': 256}, 1)
        self.assertEqual(opener.call_count, 1)

    def test_http_status_survives_a_deadline_expiring_during_retry_backoff(self):
        budget = ModelRuntimeBudget(max_wallclock_seconds=0.01)
        error = urllib.error.HTTPError('https://x.test', 503, 'upstream unavailable', None, io.BytesIO(b'retry later'))
        with model_budget_scope(budget), patch.object(provider._SAFE_OPENER, 'open', side_effect=error) as opener:
            with self.assertRaises(provider.ModelProviderError) as raised:
                provider._post_model_json_direct('https://x.test', 'key', {'max_tokens': 256}, 1)
        self.assertNotIsInstance(raised.exception, provider.ModelResourceBudgetExceeded)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.response_text, 'retry later')
        self.assertIn('wallclock', raised.exception.budget_state['stop_reason'])
        self.assertIs(raised.exception.__cause__, error)
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(opener.call_count, 1)

    def test_http_status_survives_request_limit_before_retry_dispatch(self):
        budget = ModelRuntimeBudget(max_requests=1)
        error = urllib.error.HTTPError('https://x.test', 503, 'upstream unavailable', None, io.BytesIO(b'retry later'))
        with model_budget_scope(budget), patch.object(provider._SAFE_OPENER, 'open', side_effect=error) as opener, \
                patch.object(provider.time, 'sleep'):
            with self.assertRaises(provider.ModelProviderError) as raised:
                provider._post_model_json_direct('https://x.test', 'key', {'max_tokens': 256}, 1)
        self.assertNotIsInstance(raised.exception, provider.ModelResourceBudgetExceeded)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn('request budget', raised.exception.budget_state['stop_reason'])
        self.assertIs(raised.exception.__cause__, error)
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(opener.call_count, 1)


if __name__ == '__main__':
    unittest.main()

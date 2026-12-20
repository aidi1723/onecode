"""A shared logical-turn budget caps every primary/fallback wire attempt."""
import unittest
from unittest.mock import patch

from onecode.kernel.model_provider import ModelResourceBudgetExceeded


class ModelRuntimeBudgetTests(unittest.TestCase):
    def test_wire_attempt_limit_shared_across_nested_scopes(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope, begin_model_turn
        budget = ModelRuntimeBudget(max_requests=10, max_attempts_per_turn=3)
        with model_budget_scope(budget), begin_model_turn():
            for _ in range(3):
                with model_budget_scope(None):
                    budget.before_request({'messages': [], 'max_tokens': 5}, 10)
                    budget.after_response({'usage': {'total_tokens': 1}})
            with self.assertRaises(ModelResourceBudgetExceeded):
                budget.before_request({}, 10)
        self.assertEqual(budget.requests, 3)

    def test_token_cap_clamps_output_and_missing_usage_stops_next_request(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget
        budget = ModelRuntimeBudget(max_total_tokens=400)
        body, _ = budget.before_request({'messages': [{'content': 'x'}], 'max_tokens': 4096}, 10)
        self.assertLess(body['max_tokens'], 4096)
        self.assertGreaterEqual(body['max_tokens'], 256)
        budget.after_response({})
        with self.assertRaisesRegex(ModelResourceBudgetExceeded, 'usage'):
            budget.before_request({'max_tokens': 1}, 10)

    def test_wallclock_deadline_clamps_socket_and_stops_expired_request(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget
        with patch('onecode.kernel.model_budget.time.monotonic', return_value=10):
            budget = ModelRuntimeBudget(max_wallclock_seconds=5)
        with patch('onecode.kernel.model_budget.time.monotonic', return_value=13):
            _, timeout = budget.before_request({}, 60)
        self.assertEqual(timeout, 2)
        with patch('onecode.kernel.model_budget.time.monotonic', return_value=15):
            with self.assertRaises(ModelResourceBudgetExceeded):
                budget.check()

    def test_cost_cap_requires_known_rates_and_reserves_before_dispatch(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget
        with self.assertRaises(ValueError):
            ModelRuntimeBudget(max_cost_usd=1)
        budget = ModelRuntimeBudget(max_cost_usd=0.00001, input_cost_per_million=1, output_cost_per_million=1)
        with self.assertRaises(ModelResourceBudgetExceeded):
            budget.before_request({'messages': [{'content': 'lots of prompt'}], 'max_tokens': 100}, 10)
        self.assertEqual(budget.requests, 0)

    def test_deadline_expiring_during_reservation_never_dispatches(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget
        with patch('onecode.kernel.model_budget.time.monotonic', return_value=10):
            budget = ModelRuntimeBudget(max_wallclock_seconds=5)
        with patch('onecode.kernel.model_budget.time.monotonic', side_effect=[14, 16]):
            with self.assertRaises(ModelResourceBudgetExceeded):
                budget.before_request({}, 60)
        self.assertEqual(budget.requests, 0)

    def test_inconsistent_total_usage_cannot_undercount_reported_components(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget
        budget = ModelRuntimeBudget(max_total_tokens=1000)
        budget.before_request({'max_tokens': 50}, 10)
        with self.assertRaises(ModelResourceBudgetExceeded):
            budget.after_response({'usage': {'total_tokens': 1, 'prompt_tokens': 1000, 'completion_tokens': 1000}})
        self.assertEqual(budget.total_tokens, 2000)

    def test_failed_request_is_not_free_when_usage_is_unknown(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget
        budget = ModelRuntimeBudget(max_total_tokens=1000)
        budget.before_request({'messages': [], 'max_tokens': 50}, 10)
        budget.request_failed()
        with self.assertRaises(ModelResourceBudgetExceeded):
            budget.before_request({'messages': [], 'max_tokens': 50}, 10)

    def test_custom_provider_cannot_claim_hard_token_or_time_limit_without_controlled_transport(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope, budget_provider_call
        for limits in ({'max_total_tokens': 1000}, {'max_wallclock_seconds': 1}):
            with self.subTest(limits=limits), model_budget_scope(ModelRuntimeBudget(**limits)):
                calls = []
                with self.assertRaises(ModelResourceBudgetExceeded):
                    budget_provider_call(object(), 'prompt', lambda calls=calls: calls.append(True))
                self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main()

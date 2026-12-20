"""Output space survives source-prefix shrinking; planning never dispatches."""
import hashlib
import json
import unittest
from unittest.mock import patch

from onecode.kernel.model_budget import (
    ModelRuntimeBudget,
    model_budget_scope,
    model_request_body_bound,
)
from onecode.kernel.model_provider import (
    ModelRequestAdmissionError,
    OpenAIChatCompletionsProvider,
)
from onecode.kernel.terminal_request_planning import plan_terminal_view
from onecode.kernel.terminal_view_plan import ContextBlock, ViewPlan


class OutputReservePlanningTests(unittest.TestCase):
    """Use complete numbered rows and real provider/body budget calculations."""

    def setUp(self):
        self.environment = patch.dict('os.environ', {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.provider = OpenAIChatCompletionsProvider('offline')
        self.focus = 2000
        self.minimum = 200
        self.maximum = 3000
        self.rendered = []

    def render(self, capacity, auxiliary, stage):
        self.rendered.append((capacity, auxiliary, stage))
        # Every row is exactly 100 characters; an incomplete row never appears.
        rows = tuple(f'{index:04d}|'.ljust(99, 'x') + '\n'
                     for index in range(1, capacity // 100 + 1))
        blocks = [ContextBlock('contract', 0, 'mandatory contract ' * 8)]
        if rows:
            blocks.append(ContextBlock('source', 1, ''.join(rows)))
        if auxiliary:
            blocks.append(ContextBlock('advice', 3, 'optional ' * 200))
        visible = (('source.py', 'a' * 64, frozenset(range(1, len(rows) + 1))),) if rows else ()
        return ViewPlan('revision', 'policy', tuple(blocks), read_capacity=capacity,
                        stage=stage, visible=visible)

    def body_bound(self, capacity, requested):
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': str(requested)}):
            view = self.render(capacity, False, 'shrink_l1').with_output_allowance(
                requested, requested, max(0, self.focus - capacity))
            return model_request_body_bound(self.provider.prepare_complete_request(view.serialize()).body)

    def plan(self, budget, requested=4096, attempts=18):
        self.rendered.clear()
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': str(requested)}), \
                model_budget_scope(budget), patch.object(self.provider, 'complete') as send:
            result = plan_terminal_view(
                self.provider, self.render, focus_capacity=self.focus,
                minimum_focus_capacity=self.minimum, max_read_capacity=self.maximum,
                max_planning_attempts=attempts,
            )
        send.assert_not_called()
        self.assertEqual(budget.requests, 0)
        self.assertEqual(budget.total_tokens, 0)
        self.assertIsNone(budget._reservation)
        self.assertLessEqual(result.search_attempts, attempts)
        self.assertLessEqual(result.output_cap_checks, result.search_attempts)
        self.assertEqual(result.planning_attempts, result.search_attempts + result.output_cap_checks)
        self.assertFalse(any(block.level == 3 for block in result.view_plan.blocks))
        frozen = result.prepared_turn
        self.assertEqual(frozen.body_sha256, hashlib.sha256(frozen.wire_body_bytes).hexdigest())
        self.assertEqual(json.loads(frozen.wire_body_bytes), result.prepared_request.body)
        self.assertEqual(result.prepared_request.body['messages'][0]['content'], result.prompt)
        self.assertEqual(result.prepared_request.body['max_tokens'], result.budget_plan.output_token_bound)
        self.assertIn(f'actual={result.budget_plan.output_token_bound:012d}', result.prompt)
        self.assertIn(f'focus_capacity_shortfall={max(0, self.focus - result.read_capacity):012d}', result.prompt)
        return result

    @staticmethod
    def visible_lines(result):
        return set().union(*(lines for _, _, lines in result.view_plan.visible))

    def test_full_focus_must_not_take_output_when_a_smaller_prefix_preserves_target(self):
        requested = 4096
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(1000, requested) + requested)
        result = self.plan(budget, requested)
        self.assertEqual(result.budget_plan.output_token_bound, requested)
        self.assertGreaterEqual(result.read_capacity, self.minimum)
        self.assertLess(result.read_capacity, self.focus)
        self.assertEqual(self.visible_lines(result), set(range(1, 11)))

    def test_shrink_l1_retains_requested_output_instead_of_refilling_to_hard_floor(self):
        self.focus, self.maximum = 10000, 12000
        requested = 4096
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(1000, requested) + requested)
        result = self.plan(budget, requested)
        self.assertEqual(result.budget_plan.output_token_bound, requested)
        self.assertEqual(self.visible_lines(result), set(range(1, 11)))

    def test_minimum_focus_survives_when_only_degraded_output_fits_and_is_not_refilled(self):
        requested = 4096
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(self.minimum, requested) + 700)
        result = self.plan(budget, requested)
        self.assertEqual(result.read_capacity, self.minimum)
        self.assertEqual(self.visible_lines(result), {1, 2})
        self.assertEqual(result.budget_plan.output_token_bound, 700)

    def test_minimum_focus_with_degraded_output_precedes_zero_with_full_target(self):
        self.minimum, self.focus, self.maximum = 1000, 3000, 4000
        requested = 512
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(self.minimum, requested) + 500)
        result = self.plan(budget, requested)
        self.assertEqual(result.read_capacity, self.minimum)
        self.assertEqual(result.budget_plan.output_token_bound, 500)
        self.assertEqual(self.visible_lines(result), set(range(1, 11)))

    def test_zero_with_target_can_expand_partial_source_without_spending_output(self):
        self.minimum, self.focus, self.maximum = 3000, 4000, 5000
        requested = 512
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(1000, requested) + requested)
        result = self.plan(budget, requested)
        self.assertEqual(result.budget_plan.output_token_bound, requested)
        self.assertEqual(self.visible_lines(result), set(range(1, 11)))
        self.assertLess(result.read_capacity, self.minimum)

    def test_zero_degraded_output_is_not_spent_on_source_refill(self):
        self.minimum, self.focus, self.maximum = 3000, 4000, 5000
        requested = 4096
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(0, requested) + 900)
        result = self.plan(budget, requested)
        self.assertEqual(result.read_capacity, 0)
        self.assertFalse(result.view_plan.visible)
        self.assertEqual(result.budget_plan.output_token_bound, 900)

    def test_cost_budget_preserves_requested_output_when_source_can_shrink(self):
        self.focus, self.maximum = 5000, 6000
        requested = 512
        limit = (self.body_bound(1000, requested) * 2 + requested * 7 + 3.5) / 1_000_000
        budget = ModelRuntimeBudget(max_cost_usd=limit, input_cost_per_million=2,
                                    output_cost_per_million=7)
        result = self.plan(budget, requested)
        self.assertEqual(result.budget_plan.output_token_bound, requested)
        self.assertEqual(self.visible_lines(result), set(range(1, 11)))
        self.assertLessEqual(result.budget_plan.reserve_cost_usd, limit)

    def test_oversized_focus_preserves_output_and_drops_optional_advice(self):
        self.focus, self.maximum = 10000, 3000
        requested = 4096
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(1000, requested) + requested)
        result = self.plan(budget, requested)
        self.assertEqual(result.budget_plan.output_token_bound, requested)
        self.assertEqual(self.visible_lines(result), set(range(1, 11)))
        self.assertLessEqual(result.read_capacity, self.maximum)
        self.assertFalse(any(auxiliary for _, auxiliary, _ in self.rendered))

    def test_explicit_small_cap_is_not_raised_to_an_invented_output_target(self):
        requested = 128
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(1000, requested) + requested)
        result = self.plan(budget, requested)
        self.assertEqual(result.budget_plan.output_token_bound, requested)
        self.assertEqual(result.budget_plan.minimum_output_tokens, requested)
        self.assertEqual(self.visible_lines(result), set(range(1, 11)))

    def test_six_candidate_limit_can_return_minimum_with_full_target(self):
        requested = 4096
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(1000, requested) + requested)
        result = self.plan(budget, requested, attempts=6)
        self.assertEqual(result.budget_plan.output_token_bound, requested)
        self.assertGreaterEqual(result.read_capacity, self.minimum)
        self.assertTrue({1, 2}.issubset(self.visible_lines(result)))

    def test_six_candidate_limit_returns_admitted_zero_instead_of_search_exhaustion(self):
        self.minimum, self.focus, self.maximum = 3000, 4000, 5000
        requested = 512
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(1000, requested) + requested)
        result = self.plan(budget, requested, attempts=6)
        self.assertEqual(result.read_capacity, 0)
        self.assertEqual(result.budget_plan.output_token_bound, requested)

    def test_required_contract_and_hard_floor_unfit_rejects_without_dispatch(self):
        requested = 4096
        budget = ModelRuntimeBudget(max_total_tokens=self.body_bound(0, requested) + 255)
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': str(requested)}), \
                model_budget_scope(budget), patch.object(self.provider, 'complete') as send:
            with self.assertRaises(ModelRequestAdmissionError) as raised:
                plan_terminal_view(self.provider, self.render, focus_capacity=self.focus,
                                   minimum_focus_capacity=self.minimum, max_read_capacity=self.maximum,
                                   max_planning_attempts=6)
        self.assertEqual(raised.exception.planning_facts['admission_reason'], 'minimum_contract_unfit')
        self.assertEqual(budget.requests, 0)
        self.assertIsNone(budget._reservation)
        send.assert_not_called()


if __name__ == '__main__':
    unittest.main()

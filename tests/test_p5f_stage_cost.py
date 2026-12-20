"""A hard-floor retry must preserve the admitted minimum stage's fixed text."""
import os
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


class OutputReserveStageCostTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {'ONECODE_MODEL_MAX_TOKENS': '512'}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.provider = OpenAIChatCompletionsProvider('offline')
        self.focus = 2000

    @staticmethod
    def render(capacity, auxiliary, stage):
        # Each stage has fixed non-source text, as the callback contract requires.
        blocks = [ContextBlock('fixed', 0, 'x' * 100)]
        if stage == 'output_degraded':
            blocks.append(ContextBlock('stage_fixed', 0, 'd' * 1000))
        rows = ''.join(f'{index:04d}|xxxx\n' for index in range(1, capacity // 10 + 1))
        if rows:
            blocks.append(ContextBlock('source', 1, rows))
        if auxiliary:
            blocks.append(ContextBlock('aux', 3, 'a' * 1000))
        visible = (('source.py', 'a' * 64, frozenset(range(1, capacity // 10 + 1))),) if rows else ()
        return ViewPlan('r', 'p', tuple(blocks), read_capacity=capacity,
                        stage=stage, visible=visible)

    def plan_with_admissible_minimum(self, minimum):
        view = self.render(minimum, False, 'shrink_l1').with_output_allowance(
            512, 512, self.focus - minimum)
        body = self.provider.prepare_complete_request(view.serialize()).body
        budget = ModelRuntimeBudget(max_total_tokens=model_request_body_bound(body) + 400)
        direct = budget.plan_request(body, 15)
        self.assertEqual(direct.output_token_bound, 400)
        with model_budget_scope(budget), patch.object(self.provider, 'complete') as dispatch:
            try:
                result = plan_terminal_view(
                    self.provider, self.render, focus_capacity=self.focus,
                    minimum_focus_capacity=minimum, max_read_capacity=3000,
                )
            except ModelRequestAdmissionError as error:
                self.fail(f'feasible minimum + 400 output was rejected: {error.planning_facts}')
        dispatch.assert_not_called()
        self.assertEqual(budget.requests, 0)
        self.assertIsNone(budget._reservation)
        return result

    def test_stage_specific_fixed_cost_does_not_discard_feasible_minimum_source(self):
        result = self.plan_with_admissible_minimum(200)
        self.assertEqual(result.read_capacity, 200)
        self.assertEqual(result.budget_plan.output_token_bound, 400)
        self.assertEqual(result.view_plan.visible[0][2], frozenset(range(1, 21)))

    def test_stage_specific_fixed_cost_does_not_reject_feasible_zero_minimum(self):
        result = self.plan_with_admissible_minimum(0)
        self.assertEqual(result.read_capacity, 0)
        self.assertEqual(result.budget_plan.output_token_bound, 400)
        self.assertFalse(result.view_plan.visible)


if __name__ == '__main__':
    unittest.main()

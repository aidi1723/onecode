"""A typed plan owns every prompt byte; preparation does not send or acknowledge."""
from dataclasses import FrozenInstanceError
import hashlib
import json
import unittest
from unittest.mock import patch

from onecode.kernel import terminal_request_planning as planning
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider, ModelRequestAdmissionError


class TypedViewPlanTests(unittest.TestCase):
    def api(self):
        import importlib.util
        self.assertIsNotNone(importlib.util.find_spec('onecode.kernel.terminal_view_plan'),
                             'typed immutable view boundary must exist')
        from onecode.kernel.terminal_view_plan import ContextBlock, ViewPlan
        return ContextBlock, ViewPlan

    def test_all_bytes_serialize_from_blocks_and_inputs_are_immutable(self):
        Block, Plan = self.api()
        blocks = (Block('contract', 0, 'goal'), Block('recovery', 0, 'Output recovery: one action'),
                  Block('budget', 0, 'Model resource budget: 1000'),
                  Block('source_limit', 0, 'Read view reduced: 439'))
        view = Plan('revision', 'policy', blocks)
        self.assertEqual(view.serialize(), '\n'.join(block.text for block in blocks))
        self.assertEqual(view.prompt_sha256, hashlib.sha256(view.serialize().encode()).hexdigest())
        with self.assertRaises(FrozenInstanceError):
            view.state_revision = 'changed'
        with self.assertRaises(FrozenInstanceError):
            blocks[0].text = 'changed'

    def test_reference_requires_final_nonoptional_target_and_dedup_is_exact(self):
        Block, Plan = self.api()
        identity = Block('run:host:revision:selection', 0, 'failed=[a,b] env=host revision=1')
        reference = Block('history:run', 2, 'See run', reference=identity.key)
        view = Plan('r', 'p', (identity, identity, reference))
        self.assertEqual(len(view.blocks), 2)
        with self.assertRaisesRegex(ValueError, 'reference'):
            Plan('r', 'p', (reference,))
        with self.assertRaisesRegex(ValueError, 'reference'):
            Plan('r', 'p', (Block(identity.key, 3, identity.text), reference))
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            Plan('r', 'p', (identity, Block(identity.key, 0, 'not the same identity')))


class LayeredPlanningTests(unittest.TestCase):
    def setup_view(self, mandatory=100, auxiliary=1200, focus=200, maximum=1000):
        Block, Plan = TypedViewPlanTests().api()
        rendered = []
        def render(capacity, include_auxiliary, stage):
            rendered.append((capacity, include_auxiliary, stage))
            blocks = [Block('required', 0, 'm' * mandatory)]
            if capacity:
                blocks.append(Block('source', 1 if capacity <= focus else 2, 's' * capacity))
            if include_auxiliary:
                blocks.append(Block('advisory', 3, 'a' * auxiliary))
            return Plan('r', 'p', tuple(blocks), read_capacity=capacity, stage=stage)
        return render, rendered

    def test_auxiliary_is_removed_before_source_or_target_output(self):
        render, rendered = self.setup_view()
        provider = OpenAIChatCompletionsProvider('offline')
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '512'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=2100)) as budget, \
                patch.object(provider, 'complete') as send:
            self.assertTrue(hasattr(planning, 'plan_terminal_view'), 'layered planner must exist')
            result = planning.plan_terminal_view(provider, render, focus_capacity=200,
                                                 minimum_focus_capacity=1, max_read_capacity=1000)
        self.assertEqual(result.read_capacity, 1000)
        self.assertEqual(result.stage, 'no_auxiliary')
        self.assertEqual(result.budget_plan.output_token_bound, 512)
        self.assertNotIn('a' * 20, result.prompt)
        self.assertEqual(rendered[0][:2], (1000, True))
        self.assertEqual(budget.requests, 0)
        self.assertIsNone(budget._reservation)
        send.assert_not_called()

    def test_l2_shrinks_before_any_focus_and_explicit_small_cap_is_preserved(self):
        render, _ = self.setup_view(auxiliary=0, focus=150, maximum=1200)
        provider = OpenAIChatCompletionsProvider('offline')
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '128'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=900)):
            self.assertTrue(hasattr(planning, 'plan_terminal_view'), 'layered planner must exist')
            result = planning.plan_terminal_view(provider, render, focus_capacity=150,
                                                 minimum_focus_capacity=1, max_read_capacity=1200)
        self.assertGreaterEqual(result.read_capacity, 150)
        self.assertLess(result.read_capacity, 1200)
        self.assertEqual(result.stage, 'shrink_l2')
        self.assertEqual(result.budget_plan.minimum_output_tokens, 128)
        self.assertEqual(result.budget_plan.output_token_bound, 128)

    def test_unfit_required_floor_rejects_without_a_request(self):
        render, _ = self.setup_view(mandatory=2000)
        provider = OpenAIChatCompletionsProvider('offline')
        with model_budget_scope(ModelRuntimeBudget(max_total_tokens=900)) as budget:
            self.assertTrue(hasattr(planning, 'plan_terminal_view'), 'layered planner must exist')
            with self.assertRaises(ModelRequestAdmissionError):
                planning.plan_terminal_view(provider, render, focus_capacity=200,
                                            minimum_focus_capacity=1, max_read_capacity=1000)
        self.assertEqual(budget.requests, 0)
        self.assertIsNone(budget._reservation)

    def test_frozen_body_records_distinct_canonical_and_wire_encoding(self):
        Block, Plan = TypedViewPlanTests().api()
        provider = OpenAIChatCompletionsProvider('offline')
        def render(capacity, include_auxiliary, stage):
            return Plan('r', 'p', (Block('unicode', 0, '汉字"\\\n'),), read_capacity=capacity, stage=stage)
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '128'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=1000)):
            self.assertTrue(hasattr(planning, 'plan_terminal_view'), 'layered planner must exist')
            result = planning.plan_terminal_view(provider, render, focus_capacity=0,
                                                 minimum_focus_capacity=0, max_read_capacity=0)
        frozen = result.prepared_turn
        self.assertIsNotNone(frozen)
        self.assertNotEqual(frozen.admission_body_bytes, frozen.wire_body_bytes)
        self.assertEqual(frozen.body_sha256, hashlib.sha256(frozen.wire_body_bytes).hexdigest())
        self.assertEqual(json.loads(frozen.wire_body_bytes), result.prepared_request.body)
        changed = result.prepared_request
        changed.body['messages'][0]['content'] = 'mutated exposed copy'
        self.assertEqual(json.loads(frozen.wire_body_bytes), result.prepared_request.body)
        self.assertEqual(result.prompt, result.view_plan.serialize())

    def test_provider_wrapper_is_frozen_once_across_candidate_search(self):
        render, _ = self.setup_view(mandatory=100, auxiliary=3000, focus=80)
        provider = OpenAIChatCompletionsProvider('offline')
        original = provider.prepare_complete_request
        calls = []
        def changing_wrapper(prompt):
            request = original(prompt)
            calls.append(prompt)
            request.body['model'] = f'model-{len(calls)}'
            return request
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '128'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=900)), \
                patch.object(provider, 'prepare_complete_request', side_effect=changing_wrapper):
            result = planning.plan_terminal_view(provider, render, focus_capacity=80,
                                                 minimum_focus_capacity=1, max_read_capacity=1000)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.prepared_request.body['model'], 'model-1')
        self.assertEqual(result.prepared_request.body['messages'][0]['content'], result.prompt)

    def test_oversized_focus_does_not_keep_optional_advice(self):
        render, _ = self.setup_view(auxiliary=20)
        provider = OpenAIChatCompletionsProvider('offline')
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '128'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=5000)):
            result = planning.plan_terminal_view(provider, render, focus_capacity=2000,
                                                 minimum_focus_capacity=200, max_read_capacity=1000)
        self.assertEqual(result.stage, 'shrink_l1')
        self.assertFalse(any(block.level == 3 for block in result.view_plan.blocks))
        self.assertIn('focus_capacity_shortfall=000000001000', result.prompt)

    def test_output_degrades_only_after_shrinking_to_minimum_focus(self):
        render, rendered = self.setup_view(auxiliary=1000)
        provider = OpenAIChatCompletionsProvider('offline')
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '512'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=950)) as budget:
            result = planning.plan_terminal_view(provider, render, focus_capacity=200,
                                                 minimum_focus_capacity=20, max_read_capacity=1000)
        self.assertEqual(result.stage, 'shrink_l1')
        self.assertEqual(result.read_capacity, 20)
        self.assertTrue(any(stage == 'shrink_l1' for _, _, stage in rendered))
        self.assertGreaterEqual(result.budget_plan.output_token_bound, 256)
        self.assertLess(result.budget_plan.output_token_bound, 512)
        actual = result.budget_plan.output_token_bound
        self.assertIn(f'actual={actual:012d}', result.prompt)
        cap_key = next(key for key in result.prepared_request.body if key.startswith('max_'))
        self.assertEqual(result.prepared_request.body[cap_key], actual)
        self.assertEqual(result.output_cap_checks, 1)
        self.assertEqual(result.planning_attempts, result.search_attempts + result.output_cap_checks)
        self.assertEqual(budget.requests, 0)

    def test_output_correction_is_fixed_cost_and_budget_evidence_is_defensive(self):
        render, _ = self.setup_view(auxiliary=1000)
        provider = OpenAIChatCompletionsProvider('offline')
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '512'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=950)):
            result = planning.plan_terminal_view(provider, render, focus_capacity=200,
                                                 minimum_focus_capacity=20, max_read_capacity=1000)
        original = result.budget_plan.prepared_body
        original['messages'][0]['content'] = 'mutation'
        self.assertEqual(result.budget_plan.prepared_body['messages'][0]['content'], result.prompt)
        block = next(block for block in result.view_plan.blocks if block.key == 'resource_output')
        target_view = result.view_plan.with_output_allowance(512, 512)
        target_block = next(item for item in target_view.blocks if item.key == 'resource_output')
        self.assertEqual(len(block.text.encode()), len(target_block.text.encode()))

    def test_missing_minimum_focus_unit_can_report_an_empty_source_view(self):
        render, _ = self.setup_view(auxiliary=1000)
        provider = OpenAIChatCompletionsProvider('offline')
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '512'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=700)):
            result = planning.plan_terminal_view(provider, render, focus_capacity=200,
                                                 minimum_focus_capacity=150, max_read_capacity=1000)
        self.assertEqual(result.stage, 'shrink_l1')
        self.assertLess(result.read_capacity, 150)
        self.assertIn('focus_capacity_shortfall=', result.prompt)
        self.assertLessEqual(result.search_attempts, 18)
        self.assertLessEqual(result.output_cap_checks, result.search_attempts)

    def test_optional_blocks_cannot_survive_no_auxiliary_stage(self):
        Block, Plan = TypedViewPlanTests().api()
        provider = OpenAIChatCompletionsProvider('offline')
        def invalid(capacity, include_auxiliary, stage):
            return Plan('r', 'p', (Block('required', 0, 'm' * 100),
                                   Block('advisory', 3, 'a' * 2000)), read_capacity=capacity, stage=stage)
        with model_budget_scope(ModelRuntimeBudget(max_total_tokens=1000)):
            with self.assertRaisesRegex(ValueError, 'Context-L3'):
                planning.plan_terminal_view(provider, invalid, focus_capacity=100,
                                            minimum_focus_capacity=10, max_read_capacity=1000)

    def test_implicit_reserve_does_not_claim_an_explicit_provider_cap(self):
        render, _ = self.setup_view(auxiliary=0)
        provider = OpenAIChatCompletionsProvider('offline')
        with patch.dict('os.environ', {}, clear=True), model_budget_scope(ModelRuntimeBudget()):
            result = planning.plan_terminal_view(provider, render, focus_capacity=0,
                                                 minimum_focus_capacity=0, max_read_capacity=0)
        self.assertFalse(result.prepared_turn.explicit_output_cap)
        self.assertFalse(any(key.startswith('max_') for key in result.prepared_request.body))
        self.assertIn('mode=reserve', result.prompt)
        self.assertNotIn('mode=cap', result.prompt)

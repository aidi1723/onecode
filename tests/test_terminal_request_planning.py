"""Full request planning is local; only the selected request may consume resources."""
import io
import json
import unittest
from unittest.mock import Mock, patch

from onecode.kernel import model_provider as providers
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope


class CompleteRequestPreparationTests(unittest.TestCase):
    def test_complete_preparation_contains_the_same_wrappers_sent_on_the_wire(self):
        env = {'ONECODE_MODEL': 'gpt-6-test', 'ONECODE_STREAM_CHAT': '1',
               'ONECODE_CHAT_THINKING': 'off', 'ONECODE_REASONING_EFFORT': 'high',
               'ONECODE_MODEL_MAX_TOKENS': '4096', 'ONECODE_PROMPT_CACHE_KEY': 'cache-汉字'}
        for provider_type in (providers.OpenAIChatCompletionsProvider, providers.OpenAIResponsesProvider):
            with self.subTest(provider=provider_type.__name__), patch.dict('os.environ', env, clear=True):
                provider = provider_type('key')
                prepare = getattr(provider, 'prepare_complete_request', None)
                self.assertTrue(callable(prepare), 'built-ins must expose pure complete-body preparation')
                with patch.object(providers._SAFE_OPENER, 'open') as unopened:
                    prepared = prepare('汉字\\\n"quoted"', http_timeout_seconds=7)
                unopened.assert_not_called()
                self.assertEqual(prepared.body['model'], 'gpt-6-test')
                self.assertEqual(prepared.timeout_seconds, 7)
                self.assertIsNone(provider.last_transmitted_temperature)
                if provider_type is providers.OpenAIChatCompletionsProvider:
                    self.assertTrue(prepared.body['stream'])
                    self.assertEqual(prepared.body['stream_options'], {'include_usage': True})
                    self.assertEqual(prepared.body['thinking'], {'type': 'disabled'})
                    self.assertEqual(prepared.body['reasoning_effort'], 'high')
                    self.assertEqual(prepared.body['max_completion_tokens'], 4096)
                    payload = {'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}]}
                else:
                    self.assertFalse(prepared.body['stream'])
                    self.assertEqual(prepared.body['prompt_cache_key'], 'cache-汉字')
                    self.assertEqual(prepared.body['reasoning'], {'effort': 'high'})
                    self.assertEqual(prepared.body['max_output_tokens'], 4096)
                    payload = {'output_text': 'ok', 'status': 'completed'}
                with patch.object(providers._SAFE_OPENER, 'open',
                                  return_value=io.BytesIO(json.dumps(payload).encode())) as opener:
                    self.assertEqual(provider.complete_prepared(prepared), 'ok')
                request = opener.call_args.args[0]
                self.assertEqual(json.loads(request.data), prepared.body)
                self.assertEqual(opener.call_args.kwargs['timeout'], 7)

    def test_prepared_stream_choice_does_not_change_between_plan_and_send(self):
        provider = providers.OpenAIChatCompletionsProvider('key')
        prepare = getattr(provider, 'prepare_complete_request', None)
        self.assertTrue(callable(prepare), 'preparation must freeze transport fields')
        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '0'}, clear=True):
            prepared = prepare('prompt')
        payload = {'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}]}
        with patch.dict('os.environ', {'ONECODE_STREAM_CHAT': '1'}, clear=True), \
                patch.object(providers._SAFE_OPENER, 'open',
                             return_value=io.BytesIO(json.dumps(payload).encode())) as opener:
            provider.complete_prepared(prepared)
        self.assertEqual(json.loads(opener.call_args.args[0].data), prepared.body)
        self.assertNotIn('stream', prepared.body)


class TerminalRequestPlanningTests(unittest.TestCase):
    def _planner(self):
        import importlib.util
        name = 'onecode.kernel.terminal_request_planning'
        self.assertIsNotNone(importlib.util.find_spec(name), 'bounded complete-body planner is missing')
        from onecode.kernel.terminal_request_planning import plan_terminal_request
        return plan_terminal_request

    def test_intermediate_read_capacity_survives_without_speculative_calls(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIChatCompletionsProvider('key')
        budget = ModelRuntimeBudget(max_total_tokens=1900)
        rendered = []

        def render(capacity, compact):
            prompt = 'mandatory:' + 'p' * 500 + '\nsource:' + 's' * capacity
            rendered.append((capacity, compact, prompt))
            return prompt

        with patch.dict('os.environ', {}, clear=True), model_budget_scope(budget), \
                patch.object(provider, 'complete') as complete, \
                patch.object(providers._SAFE_OPENER, 'open') as opener:
            result = plan_terminal_request(provider, render)
            budget.plan_request(result.prepared_request.body, result.prepared_request.timeout_seconds)
        self.assertGreater(result.read_capacity, 600)
        self.assertLess(result.read_capacity, 15500 // 2)
        self.assertEqual(result.prompt, rendered[-1][2])
        self.assertEqual(result.read_capacity, rendered[-1][0])
        self.assertLessEqual(result.planning_attempts, 18)
        self.assertEqual(len(rendered), result.planning_attempts)
        self.assertGreaterEqual(result.budget_plan.output_token_bound, 256)
        self.assertEqual(budget.requests, 0)
        self.assertEqual(budget.total_tokens, 0)
        self.assertIsNone(budget._reservation)
        complete.assert_not_called()
        opener.assert_not_called()

    def test_unicode_and_json_escaping_are_checked_as_complete_budget_bodies(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIResponsesProvider('key')
        budget = ModelRuntimeBudget(max_total_tokens=2200)

        def render(capacity, compact):
            return 'mandatory obligation\n' + ('汉"\\\n' * (capacity // 4))

        with patch.dict('os.environ', {}, clear=True), model_budget_scope(budget):
            result = plan_terminal_request(provider, render)
        body = result.prepared_request.body
        bound = len(json.dumps(body, ensure_ascii=False).encode('utf-8'))
        self.assertEqual(result.budget_plan.prompt_token_bound, bound)
        self.assertNotEqual(bound, len(json.dumps(body).encode('utf-8')))
        self.assertLessEqual(bound + result.budget_plan.output_token_bound, 2200)
        self.assertGreater(result.read_capacity, 0)
        self.assertIn('汉', result.prompt)

    def test_compact_auxiliary_text_can_preserve_the_full_read_capacity(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIChatCompletionsProvider('key')
        budget = ModelRuntimeBudget(max_total_tokens=2300)

        def render(capacity, compact):
            return 'mandatory obligation\n' + ('hint' * (1 if compact else 900)) + 's' * capacity

        with patch.dict('os.environ', {}, clear=True), model_budget_scope(budget):
            result = plan_terminal_request(provider, render, max_read_capacity=1000)
        self.assertEqual(result.read_capacity, 1000)
        self.assertTrue(result.compact_auxiliary)
        self.assertIn('mandatory obligation', result.prompt)

    def test_unfit_mandatory_floor_is_an_admission_error_without_a_request(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIChatCompletionsProvider('key')
        budget = ModelRuntimeBudget(max_total_tokens=500)
        rendered_capacities = []

        def render(capacity, compact):
            rendered_capacities.append(capacity)
            return 'mandatory' * 200 + 's' * capacity

        with patch.dict('os.environ', {}, clear=True), model_budget_scope(budget):
            with self.assertRaises(providers.ModelRequestAdmissionError) as raised:
                plan_terminal_request(provider, render)
        self.assertEqual(raised.exception.planning_facts['admission_reason'], 'capacity_search_exhausted')
        self.assertEqual(raised.exception.planning_facts['read_capacity'], rendered_capacities[-1])
        self.assertLessEqual(raised.exception.planning_facts['planning_attempts'], 18)
        self.assertEqual(budget.requests, 0)
        self.assertIsNone(budget._reservation)

    def test_zero_view_notice_is_not_proof_every_nonzero_capacity_will_fail(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIChatCompletionsProvider('key')
        budget = ModelRuntimeBudget(max_total_tokens=620)

        def render(capacity, compact):
            if capacity == 0:
                return 'required context omitted; cannot show requested source. ' * 30
            return 'mandatory\n  1 | useful fragment\n' + 'x' * capacity

        with patch.dict('os.environ', {}, clear=True), model_budget_scope(budget):
            result = plan_terminal_request(provider, render, max_read_capacity=512)
        self.assertGreater(result.read_capacity, 0)
        self.assertIn('  1 | useful fragment', result.prompt)
        self.assertLessEqual(result.planning_attempts, 18)
        self.assertEqual(budget.requests, 0)

    def test_cost_limit_and_final_rerender_are_rechecked(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIChatCompletionsProvider('key')
        budget = ModelRuntimeBudget(max_cost_usd=0.003, input_cost_per_million=1, output_cost_per_million=2)
        capacities = []

        def render(capacity, compact):
            capacities.append(capacity)
            return 'mandatory' + 'x' * capacity

        with patch.dict('os.environ', {}, clear=True), model_budget_scope(budget):
            result = plan_terminal_request(provider, render)
        self.assertEqual(capacities[-1], result.read_capacity)
        self.assertGreaterEqual(result.budget_plan.minimum_output_tokens, 256)
        self.assertLessEqual(result.budget_plan.reserve_cost_usd, 0.003)
        self.assertGreater(result.read_capacity, 100)

    def test_changed_final_render_fails_closed_before_any_wire(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIChatCompletionsProvider('key')
        budget = ModelRuntimeBudget(max_total_tokens=2000)
        seen = set()

        def render(capacity, compact):
            identity = capacity, compact
            extra = 'changed mandatory fact' * 1000 if identity in seen else ''
            seen.add(identity)
            return 'mandatory' + 's' * capacity + extra

        with patch.dict('os.environ', {}, clear=True), model_budget_scope(budget), \
                patch.object(providers._SAFE_OPENER, 'open') as opener:
            with self.assertRaises(providers.ModelRequestAdmissionError) as raised:
                plan_terminal_request(provider, render)
        self.assertEqual(raised.exception.planning_facts['admission_reason'], 'final_projection_changed')
        self.assertLessEqual(raised.exception.planning_facts['planning_attempts'], 18)
        self.assertEqual(budget.requests, 0)
        opener.assert_not_called()

    def test_smallest_useful_complete_fragment_is_not_skipped_for_zero_capacity(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIChatCompletionsProvider('key')
        # A staircase projection: the first complete source line requires 31
        # capacity units, and subsequent lines no longer fit the budget.
        def render(capacity, compact):
            return 'mandatory\n' + ('  1 | useful source fragment\n' * (capacity // 31))

        with patch.dict('os.environ', {}, clear=True), model_budget_scope(ModelRuntimeBudget(max_total_tokens=580)):
            result = plan_terminal_request(provider, render)
        self.assertGreaterEqual(result.read_capacity, 31)
        self.assertIn('  1 | useful source fragment', result.prompt)
        self.assertGreaterEqual(result.budget_plan.output_token_bound, 256)

    def test_dispatch_at_exact_total_cap_returns_paid_response_once(self):
        plan_terminal_request = self._planner()
        provider = providers.OpenAIChatCompletionsProvider('key')
        budget = ModelRuntimeBudget(max_total_tokens=1900)
        payload = {'choices': [{'finish_reason': 'stop', 'message': {'content': 'accepted'}}],
                   'usage': {'prompt_tokens': 1644, 'completion_tokens': 256, 'total_tokens': 1900}}
        with patch.dict('os.environ', {}, clear=True), model_budget_scope(budget), \
                patch.object(providers._SAFE_OPENER, 'open',
                             return_value=io.BytesIO(json.dumps(payload).encode())) as opener:
            result = plan_terminal_request(provider, lambda capacity, compact: 'source' * (capacity // 6))
            self.assertEqual(provider.complete_prepared(result.prepared_request), 'accepted')
            budget.check_processing()
            with self.assertRaises(providers.ModelResourceBudgetExceeded):
                provider.complete_prepared(result.prepared_request)
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(budget.requests, 1)
        self.assertEqual(json.loads(opener.call_args.args[0].data), result.budget_plan.prepared_body)

    def test_custom_provider_keeps_its_existing_call_path_without_a_fictitious_body(self):
        plan_terminal_request = self._planner()
        class CustomProvider:
            manages_model_budget = True
            def complete(self, prompt):
                raise AssertionError('planning must not call custom providers')

        with model_budget_scope(ModelRuntimeBudget(max_total_tokens=1000)):
            result = plan_terminal_request(CustomProvider(), lambda capacity, compact: 'prompt')
        self.assertIsNone(result.prepared_request)
        self.assertIsNone(result.budget_plan)
        self.assertEqual(result.read_capacity, 15500)
        self.assertEqual(result.planning_attempts, 0)

    def test_dynamic_provider_attributes_do_not_implicitly_opt_into_preparation(self):
        plan_terminal_request = self._planner()
        provider = Mock()
        result = plan_terminal_request(provider, lambda capacity, compact: 'prompt')
        self.assertIsNone(result.prepared_request)
        self.assertEqual(provider.mock_calls, [])

    def test_explicit_preparation_protocol_rejects_a_malformed_declared_request(self):
        plan_terminal_request = self._planner()
        class DeclaredProvider:
            supports_request_planning = True
            def prepare_complete_request(self, prompt):
                return {'invented_body': prompt}

        with self.assertRaisesRegex(TypeError, 'PreparedModelRequest'):
            plan_terminal_request(DeclaredProvider(), lambda capacity, compact: 'prompt')


if __name__ == '__main__':
    unittest.main()

"""Classic planning accounts provider calls at the same runtime boundary as terminal."""
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.context import create_context
from onecode.kernel.model_budget import ModelRuntimeBudget, current_model_budget, model_budget_scope
from onecode.kernel.model_planning import traced_provider_plan
from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset, ModelProviderError, build_provider_config


class ClassicProviderBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.context = create_context(self.workspace, run_id='budget')

    def call(self, provider):
        return traced_provider_plan(provider=provider, task='Write app.py', model_context=self.context,
            trace_path=self.context.evidence_root/'trace.jsonl', provider_config=build_provider_config('chat',None,None),
            resolved_model='offline', http_timeout_seconds=5, planning_context={'safe_agent':{}}, span_id='plan')

    def test_hard_budget_rejects_uncontrolled_custom_provider_before_call(self):
        class Provider:
            calls = 0
            def create_plan(self, task, **kwargs):
                self.calls += 1
                return ModelPlan(task=task,assets=[ModelPlanAsset('app.py','VALUE = 1\n')])
        provider=Provider()
        with model_budget_scope(ModelRuntimeBudget(max_total_tokens=1000)):
            plan, failure=self.call(provider)
        self.assertIsNone(plan)
        self.assertEqual(failure['failure_kind'],'resource_budget_exceeded')
        self.assertEqual(provider.calls,0)

    def test_request_limit_counts_custom_calls_and_stops_next_plan(self):
        class Provider:
            calls = 0
            def create_plan(self, task, **kwargs):
                self.calls += 1
                return ModelPlan(task=task,assets=[ModelPlanAsset('app.py','VALUE = 1\n')])
        provider=Provider()
        budget=ModelRuntimeBudget(max_requests=2)
        with model_budget_scope(budget):
            self.assertIsNone(self.call(provider)[1])
            self.assertIsNone(self.call(provider)[1])
            plan,failure=self.call(provider)
        self.assertIsNone(plan)
        self.assertEqual(failure['failure_kind'],'resource_budget_exceeded')
        self.assertEqual(provider.calls,2)
        self.assertEqual(budget.requests,2)

    def test_controlled_wire_provider_is_not_double_counted(self):
        class Provider:
            manages_model_budget=True
            def create_plan(self,task,**kwargs):
                budget=current_model_budget()
                budget.before_request({'messages':[],'max_tokens':5},5)
                budget.after_response({'usage':{'total_tokens':1}})
                return ModelPlan(task=task,assets=[ModelPlanAsset('app.py','VALUE = 1\n')])
        budget=ModelRuntimeBudget(max_requests=1)
        with model_budget_scope(budget):
            plan,failure=self.call(Provider())
        self.assertIsNone(failure)
        self.assertIsNotNone(plan)
        self.assertEqual(budget.requests,1)

    def test_provider_failure_retains_cause_and_unknown_budget_accounting(self):
        class Provider:
            manages_model_budget = True
            def create_plan(self, task, **kwargs):
                raise ModelProviderError('model request failed with HTTP 401', status_code=401,
                    response_text='unauthorized', retryable=False,
                    budget_state={'usage_unresolved': True, 'stop_reason': 'usage unavailable'})
        plan, failure = self.call(Provider())
        self.assertIsNone(plan)
        self.assertEqual(failure['failure_kind'], 'model_provider_error')
        self.assertEqual(failure['status_code'], 401)
        self.assertEqual(failure['response_text'], 'unauthorized')
        self.assertEqual(failure['budget_state'], {'usage_unresolved': True, 'stop_reason': 'usage unavailable'})

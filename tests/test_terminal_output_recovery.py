import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from onecode.kernel import model_provider
from tests.state_policy_adapter import StatePolicy
from onecode.kernel.phased_terminal import run_phased_terminal_session
from onecode.kernel.terminal_loop import TerminalSession, _parse_model_action, run_terminal_session


FINISH = json.dumps({"action_type": "finish", "explanation": "Inspected the supplied source."})
READ = json.dumps({"action_type": "read_file", "path": "app.py"})


class ScriptedProvider:
    def __init__(self, *items):
        self.items = list(items)
        self.prompts = []

    def complete(self, prompt):
        self.prompts.append(prompt)
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def truncated():
    return model_provider.ModelOutputTruncated(finish_reason="length", response_id="response-1")


class TerminalOutputRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.workspace = Path(self.directory.name)
        (self.workspace / "app.py").write_text("VALUE = 1\n")

    def run_session(self, provider, **kwargs):
        return run_terminal_session(
            "Inspect app.py", self.workspace, provider, max_turns=8,
            require_modification=False, execution_scope="read_only", **kwargs,
        )

    def test_truncation_records_nonexecuting_recoverable_step_then_finishes(self):
        provider = ScriptedProvider(truncated(), FINISH)
        recorded = []
        with patch("onecode.kernel.terminal_loop.time.sleep") as sleep:
            result = self.run_session(provider, on_step=recorded.append)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["turns_completed"], 2)
        self.assertEqual(result["provider_retries"], 0)
        self.assertEqual(len(provider.prompts), 2)
        sleep.assert_not_called()
        self.assertEqual(len(recorded), 2)
        step = result["steps"][0]
        self.assertEqual(step["action"]["action_type"], "model_output_error")
        self.assertEqual(step["observation"]["reason"], "output_truncated")
        self.assertEqual(step["observation"]["changed_paths"], [])
        self.assertFalse(step["observation"].get("command_attempted", False))
        self.assertEqual(step["evidence"]["model_output"]["finish_reason"], "length")
        self.assertEqual(step["evidence"]["model_output"]["response_id"], "response-1")
        self.assertTrue(step["evidence"]["outcome_classification"]["step_recoverable"])
        self.assertIn("output length", provider.prompts[1].lower())
        self.assertIn("single action JSON", provider.prompts[1])
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 1\n")

    def test_three_consecutive_truncations_halt_without_dispatch_or_http_retry(self):
        provider = ScriptedProvider(truncated(), truncated(), truncated(), FINISH)
        with patch.object(TerminalSession, "execute_action") as execute, patch(
            "onecode.kernel.terminal_loop.time.sleep"
        ) as sleep, patch("onecode.kernel.terminal_loop._build_and_track_step") as governance:
            result = self.run_session(provider)
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(result["turns_completed"], 3)
        self.assertEqual(len(provider.prompts), 3)
        self.assertEqual(result["output_recovery"]["consecutive_errors"], 3)
        execute.assert_not_called()
        governance.assert_not_called()
        sleep.assert_not_called()

    def test_valid_action_resets_consecutive_output_error_count(self):
        provider = ScriptedProvider(truncated(), truncated(), READ, truncated(), truncated(), FINISH)
        result = self.run_session(provider)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["turns_completed"], 6)
        self.assertEqual(result["output_recovery"]["consecutive_errors"], 0)

    def test_missing_or_incomplete_output_is_recoverable_but_bounded(self):
        provider = ScriptedProvider(
            model_provider.ModelOutputMissingContent(response_id="empty"),
            model_provider.ModelOutputIncomplete(finish_reason="content_filter"),
            model_provider.ModelOutputMissingContent(), FINISH,
        )
        result = self.run_session(provider)
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(result["turns_completed"], 3)
        self.assertEqual([s["observation"]["reason"] for s in result["steps"]],
                         ["output_missing_content", "output_incomplete", "output_missing_content"])
        self.assertIn("single action JSON", provider.prompts[1])
        self.assertNotIn("output length was exhausted", provider.prompts[2])

    def test_invalid_action_does_not_reset_boundary_error_count(self):
        provider = ScriptedProvider(truncated(), '{"action_type":"invalid"}', truncated(), truncated(), FINISH)
        result = self.run_session(provider)
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(result["turns_completed"], 4)

    def test_empty_action_does_not_reset_boundary_error_count(self):
        provider = ScriptedProvider(truncated(), '{"action_type":"read_file"}', truncated(), truncated(), FINISH)
        result = self.run_session(provider)
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(result["turns_completed"], 4)
        self.assertEqual(result["steps"][1]["observation"]["reason"], "empty_path")

    def test_phase_transition_keeps_error_count_and_recovery_guidance(self):
        provider = ScriptedProvider(truncated(), truncated(), truncated(), FINISH)
        result = run_phased_terminal_session(
            "Inspect app.py", self.workspace, provider, max_turns=8, plan_turns=2,
            require_modification=False, execution_scope="read_only",
        )
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(result["turns_completed"], 3)
        self.assertEqual(len(provider.prompts), 3)
        self.assertIn("PHASE 2", provider.prompts[2])
        self.assertIn("single action JSON", provider.prompts[2])

    def test_phase_one_output_limit_does_not_launch_phase_two(self):
        provider = ScriptedProvider(truncated(), truncated(), truncated(), FINISH)
        result = run_phased_terminal_session(
            "Inspect app.py", self.workspace, provider, max_turns=9, plan_turns=3,
            require_modification=False, execution_scope="read_only",
        )
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(len(provider.prompts), 3)
        self.assertTrue(all("[PHASE 2" not in prompt for prompt in provider.prompts))

    def test_declared_local_budget_exhaustion_is_not_retried(self):
        for error in (
            model_provider.ModelProviderError("benchmark_budget_stop: token limit reached"),
        ):
            with self.subTest(error=error):
                provider = ScriptedProvider(error, error, error)
                with patch("onecode.kernel.terminal_loop._model_retry_backoff") as backoff:
                    result = self.run_session(provider)
                self.assertEqual(len(provider.prompts), 1)
                self.assertEqual(result["provider_retries"], 0)
                backoff.assert_not_called()

    def test_typed_local_budget_exhaustion_is_public_and_nonretryable(self):
        error_type = getattr(model_provider, "ModelResourceBudgetExceeded", None)
        self.assertIsNotNone(error_type)
        error = error_type("call budget exhausted")
        provider = ScriptedProvider(error, error, error)
        with patch("onecode.kernel.terminal_loop._model_retry_backoff") as backoff:
            result = self.run_session(provider)
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(len(provider.prompts), 1)
        backoff.assert_not_called()

    def test_real_chat_boundary_does_not_parse_truncated_action_and_preserves_usage(self):
        provider = model_provider.OpenAIChatCompletionsProvider("key")
        forbidden_action = '{"action_type":"command","command":["touch","should-not-exist"]}'
        responses = [
            {"choices": [{"finish_reason": "length", "message": {"content": forbidden_action}}],
             "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}},
            {"choices": [{"finish_reason": "stop", "message": {"content": FINISH}}],
             "usage": {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}},
        ]
        token = model_provider.begin_model_usage()
        try:
            with patch.object(model_provider, "_post_model_json", side_effect=responses), patch(
                "onecode.kernel.terminal_loop._parse_model_action", wraps=_parse_model_action,
            ) as parse:
                result = self.run_session(provider)
        finally:
            usage = model_provider.finish_model_usage(token)
        self.assertEqual(result["status"], "completed")
        parse.assert_called_once_with(FINISH)
        self.assertEqual(usage["total_tokens"], 19)
        self.assertEqual(usage["call_count"], 2)
        self.assertFalse((self.workspace / "should-not-exist").exists())

    def test_boundary_recovery_does_not_change_math_table(self):
        self.assertEqual(StatePolicy.transition_table_digest(),
                         "f970927485cf5859957378295b2e681c2a849fce228c35fc8cc0ab1c1f43f3dc")


if __name__ == "__main__":
    unittest.main()

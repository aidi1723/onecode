"""Malformed proposals are bounded observations, never fallback executions."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from onecode.kernel.execution_scope import ExecutionScope, ToolCapabilityPolicy
from onecode.kernel.terminal_loop import TerminalSession, _parse_model_action, run_terminal_session


class ActionClosureTests(unittest.TestCase):
    def test_unparseable_output_has_no_executable_fallback(self):
        for text in ("I cannot decide.", "{broken", "{}", '{"explanation":"done"}',
                     '<think>{"action_type":"command","command":["git","status"]}</think>'):
            with self.subTest(text=text):
                action = _parse_model_action(text)
                self.assertEqual(action.action_type, "parse_failure")
                self.assertFalse(action.command)

    def test_parse_failure_is_recorded_without_command_or_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = TerminalSession(Path(tmp), "Inspect", execution_scope=ExecutionScope.READ_ONLY)
            with patch.object(session, "_handle_command", side_effect=AssertionError("must not execute")):
                observation = session.execute_action(_parse_model_action("not JSON"))
            self.assertEqual(observation.reason, "parse_failure")
            self.assertEqual(observation.status, "error")
            self.assertEqual(observation.changed_paths, ())
            self.assertEqual(len(session.steps), 1)
            self.assertFalse(session.is_finished)
            self.assertEqual(session.approved_actions_count, 0)

    def test_repeated_parse_failures_consume_original_turn_budget(self):
        provider = Mock()
        provider.complete.return_value = "not JSON"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ONECODE_ADAPTIVE_TURN_BUDGET": "0"}):
            result = run_terminal_session("Inspect", Path(tmp), provider, max_turns=3,
                                          execution_scope=ExecutionScope.READ_ONLY, require_modification=False)
        self.assertEqual(provider.complete.call_count, 3)
        self.assertEqual(result["status"], "halted")
        self.assertEqual(len(result["steps"]), 3)
        self.assertTrue(all(step["observation"]["reason"] == "parse_failure" for step in result["steps"]))

    def test_action_content_preserves_literal_reasoning_tags(self):
        for content in ("Start with <think> for private reasoning.", "<think>literal</think>"):
            with self.subTest(content=content):
                raw = {"action_type": "write_file", "path": "prompt.txt", "content": content}
                action = _parse_model_action(json.dumps(raw))
                self.assertEqual(action.action_type, "write_file")
                self.assertEqual(action.content, content)

    def test_explicit_valid_finish_remains_supported(self):
        action = _parse_model_action(json.dumps({"action_type": "finish", "explanation": "inspection done"}))
        self.assertEqual(action.action_type, "finish")

    def test_patch_guarded_unknown_action_rejected_by_policy(self):
        result = ToolCapabilityPolicy.evaluate(ExecutionScope.PATCH_GUARDED, "unknown_probe")
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, "scope_violation")

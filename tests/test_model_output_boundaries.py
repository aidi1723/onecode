import json
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from onecode.kernel import model_provider as provider_module
from onecode.kernel.model_planning import _initial_model_plan, traced_provider_plan


PLAN_TEXT = json.dumps({"task": "write", "assets": [{"path": "src/a.py", "content": "x = 1\n"}]})
ACTION_TEXT = '{"action_type":"command","command":["python","-V"]}'


def chat_response(content, *, finish_reason="stop", **message_fields):
    return {
        "id": "chat-boundary",
        "choices": [{"finish_reason": finish_reason, "message": {"content": content, **message_fields}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def responses_response(content, *, status="completed", reason=None):
    response = {
        "id": "responses-boundary",
        "status": status,
        "output_text": content,
        "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
    }
    if reason is not None:
        response["incomplete_details"] = {"reason": reason}
    return response


class ModelOutputBoundaryTests(unittest.TestCase):
    def assert_output_error(self, call, name, *, finish_reason=None, response_id=None):
        with self.assertRaises(Exception) as caught:
            call()
        self.assertIsInstance(caught.exception, ValueError)
        self.assertEqual(type(caught.exception).__name__, name)
        self.assertEqual(caught.exception.response_id, response_id)
        if finish_reason is not None:
            self.assertEqual(caught.exception.finish_reason, finish_reason)
        self.assertNotIn(ACTION_TEXT, str(caught.exception))
        return caught.exception

    def test_chat_declared_truncation_rejects_even_complete_action_json(self):
        for finish_reason in ("length", "max_tokens"):
            for content in (ACTION_TEXT, '{"action_type":', "", None):
                with self.subTest(finish_reason=finish_reason, content=content):
                    error = self.assert_output_error(
                        partial(provider_module._chat_message_text,
                            chat_response(content, finish_reason=finish_reason, reasoning_content=ACTION_TEXT)
                        ),
                        "ModelOutputTruncated", finish_reason=finish_reason, response_id="chat-boundary",
                    )
                    self.assertEqual(str(error), "model response was truncated")

    def test_chat_plan_declared_truncation_rejects_even_complete_plan_json(self):
        provider = provider_module.OpenAIChatCompletionsProvider("key")
        for finish_reason in ("length", "max_tokens"):
            with self.subTest(finish_reason=finish_reason):
                self.assert_output_error(
                    partial(provider.parse_response, chat_response(PLAN_TEXT, finish_reason=finish_reason)),
                    "ModelOutputTruncated", finish_reason=finish_reason, response_id="chat-boundary",
                )

    def test_chat_reasoning_never_supplies_action_content(self):
        for field in ("reasoning_content", "reasoning"):
            for content in (None, "", " \n", []):
                with self.subTest(field=field, content=content):
                    self.assert_output_error(
                        partial(provider_module._chat_message_text, chat_response(content, **{field: ACTION_TEXT})),
                        "ModelOutputMissingContent", response_id="chat-boundary",
                    )

    def test_chat_reasoning_never_supplies_plan_content(self):
        provider = provider_module.OpenAIChatCompletionsProvider("key")
        for field in ("reasoning_content", "reasoning"):
            with self.subTest(field=field):
                self.assert_output_error(
                    partial(provider.parse_response, chat_response(None, **{field: PLAN_TEXT})),
                    "ModelOutputMissingContent", response_id="chat-boundary",
                )

    def test_chat_reasoning_blocks_do_not_supply_action_or_plan_content(self):
        provider = provider_module.OpenAIChatCompletionsProvider("key")
        for parse in (provider_module._chat_message_text, provider.parse_response):
            with self.subTest(parse=parse.__name__):
                self.assert_output_error(
                    partial(parse, chat_response([{"type": "reasoning", "text": PLAN_TEXT}])),
                    "ModelOutputMissingContent", response_id="chat-boundary",
                )

    def test_completed_chat_reads_only_explicit_content(self):
        response = chat_response(ACTION_TEXT, reasoning_content='{"action_type":"finish"}')
        self.assertEqual(provider_module._chat_message_text(response), ACTION_TEXT)
        response["choices"][0]["message"]["content"] = [{"type": "text", "text": ACTION_TEXT}]
        self.assertEqual(provider_module._chat_message_text(response), ACTION_TEXT)

    def test_responses_token_limit_rejects_complete_or_partial_text(self):
        for status in ("incomplete", "completed"):
            for text in (ACTION_TEXT, '{"action_type":', None):
                with self.subTest(status=status, text=text):
                    self.assert_output_error(
                        partial(provider_module.extract_response_text,
                            responses_response(text, status=status, reason="max_output_tokens")
                        ),
                        "ModelOutputTruncated", finish_reason="max_output_tokens", response_id="responses-boundary",
                    )

    def test_responses_incomplete_non_budget_reason_rejects_content(self):
        for reason in ("content_filter", None):
            with self.subTest(reason=reason):
                self.assert_output_error(
                    partial(provider_module.extract_response_text,
                        responses_response(ACTION_TEXT, status="incomplete", reason=reason)
                    ),
                    "ModelOutputIncomplete", finish_reason=reason or "incomplete", response_id="responses-boundary",
                )

    def test_responses_plan_checks_boundary_before_parsing_complete_json(self):
        self.assert_output_error(
            lambda: provider_module.parse_response_plan(
                responses_response(PLAN_TEXT, status="incomplete", reason="max_output_tokens")
            ),
            "ModelOutputTruncated", finish_reason="max_output_tokens", response_id="responses-boundary",
        )

    def test_responses_reasoning_is_not_action_content(self):
        for output in (
            {"type": "reasoning", "content": [{"type": "output_text", "text": ACTION_TEXT}]},
            {"type": "message", "role": "assistant", "content": [{"type": "reasoning", "text": ACTION_TEXT}]},
        ):
            with self.subTest(output=output):
                self.assert_output_error(
                    partial(provider_module.extract_response_text, {"id": "r", "output": [output]}),
                    "ModelOutputMissingContent", response_id="r",
                )

    def test_responses_empty_text_has_typed_missing_content(self):
        for text in (None, "", "  \n"):
            with self.subTest(text=text):
                self.assert_output_error(
                    partial(provider_module.extract_response_text, responses_response(text)),
                    "ModelOutputMissingContent", response_id="responses-boundary",
                )

    def test_completed_responses_accept_assistant_text_blocks(self):
        response = {
            "status": "completed", "output_text": "",
            "output": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "ignore"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": ACTION_TEXT}]},
            ],
        }
        self.assertEqual(provider_module.extract_response_text(response), ACTION_TEXT)

    def test_completion_and_plan_entry_points_keep_usage_when_boundary_rejects(self):
        for kind, provider, response, expected_error in (
            ("chat", provider_module.OpenAIChatCompletionsProvider("key"),
             chat_response(PLAN_TEXT, finish_reason="length"), "ModelOutputTruncated"),
            ("chat", provider_module.OpenAIChatCompletionsProvider("key"),
             chat_response(None, reasoning_content=PLAN_TEXT), "ModelOutputMissingContent"),
            ("responses", provider_module.OpenAIResponsesProvider("key"),
             responses_response(PLAN_TEXT, status="incomplete", reason="max_output_tokens"), "ModelOutputTruncated"),
            ("responses", provider_module.OpenAIResponsesProvider("key"),
             responses_response(None), "ModelOutputMissingContent"),
            ("responses", provider_module.OpenAIResponsesProvider("key"),
             responses_response(PLAN_TEXT, status="incomplete", reason="content_filter"), "ModelOutputIncomplete"),
        ):
            for entry_point in ("complete", "create_plan", "complete_model_text"):
                with self.subTest(kind=kind, entry_point=entry_point):
                    token = provider_module.begin_model_usage()
                    try:
                        with patch.object(provider_module, "_post_model_json", return_value=response) as post:
                            if entry_point == "complete_model_text":
                                call = partial(provider_module.complete_model_text,
                                    provider_kind=kind, endpoint=None, model="m", api_key="key",
                                    prompt="action", timeout_seconds=1,
                                )
                            else:
                                call = partial(getattr(provider, entry_point),
                                    "action", model="m", http_timeout_seconds=1,
                                )
                            self.assert_output_error(
                                call, expected_error, response_id=response["id"],
                            )
                            self.assertEqual(post.call_count, 1)
                    finally:
                        usage = provider_module.finish_model_usage(token)
                    self.assertEqual(usage["prompt_tokens"], 11)
                    self.assertEqual(usage["completion_tokens"], 7)
                    self.assertEqual(usage["total_tokens"], 18)
                    self.assertEqual(usage["call_count"], 1)

    def test_sse_explicit_truncation_survives_aggregation(self):
        chunks = [
            {"id": "stream-boundary", "choices": [{"delta": {"content": ACTION_TEXT}}]},
            {"choices": [{"delta": {}, "finish_reason": "length"}],
             "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}},
        ]
        stream = [("data: " + json.dumps(chunk) + "\n").encode() for chunk in chunks] + [b"data: [DONE]\n"]
        response = provider_module._read_streaming_chat_response(stream)
        self.assert_output_error(
            lambda: provider_module._chat_message_text(response),
            "ModelOutputTruncated", finish_reason="length", response_id="stream-boundary",
        )
        self.assertEqual(response["usage"]["total_tokens"], 18)

    def test_classic_failure_preserves_typed_boundary_metadata(self):
        provider = provider_module.OpenAIChatCompletionsProvider("key")
        for response, failure_kind, boundary in (
            (chat_response(PLAN_TEXT, finish_reason="length"), "resource_budget_exceeded", "output_truncated"),
            (chat_response(None, reasoning_content=PLAN_TEXT), "invalid_model_plan", "output_missing_content"),
        ):
            with self.subTest(boundary=boundary), TemporaryDirectory() as directory:
                workspace = Path(directory)
                with patch.object(provider_module, "_post_model_json", return_value=response):
                    plan, failure = traced_provider_plan(
                        provider=provider, task="write", model_context=SimpleNamespace(
                            run_id="boundary", workspace_root=workspace,
                        ), trace_path=workspace / "trace.jsonl",
                        provider_config=SimpleNamespace(provider_kind="chat"), resolved_model="m",
                        http_timeout_seconds=1, planning_context={"safe_agent": {}}, span_id="call",
                    )
                self.assertIsNone(plan)
                self.assertEqual(failure["failure_kind"], failure_kind)
                self.assertEqual(failure["output_boundary"], boundary)
                self.assertEqual(failure["response_id"], "chat-boundary")
                self.assertFalse(failure["retryable"])
                self.assertNotIn(PLAN_TEXT, json.dumps(failure))

    def test_classic_typed_truncation_keeps_one_bounded_narrow_replan(self):
        provider = provider_module.OpenAIChatCompletionsProvider("key")
        truncated = chat_response(PLAN_TEXT, finish_reason="length")
        for second_response, recovered in ((chat_response(PLAN_TEXT), True), (truncated, False)):
            with self.subTest(recovered=recovered), TemporaryDirectory() as directory:
                workspace = Path(directory)
                with patch.object(provider_module, "_post_model_json", side_effect=[truncated, second_response]) as post:
                    plan, failure, narrowed = _initial_model_plan(
                        provider=provider, task="write", max_repair_attempts=3,
                        model_context=SimpleNamespace(run_id="boundary", workspace_root=workspace),
                        trace_path=workspace / "trace.jsonl", provider_config=SimpleNamespace(provider_kind="chat"),
                        resolved_model="m", http_timeout_seconds=1, planning_context={"safe_agent": {}},
                    )
                self.assertTrue(narrowed)
                self.assertEqual(post.call_count, 2)
                if recovered:
                    self.assertEqual(plan.assets[0].content, "x = 1\n")
                    self.assertIsNone(failure)
                else:
                    self.assertIsNone(plan)
                    self.assertEqual(failure["failure_kind"], "resource_budget_exceeded")
                    self.assertEqual(failure["output_boundary"], "output_truncated")

    def test_planning_prompt_publishes_explicit_verifier_targets(self):
        targets = [{"id": "suite", "command": ["python", "-m", "unittest", "discover"],
                    "cwd": "backend", "timeout_ms": 12500}]
        prompt = provider_module.canonical_planning_prompt({"verifier_targets": targets})
        contract = json.loads(prompt.split("Contract: ", 1)[1])
        self.assertEqual(contract.get("verifier_targets"), targets)
        empty = provider_module.canonical_planning_prompt({"verifier_targets": []})
        self.assertEqual(json.loads(empty.split("Contract: ", 1)[1]).get("verifier_targets"), [])

    def test_classic_local_budget_exhaustion_never_replans(self):
        provider = provider_module.OpenAIChatCompletionsProvider("key")
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            error = provider_module.ModelResourceBudgetExceeded("call budget exhausted")
            with patch.object(provider_module, "_post_model_json", side_effect=error) as post:
                plan, failure, narrowed = _initial_model_plan(
                    provider=provider, task="write", max_repair_attempts=3,
                    model_context=SimpleNamespace(run_id="budget", workspace_root=workspace),
                    trace_path=workspace / "trace.jsonl", provider_config=SimpleNamespace(provider_kind="chat"),
                    resolved_model="m", http_timeout_seconds=1, planning_context={"safe_agent": {}},
                )
        self.assertIsNone(plan)
        self.assertEqual(failure["failure_kind"], "resource_budget_exceeded")
        self.assertTrue(failure["local_budget_exhausted"])
        self.assertFalse(narrowed)
        self.assertEqual(post.call_count, 1)

    def test_nonretryable_provider_error_does_not_deflect_to_fallback(self):
        error = provider_module.ModelResourceBudgetExceeded("call budget exhausted")
        with patch.object(provider_module, "_post_model_json_direct", side_effect=error) as direct, patch.object(
            provider_module, "_fallback_channel_config", return_value=("https://fallback.invalid", "key", "m"),
        ):
            with self.assertRaises(provider_module.ModelResourceBudgetExceeded):
                provider_module._post_model_json("https://primary.invalid", "key", {"model": "m"}, 1)
        self.assertEqual(direct.call_count, 1)

    def test_responses_explicit_noncompleted_status_never_supplies_action(self):
        for status in ("failed", "cancelled", "in_progress", "queued"):
            with self.subTest(status=status):
                self.assert_output_error(
                    partial(provider_module.extract_response_text, responses_response(ACTION_TEXT, status=status)),
                    "ModelOutputIncomplete", finish_reason=status, response_id="responses-boundary",
                )
        self.assertEqual(provider_module.extract_response_text({"output_text": ACTION_TEXT}), ACTION_TEXT)

    def test_stream_eof_without_any_completion_marker_is_not_action_content(self):
        chunk = {"id": "stream-eof", "choices": [{"delta": {"content": ACTION_TEXT}}],
                 "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}
        response = provider_module._read_streaming_chat_response(
            [("data: " + json.dumps(chunk) + "\n").encode()]
        )
        self.assert_output_error(
            partial(provider_module._chat_message_text, response), "ModelOutputIncomplete",
            finish_reason="stream_incomplete", response_id="stream-eof",
        )
        provider = provider_module.OpenAIChatCompletionsProvider("key")
        token = provider_module.begin_model_usage()
        try:
            with patch.object(provider_module, "_post_model_json", return_value=response) as post:
                self.assert_output_error(partial(provider.complete, "action"), "ModelOutputIncomplete",
                                         response_id="stream-eof")
                self.assertEqual(post.call_count, 1)
        finally:
            usage = provider_module.finish_model_usage(token)
        self.assertEqual(usage["total_tokens"], 18)
        self.assertEqual(usage["call_count"], 1)

    def test_stream_requires_explicit_finish_reason_to_certify_completion(self):
        content = ("data: " + json.dumps({"choices": [{"delta": {"content": ACTION_TEXT}}]}) + "\n").encode()
        finish = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n'
        # DONE only closes the transport; it does not assert a completed generation.
        response = provider_module._read_streaming_chat_response([content, b"data: [DONE]\n"])
        self.assert_output_error(partial(provider_module._chat_message_text, response), "ModelOutputIncomplete")
        for ending in ([finish], [finish, b"data: [DONE]\n"]):
            with self.subTest(ending=ending):
                response = provider_module._read_streaming_chat_response([content, *ending])
                self.assertEqual(provider_module._chat_message_text(response), ACTION_TEXT)


if __name__ == "__main__":
    unittest.main()

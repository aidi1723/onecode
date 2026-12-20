"""P4 tests: frozen-wire byte closure, budget drift fail-closed, and dispatch receipts."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from onecode.kernel import model_provider
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.model_provider import (
    ModelProviderError,
    ModelRequestAdmissionError,
    OpenAIChatCompletionsProvider,
    OpenAIResponsesProvider,
)
from onecode.kernel.model_terminal import _TerminalProviderAdapter
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalSession,
    _complete_planned_turn,
)
from onecode.kernel.terminal_request_planning import plan_terminal_view
from onecode.kernel.terminal_view_plan import ContextBlock, ViewPlan


class P4FrozenWireTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name).resolve()
        (self.workspace / "app.py").write_text('TEXT = "汉字"\n', encoding="utf-8")

    def _chat_ok(self, action: dict[str, object]) -> bytes:
        payload = {
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(action)}}],
        }
        return json.dumps(payload).encode("utf-8")

    def _responses_ok(self, action: dict[str, object]) -> bytes:
        payload = {
            "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(action)}]}],
        }
        return json.dumps(payload).encode("utf-8")

    def test_frozen_wire_bytes_survive_unicode_and_stream_env_drift_for_chat_and_responses(self):
        for kind in ("chat", "responses"):
            with self.subTest(kind=kind):
                session = TerminalSession(self.workspace, "inspect", max_turns=2)
                provider = (
                    OpenAIChatCompletionsProvider("offline-key")
                    if kind == "chat"
                    else OpenAIResponsesProvider("offline-key")
                )
                adapter = _TerminalProviderAdapter(provider, "deepseek-chat", 15.0)
                seen_wire: list[bytes] = []

                def open_wire(request, *, _seen=seen_wire, _kind=kind, **kwargs):
                    _seen.append(bytes(request.data))
                    raw = (
                        self._chat_ok({"action_type": "finish", "explanation": "ok"})
                        if _kind == "chat"
                        else self._responses_ok({"action_type": "finish", "explanation": "ok"})
                    )
                    return io.BytesIO(raw)

                with patch.dict(os.environ, {"ONECODE_STREAM_CHAT": "0", "ONECODE_GOVERNANCE_MODE": "off"}), \
                        model_budget_scope(ModelRuntimeBudget(max_total_tokens=20000)):
                    from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot

                    snap = capture_prompt_snapshot(session)
                    planned = plan_terminal_view(
                        adapter,
                        lambda cap, aux, stg, _snap=snap: render_prompt_snapshot(_snap, cap, aux, stg),
                        focus_capacity=snap.source.focus_cost,
                        minimum_focus_capacity=snap.source.minimum_focus_cost,
                    )
                    self.assertIsNotNone(planned.prepared_turn)
                    frozen_req = planned.prepared_request
                    self.assertIsNotNone(frozen_req)
                    self.assertEqual(frozen_req.wire_body_bytes, planned.prepared_turn.wire_body_bytes)
                    self.assertEqual(frozen_req.body_sha256, planned.prepared_turn.body_sha256)

                    # Mutating exposed dict does not touch wire_body_bytes.
                    frozen_req.body["temperature"] = 0.99
                    # Even flipping ONECODE_STREAM_CHAT after planning cannot re-mutate wire body.
                    with patch.dict(os.environ, {"ONECODE_STREAM_CHAT": "1", "ONECODE_GOVERNANCE_MODE": "off"}), \
                            patch.object(model_provider._SAFE_OPENER, "open", side_effect=open_wire):
                        text = adapter.complete_prepared(planned.prepared_request)
                self.assertIn("finish", text)
                self.assertEqual(len(seen_wire), 1)
                self.assertEqual(seen_wire[0], planned.prepared_turn.wire_body_bytes)
                self.assertEqual(
                    hashlib.sha256(seen_wire[0]).hexdigest(),
                    planned.prepared_turn.body_sha256,
                )
                dispatch = adapter.last_wire_dispatch
                self.assertIsInstance(dispatch, dict)
                self.assertEqual(dispatch["body_sha256"], planned.prepared_turn.body_sha256)
                self.assertTrue(dispatch["frozen_wire_used"])
                self.assertEqual(dispatch["wire_bytes"], len(seen_wire[0]))
                self.assertEqual(dispatch["status"], "confirmed")

    def test_plan_request_idempotent_when_cap_key_omitted_at_boundary(self):
        # Closing missing cap_key boundary shift: plan_request(plan.prepared_body) must stay admissible.
        base_body = {"messages": [{"role": "user", "content": "x" * 200}]}
        # Exact boundary where adding 'max_tokens': 256 makes prompt_bound slightly larger.
        base_len = len(json.dumps(base_body, ensure_ascii=False).encode("utf-8"))
        # Pick limit right above base_len + 256 so first naive estimate without cap_key would differ.
        sample_with_cap = {**base_body, "max_tokens": 256}
        exact_needed = len(json.dumps(sample_with_cap, ensure_ascii=False).encode("utf-8")) + 256
        budget = ModelRuntimeBudget(max_total_tokens=exact_needed)
        plan1 = budget.plan_request(base_body, 10.0)
        plan2 = budget.plan_request(plan1.prepared_body, 10.0)
        self.assertEqual(plan1.prepared_body, plan2.prepared_body)
        self.assertEqual(plan1.prompt_token_bound, plan2.prompt_token_bound)
        self.assertEqual(plan1.output_token_bound, plan2.output_token_bound)
        # Check tighter budget (base_len + 256) where adding max_tokens pushes over remaining_tokens:
        tight_budget = ModelRuntimeBudget(max_total_tokens=base_len + 256)
        with self.assertRaises(ModelRequestAdmissionError):
            tight_budget.plan_request(base_body, 10.0)
        self.assertEqual(tight_budget.requests, 0)

    def test_tampered_prepared_request_or_budget_drift_fails_closed_before_wire(self):
        provider = OpenAIChatCompletionsProvider("offline-key")

        def render(cap, aux, stg):
            return ViewPlan("r", "p", (ContextBlock("id", 0, "hello"),), read_capacity=cap, stage=stg)

        with patch.dict(os.environ, {"ONECODE_STREAM_CHAT": "0", "ONECODE_MODEL_MAX_TOKENS": "512"}, clear=True):
            budget = ModelRuntimeBudget(max_total_tokens=2000)
            with model_budget_scope(budget):
                planned = plan_terminal_view(
                    provider, render, focus_capacity=0, minimum_focus_capacity=0, max_read_capacity=0
                )
            # Case A: Mutated prepared_request.body fails before charging or opening wire.
            tampered = planned.prepared_request
            tampered.body["model"] = "rogue-model"
            with model_budget_scope(budget), \
                    patch.object(model_provider._SAFE_OPENER, "open", side_effect=AssertionError("must not open")):
                with self.assertRaises(ModelRequestAdmissionError) as raised:
                    provider.complete_prepared(tampered)
            self.assertEqual(raised.exception.planning_facts.get("admission_reason"), "frozen_wire_body_mutated")
            self.assertEqual(budget.requests, 0)
            self.assertIsNone(budget._reservation)

            # Case B: Budget consumed between planning and dispatch fails with drift before wire.
            budget.total_tokens = 1600  # Now remaining=400, so planned output_cap=512 cannot be honored.
            with model_budget_scope(budget), \
                    patch.object(model_provider._SAFE_OPENER, "open", side_effect=AssertionError("must not open")):
                with self.assertRaises(ModelRequestAdmissionError) as raised_drift:
                    provider.complete_prepared(planned.prepared_request)
            self.assertEqual(raised_drift.exception.planning_facts.get("admission_reason"), "frozen_wire_body_drift")
            self.assertEqual(budget.requests, 0)
            self.assertIsNone(budget._reservation)

    def test_frozen_request_does_not_mutate_body_or_model_on_fallback_channel(self):
        provider = OpenAIChatCompletionsProvider("offline-key")

        def render(cap, aux, stg):
            return ViewPlan("r", "p", (ContextBlock("id", 0, "hello"),), read_capacity=cap, stage=stg)

        budget = ModelRuntimeBudget(max_total_tokens=10000)
        err_500 = urllib.error.HTTPError("https://api.openai.com/v1/chat/completions", 500, "err", None, io.BytesIO(b"fail"))
        with patch.dict(os.environ, {"ONECODE_STREAM_CHAT": "0", "ONECODE_FALLBACK_ENDPOINT": "https://fb.invalid/v1/chat/completions", "ONECODE_FALLBACK_API_KEY": "fb-key", "ONECODE_FALLBACK_MODEL": "fb-model"}), \
                model_budget_scope(budget):
            planned = plan_terminal_view(
                provider, render, focus_capacity=0, minimum_focus_capacity=0, max_read_capacity=0
            )
            seen_urls: list[str] = []

            def fail_open(request, **kwargs):
                seen_urls.append(request.full_url)
                raise err_500

            with patch.object(model_provider._SAFE_OPENER, "open", side_effect=fail_open), \
                    patch.object(model_provider.time, "sleep"):
                with self.assertRaises(ModelProviderError):
                    provider.complete_prepared(planned.prepared_request)
        self.assertTrue(seen_urls)
        self.assertTrue(all("fb.invalid" not in u for u in seen_urls))
        self.assertEqual(len(seen_urls), 1)  # Usage became unresolved on 500, so zero free retries either.

    def test_planned_turn_and_halted_session_preserve_wire_receipt_and_provenance(self):
        session = TerminalSession(self.workspace, "inspect", max_turns=2)
        session.execute_action(TerminalAction("read_file", path="app.py"))
        provider = OpenAIChatCompletionsProvider("offline-key")
        adapter = _TerminalProviderAdapter(provider, "deepseek-chat", 15.0)
        seen_hashes: list[str] = []

        def ok_wire(request, **kwargs):
            seen_hashes.append(hashlib.sha256(bytes(request.data)).hexdigest())
            return io.BytesIO(self._chat_ok({"action_type": "finish", "explanation": "done"}))

        with patch.dict(os.environ, {"ONECODE_STREAM_CHAT": "0", "ONECODE_GOVERNANCE_MODE": "off"}), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=20000)), \
                patch.object(model_provider._SAFE_OPENER, "open", side_effect=ok_wire):
            prompt, text, err = _complete_planned_turn(adapter, session)
        self.assertIsNone(err)
        self.assertIn("finish", text)
        rp = session._request_planning
        self.assertEqual(rp["body_sha256"], seen_hashes[0])
        self.assertEqual(rp["wire_dispatch"]["body_sha256"], seen_hashes[0])
        self.assertEqual(rp["wire_dispatch"]["status"], "confirmed")
        self.assertEqual(session._last_prompt_delivery_receipt.prompt_sha256, hashlib.sha256(prompt.encode("utf-8")).hexdigest())

        # Now verify provider error preserves provider_failure + request_planning through run_model_task.
        base_dir = Path(self.tmp.name) / "ws_fail"
        base_dir.mkdir()
        (base_dir / "app.py").write_text("VALUE = 1\n")
        err_524 = urllib.error.HTTPError("https://x.test/v1/chat/completions", 524, "timeout", None, io.BytesIO(b"edge"))
        with patch.dict(os.environ, {
            "ONECODE_HOME": str(Path(self.tmp.name) / "home"),
            "ONECODE_GOVERNANCE_MODE": "off",
            "ONECODE_PHASED_SESSION": "0",
            "ONECODE_ADAPTIVE_TURN_BUDGET": "0",
            "ONECODE_STREAM_CHAT": "0",
        }), patch.object(model_provider._SAFE_OPENER, "open", side_effect=err_524), \
                patch.object(model_provider.time, "sleep"):
            result = run_model_task(
                "Inspect app.py",
                base_dir,
                provider=OpenAIChatCompletionsProvider("offline-key", endpoint="https://x.test/v1/chat/completions"),
                api_key="offline-key",
                model="deepseek-chat",
                agent_mode="terminal",
                execution_scope="read_only",
                run_id="p4-wire-fail",
                max_turns=2,
                runtime_budget=ModelRuntimeBudget(max_total_tokens=20000),
            )
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "provider_error")
        pf = result.get("provider_failure")
        self.assertIsInstance(pf, dict, result)
        self.assertEqual(pf["status_code"], 524)
        self.assertIn("request_planning", pf)
        self.assertEqual(pf["request_planning"]["wire_dispatch"]["status"], "failed")
        self.assertEqual(pf["request_planning"]["wire_dispatch"]["body_sha256"], pf["request_planning"]["body_sha256"])

    def test_legacy_four_arg_post_model_json_monkeypatch_remains_compatible(self):
        provider = OpenAIChatCompletionsProvider("offline-key")
        session = TerminalSession(self.workspace, "inspect", max_turns=2)

        def legacy_stub(endpoint, api_key, body, timeout_seconds):
            return {
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "choices": [{"finish_reason": "stop", "message": {"content": '{"action_type":"finish"}'}}],
            }

        with patch.object(model_provider, "_post_model_json", side_effect=legacy_stub), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=20000)):
            prompt, text, err = _complete_planned_turn(provider, session)
        self.assertIsNone(err)
        self.assertIn("finish", text)
        self.assertIsInstance(provider.last_wire_dispatch, dict)
        self.assertFalse(provider.last_wire_dispatch["frozen_wire_used"])
        self.assertEqual(provider.last_wire_dispatch["transport_hook"], "legacy_post_stub")


if __name__ == "__main__":
    unittest.main()

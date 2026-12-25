from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.cli import build_parser
from onecode.cli_commands.configuration import dispatch_configuration_command
from onecode.kernel.effective_model_config import resolve_effective_model_config, resolve_fallback_endpoints
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_config import read_model_config
from onecode.kernel.model_provider import (
    ModelProviderError,
    ModelProviderTimeout,
    OpenAIChatCompletionsProvider,
    PreparedModelRequest,
)
from onecode.kernel.model_terminal import _TerminalProviderAdapter
from onecode.kernel.terminal_loop import run_terminal_session


class _RecordingFrozenProvider:
    manages_model_budget = True
    supports_request_planning = True

    def __init__(self, endpoint: str, model: str, responses: list[object]) -> None:
        self.endpoint = endpoint
        self.model = model
        self._responses = list(responses)
        self.calls: list[PreparedModelRequest] = []
        self.last_transmitted_temperature: float | None = None
        self.last_wire_dispatch: dict[str, object] | None = None
        self.turn_wire_max_attempts: int | None = 1

    def prepare_complete_request(
        self,
        prompt: str,
        *,
        model: str | None = None,
        http_timeout_seconds: float = 60.0,
    ) -> PreparedModelRequest:
        resolved_model = model or self.model
        body = {
            "model": resolved_model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        return PreparedModelRequest(prompt, self.endpoint, body, http_timeout_seconds)

    def complete_prepared(self, request: PreparedModelRequest) -> str:
        from onecode.kernel.model_budget import current_model_budget

        budget = current_model_budget()
        if budget is not None:
            budget.before_frozen_request(
                request.body,
                request.timeout_seconds,
                frozen_wire_bytes=request.wire_body_bytes,
                expected_body_sha256=request.body_sha256,
            )
        self.calls.append(request)
        digest = hashlib.sha256(request.wire_body_bytes).hexdigest()
        outcome = self._responses.pop(0) if self._responses else '{"action_type": "finish", "explanation": "ok"}'
        if isinstance(outcome, Exception):
            if budget is not None:
                budget.request_failed()
            self.last_wire_dispatch = {
                "endpoint": request.endpoint,
                "body_sha256": digest,
                "wire_bytes": len(request.wire_body_bytes),
                "frozen_wire_used": True,
                "matches_planned_body": digest == request.body_sha256,
                "attempts": 1,
                "status": "failed",
            }
            raise outcome
        if budget is not None:
            budget.after_response({"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
        self.last_wire_dispatch = {
            "endpoint": request.endpoint,
            "body_sha256": digest,
            "wire_bytes": len(request.wire_body_bytes),
            "frozen_wire_used": True,
            "matches_planned_body": digest == request.body_sha256,
            "attempts": 1,
            "status": "confirmed",
        }
        return str(outcome)


class MultiEndpointFailoverTests(unittest.TestCase):
    def test_config_persistence_redaction_and_cli_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"ONECODE_HOME": tmp}
            with patch.dict(os.environ, env, clear=False):
                primary_secret = "tok-primary-1234567890"
                fb_secret = "tok-backup-0987654321"
                parser = build_parser()
                args = parser.parse_args([
                    "config", "set-model",
                    "--endpoint", "https://primary.example/v1/chat/completions",
                    "--api-key", primary_secret,
                    "--model", "primary-model",
                    "--fallback-endpoint", "https://backup.example/v1/chat/completions",
                    "--fallback-api-key", fb_secret,
                    "--fallback-model", "backup-model",
                ])
                code = dispatch_configuration_command(args, parser)
                self.assertEqual(code, 0)

                redacted = read_model_config()
                self.assertEqual(len(redacted["fallback_endpoints"]), 1)
                fb_pub = redacted["fallback_endpoints"][0]
                self.assertEqual(fb_pub["endpoint"], "https://backup.example/v1/chat/completions")
                self.assertEqual(fb_pub["model"], "backup-model")
                self.assertTrue(fb_pub["api_key_configured"])
                self.assertNotIn("api_key", fb_pub)
                self.assertNotIn(fb_secret, json.dumps(redacted))

                secret_view = read_model_config(include_secret=True)
                self.assertEqual(secret_view["fallback_endpoints"][0]["api_key"], fb_secret)

                # Clear fallbacks via CLI.
                clear_args = parser.parse_args([
                    "config", "set-model",
                    "--endpoint", "https://primary.example/v1/chat/completions",
                    "--api-key", primary_secret,
                    "--model", "primary-model",
                    "--clear-fallbacks",
                ])
                self.assertEqual(dispatch_configuration_command(clear_args, parser), 0)
                self.assertEqual(read_model_config()["fallback_endpoints"], [])

    def test_resolve_fallback_endpoints_precedence_dedup_and_validation(self) -> None:
        stored = {
            "endpoint": "https://primary.example/v1/chat/completions",
            "api_key": "tok-primary",
            "model": "m-primary",
            "fallback_endpoints": [
                {"endpoint": "https://stored.example/v1/chat/completions", "api_key": "tok-stored", "model": "m-stored"},
                {"endpoint": "https://primary.example/v1/chat/completions", "api_key": "tok-primary", "model": "m-primary"},
            ],
        }
        env = {
            "ONECODE_FALLBACK_ENDPOINTS": json.dumps([
                {"endpoint": "https://env1.example/v1/chat/completions", "api_key": "tok-env1", "model": "m-env1"},
                {"endpoint": "https://env1.example/v1/chat/completions", "api_key": "tok-env1-dup", "model": "m-env1"},
            ]),
            "ONECODE_FALLBACK_ENDPOINT": "https://legacy.example/v1/chat/completions",
            "ONECODE_FALLBACK_API_KEY": "tok-legacy",
            "ONECODE_FALLBACK_MODEL": "m-legacy",
        }
        resolved = resolve_fallback_endpoints(
            env,
            stored,
            primary_endpoint="https://primary.example/v1/chat/completions",
            default_provider="openai-compatible",
            default_model="m-primary",
        )
        self.assertEqual(
            [item.endpoint for item in resolved],
            [
                "https://env1.example/v1/chat/completions",
                "https://legacy.example/v1/chat/completions",
                "https://stored.example/v1/chat/completions",
            ],
        )
        eff = resolve_effective_model_config(env, stored)
        self.assertEqual(eff.public["fallback_endpoints_count"], 3)
        self.assertNotIn("tok-env1", json.dumps(eff.public))

        with self.assertRaises(ValueError):
            resolve_fallback_endpoints({"ONECODE_FALLBACK_ENDPOINTS": "{bad-json"}, stored)

    def test_frozen_wire_turn_failover_and_sticky_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

            primary = _RecordingFrozenProvider(
                "https://primary.example/v1/chat/completions",
                "primary-model",
                [ModelProviderTimeout("model request timed out: 524", status_code=524)],
            )
            backup = _RecordingFrozenProvider(
                "https://backup.example/v1/chat/completions",
                "backup-model",
                [
                    json.dumps({
                        "action_type": "patch",
                        "path": "app.py",
                        "search_block": "VALUE = 1",
                        "replace_block": "VALUE = 2",
                        "explanation": "Apply fix on backup channel",
                    }),
                    json.dumps({
                        "action_type": "finish",
                        "explanation": "Completed on backup channel",
                    }),
                ],
            )
            adapter = _TerminalProviderAdapter(
                primary,
                "primary-model",
                30.0,
                fallback_providers=[(backup, "backup-model")],
            )
            res = run_terminal_session(
                "Update VALUE to 2 in app.py",
                ws,
                adapter,
                max_turns=4,
                auto_approved_for_eval=True,
                runtime_budget=ModelRuntimeBudget(max_requests=10),
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual((ws / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")
            # Primary hit once on turn 1; backup handled turn 1 failover AND sticky turn 2!
            self.assertEqual(len(primary.calls), 1)
            self.assertEqual(len(backup.calls), 2)
            self.assertEqual(primary.calls[0].body["model"], "primary-model")
            self.assertEqual(backup.calls[0].body["model"], "backup-model")
            self.assertEqual(backup.calls[1].body["model"], "backup-model")
            self.assertEqual(adapter.active_channel_index, 1)
            telemetry = adapter.control_telemetry()
            self.assertEqual(len(telemetry["failover_events"]), 1)
            self.assertEqual(telemetry["failover_events"][0]["to_model"], "backup-model")
            self.assertEqual(telemetry["active_model"], "backup-model")

    def test_non_transient_401_does_not_fail_over(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            primary = _RecordingFrozenProvider(
                "https://primary.example/v1/chat/completions",
                "primary-model",
                [ModelProviderError("HTTP 401 unauthorized", status_code=401, retryable=False)],
            )
            backup = _RecordingFrozenProvider(
                "https://backup.example/v1/chat/completions",
                "backup-model",
                [json.dumps({"action_type": "finish", "explanation": "should not run"})],
            )
            adapter = _TerminalProviderAdapter(
                primary,
                "primary-model",
                30.0,
                fallback_providers=[(backup, "backup-model")],
            )
            res = run_terminal_session(
                "Explain workspace",
                ws,
                adapter,
                max_turns=3,
                auto_approved_for_eval=True,
            )
            self.assertEqual(res["status"], "halted")
            self.assertEqual(len(primary.calls), 1)
            self.assertEqual(len(backup.calls), 0)
            self.assertEqual(adapter.active_channel_index, 0)

    def test_hard_token_budget_is_not_bypassed_by_failover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            primary = _RecordingFrozenProvider(
                "https://primary.example/v1/chat/completions",
                "primary-model",
                [ModelProviderTimeout("model request timed out: 502", status_code=502)],
            )
            backup = _RecordingFrozenProvider(
                "https://backup.example/v1/chat/completions",
                "backup-model",
                [json.dumps({"action_type": "finish", "explanation": "should be blocked"})],
            )
            adapter = _TerminalProviderAdapter(
                primary,
                "primary-model",
                30.0,
                fallback_providers=[(backup, "backup-model")],
            )
            with model_budget_scope(ModelRuntimeBudget(max_requests=10, max_total_tokens=20000)) as budget:
                res = run_terminal_session(
                    "Explain workspace",
                    ws,
                    adapter,
                    max_turns=3,
                    auto_approved_for_eval=True,
                    runtime_budget=budget,
                )
            self.assertEqual(res["status"], "halted")
            self.assertEqual(len(primary.calls), 1)
            self.assertEqual(len(backup.calls), 0)

    def test_provider_turn_wire_max_attempts_attribute_present(self) -> None:
        p = OpenAIChatCompletionsProvider("tok-test-1234", endpoint="https://example.invalid/v1/chat/completions")
        self.assertIsNone(p.turn_wire_max_attempts)


if __name__ == "__main__":
    unittest.main()

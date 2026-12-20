"""Telemetry must distinguish recommended sampling controls from wire-transmitted values."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_loop import run_model_task
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider
from onecode.kernel.model_terminal import _TerminalProviderAdapter


class ControlParameterObservabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    def _chat_envelope(self, action: dict) -> dict:
        return {
            "id": "resp-1",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(action)}}],
        }

    def test_builtin_chat_provider_records_unsupported_temperature_truthfully(self) -> None:
        bodies: list[dict] = []

        def fake_post(_endpoint: str, _key: str, body: dict, _timeout: float) -> dict:
            bodies.append(dict(body))
            return self._chat_envelope({"action_type": "finish", "explanation": "ok"})

        provider = OpenAIChatCompletionsProvider("test-key")
        adapter = _TerminalProviderAdapter(provider, "demo-model", 10.0)
        with patch("onecode.kernel.model_provider._post_model_json", side_effect=fake_post):
            adapter.complete("hello")

        self.assertTrue(bodies)
        self.assertNotIn("temperature", bodies[0])
        self.assertIsNone(provider.last_transmitted_temperature)
        telemetry = adapter.control_telemetry()
        self.assertEqual(telemetry["last_recommended_temperature"], 0.2)
        self.assertIsNone(telemetry["transmitted_temperature"])
        self.assertIs(telemetry["temperature_applied"], False)
        self.assertEqual(telemetry["temperature_transmission_status"], "unsupported_by_provider")

    def test_custom_provider_accepting_or_omitting_temperature_reports_exact_status(self) -> None:
        seen: list[float] = []

        class AcceptingProvider:
            def complete(self, prompt: str, *, model: str | None = None, http_timeout_seconds: float = 60.0, temperature: float = 0.2) -> str:
                del prompt, model, http_timeout_seconds
                seen.append(temperature)
                return json.dumps({"action_type": "finish", "explanation": "ok"})

        adapter_ok = _TerminalProviderAdapter(AcceptingProvider(), "demo-model", 10.0)
        adapter_ok.recommended_temperature = 0.14
        adapter_ok.complete("next")
        self.assertEqual(seen, [0.14])
        self.assertEqual(
            adapter_ok.control_telemetry(),
            {
                "recommended_temperature": 0.14,
                "last_recommended_temperature": 0.14,
                "transmitted_temperature": 0.14,
                "temperature_applied": True,
                "temperature_transmission_status": "transmitted",
            },
        )

        class OmittingProvider:
            def __init__(self) -> None:
                self.last_transmitted_temperature = None

            def complete(self, prompt: str, *, model: str | None = None, http_timeout_seconds: float = 60.0, temperature: float = 0.2) -> str:
                del prompt, model, http_timeout_seconds, temperature
                return json.dumps({"action_type": "finish", "explanation": "ok"})

        adapter_omitted = _TerminalProviderAdapter(OmittingProvider(), "demo-model", 10.0)
        adapter_omitted.recommended_temperature = 0.14
        adapter_omitted.complete("next")
        telemetry_omitted = adapter_omitted.control_telemetry()
        self.assertIsNone(telemetry_omitted["transmitted_temperature"])
        self.assertIs(telemetry_omitted["temperature_applied"], False)
        self.assertEqual(telemetry_omitted["temperature_transmission_status"], "provider_omitted")

    @patch.dict(os.environ, {"ONECODE_EXTENDED_TELEMETRY": "1"})
    def test_run_model_task_exposes_control_telemetry_and_trace_fields(self) -> None:
        actions = iter([
            {"action_type": "read_file", "path": "app.py"},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"},
            {"action_type": "finish", "explanation": "done"},
        ])

        def fake_post(_endpoint: str, _key: str, _body: dict, _timeout: float) -> dict:
            return self._chat_envelope(next(actions))

        with patch.dict(os.environ, {"ONECODE_HOME": str(self.root / "settings"), "ONECODE_PHASED_SESSION": "0"}), \
                patch("onecode.kernel.model_provider._post_model_json", side_effect=fake_post):
            result = run_model_task(
                "Update value",
                self.workspace,
                run_id="temp-builtin",
                api_key="test-key",
                provider_kind="chat",
                model="demo-model",
                agent_mode="terminal",
                approval_mode="scoped_auto",
                max_turns=5,
            )

        self.assertEqual(result["status"], "completed")
        ctrl = result["control_telemetry"]
        self.assertIs(ctrl["temperature_applied"], False)
        self.assertIsNone(ctrl["transmitted_temperature"])
        self.assertEqual(ctrl["temperature_transmission_status"], "unsupported_by_provider")
        trace_lines = [json.loads(line) for line in Path(result["trace_path"]).read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(trace_lines)
        self.assertNotIn("spatial_vector", trace_lines[-1])


if __name__ == "__main__":
    unittest.main()

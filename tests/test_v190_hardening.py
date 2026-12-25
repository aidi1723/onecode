"""Regression tests for v1.9.0 underlying kernel, transport, recovery, and WAL fixes."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from onecode.kernel.checkpoint import append_global_wal_entry
from onecode.kernel.context import create_context
from onecode.kernel.mcp_server import handle_mcp_message
from onecode.kernel.model_provider import (
    ModelProviderError,
    ModelProviderTimeout,
    OpenAIChatCompletionsProvider,
    _read_streaming_chat_response,
    _resolved_provider_temperature,
)
from onecode.kernel.patching import PatchIntent, apply_patch_preview
from onecode.kernel.phased_terminal import run_phased_terminal_session
from onecode.kernel.sandbox import SandboxConfig, run_sandbox_smoke
from onecode.kernel.terminal_batch_actions import execute_atomic_multi_patch
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    run_terminal_session,
)
from onecode.kernel.verifier import UNITTEST_GUARD, VerifierSpec, run_verifier
from onecode.kernel.wal import read_validated_global_wal_entries
from onecode.kernel.workspace_lock import workspace_execution_lock
from onecode.web.chat_controls import direct_tool_chat_completion, format_recover_markdown


class _FakeSSEStream:
    def __init__(self, lines: list[bytes], content_type: str = "text/event-stream") -> None:
        self._lines = list(lines)
        self.headers = {"Content-Type": content_type}

    def readline(self, _limit: int = -1) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def __iter__(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class V190HardeningTests(unittest.TestCase):
    def test_milestone_skips_already_covered_targets_and_computes_net_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("A = 1\n", encoding="utf-8")
            (ws / "b.py").write_text("B = 1\n", encoding="utf-8")
            (ws / "c.py").write_text("C = 1\n", encoding="utf-8")
            plan = (
                "MILESTONES_JSON:\n```json\n"
                + json.dumps({
                    "milestones": [
                        {"id": "M1", "title": "Fix A", "target_files": ["a.py"]},
                        {"id": "M2", "title": "Fix B", "target_files": ["b.py"]},
                        {"id": "M3", "title": "Fix C", "target_files": ["c.py"]},
                    ]
                })
                + "\n```"
            )
            prompts: list[str] = []
            # M1 updates a.py AND b.py, then finishes immediately without running tests.
            # M2 must be skipped (covered_by_prior_milestone).
            # M3 reverts a.py back to A=1 and updates c.py -> final net_modified_files must be ['b.py', 'c.py'].
            scripted = [
                json.dumps({"action_type": "finish", "explanation": plan}),
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "A = 1", "replace_block": "A = 2", "explanation": "edit A"}),
                json.dumps({"action_type": "patch", "path": "b.py", "search_block": "B = 1", "replace_block": "B = 2", "explanation": "edit B"}),
                json.dumps({"action_type": "finish", "explanation": "M1 done"}),
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "A = 2", "replace_block": "A = 1", "explanation": "revert A"}),
                json.dumps({"action_type": "patch", "path": "c.py", "search_block": "C = 1", "replace_block": "C = 2", "explanation": "edit C"}),
                json.dumps({"action_type": "finish", "explanation": "M3 done"}),
            ]
            idx = {"n": 0}

            def provider(prompt: str) -> str:
                prompts.append(prompt)
                out = scripted[min(idx["n"], len(scripted) - 1)]
                idx["n"] += 1
                return out

            with patch.dict(os.environ, {"ONECODE_ENABLE_MILESTONES": "1"}):
                res = run_phased_terminal_session(
                    "Fix A, B, C",
                    ws,
                    provider,
                    max_turns=12,
                    plan_turns=3,
                    auto_approved_for_eval=True,
                    rollback_on_failure=True,
                )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["milestones"][1]["reason"], "covered_by_prior_milestone")
            self.assertFalse(any("MILESTONE 2/3" in p for p in prompts))
            self.assertEqual(res["net_modified_files"], ["b.py", "c.py"])
            self.assertTrue(any("Intermediate milestone edits are in place" in p for p in prompts))

    def test_milestone_auto_threshold_skips_small_three_file_task_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for name in ("a.py", "b.py", "c.py"):
                (ws / name).write_text("X = 1\n", encoding="utf-8")
            plan = (
                "MILESTONES_JSON:\n```json\n"
                + json.dumps({
                    "milestones": [
                        {"id": "M1", "title": "Fix A", "target_files": ["a.py"]},
                        {"id": "M2", "title": "Fix B", "target_files": ["b.py"]},
                        {"id": "M3", "title": "Fix C", "target_files": ["c.py"]},
                    ]
                })
                + "\n```"
            )
            scripted = [
                json.dumps({"action_type": "finish", "explanation": plan}),
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "X = 1", "replace_block": "X = 2"}),
                json.dumps({"action_type": "finish", "explanation": "done"}),
            ]
            idx = {"n": 0}

            def provider(_prompt: str) -> str:
                out = scripted[min(idx["n"], len(scripted) - 1)]
                idx["n"] += 1
                return out

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ONECODE_ENABLE_MILESTONES", None)
                res = run_phased_terminal_session(
                    "Fix small 3-file task", ws, provider, max_turns=12, plan_turns=3, auto_approved_for_eval=True
                )
            self.assertEqual(res["status"], "completed")
            self.assertNotIn("milestones_total", res)

    def test_intermediate_milestone_allows_finish_after_failing_test_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("A = 1\n", encoding="utf-8")
            scripted = [
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "A = 1", "replace_block": "A = 2"}),
                json.dumps({"action_type": "command", "command": [sys.executable, "-c", "import sys; sys.exit(1)"]}),
                json.dumps({"action_type": "finish", "explanation": "Hand off M1"}),
            ]
            idx = {"n": 0}

            def provider(_prompt: str) -> str:
                out = scripted[min(idx["n"], len(scripted) - 1)]
                idx["n"] += 1
                return out

            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                res = run_terminal_session(
                    "Intermediate M1",
                    ws,
                    provider,
                    max_turns=5,
                    auto_approved_for_eval=True,
                    milestone_intermediate=True,
                )
            self.assertEqual(res["status"], "completed")

    def test_sse_error_frame_corrupt_chunk_and_utf8_error_classification(self) -> None:
        err_stream = _FakeSSEStream([
            b'data: {"error": {"code": 524, "message": "origin timeout"}}\n',
        ])
        with self.assertRaises(ModelProviderTimeout) as ctx:
            _read_streaming_chat_response(err_stream)
        self.assertEqual(ctx.exception.status_code, 524)

        bad_json_stream = _FakeSSEStream([
            b'data: {"choices": [{"delta": {"content": "ok"}}]}\n',
            b'data: {truncated\n',
            b'data: [DONE]\n',
        ])
        with self.assertRaises(ModelProviderError) as ctx2:
            _read_streaming_chat_response(bad_json_stream)
        self.assertTrue(ctx2.exception.retryable)

        bad_utf8_stream = _FakeSSEStream([b"data: \xff\xfe\n"])
        with self.assertRaises(ModelProviderError) as ctx3:
            _read_streaming_chat_response(bad_utf8_stream)
        self.assertIn("UTF-8", str(ctx3.exception))
        self.assertTrue(ctx3.exception.retryable)

    def test_opt_in_temperature_transmission_skips_reasoning_models(self) -> None:
        with patch.dict(os.environ, {"ONECODE_SEND_TEMPERATURE": "1"}):
            self.assertEqual(_resolved_provider_temperature("deepseek-v4.1-flash", 0.14567), 0.1457)
            self.assertIsNone(_resolved_provider_temperature("o3-mini", 0.2))
            self.assertIsNone(_resolved_provider_temperature("gpt-5.4", 0.2))
            self.assertIsNone(_resolved_provider_temperature("deepseek-reasoner", 0.2))
            provider = OpenAIChatCompletionsProvider("tok-test", endpoint="https://example.invalid/v1/chat/completions")
            req = provider.prepare_complete_request("hi", model="deepseek-chat", temperature=0.12)
            self.assertEqual(req.body["temperature"], 0.12)
        with patch.dict(os.environ, {"ONECODE_SEND_TEMPERATURE": "0"}):
            self.assertIsNone(_resolved_provider_temperature("deepseek-chat", 0.12))

    def test_direct_tool_chat_completion_sets_ua_streams_and_fails_over(self) -> None:
        seen_requests: list[tuple[str, str | None]] = []

        def fake_open(req, timeout=60):
            seen_requests.append((req.full_url, req.headers.get("User-agent")))
            if "primary.example" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", None, io.BytesIO(b""))
            return _FakeSSEStream([
                b'data: {"id":"c1","created":1,"choices":[{"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"tc1","type":"function","function":{"name":"onecode_","arguments":"{\\"a\\":"}}]}}]}\n',
                b'data: {"id":"c1","created":1,"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"doctor","arguments":"1}"}}]},"finish_reason":"tool_calls"}]}\n',
                b'data: [DONE]\n',
            ])

        fake_opener = MagicMock()
        fake_opener.open.side_effect = fake_open
        env = {
            "ONECODE_STREAM_CHAT": "1",
            "ONECODE_FALLBACK_ENDPOINTS": json.dumps([
                {"endpoint": "https://backup.example/v1/chat/completions", "api_key": "tok-fb-secret", "model": "backup-m"}
            ]),
        }
        with patch.dict(os.environ, env, clear=False), patch("onecode.kernel.http_safety.safe_opener", return_value=fake_opener):
            out = direct_tool_chat_completion(
                {"messages": [{"role": "user", "content": "hi"}], "tools": [{"type": "function", "function": {"name": "onecode_doctor"}}]},
                model="primary-m",
                provider_kind="openai-compatible",
                endpoint="https://primary.example/v1/chat/completions",
                api_key="tok-primary",
            )
        self.assertEqual(len(seen_requests), 2)
        self.assertTrue(all(ua and ua.startswith("onecode/") for _, ua in seen_requests))
        tc = out["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(tc["function"]["name"], "onecode_doctor")
        self.assertEqual(tc["function"]["arguments"], '{"a":1}')

    def test_workspace_execution_lock_serializes_threads_and_is_reentrant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            events: list[str] = []

            def worker(label: str, hold: float) -> None:
                with workspace_execution_lock(ws):
                    with workspace_execution_lock(ws):  # reentrant in same thread
                        events.append(f"{label}-enter")
                        time.sleep(hold)
                        events.append(f"{label}-exit")

            t1 = threading.Thread(target=worker, args=("t1", 0.12))
            t2 = threading.Thread(target=worker, args=("t2", 0.02))
            t1.start()
            time.sleep(0.03)
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(events, ["t1-enter", "t1-exit", "t2-enter", "t2-exit"])

    def test_web_and_mcp_workspace_recovery_unlock_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ONECODE_HOME": tmp, "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp}):
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "app.py").write_text("V = 1\n", encoding="utf-8")
            ctx = create_context(ws, run_id="seed-1")
            append_global_wal_entry(ctx, {
                "run_id": "seed-1",
                "status": "completed",
                "partial": False,
                "reason": None,
                "intent_type": "write_text",
                "assets": [{"index": 1, "status": "completed", "intent_type": "write_text", "payload": {"path": "app.py", "sha256": "0" * 64}}],
            })
            preview_md = format_recover_markdown(ws, "")
            self.assertIn("工作区基线恢复预览", preview_md)
            adopted_md = format_recover_markdown(ws, "adopt developer edited app.py")
            self.assertIn("已采纳新的工作区基线", adopted_md)

            mcp_resp = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "onecode_recover_workspace", "arguments": {"workspace": str(ws), "action": "preview"}},
            })
            assert mcp_resp is not None
            payload = json.loads(mcp_resp["result"]["content"][0]["text"])
            self.assertEqual(payload["status"], "completed")
            self.assertTrue(payload["preview"]["wal_head"])

    def test_unittest_guard_catches_calltestmethod_and_allows_framework_testcase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "django" / "test").mkdir(parents=True)
            (ws / "django" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "django" / "test" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "django" / "test" / "testcases.py").write_text(
                "import unittest\nclass FrameworkCase(unittest.TestCase):\n    def assertCustom(self, x):\n        assert x\n",
                encoding="utf-8",
            )
            (ws / "tests" / "test_fw.py").write_text(
                "from django.test.testcases import FrameworkCase\nclass T(FrameworkCase):\n    def test_ok(self):\n        self.assertCustom(True)\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-c", UNITTEST_GUARD, "discover", "-s", "tests"],
                cwd=str(ws), capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('"integrity":true', proc.stderr)

            # Now tamper _callTestMethod outside tests/ -> must fail integrity.
            (ws / "evil.py").write_text(
                "import unittest\nclass EvilCase(unittest.TestCase):\n    def _callTestMethod(self, method):\n        return None\n",
                encoding="utf-8",
            )
            (ws / "tests" / "test_evil.py").write_text(
                "from evil import EvilCase\nclass TE(EvilCase):\n    def test_fail(self):\n        assert False\n",
                encoding="utf-8",
            )
            proc2 = subprocess.run(
                [sys.executable, "-c", UNITTEST_GUARD, "discover", "-s", "tests"],
                cwd=str(ws), capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertIn('"integrity":false', proc2.stderr)

    def test_atomic_multi_patch_preserves_mode_and_cleans_created_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            existing = ws / "run.sh"
            existing.write_text("echo old\n", encoding="utf-8")
            existing.chmod(0o755)
            session = TerminalSession(ws, "multi patch test", auto_approved_for_eval=True)
            action = TerminalAction(
                action_type="patch",
                patches=(
                    {"path": "run.sh", "search_block": "echo old", "replace_block": "echo new"},
                    {"path": "newdir/sub/file.py", "search_block": "", "replace_block": "X = 1\n"},
                    {"path": "missing.py", "search_block": "nope", "replace_block": "y"},
                ),
            )
            obs = execute_atomic_multi_patch(session, action, obs_cls=TerminalObservation)
            self.assertEqual(obs.status, "error")
            self.assertEqual(existing.read_text(encoding="utf-8"), "echo old\n")
            self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o755)
            self.assertFalse((ws / "newdir").exists())
            self.assertNotIn("newdir/sub/file.py", session.snapshot._created_files)

    def test_sandbox_smoke_cleans_probe_and_colon_path_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            with patch("onecode.kernel.sandbox.shutil.which", return_value="/usr/bin/docker"), patch(
                "onecode.kernel.sandbox.run_in_sandbox",
                return_value=subprocess.CompletedProcess(["docker"], 0, "True\n", ""),
            ):
                res = run_sandbox_smoke(SandboxConfig(workspace=ws))
            self.assertEqual(res["status"], "failed")
            self.assertEqual(list(ws.iterdir()), [])

        with tempfile.TemporaryDirectory() as tmp:
            colon_ws = Path(tmp) / "ws:colon"
            colon_ws.mkdir()
            spec = VerifierSpec(id="u", command=[sys.executable, "-c", "pass"], cwd=".", timeout_ms=5000)
            vr = run_verifier(colon_ws, spec, sandbox_config=SandboxConfig(workspace=colon_ws))
            self.assertEqual(vr.status, "failed")
            self.assertEqual(vr.reason, "sandbox_config_invalid")

    def test_patching_preserves_crlf_line_endings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "win.py"
            target.write_bytes(b"a = 1\r\nb = 2\r\n")
            preview = apply_patch_preview(ws, PatchIntent("win.py", "a = 1\nb = 2", "a = 10\nb = 20\nc = 30"))
            self.assertEqual(preview.content, "a = 10\r\nb = 20\r\nc = 30\r\n")

    def test_wal_rotated_segment_deletion_is_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ONECODE_HOME": tmp}):
            ws = Path(tmp) / "ws"
            ws.mkdir()
            ctx = create_context(ws, run_id="r1")
            with patch.dict(os.environ, {"ONECODE_WAL_ROTATE_BYTES": "1"}):
                append_global_wal_entry(ctx, {"run_id": "r1", "status": "completed", "partial": False, "reason": None})
                append_global_wal_entry(ctx, {"run_id": "r2", "status": "completed", "partial": False, "reason": None})
            self.assertEqual([e["rid"] for e in read_validated_global_wal_entries(ws)], ["r1", "r2"])
            # Delete rotated segment global-ledger.1.jsonl -> active segment prev_seg no longer matches!
            (ws / ".onecode" / "global-ledger.1.jsonl").unlink()
            with self.assertRaisesRegex(ValueError, "global_wal_segment_chain_mismatch"):
                read_validated_global_wal_entries(ws)


if __name__ == "__main__":
    unittest.main()

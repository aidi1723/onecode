"""P4 tests: E06 atomic multi-verifier, E09 positive wire-bound loop, E10/I12 lifecycle persistence."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel import model_provider
from onecode.kernel.model_budget import ModelRuntimeBudget
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider
from onecode.kernel.run_inspection import inspect_run, read_global_wal_run_entry
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.verifier import VerifierSpec
from tests.sandbox_test_harness import install_sandbox_docker_stub


class P4LoopPersistenceE2ETests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        install_sandbox_docker_stub(self)

    def _base_env(self) -> dict[str, str]:
        return {
            "ONECODE_HOME": str(self.root / "settings"),
            "ONECODE_AGENT_MODE": "",
            "ONECODE_PHASED_SESSION": "0",
            "ONECODE_ROLLBACK_ON_FAILURE": "0",
            "ONECODE_ADAPTIVE_TURN_BUDGET": "0",
            "ONECODE_EXECUTION_SCOPE": "",
            "ONECODE_RUN_COMMAND_SANDBOX": "host",
            "ONECODE_HOST_VERIFIER": "",
            "ONECODE_GOVERNANCE_MODE": "off",
            "ONECODE_STREAM_CHAT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def test_e06_atomic_multi_verifier_prevents_partial_promotion_and_oscillation(self):
        ws = self.root / "ws_e06"
        ws.mkdir()
        (ws / "a.py").write_text("VAL = 0\n")
        (ws / "b.py").write_text("VAL = 1\n")
        (ws / "tests").mkdir()
        (ws / "tests/test_a.py").write_text(
            "import unittest, a\nclass TA(unittest.TestCase):\n"
            "    def test_a(self): self.assertEqual(a.VAL, 1)\n"
        )
        (ws / "tests/test_b.py").write_text(
            "import unittest, b\nclass TB(unittest.TestCase):\n"
            "    def test_b(self): self.assertEqual(b.VAL, 1)\n"
        )
        specs = (
            VerifierSpec("va", [sys.executable, "-m", "unittest", "tests.test_a.TA"], ".", 5000),
            VerifierSpec("vb", [sys.executable, "-m", "unittest", "tests.test_b.TB"], ".", 5000),
        )
        with patch.dict(os.environ, self._base_env()):
            session = TerminalSession(
                ws,
                "Make both VAL == 1",
                require_modification=False,
                verifier_specs=specs,
                sandbox_config=SandboxConfig(ws),
            )
            # First establish baseline candidate on (a=0, b=1): va fails, vb passes -> score (1 passed).
            f0 = session.execute_action(TerminalAction("finish"))
            self.assertEqual(f0.status, "error")
            # Now break b while fixing a: (a=1, b=0) -> mixed batch: va passes, vb fails.
            session.execute_action(TerminalAction("write_file", path="a.py", content="VAL = 1\n"))
            session.execute_action(TerminalAction("write_file", path="b.py", content="VAL = 0\n"))
            f1 = session.execute_action(TerminalAction("finish"))
            self.assertEqual(f1.status, "error")
            # Consecutive finishes without editing must NOT oscillate a.py/b.py!
            snap1 = ((ws / "a.py").read_text(), (ws / "b.py").read_text())
            f2 = session.execute_action(TerminalAction("finish"))
            snap2 = ((ws / "a.py").read_text(), (ws / "b.py").read_text())
            self.assertEqual(f2.status, "error")
            self.assertEqual(snap1, snap2)
            # Now fix both atomically -> finish passes whole collection!
            session.execute_action(TerminalAction("write_file", path="a.py", content="VAL = 1\n"))
            session.execute_action(TerminalAction("write_file", path="b.py", content="VAL = 1\n"))
            f3 = session.execute_action(TerminalAction("finish"))
            self.assertEqual(f3.status, "ok")

    def test_e09_full_repair_loop_readonly_and_no_test_branches_with_builtin_wire(self):
        # 1) Full positive repair path via real OpenAIChatCompletionsProvider + _SAFE_OPENER mock
        ws = self.root / "ws_e09"
        ws.mkdir()
        (ws / "app.py").write_text("VALUE = 1\n")
        (ws / "tests").mkdir()
        test_src = (
            "import unittest, app\nclass T(unittest.TestCase):\n"
            "    def test_v(self): self.assertEqual(app.VALUE, 2)\n"
        )
        (ws / "tests/test_app.py").write_text(test_src)
        test_sha = hashlib.sha256((ws / "tests/test_app.py").read_bytes()).hexdigest()
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
        actions = iter([
            {"action_type": "read_file", "paths": ["app.py", "tests/test_app.py"]},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 9"},
            {"action_type": "command", "command": cmd},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 9", "replace_block": "VALUE = 2"},
            {"action_type": "command", "command": cmd},
            {"action_type": "finish", "explanation": "Fixed VALUE to 2 and verified."},
        ])
        wire_records: list[tuple[str, str]] = []

        def open_wire(request, **kwargs):
            raw_req = bytes(request.data)
            sha = hashlib.sha256(raw_req).hexdigest()
            prompt_text = json.loads(raw_req)["messages"][0]["content"]
            wire_records.append((sha, prompt_text))
            act = next(actions)
            payload = {
                "usage": {"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(act)}}],
            }
            return io.BytesIO(json.dumps(payload).encode("utf-8"))

        with patch.dict(os.environ, {**self._base_env(), "ONECODE_CONTEXT_PIN_BYTES": "4096"}), \
                patch.object(model_provider._SAFE_OPENER, "open", side_effect=open_wire):
            result = run_model_task(
                "Set VALUE to 2",
                ws,
                provider=OpenAIChatCompletionsProvider("offline-key", endpoint="https://x.test/v1/chat/completions"),
                api_key="offline-key",
                model="deepseek-chat",
                agent_mode="terminal",
                approval_mode="scoped_auto",
                run_id="e09-repair",
                max_turns=8,
                runtime_budget=ModelRuntimeBudget(max_total_tokens=100000),
            )
            code, inspected = inspect_run(ws, "e09-repair")
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["delivery_status"], "deliverable", result)
        self.assertEqual(code, 0)
        self.assertEqual(inspected["delivery_status"], "deliverable")
        self.assertEqual(hashlib.sha256((ws / "tests/test_app.py").read_bytes()).hexdigest(), test_sha)
        steps = result["terminal_steps"]
        self.assertEqual(len(wire_records), len(steps))
        for idx, step in enumerate(steps):
            rp = step["evidence"]["request_planning"]
            self.assertEqual(rp["body_sha256"], wire_records[idx][0])
            self.assertEqual(rp["wire_dispatch"]["body_sha256"], wire_records[idx][0])
            self.assertTrue(rp["wire_dispatch"]["frozen_wire_used"])
            self.assertNotIn("ONECODE_UNITTEST_CASES=", wire_records[idx][1])
            self.assertNotIn("ONECODE_UNITTEST_COMPLETE=", wire_records[idx][1])
        # Prompt sent before turn 4 (after failing turn 3 command) should include traceback frame without internal marker.
        self.assertIn("test_app.py", wire_records[3][1])

        # 2) Read-only task completes honestly with zero modification
        ro_actions = iter([
            {"action_type": "read_file", "path": "app.py"},
            {"action_type": "finish", "explanation": "Inspected app.py read-only."},
        ])
        with patch.dict(os.environ, self._base_env()), \
                patch.object(model_provider._SAFE_OPENER, "open", side_effect=lambda req, **kw: io.BytesIO(json.dumps({
                    "usage": {"total_tokens": 20},
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(next(ro_actions))}}],
                }).encode("utf-8"))):
            ro_res = run_model_task(
                "Inspect app.py",
                ws,
                provider=OpenAIChatCompletionsProvider("offline-key", endpoint="https://x.test/v1/chat/completions"),
                api_key="offline-key",
                model="deepseek-chat",
                agent_mode="terminal",
                execution_scope="read_only",
                run_id="e09-ro",
                max_turns=3,
            )
        self.assertEqual(ro_res["status"], "completed", ro_res)
        self.assertEqual(ro_res["modified_files"], [])
        self.assertFalse(ro_res["verifier_passed"])

        # 3) No-test workspace completes as unverified, never deliverable
        ws_notest = self.root / "ws_notest"
        ws_notest.mkdir()
        (ws_notest / "lib.py").write_text("X = 1\n")
        nt_actions = iter([
            {"action_type": "read_file", "path": "lib.py"},
            {"action_type": "write_file", "path": "lib.py", "content": "X = 2\n"},
            {"action_type": "finish", "explanation": "Updated X without tests."},
        ])
        with patch.dict(os.environ, self._base_env()), \
                patch.object(model_provider._SAFE_OPENER, "open", side_effect=lambda req, **kw: io.BytesIO(json.dumps({
                    "usage": {"total_tokens": 20},
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(next(nt_actions))}}],
                }).encode("utf-8"))):
            nt_res = run_model_task(
                "Set X = 2",
                ws_notest,
                provider=OpenAIChatCompletionsProvider("offline-key", endpoint="https://x.test/v1/chat/completions"),
                api_key="offline-key",
                model="deepseek-chat",
                agent_mode="terminal",
                approval_mode="scoped_auto",
                run_id="e09-notest",
                max_turns=4,
            )
        self.assertEqual(nt_res["status"], "completed", nt_res)
        self.assertEqual(nt_res["delivery_status"], "unverified")

    def test_e10_phased_terminal_preserves_provider_failure_and_resume_is_fresh_episode(self):
        import urllib.error

        ws = self.root / "ws_e10"
        ws.mkdir()
        (ws / "app.py").write_text("VALUE = 1\n")
        (ws / "tests").mkdir()
        (ws / "tests/test_app.py").write_text(
            "import unittest, app\nclass T(unittest.TestCase):\n"
            "    def test_v(self): self.assertEqual(app.VALUE, 2)\n"
        )
        err_503 = urllib.error.HTTPError("https://x.test/v1/chat/completions", 503, "busy", None, io.BytesIO(b"busy"))
        with patch.dict(os.environ, {**self._base_env(), "ONECODE_PHASED_SESSION": "1"}), \
                patch.object(model_provider._SAFE_OPENER, "open", side_effect=err_503), \
                patch.object(model_provider.time, "sleep"):
            halted = run_model_task(
                "Fix app.py",
                ws,
                provider=OpenAIChatCompletionsProvider("offline-key", endpoint="https://x.test/v1/chat/completions"),
                api_key="offline-key",
                model="deepseek-chat",
                agent_mode="phased_terminal",
                phased=True,
                approval_mode="scoped_auto",
                run_id="e10-phased-halt",
                max_turns=6,
                runtime_budget=ModelRuntimeBudget(max_total_tokens=20000),
            )
            entry, _, wal_err = read_global_wal_run_entry(ws, "e10-phased-halt")
        self.assertEqual(halted["status"], "halted")
        self.assertEqual(halted["delivery_status"], "blocked")
        self.assertIsInstance(halted.get("provider_failure"), dict, halted)
        self.assertEqual(halted["provider_failure"]["status_code"], 503)
        self.assertIsNone(wal_err)
        self.assertIsNotNone(entry)

        # Resume from halted run in terminal mode -> starts fresh episode without replaying commands
        resumed_prompts: list[str] = []
        res_actions = iter([
            {"action_type": "read_file", "path": "app.py"},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"},
            {"action_type": "command", "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]},
            {"action_type": "finish", "explanation": "Resumed and fixed."},
        ])

        def open_resume(request, **kwargs):
            raw_req = bytes(request.data)
            resumed_prompts.append(json.loads(raw_req)["messages"][0]["content"])
            return io.BytesIO(json.dumps({
                "usage": {"total_tokens": 30},
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(next(res_actions))}}],
            }).encode("utf-8"))

        with patch.dict(os.environ, self._base_env()), \
                patch.object(model_provider._SAFE_OPENER, "open", side_effect=open_resume):
            resumed = run_model_task(
                "Fix app.py",
                ws,
                provider=OpenAIChatCompletionsProvider("offline-key", endpoint="https://x.test/v1/chat/completions"),
                api_key="offline-key",
                model="deepseek-chat",
                agent_mode="terminal",
                approval_mode="scoped_auto",
                run_id="e10-resumed",
                resume_from_run_id="e10-phased-halt",
                max_turns=5,
            )
            code, inspected = inspect_run(ws, "e10-resumed")
        self.assertEqual(resumed["status"], "completed", resumed)
        self.assertEqual(resumed["delivery_status"], "deliverable")
        self.assertEqual(resumed["resumed_from"], "e10-phased-halt")
        self.assertEqual(resumed["resume_mode"], "fresh_episode")
        self.assertIn("Resumption context:", resumed_prompts[0])
        self.assertEqual(code, 0)
        self.assertEqual(inspected["delivery_status"], "deliverable")

    def test_e06_workspace_mutating_verifier_and_e10_failed_rollback_consistency(self):
        ws = self.root / "ws_e06_mut"
        ws.mkdir()
        (ws / "app.py").write_text("VAL = 1\n")
        (ws / "tests").mkdir()
        (ws / "tests/test_a.py").write_text(
            "import unittest, app\nclass TA(unittest.TestCase):\n"
            "    def test_a(self): self.assertEqual(app.VAL, 1)\n"
        )
        # Second verifier mutates workspace side-effect file when executed!
        (ws / "tests/test_b.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass TB(unittest.TestCase):\n"
            "    def test_b(self): Path('side_effect.txt').write_text('oops'); self.assertTrue(True)\n"
        )
        specs = (
            VerifierSpec("va", [sys.executable, "-m", "unittest", "tests.test_a.TA"], ".", 5000),
            VerifierSpec("vb", [sys.executable, "-m", "unittest", "tests.test_b.TB"], ".", 5000),
        )
        acts = iter([{"action_type": "finish", "explanation": "done"}])

        def fake_open(req, **kwargs):
            return io.BytesIO(json.dumps({
                "usage": {"total_tokens": 10},
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(next(acts))}}],
            }).encode("utf-8"))

        with patch.dict(os.environ, self._base_env()), \
                patch.object(model_provider._SAFE_OPENER, "open", side_effect=fake_open):
            res = run_model_task(
                "Verify integrity",
                ws,
                provider=OpenAIChatCompletionsProvider("offline-key", endpoint="https://x.test/v1/chat/completions"),
                api_key="offline-key",
                model="deepseek-chat",
                agent_mode="terminal",
                approval_mode="scoped_auto",
                verifier_specs=specs,
                sandbox_config=SandboxConfig(ws),
                require_modification=False,
                run_id="e06-mut",
                max_turns=2,
            )
            code, insp = inspect_run(ws, "e06-mut")
        self.assertEqual(res["status"], "halted", res)
        self.assertEqual(res["delivery_status"], "blocked", res)
        self.assertTrue(res.get("verifier_integrity_error"))
        self.assertFalse(res.get("verifier_passed"))
        self.assertEqual(code, 0)
        self.assertEqual(insp["delivery_status"], "blocked")


if __name__ == "__main__":
    unittest.main()

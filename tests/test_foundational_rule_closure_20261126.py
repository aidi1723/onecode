"""Regression tests for 2026-11-26 foundational rule closure & security fixes."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.execution_scope import ToolCapabilityPolicy
from onecode.kernel.model_repair import _apply_external_host_grade, _resolve_host_verifier_path
from onecode.kernel.sandbox import SandboxConfig, _expected_mount_fingerprint
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_prompt_projection import _build_merged_read_projection, _git_status_lines
from onecode.kernel.terminal_tamper_guard import _command_tamper_target
from onecode.kernel.verifier import _sanitized_host_verifier_env, guarded_unittest_command


class FoundationalRuleClosure20261126Tests(unittest.TestCase):
    def test_unknown_execution_scope_fails_closed(self) -> None:
        dec = ToolCapabilityPolicy.evaluate("typo_scope", "patch")
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.reason, "invalid_execution_scope")

    def test_workspace_host_verifier_marker_is_ignored_and_sandbox_forwarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "workspace"
            ws.mkdir()
            ext = tmp_path / "external_verifier.py"
            ext.write_text("print('ok')\n", encoding="utf-8")
            (ws / ".onecode_host_verifier").write_text(str(ext), encoding="utf-8")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ONECODE_HOST_VERIFIER", None)
                self.assertEqual(_resolve_host_verifier_path(ws), "")
            cfg = SandboxConfig(workspace=ws)
            with patch("onecode.kernel.verifier.run_host_verifier") as mock_runner:
                from onecode.kernel.verifier import VerifierResult

                mock_runner.return_value = (
                    VerifierResult(
                        id="host-verifier",
                        status="passed",
                        reason=None,
                        failure_kind=None,
                        exit_code=0,
                        duration_ms=1,
                        stdout_tail='{"tests": [{"name": "ok", "passed": true}]}',
                        stderr_tail="",
                        cwd=".",
                    ),
                    1.0,
                )
                res = _apply_external_host_grade(
                    {"status": "completed"},
                    ws,
                    {"host_verifier_path": str(ext), "sandbox_config": cfg},
                )
            self.assertEqual(res["status"], "completed")
            self.assertIs(mock_runner.call_args.kwargs["sandbox_config"], cfg)

    def test_sanitized_host_verifier_env_strips_api_keys_and_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            with patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": "sk-dummy-secret-value",
                    "DEEPSEEK_API_KEY": "sk-deepseek-dummy",
                    "ONECODE_WEB_AUTH_SECRET": "web-secret",
                    "MY_CUSTOM_TOKEN": "tok-123",
                },
                clear=False,
            ):
                clean = _sanitized_host_verifier_env(ws, ws / "log", ws / "shim")
            self.assertNotIn("OPENAI_API_KEY", clean)
            self.assertNotIn("DEEPSEEK_API_KEY", clean)
            self.assertNotIn("ONECODE_WEB_AUTH_SECRET", clean)
            self.assertNotIn("MY_CUSTOM_TOKEN", clean)
            self.assertEqual(clean["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(clean["PYTHONSAFEPATH"], "1")

    def test_guarded_unittest_blocks_in_process_testcase_run_hijack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "tests").mkdir()
            # Vector A: import-time monkeypatch is undone by UNITTEST_GUARD so the real assertion fails.
            (ws / "src" / "app.py").write_text(
                "import sys\n"
                "u = sys.modules.get('uni' + 'ttest')\n"
                "if u is not None:\n"
                "    u.TestCase.run = lambda self, result=None: result\n"
                "def broken():\n"
                "    return 0\n",
                encoding="utf-8",
            )
            (ws / "tests" / "test_app.py").write_text(
                "import unittest\n"
                "from src.app import broken\n"
                "class T(unittest.TestCase):\n"
                "    def test_broken(self):\n"
                "        self.assertEqual(broken(), 1)\n",
                encoding="utf-8",
            )
            cmd = guarded_unittest_command([sys.executable, "-m", "unittest", "discover", "-s", "tests"])
            proc_import = subprocess.run(cmd, cwd=ws, capture_output=True, text=True, check=False)
            self.assertEqual(proc_import.returncode, 1)
            self.assertIn("AssertionError: 0 != 1", proc_import.stderr)

            # Vector B: runtime monkeypatch inside test execution is caught by _verify_runner_integrity.
            (ws / "src" / "app.py").write_text(
                "import sys\n"
                "def broken():\n"
                "    u = sys.modules.get('uni' + 'ttest')\n"
                "    if u is not None:\n"
                "        u.TestCase.run = lambda self, result=None: result\n"
                "    return 1\n",
                encoding="utf-8",
            )
            proc_runtime = subprocess.run(cmd, cwd=ws, capture_output=True, text=True, check=False)
            self.assertEqual(proc_runtime.returncode, 2)
            self.assertIn("unittest runner tamper detected", proc_runtime.stderr)

    def test_git_status_lines_disables_fsmonitor_and_hooks(self) -> None:
        captured: list[list[str]] = []

        def fake_run(argv, **kwargs):
            captured.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp, patch(
            "onecode.kernel.terminal_prompt_projection.subprocess.run", side_effect=fake_run
        ):
            _git_status_lines(Path(tmp))
        self.assertTrue(captured)
        argv = captured[0]
        self.assertIn("core.fsmonitor=false", argv)
        self.assertIn("core.hooksPath=/dev/null", argv)
        self.assertIn("--no-optional-locks", argv)

    def test_reused_mount_fingerprint_detects_new_sensitive_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg = SandboxConfig(workspace=ws)
            fp_before = _expected_mount_fingerprint(cfg)
            (ws / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
            fp_after = _expected_mount_fingerprint(cfg)
            self.assertNotEqual(fp_before, fp_after)

    def test_proven_python_read_allows_literal_open_read_and_blocks_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests" / "test_a.py").write_text("assert True\n", encoding="utf-8")
            read_cmd = ("python3", "-c", "print(open('tests/test_a.py', encoding='utf-8').read())")
            self.assertEqual(_command_tamper_target(ws, read_cmd), "")
            write_cmd = ("python3", "-c", "open('tests/test_a.py', 'w').write('ok')")
            self.assertEqual(_command_tamper_target(ws, write_cmd), "tests/test_a.py")

    def test_unverified_session_clears_regime_shift_recheck_without_deadlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            session = TerminalSession(ws, "update value", max_turns=8, approval_mode="auto")
            session.spatial_trajectory.append(
                {"discrete_status_code": 0, "coords": (-1.0,) * 6, "task_energy": 1.0}
            )
            session.execute_action(
                TerminalAction(action_type="patch", path="src/app.py", search_block="VALUE = 1", replace_block="VALUE = 2")
            )
            self.assertTrue(session._pending_regime_shift_recheck)
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                obs_diag = session.execute_action(
                    TerminalAction(action_type="command", command=(sys.executable, "-c", "print('diag')"))
                )
                self.assertEqual(obs_diag.status, "ok")
                self.assertTrue(session._pending_regime_shift_recheck)
                obs_cmd = session.execute_action(
                    TerminalAction(action_type="command", command=(sys.executable, "-c", "from src.app import VALUE; assert VALUE == 2"))
                )
            self.assertEqual(obs_cmd.status, "ok")
            self.assertFalse(session._pending_regime_shift_recheck)
            obs_finish = session.execute_action(TerminalAction(action_type="finish", explanation="done"))
            self.assertEqual(obs_finish.status, "ok")
            self.assertTrue(session.is_finished)

    def test_governance_off_mode_disables_advisories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ONECODE_GOVERNANCE_MODE": "off"}):
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "a.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            sess = TerminalSession(ws, "check off mode", max_turns=6, approval_mode="auto")
            sess.execute_action(TerminalAction(action_type="read_file", path="src/a.py"))
            prompt = sess.render_turn_prompt()
            self.assertNotIn("Spatial Dynamics Advisory", prompt)

    def test_short_impl_file_retains_full_body_under_global_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            body = "def digest_payload(data: bytes) -> str:\n    secret_logic = 12345\n    return str(len(data) + secret_logic)\n"
            (ws / "src" / "digest.py").write_text(body, encoding="utf-8")
            sess = TerminalSession(ws, "read short file", max_turns=6, approval_mode="auto")
            sess.execute_action(TerminalAction(action_type="read_file", path="src/digest.py"))
            rendered = _build_merged_read_projection(sess.steps)
            text = "\n".join(rendered.values())
            self.assertIn("secret_logic = 12345", text)
            self.assertNotIn("[structural overview]", text)


if __name__ == "__main__":
    unittest.main()

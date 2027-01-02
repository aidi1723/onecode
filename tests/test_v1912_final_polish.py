"""Regression tests for v1.9.12 final audit polish items."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode import __version__
from onecode.cli import build_parser, main as cli_main
from onecode.kernel.mcp_server import handle_mcp_message
from onecode.kernel.native_pytest import PYTEST_GUARD
from onecode.kernel.native_verifiers import native_test_runner, native_verifier_allowed
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.verifier import VerifierResult, VerifierSpec


class V1912FinalPolishTests(unittest.TestCase):
    def test_native_test_runner_allows_trusted_path_python_and_rejects_untrusted_paths(self) -> None:
        cmd = [sys.executable, "-m", "pytest", "tests"]
        self.assertEqual(native_test_runner(cmd), ("pytest", ["tests"]))
        self.assertTrue(native_verifier_allowed(cmd))
        self.assertIsNone(native_test_runner(["/workspace/evil/python3", "-m", "pytest", "tests"]))
        self.assertIsNone(native_test_runner(["/workspace/evil/python3.12", "-m", "pytest", "tests"]))

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
            tests_dir = ws / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_calc.py").write_text(
                "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
                encoding="utf-8",
            )
            spec = VerifierSpec("pt", cmd, ".", 10000)

            def _fake_guarded_pytest(argv, _workspace, _timeout, **_kwargs):
                self.assertEqual(argv[1:3], ["-I", "-c"])
                self.assertEqual(argv[3], PYTEST_GUARD)
                token = argv[4]
                receipt = json.dumps(
                    {
                        "completed": True,
                        "exit_code": 0,
                        "failed": 0,
                        "passed": 1,
                        "selected": 1,
                        "skipped": 0,
                        "token": token,
                        "xfailed": 0,
                        "xpassed": 0,
                    },
                    sort_keys=True,
                )
                return 0, "=== 1 passed in 0.01s ===\n", f"ONECODE_PYTEST_COMPLETION={receipt}\n"

            with (
                patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}),
                patch("onecode.kernel.execution_tools._run_command", side_effect=_fake_guarded_pytest),
            ):
                session = TerminalSession(
                    ws,
                    "Fix add()",
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                    verifier_spec=spec,
                )
                self.assertEqual(
                    session.execute_action(
                        TerminalAction("patch", path="calc.py", search_block="return a - b", replace_block="return a + b")
                    ).status,
                    "ok",
                )
                obs = session.execute_action(TerminalAction("command", command=tuple(cmd)))
                self.assertEqual(obs.status, "ok", obs)
                self.assertTrue(session.target_verification_passed())

    def test_mcp_verify_auto_detected_returns_redacted_tails_and_exit_code(self) -> None:
        fake_secret = "sk-" + "MCPVERIFYSECRET0000123456"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tests_dir = ws / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_demo.py").write_text(
                "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            fake_result = VerifierResult(
                id="python-unittest",
                status="passed",
                reason=None,
                failure_kind=None,
                exit_code=0,
                duration_ms=12,
                stdout_tail=f"ok api_key={fake_secret}\n",
                stderr_tail=f"Ran 1 test token={fake_secret}\nOK\n",
                cwd=str(ws),
                command=["python3", "-m", "unittest", "discover", "-s", "tests"],
            )
            with patch("onecode.kernel.verifier.run_verifier", return_value=fake_result):
                resp = handle_mcp_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "tools/call",
                        "params": {"name": "onecode_verify", "arguments": {"workspace": str(ws)}},
                    }
                )
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])
            body = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(body["status"], "passed")
            self.assertEqual(body["verifier_id"], "python-unittest")
            self.assertEqual(body["exit_code"], 0)
            self.assertIn("[REDACTED]", body["stdout_tail"])
            self.assertIn("[REDACTED]", body["stderr_tail"])
            self.assertNotIn(fake_secret, body["stdout_tail"])
            self.assertNotIn(fake_secret, body["stderr_tail"])

    def test_cli_version_flags_do_not_conflict_with_release_subcommand(self) -> None:
        for flag in ("--version", "-V"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as ctx:
                cli_main([flag])
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(buf.getvalue().strip(), f"onecode {__version__}")

        ns = build_parser().parse_args(["release", "snapshot", "--root", ".", "--version", "0.8.0"])
        self.assertEqual(ns.subcommand, "release")
        self.assertEqual(ns.version, "0.8.0")


if __name__ == "__main__":
    unittest.main()

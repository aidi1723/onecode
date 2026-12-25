"""MCP server protocol for ledger, sandbox, verifier, diagnostics, and symbol locator tools."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.mcp_server import (
    generate_mcp_client_config,
    handle_mcp_message,
    serve_stdio,
)


class McpServerTests(unittest.TestCase):
    def test_initialize_and_tools_list(self) -> None:
        initialized = handle_mcp_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        })
        self.assertEqual(initialized["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(initialized["result"]["serverInfo"]["name"], "onecode")
        listed = handle_mcp_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = [item["name"] for item in listed["result"]["tools"]]
        expected = [
            "onecode_ledger",
            "onecode_sandbox",
            "onecode_verify",
            "onecode_doctor",
            "onecode_locate",
            "onecode_audit",
            "onecode_inspect",
            "onecode_verifier_presets",
            "onecode_run_task",
            "onecode_resume",
            "onecode_recover_workspace",
        ]
        self.assertEqual(names, expected)
        self.assertIsNone(handle_mcp_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_ledger_sandbox_and_verify_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            ledger = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "onecode_ledger", "arguments": {"workspace": str(workspace)}},
            })
            ledger_body = json.loads(ledger["result"]["content"][0]["text"])
            self.assertEqual(ledger_body["runs"], [])

            with patch("onecode.kernel.sandbox.run_sandbox_smoke", return_value={"status": "blocked", "reason": "docker_not_found"}):
                sandbox = handle_mcp_message({
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "onecode_sandbox", "arguments": {"workspace": str(workspace)}},
                })
            sandbox_body = json.loads(sandbox["result"]["content"][0]["text"])
            self.assertEqual(sandbox_body["reason"], "docker_not_found")

            verify = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "onecode_verify", "arguments": {"workspace": str(workspace)}},
            })
            verify_body = json.loads(verify["result"]["content"][0]["text"])
            self.assertEqual(verify_body["reason"], "tests_absent")

    def test_doctor_locate_and_audit_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            doc_msg = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "onecode_doctor", "arguments": {}},
            })
            doc_body = json.loads(doc_msg["result"]["content"][0]["text"])
            self.assertIn("checks", doc_body)

            # Create sample python file for locator
            src_dir = workspace / "src"
            src_dir.mkdir()
            (src_dir / "calculator.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n",
                encoding="utf-8",
            )
            tb = 'Traceback (most recent call last):\n  File "src/calculator.py", line 2, in add\n    return a + b\n'
            loc_msg = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "onecode_locate",
                    "arguments": {"workspace": str(workspace), "traceback": tb},
                },
            })
            loc_body = json.loads(loc_msg["result"]["content"][0]["text"])
            self.assertEqual(loc_body["status"], "completed")

            audit_msg = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "onecode_audit", "arguments": {"workspace": str(workspace)}},
            })
            audit_body = json.loads(audit_msg["result"]["content"][0]["text"])
            self.assertEqual(audit_body["status"], "completed")
            self.assertFalse(audit_body["tamper_detected"])

    def test_generate_mcp_client_config(self) -> None:
        claude_cfg = generate_mcp_client_config("claude")
        self.assertIn("onecode", claude_cfg["mcpServers"])
        self.assertEqual(claude_cfg["mcpServers"]["onecode"]["args"], ["-m", "onecode.kernel.mcp_server"])

        cursor_cfg = generate_mcp_client_config("cursor")
        self.assertIn("onecode", cursor_cfg["mcpServers"])

        goose_cfg = generate_mcp_client_config("goose")
        self.assertIn("onecode", goose_cfg["extensions"])
        self.assertEqual(goose_cfg["extensions"]["onecode"]["type"], "stdio")

        lc_cfg = generate_mcp_client_config("librechat")
        self.assertEqual(lc_cfg["mcpServers"]["onecode"]["type"], "stdio")
        self.assertTrue(lc_cfg["mcpServers"]["onecode"]["startup"])
        self.assertTrue(lc_cfg["mcpServers"]["onecode"]["chatMenu"])

    def test_cli_mcp_config_output(self) -> None:
        from contextlib import redirect_stdout
        from onecode.cli import main

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["mcp", "--config", "--target", "cursor"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("mcpServers", data)
        self.assertIn("onecode", data["mcpServers"])

    def test_stdio_round_trip_ignores_notifications(self) -> None:
        incoming = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        outgoing = io.StringIO()
        serve_stdio(incoming, outgoing)
        lines = [line for line in outgoing.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["id"], 9)

    @patch.dict("sys.modules", {"onecode.kernel.terminal_governance_hook": None})
    def test_mcp_audit_returns_neutral_state_without_legacy_governance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            message = handle_mcp_message({
                "jsonrpc": "2.0", "id": 13, "method": "tools/call",
                "params": {"name": "onecode_audit", "arguments": {"workspace": tmp, "status_code": 0}},
            })
            body = json.loads(message["result"]["content"][0]["text"])
            self.assertEqual(body["status"], "completed")
            self.assertEqual(body["status_code"], 0)
            self.assertNotIn("zi" + "wei_governance", body)
            self.assertFalse(body["tamper_detected"])

    def test_locate_symbol_and_audit_state_governance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            src_dir = workspace / "src"
            src_dir.mkdir()
            (src_dir / "calculator.py").write_text(
                "def multiply(x: int, y: int) -> int:\n    return x * y\n",
                encoding="utf-8",
            )
            (src_dir / "service.py").write_text(
                "from src.calculator import multiply\n\ndef area(w: int, h: int) -> int:\n    return multiply(w, h)\n",
                encoding="utf-8",
            )

            sym_msg = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "onecode_locate",
                    "arguments": {"workspace": str(workspace), "symbol": "multiply"},
                },
            })
            sym_body = json.loads(sym_msg["result"]["content"][0]["text"])
            self.assertEqual(sym_body["status"], "completed")
            self.assertEqual(sym_body["symbol"], "multiply")
            self.assertEqual(sym_body["definitions"][0]["file_path"], "src/calculator.py")
            self.assertEqual(sym_body["callers"][0]["caller"], "area")

            missing_msg = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "onecode_locate", "arguments": {"workspace": str(workspace)}},
            })
            self.assertTrue(missing_msg["result"]["isError"])
            missing_body = json.loads(missing_msg["result"]["content"][0]["text"])
            self.assertEqual(missing_body["error"], "missing_traceback_or_symbol")

            audit_msg = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "onecode_audit",
                    "arguments": {"workspace": str(workspace), "status_code": 21},
                },
            })
            audit_body = json.loads(audit_msg["result"]["content"][0]["text"])
            self.assertEqual(audit_body["status"], "completed")
            self.assertEqual(audit_body["status_code"], 21)
            self.assertNotIn("zi" + "wei_governance", audit_body)

    def test_new_mcp_tools_inspect_presets_verify_run_task_and_resume(self) -> None:
        from onecode.kernel.verifier import VerifierResult

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            presets_msg = handle_mcp_message({
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {"name": "onecode_verifier_presets", "arguments": {"workspace": str(workspace)}},
            })
            presets_body = json.loads(presets_msg["result"]["content"][0]["text"])
            self.assertEqual(presets_body["status"], "completed")
            self.assertFalse(presets_body["policy_present"])
            self.assertTrue(any(p["id"] == "python-unittest" for p in presets_body["presets"]))

            passed = VerifierResult(
                id="python-unittest", status="passed", reason=None, failure_kind=None,
                exit_code=0, duration_ms=5, stdout_tail="OK", stderr_tail="",
                stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
            )
            with patch("onecode.kernel.verifier.run_verifier", return_value=passed):
                ver_msg = handle_mcp_message({
                    "jsonrpc": "2.0",
                    "id": 21,
                    "method": "tools/call",
                    "params": {"name": "onecode_verify", "arguments": {"workspace": str(workspace), "verifier": "python-unittest"}},
                })
            ver_body = json.loads(ver_msg["result"]["content"][0]["text"])
            self.assertEqual(ver_body["status"], "passed")
            self.assertEqual(ver_body["verifier_id"], "python-unittest")

            with patch("onecode.kernel.run_inspection.inspect_run", return_value=(0, {
                "run_id": "r-100", "status": "completed", "delivery_status": "deliverable", "reason": None,
            })):
                insp_msg = handle_mcp_message({
                    "jsonrpc": "2.0",
                    "id": 22,
                    "method": "tools/call",
                    "params": {"name": "onecode_inspect", "arguments": {"workspace": str(workspace), "run_id": "r-100"}},
                })
            insp_body = json.loads(insp_msg["result"]["content"][0]["text"])
            self.assertFalse(insp_msg["result"]["isError"])
            self.assertEqual(insp_body["run_id"], "r-100")
            self.assertEqual(insp_body["delivery_status"], "deliverable")

            secret_key = "sk-mcp-secret-must-not-leak"
            with patch.dict("os.environ", {
                "ONECODE_ALLOWED_WORKSPACE_ROOTS": str(workspace),
                "ONECODE_MODEL_PROVIDER": "chat",
                "OPENAI_API_KEY": secret_key,
            }, clear=True), patch(
                "onecode.kernel.model_loop.run_model_task",
                return_value={
                    "run_id": "run-mcp-1", "status": "completed", "agent_mode": "phased_terminal",
                    "delivery_status": "deliverable", "reason": "agent_finished", "turns_completed": 3,
                    "modified_files": ["src/a.py"],
                },
            ) as run_model:
                run_msg = handle_mcp_message({
                    "jsonrpc": "2.0",
                    "id": 23,
                    "method": "tools/call",
                    "params": {
                        "name": "onecode_run_task",
                        "arguments": {
                            "workspace": str(workspace),
                            "task": "Fix src/a.py",
                            "agent_mode": "phased_terminal",
                            "execution_scope": "patch_guarded",
                            "rollback_on_failure": True,
                            "max_turns": 8,
                            "verifier": "python-unittest",
                        },
                    },
                })
                run_text = run_msg["result"]["content"][0]["text"]
                self.assertNotIn(secret_key, run_text)
                self.assertFalse(run_msg["result"]["isError"])
                kwargs = run_model.call_args.kwargs
                self.assertEqual(kwargs["agent_mode"], "phased_terminal")
                self.assertTrue(kwargs["phased"])
                self.assertEqual(kwargs["execution_scope"], "patch_guarded")
                self.assertEqual(kwargs["approval_mode"], "scoped_auto")
                self.assertTrue(kwargs["rollback_on_failure"])
                self.assertEqual(kwargs["max_turns"], 8)
                self.assertEqual(kwargs["verifier_specs"][0].id, "python-unittest")

                resume_msg = handle_mcp_message({
                    "jsonrpc": "2.0",
                    "id": 24,
                    "method": "tools/call",
                    "params": {"name": "onecode_resume", "arguments": {"workspace": str(workspace), "run_id": "run-mcp-1"}},
                })
                self.assertFalse(resume_msg["result"]["isError"])
                self.assertEqual(run_model.call_args.kwargs["resume_from_run_id"], "run-mcp-1")

                # Allowlist enforcement on workspace outside ONECODE_ALLOWED_WORKSPACE_ROOTS
                with tempfile.TemporaryDirectory() as outside:
                    denied = handle_mcp_message({
                        "jsonrpc": "2.0",
                        "id": 25,
                        "method": "tools/call",
                        "params": {"name": "onecode_run_task", "arguments": {"workspace": outside, "task": "edit"}},
                    })
                    self.assertTrue(denied["result"]["isError"])

    def test_mcp_server_subprocess_stdio_round_trip(self) -> None:
        import os
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "onecode_doctor", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "onecode_verifier_presets", "arguments": {"workspace": tmp}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "onecode_inspect", "arguments": {"workspace": tmp, "run_id": "missing-run"}}},
            ]
            stdin_data = "\n".join(json.dumps(r) for r in requests) + "\n"
            env = {**os.environ, "PYTHONPATH": str(repo_root / "src"), "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp}
            completed = subprocess.run(
                [sys.executable, "-m", "onecode.kernel.mcp_server"],
                input=stdin_data,
                text=True,
                capture_output=True,
                env=env,
                timeout=30,
                check=True,
            )
            responses = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
            self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4, 5])
            self.assertEqual(len(responses[1]["result"]["tools"]), 11)
            self.assertFalse(responses[2]["result"]["isError"])
            self.assertFalse(responses[3]["result"]["isError"])
            self.assertTrue(responses[4]["result"]["isError"])

    def test_mcp_run_task_emits_progress_notifications_when_token_present(self) -> None:
        from types import SimpleNamespace

        notifications: list[dict[str, object]] = []

        def fake_run_model_task(task: str, **kwargs: object) -> dict[str, object]:
            on_turn = kwargs.get("on_turn")
            if callable(on_turn):
                on_turn({"turn_index": 1, "action": {"action_type": "read_file"}, "observation": {"status": "ok"}})
                on_turn({"turn_index": 2, "action": {"action_type": "finish"}, "observation": {"status": "ok"}})
            return {
                "status": "completed",
                "run_id": "prog-1",
                "agent_mode": "terminal",
                "delivery_status": "deliverable",
                "turns_completed": 2,
                "modified_files": [],
                "verifier_results": [],
            }

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict("os.environ", {"ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp}, clear=False), patch(
                "onecode.kernel.model_loop.run_model_task",
                side_effect=fake_run_model_task,
            ), patch(
                "onecode.kernel.effective_model_config.resolve_effective_model_config",
                return_value=SimpleNamespace(model="m", api_key="k", provider="openai-compatible", endpoint="http://127.0.0.1/v1"),
            ):
                resp = handle_mcp_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {
                            "name": "onecode_run_task",
                            "_meta": {"progressToken": "tok-1"},
                            "arguments": {"workspace": tmp, "task": "check", "max_turns": 5},
                        },
                    },
                    notify=notifications.append,
                )
        assert resp is not None
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(len(notifications), 2)
        self.assertEqual(notifications[0]["progressToken"], "tok-1")
        self.assertEqual(notifications[0]["progress"], 1)
        self.assertEqual(notifications[0]["total"], 5)
        self.assertIn("read_file", str(notifications[0]["message"]))
        self.assertEqual(notifications[1]["progress"], 2)


if __name__ == "__main__":
    unittest.main()

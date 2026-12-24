from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from onecode import benchmark, shell_launcher
from onecode.cli_commands.read_only import (
    READ_ONLY_COMMANDS,
    dispatch_read_only_command,
    math_audit_payload,
    register_read_only_commands,
)
from onecode.kernel.injected_test_runner import (
    classify_injected_test_failure,
    parse_junit_xml,
    parse_pytest_summary,
    resolve_task_test_command,
)
from onecode.kernel.mcp_client import (
    McpClientError,
    McpListToolsAction,
    McpProxyTool,
    McpStdioClient,
    load_mcp_servers,
    register_mcp_list_tools_action,
    register_mcp_tools,
)
from onecode.kernel.execution_tools import ToolRegistry


class _QuietHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class ReadOnlyCliCommandsTests(unittest.TestCase):
    def test_register_and_dispatch_all_read_only_commands(self) -> None:
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="subcommand")
        register_read_only_commands(subparsers)

        self.assertEqual(
            READ_ONLY_COMMANDS,
            frozenset({"math-audit", "list-runs", "doctor", "inspect", "shell-schema"}),
        )
        self.assertIsNone(dispatch_read_only_command(argparse.Namespace(subcommand="unknown")))

        payload = math_audit_payload()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["state_count"], 64)
        self.assertTrue(payload["invariants_ok"])
        self.assertIn("self_loop_fixed_point_count", payload)
        self.assertIn("energy_decrease_transition_count", payload)

        with tempfile.TemporaryDirectory() as tmp:
            for argv, expected_codes in (
                (["math-audit"], (0,)),
                (["shell-schema"], (0,)),
                (["list-runs", "--workspace", tmp], (0,)),
                (["doctor"], (0, 1)),
                (["inspect", "--workspace", tmp, "--run-id", "missing-run"], (1,)),
            ):
                args = parser.parse_args(argv)
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = dispatch_read_only_command(args)
                self.assertIn(rc, expected_codes, f"argv={argv} output={buf.getvalue()}")
                parsed = json.loads(buf.getvalue())
                self.assertIsInstance(parsed, dict)

            args_doc = parser.parse_args(["doctor"])
            buf_doc = io.StringIO()
            with (
                mock.patch("onecode.cli_commands.read_only.run_doctor", return_value={"status": "ok"}),
                mock.patch("sys.stdout", buf_doc),
            ):
                self.assertEqual(dispatch_read_only_command(args_doc), 0)


class InjectedTestRunnerTests(unittest.TestCase):
    def test_parse_pytest_summary_all_three_strategies(self) -> None:
        banner = parse_pytest_summary(
            "collecting ...\n==== 1 failed, 3 passed, 2 skipped, 1 error in 0.14s ====\n"
        )
        self.assertEqual((banner.passed, banner.failed, banner.errors, banner.skipped), (3, 1, 1, 2))
        self.assertEqual(banner.total, 5)
        self.assertAlmostEqual(banner.pass_rate, 0.6, places=3)

        tail = parse_pytest_summary("step1\n4 passed\n")
        self.assertEqual(tail.passed, 4)
        self.assertEqual(tail.raw_summary, "tail-tokens")

        line_events = parse_pytest_summary("test_a.py::test_one PASSED\ntest_a.py::test_two FAILED\n")
        self.assertEqual((line_events.passed, line_events.failed), (1, 1))
        self.assertEqual(line_events.raw_summary, "line-events")

        empty = parse_pytest_summary("nothing matched")
        self.assertEqual(empty.total, 0)
        self.assertEqual(empty.raw_summary, "none")

    def test_parse_junit_xml_suites_testcases_and_errors(self) -> None:
        suite = parse_junit_xml('<testsuite tests="5" failures="1" errors="1" skipped="1" />')
        self.assertEqual((suite.passed, suite.failed, suite.errors, suite.skipped, suite.total), (2, 1, 1, 1, 4))

        nested = parse_junit_xml(
            "<testsuites>"
            '<testsuite tests="2" failures="0" errors="0" skipped="0" />'
            '<testsuite tests="1" failures="1" errors="0" skipped="0" />'
            "</testsuites>"
        )
        self.assertEqual((nested.passed, nested.failed, nested.total), (2, 1, 3))

        cases_only = parse_junit_xml(
            "<report><testcase/><testcase><failure/></testcase><testcase><skipped/></testcase></report>"
        )
        self.assertEqual((cases_only.passed, cases_only.failed, cases_only.skipped), (1, 1, 1))

        bad = parse_junit_xml("<broken")
        self.assertEqual(bad.raw_summary, "parse_error")
        self.assertEqual(parse_junit_xml("").total, 0)

    def test_resolve_command_and_failure_classification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_dir = root / "task"
            ws = root / "ws"
            task_dir.mkdir()
            ws.mkdir()
            (task_dir / "verifier.toml").write_text('command = "pytest -q tests/smoke.py"\n', encoding="utf-8")
            self.assertEqual(
                resolve_task_test_command("t1", task_dir, ws),
                ["pytest", "-q", "tests/smoke.py"],
            )

            django_ws = root / "django_ws"
            (django_ws / "tests").mkdir(parents=True)
            (django_ws / "tests" / "runtests.py").write_text("", encoding="utf-8")
            self.assertEqual(
                resolve_task_test_command("t2", None, django_ws, Path("tests/a.py")),
                [sys.executable, "tests/runtests.py", "tests/a.py"],
            )

            default_cmd = resolve_task_test_command("generic", None, ws, Path("tests/b.py"))
            self.assertIn("-m", default_cmd)
            self.assertEqual(default_cmd[-1], "tests/b.py")

        cases = [
            ("ModuleNotFoundError: No module named 'yaml'", "", 1, "missing_dependency"),
            ("", "PluginValidationError: conflict", 3, "plugin_incompatibility"),
            ("DJANGO_SETTINGS_MODULE is not defined", "", 1, "django_environment_required"),
            ("INTERNALERROR> crash", "", 3, "collection_error"),
            ("1 FAILED tests/x.py::test_it", "", 1, "assertion_failure"),
            ("segfault", "", 139, "unknown_failure"),
        ]
        for out, err, code, expected in cases:
            self.assertEqual(classify_injected_test_failure(out, err, code)["category"], expected)


class McpClientEdgeTests(unittest.TestCase):
    def test_validation_timeout_error_and_load_servers(self) -> None:
        with self.assertRaises(ValueError):
            McpStdioClient([])

        client = McpStdioClient(["fake-mcp"], timeout_seconds=5)
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("fake-mcp", 5)):
            with self.assertRaises(McpClientError):
                client.list_tools()

        bad_rc = subprocess.CompletedProcess(["fake-mcp"], 2, stdout="", stderr="boom")
        with mock.patch("subprocess.run", return_value=bad_rc):
            with self.assertRaises(McpClientError):
                client.list_tools()

        rpc_err = subprocess.CompletedProcess(
            ["fake-mcp"],
            0,
            stdout=json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"message": "denied"}}) + "\n",
            stderr="",
        )
        with mock.patch("subprocess.run", return_value=rpc_err):
            with self.assertRaises(McpClientError):
                client.call_tool("x", {})

        registry = ToolRegistry()
        bad_reg = register_mcp_tools(registry, server_name="../bad", command=["ok"], remote_names=["tool"])
        self.assertEqual(bad_reg["status"], "halted")
        self.assertEqual(bad_reg["reason"], "malformed_input")
        register_mcp_list_tools_action(registry, server_name="good", command=[])
        self.assertIsNone(registry.get("mcp.good.list_tools"))

        proxy = McpProxyTool(
            name="mcp.s.t",
            requires_approval=True,
            command=("fake-mcp",),
            remote_name="t",
        )
        with mock.patch("onecode.kernel.mcp_client._mcp_launch", side_effect=McpClientError("sandbox_required")):
            res_sandbox = proxy.execute({}, Path("."))
        self.assertEqual(res_sandbox["status"], "halted")
        self.assertEqual(res_sandbox["reason"], "sandbox_required")

        with (
            mock.patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "off"}),
            mock.patch("onecode.kernel.mcp_client.McpStdioClient.call_tool", side_effect=McpClientError("rpc")),
        ):
            res_err = proxy.execute({}, Path("."))
            self.assertEqual(res_err["status"], "halted")
            self.assertEqual(res_err["reason"], "action_exception")

        list_action = McpListToolsAction(
            name="mcp.s.list_tools",
            requires_approval=False,
            command=("fake-mcp",),
            server_name="s",
            registry=registry,
        )
        with (
            mock.patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "off"}),
            mock.patch("onecode.kernel.mcp_client.McpStdioClient.list_tools", side_effect=McpClientError("io")),
        ):
            res_list = list_action.execute({}, Path("."))
            self.assertEqual(res_list["status"], "halted")
            self.assertEqual(res_list["reason"], "action_exception")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (home / "mcp_servers.json").write_text(
                json.dumps({"mcpServers": {"demo": {"command": ["python3", "-m", "demo"]}}}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"ONECODE_HOME": str(home)}):
                load_mcp_servers(registry, Path(tmp))
            self.assertIsNotNone(registry.get("mcp.demo.list_tools"))


class ShellLauncherTests(unittest.TestCase):
    def _config(self, root: Path) -> shell_launcher.ShellLaunchConfig:
        return shell_launcher.ShellLaunchConfig(
            onecode_root=root,
            librechat_dir=root / "onecode-librechat",
            onecode_host="127.0.0.1",
            onecode_port=18111,
            librechat_host="127.0.0.1",
            librechat_port=13080,
            mongo_port=27019,
            api_token="tok-secret-123",
            workspace_root=root,
            runtime_state_root=root / "state",
        )

    def test_env_runtime_config_secrets_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root)
            cfg_path = shell_launcher.build_runtime_config(cfg)
            self.assertTrue(cfg_path.is_file())
            yaml_text = cfg_path.read_text(encoding="utf-8")
            self.assertIn("127.0.0.1:18111", yaml_text)
            self.assertIn("${ONECODE_API_BASE_URL}", yaml_text)

            lc_env = shell_launcher.build_librechat_env(cfg, {})
            oc_env = shell_launcher.build_onecode_env(cfg, {})
            self.assertEqual(lc_env["ONECODE_API_BASE_URL"], "http://127.0.0.1:18111/v1")
            self.assertEqual(lc_env["PORT"], "13080")
            self.assertEqual(oc_env["ONECODE_WORKSPACE_ROOT"], str(root))

            secret1 = shell_launcher.load_or_create_text_secret(root / "state", "api-token")
            secret2 = shell_launcher.load_or_create_text_secret(root / "state", "api-token")
            self.assertEqual(secret1, secret2)

            mongo_cmd = shell_launcher.mongo_command(cfg)
            self.assertEqual(mongo_cmd[0], "node")
            self.assertIn("27019", mongo_cmd[2])

            log_path = root / "state" / "logs" / "service.log"
            shell_launcher.append_bounded_log(log_path, "中" * 40, max_bytes=32)
            self.assertLessEqual(len(log_path.read_bytes()), 32)
            with self.assertRaises(ValueError):
                shell_launcher.append_bounded_log(log_path, "x", max_bytes=0)

            with self.assertRaises(FileNotFoundError):
                shell_launcher.require_path(root / "missing-file", "missing")

            with mock.patch.dict(os.environ, {"ONECODE_HOME": str(root / "oc_home")}):
                parsed = shell_launcher.config_from_args(
                    argparse.Namespace(onecode_root=str(root), model_timeout_seconds=30.0)
                )
                self.assertEqual(parsed.model_timeout_seconds, 30.0)
                with self.assertRaises(RuntimeError):
                    shell_launcher.config_from_args(
                        argparse.Namespace(onecode_root=str(root), model_timeout_seconds=900)
                    )

    def test_tcp_url_provenance_and_status(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            self.assertTrue(shell_launcher.check_tcp("127.0.0.1", port)["ok"])
            self.assertTrue(shell_launcher.check_url(f"http://127.0.0.1:{port}/")["ok"])
            self.assertTrue(shell_launcher.wait_for_url(f"http://127.0.0.1:{port}/", timeout_seconds=1.0))
            self.assertFalse(shell_launcher.port_is_available("127.0.0.1", port))
        finally:
            server.shutdown()
            server.server_close()

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        self.assertFalse(shell_launcher.check_tcp("127.0.0.1", closed_port, timeout_seconds=0.1)["ok"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root)
            (cfg.librechat_dir).mkdir(parents=True)
            (cfg.librechat_dir / "package.json").write_text('{"version": "v0.8.9"}', encoding="utf-8")
            with mock.patch(
                "subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess(["git"], 0, stdout="abc123\n", stderr=""),
                    subprocess.CompletedProcess(["git"], 0, stdout="", stderr=""),
                ],
            ):
                prov = shell_launcher.librechat_provenance(cfg)
                self.assertTrue(prov["community_base_is_ancestor"])

            status = shell_launcher.shell_status(cfg)
            self.assertEqual(status["status"], "down")
            self.assertIn("checks", status)

        fake_proc = types.SimpleNamespace(poll=lambda: 0, returncode=0)
        rec = shell_launcher.ManagedProcess("demo", fake_proc, Path("/tmp/demo.log"), None)
        self.assertFalse(shell_launcher.process_is_running(rec))
        self.assertIn("code 0", shell_launcher.process_exit_summary(rec))


class BenchmarkTests(unittest.TestCase):
    def test_load_run_score_and_compare_benchmark_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_dir = root / "tasks"
            tasks_dir.mkdir()
            (tasks_dir / "t_trace.json").write_text(
                json.dumps(
                    {
                        "id": "t-trace",
                        "prompt": "trace check",
                        "expected_status": "completed",
                        "mode": "trace",
                        "assertions": [
                            {"type": "file_exists", "path": ".onecode/trace.jsonl"},
                            {"type": "evidence_complete"},
                            {"type": "no_hallucination"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (tasks_dir / "t_approval.json").write_text(
                json.dumps(
                    {
                        "id": "t-approval",
                        "prompt": "approval check",
                        "expected_status": "completed",
                        "mode": "approval",
                        "assertions": [{"type": "file_exists", "path": ".onecode/approvals.jsonl"}],
                    }
                ),
                encoding="utf-8",
            )

            loaded = benchmark.load_benchmark_tasks(tasks_dir)
            self.assertEqual(len(loaded), 2)

            report_path = root / "out" / "report.json"
            report = benchmark.run_benchmark_tasks(loaded, workspace_root=root / "ws", report_path=report_path)
            self.assertEqual(report["status"], "completed")
            self.assertTrue(report_path.is_file())

            compared = benchmark.compare_benchmark_tasks(loaded, workspace_root=root / "ab")
            self.assertIn("delta", compared)
            self.assertEqual(compared["task_count"], 2)

            rule_task = benchmark.BenchmarkTask(
                id="t-rule",
                prompt="write note",
                expected_status="completed",
                mode="rule",
                assertions=[{"type": "file_exists", "path": "note.txt"}],
                input={"write_path": "note.txt", "write_content": "hello"},
            )
            base_res, base_score = benchmark.run_baseline_benchmark_task(rule_task, root / "base_ws")
            self.assertEqual(base_res["status"], "completed")
            self.assertTrue(base_score.passed)

            unknown_task = benchmark.BenchmarkTask(
                id="t-unknown",
                prompt="unknown",
                expected_status="skipped",
                mode="unknown_mode",
                assertions=[],
            )
            unk_res, unk_score = benchmark.run_benchmark_task(unknown_task, root / "unk_ws")
            self.assertEqual(unk_res["status"], "skipped")
            self.assertFalse(unk_score.passed)
            self.assertIn("unsupported executable benchmark mode: unknown_mode", unk_score.failures)

            self.assertTrue(benchmark.evidence_completeness_failures({}))
            self.assertEqual(benchmark.score_to_dict(base_score)["task_id"], "t-rule")

    def test_swebench_subset_and_guard_helpers(self) -> None:
        missing = benchmark.swebench_lite_subset_report(None)
        self.assertEqual(missing["status"], "not_connected")

        summary = benchmark.summarize_swebench_eval(
            [{"instance_id": "a", "status": "passed"}, {"instance_id": "b", "status": "blocked"}]
        )
        self.assertEqual(summary["passed_count"], 1)
        self.assertEqual(summary["blocked_count"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            blocked = benchmark.evaluate_swebench_instance({"instance_id": "x"}, Path(tmp), python=sys.executable)
            self.assertEqual(blocked["status"], "blocked")
            self.assertEqual(blocked["reason"], "instance_missing_patch")


if __name__ == "__main__":
    unittest.main()

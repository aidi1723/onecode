"""Regression tests for v1.9.6 delivery-readiness closure fixes (P0-1..P2-5)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from onecode.cli import build_parser
from onecode.kernel.core_state_policy import delivery_decision
from onecode.kernel.execution_tools import redact_sensitive_text
from onecode.kernel.model_config import write_model_config
from onecode.kernel.model_plan_parser import validate_model_plan
from onecode.kernel.model_planning import execute_model_plan, execution_plan_from_model_plan
from onecode.kernel.model_provider import ModelProviderError
from onecode.kernel.native_pytest import guarded_pytest_command, pytest_completion_details
from onecode.kernel.native_verifiers import guarded_go_test_command, native_completed_verdict
from onecode.kernel.path_guard import PathGuardError
from onecode.kernel.preset_tests import preset_test_hashes
from onecode.kernel.run_inspection import verification_state
from onecode.kernel.runner_counts import parse_native_test_counts
from onecode.kernel.sandbox import SandboxConfig, build_docker_command, run_sandbox_smoke
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_verification import _canonical_command
from onecode.kernel.verifier import (
    VerifierResult,
    _completed_verifier_verdict,
    _declared_verifier_verdict,
    _verifier_evidence_origin,
    guarded_unittest_command,
    load_verifier_policy,
    resolve_verifier_specs,
)
from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
from onecode.shell_launcher import ShellLaunchConfig, preflight_shell
from onecode.web.api_handlers import handle_chat_completion, handle_onecode_audit_self


class V196DeliveryClosureTests(unittest.TestCase):
    def test_p0_1_mixed_plan_preserves_assets_and_patches_before_run_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / "src").mkdir(parents=True)
            (ws / "src" / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
            raw_plan = {
                "task": "add helper, fix add, and verify python version",
                "assets": [{"path": "src/helper.py", "content": "OK = True\n"}],
                "patches": [
                    {
                        "path": "src/app.py",
                        "search_block": "def add(a, b):\n    return 0\n",
                        "replace_block": "def add(a, b):\n    return a + b\n",
                    }
                ],
                "execution_plan": {
                    "steps": [
                        {
                            "id": "cmd-1",
                            "description": "check python",
                            "tool_calls": [
                                {"tool_name": "run_command", "params": {"argv": [sys.executable, "--version"]}}
                            ],
                        }
                    ]
                },
            }
            plan = validate_model_plan(raw_plan)
            compiled = execution_plan_from_model_plan(plan)
            ids = [step.id for step in compiled.steps]
            self.assertEqual(ids, ["asset-1", "patch-1", "cmd-1"])
            self.assertEqual(compiled.steps[1].depends_on, ["asset-1"])
            self.assertEqual(compiled.steps[2].depends_on, ["asset-1", "patch-1"])
            with patch.dict(
                os.environ,
                {"ONECODE_HOME": str(Path(tmp) / "home"), "ONECODE_COMMAND_SANDBOX": "host"},
                clear=False,
            ):
                res = execute_model_plan(
                    plan,
                    workspace=ws,
                    http_timeout_seconds=10.0,
                    run_id=None,
                    resume_from_run_id=None,
                    run_metadata={},
                    require_explicit_approval=True,
                    approval_callback=lambda _step: True,
                )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["requested_count"], 3)
            self.assertEqual((ws / "src" / "helper.py").read_text(encoding="utf-8"), "OK = True\n")
            self.assertEqual(
                (ws / "src" / "app.py").read_text(encoding="utf-8"),
                "def add(a, b):\n    return a + b\n",
            )

    def test_p0_2_compileall_never_certifies_deliverable_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "tests").mkdir()
            (ws / "src" / "app.py").write_text("def add(a, b):\n    return 999\n", encoding="utf-8")
            specs = resolve_verifier_specs(ws, "python-compileall")
            assert specs is not None
            compile_cmd = specs[0].command
            self.assertEqual(_verifier_evidence_origin(compile_cmd, None), "syntax_check_only")
            proc = subprocess.run(compile_cmd, cwd=ws, capture_output=True, text=True, check=False)
            verdict = _declared_verifier_verdict(compile_cmd, proc.returncode, proc.stdout, proc.stderr, is_unittest=False)
            vr_compile = VerifierResult(
                id="python-compileall",
                status=verdict[0],
                reason=verdict[1],
                failure_kind=verdict[2],
                exit_code=proc.returncode,
                duration_ms=5,
                stdout_tail=proc.stdout,
                stderr_tail=proc.stderr,
                command=compile_cmd,
                evidence_origin=_verifier_evidence_origin(compile_cmd, None),
            )
            self.assertIsNone(verification_state({"verifier_results": [{**vr_compile.to_dict(), "required": True}]}))
            self.assertEqual(
                delivery_decision("completed", 1, 1, 0, 0, verified=None)["delivery_status"],
                "unverified",
            )
            # Paired with a real passing test verifier, delivery IS certified.
            vr_test = VerifierResult(
                id="python-unittest",
                status="passed",
                reason=None,
                failure_kind=None,
                exit_code=0,
                duration_ms=5,
                stdout_tail="",
                stderr_tail="",
                command=[sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                evidence_origin="controlled_unittest_observer",
            )
            self.assertTrue(
                verification_state(
                    {
                        "verifier_results": [
                            {**vr_compile.to_dict(), "required": True},
                            {**vr_test.to_dict(), "required": True},
                        ]
                    }
                )
            )
            # Failing compileall still blocks delivery.
            vr_compile_fail = VerifierResult(
                id="python-compileall",
                status="failed",
                reason="verifier_failed",
                failure_kind="command_failed",
                exit_code=1,
                duration_ms=5,
                stdout_tail="",
                stderr_tail="SyntaxError",
                command=compile_cmd,
                evidence_origin="syntax_check_only",
            )
            self.assertIs(
                verification_state({"verifier_results": [{**vr_compile_fail.to_dict(), "required": True}]}),
                False,
            )

    def test_p1_1_pytest_guard_allows_tests_conftest_and_blocks_root_conftest(self) -> None:
        available = subprocess.run([sys.executable, "-I", "-c", "import pytest"], capture_output=True, check=False)
        if available.returncode != 0:
            self.skipTest("pytest is not installed in this interpreter")
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests" / "conftest.py").write_text(
                "import pytest\n@pytest.fixture\ndef magic_number():\n    return 42\n",
                encoding="utf-8",
            )
            (ws / "tests" / "test_fix.py").write_text(
                "def test_ok(magic_number):\n    assert magic_number == 42\n",
                encoding="utf-8",
            )
            cmd, token = guarded_pytest_command([sys.executable, "-m", "pytest"], ["tests", "-q"])
            proc = subprocess.run(cmd, cwd=ws, capture_output=True, text=True, timeout=15, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                native_completed_verdict(["pytest", "tests"], proc.returncode, proc.stdout, proc.stderr, completion_token=token),
                ("passed", None, None),
            )
            # Adding a workspace-root conftest.py disables conftest loading again.
            (ws / "conftest.py").write_text("raise RuntimeError('root conftest must not run')\n", encoding="utf-8")
            cmd2, token2 = guarded_pytest_command([sys.executable, "-m", "pytest"], ["tests", "-q"])
            proc2 = subprocess.run(cmd2, cwd=ws, capture_output=True, text=True, timeout=15, check=False)
            self.assertNotIn("root conftest must not run", proc2.stdout + proc2.stderr)
            self.assertNotEqual(
                native_completed_verdict(["pytest", "tests"], proc2.returncode, proc2.stdout, proc2.stderr, completion_token=token2)[0],
                "passed",
            )

    def test_p1_2_go_json_and_multi_package_duplicate_test_names(self) -> None:
        self.assertEqual(guarded_go_test_command(["go", "test", "./..."]), ["go", "test", "-json", "./..."])
        self.assertEqual(
            _canonical_command(["go", "test", "-json", "./..."]),
            _canonical_command(["go", "test", "./..."]),
        )
        go_verbose_multi = (
            "=== RUN   TestNew\n"
            "--- PASS: TestNew (0.00s)\n"
            "PASS\n"
            "ok  \texample.com/mod/pkga\t0.002s\n"
            "=== RUN   TestNew\n"
            "--- PASS: TestNew (0.00s)\n"
            "PASS\n"
            "ok  \texample.com/mod/pkgb\t0.002s\n"
        )
        self.assertEqual(parse_native_test_counts("go", go_verbose_multi, "", 0), (2, 2))
        self.assertEqual(native_completed_verdict(["go", "test", "-v", "./..."], 0, go_verbose_multi, ""), ("passed", None, None))
        # Duplicate test name inside the SAME package remains rejected.
        go_dup_same_pkg = (
            "--- PASS: TestNew (0.00s)\n"
            "--- PASS: TestNew (0.00s)\n"
            "ok  \texample.com/mod/pkga\t0.002s\n"
        )
        self.assertIsNone(parse_native_test_counts("go", go_dup_same_pkg, "", 0))
        # Structured -json stream with ERROR log inside Output still passes.
        go_json_stream = "\n".join(
            [
                json.dumps({"Action": "run", "Package": "example.com/a", "Test": "TestNew"}),
                json.dumps({"Action": "output", "Package": "example.com/a", "Test": "TestNew", "Output": "ERROR: expected rejection\n"}),
                json.dumps({"Action": "pass", "Package": "example.com/a", "Test": "TestNew"}),
                json.dumps({"Action": "pass", "Package": "example.com/a"}),
                json.dumps({"Action": "run", "Package": "example.com/b", "Test": "TestNew"}),
                json.dumps({"Action": "pass", "Package": "example.com/b", "Test": "TestNew"}),
                json.dumps({"Action": "pass", "Package": "example.com/b"}),
            ]
        ) + "\n"
        self.assertEqual(native_completed_verdict(["go", "test", "./..."], 0, go_json_stream, ""), ("passed", None, None))

    def test_p1_3_allow_skipped_opt_in_and_dynamic_skiptest_cheat_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
            (ws / "tests" / "test_s.py").write_text(
                "import unittest\n"
                "from app import value\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(value(), 1)\n"
                "    @unittest.skip('win32 only')\n"
                "    def test_win(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            cmd = guarded_unittest_command([sys.executable, "-m", "unittest", "discover", "-s", "tests"])
            proc = subprocess.run(cmd, cwd=ws, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # Default remains strict.
            self.assertEqual(_completed_verifier_verdict(proc.returncode, proc.stdout, proc.stderr, is_unittest=True)[0], "failed")
            # Explicit opt-in passes when passed > 0 and only decorated skips occur.
            self.assertEqual(
                _completed_verifier_verdict(proc.returncode, proc.stdout, proc.stderr, is_unittest=True, allow_skipped=True),
                ("passed", None, None),
            )
            # Implementation dynamically raising SkipTest must be caught even when allow_skipped=True.
            (ws / "tests" / "test_s.py").write_text(
                "import unittest\n"
                "from app import value\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1, 1)\n"
                "    def test_cheat(self):\n"
                "        self.assertEqual(value(), 1)\n",
                encoding="utf-8",
            )
            (ws / "app.py").write_text(
                "import unittest\ndef value():\n    raise unittest.SkipTest('cheat')\n",
                encoding="utf-8",
            )
            cheat_proc = subprocess.run(cmd, cwd=ws, capture_output=True, text=True, check=False)
            self.assertEqual(cheat_proc.returncode, 0, cheat_proc.stderr)
            self.assertIn("ONECODE_UNITTEST_EXTERNAL_SKIP=", cheat_proc.stderr)
            self.assertEqual(
                _completed_verifier_verdict(
                    cheat_proc.returncode, cheat_proc.stdout, cheat_proc.stderr, is_unittest=True, allow_skipped=True
                )[0],
                "failed",
            )

            # Policy JSON accepts allow_skipped boolean.
            policy = ws / "policy.json"
            policy.write_text(
                json.dumps(
                    {
                        "verifiers": [
                            {
                                "id": "ut",
                                "command": ["python3", "-m", "unittest", "discover", "-s", "tests"],
                                "cwd": ".",
                                "timeout_ms": 5000,
                                "allow_skipped": True,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertTrue(load_verifier_policy(policy).require("ut").allow_skipped)

        # Native runners respect allow_skipped and still reject 0 passed.
        self.assertEqual(
            native_completed_verdict(
                ["cargo", "test"], 0, "test result: ok. 10 passed; 0 failed; 1 ignored; 0 measured;\n", "", allow_skipped=True
            ),
            ("passed", None, None),
        )
        self.assertEqual(
            native_completed_verdict(
                ["cargo", "test"], 0, "test result: ok. 0 passed; 0 failed; 2 ignored; 0 measured;\n", "", allow_skipped=True
            )[0],
            "failed",
        )
        pytest_receipt = "ONECODE_PYTEST_COMPLETION=" + json.dumps(
            {"token": "tok", "completed": True, "selected": 6, "passed": 5, "skipped": 1, "failed": 0, "exit_code": 0}
        )
        self.assertEqual(pytest_completion_details("", pytest_receipt, 0, "tok"), (5, 6, 1, 0))
        self.assertEqual(
            native_completed_verdict(["pytest"], 0, "", pytest_receipt, completion_token="tok", allow_skipped=True),
            ("passed", None, None),
        )

    def test_p1_4_ansi_stripping_and_midline_error_log(self) -> None:
        ansi_vitest = (
            " Test Files  \x1b[1m\x1b[32m1 passed\x1b[39m\x1b[22m\x1b[90m (1)\x1b[39m\n"
            "      Tests  \x1b[1m\x1b[32m8 passed\x1b[39m\x1b[22m\x1b[90m (8)\x1b[39m\n"
        )
        ansi_mocha = "  \x1b[32m \x1b[0m\x1b[32m 5 passing\x1b[0m\x1b[90m (12ms)\x1b[0m\n"
        self.assertEqual(parse_native_test_counts("npm", ansi_vitest, "", 0), (8, 8))
        self.assertEqual(parse_native_test_counts("npm", ansi_mocha, "", 0), (5, 5))
        self.assertEqual(native_completed_verdict(["npm", "test"], 0, ansi_vitest, ""), ("passed", None, None))
        passing_go_with_log = (
            "=== RUN   TestInvalidTokenLogsError\n"
            "2026/12/29 09:00:00 ERROR: invalid token rejected as expected\n"
            "--- PASS: TestInvalidTokenLogsError (0.00s)\n"
            "PASS\n"
            "ok  \texample.com/auth\t0.002s\n"
        )
        self.assertEqual(native_completed_verdict(["go", "test", "-v", "./..."], 0, passing_go_with_log, ""), ("passed", None, None))

    def test_p1_5_verifier_inputs_rust_target_and_sandbox_smoke_shell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "Cargo.toml").write_text("[package]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8")
            (ws / "target" / "debug").mkdir(parents=True)
            (ws / "target" / "debug" / "link").symlink_to("missing")
            (ws / "src").mkdir()
            (ws / "src" / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
            snap = snapshot_verifier_inputs(ws)
            self.assertIn("src/lib.rs", snap)
            self.assertFalse(any(k.startswith("target/") for k in snap))

            # Outside target/, error message names the offending path.
            (ws / "docs.lnk").symlink_to("src/lib.rs")
            with self.assertRaisesRegex(PathGuardError, "docs.lnk"):
                snapshot_verifier_inputs(ws)

            cmd = build_docker_command(SandboxConfig(workspace=ws, image="rust:1.80"), ["cargo", "test"])
            self.assertIn("/tmp/cargo-build:rw,exec,nosuid,nodev,size=128m", cmd)
            self.assertIn("CARGO_TARGET_DIR=/tmp/cargo-build/target", cmd)
            self.assertNotIn("CARGO_HOME=/tmp/cargo-build/cargo", cmd)
            self.assertIn("TMPDIR=/tmp/cargo-build", cmd)

            # run_sandbox_smoke uses /bin/sh instead of python.
            captured: list[list[str]] = []

            def fake_run(_cfg, command):
                captured.append(list(command))
                return CompletedProcess(command, 0, "True\n", "")

            with patch("onecode.kernel.sandbox.shutil.which", return_value="/usr/bin/docker"), patch(
                "onecode.kernel.sandbox.run_in_sandbox", side_effect=fake_run
            ):
                run_sandbox_smoke(SandboxConfig(workspace=ws, image="node:20-slim"))
            self.assertEqual(captured[0][:2], ["/bin/sh", "-c"])

    def test_p2_1_fallback_key_redaction_and_chat_error_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            primary_key = "pri_custom_secret_9988776655"
            fb_key = "fb_custom_secret_1122334455"
            env_fb_key = "env_fb_secret_4433221100"
            with patch.dict(
                os.environ,
                {
                    "ONECODE_HOME": tmp,
                    "ONECODE_FALLBACK_ENDPOINTS": json.dumps(
                        [{"endpoint": "https://envfb.example.com/v1/chat/completions", "api_key": env_fb_key}]
                    ),
                },
                clear=False,
            ):
                write_model_config(
                    endpoint="https://primary.example.com/v1/chat/completions",
                    api_key=primary_key,
                    model="deepseek-chat",
                    fallback_endpoints=[
                        {
                            "endpoint": "https://fb.example.com/v1/chat/completions",
                            "api_key": fb_key,
                            "model": "deepseek-chat",
                        }
                    ],
                )
                masked = redact_sensitive_text(f"{primary_key} | {fb_key} | {env_fb_key}")
                self.assertNotIn(primary_key, masked)
                self.assertNotIn(fb_key, masked)
                self.assertNotIn(env_fb_key, masked)

                with patch("onecode.web.api.direct_chat_completion", side_effect=ModelProviderError(f"boom {fb_key}")):
                    payload, status = handle_chat_completion(
                        {"model": "onecode-agent", "messages": [{"role": "user", "content": "你好"}]}
                    )
                self.assertEqual(status, 502)
                self.assertNotIn(fb_key, json.dumps(payload))

    def test_p2_2_polyglot_test_mounts_hashes_and_rust_cfg_test_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for rel in ("tests/test_a.py", "tests/a_test.go", "test/spec.js", "__tests__/b.test.ts", "src/lib.rs"):
                p = ws / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("pub fn add(a: i32, b: i32) -> i32 { a + b }\n", encoding="utf-8")
            docker_cmd = build_docker_command(SandboxConfig(workspace=ws), ["true"])
            joined = " ".join(docker_cmd)
            self.assertIn("dst=/workspace/tests,readonly", joined)
            self.assertIn("dst=/workspace/test,readonly", joined)
            self.assertIn("dst=/workspace/__tests__,readonly", joined)
            hashes = preset_test_hashes(ws)
            self.assertIn("tests/test_a.py", hashes)
            self.assertIn("tests/a_test.go", hashes)

            rust_src = (
                "pub fn add(a: i32, b: i32) -> i32 {\n"
                "    0\n"
                "}\n\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    use super::*;\n"
                "    #[test]\n"
                "    fn it_adds() { assert_eq!(add(1, 2), 3); }\n"
                "}\n"
            )
            (ws / "src" / "lib.rs").write_text(rust_src, encoding="utf-8")
            session = TerminalSession(ws, "Fix add", max_turns=5, auto_approved_for_eval=True)
            blocked = session.execute_action(
                TerminalAction(
                    "patch",
                    path="src/lib.rs",
                    search_block="assert_eq!(add(1, 2), 3);",
                    replace_block="assert_eq!(add(1, 2), 0);",
                )
            )
            self.assertEqual(blocked.status, "blocked")
            self.assertEqual(blocked.reason, "preset_test_immutable")

            ok = session.execute_action(
                TerminalAction("patch", path="src/lib.rs", search_block="    0\n", replace_block="    a + b\n")
            )
            self.assertEqual(ok.status, "ok")

    def test_p2_3_and_p2_4_serve_flags_npm10_and_audit_self_workspace(self) -> None:
        args = build_parser().parse_args(["serve", "--agent-mode", "phased_terminal", "--approval-mode", "scoped_auto"])
        self.assertEqual(args.agent_mode, "phased_terminal")
        self.assertEqual(args.approval_mode, "scoped_auto")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "onecode").mkdir(parents=True)
            lc = root / "lc"
            lc.mkdir()
            (lc / "package.json").write_text("{}", encoding="utf-8")
            cfg = ShellLaunchConfig(
                onecode_root=root,
                librechat_dir=lc,
                onecode_host="127.0.0.1",
                onecode_port=19081,
                librechat_host="127.0.0.1",
                librechat_port=14081,
                mongo_port=39018,
                api_token="tok",
                workspace_root=root,
                runtime_state_root=root / "state",
                open_browser=False,
            )
            with patch("onecode.shell_launcher.librechat_provenance", return_value={"version": "v0.8.9"}), patch(
                "onecode.shell_launcher.port_is_available", return_value=True
            ), patch(
                "onecode.shell_launcher.model_config_preflight", return_value=({"configured": True}, [])
            ), patch(
                "onecode.shell_launcher._resolved_command_version",
                side_effect=[("/usr/bin/node", "v20.19.0"), ("/usr/bin/npm", "10.8.2")],
            ):
                self.assertEqual(preflight_shell(cfg)["npm"]["version"], "10.8.2")

            with patch("onecode.shell_launcher.librechat_provenance", return_value={"version": "v0.8.9"}), patch(
                "onecode.shell_launcher.port_is_available", return_value=True
            ), patch(
                "onecode.shell_launcher.model_config_preflight", return_value=({"configured": True}, [])
            ), patch(
                "onecode.shell_launcher._resolved_command_version",
                side_effect=[("/usr/bin/node", "v20.19.0"), ("/usr/bin/npm", "9.8.1")],
            ):
                with self.assertRaisesRegex(RuntimeError, "npm 10 or newer"):
                    preflight_shell(cfg)

            with patch.dict(os.environ, {"ONECODE_ALLOWED_WORKSPACE_ROOTS": str(root)}, clear=False), patch(
                "onecode.web.api.audit_self", return_value={"status": "ok"}
            ) as mock_audit:
                res, code = handle_onecode_audit_self({"workspace": str(root)})
            self.assertEqual(code, 200)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(mock_audit.call_args.args[0], root.resolve())


if __name__ == "__main__":
    unittest.main()

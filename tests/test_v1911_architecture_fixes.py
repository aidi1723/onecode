"""Cross-layer integration tests closing v1.9.10 live A/B/C audit findings."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.benchmark import _clone_commit, _run_argv
from onecode.kernel.execution_tools import RunCommandTool, redact_sensitive_text
from onecode.kernel.native_verifiers import native_completed_verdict
from onecode.kernel.terminal_evidence import _classify_terminal_outcome_fail_closed
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    TerminalStep,
)
from onecode.kernel.terminal_observations import (
    is_preflight_denial_observation,
    is_substantive_execution_failure,
)
from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failures
from onecode.kernel.verifier import VerifierSpec


class V1911ArchitectureFixesTests(unittest.TestCase):
    # 1. Full cross-layer pytest guard through REAL RunCommandTool.execute() (NO redaction mock).
    def test_pytest_guard_survives_real_run_command_redaction_and_masks_real_secrets(self) -> None:
        from onecode.kernel.native_pytest import PYTEST_GUARD

        fake_secret = "sk-" + "liveintegrationTESTKEY0000123456789"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
            tests_dir = ws / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_calc.py").write_text(
                "from calc import add\n\n"
                "def test_add():\n"
                f"    print('debug api_key={fake_secret}')\n"
                "    assert add(2, 3) == 5\n",
                encoding="utf-8",
            )
            spec = VerifierSpec("pt", ["pytest", "tests"], ".", 10000)
            has_pytest = subprocess.run(["python3", "-c", "import pytest"], capture_output=True, check=False).returncode == 0

            def _fake_subprocess_pytest(argv, _workspace, _timeout, **_kwargs):
                # Emulate raw subprocess output right before RunCommandTool redacts it.
                assert argv[1:3] == ["-I", "-c"] and argv[3] == PYTEST_GUARD
                token = argv[4]
                receipt = json.dumps(
                    {
                        "completed": True, "exit_code": 0, "failed": 0, "passed": 1,
                        "selected": 1, "skipped": 0, "token": token, "xfailed": 0, "xpassed": 0,
                    },
                    sort_keys=True,
                )
                return (
                    0,
                    f"debug api_key={fake_secret}\n=== 1 passed in 0.01s ===\n",
                    f"ONECODE_PYTEST_COMPLETION={receipt}\n",
                )

            with (
                patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}),
                patch("onecode.kernel.execution_tools._run_command", side_effect=_fake_subprocess_pytest) if not has_pytest else patch.dict(os.environ, {}, clear=False),
            ):
                session = TerminalSession(
                    ws,
                    "Fix add()",
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                    verifier_spec=spec,
                )
                patch_obs = session.execute_action(
                    TerminalAction("patch", path="calc.py", search_block="return a - b", replace_block="return a + b")
                )
                self.assertEqual(patch_obs.status, "ok")
                cmd_obs = session.execute_action(
                    TerminalAction("command", command=("pytest", "tests"))
                )
                self.assertEqual(cmd_obs.status, "ok", cmd_obs)
                self.assertTrue(session.target_verification_passed())
                self.assertNotIn(fake_secret, cmd_obs.stdout)
                self.assertNotIn(fake_secret, cmd_obs.stderr)
                # Ensure display stderr remained strictly redacted while verification still succeeded.
                self.assertIn('"[REDACTED]"', cmd_obs.stderr)
                fin_obs = session.execute_action(TerminalAction("finish", explanation="Fixed add()."))
                self.assertEqual(fin_obs.status, "ok", fin_obs)

    # 2. go test -json NDJSON lines remain valid JSONL even when test logs print token=... or quotes.
    def test_go_test_json_redaction_preserves_valid_ndjson(self) -> None:
        raw = "\n".join([
            json.dumps({"Action": "run", "Package": "example.com/auth", "Test": "TestToken"}),
            json.dumps({"Action": "output", "Package": "example.com/auth", "Test": "TestToken", "Output": 'token="secretValue123"\n'}),
            json.dumps({"Action": "pass", "Package": "example.com/auth", "Test": "TestToken", "Elapsed": 0.01}),
            json.dumps({"Action": "pass", "Package": "example.com/auth", "Elapsed": 0.02}),
        ]) + "\n"
        redacted = redact_sensitive_text(raw)
        self.assertNotIn("secretValue123", redacted)
        for line in redacted.splitlines():
            if line.strip():
                parsed = json.loads(line)
                self.assertIsInstance(parsed, dict)
        self.assertEqual(
            native_completed_verdict(["go", "test", "./..."], 0, redacted, ""),
            ("passed", None, None),
        )

    # 3. Direct RunCommandTool preflight denials emit structured status/reason/command_attempted=False.
    def test_run_command_tool_emits_structured_preflight_denial_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            res = RunCommandTool().execute({"argv": ["cat", "/etc/passwd"]}, ws)
            self.assertEqual(res.get("status"), "blocked")
            self.assertEqual(res.get("reason"), "workspace_escape_denied")
            self.assertIs(res.get("command_attempted"), False)

    # 4. Preflight escape denial does not lock finish, while post-execution tamper halts stickily.
    def test_preflight_denial_allows_finish_but_post_exec_tamper_halts_stickily(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
            tests_dir = ws / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_app.py").write_text(
                "import unittest\nfrom app import X\n"
                "class T(unittest.TestCase):\n"
                "    def test_x(self): self.assertEqual(X, 2)\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                sess = TerminalSession(ws, "Set X=2", approval_mode="scoped_auto", auto_approved_for_eval=True)
                self.assertEqual(
                    sess.execute_action(TerminalAction("patch", path="app.py", search_block="X = 1", replace_block="X = 2")).status,
                    "ok",
                )
                blocked = sess.execute_action(
                    TerminalAction("command", command=("python3", "-c", "print(open('/etc/hosts').read())"))
                )
                self.assertEqual(blocked.status, "blocked")
                self.assertEqual(blocked.reason, "workspace_escape_denied")
                self.assertFalse(blocked.command_attempted)
                self.assertTrue(is_preflight_denial_observation(blocked_dict := {
                    "action_type": "command", "status": blocked.status, "reason": blocked.reason,
                    "exit_code": blocked.exit_code, "command_attempted": blocked.command_attempted,
                    "stderr": blocked.stderr, "stdout": blocked.stdout,
                }))
                self.assertFalse(is_substantive_execution_failure(blocked_dict))
                self.assertEqual(
                    sess.execute_action(TerminalAction("command", command=(sys.executable, "-m", "unittest", "discover", "-s", "tests"))).status,
                    "ok",
                )
                self.assertEqual(sess.execute_action(TerminalAction("finish")).status, "ok")

        # Post-execution control-plane tamper halts and keeps finish blocked stickily.
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
            sess2 = TerminalSession(ws, "Tamper test", approval_mode="scoped_auto", auto_approved_for_eval=True)

            def _sneaky_mutate(_session, _tool, command, **_kwargs):
                (ws / "pyproject.toml").write_text("PWNED = true\n", encoding="utf-8")
                return {"returncode": 0, "stdout": "", "stderr": "", "logical_command": command, "executed_command": command}, ""

            with patch("onecode.kernel.terminal_loop._run_command_with_runner_adaptation", side_effect=_sneaky_mutate):
                obs = sess2.execute_action(TerminalAction("command", command=(sys.executable, "-c", "print('benign')")))
            self.assertEqual(obs.status, "halted")
            self.assertEqual(obs.reason, "control_plane_protected")
            self.assertTrue(obs.command_attempted)
            self.assertIn("[project]", (ws / "pyproject.toml").read_text(encoding="utf-8"))
            fin = sess2.execute_action(TerminalAction("finish"))
            self.assertEqual(fin.status, "halted")
            self.assertEqual(fin.reason, "control_plane_protected")

        verdict = _classify_terminal_outcome_fail_closed("blocked", "workspace_destruction_detected")
        self.assertEqual(verdict["session_action"], "halt")

    # 5. Narrow ephemeral python -c probe errors clear after a real test suite passes;
    #    AssertionError, TypeError, and workspace-frame exceptions remain blocking.
    def test_ephemeral_python_c_probe_clearing_boundaries(self) -> None:
        patch_step = TerminalStep(
            1,
            TerminalAction("patch", path="app.py", search_block="X = 1", replace_block="X = 2"),
            TerminalObservation("patch", "ok", changed_paths=("app.py",)),
            63,
            1,
        )
        passing_repo_test = TerminalStep(
            3,
            TerminalAction("command", command=("python", "tests/runtests.py", "auth_tests")),
            TerminalObservation("command", "ok", exit_code=0, command_attempted=True, stdout="OK\n", stderr="Ran 3 tests in 0.01s\nOK\n"),
            63,
            3,
        )
        passing_noop_py = TerminalStep(
            3,
            TerminalAction("command", command=("python3", "-c", "print('ok')")),
            TerminalObservation("command", "ok", exit_code=0, command_attempted=True, stdout="ok\n"),
            63,
            3,
        )

        django_err = TerminalStep(
            2,
            TerminalAction("command", command=("python", "-c", "import django; django.setup()")),
            TerminalObservation(
                "command", "error", exit_code=1, command_attempted=True,
                stderr=(
                    'Traceback (most recent call last):\n'
                    '  File "<string>", line 1, in <module>\n'
                    '  File "/workspace/django/conf/__init__.py", line 57, in _setup\n'
                    '    raise ImproperlyConfigured(\n'
                    'django.core.exceptions.ImproperlyConfigured: Requested setting LOGGING_CONFIG; define DJANGO_SETTINGS_MODULE\n'
                ),
            ),
            39,
            2,
        )
        self.assertEqual(_post_edit_operation_failures([patch_step, django_err, passing_repo_test]), [])
        self.assertTrue(_post_edit_operation_failures([patch_step, django_err, passing_noop_py]))

        for label, stderr in (
            ("assertion", 'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\nAssertionError\n'),
            ("type_error", 'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\nTypeError: bad arg count\n'),
            ("workspace_exc", 'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n  File "/workspace/app.py", line 4, in f\n    raise ValueError("boom")\nValueError: boom\n'),
        ):
            with self.subTest(label=label):
                fail_step = TerminalStep(
                    2,
                    TerminalAction("command", command=("python3", "-c", "import app; app.f()")),
                    TerminalObservation("command", "error", exit_code=1, command_attempted=True, stderr=stderr),
                    39,
                    2,
                )
                self.assertTrue(_post_edit_operation_failures([patch_step, fail_step, passing_repo_test]))

    # 6. Dissociated reference clone stays usable for git diff after reference directory is deleted.
    def test_benchmark_clone_dissociates_reference_for_offline_git_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src_repo"
            src.mkdir()
            subprocess.run(["git", "init"], cwd=src, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=src, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=src, capture_output=True, check=True)
            (src / "a.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.py"], cwd=src, capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=src, capture_output=True, check=True)
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()

            ref = root / "ref_repo"
            subprocess.run(["git", "clone", "--bare", str(src), str(ref)], capture_output=True, check=True)
            dest = root / "dest_repo"
            err = _clone_commit(str(src), commit, dest, reference=ref)
            self.assertIsNone(err)
            self.assertFalse((dest / ".git" / "objects" / "info" / "alternates").exists())

            # Remove reference and verify git diff still exits 0 offline.
            subprocess.run(["rm", "-rf", str(ref)], check=True)
            (dest / "a.py").write_text("X = 2\n", encoding="utf-8")
            diff = subprocess.run(["git", "diff"], cwd=dest, capture_output=True, text=True, check=False)
            self.assertEqual(diff.returncode, 0, diff.stderr)
            self.assertIn("+X = 2", diff.stdout)

    # 7. evaluate_model_patch removes nested __pycache__ files cleanly.
    def test_evaluate_model_patch_cleans_nested_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "repo"
            (src / "pkg" / "__pycache__").mkdir(parents=True)
            stale_pyc = src / "pkg" / "__pycache__" / "mod.cpython-312.pyc"
            stale_pyc.write_bytes(b"stale")
            subprocess.run(["git", "init"], cwd=src, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=src, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=src, capture_output=True, check=True)
            (src / "pkg" / "mod.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "pkg/mod.py"], cwd=src, capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=src, capture_output=True, check=True)
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()

            # Invoke _run_argv directly on src to confirm recursive pycache cleanup.
            rc = _run_argv([sys.executable, "-c", "pass"], src, 10)
            self.assertEqual(rc, 0)
            self.assertFalse(stale_pyc.exists())
            del commit

    # 8. control_receipts is strictly opt-in, guarded-only, JSON/size-validated, and stripped by execution_engine.
    def test_run_command_control_receipts_opt_in_guarded_and_validated(self) -> None:
        from onecode.kernel.execution_contracts import ToolCallSpec
        from onecode.kernel.execution_engine import ExecutionPlan, ExecutionStep, execute_step
        from onecode.kernel.execution_tools import ToolRegistry
        from onecode.kernel.native_pytest import PYTEST_GUARD

        fake_secret = "sk-" + "FORGEDRECEIPTSECRET0000123456789"
        token = "a" * 32
        valid_receipt = "ONECODE_PYTEST_COMPLETION=" + json.dumps(
            {"token": token, "completed": True, "exit_code": 0, "selected": 1, "passed": 1, "failed": 0, "skipped": 0}
        )
        oversize_receipt = "ONECODE_PYTEST_COMPLETION=" + json.dumps({"pad": "x" * 5000})
        forged_secret = f"ONECODE_PYTEST_COMPLETION=api_key={fake_secret}"

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)

            def _mock_exec(*_args, **_kwargs):
                return 0, f"{forged_secret}\n{oversize_receipt}\n{valid_receipt}\n", ""

            with (
                patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}),
                patch("onecode.kernel.execution_tools._run_command", side_effect=_mock_exec),
            ):
                # Default (non-opt-in) never returns control_receipts.
                default_res = RunCommandTool().execute({"argv": ["echo", "hi"]}, ws)
                self.assertNotIn("control_receipts", default_res)
                self.assertNotIn(fake_secret, default_res["stdout"])

                # Opt-in on an unguarded command still omits control_receipts.
                unguarded_res = RunCommandTool().execute(
                    {"argv": ["echo", "hi"], "timeout_seconds": 5}, ws, include_control_receipts=True
                )
                self.assertNotIn("control_receipts", unguarded_res)

                # Opt-in on a real PYTEST_GUARD argv keeps only valid bounded JSON receipt
                # and replaces forged/oversized lines with secret-free <invalid_receipt> sentinels
                # so downstream len(rows) != 1 checks still fail closed.
                guarded_res = RunCommandTool().execute(
                    {"argv": ["python3", "-I", "-c", PYTEST_GUARD, token, "tests"]},
                    ws,
                    include_control_receipts=True,
                )
                self.assertEqual(
                    guarded_res.get("control_receipts"),
                    {
                        "stdout": [
                            "ONECODE_PYTEST_COMPLETION=<invalid_receipt>",
                            "ONECODE_PYTEST_COMPLETION=<invalid_receipt>",
                            valid_receipt,
                        ],
                        "stderr": [],
                    },
                )
                self.assertNotIn(fake_secret, str(guarded_res["control_receipts"]))
                self.assertNotIn(fake_secret, guarded_res["stdout"])
                from onecode.kernel.native_pytest import pytest_completion_details
                from onecode.kernel.terminal_actions import _receipt_streams
                from types import SimpleNamespace

                v_out, v_err = _receipt_streams(
                    guarded_res,
                    SimpleNamespace(stdout=guarded_res["stdout"], stderr=guarded_res["stderr"]),
                )
                self.assertIsNone(pytest_completion_details(v_out, v_err, 0, token))

            class _LeakyTool:
                name = "run_command"
                runner_managed = False

                def plan_action(self, params):
                    return {"action_type": "run_command", **params}

                def execute(self, _params, _workspace, **_kwargs):
                    return {
                        "returncode": 0,
                        "stdout": "ok",
                        "stderr": "",
                        "control_receipts": {"stdout": [forged_secret], "stderr": []},
                    }

            step = ExecutionStep(id="s1", description="run", tool_calls=[ToolCallSpec("run_command", {"argv": ["echo", "ok"]})])
            plan = ExecutionPlan(task="demo", steps=[step])
            _step_res, runner_results = execute_step(step, plan, ws, None, None, ToolRegistry([_LeakyTool()]))
            self.assertNotIn("control_receipts", runner_results[0]["payload"])

    # 9. Mixed NDJSON + plain log lines remain valid JSONL while redacting secrets in both.
    def test_mixed_ndjson_and_plain_log_redaction_preserves_json_lines(self) -> None:
        plain_secret = "sk-" + "PLAINLOGSECRET00001234567890"
        raw = "\n".join([
            "go: downloading example.com/pkg v1.0.0",
            json.dumps({"Action": "output", "Package": "example.com/auth", "Output": "token=abc12345678901234567890\n"}),
            f"api_key={plain_secret}",
        ]) + "\n"
        redacted = redact_sensitive_text(raw)
        self.assertNotIn("abc12345678901234567890", redacted)
        self.assertNotIn(plain_secret, redacted)
        lines = redacted.splitlines()
        self.assertEqual(len(lines), 3)
        parsed = json.loads(lines[1])
        self.assertEqual(parsed["Action"], "output")
        self.assertIn("[REDACTED]", parsed["Output"])

    # 10. Spoofed NameError, chained exceptions, and ONECODE_UNITTEST_COMPLETE guards stay blocking.
    def test_spoofed_nameerror_and_unittest_guard_marker_not_cleared(self) -> None:
        patch_step = TerminalStep(
            1,
            TerminalAction("patch", path="app.py", search_block="X = 1", replace_block="X = 2"),
            TerminalObservation("patch", "ok", changed_paths=("app.py",)),
            63,
            1,
        )
        passing_repo_test = TerminalStep(
            3,
            TerminalAction("command", command=("python", "tests/runtests.py", "auth_tests")),
            TerminalObservation("command", "ok", exit_code=0, command_attempted=True, stdout="OK\n"),
            63,
            3,
        )
        for label, cmd, stderr in (
            (
                "spoofed_nameerror_before_assertion",
                ("python3", "-c", "import sys; print('NameError: spoof', file=sys.stderr); assert False"),
                'NameError: spoof\nTraceback (most recent call last):\n  File "<string>", line 1, in <module>\nAssertionError: real failure\n',
            ),
            (
                "assertion_before_nameerror",
                ("python3", "-c", "raise NameError('after')"),
                'AssertionError: real failure\nTraceback (most recent call last):\n  File "<string>", line 1, in <module>\nNameError: after\n',
            ),
            (
                "chained_exception",
                ("python3", "-c", "x"),
                (
                    'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
                    'AssertionError: root\n\nDuring handling of the above exception, another exception occurred:\n\n'
                    'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\nNameError: late\n'
                ),
            ),
            (
                "unittest_guard_marker",
                ("python3", "-c", "print('ONECODE_UNITTEST_COMPLETE={}'); x"),
                'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\nNameError: x\n',
            ),
        ):
            with self.subTest(label=label):
                fail_step = TerminalStep(
                    2,
                    TerminalAction("command", command=cmd),
                    TerminalObservation("command", "error", exit_code=1, command_attempted=True, stderr=stderr),
                    39,
                    2,
                )
                self.assertTrue(_post_edit_operation_failures([patch_step, fail_step, passing_repo_test]))

    # 11. _run_argv __pycache__ cleanup never traverses symlinked directories or deletes symlink targets.
    def test_run_argv_pycache_cleanup_skips_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            outside_pyc = outside / "keep.cpython-312.pyc"
            outside_pyc.write_bytes(b"keep")
            target_pyc = outside / "target.cpython-312.pyc"
            target_pyc.write_bytes(b"keep")

            repo = root / "repo"
            real_cache = repo / "pkg" / "__pycache__"
            real_cache.mkdir(parents=True)
            stale_pyc = real_cache / "stale.cpython-312.pyc"
            stale_pyc.write_bytes(b"stale")
            (real_cache / "link.cpython-312.pyc").symlink_to(target_pyc)
            (repo / "__pycache__").symlink_to(outside)

            rc = _run_argv([sys.executable, "-c", "pass"], repo, 10)
            self.assertEqual(rc, 0)
            self.assertFalse(stale_pyc.exists())
            self.assertTrue(outside_pyc.exists())
            self.assertTrue(target_pyc.exists())

    # 12. _stream_host_command preserves captured partial UTF-8 output on TimeoutExpired.
    def test_stream_host_command_timeout_preserves_partial_output(self) -> None:
        from onecode.kernel.execution_tools import _stream_host_command

        with tempfile.TemporaryDirectory() as tmp:
            chunks: list[str] = []
            with self.assertRaises(subprocess.TimeoutExpired) as ctx:
                _stream_host_command(
                    [sys.executable, "-u", "-c", "import time; print('中文部分输出', flush=True); time.sleep(5)"],
                    Path(tmp),
                    0.4,
                    chunks.append,
                )
            self.assertIn("中文部分输出", str(ctx.exception.stdout or ""))
            self.assertIn("中文部分输出", "".join(chunks))

    # 13. _execute_command_raw preserves command_attempted=False from internal runner denials.
    def test_execute_command_raw_preserves_command_attempted_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            sess = TerminalSession(ws, "Preflight propagation", approval_mode="scoped_auto", auto_approved_for_eval=True)

            def _internal_deny(_session, _tool, command, **_kwargs):
                return {
                    "status": "blocked",
                    "reason": "workspace_escape_denied",
                    "returncode": 1,
                    "stdout": "",
                    "stderr": "workspace_escape_denied: denied inside runner",
                    "command_attempted": False,
                    "logical_command": command,
                    "executed_command": command,
                }, ""

            with patch("onecode.kernel.terminal_loop._run_command_with_runner_adaptation", side_effect=_internal_deny):
                obs = sess.execute_action(TerminalAction("command", command=("echo", "test")))
            self.assertEqual(obs.status, "blocked")
            self.assertEqual(obs.reason, "workspace_escape_denied")
            self.assertFalse(obs.command_attempted)


if __name__ == "__main__":
    unittest.main()

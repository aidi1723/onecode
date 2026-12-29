"""Regression tests closing all verified findings from the v1.9.9 comprehensive audit."""
from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from onecode.kernel.checkpoint import append_global_wal_entry
from onecode.kernel.context import create_context
from onecode.kernel.cycle_approvals import _read_record, _sign_record
from onecode.kernel.execution_scope import is_catastrophic_command, is_destructive_command
from onecode.kernel.mcp_server import _audit, _handle_run_task
from onecode.kernel.native_pytest import PYTEST_GUARD, guarded_pytest_command, logical_pytest_command
from onecode.kernel.native_verifiers import _bounded_has_rust_tests, detect_default_workspace_verifier
from onecode.kernel.path_guard import PathGuard
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_evidence import _undo_single_step_writes
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, run_terminal_session
from onecode.kernel.terminal_observations import is_unavailable_pytest_observation
from onecode.kernel.terminal_verification import record_target_verification
from onecode.kernel.verifier import VerifierSpec
from onecode.kernel.wal import read_validated_global_wal_entries
from onecode.kernel.workspace_recovery import adopt_workspace_baseline, recovery_preview
from onecode.web.api_handlers import _verifier_tail, direct_chat_completion, handle_onecode_approval_resolve
from onecode.web.chat_controls import direct_tool_chat_completion
from onecode.web.request_body import read_json_request_body


class _FakeHeaders:
    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self._pairs = list(pairs)

    def get(self, name: str, default: str | None = None) -> str | None:
        target = name.lower()
        for key, value in self._pairs:
            if key.lower() == target:
                return value
        return default

    def get_all(self, name: str) -> list[str]:
        target = name.lower()
        return [value for key, value in self._pairs if key.lower() == target]

    def items(self) -> list[tuple[str, str]]:
        return list(self._pairs)


class _FakeHTTPResponse:
    def __init__(self, body: bytes, content_type: str = "application/json") -> None:
        self._body = body
        self._offset = 0
        self.headers = {"Content-Type": content_type}

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            chunk = self._body[self._offset :]
            self._offset = len(self._body)
            return chunk
        chunk = self._body[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk

    def info(self) -> dict[str, str]:
        return self.headers

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class V1910AuditClosureTests(unittest.TestCase):
    # P1-1: /workspace/<control-plane> and resolved workspace root control files are blocked before execution.
    def test_p1_1_workspace_prefixed_control_plane_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            for cmd in (
                ["sh", "-c", "echo evil >> /workspace/pyproject.toml"],
                ["sh", "-c", "echo evil > /workspace/./Makefile"],
                ["sh", "-c", "sed -i 's/a/b/' /workspace/setup.py"],
                ["rm", "/workspace/pyproject.toml"],
                ["rm", str(ws / "pyproject.toml")],
                ["python3", "-copen('/workspace/pyproject.toml','w').write('x')"],
            ):
                with self.subTest(cmd=cmd):
                    self.assertIsNotNone(PathGuard.detect_command_control_plane_tamper(ws, cmd))

            # Non-control files under /workspace and relative workspace/pyproject.toml remain allowed.
            self.assertFalse(PathGuard.is_control_plane_path("/workspace/src/app.py", workspace_root=ws))
            self.assertFalse(PathGuard.is_control_plane_path("workspace/pyproject.toml", workspace_root=ws))
            self.assertIsNone(PathGuard.detect_command_control_plane_tamper(ws, ["touch", "/workspace/src/app.py"]))

    # P1-2: Pure compileall explicit verifier completes without rollback (still non-certifying).
    def test_p1_2_compileall_session_completes_without_rollback_and_failing_rolls_back(self) -> None:
        from onecode.kernel.verifier import VerifierResult

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "tests").mkdir()
            app = ws / "src" / "app.py"
            app.write_text("X = 1\n", encoding="utf-8")
            spec = VerifierSpec(
                "python-compileall",
                [sys.executable, "-m", "compileall", "src", "tests"],
                ".",
                10000,
            )
            actions = iter([
                json.dumps({"action_type": "write_file", "path": "src/app.py", "content": "X = 2\n"}),
                json.dumps({"action_type": "finish"}),
            ])

            class _Provider:
                def complete(self, _prompt: str) -> str:
                    return next(actions)

            ok_verdict = VerifierResult(
                spec.id, "passed", None, None, 0, 5, "", "",
                cwd=spec.cwd, command=list(spec.command),
            )
            with patch("onecode.kernel.terminal_acceptance.run_verifier", return_value=ok_verdict):
                res = run_terminal_session(
                    "Update X to 2",
                    ws,
                    _Provider(),
                    max_turns=4,
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                    verifier_specs=(spec,),
                    sandbox_config=SandboxConfig(ws),
                    rollback_on_failure=True,
                )
            self.assertEqual(res["status"], "completed", res)
            self.assertFalse(res["verifier_passed"])
            self.assertNotIn("verifier_receipt", res)
            self.assertEqual(res["verifier_results"][0]["status"], "passed")
            self.assertEqual(app.read_text(encoding="utf-8"), "X = 2\n")

            # Syntax failure under compileall still halts and rolls back.
            bad_actions = iter([
                json.dumps({"action_type": "write_file", "path": "src/app.py", "content": "def broken(:\n"}),
                json.dumps({"action_type": "finish"}),
                json.dumps({"action_type": "finish"}),
            ])

            class _BadProvider:
                def complete(self, _prompt: str) -> str:
                    return next(bad_actions)

            fail_verdict = VerifierResult(
                spec.id, "failed", "verifier_failed", "command_failed", 1, 5, "", "SyntaxError",
                cwd=spec.cwd, command=list(spec.command),
            )
            with patch("onecode.kernel.terminal_acceptance.run_verifier", return_value=fail_verdict):
                bad_res = run_terminal_session(
                    "Break syntax",
                    ws,
                    _BadProvider(),
                    max_turns=3,
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                    verifier_specs=(spec,),
                    sandbox_config=SandboxConfig(ws),
                    rollback_on_failure=True,
                )
            self.assertEqual(bad_res["status"], "halted")
            self.assertEqual(app.read_text(encoding="utf-8"), "X = 2\n")

    # P1-3: TerminalSession._execute_command honors VerifierSpec.allow_skipped=True.
    def test_p1_3_allow_skipped_propagated_in_terminal_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tests_dir = ws / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_skip.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n        self.assertTrue(True)\n"
                "    @unittest.skip('env')\n"
                "    def test_skip(self):\n        self.fail('should skip')\n",
                encoding="utf-8",
            )
            cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                sess_allow = TerminalSession(
                    ws,
                    "Run tests",
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                    verifier_spec=VerifierSpec("u", cmd, ".", 10000, allow_skipped=True),
                    sandbox_config=SandboxConfig(ws),
                )
                obs_allow = sess_allow.execute_action(TerminalAction("command", command=tuple(cmd)))
                self.assertEqual(obs_allow.status, "ok", obs_allow)
                self.assertTrue(sess_allow.target_verification_passed())

                sess_strict = TerminalSession(
                    ws,
                    "Run tests",
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                    verifier_spec=VerifierSpec("u", cmd, ".", 10000, allow_skipped=False),
                    sandbox_config=SandboxConfig(ws),
                )
                obs_strict = sess_strict.execute_action(TerminalAction("command", command=tuple(cmd)))
                self.assertEqual(obs_strict.status, "error")
                self.assertEqual(obs_strict.reason, "verifier_empty_or_aborted")
                self.assertFalse(sess_strict.target_verification_passed())

    # P1-4: WAL prev_seg stays chained after post-rotation crash or corrupt line 1 repair.
    def test_p1_4_rotated_wal_prev_seg_preserved_after_crash_and_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            ctx = create_context(ws, run_id="wal-rot-1")
            result = {
                "run_id": "wal-rot-1",
                "status": "completed",
                "reason": None,
                "partial": False,
                "evidence_mode": "wal",
                "intent_type": "noop",
                "requested_count": 0,
                "completed_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "assets": [],
            }
            append_global_wal_entry(ctx, result, fsync=False)
            active = ws / ".onecode" / "global-ledger.jsonl"
            rotated = ws / ".onecode" / "global-ledger.0001.jsonl"
            active.rename(rotated)

            # Case A: crash right after rotation before active segment received any line.
            ctx2 = create_context(ws, run_id="wal-rot-2")
            append_global_wal_entry(ctx2, {**result, "run_id": "wal-rot-2"}, fsync=False)
            entries = read_validated_global_wal_entries(ws)
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[1]["prev_seg"], entries[0]["hash"])

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            ctx = create_context(ws, run_id="wal-rep-1")
            base_res = {
                "run_id": "wal-rep-1",
                "status": "completed",
                "reason": None,
                "partial": False,
                "evidence_mode": "wal",
                "intent_type": "noop",
                "requested_count": 0,
                "completed_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "assets": [],
            }
            append_global_wal_entry(ctx, base_res, fsync=False)
            active = ws / ".onecode" / "global-ledger.jsonl"
            rotated = ws / ".onecode" / "global-ledger.0001.jsonl"
            active.rename(rotated)
            rot_tail = read_validated_global_wal_entries(ws)[-1]["hash"]

            # Case B: corrupt line 1 of active segment after rotation.
            active.write_bytes(b'{"run_id":"partial')
            preview = recovery_preview(ws)
            self.assertTrue(preview["wal_corrupt_tail"])
            self.assertEqual(preview["wal_head"], rot_tail)
            adopt_workspace_baseline(
                ws,
                expected_wal_head=preview["wal_head"],
                expected_input_sha256=preview["input_sha256"],
                reason="Repair corrupt first line after rotation",
            )
            repaired = read_validated_global_wal_entries(ws)
            self.assertEqual(len(repaired), 2)
            self.assertEqual(repaired[1]["prev_seg"], rot_tail)

    # P1-5: TerminalSession single-target pytest requires PYTEST_GUARD + completion token.
    def test_p1_5_pytest_guard_and_logical_unwrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "test_a.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
            spec = VerifierSpec("pt", ["pytest", "tests"], ".", 10000)

            forged = SimpleNamespace(
                status="ok",
                exit_code=0,
                stdout="=== 2 passed in 0.01s ===\n",
                stderr="",
                reason=None,
                executed_command=("pytest", "tests"),
            )
            rec = record_target_verification(
                spec,
                ["pytest", "tests"],
                forged,
                workspace=ws,
                source_before={"app.py": "h"},
                source_after={"app.py": "h"},
                test_hashes={"tests/test_a.py": "t"},
                require_guarded_unittest=True,
            )
            self.assertIsNotNone(rec)
            self.assertFalse(rec.passed)

            wrapped, token = guarded_pytest_command(["pytest", "tests"], ["tests"])
            self.assertEqual(logical_pytest_command(wrapped), ["python3", "-m", "pytest", "tests"])
            self.assertIsNone(logical_pytest_command(["python3", "-I", "-c", PYTEST_GUARD, "bad", "tests"]))
            receipt = json.dumps(
                {
                    "token": token,
                    "completed": True,
                    "selected": 1,
                    "passed": 1,
                    "skipped": 0,
                    "failed": 0,
                    "xfailed": 0,
                    "xpassed": 0,
                    "exit_code": 0,
                },
                sort_keys=True,
            )
            valid = SimpleNamespace(
                status="ok",
                exit_code=0,
                stdout="=== 1 passed in 0.01s ===\n",
                stderr=f"ONECODE_PYTEST_COMPLETION={receipt}\n",
                reason=None,
                executed_command=tuple(wrapped),
            )
            rec_ok = record_target_verification(
                spec,
                ["pytest", "tests"],
                valid,
                workspace=ws,
                source_before={"app.py": "h"},
                source_after={"app.py": "h"},
                test_hashes={"tests/test_a.py": "t"},
                require_guarded_unittest=True,
                pytest_completion_token=token,
            )
            self.assertIsNotNone(rec_ok)
            self.assertTrue(rec_ok.passed)

            # Exit code 2 is classified as unavailable only for the exact guard message.
            self.assertTrue(is_unavailable_pytest_observation({
                "action_type": "command",
                "status": "error",
                "exit_code": 2,
                "reason": None,
                "command": ("pytest", "tests"),
                "stdout": "",
                "stderr": "Trusted installed pytest runner is unavailable.\n",
                "changed_paths": (),
            }))
            self.assertFalse(is_unavailable_pytest_observation({
                "action_type": "command",
                "status": "error",
                "exit_code": 2,
                "reason": None,
                "command": ("pytest", "tests"),
                "stdout": "",
                "stderr": "usage: pytest [options]\n",
                "changed_paths": (),
            }))

            # Only declared verifier_spec pytest commands are wrapped by PYTEST_GUARD; ad-hoc commands stay raw.
            from onecode.kernel.execution_scope import ExecutionScope
            from onecode.kernel.terminal_actions import _run_command_with_runner_adaptation

            seen_argvs: list[tuple[str, ...]] = []

            class _FakeTool:
                def execute(self, params, _ws, **_kwargs):
                    seen_argvs.append(tuple(params["argv"]))
                    return {"returncode": 0, "stdout": "", "stderr": ""}

            sess = SimpleNamespace(
                workspace=ws,
                execution_scope=ExecutionScope.FULL_TERMINAL,
                unavailable_runners=set(),
                rule_telemetry={},
                verifier_spec=spec,
            )
            _run_command_with_runner_adaptation(sess, _FakeTool(), ("pytest", "tests"))
            _run_command_with_runner_adaptation(sess, _FakeTool(), ("pytest", "-k", "foo"))
            self.assertEqual(seen_argvs[0][1:3], ("-I", "-c"))
            self.assertEqual(seen_argvs[0][3], PYTEST_GUARD)
            self.assertEqual(seen_argvs[1], ("pytest", "-k", "foo"))

    # P1-6: Destructive/catastrophic checks catch git --config-env, python3.14, attached -c, and nodejs.
    def test_p1_6_destructive_and_catastrophic_bypasses_closed(self) -> None:
        self.assertTrue(is_destructive_command(["git", "--config-env", "a=b", "reset", "--hard"]))
        self.assertTrue(is_destructive_command(["python3.14", "-c", "import shutil; shutil.rmtree('src')"]))
        self.assertTrue(is_catastrophic_command(["python3.14", "-c", "import shutil; shutil.rmtree('src')"]))
        self.assertTrue(is_destructive_command(["python3", "-cimport os; os.unlink('a.py')"]))
        self.assertTrue(is_destructive_command(["nodejs", "-e", "require('fs').rmSync('src', {recursive: true})"]))
        self.assertFalse(is_destructive_command(["python3", "-E", "tests/test_cleanup.py"]))

    # P2-1: cycle_approvals._read_record handles non-ASCII / non-string signatures without TypeError.
    def test_p2_1_cycle_approvals_non_ascii_and_non_string_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            pending_dir = ws / ".onecode" / "approvals" / "pending"
            pending_dir.mkdir(parents=True)
            base = {"id": "a1", "tool_name": "run_command", "params": {"argv": ["ls"]}}
            valid_sig = _sign_record(ws, base["tool_name"], base["params"], base["id"])
            ok_path = pending_dir / "ok.json"
            ok_path.write_text(json.dumps({**base, "signature": valid_sig}), encoding="utf-8")
            self.assertIsNotNone(_read_record(ok_path))

            for bad_payload in (
                {**base, "signature": "非ASCII签名"},
                {**base, "signature": 12345},
                {**base, "signature": None},
                {**base, "id": 999, "signature": valid_sig},
            ):
                bad_path = pending_dir / "bad.json"
                bad_path.write_text(json.dumps(bad_payload), encoding="utf-8")
                self.assertIsNone(_read_record(bad_path))

    # P2-2: Cargo workspace crate tests are detected.
    def test_p2_2_cargo_workspace_verifier_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "Cargo.toml").write_text("[workspace]\nmembers = [\"crates/a\"]\n", encoding="utf-8")
            crate_src = ws / "crates" / "a" / "src"
            crate_src.mkdir(parents=True)
            (crate_src / "lib.rs").write_text("pub fn f() {}\n#[cfg(test)]\nmod tests {}\n", encoding="utf-8")
            spec = detect_default_workspace_verifier(ws)
            self.assertIsNotNone(spec)
            self.assertEqual(spec.id, "cargo-test")
            self.assertTrue(_bounded_has_rust_tests(ws))

    # P2-3: read_json_request_body rejects TE+CL, TE alone, and duplicate CL.
    def test_p2_3_request_body_smuggling_rejected(self) -> None:
        res_both = read_json_request_body(
            _FakeHeaders([("Transfer-Encoding", "chunked"), ("Content-Length", "2"), ("Content-Type", "application/json")]),
            io.BytesIO(b"{}"),
        )
        self.assertEqual(res_both.status_code, 400)
        res_te = read_json_request_body(
            _FakeHeaders([("Transfer-Encoding", "chunked"), ("Content-Type", "application/json")]),
            io.BytesIO(b"{}"),
        )
        self.assertEqual(res_te.status_code, 411)
        res_dup = read_json_request_body(
            _FakeHeaders([("Content-Length", "2"), ("Content-Length", "2"), ("Content-Type", "application/json")]),
            io.BytesIO(b"{}"),
        )
        self.assertEqual(res_dup.status_code, 400)

    # P2-4: Tool/direct chat handle invalid UTF-8 and RemoteDisconnected cleanly.
    def test_p2_4_web_chat_utf8_and_disconnect_handling(self) -> None:
        class _BadUtf8Opener:
            def open(self, *_args: object, **_kwargs: object) -> _FakeHTTPResponse:
                return _FakeHTTPResponse(b"\xff\xfe")

        with patch("onecode.kernel.http_safety.safe_opener", return_value=_BadUtf8Opener()):
            with self.assertRaisesRegex(Exception, "UTF-8"):
                direct_tool_chat_completion(
                    {"messages": [{"role": "user", "content": "hi"}], "tools": []},
                    model="m",
                    provider_kind="openai-compatible",
                    endpoint="https://example.invalid/v1/chat/completions",
                    api_key="sk-" + "test-placeholder-000000000000",
                )

        class _DisconnectOpener:
            def open(self, *_args: object, **_kwargs: object) -> None:
                raise http.client.RemoteDisconnected("closed")

        with patch("onecode.kernel.http_safety.safe_opener", return_value=_DisconnectOpener()):
            with self.assertRaisesRegex(Exception, "tool chat request failed"):
                direct_tool_chat_completion(
                    {"messages": [{"role": "user", "content": "hi"}], "tools": []},
                    model="m",
                    provider_kind="openai-compatible",
                    endpoint="https://example.invalid/v1/chat/completions",
                    api_key="sk-" + "test-placeholder-000000000000",
                )
            with self.assertRaisesRegex(Exception, "direct chat request failed"):
                direct_chat_completion(
                    "hi",
                    model="m",
                    provider_kind="openai-compatible",
                    endpoint="https://example.invalid/v1/chat/completions",
                    api_key="sk-" + "test-placeholder-000000000000",
                )

    # P2-5: _verifier_tail and MCP error handlers redact API keys.
    def test_p2_5_verifier_tail_and_mcp_errors_redacted(self) -> None:
        fake_key = "sk-" + "abc1234567890SECRETTOKEN9876543210"
        tail = _verifier_tail({"verifier_results": [{"stderr_tail": ("x" * 500) + f" key={fake_key}"}]})
        self.assertNotIn(fake_key, tail)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            with patch(
                "onecode.kernel.model_loop.run_model_task",
                side_effect=ValueError(f"upstream failed with {fake_key}"),
            ):
                resp = _handle_run_task(ws, {"task": "hello"}, is_resume=False)
            self.assertNotIn(fake_key, json.dumps(resp))

            with patch(
                "onecode.kernel.wal.read_validated_global_wal_entries",
                side_effect=ValueError(f"corrupt with {fake_key}"),
            ):
                audit_res = _audit(ws)
            self.assertNotIn(fake_key, json.dumps(audit_res))

    # P2-6: Approval resolve locks workspace, holdout passes sandbox_config, swebench checks reused git checkout.
    def test_p2_6_lock_holdout_and_swebench_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            with (
                patch("onecode.web.api_handlers._bound", return_value=lambda _v: ws),
                patch("onecode.kernel.workspace_lock.workspace_execution_lock", side_effect=TimeoutError("busy")),
            ):
                payload, code = handle_onecode_approval_resolve(
                    "ap-1", {"workspace": str(ws), "decision": "approved"}
                )
            self.assertEqual(code, 409)
            self.assertEqual(payload["error"]["type"], "workspace_locked")

        holdout_src = (Path(__file__).resolve().parents[1] / "benchmarks" / "holdout" / "run_holdout.py").read_text(encoding="utf-8")
        self.assertIn("sandbox_config=SandboxConfig(workspace=ws)", holdout_src)

        import scripts.swebench_adapter as adapter

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            (repo_dir / ".git").mkdir()
            with patch.object(
                adapter.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["git", "reset"], 128, "", "fatal: corrupt"),
            ):
                with self.assertRaisesRegex(RuntimeError, "git reset failed"):
                    adapter.setup_swebench_workspace(
                        {"repo": "owner/name", "base_commit": "abc123"},
                        repo_dir,
                    )

    # P3: _undo_single_step_writes refuses symlink escapes.
    def test_p3_undo_single_step_writes_refuses_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            victim = root / "victim.txt"
            victim.write_text("SAFE", encoding="utf-8")
            (ws / "link.py").symlink_to(victim)
            session = SimpleNamespace(workspace=ws, _last_write_undo={"link.py": b"OVERWRITE"})
            _undo_single_step_writes(session)
            self.assertEqual(victim.read_text(encoding="utf-8"), "SAFE")


if __name__ == "__main__":
    unittest.main()

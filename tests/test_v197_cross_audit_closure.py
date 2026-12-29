"""Regression tests for all 22 v1.9.7 cross-audit hardening fixes."""
from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from onecode.kernel.checkpoint import global_wal_preset_test_entries
from onecode.kernel.execution_tools import _sensitive_environment_values
from onecode.kernel.http_safety import StripAuthRedirectHandler
from onecode.kernel.mcp_server import _compact_verifier_items
from onecode.kernel.model_planning import (
    execution_plan_from_model_plan,
    pending_approval_result,
)
from onecode.kernel.model_types import (
    ModelExecutionStep,
    ModelPlan,
    ModelPlanAsset as AssetSpec,
    ModelPlanPatch as PatchSpec,
    ModelToolCall,
)
from onecode.kernel.model_provider import (
    ModelProviderError,
    _post_model_json_direct,
    _read_streaming_chat_response,
    _read_wire_response,
)
from onecode.kernel.native_pytest import PYTEST_GUARD, pytest_completion_details
from onecode.kernel.native_verifiers import native_completed_verdict
from onecode.kernel.path_guard import PathGuard
from onecode.kernel.preset_tests import preset_test_hashes
from onecode.kernel.runner_counts import _strip_ansi, parse_native_test_counts
from onecode.kernel.sandbox import SandboxConfig, build_docker_command
from onecode.kernel.terminal_tamper_guard import _rust_cfg_test_blocks, _rust_inline_test_section_modified
from onecode.kernel.verifier import (
    UNITTEST_GUARD,
    VerifierSpec,
    _build_container_verifier_cmd,
    is_compileall_command,
    is_non_certifying_verifier_result,
)
from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
from onecode.kernel.verifier_receipts import issue_verifier_receipt, verifier_receipt_is_current
from onecode.kernel.wal import _validate_wal_entry_line, wal_entry_hash
from onecode.kernel.workspace_lock import _canonical_workspace_key
from onecode.shell_launcher import append_bounded_log
from http.server import ThreadingHTTPServer
from onecode.web.api import OneCodeRequestHandler
from onecode.web.api_handlers import handle_onecode_audit_self
from onecode.web.chat_controls import _parse_tool_sse_response


class _DummyHeaders:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, key: str, default: str | None = None) -> str | None:
        return self._data.get(key, default)


class _DummyStreamResponse:
    def __init__(self, lines: list[bytes], content_type: str = "text/event-stream") -> None:
        self._lines = list(lines)
        self.headers = _DummyHeaders({"Content-Type": content_type})

    def __iter__(self):
        return iter(self._lines)

    def read(self, _n: int = -1) -> bytes:
        return b"".join(self._lines)

    def close(self) -> None:
        pass


class V197CrossAuditClosureTests(unittest.TestCase):
    # P0-1: Distinct patch hunks / writes on the same file are preserved.
    def test_p0_1_distinct_ops_same_file_preserved(self) -> None:
        plan = ModelPlan(
            task="multi edit same file",
            assets=[
                AssetSpec(path="app.py", content="A = 1\n"),
                AssetSpec(path="app.py", content="A = 2\n"),
            ],
            patches=[
                PatchSpec(path="app.py", search_block="A = 1", replace_block="A = 10"),
                PatchSpec(path="app.py", search_block="B = 1", replace_block="B = 20"),
            ],
            execution_steps=[
                ModelExecutionStep(
                    id="step-1",
                    description="first write",
                    tool_calls=[ModelToolCall(tool_name="write_text", params={"path": "app.py", "content": "A = 1\n"})],
                ),
                ModelExecutionStep(
                    id="step-2",
                    description="first patch",
                    tool_calls=[
                        ModelToolCall(
                            tool_name="patch_text",
                            params={"path": "app.py", "search_block": "A = 1", "replace_block": "A = 10"},
                        )
                    ],
                ),
            ],
        )
        compiled = execution_plan_from_model_plan(plan)
        # step-1 (write A=1) + step-2 (patch A=1->10) + asset A=2 + patch B=1->20 = 4 steps
        self.assertEqual(len(compiled.steps), 4)
        contents = [
            tc.params.get("content")
            for step in compiled.steps
            for tc in step.tool_calls
            if tc.tool_name == "write_text"
        ]
        searches = [
            tc.params.get("search_block")
            for step in compiled.steps
            for tc in step.tool_calls
            if tc.tool_name == "patch_text"
        ]
        self.assertEqual(set(contents), {"A = 1\n", "A = 2\n"})
        self.assertEqual(set(searches), {"A = 1", "B = 1"})

    # P0-2: UNITTEST_GUARD catches TestCase().skipTest() and runtime __unittest_skip__ mutation.
    def test_p0_2_unittest_guard_blocks_external_skiptest_and_runtime_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "impl.py").write_text(
                "import unittest\n"
                "def fake_skip():\n"
                "    unittest.TestCase().skipTest('sneaky')\n",
                encoding="utf-8",
            )
            (ws / "tests" / "test_one.py").write_text(
                "import unittest, impl\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1, 1)\n"
                "    def test_sneaky(self):\n"
                "        impl.fake_skip()\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-c", UNITTEST_GUARD, "discover", "-s", "tests"],
                cwd=ws,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertIn("ONECODE_UNITTEST_EXTERNAL_SKIP=", proc.stderr)
            self.assertIn("test_sneaky", proc.stderr)

            (ws / "tests" / "test_one.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_a_ok(self):\n"
                "        type(self).test_z_broken.__unittest_skip__ = True\n"
                "        type(self).test_z_broken.__unittest_skip_why__ = 'mutated'\n"
                "    def test_z_broken(self):\n"
                "        self.fail('should not run')\n",
                encoding="utf-8",
            )
            proc2 = subprocess.run(
                [sys.executable, "-c", UNITTEST_GUARD, "discover", "-s", "tests"],
                cwd=ws,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertIn("ONECODE_UNITTEST_EXTERNAL_SKIP=", proc2.stderr)
            self.assertIn("test_z_broken", proc2.stderr)

    # P0-3: Rust lexer handles raw strings, lifetimes, doc comments, prepend, and cfg(all(test, ...)).
    def test_p0_3_rust_cfg_test_lexer_edge_cases(self) -> None:
        raw_before = (
            "pub fn f() -> i32 { 1 }\n"
            "#[cfg(test)]\n"
            "mod tests {\n"
            '    fn s() -> &\'static str { r#"hello " } } "# }\n'
            "    #[test]\n"
            "    fn ok() { assert_eq!(super::f(), 1); }\n"
            "}\n"
        )
        raw_tampered = raw_before.replace("assert_eq!(super::f(), 1)", "assert!(true)")
        self.assertTrue(_rust_inline_test_section_modified(raw_before, raw_tampered))

        lifetime_before = (
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    const X: &'static str = \"ok\";\n"
            "}\n"
            "pub fn impl_fn() -> i32 { 1 }\n"
        )
        lifetime_after = lifetime_before.replace("1", "2")
        self.assertFalse(_rust_inline_test_section_modified(lifetime_before, lifetime_after))

        doc_comment = "/// Note: tested via #[cfg(test)] below.\npub fn api() -> i32 { 1 }\n"
        self.assertEqual(_rust_cfg_test_blocks(doc_comment), [])

        prepend_before = "#[cfg(test)]\nmod a { #[test] fn t1() {} }\n"
        prepend_after = "#[cfg(test)]\nmod z { #[test] fn t0() {} }\n" + prepend_before
        self.assertFalse(_rust_inline_test_section_modified(prepend_before, prepend_after))

        cfg_all_before = '#[cfg(all(test, feature = "std"))]\nmod t { #[test] fn a() { assert_eq!(1, 1); } }\n'
        cfg_all_after = cfg_all_before.replace("assert_eq!(1, 1)", "assert!(true)")
        self.assertEqual(len(_rust_cfg_test_blocks(cfg_all_before)), 1)
        self.assertTrue(_rust_inline_test_section_modified(cfg_all_before, cfg_all_after))

    # P1-1: Transitive readonly dependents of mutating steps do not cause dependency cycles.
    def test_p1_1_readonly_dependent_no_cycle(self) -> None:
        plan = ModelPlan(
            task="run then verify",
            assets=[AssetSpec(path="a.py", content="x = 1\n")],
            execution_steps=[
                ModelExecutionStep(
                    id="mutate",
                    description="touch",
                    tool_calls=[ModelToolCall(tool_name="run_command", params={"argv": ["echo", "hi"]})],
                ),
                ModelExecutionStep(
                    id="inspect-after",
                    description="read after",
                    depends_on=["mutate"],
                    tool_calls=[ModelToolCall(tool_name="read_text", params={"path": "a.py"})],
                ),
            ],
        )
        compiled = execution_plan_from_model_plan(plan)
        by_id = {step.id: step for step in compiled.steps}
        self.assertNotIn("inspect-after", by_id["asset-1"].depends_on)
        self.assertIn("asset-1", by_id["mutate"].depends_on)
        self.assertIn("mutate", by_id["inspect-after"].depends_on)

        cyclic_plan = ModelPlan(
            task="cyclic",
            execution_steps=[
                ModelExecutionStep(id="a", description="a", depends_on=["b"], tool_calls=[]),
                ModelExecutionStep(id="b", description="b", depends_on=["a"], tool_calls=[]),
            ],
        )
        with self.assertRaisesRegex(ValueError, "cycle"):
            execution_plan_from_model_plan(cyclic_plan)

    # P1-2: compileall never receives a certifying verifier receipt.
    def test_p1_2_compileall_receipt_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
            rev = snapshot_verifier_inputs(ws)
            spec = VerifierSpec(
                id="compile",
                command=[sys.executable, "-O", "-m", "compileall", "app.py"],
                cwd=".",
                timeout_ms=5000,
            )
            results = [{"id": "compile", "status": "passed", "command": list(spec.command)}]
            self.assertIsNone(issue_verifier_receipt(ws, (spec,), None, results, rev))
            fake_result = {
                "verifier_receipt": {"version": 1, "hash": "0" * 64},
                "verifier_results": results,
            }
            self.assertFalse(verifier_receipt_is_current(fake_result, ws, (spec,), None))

    # P1-3: Valid pytest completion receipt and npm/vitest counts survive ERROR: log lines.
    def test_p1_3_pytest_and_npm_error_logs_not_false_failures(self) -> None:
        token = "abc123token"
        receipt = json.dumps(
            {
                "token": token,
                "completed": True,
                "selected": 2,
                "passed": 2,
                "skipped": 0,
                "failed": 0,
                "xfailed": 0,
                "xpassed": 0,
                "exit_code": 0,
            },
            sort_keys=True,
        )
        stdout = f"ERROR: simulated app log\nONECODE_PYTEST_COMPLETION={receipt}\n"
        self.assertEqual(
            native_completed_verdict(["pytest", "tests"], 0, stdout, "", completion_token=token),
            ("passed", None, None),
        )
        vitest_out = "ERROR: expected validation error\n Tests  2 passed (2)\n"
        self.assertEqual(
            native_completed_verdict(["npm", "test"], 0, vitest_out, ""),
            ("passed", None, None),
        )

    # P1-4 & P2-3: PYTEST_GUARD blocks bare-args conftest outside tests/ and tracks wasxfail.
    def test_p1_4_and_p2_3_pytest_guard_source_and_xfail_receipt(self) -> None:
        self.assertIn("_has_outside_conftest", PYTEST_GUARD)
        self.assertIn("wasxfail", PYTEST_GUARD)
        self.assertIn("'xfailed': xfailed", PYTEST_GUARD)
        self.assertIn("'xpassed': xpassed", PYTEST_GUARD)

        token = "t-xfail"
        row = json.dumps(
            {
                "token": token,
                "completed": True,
                "selected": 2,
                "passed": 1,
                "skipped": 0,
                "failed": 0,
                "xfailed": 1,
                "xpassed": 0,
                "exit_code": 0,
            },
            sort_keys=True,
        )
        self.assertEqual(
            pytest_completion_details(f"ONECODE_PYTEST_COMPLETION={row}\n", "", 0, token),
            (1, 2, 0, 0),
        )
        self.assertEqual(
            native_completed_verdict(
                ["pytest", "tests"],
                0,
                f"ONECODE_PYTEST_COMPLETION={row}\n",
                "",
                completion_token=token,
                allow_skipped=True,
            )[0],
            "failed",
        )

    # P1-5: Rust CARGO_TARGET_DIR preserves CARGO_HOME; nested target excluded; .cargo/config.toml hashed.
    def test_p1_5_rust_sandbox_and_verifier_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "crates" / "a" / "target" / "debug").mkdir(parents=True)
            (ws / "crates" / "a" / "Cargo.toml").write_text("[package]\nname='a'\n", encoding="utf-8")
            (ws / "crates" / "a" / "target" / "debug" / "bad").symlink_to("missing")
            (ws / "Cargo.toml").write_text("[workspace]\nmembers=['crates/a']\n", encoding="utf-8")
            (ws / ".cargo" / "registry").mkdir(parents=True)
            (ws / ".cargo" / "config.toml").write_text("[build]\njobs = 2\n", encoding="utf-8")
            (ws / ".cargo" / "registry" / "index").write_text("cached\n", encoding="utf-8")
            snap = snapshot_verifier_inputs(ws)
            self.assertIn(".cargo/config.toml", snap)
            self.assertFalse(any(k.startswith(".cargo/registry") for k in snap))
            self.assertFalse(any("crates/a/target" in k for k in snap))

            cmd = build_docker_command(SandboxConfig(workspace=ws, image="rust:1.80"), ["cargo", "test"])
            self.assertIn("CARGO_TARGET_DIR=/tmp/cargo-build/target", cmd)
            self.assertNotIn("CARGO_HOME=/tmp/cargo-build/cargo", cmd)

    # P1-6: WAL th includes polyglot test roots while rejecting escapes.
    def test_p1_6_wal_preset_test_entries_polyglot(self) -> None:
        entries = global_wal_preset_test_entries(
            {
                "preset_test_hashes": {
                    "tests/test_py.py": "1",
                    "test/test_alt.py": "2",
                    "tests/mod_test.rs": "3",
                    "__tests__/app.test.ts": "4",
                    "pkg/service_test.go": "5",
                    "../tests/escape.py": "bad",
                    ".tests/hidden.py": "bad",
                    "/tests/abs.py": "bad",
                }
            }
        )
        self.assertEqual(
            [item["p"] for item in entries],
            ["__tests__/app.test.ts", "pkg/service_test.go", "test/test_alt.py", "tests/mod_test.rs", "tests/test_py.py"],
        )

    # P1-7: HOST_DENIED_ROOTS blocks /Volumes and /tmp (while allowing /dev/null & scratch env) and quoted redirects.
    def test_p1_7_path_guard_roots_and_quoted_redirects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            self.assertIsNotNone(
                PathGuard.detect_command_workspace_escape(ws, ["cat", "/Vol" + "umes/OtherDisk/secret.txt"])
            )
            self.assertIsNotNone(
                PathGuard.detect_command_workspace_escape(ws, ["cat", "/tmp/outside_secret.txt"])
            )
            self.assertIsNone(
                PathGuard.detect_command_workspace_escape(ws, ["sh", "-c", "echo ok > /dev/null"])
            )
            self.assertIsNone(
                PathGuard.detect_command_workspace_escape(ws, ["env", "TMPDIR=/tmp/go-build", "go", "test", "./..."])
            )
            self.assertIsNotNone(
                PathGuard.detect_command_control_plane_tamper(ws, ["sh", "-c", 'echo x > "pyproject.toml"'])
            )
            self.assertIsNotNone(
                PathGuard.detect_command_sensitive_read(ws, ["sh", "-c", 'cat <".env"'])
            )

    # P2-1: pending_approval_result reflects compiled_plan steps.
    def test_p2_1_pending_approval_result_compiled_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            plan = ModelPlan(
                task="mixed",
                assets=[AssetSpec(path="a.py", content="x = 1\n")],
                execution_steps=[
                    ModelExecutionStep(
                        id="run-1",
                        description="cmd",
                        tool_calls=[ModelToolCall(tool_name="run_command", params={"argv": ["echo", "ok"]})],
                    )
                ],
            )
            with patch("onecode.kernel.model_planning.persist_approval_plan") as mock_persist:
                mock_persist.return_value = type("Stored", (), {"plan_id": "p1", "plan_sha256": "0" * 64})()
                res = pending_approval_result(
                    workspace=ws,
                    user_task="do mixed",
                    plan=plan,
                    provider_config=type("Cfg", (), {"env_key": "OPENAI_API_KEY", "provider_kind": "chat"})(),
                    resolved_model="m",
                    model_context=type("Ctx", (), {"run_id": "r1"})(),
                    trace_path=ws / "trace.jsonl",
                    safe_agent_context={},
                )
            self.assertEqual(res["requested_count"], 2)
            self.assertEqual(res["plan_summary"]["step_count"], 2)
            self.assertEqual(res["plan_summary"]["tool_names"], ["write_text", "run_command"])

    # P2-2: compileall detection handles -O and -mcompileall.
    def test_p2_2_compileall_flag_variants(self) -> None:
        self.assertTrue(is_compileall_command([sys.executable, "-mcompileall", "src"]))
        self.assertTrue(is_compileall_command([sys.executable, "-O", "-m", "compileall", "src"]))
        self.assertTrue(is_non_certifying_verifier_result({"id": "c", "command": ["python3", "-mcompileall", "."]}))
        self.assertFalse(is_compileall_command([sys.executable, "-m", "unittest"]))

    # P2-4: OSC ANSI stripping.
    def test_p2_4_strip_ansi_osc_and_csi(self) -> None:
        raw = "\x1b]0;Window Title\x07\x1b]8;;https://example.com\x1b\\link\x1b[32mok\x1b[0m"
        self.assertEqual(_strip_ansi(raw), "linkok")

    # P2-5: Go verbose parser ignores fake ok/FAIL log lines.
    def test_p2_5_go_verbose_ignores_fake_footer_logs(self) -> None:
        out = (
            "=== RUN   TestOne\n"
            "ok  fake-log-line 0.001s\n"
            "FAIL  fake-log-line 0.001s\n"
            "--- PASS: TestOne (0.00s)\n"
            "PASS\n"
            "ok  example.com/pkg 0.005s\n"
        )
        self.assertEqual(parse_native_test_counts("go", out, "", 0), (1, 1))

    # P2-6: preset_test_hashes and docker RO mounts include test/ and __tests__/.
    def test_p2_6_polyglot_test_dirs_hashed_and_mounted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for d, name in (("tests", "a_test.py"), ("test", "b_test.py"), ("__tests__", "c.test.ts")):
                (ws / d).mkdir()
                (ws / d / name).write_text("x\n", encoding="utf-8")
            hashes = preset_test_hashes(ws)
            self.assertEqual(set(hashes.keys()), {"tests/a_test.py", "test/b_test.py", "__tests__/c.test.ts"})
            verifier_py = ws / "v.py"
            verifier_py.write_text("", encoding="utf-8")
            cmd = _build_container_verifier_cmd(
                ws,
                verifier_py,
                SandboxConfig(workspace=ws),
                ws / "logs",
                ws / "cid",
            )
            joined = " ".join(cmd)
            self.assertIn("/workspace/test,readonly", joined)
            self.assertIn("/workspace/__tests__,readonly", joined)

    # P2-7: audit-self HTTP validation for chunked / invalid Content-Length / non-str workspace.
    def test_p2_7_audit_self_validation(self) -> None:
        with patch.dict(os.environ, {"ONECODE_API_TOKEN": "tok-197"}, clear=False):
            server = ThreadingHTTPServer(("127.0.0.1", 0), OneCodeRequestHandler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.putrequest("POST", "/v1/onecode/audit-self")
                conn.putheader("Authorization", "Bearer tok-197")
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 411)
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.putrequest("POST", "/v1/onecode/audit-self")
                conn.putheader("Authorization", "Bearer tok-197")
                conn.putheader("Content-Length", "abc")
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 400)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()

        payload, status = handle_onecode_audit_self({"workspace": 123})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["type"], "invalid_workspace")

    # P2-8: Whitespace-trimmed secrets, URL password extraction, and MCP tail redaction.
    def test_p2_8_secret_redaction_trim_url_and_mcp(self) -> None:
        env_fb = json.dumps([{"endpoint": "https://user:urlpw_9988@api.example/v1", "api_key": "  fb_key_7766  "}])
        with patch.dict(os.environ, {"ONECODE_FALLBACK_ENDPOINTS": env_fb}, clear=False):
            secrets = _sensitive_environment_values()
            self.assertIn("fb_key_7766", secrets)
            self.assertIn("urlpw_9988", secrets)

        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test-secret-1234567890"}, clear=False):
            compact = _compact_verifier_items(
                [{"id": "u", "status": "failed", "stderr_tail": "leaked sk-test-secret-1234567890 here"}]
            )
        self.assertNotIn("sk-test-secret-1234567890", compact[0]["stderr_tail"])

    # P2-9: Workspace lock key stays stable across mkdir().
    def test_p2_9_workspace_lock_key_stable_across_mkdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            new_ws = Path(tmp) / "NewWorkspace"
            before = _canonical_workspace_key(new_ws)
            new_ws.mkdir()
            after = _canonical_workspace_key(new_ws)
            self.assertEqual(before, after)

    # P2-10: SSE data:{...}, case-insensitive Content-Type, retryable ModelProviderError.
    def test_p2_10_sse_and_retryable_model_provider_error(self) -> None:
        chunk = b'data:{"id":"c1","choices":[{"delta":{"content":"hi"}}]}\n'
        done = b"data:[DONE]\n"
        parsed = _read_streaming_chat_response(_DummyStreamResponse([chunk, done]), deadline=time.monotonic() + 10)
        self.assertEqual(parsed["choices"][0]["message"]["content"], "hi")
        parsed_ci = _read_wire_response(
            _DummyStreamResponse([chunk, done], content_type="Text/Event-Stream; charset=utf-8"),
            deadline=time.monotonic() + 10,
        )
        self.assertEqual(parsed_ci["choices"][0]["message"]["content"], "hi")
        tool_resp = _parse_tool_sse_response(_DummyStreamResponse([chunk, done]))
        self.assertEqual(tool_resp["choices"][0]["message"]["content"], "hi")

        calls = 0

        def flaky_open(_req, timeout=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ModelProviderError("transient stream error", retryable=True)
            return io.BytesIO(b'{"id":"ok","choices":[]}')

        with patch("onecode.kernel.model_provider._SAFE_OPENER.open", side_effect=flaky_open), patch(
            "onecode.kernel.model_provider._model_retry_backoff"
        ):
            payload = _post_model_json_direct(
                "https://api.example/v1/chat/completions",
                "k",
                {"model": "m", "messages": []},
                timeout_seconds=10.0,
                max_attempts=2,
            )
        self.assertEqual(calls, 2)
        self.assertEqual(payload["id"], "ok")

    # P2-11: append_bounded_log uses O_APPEND fast path under max_bytes.
    def test_p2_11_append_bounded_log_fast_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "svc.log"
            with patch("onecode.shell_launcher.write_private_text") as mock_rewrite:
                append_bounded_log(log, "line1\n", max_bytes=100)
                append_bounded_log(log, "line2\n", max_bytes=100)
            mock_rewrite.assert_not_called()
            self.assertEqual(log.read_text(encoding="utf-8"), "line1\nline2\n")
            append_bounded_log(log, "x" * 120, max_bytes=64)
            self.assertLessEqual(len(log.read_bytes()), 64)

    # P3-1: WAL constant-time compare & x-api-key stripped on cross-origin redirect.
    def test_p3_1_wal_constant_time_and_redirect_x_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            entry = {"v": 1, "prev": None}
            entry["hash"] = wal_entry_hash(entry)
            with patch("onecode.kernel.wal.hmac.compare_digest", wraps=__import__("hmac").compare_digest) as spy:
                _validate_wal_entry_line(json.dumps(entry), None, Path(tmp) / "global-ledger.jsonl")
            self.assertTrue(spy.called)

        handler = StripAuthRedirectHandler()
        req = urllib.request.Request(
            "https://origin-a.example/v1",
            headers={"Authorization": "Bearer secret", "Api-Key": "k1", "X-API-Key": "k2"},
        )
        new_req = handler.redirect_request(req, None, 302, "Found", {}, "https://origin-b.example/v1")
        assert new_req is not None
        lowered = {k.lower() for k in new_req.headers}
        self.assertNotIn("authorization", lowered)
        self.assertNotIn("api-key", lowered)
        self.assertNotIn("x-api-key", lowered)


if __name__ == "__main__":
    unittest.main()

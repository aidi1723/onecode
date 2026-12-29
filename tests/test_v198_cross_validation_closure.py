"""Regression tests for all 14 v1.9.8 post-release cross-validation fixes."""
from __future__ import annotations

import errno
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from onecode.kernel.execution_tools import _sensitive_environment_values
from onecode.kernel.http_safety import StripAuthRedirectHandler
from onecode.kernel.mcp_server import _compact_verifier_items, _verify
from onecode.kernel.native_pytest import PYTEST_GUARD
from onecode.kernel.native_verifiers import native_completed_verdict
from onecode.kernel.path_guard import PathGuard
from onecode.kernel.preset_tests import preset_test_hashes
from onecode.kernel.rust_test_lexer import rust_cfg_test_blocks
from onecode.kernel.verifier import UNITTEST_GUARD, VerifierResult, VerifierSpec
from onecode.kernel.verifier_classification import is_compileall_command
from onecode.kernel.wal import _validate_wal_entry_line, inspect_global_wal_tail_corruption
from onecode.kernel.workspace_lock import _canonical_workspace_key
from onecode.shell_launcher import append_bounded_log
from onecode.web.api import OneCodeRequestHandler


class V198CrossValidationClosureTests(unittest.TestCase):
    # NEW-P1-1: Non-ASCII hash values raise ValueError (not TypeError) and do not break WAL tail recovery.
    def test_new_p1_1_wal_non_ascii_hash_no_typeerror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            wal_dir = ws / ".onecode"
            wal_dir.mkdir()
            bad_line = json.dumps({"v": 1, "prev": None, "hash": "非ASCII哈希"})
            with self.assertRaisesRegex(ValueError, "global_wal_chain_hash_mismatch"):
                _validate_wal_entry_line(bad_line, None, wal_dir / "global-ledger.jsonl")
            (wal_dir / "global-ledger.jsonl").write_text(bad_line + "\n", encoding="utf-8")
            # Must report tail corruption cleanly instead of raising TypeError.
            info = inspect_global_wal_tail_corruption(ws)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["valid_entry_count"], 0)
            self.assertGreater(info["corrupt_tail_bytes"], 0)

    # NEW-P1-2: UNITTEST_GUARD catches external skipTest in test/-only repos (no tests/ dir).
    def test_new_p1_2_unittest_guard_test_dir_without_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "test").mkdir()
            (ws / "impl.py").write_text(
                "import unittest\ndef f(): unittest.TestCase().skipTest('bypass')\n",
                encoding="utf-8",
            )
            (ws / "test" / "test_a.py").write_text(
                "import unittest, impl\nclass T(unittest.TestCase):\n    def test_x(self): impl.f()\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-c", UNITTEST_GUARD, "discover", "-s", "test"],
                cwd=ws,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertIn("ONECODE_UNITTEST_EXTERNAL_SKIP=", proc.stderr)
            self.assertIn("test_x", proc.stderr)

    # NEW-P1-3: Rust lexer handles #![cfg(test)], comments inside attrs, and any(test, ...), while ignoring not(test).
    def test_new_p1_3_rust_lexer_inner_comment_and_any_cfg(self) -> None:
        self.assertEqual(len(rust_cfg_test_blocks("#![cfg(test)]\nmod t { #[test] fn a() {} }\n")), 1)
        self.assertEqual(len(rust_cfg_test_blocks("#[/*c*/ cfg(test)]\nmod t { #[test] fn a() {} }\n")), 1)
        self.assertEqual(len(rust_cfg_test_blocks('#[cfg(any(test, feature = "x"))]\nmod t { #[test] fn a() {} }\n')), 1)
        self.assertEqual(len(rust_cfg_test_blocks('#[cfg(all(not(feature = "x"), test))]\nmod t { #[test] fn a() {} }\n')), 1)
        self.assertEqual(len(rust_cfg_test_blocks('#[cfg(all(not(test), feature = "x"))]\nmod t { fn a() {} }\n')), 0)

    # NEW-P1-4: MCP verifier helpers redact before slicing so secrets crossing tail boundary never leak.
    def test_new_p1_4_mcp_redacts_before_slicing(self) -> None:
        secret = "sk-" + "SUPERSECRET9876543210ABCDE"
        tail_400 = secret + ("x" * 381)
        tail_1000 = secret + ("y" * 981)
        with patch.dict(os.environ, {"OPENAI_API_KEY": secret}, clear=False):
            compact = _compact_verifier_items([{"id": "u", "status": "failed", "stderr_tail": tail_400}])
            self.assertNotIn("CRET9876543210", compact[0]["stderr_tail"])
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                spec = VerifierSpec(id="u", command=["python3", "-m", "unittest"], cwd=".", timeout_ms=5000)
                fake_res = VerifierResult(
                    id="u",
                    status="failed",
                    reason="verifier_failed",
                    failure_kind="command_failed",
                    exit_code=1,
                    duration_ms=10,
                    stdout_tail=tail_1000,
                    stderr_tail=tail_1000,
                    stdout_sha256="0" * 64,
                    stderr_sha256="0" * 64,
                    cwd=".",
                    command=["python3", "-m", "unittest"],
                )
                with (
                    patch("onecode.kernel.verifier.resolve_verifier_specs", return_value=[spec]),
                    patch("onecode.kernel.verifier.run_verifier", return_value=fake_res),
                ):
                    out = _verify(ws, verifier="u")
                self.assertNotIn("CRET9876543210", out["stdout_tail"])
                self.assertNotIn("CRET9876543210", out["stderr_tail"])

    # NEW-P1-5: Attached -X/-W flags containing 'm' still classify compileall properly.
    def test_new_p1_5_compileall_attached_x_and_w_flags(self) -> None:
        allowed = lambda _exe: True
        self.assertTrue(is_compileall_command(["python3", "-Ximporttime", "-m", "compileall", "src"], allowed))
        self.assertTrue(is_compileall_command(["python3", "-Wignore::UserWarning:mymod", "-m", "compileall", "src"], allowed))
        self.assertTrue(is_compileall_command(["python3", "-BOmcompileall", "src"], allowed))
        self.assertFalse(is_compileall_command(["python3", "-Ximporttime", "-m", "unittest"], allowed))

    # NEW-P2-1: Scratch env exemption enforces variable name boundary.
    def test_new_p2_1_scratch_env_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self.assertIsNotNone(
                PathGuard.detect_command_workspace_escape(ws, ["env", "MY_TMPDIR=/tmp/go-build/x", "go", "test"])
            )
            self.assertIsNone(
                PathGuard.detect_command_workspace_escape(ws, ["env", "TMPDIR=/tmp/go-build/x", "go", "test"])
            )

    # NEW-P2-2: append_bounded_log refuses symlinks via O_NOFOLLOW.
    def test_new_p2_2_append_bounded_log_blocks_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp) / "victim.txt"
            victim.write_text("orig\n", encoding="utf-8")
            victim.chmod(0o644)
            link = Path(tmp) / "svc.log"
            link.symlink_to(victim)
            with self.assertRaises(OSError) as ctx:
                append_bounded_log(link, "appended\n", max_bytes=100)
            self.assertEqual(ctx.exception.errno, errno.ELOOP)
            self.assertEqual(victim.read_text(encoding="utf-8"), "orig\n")

    # NEW-P2-3: macOS APFS lock key stays identical for lower/upper case before and after mkdir.
    def test_new_p2_3_workspace_lock_darwin_casefold(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("macOS case-insensitive APFS check")
        with tempfile.TemporaryDirectory() as tmp:
            before = _canonical_workspace_key(Path(tmp) / "casedir")
            (Path(tmp) / "CaseDir").mkdir()
            after = _canonical_workspace_key(Path(tmp) / "casedir")
            self.assertEqual(before, after)

    # NEW-P2-4: Passing Vitest counts survive 'request aborted' log line while node remains strict.
    def test_new_p2_4_vitest_aborted_log_vs_node_strict(self) -> None:
        self.assertEqual(
            native_completed_verdict(["npm", "test"], 0, "request aborted\n Tests  2 passed (2)\n", ""),
            ("passed", None, None),
        )
        self.assertEqual(
            native_completed_verdict(["node", "--test"], 0, "ℹ tests 1\nℹ pass 1\nℹ fail 0\naborted\n", "")[0],
            "failed",
        )

    # NEW-P2-5: audit-self rejects conflicting Transfer-Encoding: chunked + Content-Length.
    def test_new_p2_5_audit_self_rejects_te_and_cl_conflict(self) -> None:
        with patch.dict(os.environ, {"ONECODE_API_TOKEN": "tok-198"}, clear=False):
            srv = ThreadingHTTPServer(("127.0.0.1", 0), OneCodeRequestHandler)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                conn.putrequest("POST", "/v1/onecode/audit-self", skip_accept_encoding=True)
                conn.putheader("Authorization", "Bearer tok-198")
                conn.putheader("Transfer-Encoding", "gzip, chunked")
                conn.putheader("Content-Length", "2")
                conn.endheaders(b"{}")
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 400)
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()

    # NEW-P2-6: PYTEST_GUARD rejects symlink dirs and --rootdir / -c overrides when checking tests-only scoping.
    def test_new_p2_6_pytest_guard_symlink_and_rootdir_checks(self) -> None:
        self.assertIn("os.path.islink(os.path.join(dirpath, d))", PYTEST_GUARD)
        self.assertIn("os.path.islink(os.path.join(dirpath, f))", PYTEST_GUARD)
        self.assertIn("'--rootdir'", PYTEST_GUARD)
        self.assertIn("'-c='", PYTEST_GUARD)

    # NEW-P2-7: URL-encoded endpoint password is added both encoded and decoded.
    def test_new_p2_7_url_password_unquoted(self) -> None:
        env_fb = json.dumps([{"endpoint": "https://user:pw%3A1234@api.example/v1"}])
        with patch.dict(os.environ, {"ONECODE_FALLBACK_ENDPOINTS": env_fb}, clear=False):
            secrets = _sensitive_environment_values()
            self.assertIn("pw%3A1234", secrets)
            self.assertIn("pw:1234", secrets)

    # NEW-P2-8: Go package *_test.go files are included in preset_test_hashes when go.mod exists.
    def test_new_p2_8_preset_test_hashes_scans_go_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "go.mod").write_text("module ex\n", encoding="utf-8")
            (ws / "pkg").mkdir()
            (ws / "pkg" / "a_test.go").write_text("package pkg\n", encoding="utf-8")
            hashes = preset_test_hashes(ws)
            self.assertIn("pkg/a_test.go", hashes)

    # NEW-P3-1: Cross-origin redirect strips proxy-authorization, x-auth-token, and cookie.
    def test_new_p3_1_redirect_strips_extra_auth_headers(self) -> None:
        handler = StripAuthRedirectHandler()
        req = urllib.request.Request(
            "https://origin-a.example/v1",
            headers={
                "Authorization": "Bearer secret",
                "Proxy-Authorization": "Basic abc",
                "X-Auth-Token": "tok",
                "Cookie": "sid=xyz",
                "X-API-Key": "k1",
            },
        )
        new_req = handler.redirect_request(req, None, 302, "Found", {}, "https://origin-b.example/v1")
        assert new_req is not None
        lowered = {k.lower() for k in new_req.headers}
        for header in ("authorization", "proxy-authorization", "x-auth-token", "cookie", "x-api-key"):
            self.assertNotIn(header, lowered)


if __name__ == "__main__":
    unittest.main()

"""Unit and contract tests for v1.9.1 multi-language default verifier detection and certification."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from onecode.kernel.native_verifiers import (
    detect_default_workspace_verifier,
    native_completed_verdict,
    native_test_runner,
    native_verifier_allowed,
)
from onecode.kernel.runner_counts import parse_native_test_counts
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_prompt_projection import _parse_test_assertion_counts, _test_command_runner
from onecode.kernel.terminal_runtime_policy import command_intent
from onecode.kernel.terminal_verification import record_target_verification, target_command_matches
from onecode.kernel.verifier import VerifierSpec, verifier_command_allowed


NODE_SPEC_PASS = (
    "✔ basic arithmetic (0.41ms)\n"
    "✔ right-associative power (0.12ms)\n"
    "ℹ tests 2\n"
    "ℹ suites 0\n"
    "ℹ pass 2\n"
    "ℹ fail 0\n"
    "ℹ cancelled 0\n"
    "ℹ skipped 0\n"
    "ℹ todo 0\n"
    "ℹ duration_ms 42.1\n"
)

NODE_TAP_PASS = (
    "TAP version 13\n"
    "ok 1 - works\n"
    "# tests 1\n"
    "# suites 0\n"
    "# pass 1\n"
    "# fail 0\n"
    "# cancelled 0\n"
    "# skipped 0\n"
    "# todo 0\n"
)

CARGO_PASS = (
    "running 2 tests\n"
    "test merge_basic ... ok\n"
    "test merge_adjacent ... ok\n\n"
    "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s\n"
)


class V191MultiLangVerifierTests(unittest.TestCase):
    def test_node_test_narrow_allowlist(self) -> None:
        self.assertEqual(native_test_runner(["node", "--test", "tests/expr.test.mjs"]), ("node", ["tests/expr.test.mjs"]))
        self.assertEqual(_test_command_runner(("node", "--test", "tests/expr.test.mjs")), "node")
        self.assertEqual(command_intent("node --test tests/expr.test.mjs"), "verification")
        for ok in (
            ["node", "--test"],
            ["node", "--test", "tests/expr.test.mjs"],
            ["node", "--test", "--test-only", "tests/expr.test.mjs"],
            ["node", "--test", "--test-force-exit"],
        ):
            self.assertTrue(native_verifier_allowed(ok), ok)
            self.assertTrue(verifier_command_allowed(ok), ok)
        for bad in (
            ["node", "-e", "console.log(1)"],
            ["node", "--test", "--import", "evil.mjs"],
            ["node", "--test", "--require", "evil.cjs"],
            ["node", "--test", "--loader", "evil.mjs"],
            ["node", "--test", "--eval", "1"],
            ["node", "--test", "-p", "1"],
            ["node", "--test", "../outside.mjs"],
            ["/workspace/node", "--test"],
        ):
            self.assertFalse(verifier_command_allowed(bad), bad)

    def test_node_test_counts_spec_tap_edge_cases_and_npm_fallback(self) -> None:
        self.assertEqual(parse_native_test_counts("node", NODE_SPEC_PASS, "", 0), (2, 2))
        self.assertEqual(_parse_test_assertion_counts(("node", "--test"), NODE_SPEC_PASS, "", 0), (2, 2))
        self.assertEqual(parse_native_test_counts("node", NODE_TAP_PASS, "", 0), (1, 1))
        self.assertEqual(parse_native_test_counts("npm", NODE_SPEC_PASS, "", 0), (2, 2))

        failing = NODE_SPEC_PASS.replace("pass 2", "pass 1").replace("fail 0", "fail 1")
        self.assertEqual(parse_native_test_counts("node", failing, "", 1), (1, 2))
        self.assertIsNone(parse_native_test_counts("node", failing, "", 0))

        skipped = NODE_SPEC_PASS.replace("pass 2", "pass 1").replace("skipped 0", "skipped 1")
        self.assertEqual(parse_native_test_counts("node", skipped, "", 0), (1, 2))

        cancelled = NODE_SPEC_PASS.replace("pass 2", "pass 1").replace("cancelled 0", "cancelled 1")
        self.assertEqual(parse_native_test_counts("node", cancelled, "", 1), (1, 2))
        self.assertIsNone(parse_native_test_counts("node", cancelled, "", 0))

        zero = NODE_SPEC_PASS.replace("tests 2", "tests 0").replace("pass 2", "pass 0")
        self.assertEqual(parse_native_test_counts("node", zero, "", 0), (0, 0))
        self.assertIsNone(parse_native_test_counts("node", NODE_SPEC_PASS + NODE_SPEC_PASS, "", 0))

    def test_native_completed_verdict_allows_node_fail_zero_and_rejects_errors(self) -> None:
        self.assertEqual(
            native_completed_verdict(["node", "--test"], 0, NODE_SPEC_PASS, ""),
            ("passed", None, None),
        )
        self.assertEqual(
            native_completed_verdict(["node", "--test"], 0, NODE_TAP_PASS, ""),
            ("passed", None, None),
        )
        for stdout, stderr in (
            (NODE_SPEC_PASS + "\nFAIL: something\n", ""),
            (NODE_SPEC_PASS, "ERROR: runtime issue\n"),
            (NODE_SPEC_PASS, "sh: node: command not found\n"),
            (NODE_SPEC_PASS.replace("tests 2", "tests 0").replace("pass 2", "pass 0"), ""),
            ("", ""),
        ):
            self.assertNotEqual(native_completed_verdict(["node", "--test"], 0, stdout, stderr)[0], "passed")

    def test_detect_default_workspace_verifier_priority_and_languages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self.assertIsNone(detect_default_workspace_verifier(ws))

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests" / "test_app.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            spec = detect_default_workspace_verifier(ws)
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual(spec.id, "python-unittest")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
            (ws / "tests" / "expr.test.mjs").write_text("import test from 'node:test';\n", encoding="utf-8")
            spec = detect_default_workspace_verifier(ws)
            assert spec is not None
            self.assertEqual((spec.id, spec.command), ("node-test", ["node", "--test"]))

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "Cargo.toml").write_text("[package]\nname='demo'\nversion='0.1.0'\nedition='2021'\n", encoding="utf-8")
            (ws / "src" / "lib.rs").write_text("#[cfg(test)]\nmod tests { #[test] fn ok() {} }\n", encoding="utf-8")
            spec = detect_default_workspace_verifier(ws)
            assert spec is not None
            self.assertEqual((spec.id, spec.command), ("cargo-test", ["cargo", "test"]))

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
            (ws / "demo_test.go").write_text("package demo\n", encoding="utf-8")
            spec = detect_default_workspace_verifier(ws)
            assert spec is not None
            self.assertEqual((spec.id, spec.command), ("go-test", ["go", "test", "./..."]))

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests" / "app.test.js").write_text("describe('a', () => {});\n", encoding="utf-8")
            (ws / "package.json").write_text(
                json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}),
                encoding="utf-8",
            )
            self.assertIsNone(detect_default_workspace_verifier(ws))
            (ws / "package.json").write_text(json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8")
            spec = detect_default_workspace_verifier(ws)
            assert spec is not None
            self.assertEqual((spec.id, spec.command), ("npm-test", ["npm", "test"]))

    def test_record_target_verification_node_and_cargo_certification_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cargo_spec = VerifierSpec("cargo-test", ["cargo", "test"], ".", 30000)
            self.assertTrue(target_command_matches(cargo_spec, ["cargo", "test", "--offline", "-q"], workspace=ws))
            obs_ok = SimpleNamespace(status="ok", exit_code=0, stdout=CARGO_PASS, stderr="", reason=None)
            rec = record_target_verification(
                cargo_spec,
                ["cargo", "test", "--offline"],
                obs_ok,
                workspace=ws,
                source_before={"src/lib.rs": "a"},
                source_after={"src/lib.rs": "a"},
                test_hashes={"tests/t.rs": "t"},
            )
            assert rec is not None
            self.assertTrue(rec.passed)

            obs_empty = SimpleNamespace(status="ok", exit_code=0, stdout="", stderr="", reason=None)
            rec_empty = record_target_verification(
                cargo_spec,
                ["cargo", "test"],
                obs_empty,
                workspace=ws,
                source_before={"src/lib.rs": "a"},
                source_after={"src/lib.rs": "a"},
                test_hashes={"tests/t.rs": "t"},
            )
            assert rec_empty is not None
            self.assertFalse(rec_empty.passed)

            obs_mut = SimpleNamespace(status="ok", exit_code=0, stdout=CARGO_PASS, stderr="", reason=None)
            rec_mut = record_target_verification(
                cargo_spec,
                ["cargo", "test"],
                obs_mut,
                workspace=ws,
                source_before={"src/lib.rs": "a"},
                source_after={"src/lib.rs": "b"},
                test_hashes={"tests/t.rs": "t"},
            )
            assert rec_mut is not None
            self.assertFalse(rec_mut.passed)

            node_spec = VerifierSpec("node-test", ["node", "--test"], ".", 30000)
            obs_node_fail = SimpleNamespace(
                status="error",
                exit_code=1,
                stdout=NODE_SPEC_PASS.replace("pass 2", "pass 1").replace("fail 0", "fail 1"),
                stderr="",
                reason=None,
            )
            rec_node_fail = record_target_verification(
                node_spec,
                ["node", "--test"],
                obs_node_fail,
                workspace=ws,
                source_before={"src/a.mjs": "a"},
                source_after={"src/a.mjs": "a"},
                test_hashes={"tests/a.test.mjs": "t"},
            )
            assert rec_node_fail is not None
            self.assertFalse(rec_node_fail.passed)

    @unittest.skipUnless(shutil.which("node"), "node runtime is required")
    def test_terminal_session_certifies_real_node_test_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "tests").mkdir()
            (ws / "package.json").write_text(json.dumps({"type": "module"}), encoding="utf-8")
            (ws / "src" / "math.mjs").write_text("export const add = (a, b) => a - b;\n", encoding="utf-8")
            (ws / "tests" / "math.test.mjs").write_text(
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "import { add } from '../src/math.mjs';\n"
                "test('adds numbers', () => { assert.equal(add(2, 3), 5); });\n",
                encoding="utf-8",
            )
            spec = detect_default_workspace_verifier(ws)
            assert spec is not None
            self.assertEqual(spec.id, "node-test")
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_GOVERNANCE_MODE": "off"}):
                session = TerminalSession(
                    ws,
                    "Fix add in src/math.mjs",
                    max_turns=6,
                    verifier_spec=spec,
                    auto_approved_for_eval=True,
                )
                session.execute_action(TerminalAction("read_file", paths=("src/math.mjs", "tests/math.test.mjs")))
                patch_obs = session.execute_action(
                    TerminalAction(
                        "patch",
                        path="src/math.mjs",
                        search_block="export const add = (a, b) => a - b;",
                        replace_block="export const add = (a, b) => a + b;",
                    )
                )
                self.assertEqual(patch_obs.status, "ok")
                cmd_obs = session.execute_action(TerminalAction("command", command=("node", "--test")))
                self.assertEqual(cmd_obs.status, "ok")
                self.assertTrue(session.target_verification_passed())
                finish_obs = session.execute_action(TerminalAction("finish", explanation="Fixed and verified"))
                self.assertEqual(finish_obs.status, "ok")

    def test_cargo_cache_dir_excluded_from_observations_and_snapshots(self) -> None:
        from onecode.kernel.source_observation import snapshot_source_observations
        from onecode.kernel.terminal_tamper_guard import _snapshot_non_test_hashes
        from onecode.kernel.workspace_snapshot import WorkspaceSnapshot

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "lib.rs").write_text("pub fn ok() -> bool { true }\n", encoding="utf-8")
            (ws / ".cargo").mkdir()
            (ws / ".cargo" / ".global-cache").write_bytes(b"cache-a")
            (ws / ".cargo" / ".package-cache").write_bytes(b"cache-b")

            obs_hashes, _ = snapshot_source_observations(ws)
            guard_hashes = _snapshot_non_test_hashes(ws)
            snap_hashes, _, _ = WorkspaceSnapshot(ws).capture_workspace_baseline(capture_bytes=False)

            for label, mapping in (
                ("snapshot_source_observations", obs_hashes),
                ("_snapshot_non_test_hashes", guard_hashes),
                ("WorkspaceSnapshot.capture_workspace_baseline", snap_hashes),
            ):
                self.assertIn("src/lib.rs", mapping, label)
                cargo_keys = [k for k in mapping if k == ".cargo" or k.startswith(".cargo/")]
                self.assertEqual(cargo_keys, [], f"{label} leaked cargo cache paths: {cargo_keys}")


if __name__ == "__main__":
    unittest.main()

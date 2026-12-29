"""Regression tests for comprehensive audit fixes across verifiers, sandbox, phased handoff, and snapshots."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel import sandbox as sandbox_mod
from onecode.kernel.native_verifiers import (
    detect_default_workspace_verifier,
    guarded_go_test_command,
    native_completed_verdict,
)
from onecode.kernel.path_guard import PathGuard, _extract_recursive_search_targets
from onecode.kernel.phased_terminal import run_phased_terminal_session
from onecode.kernel.protected_test_snapshot import snapshot_protected_tests
from onecode.kernel.runner_counts import parse_native_test_counts
from onecode.kernel.sandbox import (
    SandboxConfig,
    _expected_mount_fingerprint,
    build_container_exec,
    build_docker_command,
    cleanup_workspace_sandbox,
    workspace_container_name,
)
from onecode.kernel.terminal_batch_actions import (
    MAX_BATCH_READ_FILE_BYTES,
    _read_coalesced_file_ranges,
)
from onecode.kernel.terminal_evidence import _prompt_command_example
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    TerminalStep,
    _blocking_failure_finish_observation,
)
from onecode.kernel.terminal_observations import (
    _extract_phase1_inspected_files,
    is_unavailable_pytest_observation,
)
from onecode.kernel.terminal_prompt_projection import (
    _has_inline_python_assert,
    _is_test_command,
    _parse_test_assertion_counts,
    _post_edit_operation_failures,
)
from onecode.kernel.terminal_scheduling import phase_alignment
from onecode.kernel.terminal_tamper_guard import _restore_workspace_test_files
from onecode.kernel.verification_failure import success_resolves_failure
from onecode.kernel.verification_identity import comparable_verification_command
from onecode.kernel.verifier import _guarded_declared_command
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot


class MultiLangVerifierAndIdentityTests(unittest.TestCase):
    def test_go_test_guarded_injects_verbose_while_preserving_default_spec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
            (ws / "demo_test.go").write_text("package demo\n", encoding="utf-8")
            spec = detect_default_workspace_verifier(ws)
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual((spec.id, spec.command), ("go-test", ["go", "test", "./..."]))

        self.assertEqual(guarded_go_test_command(["go", "test", "./..."]), ["go", "test", "-json", "./..."])
        self.assertEqual(guarded_go_test_command(["go", "test", "-v", "./..."]), ["go", "test", "-v", "./..."])
        self.assertEqual(guarded_go_test_command(["go", "test", "-json", "./..."]), ["go", "test", "-json", "./..."])
        self.assertEqual(guarded_go_test_command(["go", "test", "./...", "--", "-v"]), ["go", "test", "-json", "./...", "--", "-v"])
        wrapped, token, is_ut = _guarded_declared_command(["go", "test", "./..."])
        self.assertEqual((wrapped, token, is_ut), (["go", "test", "-json", "./..."], None, False))
        self.assertEqual(
            parse_native_test_counts("go", "--- PASS: TestA (0.00s)\nok  \texample.com/demo\t0.003s\n", "", 0),
            (1, 1),
        )
        self.assertIsNone(parse_native_test_counts("go", "success", "", 0))

    def test_npm_vitest_and_mocha_counts(self) -> None:
        vitest_ok = " Test Files  1 passed (1)\n      Tests  4 passed (4)\n"
        self.assertEqual(parse_native_test_counts("npm", vitest_ok, "", 0), (4, 4))
        vitest_fail = " Test Files  1 failed (1)\n      Tests  1 failed | 3 passed (4)\n"
        self.assertEqual(parse_native_test_counts("npm", vitest_fail, "", 1), (3, 4))
        self.assertIsNone(parse_native_test_counts("npm", vitest_fail, "", 0))
        self.assertIsNone(parse_native_test_counts("npm", vitest_ok + vitest_ok, "", 0))

        mocha_ok = "\n  4 passing (12ms)\n  1 pending\n"
        self.assertEqual(parse_native_test_counts("npm", mocha_ok, "", 0), (4, 5))
        mocha_fail = "\n  3 passing (15ms)\n  1 failing\n"
        self.assertEqual(parse_native_test_counts("npm", mocha_fail, "", 1), (3, 4))
        self.assertIsNone(parse_native_test_counts("npm", mocha_fail, "", 0))
        self.assertEqual(native_completed_verdict(["npm", "test"], 0, vitest_ok, ""), ("passed", None, None))

    def test_project_test_scripts_and_nested_python_asserts(self) -> None:
        for cmd in (
            ("python3", "bin/test", "pkg/tests/test_a.py"),
            ("python", "./tests/runtests.py", "auth_tests.test_validators", "--parallel=1"),
            ("python3", "manage.py", "test", "app"),
            ("make", "test"),
            ("python3", "-c", "for x in [1, 2]:\n    assert x > 0"),
            ("python3", "-c", "for x in [1]:\n    if x < 0:\n        raise AssertionError('bad')"),
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(_is_test_command(cmd), cmd)

        self.assertFalse(_has_inline_python_assert(("python3", "-c", "assert True")))
        self.assertFalse(_has_inline_python_assert(("python3", "-c", "x = 1\nassert x == 1")))
        self.assertFalse(_has_inline_python_assert(("python3", "-c", "raise AssertionError('unconditional')")))

        sympy_out = "tests finished: 35 passed, 0 failed, in 0.15 seconds"
        self.assertEqual(_parse_test_assertion_counts(("python3", "bin/test", "a"), sympy_out, "", 0), (35, 35))
        self.assertIsNone(_parse_test_assertion_counts(("python3", "bin/test", "a"), "no tests ran", "", 0))
        self.assertIsNone(_parse_test_assertion_counts(("python3", "bin/test", "a"), "Traceback (most recent call last):\n", "", 0))

    def test_comparable_verification_and_pickle_crash_resolution(self) -> None:
        self.assertEqual(
            comparable_verification_command(("python", "tests/runtests.py", "auth_tests.test_v", "-v", "1")),
            comparable_verification_command(("python3", "./tests/runtests.py", "auth_tests.test_v", "--parallel=1")),
        )
        self.assertEqual(
            comparable_verification_command(("pytest", "-q", "tests/test_a.py")),
            comparable_verification_command(("python3", "-m", "pytest", "-v", "tests/test_a.py")),
        )
        old_pickle = TerminalStep(
            1,
            TerminalAction("command", command=("python", "tests/runtests.py", "auth_tests", "-v", "1")),
            TerminalObservation(
                "command",
                "error",
                exit_code=1,
                stderr="TypeError: cannot pickle 'traceback' object",
                environment_id="docker:py311",
            ),
        )
        new_narrow = TerminalStep(
            2,
            TerminalAction("command", command=("python3", "tests/runtests.py", "auth_tests.test_validators", "--parallel=1")),
            TerminalObservation("command", "ok", exit_code=0, environment_id="docker:py311"),
        )
        self.assertTrue(success_resolves_failure(old_pickle, new_narrow))

        old_assert = TerminalStep(
            1,
            TerminalAction("command", command=("python3", "-c", "assert 1 == 2")),
            TerminalObservation("command", "error", exit_code=1, stderr="AssertionError", environment_id="docker:py311"),
        )
        self.assertFalse(success_resolves_failure(old_assert, new_narrow))

    def test_inline_syntax_error_only_cleared_after_passing_verification(self) -> None:
        patch_step = TerminalStep(
            1,
            TerminalAction("patch", path="app.py", search_block="a", replace_block="b"),
            TerminalObservation("patch", "ok", changed_paths=("app.py",)),
        )
        syn_step = TerminalStep(
            2,
            TerminalAction("command", command=("python3", "-c", "print(1)\\n")),
            TerminalObservation(
                "command",
                "error",
                exit_code=1,
                stderr='  File "<string>", line 1\n    print(1)\\n\n             ^\nSyntaxError: unexpected character after line continuation character\n',
                environment_id="docker:py311",
            ),
        )
        pass_step = TerminalStep(
            3,
            TerminalAction("command", command=("python3", "bin/test", "tests/test_app.py")),
            TerminalObservation(
                "command",
                "ok",
                exit_code=0,
                stdout="tests finished: 5 passed, in 0.1s",
                environment_id="docker:py311",
            ),
        )
        # Without subsequent passing verification, syntax probe still blocks finish.
        self.assertEqual([s.turn_index for s in _post_edit_operation_failures([patch_step, syn_step])], [2])
        # Once a real verification passes on the current revision, unexecuted syntax probe clears.
        self.assertEqual(_post_edit_operation_failures([patch_step, syn_step, pass_step]), [])


class SandboxEnvAndLifecycleTests(unittest.TestCase):
    def test_docker_and_exec_include_home_tmp_and_cpu_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg = SandboxConfig(workspace=ws, cpus="2")
            run_cmd = build_docker_command(cfg, ["python3", "-V"])
            exec_cmd = build_container_exec(cfg, ["python3", "-V"])
            for cmd in (run_cmd, exec_cmd):
                for expected in (
                    "HOME=/tmp",
                    "TMPDIR=/tmp",
                    "XDG_CACHE_HOME=/tmp/.cache",
                    "GOMAXPROCS=2",
                    "PYTHON_CPU_COUNT=2",
                ):
                    self.assertIn(expected, cmd)
            # Default tmpfs & PATH contracts preserved for non-Go/non-Rust workspaces.
            self.assertIn("/tmp:rw,noexec,nosuid,size=64m", run_cmd)
            self.assertNotIn("/tmp/go-build:rw,exec,nosuid,nodev,size=128m", run_cmd)
            self.assertIn("PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", run_cmd)
            fp_plain = _expected_mount_fingerprint(cfg)

            golang_img_cmd = build_docker_command(SandboxConfig(workspace=ws, image="golang:1.22-alpine"), ["go", "version"])
            self.assertTrue(any(p.startswith("PATH=") and "/usr/local/go/bin" in p for p in golang_img_cmd))
            rust_img_cmd = build_docker_command(SandboxConfig(workspace=ws, image="rust:1.80-slim"), ["cargo", "--version"])
            self.assertTrue(any(p.startswith("PATH=") and "/usr/local/cargo/bin" in p for p in rust_img_cmd))

            (ws / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
            go_run = build_docker_command(cfg, ["go", "test", "./..."])
            go_exec = build_container_exec(cfg, ["go", "test", "./..."])
            self.assertIn("/tmp:rw,noexec,nosuid,size=64m", go_run)
            self.assertIn("/tmp/go-build:rw,exec,nosuid,nodev,size=128m", go_run)
            self.assertIn("GOTMPDIR=/tmp/go-build", go_run)
            self.assertIn("GOTMPDIR=/tmp/go-build", go_exec)
            self.assertTrue(any(p.startswith("PATH=") and "/usr/local/go/bin" in p for p in go_run))
            fp_go = _expected_mount_fingerprint(cfg)
            self.assertNotEqual(fp_plain, fp_go)

            (ws / "Cargo.toml").write_text("[package]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
            rust_run = build_docker_command(cfg, ["cargo", "test"])
            self.assertTrue(any(p.startswith("PATH=") and "/usr/local/cargo/bin" in p for p in rust_run))

    def test_escape_detection_exempts_standard_shebang_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self.assertIsNone(
                PathGuard.detect_command_workspace_escape(ws, ["sh", "-c", "printf '#!/bin/sh\\necho ok\\n' > run.sh"])
            )
            self.assertIsNone(
                PathGuard.detect_command_workspace_escape(ws, ["sh", "-c", "printf '#!/usr/bin/env python3\\n' > run.py"])
            )
            mixed = PathGuard.detect_command_workspace_escape(
                ws,
                ["sh", "-c", "printf '#!/bin/sh\\necho ok\\n' > x.sh && grep foo /proc/mounts"],
            )
            self.assertIsNotNone(mixed)
            assert mixed is not None
            self.assertIn("'/proc/mounts'", mixed)
            self.assertNotIn("'/bin/sh'", mixed)
            tmp_write = PathGuard.detect_command_workspace_escape(
                ws,
                ["sh", "-c", "printf '#!/bin/sh\\necho ok\\n' > /tmp/x.sh"],
            )
            self.assertIsNotNone(tmp_write)
            assert tmp_write is not None
            self.assertIn("'/tmp/x.sh'", tmp_write)
            bad_shebang = PathGuard.detect_command_workspace_escape(ws, ["sh", "-c", "printf '#!/etc/passwd\\n'"])
            self.assertIsNotNone(bad_shebang)
            assert bad_shebang is not None
            self.assertIn("'/etc/passwd'", bad_shebang)
            direct_bin = PathGuard.detect_command_workspace_escape(ws, ["cat", "/bin/sh"])
            self.assertIsNotNone(direct_bin)
            assert direct_bin is not None
            self.assertIn("'/bin/sh'", direct_bin)
            escaped_nl = PathGuard.detect_command_workspace_escape(ws, ["sh", "-c", "ls /etc\\n"])
            self.assertIsNotNone(escaped_nl)
            assert escaped_nl is not None
            self.assertIn("'/etc'", escaped_nl)

    def test_sandbox_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {
                "ONECODE_SANDBOX_TIMEOUT": "120",
                "ONECODE_SANDBOX_MEMORY": "1g",
                "ONECODE_SANDBOX_CPUS": "2",
                "ONECODE_SANDBOX_TMPFS": "/tmp:rw,nosuid,size=128m",
            },
        ):
            cfg = SandboxConfig(workspace=Path(tmp))
            self.assertEqual(cfg.timeout_seconds, 120)
            self.assertEqual(cfg.memory, "1g")
            self.assertEqual(cfg.cpus, "2")
            self.assertEqual(cfg.tmpfs, "/tmp:rw,nosuid,size=128m")

    def test_cleanup_workspace_sandbox_noop_when_untracked_and_removes_when_tracked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            name = workspace_container_name(ws)
            with patch("onecode.kernel.sandbox.subprocess.run") as mock_run:
                self.assertFalse(cleanup_workspace_sandbox(ws))
                mock_run.assert_not_called()

            sandbox_mod._track_reused_container(name)
            with patch(
                "onecode.kernel.sandbox.subprocess.run",
                return_value=subprocess.CompletedProcess(["docker"], 0, "", ""),
            ) as mock_run:
                self.assertTrue(cleanup_workspace_sandbox(ws))
                mock_run.assert_called_once()
                args = mock_run.call_args[0][0]
                self.assertEqual(args, ["docker", "rm", "-f", name])
                self.assertEqual(mock_run.call_args[1]["timeout"], 15)


class PhasedAndPromptFixesTests(unittest.TestCase):
    def test_phased_forwards_sandbox_config_runners_and_turn_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            sc = SandboxConfig(workspace=ws, image="custom:py", timeout_seconds=90)
            calls: list[dict[str, object]] = []

            def fake_run(*args, **kwargs):
                calls.append(dict(kwargs))
                if len(calls) == 1:
                    return {
                        "status": "completed",
                        "reason": "agent_finished",
                        "explanation": "Plan ready",
                        "steps": [{"turn_index": 1, "action": {"action_type": "finish"}, "observation": {"status": "ok"}}],
                        "unavailable_runners": ["rg", "pytest"],
                        "sandbox_denied": True,
                    }
                return {
                    "status": "completed",
                    "reason": "agent_finished",
                    "explanation": "Done",
                    "steps": [{"turn_index": 1, "action": {"action_type": "finish"}, "observation": {"status": "ok"}}],
                    "unavailable_runners": ["cargo"],
                    "sandbox_denied": False,
                }

            with patch("onecode.kernel.phased_terminal.run_terminal_session", side_effect=fake_run):
                result = run_phased_terminal_session("Fix app", ws, object(), max_turns=9, sandbox_config=sc)

            self.assertIs(calls[0]["sandbox_config"], sc)
            self.assertIs(calls[1]["sandbox_config"], sc)
            self.assertEqual(calls[1]["turn_index_offset"], 1)
            self.assertEqual(calls[1]["initial_unavailable_runners"], {"rg", "pytest"})
            self.assertTrue(calls[1]["initial_sandbox_denied"])
            self.assertEqual(result["unavailable_runners"], ["cargo", "pytest", "rg"])

    def test_blocking_finish_observation_uses_offset_and_tailored_guidance(self) -> None:
        to_step = TerminalStep(
            5,
            TerminalAction("command", command=("python3", "tests/runtests.py", "auth_tests")),
            TerminalObservation("command", "error", reason="command_timeout", stderr="..."),
        )
        obs = _blocking_failure_finish_observation([to_step], turn_offset=2)
        self.assertIn("T7 (", obs.stderr)
        self.assertIn("Narrow the test scope", obs.stderr)

        pk_step = TerminalStep(
            5,
            TerminalAction("command", command=("python3", "tests/runtests.py", "auth_tests")),
            TerminalObservation("command", "error", exit_code=1, stderr="TypeError: cannot pickle 'traceback' object"),
        )
        obs_pk = _blocking_failure_finish_observation([pk_step], turn_offset=2)
        self.assertIn("T7 (", obs_pk.stderr)
        self.assertIn("--parallel=1", obs_pk.stderr)

    def test_batch_reads_and_patches_counted_in_phase_alignment(self) -> None:
        p1 = [
            {
                "turn_index": 1,
                "action": {"action_type": "read_file", "path": "a.py", "paths": ["a.py", "b.py"]},
                "observation": {
                    "status": "ok",
                    "read_events": [
                        {"path": "a.py", "delivered": True},
                        {"path": "b.py", "delivered": True},
                    ],
                },
            }
        ]
        self.assertEqual(_extract_phase1_inspected_files(p1), {"a.py", "b.py"})
        p2 = [
            {
                "turn_index": 1,
                "action": {"action_type": "patch", "path": "a.py", "patches": [{"path": "a.py"}, {"path": "b.py"}]},
                "observation": {"status": "ok"},
            }
        ]
        align = phase_alignment(p1, p2)
        self.assertEqual(align["relation"], "aligned")
        self.assertEqual(align["alignment_score"], 1.0)

    def test_prompt_command_example_neutral_without_pytest_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests" / "test_sample.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
            sess = TerminalSession(ws, "Fix", max_turns=6)
            self.assertEqual(_prompt_command_example(sess), '["<available validation command>", "<explicit scope arguments>"]')
            (ws / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
            self.assertEqual(_prompt_command_example(sess), '["pytest", "-k", "..."]')

    def test_direct_missing_pytest_sets_test_runner_unavailable_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            sess = TerminalSession(ws, "Verify", max_turns=6, auto_approved_for_eval=True, hard_gate_rollback=False)
            with patch(
                "onecode.kernel.terminal_loop._invoke_run_command_tool",
                return_value={"returncode": 1, "stdout": "", "stderr": "/usr/local/bin/python3: No module named pytest\n"},
            ):
                obs = sess.execute_action(TerminalAction("command", command=("python3", "-m", "pytest", "-q")))
            self.assertEqual(obs.reason, "test_runner_unavailable")
            self.assertIn("pytest", sess.unavailable_runners)
            self.assertTrue(is_unavailable_pytest_observation(obs.to_dict() | {"action_type": "command", "command": ("python3", "-m", "pytest", "-q")}))

    def test_directory_unproven_test_path_mentions_ls_and_read_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests" / "auth_tests").mkdir(parents=True)
            sess = TerminalSession(ws, "Inspect", max_turns=6, auto_approved_for_eval=True)
            obs = sess.execute_action(
                TerminalAction("command", command=("python3", "-c", "import os; print(os.listdir('tests/auth_tests'))"))
            )
            self.assertEqual(obs.reason, "unproven_test_path_command")
            self.assertIn("directory", obs.stderr)
            self.assertIn("ls", obs.stderr)
            self.assertIn("read_file", obs.stderr)


class SnapshotBatchReadAndPathGuardFixesTests(unittest.TestCase):
    def test_unbuffered_protected_test_restored_via_git_or_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            t1 = ws / "tests" / "test_a.py"
            t2 = ws / "tests" / "test_b.py"
            t1.write_text("a = 1\n", encoding="utf-8")
            t2.write_text("b = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ws), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(ws), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(ws), "config", "user.name", "t"], check=True)
            subprocess.run(["git", "-C", str(ws), "add", "."], check=True)
            subprocess.run(["git", "-C", str(ws), "commit", "-qm", "init"], check=True)

            hashes, contents = snapshot_protected_tests(ws, max_restore_bytes=0)
            self.assertEqual(contents, {})
            t1.write_text("TAMPERED\n", encoding="utf-8")
            restored = _restore_workspace_test_files(ws, contents, hashes)
            self.assertEqual(restored, ["tests/test_a.py"])
            self.assertEqual(t1.read_text(encoding="utf-8"), "a = 1\n")

            # Without git, unbuffered tampered file fails closed with OSError.
            with tempfile.TemporaryDirectory() as tmp2:
                ws2 = Path(tmp2)
                (ws2 / "tests").mkdir()
                tf = ws2 / "tests" / "test_only.py"
                tf.write_text("ok = True\n", encoding="utf-8")
                h2, c2 = snapshot_protected_tests(ws2, max_restore_bytes=0)
                tf.write_text("TAMPERED\n", encoding="utf-8")
                with self.assertRaisesRegex(OSError, "protected test restoration incomplete"):
                    _restore_workspace_test_files(ws2, c2, h2)

    def test_workspace_snapshot_unrestorable_git_fallback_and_pre_rollback_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            app = ws / "app.py"
            big = ws / "big.py"
            app.write_text("x = 1\n", encoding="utf-8")
            big.write_text("y = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ws), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(ws), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(ws), "config", "user.name", "t"], check=True)
            subprocess.run(["git", "-C", str(ws), "add", "."], check=True)
            subprocess.run(["git", "-C", str(ws), "commit", "-qm", "init"], check=True)

            snap = WorkspaceSnapshot(ws, max_command_files=0)
            pre_h, pre_b, pre_o = snap.capture_workspace_baseline()
            self.assertIn("app.py", pre_o)
            app.write_text("x = 99\n", encoding="utf-8")
            post_h, _, _ = snap.capture_workspace_baseline(capture_bytes=False)
            snap.record_command_changes(pre_h, pre_b, pre_o, post_h)

            summary = snap.capture_pre_rollback_summary()
            self.assertIn("app.py", summary["modified_files"])
            rb = snap.rollback()
            self.assertTrue(rb["rolled_back"], rb)
            self.assertIn("app.py", rb["restored_files"])
            self.assertEqual(app.read_text(encoding="utf-8"), "x = 1\n")

    def test_batch_read_enforces_open_contained_and_byte_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            data = ws / "data.txt"
            data.write_text("line1\nline2\n", encoding="utf-8")
            hl = ws / "link.txt"
            os.link(data, hl)
            with self.assertRaises(Exception):
                _read_coalesced_file_ranges(hl, "link.txt", [(1, 2)], workspace_root=ws.resolve())

            huge = ws / "huge.txt"
            huge.write_bytes(b"a" * (MAX_BATCH_READ_FILE_BYTES + 1))
            with self.assertRaisesRegex(ValueError, "byte read limit"):
                _read_coalesced_file_ranges(huge, "huge.txt", [(1, 2)], workspace_root=ws.resolve())

    def test_path_guard_recursive_search_targets_handles_flags_and_double_dash(self) -> None:
        self.assertEqual(_extract_recursive_search_targets("grep", ["-rn", "-efoo", "src"]), (True, ["src"]))
        self.assertEqual(_extract_recursive_search_targets("rg", ["-E", "utf-8", "pat", "pkg"]), (True, ["pkg"]))
        self.assertEqual(_extract_recursive_search_targets("rg", ["--max-depth", "2", "pat", "--", "dir"]), (True, ["dir"]))
        self.assertIn("target", PathGuard._NON_SECRET_SCAN_SKIP_DIRS)
        self.assertIn(".cargo", PathGuard._NON_SECRET_SCAN_SKIP_DIRS)
        self.assertIn("vendor", PathGuard._NON_SECRET_SCAN_SKIP_DIRS)


if __name__ == "__main__":
    unittest.main()

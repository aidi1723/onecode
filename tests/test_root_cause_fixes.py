"""Regression tests for generic bottom-layer kernel fixes."""
from __future__ import annotations

import json
import os
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from onecode.kernel.execution_scope import (
    ExecutionScope,
    ToolCapabilityPolicy,
    is_destructive_command,
    validate_strict_read_only_command,
)
from onecode.kernel.execution_tools import RunCommandTool, _run_command
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_shared import _with_sandbox_tests
from onecode.kernel.native_verifiers import (
    detect_default_workspace_verifier,
    should_fallback_to_python_unittest,
)
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.phased_terminal import _should_use_milestones, run_phased_terminal_session, PlanMilestone
from onecode.kernel.sandbox import (
    SandboxConfig,
    container_executable_missing,
    docker_sandbox_unavailable,
)
from onecode.kernel.source_observation import (
    cached_regular_file_sha256,
    snapshot_source_observations,
)
from onecode.kernel.symbol_locator import SymbolLocator, WorkspaceSymbolIndex
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    TerminalStep,
)
from onecode.kernel.terminal_observations import (
    is_masked_failing_pipeline_observation,
    is_unavailable_pytest_observation,
)
from onecode.kernel.terminal_prompt_projection import (
    _post_edit_operation_failures,
    _status_directive_post_edit,
)


RG_MISSING_DOCKER_STDERR = (
    "docker: Error response from daemon: failed to create task for container: "
    "failed to create shim task: OCI runtime create failed: runc create failed: "
    'unable to start container process: error during container init: exec: "rg": '
    "executable file not found in $PATH\n"
)


class ExecutionScopeAndPathGuardFixesTests(unittest.TestCase):
    def test_read_only_allows_regex_alternation_and_non_git_c_flags(self) -> None:
        allowed = [
            ["grep", "-E", "^class |__slots__", "src/"],
            ["rg", "a|b", "--glob", "!tests", "src/"],
            ["grep", "-c", "foo", "src/a.py"],
            ["rg", "-c", "foo", "src/"],
            ["head", "-c", "100", "src/a.py"],
            ["tail", "-c", "100", "src/a.py"],
            ["wc", "-c", "src/a.py"],
            ["git", "-C", "sub", "status"],
            ["git", "log", "--grep=a|b", "-n", "5"],
            ["git", "log", "-S", "a>b", "-n", "2"],
            ["git", "diff", "--", "file-with-output-name"],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "a.py").write_text("class A:\n    pass\n", encoding="utf-8")
            for cmd in allowed:
                with self.subTest(cmd=cmd):
                    ok, err = validate_strict_read_only_command(cmd, workspace=ws)
                    self.assertTrue(ok, f"Expected {cmd} allowed, got: {err}")

    def test_read_only_keeps_injection_and_redirection_blocked(self) -> None:
        denied = [
            ["cat", "src/app.py>out"],
            ["rg", "a|b", "src/a.py>out"],
            ["rg", "--pre", "evil", "a", "src/"],
            ["git", "-c", "core.pager=cat", "status"],
            ["git", "diff", "-Ofoo"],
            ["grep", "-f", "pat.txt", "src/"],
            ["rg", "-f", "pat.txt", "src/"],
            ["grep", "a\nb", "src/"],
            ["git", "-C", "sub", "checkout", "main"],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for cmd in denied:
                with self.subTest(cmd=cmd):
                    ok, _ = validate_strict_read_only_command(cmd, workspace=ws)
                    self.assertFalse(ok, f"Expected {cmd} blocked in READ_ONLY")

    def test_is_destructive_command_argv_aware_and_wrapper_safe(self) -> None:
        for safe in (
            ["grep", "-E", "foo|rm", "src/"],
            ["grep", "rm", "src/"],
            ["cat", "rm"],
            ["rg", "rm -rf /tmp", "src/"],
        ):
            with self.subTest(safe=safe):
                self.assertFalse(is_destructive_command(safe))
                dec = ToolCapabilityPolicy.evaluate(ExecutionScope.PATCH_GUARDED, "command", safe)
                self.assertTrue(dec.allowed, dec.stderr)

        for dangerous in (
            ["rm", "-rf", "src"],
            ["sudo", "rm", "-rf", "src"],
            ["env", "rm", "a.py"],
            ["sh", "-c", "ls | xargs rm"],
            ["git", "-C", "sub", "reset", "--hard"],
        ):
            with self.subTest(dangerous=dangerous):
                self.assertTrue(is_destructive_command(dangerous))

    def test_control_plane_tamper_non_shell_argv_and_workspace_read_rebase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "pkg").mkdir()
            (ws / "pkg" / "mod.py").write_text("X = 1\n", encoding="utf-8")
            (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")

            self.assertIsNone(PathGuard.detect_command_control_plane_tamper(ws, ["grep", "-rn", "foo > pyproject.toml", "src/"]))
            self.assertIsNone(PathGuard.detect_command_control_plane_tamper(ws, ["grep", "-E", "a|rm Makefile", "src/"]))
            self.assertIsNotNone(PathGuard.detect_command_control_plane_tamper(ws, ["sh", "-c", "echo x > pyproject.toml"]))
            self.assertIsNotNone(PathGuard.detect_command_control_plane_tamper(ws, ["rm", "-rf", ".git"]))
            self.assertIsNotNone(PathGuard.detect_command_control_plane_tamper(ws, ["sed", "-i", "s/a/b/", "Makefile"]))

            resolved = PathGuard.resolve_read_target(ws, "/workspace/pkg/mod.py")
            self.assertEqual(resolved, (ws / "pkg" / "mod.py").resolve())
            with self.assertRaises(PathGuardError):
                PathGuard.resolve_read_target(ws, "/workspace/.env")
            with self.assertRaises(PathGuardError):
                PathGuard.resolve_read_target(ws, "/workspace/../etc/passwd")


class MissingBinaryAndPipelineTests(unittest.TestCase):
    def test_container_executable_missing_not_classified_as_sandbox_unavailable(self) -> None:
        self.assertEqual(container_executable_missing(RG_MISSING_DOCKER_STDERR), "rg")
        self.assertFalse(docker_sandbox_unavailable(RG_MISSING_DOCKER_STDERR))
        self.assertEqual(
            container_executable_missing('OCI runtime exec failed: exec failed: unable to start container process: exec: "pytest": executable file not found in $PATH'),
            "pytest",
        )
        self.assertTrue(docker_sandbox_unavailable("docker: Error response from daemon: invalid mount config for type \"bind\""))
        self.assertTrue(docker_sandbox_unavailable("OCI runtime create failed: cgroup limit unsupported"))
        self.assertTrue(docker_sandbox_unavailable("Cannot connect to the Docker daemon"))

    def test_auto_mode_missing_binary_returns_tool_not_found_not_sandbox_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch(
            "onecode.kernel.execution_tools._docker_daemon_ready", return_value=True
        ), patch(
            "onecode.kernel.sandbox.run_in_reused_sandbox",
            return_value=CompletedProcess(["docker"], 127, "", RG_MISSING_DOCKER_STDERR),
        ), patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}, clear=True):
            code, out, err = _run_command(["rg", "foo", "src/"], Path(tmp), 10)
            res = RunCommandTool().execute({"argv": ["rg", "foo", "src/"]}, Path(tmp))

        self.assertEqual(code, 127)
        self.assertEqual(out, "")
        self.assertNotEqual(err, "sandbox_required")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["reason"], "tool_not_found")
        self.assertEqual(res["missing_executable"], "rg")

    def test_host_missing_non_pytest_binary_records_unavailable_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                session = TerminalSession(ws, "Inspect", require_modification=False, auto_approved_for_eval=True)
                obs = session.execute_action(TerminalAction("command", command=("onecode_nonexistent_tool_xyz", "foo")))
                prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertEqual(obs.status, "error")
        self.assertEqual(obs.reason, "tool_not_found")
        self.assertEqual(obs.exit_code, 127)
        self.assertIn("onecode_nonexistent_tool_xyz", session.unavailable_runners)
        self.assertIn("onecode_nonexistent_tool_xyz", prompt)

    def test_docker_missing_pytest_is_unavailable_pytest_observation(self) -> None:
        pytest_missing = RG_MISSING_DOCKER_STDERR.replace('"rg"', '"pytest"')
        self.assertTrue(
            is_unavailable_pytest_observation({
                "action_type": "command",
                "command": ("pytest", "tests/"),
                "status": "error",
                "exit_code": 127,
                "reason": "tool_not_found",
                "stdout": "",
                "stderr": pytest_missing,
                "changed_paths": (),
                "content_changes": {},
            })
        )

    def test_masked_failing_pipeline_detection_and_directive(self) -> None:
        piped_fail = TerminalStep(
            turn_index=2,
            action=TerminalAction("command", command=("bash", "-lc", "python tests/runtests.py auth_tests | tail -6")),
            observation=TerminalObservation(
                "command",
                "ok",
                exit_code=0,
                stdout="TypeError: cannot pickle 'traceback' object\n",
                stderr="",
            ),
            state_code=63,
            timestamp_ns=0,
        )
        piped_pipefail = TerminalStep(
            turn_index=3,
            action=TerminalAction("command", command=("bash", "-lc", "set -o pipefail; python tests/runtests.py | tail -6")),
            observation=TerminalObservation("command", "ok", exit_code=0, stdout="TypeError: nope\n"),
            state_code=63,
            timestamp_ns=0,
        )
        clean_grep = TerminalStep(
            turn_index=4,
            action=TerminalAction("command", command=("bash", "-lc", "grep -rn foo src/ | head -5")),
            observation=TerminalObservation("command", "ok", exit_code=0, stdout="src/a.py:1:foo\n"),
            state_code=63,
            timestamp_ns=0,
        )
        self.assertTrue(is_masked_failing_pipeline_observation(piped_fail))
        self.assertFalse(is_masked_failing_pipeline_observation(piped_pipefail))
        self.assertFalse(is_masked_failing_pipeline_observation(clean_grep))

        # Must NOT count masked failing pipeline as resolving an earlier failure.
        earlier_fail = TerminalStep(
            turn_index=1,
            action=TerminalAction("command", command=("python3", "tests/runtests.py")),
            observation=TerminalObservation("command", "error", exit_code=1, stderr="FAILED (errors=1)"),
            state_code=39,
            timestamp_ns=0,
        )
        unresolved = _post_edit_operation_failures([earlier_fail, piped_fail])
        self.assertEqual([s.turn_index for s in unresolved], [1])

        patch_step = TerminalStep(
            turn_index=1,
            action=TerminalAction("patch", path="app.py"),
            observation=TerminalObservation("patch", "ok", changed_paths=("app.py",)),
            state_code=63,
            timestamp_ns=0,
        )
        directive = _status_directive_post_edit(
            [patch_step, piped_fail],
            max_turns=10,
            last_mod_idx=0,
            command_modified_files=[],
            sandbox_denied=False,
            pending_targets=(),
            unavailable_runners=frozenset(),
        )
        self.assertIn("masked by the pipe", directive)
        self.assertNotIn("succeeded (exit code 0)", directive)


class CommandTimeoutAndSandboxConfigTests(unittest.TestCase):
    def test_run_command_tool_captures_redacted_partial_output_on_timeout(self) -> None:
        exc = TimeoutExpired(cmd=["python3", "-c", "pass"], timeout=1, output=b"partial tok-secret-value\n", stderr=b"stderr-tail")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host", "API_TOKEN": "tok-secret-value"}
        ), patch("onecode.kernel.execution_tools._run_command", side_effect=exc):
            res = RunCommandTool().execute({"argv": ["python3", "-c", "pass"], "timeout_seconds": 1}, Path(tmp))

        self.assertEqual(res["status"], "halted")
        self.assertEqual(res["reason"], "command_timeout")
        self.assertIn("partial", res["stdout"])
        self.assertNotIn("tok-secret-value", res["stdout"])
        self.assertEqual(res["stderr"], "stderr-tail")

    def test_terminal_session_passes_sandbox_config_and_timeout_to_docker(self) -> None:
        captured: list[SandboxConfig] = []

        def fake_reused(cfg: SandboxConfig, _cmd: list[str]) -> CompletedProcess[str]:
            captured.append(cfg)
            return CompletedProcess(["docker"], 0, "ok\n", "")

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "docker"}), patch(
            "onecode.kernel.sandbox.with_runnable_image", side_effect=lambda c: c
        ), patch(
            "onecode.kernel.sandbox.image_platform_mismatch", return_value=False
        ), patch(
            "onecode.kernel.sandbox.run_in_reused_sandbox", side_effect=fake_reused
        ):
            ws = Path(tmp)
            cfg = SandboxConfig(workspace=ws, image="custom-image:py311", memory="1g", timeout_seconds=90)
            session = TerminalSession(ws, "Inspect", sandbox_config=cfg, require_modification=False, auto_approved_for_eval=True)
            obs = session.execute_action(TerminalAction("command", command=("echo", "ok")))

        self.assertEqual(obs.status, "ok")
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].image, "custom-image:py311")
        self.assertEqual(captured[0].memory, "1g")
        self.assertEqual(captured[0].timeout_seconds, 90)

    def test_timeout_downgrades_to_error_when_budget_remains_and_halts_when_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
            fake_tool = MagicMock()
            fake_tool.execute.return_value = {
                "status": "halted",
                "reason": "command_timeout",
                "returncode": None,
                "stdout": "running slow suite",
                "stderr": "",
            }
            session = TerminalSession(ws, "Fix", auto_approved_for_eval=True)
            real_get = session.tool_registry.get
            with model_budget_scope(ModelRuntimeBudget(max_requests=10, max_wallclock_seconds=120.0)):
                patch_obs = session.execute_action(
                    TerminalAction("patch", path="app.py", search_block="X = 1", replace_block="X = 2")
                )
                self.assertEqual(patch_obs.status, "ok")
                with patch.object(
                    session.tool_registry,
                    "get",
                    side_effect=lambda name: fake_tool if name == "run_command" else real_get(name),
                ):
                    obs = session.execute_action(TerminalAction("command", command=("python3", "slow.py")))
                    self.assertEqual(obs.status, "error")
                    self.assertEqual(obs.reason, "command_timeout")
                    self.assertIn("Narrow the command scope", obs.stderr)
                    finish_obs = session.execute_action(TerminalAction("finish", explanation="try finish"))
                    self.assertEqual(finish_obs.status, "error")

            # Exhausted wall-clock budget keeps halted status.
            expired_budget = ModelRuntimeBudget(max_requests=10, max_wallclock_seconds=1.0)
            expired_budget.started_at = time.monotonic() - 10.0
            with patch.object(
                session.tool_registry,
                "get",
                side_effect=lambda name: fake_tool if name == "run_command" else real_get(name),
            ), model_budget_scope(expired_budget):
                obs2 = session.execute_action(TerminalAction("command", command=("python3", "slow2.py")))
                self.assertEqual(obs2.status, "halted")
                self.assertEqual(obs2.reason, "command_timeout")

    def test_timeout_obligation_resolved_by_narrowed_same_runner_pass_only(self) -> None:
        from onecode.kernel.verification_failure import success_resolves_failure

        unittest_timeout = TerminalStep(
            1,
            TerminalAction("command", command=("python3", "-m", "unittest", "discover", "-s", "tests")),
            TerminalObservation(
                "command", "error", reason="command_timeout", exit_code=None,
                logical_command=("python3", "-m", "unittest", "discover", "-s", "tests"),
                environment_id="docker:abc", changed_paths=(),
            ),
            state_code=39,
            timestamp_ns=0,
        )
        unittest_narrow_ok = TerminalStep(
            2,
            TerminalAction("command", command=("python3", "-m", "unittest", "tests.test_limiter")),
            TerminalObservation(
                "command", "ok", exit_code=0, stdout="Ran 2 tests in 0.001s\nOK\n",
                logical_command=("python3", "-m", "unittest", "tests.test_limiter"),
                environment_id="docker:abc", changed_paths=(),
            ),
            state_code=63,
            timestamp_ns=0,
        )
        self.assertTrue(success_resolves_failure(unittest_timeout, unittest_narrow_ok))
        self.assertEqual(_post_edit_operation_failures([unittest_timeout, unittest_narrow_ok]), [])

        runtests_timeout = TerminalStep(
            3,
            TerminalAction("command", command=("python", "tests/runtests.py", "auth_tests", "--parallel=1")),
            TerminalObservation(
                "command", "error", reason="command_timeout", exit_code=None,
                logical_command=("python", "tests/runtests.py", "auth_tests", "--parallel=1"),
                environment_id="docker:abc", changed_paths=(),
            ),
            state_code=39,
            timestamp_ns=0,
        )
        runtests_narrow_ok = TerminalStep(
            4,
            TerminalAction("command", command=("python", "tests/runtests.py", "auth_tests.test_validators", "--parallel=1")),
            TerminalObservation(
                "command", "ok", exit_code=0, stdout="Ran 8 tests in 0.1s\nOK\n",
                logical_command=("python", "tests/runtests.py", "auth_tests.test_validators", "--parallel=1"),
                environment_id="docker:abc", changed_paths=(),
            ),
            state_code=63,
            timestamp_ns=0,
        )
        self.assertTrue(success_resolves_failure(runtests_timeout, runtests_narrow_ok))

        unrelated_ok = TerminalStep(
            5,
            TerminalAction("command", command=("echo", "ok")),
            TerminalObservation(
                "command", "ok", exit_code=0, stdout="ok\n",
                logical_command=("echo", "ok"), environment_id="docker:abc", changed_paths=(),
            ),
            state_code=63,
            timestamp_ns=0,
        )
        inline_ok = TerminalStep(
            6,
            TerminalAction("command", command=("python3", "-c", "print(1)")),
            TerminalObservation(
                "command", "ok", exit_code=0, stdout="1\n",
                logical_command=("python3", "-c", "print(1)"), environment_id="docker:abc", changed_paths=(),
            ),
            state_code=63,
            timestamp_ns=0,
        )
        wrong_env_ok = TerminalStep(
            7,
            unittest_narrow_ok.action,
            TerminalObservation(
                "command", "ok", exit_code=0, stdout="Ran 2 tests in 0.001s\nOK\n",
                logical_command=unittest_narrow_ok.action.command,
                environment_id="docker:different", changed_paths=(),
            ),
            state_code=63,
            timestamp_ns=0,
        )
        self.assertFalse(success_resolves_failure(unittest_timeout, unrelated_ok))
        self.assertFalse(success_resolves_failure(unittest_timeout, inline_ok))
        self.assertFalse(success_resolves_failure(unittest_timeout, wrong_env_ok))

        # A genuine non-timeout failure must still NOT be resolved by a narrowed run.
        real_fail = TerminalStep(
            8,
            runtests_timeout.action,
            TerminalObservation(
                "command", "error", reason=None, exit_code=1,
                logical_command=runtests_timeout.action.command,
                environment_id="docker:abc", changed_paths=(),
            ),
            state_code=39,
            timestamp_ns=0,
        )
        self.assertFalse(success_resolves_failure(real_fail, runtests_narrow_ok))


class VerifierDetectionAndFallbackTests(unittest.TestCase):
    def test_large_python_repo_with_package_json_not_misclassified_as_npm_or_unittest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "pyproject.toml").write_text("[project]\nname='bigpy'\n", encoding="utf-8")
            (ws / "package.json").write_text(json.dumps({"scripts": {"test": "eslint && karma"}}), encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "runtests.py").write_text("# custom runner\n", encoding="utf-8")
            for idx in range(20):
                (ws / "tests" / f"test_m{idx}.py").write_text("import unittest\n", encoding="utf-8")
            self.assertIsNone(detect_default_workspace_verifier(ws))
            self.assertFalse(should_fallback_to_python_unittest(ws))

            with patch("onecode.kernel.verifier.run_verifier") as mock_ver:
                res = _with_sandbox_tests({"status": "completed", "run_id": "r1"}, ws, SandboxConfig(workspace=ws))
            self.assertEqual(res["status"], "completed")
            mock_ver.assert_not_called()

    def test_custom_python_runner_config_disables_default_unittest_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests" / "conftest.py").write_text("# custom runner marker\n", encoding="utf-8")
            (ws / "tests" / "test_sample.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            self.assertIsNone(detect_default_workspace_verifier(ws))
            self.assertFalse(should_fallback_to_python_unittest(ws))

    def test_truncated_large_rust_and_go_repos_still_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "Cargo.toml").write_text("[package]\nname='bigrs'\nversion='0.1.0'\n", encoding="utf-8")
            (ws / "src").mkdir()
            (ws / "src" / "lib.rs").write_text("#[cfg(test)]\nmod t { #[test] fn ok() {} }\n", encoding="utf-8")
            for idx in range(420):
                (ws / f"asset_{idx:03d}.txt").write_text("x", encoding="utf-8")
            spec = detect_default_workspace_verifier(ws)
            assert spec is not None
            self.assertEqual(spec.id, "cargo-test")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "go.mod").write_text("module example.com/biggo\n", encoding="utf-8")
            for idx in range(420):
                (ws / f"asset_{idx:03d}.txt").write_text("x", encoding="utf-8")
            (ws / "z_test.go").write_text("package biggo\n", encoding="utf-8")
            spec = detect_default_workspace_verifier(ws)
            assert spec is not None
            self.assertEqual(spec.id, "go-test")


class MilestoneAndLargeRepoFixesTests(unittest.TestCase):
    def test_milestone_final_sees_prior_modifications_and_rejects_revert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("A = 1\n", encoding="utf-8")
            (ws / "b.py").write_text("B = 1\n", encoding="utf-8")
            plan = (
                "MILESTONES_JSON:\n```json\n"
                + json.dumps({
                    "milestones": [
                        {"id": "M1", "title": "Fix A", "target_files": ["a.py"]},
                        {"id": "M2", "title": "Verify B", "target_files": ["b.py"]},
                    ]
                })
                + "\n```"
            )
            scripted = [
                json.dumps({"action_type": "finish", "explanation": plan}),
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "A = 1", "replace_block": "A = 2"}),
                json.dumps({"action_type": "finish", "explanation": "M1 patched"}),
                json.dumps({"action_type": "finish", "explanation": "M2 verified no extra edit needed"}),
            ]
            idx = {"n": 0}

            def happy_provider(_p: str) -> str:
                out = scripted[min(idx["n"], len(scripted) - 1)]
                idx["n"] += 1
                return out

            with patch.dict(os.environ, {"ONECODE_ENABLE_MILESTONES": "1"}):
                res = run_phased_terminal_session(
                    "Fix A",
                    ws,
                    happy_provider,
                    max_turns=10,
                    plan_turns=2,
                    auto_approved_for_eval=True,
                    rollback_on_failure=True,
                )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["net_modified_files"], ["a.py"])
            self.assertEqual((ws / "a.py").read_text(encoding="utf-8"), "A = 2\n")

            # Now test net-zero revert is still rejected.
            (ws / "a.py").write_text("A = 1\n", encoding="utf-8")
            revert_scripted = [
                json.dumps({"action_type": "finish", "explanation": plan}),
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "A = 1", "replace_block": "A = 2"}),
                json.dumps({"action_type": "finish", "explanation": "M1 patched"}),
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "A = 2", "replace_block": "A = 1"}),
                json.dumps({"action_type": "finish", "explanation": "M2 reverted"}),
            ]
            ridx = {"n": 0}
            def rev_provider(_p: str) -> str:
                out = revert_scripted[min(ridx["n"], len(revert_scripted) - 1)]
                ridx["n"] += 1
                return out

            with patch.dict(os.environ, {"ONECODE_ENABLE_MILESTONES": "1"}):
                rev_res = run_phased_terminal_session(
                    "Fix A",
                    ws,
                    rev_provider,
                    max_turns=10,
                    plan_turns=2,
                    auto_approved_for_eval=True,
                    rollback_on_failure=True,
                )
            self.assertEqual(rev_res["status"], "halted")
            self.assertTrue(any(
                (s.get("observation") or {}).get("reason") == "unmodified_workspace"
                for s in rev_res["steps"]
            ))

    def test_milestone_auto_threshold_skips_three_large_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for name in ("a.py", "b.py", "c.py"):
                (ws / name).write_text("x = 1\n" * 5000, encoding="utf-8")
            milestones = (
                PlanMilestone("M1", "A", ("a.py",)),
                PlanMilestone("M2", "B", ("b.py",)),
                PlanMilestone("M3", "C", ("c.py",)),
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ONECODE_ENABLE_MILESTONES", None)
                self.assertFalse(_should_use_milestones(milestones, ws, remaining_turns=13))

    def test_reused_container_fingerprint_changes_when_workspace_recreated_at_same_path(self) -> None:
        import shutil
        from types import SimpleNamespace
        from onecode.kernel.sandbox import _expected_mount_fingerprint, run_in_reused_sandbox

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "recreated"
            ws.mkdir()
            (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
            cfg = SandboxConfig(workspace=ws, image="python:3.11-slim", memory="512m")
            fp1 = _expected_mount_fingerprint(cfg)
            fp_mem = _expected_mount_fingerprint(SandboxConfig(workspace=ws, image="python:3.11-slim", memory="1g"))
            self.assertNotEqual(fp1, fp_mem)

            shutil.rmtree(ws)
            ws.mkdir()
            (ws / "app.py").write_text("X = 2\n", encoding="utf-8")
            real_stat = os.stat
            ws_resolved = str(ws.resolve())

            def bumped_stat(path: object, *args: object, **kwargs: object) -> object:
                res = real_stat(path, *args, **kwargs)  # type: ignore[arg-type]
                if str(path) == ws_resolved:
                    return SimpleNamespace(st_dev=res.st_dev, st_ino=res.st_ino + 1, st_mode=res.st_mode)
                return res

            with patch("onecode.kernel.sandbox.os.stat", side_effect=bumped_stat):
                fp2 = _expected_mount_fingerprint(cfg)
                self.assertNotEqual(fp1, fp2)

                calls: list[list[str]] = []

                def fake_run(argv: list[str], **_kwargs: object) -> CompletedProcess[str]:
                    calls.append(list(argv))
                    if argv[:2] == ["docker", "inspect"] and len(argv) == 3:
                        return CompletedProcess(argv, 0, "exists\n", "")
                    if argv[:3] == ["docker", "inspect", "-f"] and "{{.Config.Image}}" in argv:
                        return CompletedProcess(argv, 0, "python:3.11-slim\n", "")
                    if argv[:3] == ["docker", "inspect", "-f"] and "onecode.mount_sha256" in argv[3]:
                        return CompletedProcess(argv, 0, fp1 + "\n", "")
                    if argv[:3] == ["docker", "inspect", "-f"]:
                        return CompletedProcess(argv, 0, "true\n", "")
                    return CompletedProcess(argv, 0, "ok\n", "")

                with patch("onecode.kernel.sandbox.subprocess.run", side_effect=fake_run), patch(
                    "onecode.kernel.sandbox.with_runnable_image", side_effect=lambda c: c
                ):
                    run_in_reused_sandbox(cfg, ["python3", "-V"])

            self.assertEqual(sum(item[:3] == ["docker", "rm", "-f"] for item in calls), 1)
            self.assertEqual(sum(item[:2] == ["docker", "create"] for item in calls), 1)

    def test_stat_hash_cache_racy_guard_and_docker_frame_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            mod = ws / "django" / "contrib" / "auth" / "validators.py"
            mod.parent.mkdir(parents=True)
            mod.write_text("def validate(x):\n    return x\n", encoding="utf-8")
            test_file = ws / "sympy" / "core" / "tests" / "test_basic.py"
            test_file.parent.mkdir(parents=True)
            test_file.write_text("def test_immutable():\n    assert True\n", encoding="utf-8")

            # Within the 2s racy-mtime/ctime window the cache must stay cold.
            hashes, _ = snapshot_source_observations(ws)
            self.assertIn("django/contrib/auth/validators.py", hashes)
            self.assertIsNone(cached_regular_file_sha256(mod.resolve(), ws.resolve(), mod.stat()))
            # Once clock advances past the 2s racy window, cache hits and invalidates on write.
            future_ns = time.time_ns() + 10_000_000_000
            with patch("onecode.kernel.source_observation.time.time_ns", return_value=future_ns):
                snapshot_source_observations(ws)
                self.assertEqual(
                    cached_regular_file_sha256(mod.resolve(), ws.resolve(), mod.stat()),
                    hashes["django/contrib/auth/validators.py"],
                )
                mod.write_text("def validate(x):\n    return x.strip()\n", encoding="utf-8")
                self.assertIsNone(cached_regular_file_sha256(mod.resolve(), ws.resolve(), mod.stat()))
                hashes2, _ = snapshot_source_observations(ws)
            self.assertNotEqual(hashes["django/contrib/auth/validators.py"], hashes2["django/contrib/auth/validators.py"])

            # Docker frame normalization + on-demand indexing on truncated symbol index.
            idx = WorkspaceSymbolIndex(ws, max_files=1)
            self.assertTrue(idx.truncated)
            locator = SymbolLocator(ws, index=idx)
            self.assertEqual(
                locator._normalize_frame_path("/workspace/django/contrib/auth/validators.py"),
                "django/contrib/auth/validators.py",
            )
            self.assertEqual(
                locator._normalize_frame_path("/workspace/sympy/core/tests/test_basic.py"),
                "sympy/core/tests/test_basic.py",
            )
            locs = locator.locate_fault(
                'Traceback (most recent call last):\n  File "/workspace/django/contrib/auth/validators.py", line 2, in validate\nValueError: bad\n'
            )
            self.assertTrue(any(loc.file_path == "django/contrib/auth/validators.py" for loc in locs))


if __name__ == "__main__":
    unittest.main()

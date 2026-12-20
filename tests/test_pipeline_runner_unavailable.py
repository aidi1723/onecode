"""Missing pytest in a literal pipeline cannot inherit its consumer's success."""
from __future__ import annotations

import subprocess
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_observations import is_unavailable_pytest_observation
from onecode.kernel.terminal_observations import is_substantive_execution_failure
import onecode.kernel.terminal_loop as loop
from onecode.kernel import execution_state_policy as state_policy
from onecode.kernel.verifier import VerifierSpec


def observation(script="pytest -q | head -n 20", *, shell="/bin/sh", option="-c", **overrides):
    return {
        "action_type": "command", "command": (shell, option, script),
        "status": "ok", "exit_code": 0, "reason": None, "stdout": "",
        "stderr": f"{shell}: 1: pytest: not found\n", "changed_paths": (),
        "content_changes": {}, **overrides,
    }


class PipelineRunnerUnavailableTests(unittest.TestCase):
    def test_exit_zero_consumer_does_not_hide_missing_pytest(self):
        self.assertTrue(is_unavailable_pytest_observation(observation()))

    def test_python_module_missing_before_cat_is_unavailable(self):
        self.assertTrue(is_unavailable_pytest_observation(observation(
            "python3 -I -m pytest tests/test_contract.py -q | cat",
            stderr="/usr/bin/python3: No module named pytest\n")))

    def test_known_shells_and_safe_consumers(self):
        for shell, diagnostic in (
            ("sh", "sh: 1: pytest: not found"),
            ("/bin/sh", "/bin/sh: pytest: command not found"),
            ("/usr/bin/sh", "/usr/bin/sh: 1: pytest: not found"),
            ("bash", "bash: line 1: pytest: command not found"),
            ("/bin/bash", "/bin/bash: line 1: pytest: command not found"),
            ("/usr/bin/bash", "/usr/bin/bash: line 1: pytest: command not found"),
        ):
            for suffix in ("head", "head -n 20", "head -20", "head -n20", "tail -c 200",
                           "tail --lines=10", "head --bytes 90", "cat", "/usr/bin/head -n 5"):
                with self.subTest(shell=shell, suffix=suffix):
                    self.assertTrue(is_unavailable_pytest_observation(observation(
                        f"pytest 'tests/test contract.py' -k 'one or two' | {suffix}",
                        shell=shell, option="-lc", stderr=diagnostic)))

    def test_classified_pipeline_remains_recognizable_for_history(self):
        self.assertTrue(is_unavailable_pytest_observation(observation(
            status="error", reason="test_runner_unavailable")))

    def test_nonzero_pipeline_startup_failure_remains_unavailable(self):
        for code in (1, 127):
            with self.subTest(code=code):
                self.assertTrue(is_unavailable_pytest_observation(observation(status="error", exit_code=code)))

    def test_real_shell_missing_executable_pipeline_has_zero_exit(self):
        # No model/network call: an impossible absolute pytest path makes startup fail.
        script = "/__onecode_absent_runner_fixture__/pytest -q | /bin/cat"
        process = subprocess.run(("/bin/sh", "-c", script), capture_output=True, text=True, timeout=5)
        self.assertEqual(process.returncode, 0)
        self.assertTrue(is_unavailable_pytest_observation(observation(
            script, exit_code=process.returncode, stdout=process.stdout, stderr=process.stderr)))

    def test_complex_shell_or_nonliteral_runner_is_never_reclassified(self):
        scripts = (
            "echo 'pytest: not found' | head", "printf 'No module named pytest' | cat",
            "python3 -c 'print(1)' | head", "pytest -q 2>&1 | head", "pytest -q | head > output.txt",
            "pytest -q | tee output.txt", "pytest -q | cat output.txt", "pytest -q | head -n 10 output.txt",
            "pytest -q | head; echo done", "pytest -q | head && true", "pytest -q | head || true",
            "pytest -q | head | cat", "pytest $(echo tests) | head", "pytest `echo tests` | head",
            "pytest $TESTS | head", "pytest tests/*.py | head", "pytest -q | head # trailing",
            "pytest -q\n| head", "pytest -q | head -n +10", "pytest -q | tail -f",
            "pytest -q | head -n 0", "pytest -q | tail -c0", "pytest -q | head --lines=0",
            "pytest -q | /tmp/head", "env pytest -q | head", "X=1 pytest -q | cat",
            "! pytest -q | head", "(pytest -q) | cat", "pytest -q | cat < input.txt",
        )
        for script in scripts:
            with self.subTest(script=script):
                self.assertFalse(is_unavailable_pytest_observation(observation(script)))

    def test_unknown_shell_and_extra_shell_arguments_are_rejected(self):
        for command in (("zsh", "-c", "pytest | head"), ("/tmp/bash", "-c", "pytest | head"),
                        ("bash", "-o", "pipefail", "-c", "pytest | head"),
                        ("sh", "-c", "pytest | head", "custom-name"),
                        ("sh", "-ec", "pytest | head")):
            with self.subTest(command=command):
                self.assertFalse(is_unavailable_pytest_observation(observation(command=command)))

    def test_diagnostic_must_be_exact_stderr_for_requested_missing_runner(self):
        diagnostics = (
            "pytest: not found", "sh: 1: head: not found", "sh: 1: python3: not found",
            "sh: 1: pytest_helpers: not found", "sh: 2: pytest: not found", "zsh: pytest: command not found",
            "sh: 1: pytest: permission denied", "AssertionError: sh: 1: pytest: not found",
            "sh: 1: pytest: not found\n1 failed", "Traceback\nNo module named pytest",
            "sh: 1: pytest: not found\nsh: 1: cat: not found",
        )
        for stderr in diagnostics:
            with self.subTest(stderr=stderr):
                self.assertFalse(is_unavailable_pytest_observation(observation(stderr=stderr)))
        self.assertFalse(is_unavailable_pytest_observation(observation(stderr="", stdout="sh: 1: pytest: not found")))

    def test_any_stdout_or_mixed_python_stderr_prevents_startup_only_claim(self):
        for stdout in ("1 passed", "1 failed", "AssertionError", "startup banner"):
            with self.subTest(stdout=stdout):
                self.assertFalse(is_unavailable_pytest_observation(observation(stdout=stdout)))
        for stderr in ("No module named pytest_helpers", "No module named pytest\nAssertionError",
                       "No module named pytest\nhead: invalid option", "ImportError: No module named pytest",
                       "No module named pytest"):
            with self.subTest(stderr=stderr):
                self.assertFalse(is_unavailable_pytest_observation(observation(
                    "python3 -m pytest | head", stderr=stderr)))

    def test_guard_denials_and_nonstartup_exit_codes_are_not_reclassified(self):
        for reason in ("sandbox_required", "scope_violation", "preset_test_immutable", "command_execution_error"):
            with self.subTest(reason=reason):
                self.assertFalse(is_unavailable_pytest_observation(observation(status="error", reason=reason)))
        for status in ("blocked", "halted", "denied"):
            with self.subTest(status=status):
                self.assertFalse(is_unavailable_pytest_observation(observation(status=status)))
        for code in (None, False, 2, 126, 137):
            with self.subTest(code=code):
                self.assertFalse(is_unavailable_pytest_observation(observation(exit_code=code)))

    def test_mutation_or_unmeasured_effects_are_not_reclassified(self):
        changes = {"app.py": {"before_sha256": "before", "after_sha256": "after"}}
        cases = ({"changed_paths": ("app.py",)}, {"changed_paths": None},
                 {"content_changes": changes},
                 {"changed_paths": ("app.py",), "content_changes": changes,
                  "hard_gate_rollback": {"triggered": True, "restored_files": ["app.py"]}})
        for fields in cases:
            with self.subTest(fields=fields):
                self.assertFalse(is_unavailable_pytest_observation(observation(**fields)))

    def test_legacy_direct_pytest_reason_none_contract_is_preserved(self):
        direct = observation(command=("python3", "-m", "pytest", "-q"), status="error", exit_code=1,
                             stderr="/env/python3: No module named pytest", stdout="startup banner")
        self.assertTrue(is_unavailable_pytest_observation(direct))
        self.assertIsNone(direct["reason"])
        self.assertFalse(is_unavailable_pytest_observation({**direct, "status": "ok", "exit_code": 0}))


class PipelineRunnerIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        (self.workspace / "app.py").write_text("VALUE = 1\n")
        environment = patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_GOVERNANCE_MODE": "off"})
        environment.start()
        self.addCleanup(environment.stop)
        self.session = loop.TerminalSession(self.workspace, "Verify", require_modification=False,
                                            hard_gate_rollback=False, auto_approved_for_eval=True)
        self.command = ("/bin/sh", "-c", "pytest -q | head -n 20")
        self.missing = {"returncode": 0, "stdout": "", "stderr": "/bin/sh: 1: pytest: not found\n"}

    def test_pipeline_is_nonok_recoverable_and_executes_only_once(self):
        with patch.object(loop, "_invoke_run_command_tool", return_value=self.missing) as invoke:
            result = self.session.execute_action(loop.TerminalAction("command", command=self.command))
        self.assertEqual((result.status, result.reason, result.exit_code), ("error", "test_runner_unavailable", 0))
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, self.missing["stderr"])
        self.assertEqual(result.logical_command, self.command)
        self.assertEqual(result.executed_command, self.command)
        self.assertEqual(invoke.call_count, 1)
        self.assertIn("pytest", self.session.unavailable_runners)
        self.assertFalse(is_substantive_execution_failure(self.session.steps[-1]))
        category = self.session.steps[-1].evidence["outcome_classification"]
        self.assertTrue(category["step_recoverable"])
        self.assertFalse(category["unmapped_reason"])
        self.assertEqual(category["session_action"], "continue")
        self.assertFalse(self.session.target_verification_passed())

    def test_pipeline_cannot_issue_declared_target_receipt(self):
        self.session.verifier_spec = VerifierSpec("target", list(self.command), ".", 1000)
        with patch.object(loop, "_invoke_run_command_tool", return_value=self.missing):
            self.session.execute_action(loop.TerminalAction("command", command=self.command))
        self.assertFalse(self.session.target_verification_passed())
        self.assertIsNone(self.session._target_verification)

    def test_mutation_is_measured_before_pipeline_environment_classification(self):
        def mutate(*args, **kwargs):
            (self.workspace / "app.py").write_text("VALUE = 2\n")
            return self.missing
        with patch.object(loop, "_invoke_run_command_tool", side_effect=mutate):
            result = self.session.execute_action(loop.TerminalAction("command", command=self.command))
        self.assertEqual(result.changed_paths, ("app.py",))
        self.assertIsNone(result.reason)
        self.assertNotIn("pytest", self.session.unavailable_runners)

    def test_test_tamper_still_wins_over_missing_runner_diagnostic(self):
        tests = self.workspace / "tests"
        tests.mkdir()
        target = tests / "test_app.py"
        target.write_text("VALUE = 1\n")
        self.session = loop.TerminalSession(self.workspace, "Verify", auto_approved_for_eval=True)
        def mutate(*args, **kwargs):
            target.write_text("VALUE = 2\n")
            return self.missing
        with patch.object(loop, "_invoke_run_command_tool", side_effect=mutate):
            result = self.session.execute_action(loop.TerminalAction("command", command=self.command))
        self.assertEqual(result.reason, "preset_test_immutable")
        self.assertNotIn("pytest", self.session.unavailable_runners)
        self.assertEqual(target.read_text(), "VALUE = 1\n")

    def test_tool_guard_denial_is_not_overwritten_by_pipeline_diagnostic(self):
        denied = {**self.missing, "reason": "scope_violation", "status": "blocked"}
        with patch.object(loop, "_invoke_run_command_tool", return_value=denied):
            result = self.session.execute_action(loop.TerminalAction("command", command=self.command))
        self.assertNotEqual(result.reason, "test_runner_unavailable")
        self.assertNotIn("pytest", self.session.unavailable_runners)

    def test_output_feedback_reasons_share_parse_failure_taxonomy_without_table_changes(self):
        expected = loop._classify_terminal_outcome_fail_closed("error", "parse_failure")
        for reason in ("output_truncated", "output_missing_content", "output_incomplete"):
            with self.subTest(reason=reason):
                actual = loop._classify_terminal_outcome_fail_closed("error", reason)
                self.assertEqual({k: v for k, v in actual.items() if k != "reason"},
                                 {k: v for k, v in expected.items() if k != "reason"})
        self.assertEqual(state_policy.transition_table_digest(),
                         "f970927485cf5859957378295b2e681c2a849fce228c35fc8cc0ab1c1f43f3dc")


if __name__ == "__main__":
    unittest.main()

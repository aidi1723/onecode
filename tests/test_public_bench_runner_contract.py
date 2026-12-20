"""Preserve requested verification scope and evidence when a runner is unavailable."""
from __future__ import annotations

from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from onecode.kernel.execution_scope import ExecutionScope
import onecode.kernel.terminal_loop as loop
from onecode.kernel.verifier import guarded_unittest_command


class RecordingTool:
    """Supply deterministic runner failures without depending on installed pytest."""

    def __init__(self, first_result: dict[str, object] | Exception) -> None:
        self.first_result = first_result
        self.calls: list[tuple[tuple[str, ...], Path, bool]] = []

    def execute(self, params, workspace, *, read_only_workspace=False):
        self.calls.append((tuple(params["argv"]), workspace, read_only_workspace))
        if len(self.calls) == 1:
            if isinstance(self.first_result, Exception):
                raise self.first_result
            return self.first_result
        return {"returncode": 0, "stdout": "", "stderr": "Ran 1 test\nOK\n"}


class PublicBenchRunnerContractTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        tests = self.workspace / "tests"
        tests.mkdir()
        for name in ("test_a.py", "test_b.py"):
            (tests / name).write_text("def test_example():\n    assert True\n", encoding="utf-8")
        self.session = SimpleNamespace(
            workspace=self.workspace,
            execution_scope=ExecutionScope.READ_ONLY,
            unavailable_runners=set(),
            rule_telemetry={},
        )
        self.missing = {
            "returncode": 1,
            "stdout": "original pytest startup output\n",
            "stderr": "/env/python: No module named pytest\n",
            "attempt_marker": "original-only",
        }

    def test_missing_pytest_preserves_result_and_full_requested_scope(self) -> None:
        commands = (
            ("pytest", "tests/test_a.py::Case::test_a", "-k", "test_a"),
            ("python3", "-m", "pytest", "tests/test_a.py", "tests/test_b.py"),
            ("pytest", "tests/subdir", "-m", "slow", "--maxfail=1"),
        )
        for command in commands:
            with self.subTest(command=command):
                self.session.unavailable_runners.clear()
                tool = RecordingTool(self.missing)
                result, banner = loop._run_command_with_runner_adaptation(self.session, tool, command)
                self.assertEqual(result, {
                    **self.missing, "logical_command": command, "executed_command": command,
                })
                self.assertEqual([call[0] for call in tool.calls], [command])
                self.assertFalse(self.session.unavailable_runners)
                self.assertIn("unavailable", banner)
                self.assertIn("explicit", banner.lower())
                self.assertNotIn("automatically ran", banner)
                self.assertNotIn("Ran 1 test", result["stderr"])

    def test_original_execution_metadata_and_extra_fields_survive(self) -> None:
        command = ("python3", "-m", "pytest", "tests/test_a.py::test_example", "-q")
        original = {
            **self.missing,
            "logical_command": command,
            "executed_command": ("/isolated/python3", "-m", "pytest", *command[3:]),
            "sandbox_execution": {"backend": "test-sandbox", "attempt": 1},
        }
        tool = object()
        with patch.object(loop, "_invoke_run_command_tool", return_value=original) as invoke:
            result, _ = loop._run_command_with_runner_adaptation(self.session, tool, command)
        self.assertEqual(result, original)
        invoke.assert_called_once_with(tool, command, self.workspace, read_only=True)

    def test_remembered_unavailable_runner_does_not_rewrite_next_request(self) -> None:
        self.session.unavailable_runners.add("pytest")
        command = ("pytest", "tests/test_b.py::test_example", "-k", "example")
        tool = RecordingTool(self.missing)
        result, banner = loop._run_command_with_runner_adaptation(self.session, tool, command)
        self.assertEqual(result["returncode"], 1)
        self.assertEqual(result["logical_command"], command)
        self.assertEqual(result["executed_command"], command)
        self.assertEqual([call[0] for call in tool.calls], [command])
        self.assertIn("explicit", banner.lower())

    def test_missing_executable_keeps_failed_request_and_exception(self) -> None:
        command = ("pytest", "tests/test_a.py", "tests/test_b.py", "-q")
        error = FileNotFoundError(2, "No such file or directory", "pytest")
        tool = RecordingTool(error)
        result, banner = loop._run_command_with_runner_adaptation(self.session, tool, command)
        self.assertEqual(result, {
            "returncode": 127, "stdout": "", "stderr": str(error),
            "logical_command": command, "executed_command": command,
        })
        self.assertEqual(len(tool.calls), 1)
        self.assertFalse(self.session.unavailable_runners)
        self.assertIn("unavailable", banner)

    def test_unrelated_missing_executable_is_not_reclassified(self) -> None:
        error = FileNotFoundError(2, "No such file or directory", "python3")
        tool = RecordingTool(error)
        with self.assertRaises(FileNotFoundError) as caught:
            loop._run_command_with_runner_adaptation(
                self.session, tool, ("python3", "-m", "pytest", "-q"),
            )
        self.assertIs(caught.exception, error)
        self.assertFalse(self.session.unavailable_runners)
        self.assertEqual(len(tool.calls), 1)

    def test_sandbox_denial_is_preserved_even_with_runner_memory(self) -> None:
        command = ("pytest", "tests/test_a.py", "-q")
        denial = {"returncode": 126, "stdout": "pytest: not found", "stderr": "sandbox_required"}
        for unavailable in (set(), {"pytest"}):
            with self.subTest(unavailable=unavailable):
                self.session.unavailable_runners = unavailable.copy()
                tool = RecordingTool(denial)
                result, banner = loop._run_command_with_runner_adaptation(self.session, tool, command)
                self.assertEqual(result, {**denial, "logical_command": command, "executed_command": command})
                self.assertEqual(self.session.unavailable_runners, unavailable)
                self.assertEqual(banner, "")
                self.assertEqual([call[0] for call in tool.calls], [command])

    def test_ordinary_pytest_results_are_not_adapted(self) -> None:
        command = ("pytest", "tests/test_a.py", "-q")
        for returncode, stdout in ((0, "1 passed"), (1, "1 failed"), (5, "no tests ran")):
            with self.subTest(returncode=returncode):
                original = {"returncode": returncode, "stdout": stdout, "stderr": ""}
                tool = RecordingTool(original)
                result, banner = loop._run_command_with_runner_adaptation(self.session, tool, command)
                self.assertEqual(result, {**original, "logical_command": command, "executed_command": command})
                self.assertEqual(banner, "")
                self.assertFalse(self.session.unavailable_runners)
                self.assertEqual(len(tool.calls), 1)

    def test_missing_runner_guidance_does_not_infer_unittest_compatibility(self) -> None:
        session = loop.TerminalSession(self.workspace, "Verify scoped tests", approval_mode="scoped_auto")
        session.unavailable_runners.add("pytest")
        prompt = session.render_turn_prompt(include_fault_hints=False)
        rule = next(line for line in prompt.splitlines() if line.startswith("- Verification:"))
        example = next(line for line in prompt.splitlines() if line.startswith("1. Command:"))
        with self.subTest(section="verification rule"):
            self.assertIn("explicit", rule.lower())
            self.assertIn("scope", rule.lower())
            self.assertNotIn("unittest", rule)
        with self.subTest(section="command example"):
            self.assertNotIn('"unittest"', example)
            self.assertNotIn('"pytest"', example)

    def test_execute_action_keeps_missing_runner_failure_and_requested_scope(self) -> None:
        session = loop.TerminalSession(self.workspace, "Verify scoped tests", approval_mode="scoped_auto")
        command = ("python3", "-m", "pytest", "tests/test_a.py::test_example", "-k", "example")
        original = {**self.missing, "logical_command": command, "executed_command": command}
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}), patch.object(
            loop, "_invoke_run_command_tool", return_value=original,
        ) as invoke:
            observation = session.execute_action(loop.TerminalAction("command", command=command))
        self.assertEqual(observation.status, "error")
        self.assertEqual(observation.exit_code, self.missing["returncode"])
        self.assertEqual(observation.stderr, self.missing["stderr"])
        self.assertIn(self.missing["stdout"], observation.stdout)
        self.assertEqual(observation.logical_command, command)
        self.assertEqual(observation.executed_command, command)
        self.assertIn("pytest", session.unavailable_runners)
        self.assertFalse(session.target_verification_passed())
        self.assertEqual(invoke.call_count, 1)

    def test_explicit_unittest_still_uses_guarded_execution(self) -> None:
        self.session.unavailable_runners.add("pytest")
        command = ("python3", "-m", "unittest", "tests.test_a", "-v")
        original = {"returncode": 0, "stdout": "", "stderr": "Ran 1 test\nOK\n"}
        tool = RecordingTool(original)
        result, banner = loop._run_command_with_runner_adaptation(self.session, tool, command)
        guarded = tuple(guarded_unittest_command(list(command)))
        self.assertEqual(result, {**original, "logical_command": command, "executed_command": guarded})
        self.assertEqual(tool.calls, [(guarded, self.workspace, True)])
        self.assertEqual(banner, "")

    def test_unavailable_runner_keeps_read_only_execution_scope(self) -> None:
        command = ("pytest", "-q")
        tool = RecordingTool(self.missing)
        loop._run_command_with_runner_adaptation(self.session, tool, command)
        self.assertEqual(tool.calls, [(command, self.workspace, True)])


if __name__ == "__main__":
    unittest.main()

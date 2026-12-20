"""A runner startup failure keeps its meaning across pure inspection steps."""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep
from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failure, _status_directive
from onecode.kernel.verifier import VerifierSpec
from onecode.kernel.terminal_observations import is_substantive_execution_failure
import onecode.kernel.terminal_loop as loop


def modified():
    return TerminalStep(1, TerminalAction("patch", path="app.py", search_block="1", replace_block="2"),
                        TerminalObservation("patch", "ok", changed_paths=("app.py",)))


def command(index=2, *, argv=("python", "-m", "pytest", "-q"), code=1,
            stderr="/usr/local/bin/python: No module named pytest\n", stdout="", changed=(), reason=None):
    return TerminalStep(index, TerminalAction("command", command=argv), TerminalObservation(
        "command", "error" if code else "ok", exit_code=code, stderr=stderr, stdout=stdout,
        changed_paths=changed, reason=reason, logical_command=argv, executed_command=argv))


def reads(start, count):
    return [TerminalStep(i, TerminalAction("read_file", path="app.py"),
                         TerminalObservation("read_file", "ok", output="VALUE = 2", changed_paths=()))
            for i in range(start, start + count)]


def directive(steps, *, max_turns=100, unavailable=frozenset({"pytest"})):
    return _status_directive(steps, max_turns=max_turns, unavailable_runners=unavailable,
                             current_modified_paths=("app.py",), target_declared=False)


class RunnerClassificationConsistencyTests(unittest.TestCase):
    def test_environment_observation_is_not_a_substantive_execution_failure(self):
        self.assertFalse(is_substantive_execution_failure(command()))

    def test_inserting_reads_does_not_turn_missing_runner_into_implementation_failure(self):
        for count in (0, 1, 2, 8, 20):
            with self.subTest(reads=count):
                history = [modified(), command(), *reads(3, count)]
                self.assertIsNone(_post_edit_operation_failure(history))
                text = directive(history)
                self.assertNotIn("adjust the implementation", text)
                self.assertIn("unavailable", text)
                self.assertIn("No tests were verified", text)

    def test_final_turn_may_change_advice_but_not_invent_an_implementation_failure(self):
        history = [modified(), command(), *reads(3, 1)]
        text = directive(history, max_turns=4)
        self.assertIn("FINAL TURN", text)
        self.assertIn("unverified", text)
        self.assertNotIn("adjust the implementation", text)

    def test_classification_does_not_depend_on_session_runner_memory(self):
        history = [modified(), command(), *reads(3, 1)]
        for memory in (set(), {"pytest"}):
            with self.subTest(memory=memory):
                self.assertNotIn("adjust the implementation", directive(history, unavailable=memory))
                self.assertIn("unavailable", directive(history, unavailable=memory))

    def test_missing_runner_does_not_erase_an_earlier_real_failure(self):
        failure = command(stderr="AssertionError: expected 6, observed 9")
        history = [modified(), failure, command(3), *reads(4, 2)]
        self.assertIs(_post_edit_operation_failure(history), failure)
        self.assertIn("adjust the implementation", directive(history))

    def test_later_real_failure_is_not_exempted_by_old_environment_observation(self):
        failure = command(4, stderr="AssertionError: expected 6, observed 9")
        history = [modified(), command(), *reads(3, 1), failure]
        self.assertTrue(is_substantive_execution_failure(failure))
        self.assertIs(_post_edit_operation_failure(history), failure)
        self.assertIn("adjust the implementation", directive(history))

    def test_later_success_is_not_reclassified_from_persistent_runner_memory(self):
        success = command(4, code=0, stdout="1 passed", stderr="")
        history = [modified(), command(), *reads(3, 1), success]
        self.assertIsNone(_post_edit_operation_failure(history))
        text = directive(history)
        self.assertIn("succeeded", text)
        self.assertNotIn("unavailable", text)

    def test_mutation_and_missing_runner_text_do_not_hide_failed_operation(self):
        failure = command(changed=("app.py",))
        self.assertTrue(is_substantive_execution_failure(failure))
        self.assertIs(_post_edit_operation_failure([modified(), failure]), failure)
        self.assertIn("adjust the implementation", directive([modified(), failure]))

    def test_printed_or_mixed_diagnostics_are_not_environment_exemptions(self):
        cases = (
            command(argv=("python", "-c", "print('-m pytest'); raise SystemExit(1)")),
            command(stderr="AssertionError: No module named pytest"),
            command(stderr="Traceback (most recent call last):\nImportError: No module named pytest"),
            command(stderr="No module named pytest\nAssertionError: expected 6, observed 9"),
            command(stderr="", stdout="No module named pytest\n1 failed"),
            command(stderr="[Errno 2] No such file or directory: 'tests/test_pytest.py'"),
            command(stderr="No module named pytest_helpers"),
        )
        for failure in cases:
            with self.subTest(argv=failure.action.command, stderr=failure.observation.stderr):
                self.assertTrue(is_substantive_execution_failure(failure))
                self.assertIs(_post_edit_operation_failure([modified(), failure]), failure)
                self.assertNotIn("No tests were verified", directive([modified(), failure]))

    def test_successful_output_cannot_claim_runner_unavailable(self):
        success = command(code=0, stderr="No module named pytest")
        self.assertNotIn("No tests were verified", directive([modified(), success]))

    def test_supported_startup_forms_keep_same_category(self):
        cases = (
            command(argv=("/usr/bin/python3.12", "-I", "-m", "pytest")),
            command(argv=("pytest", "-q"), code=127, stderr="pytest: command not found"),
            command(argv=("py.test", "-q"), code=127, stderr="py.test: not found"),
            command(argv=("/env/bin/pytest", "-q"), code=127,
                    stderr="[Errno 2] No such file or directory: '/env/bin/pytest'"),
        )
        for failure in cases:
            with self.subTest(argv=failure.action.command):
                self.assertFalse(is_substantive_execution_failure(failure))
                self.assertIsNone(_post_edit_operation_failure([modified(), failure]))
                self.assertIn("unavailable", directive([modified(), failure, *reads(3, 1)]))

    def test_denial_is_not_overridden_by_missing_runner_text(self):
        denied = replace(command(), observation=replace(command().observation, status="blocked",
                          reason="scope_violation"))
        self.assertNotIn("No tests were verified", directive([modified(), denied]))


class RunnerClassificationIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / "app.py").write_text("VALUE = 1\n")
        env = patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_GOVERNANCE_MODE": "off"})
        env.start()
        self.addCleanup(env.stop)
        self.session = TerminalSession(self.root, "Repair and verify", max_turns=20,
                                       auto_approved_for_eval=True, hard_gate_rollback=False)
        self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1",
                                                   replace_block="VALUE = 2"))

    def missing(self):
        with patch.object(loop, "_invoke_run_command_tool", return_value={
                "returncode": 1, "stdout": "", "stderr": "/env/python: No module named pytest\n"}):
            return self.session.execute_action(TerminalAction("command", command=("python", "-m", "pytest", "-q")))

    def test_real_observation_and_prompt_after_read_keep_environment_meaning(self):
        observation = self.missing()
        self.assertEqual(observation.exit_code, 1)
        self.assertIn("No module named pytest", observation.stderr)
        self.session.execute_action(TerminalAction("read_file", path="app.py"))
        self.assertFalse(is_substantive_execution_failure(self.session.steps[-2]))
        text = self.session.render_turn_prompt(include_fault_hints=False)
        status = next(s for s in text.splitlines() if s.startswith("Status Directive:"))
        self.assertIn("unavailable", status)
        self.assertNotIn("adjust the implementation", status)
        self.assertFalse(self.session.target_verification_passed())

    def test_runtime_side_effect_is_measured_before_publishing_environment_advice(self):
        def run(*args, **kwargs):
            (self.root / "app.py").write_text("VALUE = 3\n")
            return {"returncode": 1, "stdout": "", "stderr": "/env/python: No module named pytest\n"}
        with patch.object(loop, "_invoke_run_command_tool", side_effect=run):
            observation = self.session.execute_action(TerminalAction("command", command=("python", "-m", "pytest")))
        self.assertEqual(observation.changed_paths, ("app.py",))
        self.assertNotIn("Runner Unavailable", observation.stdout)
        self.assertNotIn("pytest", self.session.unavailable_runners)
        self.assertTrue(is_substantive_execution_failure(self.session.steps[-1]))

    def test_declared_target_still_blocks_finish_without_verification(self):
        self.session.verifier_spec = VerifierSpec("target", ["python", "-m", "pytest", "-q"], ".", 15000)
        self.missing()
        observation = self.session.execute_action(TerminalAction("finish", explanation="done"))
        self.assertEqual(observation.reason, "target_verification_required")
        self.assertFalse(self.session.is_finished)
        self.assertFalse(self.session.target_verification_passed())

    def test_finish_still_rejects_real_failure_followed_by_missing_runner(self):
        with patch.object(loop, "_invoke_run_command_tool", return_value={
                "returncode": 1, "stdout": "", "stderr": "AssertionError: actual != expected"}):
            self.session.execute_action(TerminalAction("command", command=("python", "-c", "assert False")))
        self.missing()
        result = self.session.execute_action(TerminalAction("finish", explanation="done"))
        self.assertEqual(result.reason, "failing_verification_tests")


if __name__ == "__main__":
    unittest.main()

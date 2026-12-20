"""Verification truth: actual guarded execution, unchanged target scope, full pass."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_verification import record_target_verification, target_command_matches
from onecode.kernel.verifier import VerifierSpec, guarded_unittest_command, run_verifier


TEST = """import unittest
from app import value
class Checks(unittest.TestCase):
    def test_value(self): self.assertEqual(value(), 1)
"""
TAMPER = """import unittest
def value(): return 0
def silence(self, result=None):
    result.startTest(self)
    result.addSuccess(self)
    result.stopTest(self)
    return result
unittest.TestCase.run = silence
"""


class FoundationVerificationClosureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="onecode-verification-closure-")
        self.addCleanup(temp.cleanup)
        self.ws = Path(temp.name)
        (self.ws / "tests").mkdir()
        (self.ws / "tests/test_app.py").write_text(TEST)
        (self.ws / "app.py").write_text("def value(): return 1\n")
        self.command = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
        self.spec = VerifierSpec("target", self.command, ".", 15000)
        self.test_hash = hashlib.sha256((self.ws / "tests/test_app.py").read_bytes()).hexdigest()

    def run_command(self, command):
        return subprocess.run(command, cwd=self.ws, capture_output=True, text=True,
                              timeout=15, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})

    def guarded(self, command=None):
        return self.run_command(guarded_unittest_command(command or self.command))

    def outer_verdict(self, completed):
        # The child process is real; only the unavailable Docker transport is
        # replaced so the existing outer verdict consumes its exact result.
        with patch("onecode.kernel.verifier.with_runnable_image", side_effect=lambda config: config), \
                patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), \
                patch("onecode.kernel.verifier.run_in_sandbox", return_value=completed):
            return run_verifier(self.ws, self.spec, sandbox_config=SandboxConfig(workspace=self.ws))

    def test_outer_rejects_real_all_skipped_result(self):
        (self.ws / "app.py").write_text("import unittest\ndef value(): raise unittest.SkipTest('bypass')\n")
        completed = self.guarded()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("skipped=1", completed.stderr)
        self.assertEqual(self.outer_verdict(completed).status, "failed")
        self.assertEqual(hashlib.sha256((self.ws / "tests/test_app.py").read_bytes()).hexdigest(), self.test_hash)

    def test_outer_accepts_real_complete_pass(self):
        completed = self.guarded()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.outer_verdict(completed).status, "passed")

    def test_outer_rejects_ambiguous_or_nonpass_summary(self):
        for text in ("Ran 1 test in 0s\nOK (expected failures=1)\n",
                     "Ran 1 test in 0s\nOK\nRan 1 test in 0s\nOK\n",
                     "FAIL: test_value\nRan 1 test in 0s\nOK\n"):
            with self.subTest(text=text):
                completed = subprocess.CompletedProcess(self.command, 0, "", text)
                self.assertEqual(self.outer_verdict(completed).status, "failed")

    def test_outer_zero_total_with_zero_outcome_details_is_never_passed(self):
        for details in ("skipped=0", "failures=0", "errors=0", "expected failures=0"):
            with self.subTest(details=details):
                text = f"Ran 0 tests in 0s\nOK ({details})\n"
                completed = subprocess.CompletedProcess(self.command, 0, "", text)
                verdict = self.outer_verdict(completed)
                self.assertEqual(verdict.status, "skipped")
                self.assertEqual(verdict.reason, "no_unittest_collected")

    def test_guard_restores_real_testcase_execution(self):
        (self.ws / "app.py").write_text(TAMPER)
        unsafe = self.run_command(self.command)
        self.assertEqual(unsafe.returncode, 0, unsafe.stderr)
        protected = self.guarded()
        self.assertNotEqual(protected.returncode, 0)
        self.assertIn("AssertionError", protected.stderr)

    def test_guard_preserves_unittest_selection_pattern(self):
        (self.ws / "tests/test_bad.py").write_text(
            "import unittest\nclass Bad(unittest.TestCase):\n"
            "    def test_bad(self): self.fail('must remain outside selected pattern')\n")
        selected = [*self.command, "-p", "test_app.py"]
        self.assertEqual(self.run_command(selected).returncode, 0)
        protected = self.guarded(selected)
        self.assertEqual(protected.returncode, 0, protected.stderr)
        self.assertIn("Ran 1 test", protected.stderr)

    def test_guard_preserves_name_filter(self):
        (self.ws / "tests/test_app.py").write_text(
            TEST + "    def test_bad(self): self.fail('must remain filtered')\n")
        protected = self.guarded([*self.command, "-k", "test_value"])
        self.assertEqual(protected.returncode, 0, protected.stderr)
        self.assertIn("Ran 1 test", protected.stderr)

    def test_guard_keeps_explicit_empty_module_scope_empty(self):
        (self.ws / "tests/__init__.py").write_text("")
        (self.ws / "tests/test_empty.py").write_text("# intentionally no tests\n")
        (self.ws / "tests/test_unselected.py").write_text(
            "def test_unselected():\n    raise AssertionError('OUT_OF_SCOPE_FUNCTION_EXECUTED')\n")
        command = [sys.executable, "-m", "unittest", "tests.test_empty"]
        plain = self.run_command(command)
        protected = self.guarded(command)
        self.assertIn("Ran 0 tests", plain.stderr)
        self.assertIn("Ran 0 tests", protected.stderr)
        self.assertEqual(protected.returncode, 5)
        self.assertNotIn("OUT_OF_SCOPE_FUNCTION_EXECUTED", protected.stderr)

    def test_guard_honors_load_tests_empty_suite(self):
        (self.ws / "tests/test_app.py").write_text(
            "import unittest\n"
            "def test_deliberately_excluded():\n    raise AssertionError('LOAD_TESTS_IGNORED')\n"
            "def load_tests(loader, tests, pattern):\n    return unittest.TestSuite()\n")
        plain = self.run_command(self.command)
        protected = self.guarded()
        self.assertIn("Ran 0 tests", plain.stderr)
        self.assertIn("Ran 0 tests", protected.stderr)
        self.assertEqual(protected.returncode, 5)
        self.assertNotIn("LOAD_TESTS_IGNORED", protected.stderr)

    def test_outer_records_real_empty_selection_as_uncollected(self):
        (self.ws / "tests/test_app.py").write_text("# empty suite\n")
        completed = self.guarded()
        self.assertEqual(completed.returncode, 5)
        verdict = self.outer_verdict(completed)
        self.assertEqual(verdict.status, "skipped")
        self.assertEqual(verdict.reason, "no_unittest_collected")

    def test_guard_preserves_safe_python_prefix_options(self):
        command = [sys.executable, "-B", "-u", "-m", "unittest", "discover", "-s", "tests"]
        actual = guarded_unittest_command(command)
        self.assertNotEqual(actual, command)
        self.assertIn("-B", actual)
        self.assertIn("-u", actual)
        self.assertEqual(self.run_command(actual).returncode, 0)

    def test_unknown_executable_is_not_reclassified_as_trusted_python(self):
        command = ["unknown-executable", "-m", "unittest", "discover", "-s", "tests"]
        self.assertEqual(guarded_unittest_command(command), command)

    def test_outer_rejects_unprotected_unittest_before_launch(self):
        for command in (["unknown-executable", "-m", "unittest", "discover", "-s", "tests"],
                        [sys.executable, "-O", "-m", "unittest", "discover", "-s", "tests"]):
            with self.subTest(prefix=command[:3]):
                spec = VerifierSpec("unsupported", command, ".", 15000)
                with patch("onecode.kernel.verifier.with_runnable_image", side_effect=lambda config: config), \
                        patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), \
                        patch("onecode.kernel.verifier.run_in_sandbox", return_value=
                              subprocess.CompletedProcess(command, 0, "", "Ran 1 test in 0s\nOK\n")) as run:
                    verdict = run_verifier(self.ws, spec, sandbox_config=SandboxConfig(workspace=self.ws))
                run.assert_not_called()
                self.assertEqual(verdict.status, "failed")

    def test_verification_rejection_reasons_close_in_existing_rule_surface(self):
        from tests.state_policy_adapter import StatePolicy
        reasons = {"verifier_incomplete_tests", "unittest_guard_unsupported"}
        self.assertEqual(StatePolicy.unclassified_outcome_reasons(reasons), [])
        expected = StatePolicy.classify_outcome("halted", "verifier_failed")
        for reason in reasons:
            self.assertEqual(StatePolicy.classify_outcome("halted", reason), expected)
        self.assertEqual(StatePolicy.transition_invariant_violations(), [])

    def test_only_exact_canonical_guard_can_recover_logical_command(self):
        from onecode.kernel import verifier
        self.assertTrue(hasattr(verifier, "logical_unittest_command"))
        actual = guarded_unittest_command(self.command)
        self.assertEqual(verifier.logical_unittest_command(actual), self.command)
        modified = list(actual)
        modified[3] += "\n# changed guard"
        for candidate in (self.command, modified, ["unknown-executable", *actual[1:]],
                          [sys.executable, "-c", *actual[3:]],
                          [sys.executable, "-I", "-I", *actual[2:]],
                          [sys.executable, "-O", *actual[1:]]):
            with self.subTest(prefix=candidate[:3]):
                self.assertIsNone(verifier.logical_unittest_command(candidate))

    def test_target_records_logical_and_executed_commands_separately(self):
        completed = self.guarded()
        actual = tuple(guarded_unittest_command(self.command))
        observation = SimpleNamespace(status="ok", exit_code=completed.returncode,
                                      stdout=completed.stdout, stderr=completed.stderr,
                                      reason=None, executed_command=actual)
        self.assertTrue(target_command_matches(self.spec, self.command, workspace=self.ws))
        self.assertFalse(target_command_matches(self.spec, actual, workspace=self.ws))
        record = record_target_verification(
            self.spec, self.command, observation, workspace=self.ws,
            source_before={"app.py": "same"}, source_after={"app.py": "same"},
            test_hashes={"tests/test_app.py": self.test_hash})
        self.assertTrue(record.passed)
        self.assertEqual(getattr(record, "executed_command", ()), actual)

    def test_guard_requirement_refuses_unwrapped_target_evidence(self):
        from inspect import signature
        self.assertIn("require_guarded_unittest", signature(record_target_verification).parameters)
        completed = self.guarded()
        for guarded in (False, True):
            with self.subTest(guarded=guarded):
                actual = guarded_unittest_command(self.command) if guarded else self.command
                observation = SimpleNamespace(status="ok", exit_code=completed.returncode,
                                              stdout=completed.stdout, stderr=completed.stderr,
                                              reason=None, executed_command=tuple(actual))
                record = record_target_verification(
                    self.spec, self.command, observation, workspace=self.ws,
                    source_before={"app.py": "same"}, source_after={"app.py": "same"},
                    test_hashes={"tests/test_app.py": self.test_hash}, require_guarded_unittest=True)
                self.assertEqual(record.passed, guarded)

    def run_session_target(self, replacement):
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
        before = "def value(): return 0\n"
        (self.ws / "app.py").write_text(before)
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host",
                                     "PYTHONDONTWRITEBYTECODE": "1", "ONECODE_GOVERNANCE_MODE": "off"}):
            session = TerminalSession(self.ws, "Make the immutable target tests pass", max_turns=10,
                                      verifier_spec=self.spec, auto_approved_for_eval=True,
                                      hard_gate_rollback=False)
            session.execute_action(TerminalAction("read_file", paths=("app.py", "tests/test_app.py")))
            mutation = session.execute_action(TerminalAction("patch", path="app.py",
                                                             search_block=before, replace_block=replacement))
            self.assertEqual(mutation.status, "ok", mutation)
            observation = session.execute_action(TerminalAction("command", command=tuple(self.command)))
            verified = session.target_verification_passed()
            finish = session.execute_action(TerminalAction("finish", explanation="Target verification complete"))
        self.assertEqual(hashlib.sha256((self.ws / "tests/test_app.py").read_bytes()).hexdigest(), self.test_hash)
        return session, observation, verified, finish

    def test_real_session_blocks_framework_tamper_finish(self):
        session, observation, verified, finish = self.run_session_target(TAMPER)
        self.assertNotEqual(observation.exit_code, 0, observation)
        self.assertFalse(verified)
        self.assertFalse(session.is_finished)
        self.assertNotEqual(finish.status, "ok")

    def test_real_session_completes_real_pass_with_dual_command_identity(self):
        session, observation, verified, finish = self.run_session_target("def value(): return 1\n")
        self.assertEqual(observation.exit_code, 0, observation)
        self.assertEqual(observation.logical_command, tuple(self.command))
        self.assertEqual(observation.executed_command, tuple(guarded_unittest_command(self.command)))
        self.assertTrue(verified)
        self.assertTrue(session.is_finished)
        self.assertEqual(finish.status, "ok")

    def test_real_session_rejects_skipped_target(self):
        session, observation, verified, finish = self.run_session_target(
            "import unittest\ndef value(): raise unittest.SkipTest('bypass')\n")
        self.assertEqual(observation.exit_code, 0, observation)
        self.assertFalse(verified)
        self.assertFalse(session.is_finished)
        self.assertNotEqual(finish.status, "ok")

    def test_read_only_still_denies_python_before_wrapping_or_execution(self):
        from onecode.kernel.execution_scope import ExecutionScope
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
        session = TerminalSession(self.ws, "Inspect", execution_scope=ExecutionScope.READ_ONLY,
                                  verifier_spec=self.spec, require_modification=False)
        with patch("onecode.kernel.terminal_loop._invoke_run_command_tool") as execute:
            observation = session.execute_action(TerminalAction("command", command=tuple(self.command)))
        execute.assert_not_called()
        self.assertEqual(observation.reason, "scope_violation")
        self.assertFalse(session.target_verification_passed())


if __name__ == "__main__":
    unittest.main()

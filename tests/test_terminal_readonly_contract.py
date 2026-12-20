"""The first terminal prompt and default completion match the execution scope."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.execution_scope import ExecutionScope
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.verifier import VerifierSpec


class TerminalReadonlyContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        (self.workspace / "app.py").write_text("VALUE = 1\n")
        environment = patch.dict(os.environ, {"ONECODE_GOVERNANCE_MODE": "off"})
        environment.start()
        self.addCleanup(environment.stop)

    def session(self, **kwargs):
        return TerminalSession(self.workspace, "Inspect the implementation", **kwargs)

    def test_default_readonly_can_finish_analysis_without_modification(self):
        session = self.session(execution_scope=ExecutionScope.READ_ONLY)
        self.assertFalse(session.require_modification)
        session.execute_action(TerminalAction("read_file", path="app.py"))
        observation = session.execute_action(TerminalAction("finish", explanation="Explained the implementation; tests were not run."))
        self.assertEqual(observation.status, "ok", observation)
        self.assertTrue(session.is_finished)
        self.assertFalse(session.target_verification_passed())
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 1\n")

    def test_mutating_scopes_still_require_modification_by_default(self):
        for scope in (ExecutionScope.FULL_TERMINAL, ExecutionScope.PATCH_GUARDED):
            with self.subTest(scope=scope):
                session = self.session(execution_scope=scope)
                self.assertTrue(session.require_modification)
                self.assertEqual(session.execute_action(TerminalAction("finish")).reason, "unmodified_workspace")

    def test_explicit_modification_requirement_is_preserved_in_readonly(self):
        session = self.session(execution_scope="read_only", require_modification=True)
        self.assertTrue(session.require_modification)
        self.assertEqual(session.execute_action(TerminalAction("finish")).reason, "unmodified_workspace")

    def test_readonly_first_prompt_never_requires_tests_or_mutation(self):
        tests = self.workspace / "tests"
        tests.mkdir()
        (tests / "test_app.py").write_text("import unittest\n")
        session = self.session(execution_scope="read_only")
        text = session.render_turn_prompt(include_fault_hints=False)
        verification = next(line for line in text.splitlines() if line.startswith("- Verification:"))
        command = next(line for line in text.splitlines() if line.startswith("1. Command:"))
        self.assertIn("read-only", verification.lower())
        self.assertIn("unverified", verification.lower())
        self.assertNotIn("run existing tests", verification)
        self.assertIn('"ls"', command)
        self.assertNotIn('"pytest"', command)
        self.assertNotIn('"unittest"', command)
        self.assertNotIn("Verification passed and all criteria satisfied", text)
        self.assertNotIn("Once a file exists, use 'patch'", text)
        self.assertNotIn('"action_type":"write_file"', text)
        self.assertNotIn("Only patch non-test", text)

    def test_no_tests_first_prompt_declares_absence_without_inventing_pytest(self):
        session = self.session()
        text = session.render_turn_prompt(include_fault_hints=False)
        verification = next(line for line in text.splitlines() if line.startswith("- Verification:"))
        command = next(line for line in text.splitlines() if line.startswith("1. Command:"))
        self.assertIn("No existing tests", verification)
        self.assertIn("unverified", verification)
        self.assertIn("public requirements", verification)
        self.assertIn("executable behavioral assertions", verification)
        self.assertIn("not independent acceptance", verification)
        self.assertNotIn("run existing tests", verification)
        self.assertNotIn('"pytest"', command)
        self.assertNotIn('"unittest"', command)

    def test_declared_verifier_is_not_removed_when_tests_are_absent(self):
        target = VerifierSpec("requested", ["python3", "-m", "pytest", "custom_contract.py"], ".", 1000)
        session = self.session(verifier_spec=target)
        verification = next(line for line in session.render_turn_prompt().splitlines()
                            if line.startswith("- Verification:"))
        self.assertIn("declared", verification.lower())
        self.assertIs(session.verifier_spec, target)

    def test_readonly_scope_still_blocks_patch_and_test_command(self):
        session = self.session(execution_scope="read_only")
        for action in (TerminalAction("patch", path="app.py", search_block="1", replace_block="2"),
                       TerminalAction("command", command=("python3", "-m", "unittest"))):
            with self.subTest(action=action.action_type):
                self.assertEqual(session.execute_action(action).reason, "scope_violation")


if __name__ == "__main__":
    unittest.main()

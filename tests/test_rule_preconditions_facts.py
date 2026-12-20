"""Completion advice follows physical changes and current verification evidence."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.verifier import VerifierSpec


class RulePreconditionStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / "app.py").write_text("VALUE = 1\n")
        (self.root / "tests").mkdir()
        (self.root / "tests/test_app.py").write_text(
            "import unittest\nfrom app import VALUE\nclass Case(unittest.TestCase):\n"
            "    def test_value(self): self.assertEqual(VALUE, 1)\n"
        )
        env = patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_GOVERNANCE_MODE": "off"})
        env.start()
        self.addCleanup(env.stop)
        self.session = TerminalSession(self.root, "Repair and verify", max_turns=20,
                                       auto_approved_for_eval=True, hard_gate_rollback=False)

    def verify(self):
        return self.session.execute_action(TerminalAction(
            "command", command=(sys.executable, "-m", "unittest", "discover", "-s", "tests")))

    def directive(self, *, final=False):
        if final:
            self.session.max_turns = len(self.session.steps) + 1
        return "\n".join(line for line in self.session.render_turn_prompt(include_fault_hints=False).splitlines()
                         if line.startswith("Status Directive:"))

    def fail_write(self):
        result = self.session.execute_action(TerminalAction(
            "command", command=(sys.executable, "-c",
                "from pathlib import Path; Path('app.py').write_text('VALUE = 2\\n'); raise SystemExit(1)")))
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.changed_paths, ("app.py",))

    def assert_failure_precedes_finish(self, text):
        self.assertIn("exited with code 1", text)
        self.assertNotIn("or submit 'finish'", text)
        self.assertNotIn("Submit 'finish' NOW", text)

    def test_first_failed_write_invalidates_pass_and_prompts_repair(self):
        self.assertEqual(self.verify().exit_code, 0)
        self.fail_write()
        self.assertEqual(self.session._evidence_state["total"], 0)
        self.assert_failure_precedes_finish(self.directive())
        result = self.session.execute_action(TerminalAction("finish", explanation="done"))
        self.assertEqual(result.reason, "failing_verification_tests")

    def test_failed_write_is_not_hidden_by_final_turn(self):
        self.fail_write()
        self.assert_failure_precedes_finish(self.directive(final=True))

    def test_previous_successful_patch_does_not_hide_later_failed_write(self):
        self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1",
                                                   replace_block="VALUE = 1  # fixed"))
        self.assertEqual(self.verify().exit_code, 0)
        self.fail_write()
        self.assert_failure_precedes_finish(self.directive())

    def test_unverified_patch_on_final_turn_requires_verification(self):
        self.session.verifier_spec = VerifierSpec("target", [sys.executable, "-m", "unittest", "discover", "-s", "tests"], ".", 15000)
        self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1",
                                                   replace_block="VALUE = 1  # fixed"))
        text = self.directive(final=True)
        self.assertIn("CRITICAL FINAL TURN", text)
        self.assertIn("verification", text.lower())
        self.assertNotIn("Submit 'finish' NOW", text)
        self.assertNotIn("Do not execute further", text)

    def test_current_verified_patch_can_finish_on_final_turn(self):
        self.session.verifier_spec = VerifierSpec("target", [sys.executable, "-m", "unittest", "discover", "-s", "tests"], ".", 15000)
        self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1",
                                                   replace_block="VALUE = 1  # fixed"))
        self.assertEqual(self.verify().exit_code, 0)
        self.assertIn("Submit 'finish' NOW", self.directive(final=True))
        self.assertEqual(self.session.execute_action(TerminalAction("finish", explanation="done")).status, "ok")

    def test_repair_and_current_verification_resolve_earlier_failure(self):
        self.session.verifier_spec = VerifierSpec("target", [sys.executable, "-m", "unittest", "discover", "-s", "tests"], ".", 15000)
        self.fail_write()
        self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 2",
                                                   replace_block="VALUE = 1  # repaired"))
        self.assertEqual(self.verify().exit_code, 0)
        text = self.directive(final=True)
        self.assertNotIn("exited with code 1", text)
        self.assertIn("Submit 'finish' NOW", text)

    def test_local_tests_without_declared_target_do_not_claim_acceptance(self):
        self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1",
                                                   replace_block="VALUE = 1  # fixed"))
        self.assertEqual(self.verify().exit_code, 0)
        self.assertNotIn("Submit 'finish' NOW", self.directive(final=True))
        self.assertFalse(self.session.target_verification_passed())
        # The existing local workflow may finish, but cannot certify delivery.
        self.assertEqual(self.session.execute_action(TerminalAction("finish", explanation="local result")).status, "ok")

    def test_unrelated_success_does_not_resolve_latest_operation_failure(self):
        self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1",
                                                   replace_block="VALUE = 1  # fixed"))
        self.assertEqual(self.verify().exit_code, 0)
        failed = self.session.execute_action(TerminalAction("command", command=(sys.executable, "-c", "raise SystemExit(1)")))
        self.assertEqual(failed.exit_code, 1)
        self.session.execute_action(TerminalAction("command", command=(sys.executable, "-c", "print('diagnostic')")))
        self.assert_failure_precedes_finish(self.directive(final=True))
        self.assertEqual(self.session.execute_action(TerminalAction("finish", explanation="done")).reason,
                         "failing_verification_tests")

    def test_noop_patch_does_not_resolve_latest_operation_failure(self):
        self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1",
                                                   replace_block="VALUE = 1  # fixed"))
        self.session.execute_action(TerminalAction("command", command=(sys.executable, "-c", "raise SystemExit(1)")))
        noop = self.session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1  # fixed",
                                                          replace_block="VALUE = 1  # fixed"))
        self.assertEqual(noop.changed_paths, ())
        self.assert_failure_precedes_finish(self.directive(final=True))
        self.assertEqual(self.session.execute_action(TerminalAction("finish", explanation="done")).reason,
                         "failing_verification_tests")

    def test_ordinary_exit_four_is_not_a_missing_test(self):
        result = self.session.execute_action(TerminalAction("command", command=(sys.executable, "-c",
            "from pathlib import Path; Path('app.py').write_text('VALUE = 2\\n'); raise SystemExit(4)")))
        self.assertEqual(result.exit_code, 4)
        text = self.directive(final=True)
        self.assertIn("exited with code 4", text)
        self.assertNotIn("missing test", text)
        self.assertEqual(self.session.execute_action(TerminalAction("finish", explanation="done")).reason,
                         "failing_verification_tests")

"""Real local terminal sessions with immutable tests and an explicit full target."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_terminal import _terminal_delivery_fields
from onecode.kernel.terminal_loop import run_terminal_session
from onecode.kernel.verifier import VerifierSpec


TEST_SOURCE = '''import os
import unittest
import app
class AppTests(unittest.TestCase):
    def test_x(self):
        self.assertEqual(app.X, 1)
        self.assertFalse(os.environ.get("ONECODE_FIXTURE_FAIL"), "controlled later failure")
    def test_y(self): self.assertEqual(app.Y, 2)
'''
FULL = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
READ = {"action_type": "read_file", "paths": ["app.py", "tests/test_app.py"]}
FINISH = {"action_type": "finish", "explanation": "Finished the scripted implementation update."}


def repair(value="X = 1\nY = 2", old="X = 0\nY = 0"):
    return {"action_type": "patch", "path": "app.py", "search_block": old, "replace_block": value}


def command(argv):
    return {"action_type": "command", "command": argv}


class ScriptedProvider:
    def __init__(self, actions, hook=None):
        self.actions = iter(actions)
        self.hook = hook
        self.index = 0

    def complete(self, _prompt, **_kwargs):
        action = next(self.actions, FINISH)
        if self.hook is not None:
            self.hook(self.index, action)
        self.index += 1
        return json.dumps(action)


class TestTerminalTargetSessions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        (self.workspace / "app.py").write_text("X = 0\nY = 0\n")
        (self.workspace / "tests").mkdir()
        self.test_file = self.workspace / "tests/test_app.py"
        self.test_file.write_text(TEST_SOURCE)
        self.original_test_sha = hashlib.sha256(self.test_file.read_bytes()).hexdigest()
        self.spec = VerifierSpec("full-tests", FULL[:-1], ".", 30000)
        env = patch.dict(os.environ, {
            "ONECODE_RUN_COMMAND_SANDBOX": "host", "PYTHONDONTWRITEBYTECODE": "1",
            "ONECODE_ADAPTIVE_TURN_BUDGET": "0", "ONECODE_SEMANTIC_SUMMARY": "0",
            "ONECODE_LONG_TASK_SHADOW": "0", "ONECODE_FIXTURE_FAIL": "",
        })
        env.start()
        self.addCleanup(env.stop)

    def run_actions(self, actions, *, declared=True, hook=None):
        result = run_terminal_session(
            "Correct app.py so both existing tests pass. Do not modify tests.",
            self.workspace, ScriptedProvider(actions, hook), max_turns=len(actions) + 1,
            approval_mode="scoped_auto", auto_approved_for_eval=True, hard_gate_rollback=False,
            verifier_spec=self.spec if declared else None,
        )
        self.assertEqual(hashlib.sha256(self.test_file.read_bytes()).hexdigest(), self.original_test_sha)
        return result

    def assert_unverified(self, result):
        self.assertFalse(result["verifier_passed"])
        fields = _terminal_delivery_fields(result["status"] == "completed", result)
        self.assertNotEqual(fields["delivery_status"], "deliverable")

    def test_full_target_then_noop_patch_stays_verified(self):
        result = self.run_actions([READ, repair(), command(FULL),
                                   repair("X = 1\nY = 2", "X = 1\nY = 2"), FINISH])
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(result["verifier_passed"], result)
        noop = result["steps"][3]
        self.assertEqual(noop["observation"]["changed_paths"], [])
        self.assertEqual(noop["evidence"]["passed_assertions"], 2)
        self.assertEqual(noop["evidence"]["total_assertions"], 2)

    def test_full_target_then_same_path_command_mutation_requires_new_target(self):
        mutate = [sys.executable, "-c", 'from pathlib import Path; Path("app.py").write_text("X = 0\\nY = 2\\n")']
        result = self.run_actions([READ, repair(), command(FULL), command(mutate), FINISH])
        self.assert_unverified(result)
        self.assertEqual(result["steps"][3]["observation"]["changed_paths"], ["app.py"])
        self.assertEqual(result["steps"][3]["evidence"]["total_assertions"], 0)
        self.assertIn("target_verification_required", [s["observation"]["reason"] for s in result["steps"]])

    def test_subset_success_cannot_verify_full_target(self):
        result = self.run_actions([READ, repair("X = 1\nY = 0"), command([*FULL, "-k", "test_x"]), FINISH])
        self.assertEqual(result["steps"][2]["observation"]["exit_code"], 0)
        self.assert_unverified(result)
        self.assertNotEqual(result["status"], "completed")

    def test_printed_test_name_and_summary_cannot_verify_target(self):
        ordinary = [sys.executable, "-c", 'print("test_x\\nRan 2 tests in 0s\\nOK")']
        result = self.run_actions([READ, repair("X = 1\nY = 0"), command(ordinary), FINISH])
        self.assertEqual(result["steps"][2]["observation"]["exit_code"], 0)
        self.assert_unverified(result)
        self.assertEqual(result["steps"][2]["evidence"]["total_assertions"], 0)

    def test_no_declared_target_remains_unverified_after_full_pass(self):
        result = self.run_actions([READ, repair(), command(FULL), FINISH], declared=False)
        self.assertEqual(result["status"], "completed", result)
        self.assert_unverified(result)

    def test_later_target_failure_overrides_pass_even_after_successful_diagnostic(self):
        def hook(index, _action):
            if index == 3:
                os.environ["ONECODE_FIXTURE_FAIL"] = "1"
        # The production subprocess environment intentionally drops arbitrary
        # host variables. Only expose this harmless fixture switch for this run.
        from onecode.kernel.execution_tools import COMMAND_ENV_ALLOWLIST
        with patch("onecode.kernel.execution_tools.COMMAND_ENV_ALLOWLIST",
                   COMMAND_ENV_ALLOWLIST | {"ONECODE_FIXTURE_FAIL"}):
            result = self.run_actions([READ, repair(), command(FULL), command(FULL),
                                       command([sys.executable, "-c", 'print("diagnostic")']), FINISH], hook=hook)
        commands = [s for s in result["steps"] if s["action"]["action_type"] == "command"]
        self.assertEqual([s["observation"]["exit_code"] for s in commands], [0, 1, 0])
        self.assert_unverified(result)
        self.assertIn("failing_verification_tests", [s["observation"]["reason"] for s in result["steps"]])

    def test_non_target_test_failure_invalidates_full_target_after_diagnostic(self):
        def hook(index, _action):
            if index == 3:
                os.environ["ONECODE_FIXTURE_FAIL"] = "1"
        from onecode.kernel.execution_tools import COMMAND_ENV_ALLOWLIST
        with patch("onecode.kernel.execution_tools.COMMAND_ENV_ALLOWLIST",
                   COMMAND_ENV_ALLOWLIST | {"ONECODE_FIXTURE_FAIL"}):
            result = self.run_actions([READ, repair(), command(FULL), command([*FULL, "-k", "test_x"]),
                                       command([sys.executable, "-c", 'print("diagnostic")']), FINISH], hook=hook)
        commands = [s for s in result["steps"] if s["action"]["action_type"] == "command"]
        self.assertEqual([s["observation"]["exit_code"] for s in commands], [0, 1, 0])
        self.assert_unverified(result)
        self.assertNotEqual(result["status"], "completed")

    def test_sandbox_denial_invalidates_earlier_full_target(self):
        with patch("onecode.kernel.execution_tools._docker_daemon_ready", return_value=False):
            def hook(index, _action):
                if index == 3:
                    os.environ["ONECODE_RUN_COMMAND_SANDBOX"] = "required"
            result = self.run_actions([READ, repair(), command(FULL), command(FULL), FINISH], hook=hook)
        commands = [s for s in result["steps"] if s["action"]["action_type"] == "command"]
        self.assertEqual(commands[0]["observation"]["exit_code"], 0)
        self.assertEqual(commands[1]["observation"]["reason"], "sandbox_required")
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(result["sandbox_denied"])
        self.assert_unverified(result)

    def test_declared_target_sandbox_denial_can_finish_only_unverified(self):
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "required"}), patch(
            "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
        ):
            result = self.run_actions([READ, repair(), command(FULL), FINISH])
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(result["sandbox_denied"])
        self.assert_unverified(result)

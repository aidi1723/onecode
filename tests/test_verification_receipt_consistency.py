"""Verify consistency between verification receipts, prompts, finish gates, and delivery scoring."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.holdout.run_holdout import extract_task_run_metrics
from onecode.kernel.model_terminal import _terminal_delivery_fields
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, run_terminal_session
from onecode.kernel.verifier import VerifierSpec

APP_INIT = "VALUE = 0\n"
APP_FIXED = "VALUE = 1\n"
TEST_SOURCE = (
    "import unittest\n"
    "import app\n"
    "class AppTests(unittest.TestCase):\n"
    "    def test_value(self):\n"
    "        self.assertEqual(app.VALUE, 1)\n"
    "        self.assertFalse(__import__('os').environ.get('ONECODE_FIXTURE_FAIL'))\n"
)
UNITTEST_BASE = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
UNITTEST_VERBOSE = [*UNITTEST_BASE, "-v"]


class VerificationReceiptConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name).resolve()
        (self.workspace / "app.py").write_text(APP_INIT, encoding="utf-8")
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests/test_app.py").write_text(TEST_SOURCE, encoding="utf-8")
        self.spec = VerifierSpec("target-unittest", UNITTEST_BASE, ".", 15000)
        self.env_patch = patch.dict(
            os.environ,
            {
                "ONECODE_RUN_COMMAND_SANDBOX": "host",
                "PYTHONDONTWRITEBYTECODE": "1",
                "ONECODE_ADAPTIVE_TURN_BUDGET": "0",
                "ONECODE_SEMANTIC_SUMMARY": "0",
                "ONECODE_LONG_TASK_SHADOW": "0",
                "ONECODE_GOVERNANCE_MODE": "evidence",
                "ONECODE_FIXTURE_FAIL": "",
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _run_sequence(self, actions: list[dict], *, prompt_log: list[str] | None = None) -> dict:
        queue = iter(actions)

        class Provider:
            def complete(self, prompt: str, **_kwargs: object) -> str:
                if prompt_log is not None:
                    prompt_log.append(prompt)
                return json.dumps(next(queue))

        return run_terminal_session(
            "Fix app.py so tests pass without modifying tests.",
            self.workspace,
            Provider(),
            max_turns=len(actions) + 1,
            approval_mode="scoped_auto",
            auto_approved_for_eval=True,
            hard_gate_rollback=False,
            verifier_spec=self.spec,
        )

    def test_unrelated_target_reverify_cannot_resolve_permanent_probe_failure(self) -> None:
        prompts: list[str] = []
        actions = [
            {"action_type": "read_file", "paths": ["app.py", "tests/test_app.py"]},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 0", "replace_block": "VALUE = 1"},
            {"action_type": "command", "command": UNITTEST_BASE},
            {"action_type": "command", "command": UNITTEST_BASE},
            {"action_type": "command", "command": [sys.executable, "-c", "raise SystemExit(1)"]},
            {"action_type": "command", "command": [sys.executable, "-c", "print('probe ok')"]},
            {"action_type": "command", "command": UNITTEST_BASE},
            {"action_type": "finish", "explanation": "Verified after resolving diagnostic probe failure."},
        ]
        result = self._run_sequence(actions, prompt_log=prompts)

        self.assertNotEqual(result["status"], "completed", result)
        self.assertEqual(result["steps"][-1]["observation"]["reason"], "failing_verification_tests")
        self.assertFalse(result["verifier_passed"])
        self.assertTrue(result["local_verification_passed"])
        target_evidence = result['steps'][6]['evidence']
        self.assertTrue(target_evidence['verification_run_current'])
        self.assertEqual(target_evidence['verification_run']['returncode'], 0)
        self.assertFalse(target_evidence['verification_certified'])
        self.assertEqual(result["turns_completed"], 8)

        # Before T7 re-verification (prompt index 6, after T5 exit=1 and T6 exit=0):
        # prompt cites the earlier failed turn honestly without claiming it was the latest command.
        self.assertIn("An earlier post-edit command (Turn 5) exited with code 1.", prompts[6])
        self.assertNotIn("Your latest command exited with code 1.", prompts[6])
        # Target success is still real, but it does not cover the independent failed probe.
        self.assertIn("An earlier post-edit command (Turn 5) exited with code 1.", prompts[7])

        metrics = extract_task_run_metrics(
            "query_migrator_like",
            1,
            result,
            {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100},
            passed=True,
            test_files_untampered=True,
            elapsed_seconds=1.0,
            unittest_returncode=0,
        )
        self.assertFalse(metrics["verifier_passed"])
        self.assertFalse(metrics["deliverable"])
        self.assertEqual(_terminal_delivery_fields(False, result)["delivery_status"], "blocked")

    def test_finish_stays_blocked_by_probe_failure_after_unrelated_reverify(self) -> None:
        session = TerminalSession(
            self.workspace,
            "Fix app.py",
            max_turns=10,
            approval_mode="scoped_auto",
            auto_approved_for_eval=True,
            hard_gate_rollback=False,
            verifier_spec=self.spec,
        )
        session.execute_action(TerminalAction("read_file", paths=("app.py", "tests/test_app.py")))
        session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 0", replace_block="VALUE = 1"))
        session.execute_action(TerminalAction("command", command=tuple(UNITTEST_BASE)))
        session.execute_action(TerminalAction("command", command=(sys.executable, "-c", "raise SystemExit(1)")))
        session.execute_action(TerminalAction("command", command=(sys.executable, "-c", "print('ok')")))
        blocked_finish = session.execute_action(TerminalAction("finish", explanation="try premature finish"))
        self.assertEqual(blocked_finish.reason, "failing_verification_tests")
        # Re-running the target is allowed, but cannot resolve an unrelated permanent failure.
        reverify = session.execute_action(TerminalAction("command", command=tuple(UNITTEST_VERBOSE)))
        self.assertEqual(reverify.status, "ok")
        self.assertEqual(reverify.exit_code, 0)
        still_blocked = session.execute_action(TerminalAction("finish", explanation="target verified only"))
        self.assertEqual(still_blocked.reason, "failing_verification_tests")
        self.assertTrue(session.target_verification_passed())
        self.assertFalse(session.goal_acceptance_passed())

    def test_unexecuted_stagnation_halt_preserves_receipt_but_is_not_deliverable(self) -> None:
        actions = [
            {"action_type": "read_file", "paths": ["app.py", "tests/test_app.py"]},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 0", "replace_block": "VALUE = 1"},
            {"action_type": "command", "command": UNITTEST_BASE},
            {"action_type": "command", "command": UNITTEST_BASE},
            {"action_type": "command", "command": UNITTEST_BASE},
        ]
        result = self._run_sequence(actions)

        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "stagnation_loop")
        self.assertFalse(result["verifier_passed"])
        self.assertTrue(result["local_verification_passed"])
        target_evidence = result['steps'][-2]['evidence']
        self.assertTrue(target_evidence['verification_run_current'])
        self.assertEqual(target_evidence['verification_run']['returncode'], 0)
        last_step = result["steps"][-1]
        self.assertIsNone(last_step["observation"]["exit_code"])
        self.assertEqual(last_step["evidence"]["passed_assertions"], 1)
        self.assertEqual(last_step["evidence"]["total_assertions"], 1)
        self.assertFalse(last_step['evidence']['verification_certified'])

        metrics = extract_task_run_metrics(
            "halted_verified",
            1,
            result,
            {"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550},
            passed=True,
            test_files_untampered=True,
            elapsed_seconds=1.0,
            unittest_returncode=0,
        )
        self.assertFalse(metrics["verifier_passed"])
        self.assertFalse(metrics["deliverable"])
        self.assertEqual(metrics["final_state_code"], 40)
        self.assertEqual(_terminal_delivery_fields(False, result)["delivery_status"], "blocked")

    def test_stagnation_preserves_live_target_receipt_without_goal_acceptance(self) -> None:
        session = TerminalSession(self.workspace, 'Fix app.py', verifier_spec=self.spec)
        session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 0', replace_block='VALUE = 1'))
        for _ in range(2):
            session.execute_action(TerminalAction('command', command=tuple(UNITTEST_BASE)))
        receipt = session._target_verification
        latest_run = session._evidence_state['latest_verification_run']
        halt = session.execute_action(TerminalAction('command', command=tuple(UNITTEST_BASE)))
        self.assertEqual(halt.reason, 'stagnation_loop')
        self.assertIs(session._target_verification, receipt)
        self.assertIs(session._evidence_state['latest_verification_run'], latest_run)
        self.assertTrue(session.target_verification_passed())
        self.assertFalse(session.goal_acceptance_passed())

    def test_source_mutation_invalidates_prior_receipt(self) -> None:
        actions = [
            {"action_type": "read_file", "paths": ["app.py", "tests/test_app.py"]},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 0", "replace_block": "VALUE = 1"},
            {"action_type": "command", "command": UNITTEST_BASE},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"},
            {"action_type": "finish", "explanation": "finish after unverified change"},
        ]
        result = self._run_sequence(actions)
        self.assertNotEqual(result["status"], "completed")
        self.assertFalse(result["verifier_passed"])
        self.assertIn("target_verification_required", [s["observation"]["reason"] for s in result["steps"]])

    def test_real_executed_target_failure_invalidates_prior_receipt(self) -> None:
        from onecode.kernel.execution_tools import COMMAND_ENV_ALLOWLIST

        session = TerminalSession(
            self.workspace,
            "Verify and detect regression.",
            max_turns=10,
            approval_mode="scoped_auto",
            auto_approved_for_eval=True,
            hard_gate_rollback=False,
            verifier_spec=self.spec,
        )
        session.execute_action(TerminalAction("read_file", paths=("app.py", "tests/test_app.py")))
        session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 0", replace_block="VALUE = 1"))
        ok_run = session.execute_action(TerminalAction("command", command=tuple(UNITTEST_BASE)))
        self.assertEqual(ok_run.exit_code, 0)
        self.assertTrue(session.target_verification_passed())

        with (
            patch("onecode.kernel.execution_tools.COMMAND_ENV_ALLOWLIST", COMMAND_ENV_ALLOWLIST | {"ONECODE_FIXTURE_FAIL"}),
            patch.dict(os.environ, {"ONECODE_FIXTURE_FAIL": "1"}),
        ):
            fail_run = session.execute_action(TerminalAction("command", command=tuple(UNITTEST_BASE)))
        self.assertEqual(fail_run.exit_code, 1)
        self.assertFalse(session.target_verification_passed())

    def test_post_launch_output_error_is_not_resolved_by_different_environment(self) -> None:
        (self.workspace / 'tests/test_app.py').write_text(
            'import unittest, app, os\n'
            'class Tests(unittest.TestCase):\n'
            '    def test_value(self):\n'
            '        self.assertEqual(app.VALUE, 1)\n'
            '        if os.environ.get("TERM") == "xterm":\n'
            '            os.write(1, bytes([255]))\n'
            '            self.fail("real failing target")\n', encoding='utf-8',
        )
        session = TerminalSession(
            self.workspace, 'Fix app.py', max_turns=12, approval_mode='scoped_auto',
            auto_approved_for_eval=True, hard_gate_rollback=False, verifier_spec=self.spec,
        )
        session.execute_action(TerminalAction('read_file', paths=('app.py', 'tests/test_app.py')))
        session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 0', replace_block='VALUE = 1'))
        with patch.dict(os.environ, {'TERM': 'dumb'}):
            first = session.execute_action(TerminalAction('command', command=tuple(UNITTEST_BASE)))
        self.assertEqual(first.exit_code, 0)
        self.assertTrue(session.target_verification_passed())
        with patch.dict(os.environ, {'TERM': 'xterm'}):
            failed = session.execute_action(TerminalAction('command', command=tuple(UNITTEST_BASE)))
        self.assertEqual(failed.reason, 'command_execution_error')
        self.assertFalse(session.target_verification_passed())
        self.assertTrue(failed.command_attempted)
        self.assertTrue(failed.to_dict()['command_attempted'])
        self.assertEqual(session._evidence_state['passed'], 0)
        self.assertEqual(session._evidence_state['total'], 0)
        self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'failing_verification_tests')
        with patch.dict(os.environ, {'TERM': 'dumb'}):
            recovered = session.execute_action(TerminalAction('command', command=tuple(UNITTEST_BASE)))
        self.assertEqual(recovered.exit_code, 0)
        self.assertTrue(session.target_verification_passed())
        self.assertNotEqual(failed.environment_id, recovered.environment_id)
        self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'failing_verification_tests')

    def test_unknown_command_result_blocks_finish_without_declared_target(self) -> None:
        (self.workspace / 'sample.bin').write_bytes(b'\xff')
        commands = ((sys.executable, '-c', 'import os; os.write(1, bytes([255]))'), ('cat', 'sample.bin'))
        for command in commands:
            with self.subTest(command=command):
                session = TerminalSession(
                    self.workspace, 'Inspect', require_modification=False, approval_mode='scoped_auto',
                    auto_approved_for_eval=True, hard_gate_rollback=False,
                )
                failed = session.execute_action(TerminalAction('command', command=command))
                self.assertEqual(failed.reason, 'command_execution_error')
                self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'failing_verification_tests')

    def test_unknown_nontarget_outcome_clears_old_verification_evidence(self) -> None:
        session = TerminalSession(
            self.workspace, 'Fix app.py', approval_mode='scoped_auto', auto_approved_for_eval=True,
            hard_gate_rollback=False, verifier_spec=self.spec,
        )
        session.execute_action(TerminalAction('read_file', paths=('app.py', 'tests/test_app.py')))
        session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 0', replace_block='VALUE = 1'))
        session.execute_action(TerminalAction('command', command=tuple(UNITTEST_BASE)))
        self.assertTrue(session.target_verification_passed())
        failed = session.execute_action(TerminalAction(
            'command', command=(sys.executable, '-c', 'import os; os.write(1, bytes([255]))'),
        ))
        self.assertEqual(failed.reason, 'command_execution_error')
        self.assertFalse(session.target_verification_passed())
        self.assertEqual((session._evidence_state['passed'], session._evidence_state['total']), (0, 0))

    def test_unknown_inspection_requires_successful_retry_of_the_same_command(self) -> None:
        target = self.workspace / 'sample.bin'
        target.write_bytes(b'\xff')
        session = TerminalSession(
            self.workspace, 'Inspect', require_modification=False, approval_mode='scoped_auto',
            auto_approved_for_eval=True, hard_gate_rollback=False,
        )
        command = TerminalAction('command', command=('cat', 'sample.bin'))
        self.assertEqual(session.execute_action(command).reason, 'command_execution_error')
        session.execute_action(TerminalAction('command', command=('cat', 'app.py')))
        self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'failing_verification_tests')
        target.write_bytes(b'readable\n')
        self.assertEqual(session.execute_action(command).exit_code, 0)
        self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'ok')


if __name__ == "__main__":
    unittest.main()

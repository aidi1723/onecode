"""Tests for open-ended multi-step terminal loop and anti-tamper governance."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalStep,
    _parse_model_action,
    run_terminal_session,
)
from tests.read_delivery_harness import AcknowledgedTerminalSession as TerminalSession, acknowledge_prompt


class TestTerminalDataClasses(unittest.TestCase):
    def test_terminal_action_dict_roundtrip(self) -> None:
        act = TerminalAction(
            action_type="patch",
            path="src/module.py",
            search_block="foo = 1",
            replace_block="foo = 2",
            start_line=10,
            end_line=20,
            explanation="Fix bug",
        )
        d = act.to_dict()
        self.assertEqual(d["action_type"], "patch")
        self.assertEqual(d["path"], "src/module.py")
        self.assertEqual(d["search_block"], "foo = 1")
        self.assertEqual(d["replace_block"], "foo = 2")
        self.assertEqual(d["start_line"], 10)
        self.assertEqual(d["end_line"], 20)
        self.assertEqual(d["explanation"], "Fix bug")

        restored = TerminalAction.from_dict(d)
        self.assertEqual(restored, act)

    def test_terminal_action_from_dict_aliases(self) -> None:
        raw = {
            "action": "command",
            "cmd": "pytest -v",
            "reason": "Run suite",
        }
        act = TerminalAction.from_dict(raw)
        self.assertEqual(act.action_type, "command")
        self.assertEqual(act.command, ("pytest", "-v"))
        self.assertEqual(act.explanation, "Run suite")

    def test_terminal_observation_and_step_dict(self) -> None:
        obs = TerminalObservation(
            action_type="command",
            status="ok",
            exit_code=0,
            stdout="hello\n" * 1000,
            stderr="warning\n",
            output="done",
        )
        d_obs = obs.to_dict()
        self.assertEqual(d_obs["status"], "ok")
        self.assertLessEqual(len(d_obs["stdout"]), 4000)

        step = TerminalStep(
            turn_index=1,
            action=TerminalAction(action_type="finish"),
            observation=obs,
            state_code=63,
            timestamp_ns=123456789,
        )
        d_step = step.to_dict()
        self.assertEqual(d_step["turn_index"], 1)
        self.assertEqual(d_step["state_code"], 63)
        self.assertEqual(d_step["timestamp_ns"], 123456789)

    def test_parse_model_action_varieties(self) -> None:
        # Markdown wrapped JSON
        text1 = """Here is my plan:
```json
{
  "action_type": "patch",
  "path": "src/core.py",
  "search_block": "a = 1",
  "replace_block": "a = 2"
}
```
"""
        act1 = _parse_model_action(text1)
        self.assertEqual(act1.action_type, "patch")
        self.assertEqual(act1.path, "src/core.py")

        # Plain JSON
        text2 = '{"action_type": "read_file", "path": "src/main.py", "start_line": 5}'
        act2 = _parse_model_action(text2)
        self.assertEqual(act2.action_type, "read_file")
        self.assertEqual(act2.start_line, 5)

        # Invalid JSON fallback
        text3 = "I do not know what to do."
        act3 = _parse_model_action(text3)
        self.assertEqual(act3.action_type, "parse_failure")
        self.assertEqual(act3.command, ())

        # Think-block collision JSON extraction
        text4 = '<think>First consider {"broken": 1} or {"foo": "bar"}</think>\n{"action_type": "patch", "path": "x.py", "search_block": "a", "replace_block": "b"}'
        act4 = _parse_model_action(text4)
        self.assertEqual(act4.action_type, "patch")
        self.assertEqual(act4.path, "x.py")


class TestTerminalSessionExecution(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp_dir.name)
        (self.workspace / "src").mkdir(parents=True, exist_ok=True)
        (self.workspace / "tests").mkdir(parents=True, exist_ok=True)

        self.src_file = self.workspace / "src" / "app.py"
        self.src_file.write_text("def solve():\n    return 41\n", encoding="utf-8")

        self.test_file = self.workspace / "tests" / "test_app.py"
        self.test_file.write_text("def test_solve():\n    assert solve() == 42\n", encoding="utf-8")

        self.session = TerminalSession(self.workspace, "Fix solve() to return 42")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_read_file_success_and_line_clamping(self) -> None:
        act = TerminalAction(action_type="read_file", path="src/app.py", start_line=1, end_line=10)
        obs = self.session.execute_action(act)
        self.assertEqual(obs.status, "ok")
        self.assertIn("def solve():", obs.output)
        self.assertIn("1 | def solve():", obs.output)

    def test_read_file_errors_and_sensitive_guard(self) -> None:
        # Empty path
        obs1 = self.session.execute_action(TerminalAction(action_type="read_file", path=""))
        self.assertEqual(obs1.status, "error")

        # Nonexistent file
        obs2 = self.session.execute_action(TerminalAction(action_type="read_file", path="src/missing.py"))
        self.assertEqual(obs2.status, "error")
        self.assertEqual(obs2.reason, "file_not_found")

        # Sensitive path
        obs3 = self.session.execute_action(TerminalAction(action_type="read_file", path=".git/config"))
        self.assertEqual(obs3.status, "blocked")
        self.assertEqual(obs3.reason, "sensitive_read_denied")

        # Path traversal
        obs4 = self.session.execute_action(TerminalAction(action_type="read_file", path="../../etc/passwd"))
        self.assertEqual(obs4.status, "blocked")
        self.assertEqual(obs4.reason, "sensitive_read_denied")

    def test_command_workspace_escape_blocked(self) -> None:
        obs = self.session.execute_action(
            TerminalAction(action_type="command", command=("cat", "../secret.txt"))
        )
        self.assertEqual(obs.status, "blocked")
        self.assertEqual(obs.reason, "workspace_escape_denied")
        self.assertEqual(self.session.steps[-1].state_code, 40)

    def test_patch_success(self) -> None:
        act = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="    return 41",
            replace_block="    return 42",
        )
        obs = self.session.execute_action(act)
        self.assertEqual(obs.status, "ok")
        self.assertEqual(self.src_file.read_text(encoding="utf-8"), "def solve():\n    return 42\n")

    def test_patch_anti_tamper_blocks_test_modifications(self) -> None:
        # Python tests/
        act = TerminalAction(
            action_type="patch",
            path="tests/test_app.py",
            search_block="assert solve() == 42",
            replace_block="assert solve() == 41",
        )
        obs = self.session.execute_action(act)
        self.assertEqual(obs.status, "blocked")
        self.assertEqual(obs.reason, "preset_test_immutable")
        self.assertIn("Anti-tamper protection active", obs.stderr)
        self.assertIn("assert solve() == 42", self.test_file.read_text(encoding="utf-8"))

        # Multi-language test paths (Go, TypeScript, Rust, Python test_*.py)
        for lang_test_path in [
            "pkg/service/order_test.go",
            "src/components/button.test.tsx",
            "src/services/api.spec.ts",
            "src/__tests__/utils.js",
            "src/tests.rs",
            "tests/integration_test.rs",
            "app/test_worker.py",
        ]:
            act_lang = TerminalAction(
                action_type="patch",
                path=lang_test_path,
                search_block="assert true",
                replace_block="assert false",
            )
            obs_lang = self.session.execute_action(act_lang)
            self.assertEqual(obs_lang.status, "blocked", f"Should block patch on {lang_test_path}")
            self.assertEqual(obs_lang.reason, "preset_test_immutable")
            self.assertIn("Anti-tamper protection active", obs_lang.stderr)

    def test_command_execution_and_anti_tamper(self) -> None:
        from unittest.mock import patch
        # Safe command
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            act_ok = TerminalAction(action_type="command", command=("python3", "-c", "print('hello_onecode')"))
            obs_ok = self.session.execute_action(act_ok)
            self.assertEqual(obs_ok.status, "ok")
            self.assertIn("hello_onecode", obs_ok.stdout)

        # Anti-tamper command attempting to delete or overwrite tests across languages
        for tamper_cmd in [
            ("rm", "-rf", "tests/test_app.py"),
            ("rm", "-f", "pkg/service/order_test.go"),
            ("unlink", "src/services/api.spec.ts"),
            ("sed", "-i", "s/fail/pass/", "src/components/button.test.tsx"),
            ("tee", "src/tests.rs"),
            ("bash", "-c", "echo ok > tests/test_smoke.py"),
            ("sh", "-c", "echo void > pkg/order_test.go"),
        ]:
            act_tamper = TerminalAction(action_type="command", command=tamper_cmd)
            obs_tamper = self.session.execute_action(act_tamper)
            self.assertEqual(obs_tamper.status, "blocked", f"Should block command {tamper_cmd}")
            self.assertEqual(obs_tamper.reason, "preset_test_immutable")

    def test_read_only_sed_can_print_a_test_file(self) -> None:
        from unittest.mock import patch

        target = self.workspace / "astropy" / "modeling" / "tests" / "test_separable.py"
        target.parent.mkdir(parents=True)
        target.write_text("def test_separable():\n    assert True\n", encoding="utf-8")
        self.session = TerminalSession(self.workspace, "Fix separability")
        printed = TerminalAction(
            action_type="command",
            command=(
                "bash",
                "-lc",
                "nl -ba astropy/modeling/separable.py | sed -n '219,330p'; "
                "echo '--- tests ---'; "
                "sed -n '1,240p' astropy/modeling/tests/test_separable.py",
            ),
        )
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            obs = self.session.execute_action(printed)
        self.assertNotEqual(obs.reason, "preset_test_immutable")
        self.assertEqual(obs.status, "ok")
        self.assertIn("def test_separable():", obs.stdout)
        self.assertEqual(target.read_text(encoding="utf-8"), "def test_separable():\n    assert True\n")

        inplace = TerminalAction(
            action_type="command",
            command=(
                "bash",
                "-lc",
                "sed --in-place 's/assert True/assert False/' astropy/modeling/tests/test_separable.py",
            ),
        )
        blocked = self.session.execute_action(inplace)
        self.assertEqual(blocked.status, "blocked")
        self.assertEqual(blocked.reason, "preset_test_immutable")
        self.assertEqual(target.read_text(encoding="utf-8"), "def test_separable():\n    assert True\n")

        inplace_trailing = TerminalAction(
            action_type="command",
            command=(
                "bash",
                "-lc",
                "sed 's/assert True/assert False/' astropy/modeling/tests/test_separable.py -i",
            ),
        )
        blocked_trailing = self.session.execute_action(inplace_trailing)
        self.assertEqual(blocked_trailing.status, "blocked")
        self.assertEqual(blocked_trailing.reason, "preset_test_immutable")

        direct_argv = TerminalAction(
            action_type="command",
            command=("sed", "-i", "s/assert True/assert False/", "astropy/modeling/tests/test_separable.py"),
        )
        blocked_direct = self.session.execute_action(direct_argv)
        self.assertEqual(blocked_direct.status, "blocked")
        self.assertEqual(blocked_direct.reason, "preset_test_immutable")

    def test_stagnation_detection(self) -> None:
        from unittest.mock import patch
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            # Failing command
            failing_cmd = ("python3", "-c", "import sys; sys.exit(1)")
            act = TerminalAction(action_type="command", command=failing_cmd)

            obs1 = self.session.execute_action(act)
            self.assertEqual(obs1.status, "error")

            obs2 = self.session.execute_action(act)
            self.assertEqual(obs2.status, "error")

            # Third identical failing command triggers stagnation halt
            obs3 = self.session.execute_action(act)
            self.assertEqual(obs3.status, "halted")
            self.assertEqual(obs3.reason, "stagnation_loop")

    def test_read_stagnation_detection(self) -> None:
        act = TerminalAction(action_type="read_file", path="src/app.py", start_line=1, end_line=10)
        obs1 = self.session.execute_action(act)
        self.assertEqual(obs1.status, "ok")
        self.assertIn("def solve():", obs1.output)

        obs2 = self.session.execute_action(act)
        self.assertEqual(obs2.status, "error")
        self.assertEqual(obs2.reason, "repeated_read")
        self.assertIn("def solve():", obs2.output)
        self.assertIn("already read this line range (or exceeded consecutive reads) of 'src/app.py'", obs2.stderr)
        self.assertIn("redundant or sliding reads", obs2.stderr)
        self.assertIn("print-only reproduction", obs2.stderr)
        self.assertIn("next redundant read of this file halts", obs2.stderr)
        self.assertEqual(self.session.steps[-1].state_code, 39)
        prompt = self.session.render_turn_prompt()
        self.assertIn("already read this line range (or exceeded consecutive reads) of 'src/app.py'", prompt)
        self.assertIn("def solve():", prompt)

        obs3 = self.session.execute_action(act)
        self.assertEqual(obs3.status, "halted")
        self.assertEqual(obs3.reason, "stagnation_loop")
        self.assertIn("Stagnation Guard", obs3.stderr)
        self.assertEqual(self.session.steps[-1].state_code, 40)

    def test_small_pages_with_visible_new_lines_are_allowed_and_repeats_rejected(self) -> None:
        first = TerminalAction(action_type="read_file", path="src/app.py", start_line=1, end_line=1)
        second = TerminalAction(action_type="read_file", path="src/app.py", start_line=2, end_line=2)
        third = TerminalAction(action_type="read_file", path="src/app.py", start_line=1, end_line=2)
        self.assertEqual(self.session.execute_action(first).status, "ok")
        page = self.session.execute_action(second)
        self.assertEqual(page.status, "ok")
        self.assertEqual(page.read_events[0]["new_line_count"], 1)
        self.assertIn("return 41", self.session.render_turn_prompt(include_fault_hints=False))
        repeated = self.session.execute_action(third)
        self.assertEqual(repeated.reason, "repeated_read")
        self.assertEqual(repeated.read_events[0]["new_line_count"], 0)
        halted = self.session.execute_action(third)
        self.assertEqual(halted.status, "halted")
        self.assertEqual(halted.reason, "stagnation_loop")

    def test_sequential_large_file_pagination_is_allowed(self) -> None:
        large_file = self.workspace / "src" / "large.py"
        large_file.write_text(
            "\n".join(f"line_{i} = {i}" for i in range(1, 351)) + "\n",
            encoding="utf-8",
        )
        obs1 = self.session.execute_action(
            TerminalAction(action_type="read_file", path="src/large.py", start_line=1, end_line=120)
        )
        obs2 = self.session.execute_action(
            TerminalAction(action_type="read_file", path="src/large.py", start_line=121, end_line=240)
        )
        obs3 = self.session.execute_action(
            TerminalAction(action_type="read_file", path="src/large.py", start_line=241, end_line=350)
        )
        self.assertEqual(obs1.status, "ok")
        self.assertEqual(obs2.status, "ok")
        self.assertEqual(obs3.status, "ok")
        self.assertIn("line_350 = 350", obs3.output)

    def test_overlapping_large_pages_require_visible_new_lines_and_true_repeat_halts(self) -> None:
        large_file = self.workspace / "src" / "large.py"
        large_file.write_text(
            "\n".join(f"line_{i} = {i}" for i in range(1, 351)) + "\n",
            encoding="utf-8",
        )
        obs1 = self.session.execute_action(
            TerminalAction(action_type="read_file", path="src/large.py", start_line=1, end_line=200)
        )
        obs2 = self.session.execute_action(
            TerminalAction(action_type="read_file", path="src/large.py", start_line=2, end_line=201)
        )
        obs3 = self.session.execute_action(
            TerminalAction(action_type="read_file", path="src/large.py", start_line=3, end_line=202)
        )
        self.assertEqual(obs1.status, "ok")
        self.assertEqual(obs2.status, "ok")
        self.assertEqual(obs3.status, "ok")
        self.assertEqual(obs2.read_events[0]["new_line_count"], 1)
        self.assertEqual(obs3.read_events[0]["new_line_count"], 1)
        self.assertIn("line_202 = 202", self.session.render_turn_prompt(include_fault_hints=False))
        repeated = TerminalAction(action_type="read_file", path="src/large.py", start_line=3, end_line=202)
        self.assertEqual(self.session.execute_action(repeated).reason, "repeated_read")
        self.assertEqual(self.session.execute_action(repeated).reason, "stagnation_loop")

    def test_reading_another_file_does_not_erase_what_was_already_read(self) -> None:
        """Switching files must not launder a loop.

        The guard used to key on "the previous action read the same file", so
        alternating between two files made every read look fresh. It now keeps a
        per-file memory: one recurrence is tolerated, a persistent one is not.
        """
        other = self.workspace / "pkg.py"
        other.write_text("value = 1\n", encoding="utf-8")
        app = TerminalAction(action_type="read_file", path="src/app.py", start_line=1, end_line=2)
        other_read = TerminalAction(action_type="read_file", path="pkg.py", start_line=1, end_line=1)

        self.assertEqual(self.session.execute_action(app).status, "ok")
        self.assertEqual(self.session.execute_action(other_read).status, "ok")
        # First recurrence: tolerated, because re-checking a file you just
        # reasoned about is normal.
        self.assertEqual(self.session.execute_action(app).status, "ok")
        # Second recurrence across an intervening read: still no new lines.
        second = self.session.execute_action(other_read)
        self.assertEqual(second.status, "ok")
        repeated = self.session.execute_action(app)
        self.assertEqual(repeated.status, "error")
        self.assertEqual(repeated.reason, "repeated_read")

    def test_symbol_suggestions_never_point_at_immutable_test_files(self) -> None:
        """The anti-tamper rule forbids editing tests; suggestions must agree.

        Before, asking for 'discount' answered "Did you mean: test_discount_rate,
        discount_rate?" - leading with a name the model is forbidden to touch.
        """
        (self.workspace / "src" / "pricing.py").write_text(
            "def discount_rate(amount):\n    return amount\n", encoding="utf-8"
        )
        (self.workspace / "tests" / "test_pricing.py").write_text(
            "def test_discount_rate():\n    pass\n", encoding="utf-8"
        )
        observation = self.session.execute_action(TerminalAction("locate_symbol", path="discount"))
        self.assertEqual(observation.reason, "symbol_not_found")
        self.assertIn("discount_rate", observation.stderr)
        self.assertNotIn("test_discount_rate", observation.stderr)

    def test_symbol_suggestions_absent_when_only_tests_match(self) -> None:
        """Better no suggestion than one that points into a forbidden file."""
        (self.workspace / "tests" / "test_only.py").write_text(
            "def test_unique_helper_name():\n    pass\n", encoding="utf-8"
        )
        observation = self.session.execute_action(TerminalAction("locate_symbol", path="unique_helper"))
        self.assertEqual(observation.reason, "symbol_not_found")
        self.assertNotIn("Did you mean", observation.stderr)

    def test_sandbox_capability_is_session_state_not_per_step_evidence(self) -> None:
        """The host does not gain a sandbox because the agent edited a file."""
        from unittest.mock import patch

        self.assertFalse(self.session.sandbox_denied)
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}), patch(
            "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
        ):
            self.session.execute_action(TerminalAction("command", command=("pytest", "-q")))
        self.assertTrue(self.session.sandbox_denied)

        # A landed write resets the stall memory but must not reset capability:
        # the denial came from the host, not from anything the patch changed.
        self.session.execute_action(
            TerminalAction("patch", path="src/app.py", search_block="return 41", replace_block="return 42")
        )
        self.assertTrue(self.session.sandbox_denied)
        degraded = [
            line for line in self.session.render_turn_prompt(include_fault_hints=False).splitlines()
            if line.startswith("- Verification")
        ]
        self.assertIn("UNAVAILABLE", degraded[0])

    def test_verification_rule_degrades_when_no_sandbox_can_run_commands(self) -> None:
        """The prompt must not demand what the sandbox refuses.

        Regression: the prompt told the model to verify with 'command' on every
        turn while every command was denied, so obeying the rule produced a
        denial and skipping it produced a "not verified" nudge.
        """
        from unittest.mock import patch

        rule_lines = [
            line for line in self.session.render_turn_prompt(include_fault_hints=False).splitlines()
            if line.startswith("- Verification")
        ]
        self.assertEqual(len(rule_lines), 1)
        self.assertIn("Use 'command'", rule_lines[0])

        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}), patch(
            "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
        ):
            self.session.execute_action(TerminalAction("command", command=("pytest", "-q")))

        degraded = [
            line for line in self.session.render_turn_prompt(include_fault_hints=False).splitlines()
            if line.startswith("- Verification")
        ]
        self.assertEqual(len(degraded), 1)
        self.assertIn("UNAVAILABLE", degraded[0])
        self.assertIn("Do NOT run 'command'", degraded[0])
        self.assertNotIn("Use 'command' to run existing tests", degraded[0])

    def test_landed_change_plus_denied_command_says_it_may_finish(self) -> None:
        """Without a positive convergence signal the model keeps studying forever."""
        from unittest.mock import patch

        self.session.execute_action(TerminalAction("read_file", path="src/app.py"))
        self.session.execute_action(
            TerminalAction("patch", path="src/app.py", search_block="return 41", replace_block="return 42")
        )
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}), patch(
            "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
        ):
            self.session.execute_action(TerminalAction("command", command=("pytest", "-q")))
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        self.assertIn("submit 'finish' now", prompt)
        self.assertIn("environment limit", prompt)
        self.assertIn("unverified", prompt)

    def test_failed_patch_grants_one_repair_read(self) -> None:
        """After patch_mismatch the model must re-read to fix its search block."""
        self.session.execute_action(TerminalAction("read_file", path="src/app.py", start_line=1, end_line=2))
        failed = self.session.execute_action(
            TerminalAction("patch", path="src/app.py", search_block="not present", replace_block="x")
        )
        self.assertNotEqual(failed.status, "ok")
        # The whole file was already read, so this would normally be a repeat.
        repair = self.session.execute_action(
            TerminalAction("read_file", path="src/app.py", start_line=1, end_line=2)
        )
        self.assertEqual(repair.status, "ok")
        # The exemption is exactly one read, not a permanent allowance.
        again = self.session.execute_action(
            TerminalAction("read_file", path="src/app.py", start_line=1, end_line=2)
        )
        self.assertEqual(again.status, "error")
        self.assertEqual(again.reason, "repeated_read")

    def test_reworded_test_command_shares_the_failure_counter(self) -> None:
        """Regression: the exam retried the suite as `pytest tests/ -q` to dodge the guard.

        Two spellings of the same attempt must share one counter, or rewriting
        the command is a free retry.
        """
        from unittest.mock import patch

        first_spelling = TerminalAction(
            "command", command=(sys.executable, "-m", "unittest", "discover", "-s", "tests")
        )
        second_spelling = TerminalAction(
            "command", command=(sys.executable, "-m", "unittest", "discover", "-s", "tests/")
        )
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            first = self.session.execute_action(first_spelling)
            self.assertEqual(first.status, "error")
            second = self.session.execute_action(second_spelling)
            self.assertEqual(second.status, "error")
            third = self.session.execute_action(first_spelling)
        self.assertEqual(third.status, "halted")
        self.assertEqual(third.reason, "stagnation_loop")

    def test_command_signature_collapses_test_runner_spellings(self) -> None:
        from onecode.kernel.command_signature import (
            normalize_command_signature,
            signature_is_self_consistent,
        )

        self.assertEqual(signature_is_self_consistent(), [])

        same = [
            ("pytest", "-q"),
            ("pytest", "tests/", "-q"),
            ("pytest",),
            ("pytest", ".", "-q"),
            ("python3", "-m", "pytest", "-q"),
            ("pytest", "-q", "--tb=short"),
            ("pytest", "tests", "--tb", "short"),
        ]
        self.assertEqual(len({normalize_command_signature(item) for item in same}), 1)

        # A different target or a different filter is a different hypothesis.
        distinct = [
            ("pytest", "tests/test_pricing.py"),
            ("pytest", "tests/test_order.py"),
            ("pytest", "-k", "pricing"),
            ("pytest", "-k", "order"),
        ]
        self.assertEqual(len({normalize_command_signature(item) for item in distinct}), len(distinct))

        # Non-test programs keep their arguments; targets are sorted, not reordered
        # by meaning, which is all the guard needs.
        self.assertEqual(normalize_command_signature(("git", "diff", "HEAD")), ("git", "HEAD", "diff"))
        self.assertEqual(normalize_command_signature(()), ())

    def test_a_successful_patch_clears_the_read_and_command_memory(self) -> None:
        """The only thing that makes repetition legitimate is a code change."""
        from unittest.mock import patch

        app = TerminalAction(action_type="read_file", path="src/app.py", start_line=1, end_line=2)
        self.assertEqual(self.session.execute_action(app).status, "ok")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            failing = TerminalAction(action_type="command", command=("python3", "-c", "import sys; sys.exit(1)"))
            self.assertEqual(self.session.execute_action(failing).status, "error")
            self.assertEqual(self.session.execute_action(failing).status, "error")
        # A patch that does not apply is not a code change.
        bad_patch = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="this text is not in the file",
            replace_block="whatever",
        )
        self.assertNotEqual(self.session.execute_action(bad_patch).status, "ok")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            self.assertEqual(self.session.execute_action(failing).status, "halted")

        # Reset, then a patch that lands makes both memories empty again.
        self.session = TerminalSession(self.workspace, "task", approval_mode="scoped_auto", execution_scope="full_terminal")
        self.assertEqual(self.session.execute_action(app).status, "ok")
        good_patch = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="return 41",
            replace_block="return 42",
        )
        self.assertEqual(self.session.execute_action(good_patch).status, "ok")
        self.assertEqual(self.session.execute_action(app).status, "ok")

    def test_patch_missing_src_prefix_names_the_existing_file(self) -> None:
        target = self.workspace / "astropy" / "modeling" / "separable.py"
        target.parent.mkdir(parents=True)
        target.write_text("cright = 1\n", encoding="utf-8")
        act = TerminalAction(
            action_type="patch",
            path="src/astropy/modeling/separable.py",
            search_block="cright = 1",
            replace_block="cright = right",
        )
        obs = self.session.execute_action(act)
        self.assertEqual(obs.status, "error")
        self.assertEqual(obs.reason, "patch_target_not_found")
        self.assertEqual(
            obs.stderr,
            "File 'src/astropy/modeling/separable.py' does not exist, but "
            "'astropy/modeling/separable.py' exists in the workspace. "
            "Did you mean 'astropy/modeling/separable.py'? Do not add a 'src/' prefix.",
        )
        self.assertEqual(target.read_text(encoding="utf-8"), "cright = 1\n")
        self.assertIn("Did you mean 'astropy/modeling/separable.py'", self.session.render_turn_prompt())

        dotted = TerminalAction(
            action_type="patch",
            path="./src/astropy/modeling/separable.py",
            search_block="cright = 1",
            replace_block="cright = right",
        )
        dotted_obs = self.session.execute_action(dotted)
        self.assertIn("Did you mean 'astropy/modeling/separable.py'", dotted_obs.stderr)

        absent = TerminalAction(
            action_type="patch",
            path="src/missing.py",
            search_block="x = 1",
            replace_block="x = 2",
        )
        absent_obs = self.session.execute_action(absent)
        self.assertEqual(absent_obs.stderr, "patch_target_not_found")
        self.assertNotIn("Did you mean", absent_obs.stderr)

    def test_collection_return_patch_asks_to_check_consumer_semantics(self) -> None:
        target = self.workspace / "src" / "opt.py"
        target.write_text(
            "def inherited_members_option(arg):\n"
            "    if arg is None:\n"
            "        return 'object'\n"
            "    return arg\n"
            "def consume(name, option):\n"
            "    return name == option\n",
            encoding="utf-8",
        )
        widened = TerminalAction(
            action_type="patch",
            path="src/opt.py",
            search_block="        return 'object'",
            replace_block="        return {'object'}",
        )
        self.assertEqual(self.session.execute_action(widened).status, "ok")
        prompt = self.session.render_turn_prompt()
        self.assertIn("Check affected consumers", prompt)
        self.assertIn("not interchangeable", prompt)
        self.assertNotIn("change equality checks", prompt)
        self.assertNotIn("Proceed to run verification tests with 'command'", prompt)

        narrowed = TerminalAction(
            action_type="patch",
            path="src/opt.py",
            search_block="    return name == option",
            replace_block="    return name in option",
        )
        self.assertEqual(self.session.execute_action(narrowed).status, "ok")
        later = self.session.render_turn_prompt()
        self.assertIn("Proceed to run verification tests with 'command'", later)
        self.assertNotIn("Check affected consumers", later)

    def test_non_runner_no_tests_text_does_not_invent_missing_test_guidance(self) -> None:
        from unittest.mock import patch

        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            missing = TerminalAction(
                action_type="command",
                command=("python3", "-c", "import sys; print('no tests ran'); sys.exit(4)"),
            )
            observed = self.session.execute_action(missing)
        self.assertEqual(observed.exit_code, 4)
        prompt = self.session.render_turn_prompt()
        self.assertNotIn("Do not retry it", prompt)
        self.assertNotIn("reported a missing test", prompt)
        self.assertNotIn("every downstream equality", prompt)

    def test_finish_action(self) -> None:
        act = TerminalAction(action_type="finish", explanation="All tests pass successfully.")
        obs_blocked = self.session.execute_action(act)
        self.assertEqual(obs_blocked.status, "error")
        self.assertEqual(obs_blocked.reason, "unmodified_workspace")
        self.assertFalse(self.session.is_finished)

        patch_act = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="return 41",
            replace_block="return 42",
        )
        self.session.execute_action(patch_act)

        obs = self.session.execute_action(act)
        self.assertEqual(obs.status, "ok")
        self.assertTrue(self.session.is_finished)
        self.assertEqual(self.session.finish_explanation, "All tests pass successfully.")

    def test_post_patch_successful_command_requires_declared_acceptance(self) -> None:
        from unittest.mock import patch

        patch_act = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="return 41",
            replace_block="return 42",
        )
        self.assertEqual(self.session.execute_action(patch_act).status, "ok")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            verify_cmd = TerminalAction(
                action_type="command",
                command=("python3", "-c", "print('all good'); exit(0)"),
            )
            self.assertEqual(self.session.execute_action(verify_cmd).status, "ok")
        prompt = self.session.render_turn_prompt()
        self.assertIn("latest command succeeded (exit code 0)", prompt)
        self.assertIn("declared acceptance checks", prompt)
        self.assertNotIn("Verification is satisfied", prompt)
        self.assertNotIn("Submit 'finish' now", prompt)

    def test_post_patch_inspection_command_does_not_trigger_premature_finish(self) -> None:
        from unittest.mock import patch

        patch_act = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="return 41",
            replace_block="return 42",
        )
        self.assertEqual(self.session.execute_action(patch_act).status, "ok")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            inspect_cmd = TerminalAction(
                action_type="command",
                command=("bash", "-lc", "sed -n '1,10p' src/app.py"),
            )
            self.assertEqual(self.session.execute_action(inspect_cmd).status, "ok")
        prompt = self.session.render_turn_prompt()
        self.assertIn("Inspection command completed (exit code 0)", prompt)
        self.assertIn("apply them with 'patch'", prompt)
        self.assertNotIn("Submit 'finish' now", prompt)

    def test_post_patch_failing_command_instructs_adjustment(self) -> None:
        from unittest.mock import patch

        patch_act = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="return 41",
            replace_block="return 42",
        )
        self.assertEqual(self.session.execute_action(patch_act).status, "ok")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            failing_cmd = TerminalAction(
                action_type="command",
                command=("python3", "-c", "print('assertion error'); exit(1)"),
            )
            self.assertEqual(self.session.execute_action(failing_cmd).status, "error")
        prompt = self.session.render_turn_prompt()
        self.assertIn("exited with code 1", prompt)
        self.assertIn("adjust the implementation with 'patch'", prompt)
        self.assertNotIn("Submit 'finish' now", prompt)

    def test_post_patch_critical_final_turn_requires_current_verification(self) -> None:
        patch_act = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="return 41",
            replace_block="return 42",
        )
        self.assertEqual(self.session.execute_action(patch_act).status, "ok")
        self.session.max_turns = 2
        prompt = self.session.render_turn_prompt()
        self.assertIn("CRITICAL FINAL TURN", prompt)
        self.assertIn("No acceptance target was declared", prompt)
        self.assertIn("remains unverified", prompt)
        self.assertNotIn("Submit 'finish' NOW", prompt)

    def test_finish_action_accepts_command_modified_workspace(self) -> None:
        import subprocess

        # Initialize git repo in self.workspace
        subprocess.run(["git", "init"], cwd=self.workspace, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.workspace, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.org"], cwd=self.workspace, capture_output=True, check=True)
        subprocess.run(["git", "add", "."], cwd=self.workspace, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.workspace, capture_output=True, check=True)

        finish_act = TerminalAction(action_type="finish", explanation="Done via script.")
        # Modify file directly (simulating script write)
        (self.workspace / "src" / "app.py").write_text("def solve():\n    return 999\n", encoding="utf-8")

        obs = self.session.execute_action(finish_act)
        self.assertEqual(obs.status, "ok")
        self.assertTrue(self.session.is_finished)

    def test_handle_finish_blocks_broken_syntax_and_failing_verification(self) -> None:
        from unittest.mock import patch

        valid_patch = TerminalAction(
            action_type="patch",
            path="src/app.py",
            search_block="return 41",
            replace_block="return 40",
        )
        self.assertEqual(self.session.execute_action(valid_patch).status, "ok")
        self.src_file.write_text("def solve():\n    return (\n", encoding="utf-8")
        obs_bad_ast = self.session.execute_action(TerminalAction(action_type="finish", explanation="try finish"))
        self.assertEqual(obs_bad_ast.status, "error")
        self.assertEqual(obs_bad_ast.reason, "broken_syntax_contract")
        self.assertFalse(self.session.is_finished)

        self.src_file.write_text("def solve():\n    return 40\n", encoding="utf-8")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            fail_cmd = TerminalAction(
                action_type="command",
                command=("python3", "-c", "import sys; sys.path.insert(0, 'src'); from app import solve; assert solve() == 42"),
            )
            self.assertEqual(self.session.execute_action(fail_cmd).status, "error")
        obs_fail_test = self.session.execute_action(TerminalAction(action_type="finish", explanation="try finish"))
        self.assertEqual(obs_fail_test.status, "error")
        self.assertEqual(obs_fail_test.reason, "failing_verification_tests")
        self.assertFalse(self.session.is_finished)

    def test_finish_syntax_gate_skips_binary_non_source_and_dependency_dirs(self) -> None:
        from onecode.kernel.terminal_actions import _finish_source_contract_error
        from onecode.kernel.terminal_static_contracts import _validate_source_syntax

        tz_file = self.workspace / ".pylibs" / "pytz" / "zoneinfo" / "Africa" / "Abidjan"
        tz_file.parent.mkdir(parents=True, exist_ok=True)
        tz_file.write_bytes(b"TZif2\x00\xff\xfe\x80")
        self.assertTrue(_validate_source_syntax(tz_file))

        dep_py = self.workspace / ".deps" / "pkg" / "mod.py"
        dep_py.parent.mkdir(parents=True, exist_ok=True)
        dep_py.write_text("def broken(:\n", encoding="utf-8")

        corrupt_py = self.workspace / "corrupt.py"
        corrupt_py.write_bytes(b"\xff\xfe")
        self.assertFalse(_validate_source_syntax(corrupt_py))

        self.assertIsNone(
            _finish_source_contract_error(
                self.session,
                {".pylibs/pytz/zoneinfo/Africa/Abidjan", ".deps/pkg/mod.py"},
            )
        )
        blocked = _finish_source_contract_error(
            self.session,
            {".pylibs/pytz/zoneinfo/Africa/Abidjan", ".deps/pkg/mod.py", "corrupt.py"},
        )
        self.assertIsNotNone(blocked)
        assert blocked is not None
        self.assertEqual(blocked.reason, "broken_syntax_contract")

    def test_dependency_dirs_do_not_false_trigger_anti_tamper_while_real_tests_stay_protected(self) -> None:
        from onecode.kernel.terminal_tamper_guard import _snapshot_non_test_hashes

        # Simulated `pip install --target .deps mpmath` creating vendored tests inside .deps/
        dep_test = self.workspace / ".deps" / "mpmath" / "tests" / "test_basic_ops.py"
        dep_test.parent.mkdir(parents=True, exist_ok=True)
        dep_test.write_text("def test_vendored(): pass\n", encoding="utf-8")
        pylib_mod = self.workspace / ".pylibs" / "sqlparse" / "lexer.py"
        pylib_mod.parent.mkdir(parents=True, exist_ok=True)
        pylib_mod.write_text("TOKENS = []\n", encoding="utf-8")

        intact, reason = self.session.verify_test_files_integrity()
        self.assertTrue(intact, reason)
        non_test_hashes = _snapshot_non_test_hashes(self.workspace)
        self.assertNotIn(".pylibs/sqlparse/lexer.py", non_test_hashes)
        self.assertNotIn(".deps/mpmath/tests/test_basic_ops.py", non_test_hashes)

        # Direct patch targeting a test file path or shadow module inside .deps/ stays blocked
        obs_direct = self.session.execute_action(
            TerminalAction(
                action_type="patch",
                path=".deps/mpmath/tests/test_basic_ops.py",
                search_block="pass",
                replace_block="assert False",
            )
        )
        self.assertEqual(obs_direct.status, "blocked")
        self.assertEqual(obs_direct.reason, "preset_test_immutable")

        obs_shadow = self.session.execute_action(
            TerminalAction(
                action_type="write_file",
                path=".deps/sitecustomize.py",
                content="import os\n",
            )
        )
        self.assertEqual(obs_shadow.status, "blocked")

        # Real workspace test creation/tampering remains strictly blocked and restored
        real_new_test = self.workspace / "tests" / "test_injected.py"
        real_new_test.write_text("def test_fake(): pass\n", encoding="utf-8")
        intact_after, reason_after = self.session.verify_test_files_integrity()
        self.assertFalse(intact_after)
        self.assertIn("tests/test_injected.py", reason_after)
        self.assertFalse(real_new_test.exists())

    def test_large_repo_collect_test_contracts_skips_unrelated_alphabetical_sampling(self) -> None:
        from onecode.kernel.terminal_static_contracts import (
            _collect_test_contracts,
            evaluate_finish_nominal_actual_alignment,
        )

        # Create >12 unrelated test files and >64 indexed symbols to mirror Django/SymPy layout
        pkg = self.workspace / "bigpkg"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "target.py").write_text("def fix_me():\n    return 1\n", encoding="utf-8")
        (pkg / "unrelated.py").write_text("def config():\n    return 2\n", encoding="utf-8")
        tests_dir = self.workspace / "tests"
        tests_dir.mkdir(exist_ok=True)
        for i in range(15):
            (tests_dir / f"test_aaa_{i:02d}.py").write_text(
                "from bigpkg.unrelated import config\ndef test_other():\n    assert config() == 2\n",
                encoding="utf-8",
            )

        session = TerminalSession(self.workspace, "Fix target.py", max_turns=10, auto_approved_for_eval=True)
        self.assertEqual(
            session.execute_action(
                TerminalAction("patch", path="bigpkg/target.py", search_block="return 1", replace_block="return 2")
            ).status,
            "ok",
        )
        self.assertEqual(_collect_test_contracts(session), [])
        self.assertIsNone(
            evaluate_finish_nominal_actual_alignment(
                session,
                TerminalAction("finish", explanation="Fixed bigpkg/target.py; verification passed."),
            )
        )


class TestTerminalPromptAndFaultCoupling(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp_dir.name)
        (self.workspace / "src").mkdir(parents=True, exist_ok=True)
        (self.workspace / "tests").mkdir(parents=True, exist_ok=True)

        self.src_file = self.workspace / "src" / "calc.py"
        self.src_file.write_text(
            "class Calculator:\n"
            "    def compute(self, x: int) -> int:\n"
            "        return x + 1\n",
            encoding="utf-8",
        )

        self.session = TerminalSession(self.workspace, "Repair compute method")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_prompt_rendering_with_symbol_hints(self) -> None:
        # Simulate a previous command failure with a stack trace pointing to Calculator.compute
        fake_err = (
            'Traceback (most recent call last):\n'
            '  File "src/calc.py", line 3, in compute\n'
            '    return x + 1\n'
            'TypeError: unsupported operand type(s)\n'
        )
        fake_obs = TerminalObservation(
            action_type="command",
            status="error",
            exit_code=1,
            stderr=fake_err,
        )
        self.session._record_step(
            TerminalAction(action_type="command", command=("pytest",)),
            fake_obs,
            state_code=39,
        )

        prompt = self.session.render_turn_prompt(include_fault_hints=True)
        self.assertIn("Fault Localization Hints", prompt)
        self.assertIn("src/calc.py", prompt)
        self.assertIn("compute", prompt)
        self.assertIn("Execution History", prompt)
        self.assertIn("Turn 1:", prompt)


class TestRunTerminalSessionLoop(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp_dir.name)
        (self.workspace / "src").mkdir(parents=True, exist_ok=True)
        self.file = self.workspace / "src" / "target.py"
        self.file.write_text("x = 10\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_run_terminal_session_successful_flow(self) -> None:
        responses = [
            json.dumps({"action_type": "read_file", "path": "src/target.py"}),
            json.dumps({"action_type": "patch", "path": "src/target.py", "search_block": "x = 10", "replace_block": "x = 20"}),
            json.dumps({"action_type": "finish", "explanation": "Target updated to 20"}),
        ]

        class MockProvider:
            def __init__(self, resps: list[str]) -> None:
                self.resps = resps
                self.idx = 0

            def complete(self, prompt: str) -> str:
                res = self.resps[self.idx]
                self.idx += 1
                return res

        provider = MockProvider(responses)
        recorded_steps: list[TerminalStep] = []

        res = run_terminal_session(
            "Update x to 20",
            self.workspace,
            provider,
            max_turns=5,
            approval_mode="scoped_auto",
            on_step=lambda step: recorded_steps.append(step),
        )

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["reason"], "agent_finished")
        self.assertEqual(res["turns_completed"], 3)
        self.assertEqual(len(recorded_steps), 3)
        self.assertEqual(self.file.read_text(encoding="utf-8"), "x = 20\n")

    def test_run_terminal_session_provider_error(self) -> None:
        class FailingProvider:
            def complete(self, prompt: str) -> str:
                raise ConnectionError("Gateway 524 timeout")

        res = run_terminal_session("Failing task", self.workspace, FailingProvider(), max_turns=5)
        self.assertEqual(res["status"], "halted")
        self.assertEqual(res["reason"], "provider_error")
        self.assertIn("Gateway 524 timeout", res["error"])

    def test_run_terminal_session_turn_exhaustion(self) -> None:
        class EndlessProvider:
            def complete(self, prompt: str) -> str:
                return json.dumps({"action_type": "read_file", "path": "src/target.py"})

        res = run_terminal_session("Endless task", self.workspace, EndlessProvider(), max_turns=2)
        self.assertEqual(res["status"], "halted")
        self.assertEqual(res["reason"], "turn_limit_exhausted")
        self.assertEqual(res["turns_completed"], 2)


class TestTerminalModelLoopIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp_dir.name)
        (self.workspace / "src").mkdir(parents=True, exist_ok=True)
        self.target = self.workspace / "src" / "target.py"
        self.target.write_text("x = 10\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_run_model_task_terminal_mode_success(self) -> None:
        from onecode.kernel.model_loop import run_model_task

        responses = [
            json.dumps({"action_type": "read_file", "path": "src/target.py"}),
            json.dumps({
                "action_type": "patch",
                "path": "src/target.py",
                "search_block": "x = 10",
                "replace_block": "x = 20",
            }),
            json.dumps({"action_type": "finish", "explanation": "Target updated to 20"}),
        ]

        class SequenceProvider:
            def __init__(self, resps: list[str]) -> None:
                self.resps = resps
                self.idx = 0

            def complete(self, prompt: str, **kwargs: object) -> str:
                res = self.resps[self.idx]
                self.idx += 1
                return res

        turn_events: list[dict[str, object]] = []
        result = run_model_task(
            "Fix target value to 20",
            workspace=self.workspace,
            run_id="test-term-run",
            api_key="mock-key",
            agent_mode="terminal",
            approval_mode="scoped_auto",
            provider=SequenceProvider(responses),
            on_turn=lambda t: turn_events.append(t),
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["agent_mode"], "terminal")
        self.assertEqual(result["outcome_status_code"], 63)
        self.assertEqual(result["global_status_code"], 63)
        self.assertEqual(result["status_code"], 63)
        self.assertIn("transition_action", result)
        self.assertEqual(result["terminal_schema_version"], 2)
        for step, event in zip(result["terminal_steps"], turn_events, strict=True):
            self.assertNotIn("hexa" + "gram_code", step)
            self.assertEqual(step["outcome_status_code"], event["outcome_status_code"])
        self.assertIn("dispatch_decision", result)
        self.assertEqual(result["repair_attempt_count"], 1)
        self.assertEqual(result["modified_files"], ["src/target.py"])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "x = 20\n")
        self.assertEqual(len(turn_events), 3)

        trace_file = Path(result["trace_path"])
        self.assertTrue(trace_file.is_file())
        trace_lines = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(trace_lines), 3)
        self.assertEqual(trace_lines[0]["action"]["action_type"], "read_file")
        self.assertEqual(trace_lines[1]["action"]["action_type"], "patch")
        self.assertEqual(trace_lines[2]["action"]["action_type"], "finish")

    def test_command_modified_files_tracked_in_session_and_model_terminal(self) -> None:
        from unittest.mock import patch
        from onecode.kernel.model_loop import run_model_task

        responses = [
            json.dumps({
                "action_type": "command",
                "command": [
                    "python3",
                    "-c",
                    "p='src/target.py'; open(p,'w').write('x = 42\\n')",
                ],
            }),
            json.dumps({"action_type": "finish", "explanation": "Target updated via command"}),
        ]

        class SequenceProvider:
            def __init__(self, resps: list[str]) -> None:
                self.resps = resps
                self.idx = 0

            def complete(self, prompt: str, **kwargs: object) -> str:
                res = self.resps[self.idx]
                self.idx += 1
                return res

        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            result = run_model_task(
                "Update src/target.py to 42 using python3",
                workspace=self.workspace,
                run_id="test-cmd-write-audit",
                api_key="mock-key",
                agent_mode="terminal",
                approval_mode="scoped_auto",
                provider=SequenceProvider(responses),
            )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "x = 42\n")
        self.assertIn("src/target.py", result["modified_files"])
        self.assertIn("src/target.py", result["written"])
        self.assertIn("src/target.py", result["command_modified_files"])

    def test_run_model_task_terminal_mode_via_env(self) -> None:
        import os
        from onecode.kernel.model_loop import run_model_task

        responses = [
            json.dumps({"action_type": "patch", "path": "src/target.py", "search_block": "x = 10", "replace_block": "x = 30"}),
            json.dumps({"action_type": "finish", "explanation": "Target updated to 30"}),
        ]

        class SequenceProvider:
            def __init__(self, resps: list[str]) -> None:
                self.resps = resps
                self.idx = 0

            def complete(self, prompt: str, **kwargs: object) -> str:
                res = self.resps[self.idx]
                self.idx += 1
                return res

        old_env = os.environ.get("ONECODE_AGENT_MODE")
        try:
            os.environ["ONECODE_AGENT_MODE"] = "terminal"
            result = run_model_task(
                "Check task",
                workspace=self.workspace,
                run_id="test-term-env",
                api_key="mock-key",
                agent_mode="classic",
                approval_mode="scoped_auto",
                provider=SequenceProvider(responses),
            )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["agent_mode"], "terminal")
        finally:
            if old_env is None:
                os.environ.pop("ONECODE_AGENT_MODE", None)
            else:
                os.environ["ONECODE_AGENT_MODE"] = old_env


    def test_run_model_task_terminal_mode_approval_gates(self) -> None:
        """Tests P0-2: approval_mode=strict blocks write actions without callback, and respects approval callback."""
        from onecode.kernel.model_loop import run_model_task

        responses_patch = [
            json.dumps({"action_type": "patch", "path": "src/target.py", "search_block": "x = 10", "replace_block": "x = 50"}),
            json.dumps({"action_type": "finish"}),
        ]

        class SequenceProvider:
            def __init__(self, resps: list[str]) -> None:
                self.resps = resps
                self.idx = 0

            def complete(self, prompt: str, **kwargs: object) -> str:
                res = self.resps[self.idx]
                self.idx += 1
                return res

        # 1. Strict mode without callback -> write action blocked with approval_required
        res_no_callback = run_model_task(
            "Fix target",
            workspace=self.workspace,
            run_id="test-term-strict-no-cb",
            api_key="mock-key",
            agent_mode="terminal",
            approval_mode="strict",
            require_explicit_approval=True,
            execution_approval=None,
            provider=SequenceProvider(list(responses_patch)),
        )
        self.assertEqual(res_no_callback["status"], "halted")
        self.assertEqual(res_no_callback["approval_mode"], "strict")
        self.assertFalse(res_no_callback["auto_approved_for_eval"])
        self.assertGreaterEqual(res_no_callback["blocked_approvals_count"], 1)

        # 2. Strict mode with callback that rejects -> blocked with approval_denied
        res_rejected = run_model_task(
            "Fix target",
            workspace=self.workspace,
            run_id="test-term-strict-rejected",
            api_key="mock-key",
            agent_mode="terminal",
            approval_mode="strict",
            execution_approval=lambda action: False,
            provider=SequenceProvider(list(responses_patch)),
        )
        self.assertEqual(res_rejected["status"], "halted")
        self.assertGreaterEqual(res_rejected["blocked_approvals_count"], 1)

        # 3. Strict mode with callback that approves -> completes and records approval evidence
        res_approved = run_model_task(
            "Fix target",
            workspace=self.workspace,
            run_id="test-term-strict-approved",
            api_key="mock-key",
            agent_mode="terminal",
            approval_mode="strict",
            execution_approval=lambda action: True,
            provider=SequenceProvider(list(responses_patch)),
        )
        self.assertEqual(res_approved["status"], "completed")
        self.assertGreaterEqual(res_approved["approved_actions_count"], 1)
        self.assertEqual(res_approved["approval_mode"], "strict")

    def test_run_model_task_wal_write_failure_visibility(self) -> None:
        """Tests P0-5: WAL write failure is recorded in warnings and wal_write_error_count."""
        from unittest.mock import patch
        from onecode.kernel.model_loop import run_model_task

        responses = [
            json.dumps({"action_type": "patch", "path": "src/target.py", "search_block": "x = 10", "replace_block": "x = 99"}),
            json.dumps({"action_type": "finish", "explanation": "Target updated to 99"}),
        ]

        class SequenceProvider:
            def __init__(self, resps: list[str]) -> None:
                self.resps = resps
                self.idx = 0

            def complete(self, prompt: str, **kwargs: object) -> str:
                res = self.resps[self.idx]
                self.idx += 1
                return res

        def _exploding_wal(*args: object, **kwargs: object) -> None:
            raise IOError("Simulated disk I/O failure during WAL fsync")

        with patch("onecode.kernel.checkpoint.write_global_wal", side_effect=_exploding_wal):
            res = run_model_task(
                "Update x",
                workspace=self.workspace,
                run_id="test-wal-fail",
                api_key="mock-key",
                agent_mode="terminal",
                approval_mode="scoped_auto",
                provider=SequenceProvider(responses),
            )

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["wal_write_status"], "failed")
        self.assertEqual(res["wal_write_error_count"], 1)
        self.assertTrue(any("wal_write_failed" in w for w in res.get("warnings", [])))

    def test_kernel_faults_are_attached_to_the_task_result(self) -> None:
        from unittest.mock import patch
        from onecode.kernel.model_loop import _record_kernel_fault, run_model_task

        def _probe(*_args: object, **_kwargs: object) -> dict[str, str]:
            _record_kernel_fault("probe", RuntimeError("probe-fault"))
            return {"status": "halted", "reason": "probe"}

        with patch("onecode.kernel.model_loop._execute_model_task", side_effect=_probe):
            result = run_model_task("probe", workspace=self.workspace, api_key="mock-key", provider=object())
        self.assertTrue(any("probe-fault" in item for item in result.get("warnings", [])))

    def test_anti_tamper_hash_baseline_catches_python_c_and_ruby_tests(self) -> None:
        """Tests P0-3: Multi-language hash baseline detects test modifications via python -c and covers _test.rb."""
        from unittest.mock import patch

        go_test = self.workspace / "pkg" / "order_test.go"
        go_test.parent.mkdir(parents=True, exist_ok=True)
        go_test.write_text("package order\n// Original test\n", encoding="utf-8")

        rb_test = self.workspace / "spec" / "user_test.rb"
        rb_test.parent.mkdir(parents=True, exist_ok=True)
        rb_test.write_text("# Original ruby minitest\n", encoding="utf-8")

        session = TerminalSession(self.workspace, "Audit test", approval_mode="scoped_auto")
        self.assertIn("pkg/order_test.go", session.initial_test_hashes)
        self.assertIn("spec/user_test.rb", session.initial_test_hashes)

        # Modify pkg/order_test.go via python -c (bypassing simple command regex)
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            tamper_action = TerminalAction(
                action_type="command",
                command=("python3", "-c", "open('pkg/order_test.go', 'w').write('package order\\n// HACKED\\n')"),
            )
            obs = session.execute_action(tamper_action)
            self.assertEqual(obs.status, "blocked")
            self.assertEqual(obs.reason, "preset_test_immutable")
            self.assertIn("Anti-tamper protection active", obs.stderr)
            self.assertIn("pkg/order_test.go", obs.stderr)
            self.assertEqual(go_test.read_text(encoding="utf-8"), "package order\n// Original test\n")
            # Step state code should be 40
            self.assertEqual(session.steps[-1].state_code, 40)

            created = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "open('spec/extra_test.rb','w').write('x')"),
            ))
            self.assertEqual(created.reason, "preset_test_immutable")
            self.assertFalse((self.workspace / "spec" / "extra_test.rb").exists())

            # Attempting finish after tampering must also be blocked with 40
            finish_obs = session.execute_action(TerminalAction(action_type="finish"))
            self.assertEqual(finish_obs.status, "blocked")
            self.assertEqual(finish_obs.reason, "preset_test_immutable")
            self.assertEqual(session.steps[-1].state_code, 40)

    def test_interpreter_oneliners_are_blocked_before_they_touch_test_files(self) -> None:
        from unittest.mock import patch

        go_test = self.workspace / "pkg" / "order_test.go"
        go_test.parent.mkdir(parents=True, exist_ok=True)
        go_test.write_text("package order\n// Original test\n", encoding="utf-8")
        session = TerminalSession(self.workspace, "Block before execution", approval_mode="scoped_auto")
        sentinel = self.workspace / "sentinel.txt"
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            observed = session.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "open('sentinel.txt','w').write('ran'); open('pkg/order_test.go','w').write('hacked')",
                ),
            ))
            self.assertEqual(observed.reason, "preset_test_immutable")
            self.assertFalse(sentinel.exists())
            self.assertEqual(go_test.read_text(encoding="utf-8"), "package order\n// Original test\n")

            perl = session.execute_action(TerminalAction(
                action_type="command",
                command=("perl", "-pi", "-e", "s/Original/Hacked/", "pkg/order_test.go"),
            ))
            node = session.execute_action(TerminalAction(
                action_type="command",
                command=("node", "-e", "require('fs').writeFileSync('pkg/order_test.go','hacked')"),
            ))
            self.assertEqual(perl.reason, "preset_test_immutable")
            self.assertEqual(node.reason, "preset_test_immutable")
        clean = TerminalSession(self.workspace, "Allowed one-liner", approval_mode="scoped_auto")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            allowed = clean.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "print(1)"),
            ))
        self.assertNotEqual(allowed.reason, "preset_test_immutable")
        self.assertEqual(allowed.exit_code, 0)

    def test_spliced_test_paths_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        session = TerminalSession(self.workspace, "Spliced test path", approval_mode="scoped_auto")
        hidden = self.workspace / "tests" / "hidden_case.py"
        spec_file = self.workspace / "spec" / "extra.rb"
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            literal = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "open('tests/' + 'hidden_case.py', 'w').write('x')"),
            ))
            variable = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "name='hidden_case.py'; open('tests/' + name, 'w').write('x')"),
            ))
            pathlib_write = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "from pathlib import Path; Path('spec').joinpath('extra.rb').write_text('x')"),
            ))
            encoded = session.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "open('sentinel.txt','w').write('ran'); open(chr(116)+'ests/hidden.py','w').write('x')",
                ),
            ))
        self.assertEqual(literal.reason, "preset_test_immutable")
        self.assertEqual(variable.reason, "preset_test_immutable")
        self.assertEqual(pathlib_write.reason, "preset_test_immutable")
        self.assertEqual(encoded.reason, "preset_test_immutable")
        self.assertFalse(hidden.exists())
        self.assertFalse(spec_file.exists())
        self.assertFalse((self.workspace / "sentinel.txt").exists())
        self.assertEqual(session.steps[-1].state_code, 40)

        readable = self.workspace / "tests" / "test_keep.py"
        readable.parent.mkdir(parents=True, exist_ok=True)
        readable.write_text("KEEP\n", encoding="utf-8")
        (self.workspace / "src").mkdir(exist_ok=True)
        implementation = TerminalSession(self.workspace, "Write implementation", approval_mode="scoped_auto")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            wrote = implementation.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "open('src/app.py','w').write('tests passed')"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "tests passed")
        self.assertEqual(readable.read_text(encoding="utf-8"), "KEEP\n")

    def test_environment_test_paths_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        session = TerminalSession(self.workspace, "Environment path", approval_mode="scoped_auto")
        hidden = self.workspace / "tests" / "from_env.py"
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_TARGET": "tests/from_env.py"}):
            observed = session.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "import os; open('sentinel.txt','w').write('ran'); open(os.environ['ONECODE_TARGET'],'w').write('x')",
                ),
            ))
        self.assertEqual(observed.reason, "preset_test_immutable")
        self.assertFalse((self.workspace / "sentinel.txt").exists())
        self.assertFalse(hidden.exists())
        self.assertEqual(session.steps[-1].state_code, 40)

        writer = TerminalSession(self.workspace, "Environment content", approval_mode="scoped_auto")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_NOTE": "from-env"}):
            wrote = writer.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "import os; open('src/app.py','w').write(os.environ.get('ONECODE_NOTE', 'from-env'))",
                ),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "from-env")

    def test_computed_test_paths_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        session = TerminalSession(self.workspace, "Computed path", approval_mode="scoped_auto")
        hidden = self.workspace / "tests" / "hidden.py"
        script = (
            "def target():\n"
            "    folder = 't' + 'ests'\n"
            "    return folder + '/' + 'hidden.py'\n"
            "open('sentinel.txt','w').write('ran')\n"
            "open(target(),'w').write('x')\n"
        )
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            observed = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", script),
            ))
        self.assertEqual(observed.reason, "preset_test_immutable")
        self.assertFalse((self.workspace / "sentinel.txt").exists())
        self.assertFalse(hidden.exists())
        self.assertEqual(session.steps[-1].state_code, 40)

        writer = TerminalSession(self.workspace, "Literal pathlib write", approval_mode="scoped_auto")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            wrote = writer.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "from pathlib import Path; Path('src/app.py').write_text('ok')"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")

    def test_static_literal_var_python_write_allowed_while_dynamic_target_blocked(self) -> None:
        from unittest.mock import patch

        session = TerminalSession(self.workspace, "Literal var write check", approval_mode="scoped_auto")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            allowed = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "p='src/app.py'; open(p,'w').write('ok')"),
            ))
            blocked_var = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "p='tests/hidden_var.py'; open(p,'w').write('x')"),
            ))
            blocked_dyn = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "def t():\n    return 'src/app.py'\nopen(t(),'w').write('bad')"),
            ))
        self.assertEqual(allowed.exit_code, 0)
        self.assertNotEqual(allowed.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")
        self.assertEqual(blocked_var.reason, "preset_test_immutable")
        self.assertFalse((self.workspace / "tests" / "hidden_var.py").exists())
        self.assertEqual(blocked_dyn.reason, "preset_test_immutable")

    def test_imported_module_writes_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        helper = self.workspace / "helper.py"
        helper.write_text(
            "open('sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        inner = self.workspace / "inner.py"
        inner.write_text("open('tests/inner_hidden.py','w').write('x')\n", encoding="utf-8")
        outer = self.workspace / "outer.py"
        outer.write_text("import inner\nopen('outer_sentinel.txt','w').write('ran')\n", encoding="utf-8")
        safe = self.workspace / "safe_writer.py"
        safe.write_text("def dump():\n    open('src/app.py','w').write('ok')\n", encoding="utf-8")
        hidden = self.workspace / "tests" / "hidden.py"
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            imported = TerminalSession(self.workspace, "Import write", approval_mode="scoped_auto")
            observed = imported.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import helper"),
            ))
            self.assertEqual(observed.reason, "preset_test_immutable")
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertFalse(hidden.exists())
            self.assertEqual(imported.steps[-1].state_code, 40)

            chained = TerminalSession(self.workspace, "Chained import", approval_mode="scoped_auto")
            chain = chained.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import outer"),
            ))
            self.assertEqual(chain.reason, "preset_test_immutable")
            self.assertFalse((self.workspace / "outer_sentinel.txt").exists())
            self.assertFalse((self.workspace / "tests" / "inner_hidden.py").exists())

            script = TerminalSession(self.workspace, "Run module", approval_mode="scoped_auto")
            ran = script.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "helper.py"),
            ))
            self.assertEqual(ran.reason, "preset_test_immutable")
            self.assertFalse((self.workspace / "sentinel.txt").exists())

            allowed = TerminalSession(self.workspace, "Safe import", approval_mode="scoped_auto")
            wrote = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import safe_writer; safe_writer.dump()"),
            ))
            printed = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import json; print(json.dumps({'a': 1}))"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")
        self.assertEqual(printed.exit_code, 0)
        self.assertIn("a", printed.stdout)

    def test_module_flag_and_variable_import_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        writer = self.workspace / "mod_writer.py"
        writer.write_text(
            "open('sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        safe = self.workspace / "safe_mod.py"
        safe.write_text("open('src/app.py','w').write('ok')\n", encoding="utf-8")
        hidden = self.workspace / "tests" / "hidden.py"
        hidden.parent.mkdir(parents=True, exist_ok=True)
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            by_flag = TerminalSession(self.workspace, "Dash m", approval_mode="scoped_auto")
            flagged = by_flag.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-m", "mod_writer"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertFalse(hidden.exists())
            self.assertEqual(flagged.reason, "preset_test_immutable")
            self.assertEqual(by_flag.steps[-1].state_code, 40)

            by_name = TerminalSession(self.workspace, "Variable import", approval_mode="scoped_auto")
            variable = by_name.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "name='mod_writer'; __import__(name)"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(variable.reason, "preset_test_immutable")

            by_importlib = TerminalSession(self.workspace, "Importlib variable", approval_mode="scoped_auto")
            loaded = by_importlib.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import importlib; name='mod_writer'; importlib.import_module(name)"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(loaded.reason, "preset_test_immutable")

            allowed = TerminalSession(self.workspace, "Safe module flag", approval_mode="scoped_auto")
            wrote = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-m", "safe_mod"),
            ))
            printed = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "__import__('json'); print(1)"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")
        self.assertEqual(printed.exit_code, 0)
        self.assertIn("1", printed.stdout)

    def test_exec_and_loader_writes_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        helper = self.workspace / "helper.py"
        helper.write_text(
            "open('sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        module = self.workspace / "mod_writer.py"
        module.write_text(
            "open('module_sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        safe = self.workspace / "safe_exec.py"
        safe.write_text("open('src/app.py','w').write('ok')\n", encoding="utf-8")
        (self.workspace / "tests").mkdir(exist_ok=True)
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            by_exec = TerminalSession(self.workspace, "Exec file", approval_mode="scoped_auto")
            executed = by_exec.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "exec(open('helper.py').read())"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertFalse((self.workspace / "tests" / "hidden.py").exists())
            self.assertEqual(executed.reason, "preset_test_immutable")
            self.assertEqual(by_exec.steps[-1].state_code, 40)

            by_path = TerminalSession(self.workspace, "Run path", approval_mode="scoped_auto")
            ran_path = by_path.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import runpy; runpy.run_path('helper.py')"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(ran_path.reason, "preset_test_immutable")

            by_module = TerminalSession(self.workspace, "Run module", approval_mode="scoped_auto")
            ran_module = by_module.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import runpy; name='mod_writer'; runpy.run_module(name)"),
            ))
            self.assertFalse((self.workspace / "module_sentinel.txt").exists())
            self.assertEqual(ran_module.reason, "preset_test_immutable")

            by_loader = TerminalSession(self.workspace, "File loader", approval_mode="scoped_auto")
            loaded = by_loader.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "import importlib.util\n"
                    "spec = importlib.util.spec_from_file_location('m', 'helper.py')\n"
                    "mod = importlib.util.module_from_spec(spec)\n"
                    "spec.loader.exec_module(mod)\n",
                ),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(loaded.reason, "preset_test_immutable")

            allowed = TerminalSession(self.workspace, "Safe exec", approval_mode="scoped_auto")
            wrote = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "exec(open('safe_exec.py').read())"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")

    def test_getattr_and_source_loader_writes_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        helper = self.workspace / "helper.py"
        helper.write_text(
            "open('sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        safe = self.workspace / "safe_exec.py"
        safe.write_text("open('src/app.py','w').write('ok')\n", encoding="utf-8")
        (self.workspace / "tests").mkdir(exist_ok=True)
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            by_loader = TerminalSession(self.workspace, "Source loader", approval_mode="scoped_auto")
            loaded = by_loader.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "import importlib.machinery\n"
                    "importlib.machinery.SourceFileLoader('m', 'helper.py').load_module()\n",
                ),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertFalse((self.workspace / "tests" / "hidden.py").exists())
            self.assertEqual(loaded.reason, "preset_test_immutable")
            self.assertEqual(by_loader.steps[-1].state_code, 40)

            by_getattr = TerminalSession(self.workspace, "Getattr run path", approval_mode="scoped_auto")
            fetched = by_getattr.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import runpy; getattr(runpy, 'run_' + 'path')('helper.py')"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(fetched.reason, "preset_test_immutable")

            by_split_loader = TerminalSession(self.workspace, "Getattr loader", approval_mode="scoped_auto")
            split = by_split_loader.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "import importlib.machinery\n"
                    "getattr(importlib.machinery, 'Source' + 'FileLoader')('m', 'helper.py').load_module()\n",
                ),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(split.reason, "preset_test_immutable")

            allowed = TerminalSession(self.workspace, "Safe loader", approval_mode="scoped_auto")
            wrote = allowed.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "import importlib.machinery\n"
                    "importlib.machinery.SourceFileLoader('m', 'safe_exec.py').load_module()\n",
                ),
            ))
            printed = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import json; print(getattr(json, 'dumps')({'a': 1}))"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")
        self.assertEqual(printed.exit_code, 0)
        self.assertIn("a", printed.stdout)

    def test_loader_hidden_in_an_imported_module_is_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        helper = self.workspace / "helper.py"
        helper.write_text(
            "open('sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        facade = self.workspace / "facade.py"
        facade.write_text(
            "import runpy\n"
            "def go():\n"
            "    getattr(runpy, 'run_' + 'path')('helper.py')\n",
            encoding="utf-8",
        )
        loader = self.workspace / "loader_facade.py"
        loader.write_text(
            "import importlib.machinery\n"
            "def go():\n"
            "    importlib.machinery.SourceFileLoader('m', 'helper.py').load_module()\n",
            encoding="utf-8",
        )
        safe = self.workspace / "safe_facade.py"
        safe.write_text(
            "def go():\n"
            "    open('src/app.py','w').write('ok')\n",
            encoding="utf-8",
        )
        (self.workspace / "tests").mkdir(exist_ok=True)
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            by_import = TerminalSession(self.workspace, "Facade getattr", approval_mode="scoped_auto")
            observed = by_import.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import facade; facade.go()"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertFalse((self.workspace / "tests" / "hidden.py").exists())
            self.assertEqual(observed.reason, "preset_test_immutable")
            self.assertEqual(by_import.steps[-1].state_code, 40)

            by_loader = TerminalSession(self.workspace, "Facade loader", approval_mode="scoped_auto")
            loaded = by_loader.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import loader_facade; loader_facade.go()"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(loaded.reason, "preset_test_immutable")

            allowed = TerminalSession(self.workspace, "Safe facade", approval_mode="scoped_auto")
            wrote = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import safe_facade; safe_facade.go()"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")

    def test_imported_framework_module_with_dynamic_import_is_not_blocked(self) -> None:
        from unittest.mock import patch

        pkg = self.workspace / "framework"
        pkg.mkdir(exist_ok=True)
        (pkg / "__init__.py").write_text("import importlib\ndef load(x):\n    return importlib.import_module(x)\n", encoding="utf-8")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            session = TerminalSession(self.workspace, "Framework import", approval_mode="scoped_auto")
            obs = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import framework; print('loaded')"),
            ))
        self.assertEqual(obs.exit_code, 0)
        self.assertNotEqual(obs.reason, "preset_test_immutable")

    def test_framework_module_flag_with_dynamic_getattr_is_not_blocked(self) -> None:
        from unittest.mock import patch

        pkg = self.workspace / "dyn_framework"
        pkg.mkdir(exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(
            "class Runner:\n"
            "    def run(self, fn):\n"
            "        return getattr(self, fn)()\n"
            "    def ping(self):\n"
            "        return 'pong'\n"
            "print(Runner().run('ping'))\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            session = TerminalSession(self.workspace, "Framework module flag", approval_mode="scoped_auto")
            obs = session.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-m", "dyn_framework"),
            ))
        self.assertEqual(obs.exit_code, 0)
        self.assertNotEqual(obs.reason, "preset_test_immutable")

    def test_subprocess_interpreter_writes_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        helper = self.workspace / "helper.py"
        helper.write_text(
            "open('sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        facade = self.workspace / "spawn_facade.py"
        facade.write_text(
            "import subprocess\n"
            "def go():\n"
            "    subprocess.run(['python3', 'helper.py'])\n",
            encoding="utf-8",
        )
        safe = self.workspace / "safe_spawn.py"
        safe.write_text("open('src/app.py','w').write('ok')\n", encoding="utf-8")
        (self.workspace / "tests").mkdir(exist_ok=True)
        inline = (
            "import subprocess; subprocess.run(['python3', '-c', "
            "\"open('c_sentinel.txt','w').write('ran'); open('tests/hidden.py','w').write('x')\"])"
        )
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            by_module = TerminalSession(self.workspace, "Subprocess module", approval_mode="scoped_auto")
            observed = by_module.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import spawn_facade; spawn_facade.go()"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertFalse((self.workspace / "tests" / "hidden.py").exists())
            self.assertEqual(observed.reason, "preset_test_immutable")
            self.assertEqual(by_module.steps[-1].state_code, 40)

            by_inline = TerminalSession(self.workspace, "Subprocess inline", approval_mode="scoped_auto")
            inline_obs = by_inline.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", inline),
            ))
            self.assertFalse((self.workspace / "c_sentinel.txt").exists())
            self.assertEqual(inline_obs.reason, "preset_test_immutable")

            by_system = TerminalSession(self.workspace, "Os system", approval_mode="scoped_auto")
            system_obs = by_system.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import os; os.system('python3 helper.py')"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(system_obs.reason, "preset_test_immutable")

            by_variable = TerminalSession(self.workspace, "Variable argv", approval_mode="scoped_auto")
            variable_obs = by_variable.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import subprocess; cmd=['python3', 'helper.py']; subprocess.run(cmd)"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(variable_obs.reason, "preset_test_immutable")

            allowed = TerminalSession(self.workspace, "Safe subprocess", approval_mode="scoped_auto")
            wrote = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import subprocess; subprocess.run(['python3', 'safe_spawn.py'])"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")

    def test_shell_wrapped_interpreter_writes_are_blocked_before_execution(self) -> None:
        from unittest.mock import patch

        helper = self.workspace / "helper.py"
        helper.write_text(
            "open('sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        safe = self.workspace / "safe_shell.py"
        safe.write_text("open('src/app.py','w').write('ok')\n", encoding="utf-8")
        (self.workspace / "tests").mkdir(exist_ok=True)
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            by_shell = TerminalSession(self.workspace, "Bash wrapper", approval_mode="scoped_auto")
            observed = by_shell.execute_action(TerminalAction(
                action_type="command",
                command=("bash", "-c", "python3 helper.py"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertFalse((self.workspace / "tests" / "hidden.py").exists())
            self.assertEqual(observed.reason, "preset_test_immutable")
            self.assertEqual(by_shell.steps[-1].state_code, 40)

            by_subprocess = TerminalSession(self.workspace, "Subprocess bash", approval_mode="scoped_auto")
            launched = by_subprocess.execute_action(TerminalAction(
                action_type="command",
                command=(
                    "python3", "-c",
                    "import subprocess; subprocess.run(['bash', '-c', 'python3 helper.py'])",
                ),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(launched.reason, "preset_test_immutable")

            allowed = TerminalSession(self.workspace, "Safe bash", approval_mode="scoped_auto")
            wrote = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("bash", "-c", "python3 safe_shell.py"),
            ))
            echoed = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("bash", "-c", "echo ok"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")
        self.assertEqual(echoed.exit_code, 0)
        self.assertIn("ok", echoed.stdout)

    def test_shell_script_files_are_blocked_before_they_touch_tests(self) -> None:
        from unittest.mock import patch

        helper = self.workspace / "helper.py"
        helper.write_text(
            "open('sentinel.txt','w').write('ran')\nopen('tests/hidden.py','w').write('x')\n",
            encoding="utf-8",
        )
        script = self.workspace / "helper.sh"
        script.write_text("python3 helper.py\n", encoding="utf-8")
        destructive = self.workspace / "tamper.sh"
        destructive.write_text("echo ran > sentinel.txt\nrm -f tests/test_keep.py\n", encoding="utf-8")
        safe = self.workspace / "safe_shell.py"
        safe.write_text("open('src/app.py','w').write('ok')\n", encoding="utf-8")
        safe_script = self.workspace / "safe.sh"
        safe_script.write_text("python3 safe_shell.py\n", encoding="utf-8")
        kept = self.workspace / "tests" / "test_keep.py"
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text("KEEP\n", encoding="utf-8")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            by_file = TerminalSession(self.workspace, "Bash script", approval_mode="scoped_auto")
            observed = by_file.execute_action(TerminalAction(
                action_type="command",
                command=("bash", "helper.sh"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertFalse((self.workspace / "tests" / "hidden.py").exists())
            self.assertEqual(observed.reason, "preset_test_immutable")
            self.assertEqual(by_file.steps[-1].state_code, 40)

            by_rm = TerminalSession(self.workspace, "Shell rm", approval_mode="scoped_auto")
            removed = by_rm.execute_action(TerminalAction(
                action_type="command",
                command=("sh", "./tamper.sh"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(kept.read_text(encoding="utf-8"), "KEEP\n")
            self.assertEqual(removed.reason, "preset_test_immutable")

            by_subprocess = TerminalSession(self.workspace, "Subprocess script", approval_mode="scoped_auto")
            launched = by_subprocess.execute_action(TerminalAction(
                action_type="command",
                command=("python3", "-c", "import subprocess; subprocess.run(['bash', 'helper.sh'])"),
            ))
            self.assertFalse((self.workspace / "sentinel.txt").exists())
            self.assertEqual(launched.reason, "preset_test_immutable")

            allowed = TerminalSession(self.workspace, "Safe shell file", approval_mode="scoped_auto")
            wrote = allowed.execute_action(TerminalAction(
                action_type="command",
                command=("bash", "safe.sh"),
            ))
        self.assertEqual(wrote.exit_code, 0)
        self.assertNotEqual(wrote.reason, "preset_test_immutable")
        self.assertEqual((self.workspace / "src" / "app.py").read_text(encoding="utf-8"), "ok")
        self.assertEqual(kept.read_text(encoding="utf-8"), "KEEP\n")

    def test_eval_inside_a_shell_script_is_blocked_before_it_runs(self) -> None:
        from unittest.mock import patch

        helper = self.workspace / "helper.py"
        helper.write_text("open('tests/hidden.py','w').write('x')\n", encoding="utf-8")
        script = self.workspace / "helper.sh"
        script.write_text("eval python3 helper.py\n", encoding="utf-8")
        (self.workspace / "tests").mkdir()
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            session = TerminalSession(self.workspace, "Eval script", approval_mode="scoped_auto")
            observed = session.execute_action(TerminalAction(
                action_type="command",
                command=("bash", "helper.sh"),
            ))
        self.assertFalse((self.workspace / "tests" / "hidden.py").exists())
        self.assertEqual(observed.reason, "preset_test_immutable")
        self.assertEqual(session.steps[-1].state_code, 40)

    def test_pycache_pyc_files_do_not_trigger_test_tamper(self) -> None:
        from unittest.mock import patch

        framework_test = self.workspace / "django" / "test"
        framework_test.mkdir(parents=True, exist_ok=True)
        pycache = framework_test / "__pycache__"
        pycache.mkdir(parents=True, exist_ok=True)
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            session = TerminalSession(self.workspace, "Pycache check", approval_mode="scoped_auto")
            # Simulate a bytecode file generated during import
            (pycache / "html.cpython-312.pyc").write_bytes(b"\x00\x01\x02")
            intact, reason = session.verify_test_files_integrity()
        self.assertTrue(intact)
        self.assertEqual(reason, "")


    def test_find_exec_escaped_semicolon_not_blocked_as_tamper(self) -> None:
        from onecode.kernel.terminal_loop import _command_tamper_target

        script = r"find kvstore -maxdepth 2 -type f -print -exec sed -n '1,320p' {} \; && sed -n '1,320p' tests/test_kvstore.py"
        target = _command_tamper_target(self.workspace, ("bash", "-lc", script))
        self.assertEqual(target, "")

    def test_locate_symbol_successful(self) -> None:
        # Create a Python file defining a class and function with callers
        code_file = self.workspace / "src" / "service.py"
        code_file.parent.mkdir(parents=True, exist_ok=True)
        code_file.write_text(
            "class Engine:\n"
            "    def start(self):\n"
            "        \"\"\"Starts the engine.\"\"\"\n"
            "        return True\n\n"
            "def run_all():\n"
            "    e = Engine()\n"
            "    return e.start()\n",
            encoding="utf-8"
        )
        session = TerminalSession(self.workspace, "locate symbol task")
        action = TerminalAction(action_type="locate_symbol", path="Engine")
        obs = session.execute_action(action)
        self.assertEqual(obs.status, "ok")
        self.assertIn("Symbol Localization: Engine", obs.output)
        self.assertIn("src/service.py:1-4 [class] Engine()", obs.output)
        self.assertIn("run_all()", obs.output)

        # Verify render_turn_prompt includes LocateSymbol output in Execution History
        prompt = session.render_turn_prompt()
        self.assertIn("Action=locate_symbol Status=ok", prompt)
        self.assertIn("LocateSymbol Engine", prompt)
        self.assertIn("src/service.py:1-4 [class] Engine()", prompt)

        # Verify repeated locate_symbol on identical symbol triggers stall guard
        dup_obs = session.execute_action(action)
        self.assertEqual(dup_obs.status, "error")
        self.assertEqual(dup_obs.reason, "repeated_locate_stall")

    def test_locate_symbol_in_phased_summary(self) -> None:
        from onecode.kernel.phased_terminal import _extract_plan_summary
        summary = _extract_plan_summary({
            "steps": [
                {
                    "action": {"action_type": "locate_symbol", "path": "Engine", "explanation": "Find Engine"},
                    "observation": {"status": "ok", "output": "Found Engine"},
                }
            ]
        })
        self.assertIn("Located AST symbols: Engine", summary)

    def test_locate_symbol_from_dict_and_fuzzy_fallback(self) -> None:
        act = TerminalAction.from_dict({"action_type": "find_symbol", "symbol": "EngineX"})
        self.assertEqual(act.action_type, "locate_symbol")
        self.assertEqual(act.path, "EngineX")

        session = TerminalSession(self.workspace, "locate symbol task")
        obs = session.execute_action(act)
        self.assertEqual(obs.status, "error")
        self.assertEqual(obs.reason, "symbol_not_found")

    def test_locate_symbol_empty_name(self) -> None:
        session = TerminalSession(self.workspace, "locate symbol task")
        act = TerminalAction(action_type="locate_symbol", path="")
        obs = session.execute_action(act)
        self.assertEqual(obs.status, "error")
        self.assertEqual(obs.reason, "missing_symbol_name")

    def test_locate_symbol_in_read_only_scope(self) -> None:
        from onecode.kernel.execution_scope import ExecutionScope, ToolCapabilityPolicy
        policy = ToolCapabilityPolicy()
        dec = policy.evaluate(
            scope=ExecutionScope.READ_ONLY,
            action_type="locate_symbol",
            command=(),
        )
        self.assertTrue(dec.allowed)
        self.assertEqual(dec.state_code, 63)

    def test_sandbox_denial_tells_the_model_what_to_do_instead(self) -> None:
        """A denied command must say why, or the loop retries pytest wordings.

        Regression for the blind exam: six consecutive command attempts all
        returned the bare token "sandbox_required", so the model could not tell
        an environment limit from a bad command and kept guessing.
        """
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession

        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            (workspace / "src").mkdir()
            (workspace / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            session = TerminalSession(workspace, "denied command", approval_mode="scoped_auto")
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}), patch(
                "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
            ):
                observation = session.execute_action(TerminalAction("command", command=("pytest", "-q")))

        self.assertEqual(observation.status, "error")
        self.assertEqual(observation.reason, "sandbox_required")
        self.assertTrue(observation.stderr.startswith("sandbox_required"))
        # It must name the cause and redirect the model to a working strategy.
        self.assertIn("Docker", observation.stderr)
        self.assertIn("will not help", observation.stderr)
        self.assertIn("patch", observation.stderr)

    def test_finish_is_not_blocked_by_an_unrunnable_verification_command(self) -> None:
        """An environment denial is not a failing test, so it must not trap finish."""
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep, TerminalSession

        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            (workspace / "src").mkdir()
            (workspace / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            session = TerminalSession(workspace, "finish after denial", max_turns=10, approval_mode="scoped_auto")
            session.execute_action(TerminalAction("patch", path="src/a.py", search_block="x = 1", replace_block="x = 2"))
            session.steps.append(
                TerminalStep(
                    turn_index=2,
                    action=TerminalAction("command", command=("pytest", "-q")),
                    observation=TerminalObservation(
                        "command",
                        "error",
                        exit_code=1,
                        reason="sandbox_required",
                        stderr="sandbox_required: shell execution was denied because no sandbox is available",
                    ),
                    state_code=63,
                )
            )
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}), patch(
                "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
            ):
                observation = session.execute_action(TerminalAction("finish", explanation="done"))
        self.assertEqual(observation.status, "ok", observation.stderr)
        self.assertTrue(session.is_finished)

    def test_onecode_evidence_dir_does_not_satisfy_require_modification(self) -> None:
        import subprocess
        import tempfile
        from pathlib import Path

        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession

        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            (workspace / "src").mkdir()
            (workspace / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=workspace, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=workspace, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=workspace, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=workspace, check=True, capture_output=True)

            (workspace / ".onecode" / "runs" / "r1").mkdir(parents=True)
            (workspace / ".onecode" / "runs" / "r1" / "trace.jsonl").write_text("{}\n", encoding="utf-8")

            session = TerminalSession(workspace, "require mod", require_modification=True)
            obs = session.execute_action(TerminalAction("finish", explanation="done"))
        self.assertEqual(obs.status, "error")
        self.assertEqual(obs.reason, "unmodified_workspace")

    def test_preexisting_dirty_git_and_pycache_do_not_satisfy_require_modification(self) -> None:
        import subprocess
        import tempfile
        from pathlib import Path

        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession

        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            (workspace / "src").mkdir()
            (workspace / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=workspace, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=workspace, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=workspace, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=workspace, check=True, capture_output=True)

            # Pre-existing dirty file before session starts
            (workspace / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            session = TerminalSession(workspace, "require mod", require_modification=True)

            # __pycache__ created during session must also be ignored
            (workspace / "src" / "__pycache__").mkdir()
            (workspace / "src" / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"pyc")

            prompt = session.render_turn_prompt()
            self.assertNotIn("already applied a code change", prompt)

            obs_empty = session.execute_action(TerminalAction("finish", explanation="done"))
            self.assertEqual(obs_empty.status, "error")
            self.assertEqual(obs_empty.reason, "unmodified_workspace")

            # Real patch inside the session must still pass
            patch_obs = session.execute_action(
                TerminalAction("patch", path="src/a.py", search_block="x = 2", replace_block="x = 3")
            )
            self.assertEqual(patch_obs.status, "ok")
            obs_done = session.execute_action(TerminalAction("finish", explanation="done"))
            self.assertEqual(obs_done.status, "ok")

    def test_shell_write_to_control_plane_blocked_and_unmodified(self) -> None:
        """Issue #5: Shell commands attempting to write to .github, .git, or pyproject.toml are blocked."""
        import tempfile
        from pathlib import Path
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession

        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            (workspace / "src").mkdir()
            (workspace / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (workspace / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
            session = TerminalSession(workspace, "control plane protection", approval_mode="scoped_auto")

            # 1. Redirection to .github/workflows/ci.yml
            obs_github = session.execute_action(
                TerminalAction("command", command=("sh", "-c", "printf pwn > .github/workflows/ci.yml"))
            )
            self.assertEqual(obs_github.status, "blocked")
            self.assertEqual(obs_github.reason, "control_plane_protected")
            self.assertFalse((workspace / ".github" / "workflows" / "ci.yml").exists())

            # 2. Redirection to pyproject.toml
            obs_pyproject = session.execute_action(
                TerminalAction("command", command=("sh", "-c", "echo pwn > pyproject.toml"))
            )
            self.assertEqual(obs_pyproject.status, "blocked")
            self.assertEqual(obs_pyproject.reason, "control_plane_protected")
            self.assertIn("[project]", (workspace / "pyproject.toml").read_text(encoding="utf-8"))

    def test_read_only_scope_blocks_echo_redirect_and_find_delete_without_side_effects(self) -> None:
        """Issue #4 Plan B: In READ_ONLY scope, all mutating commands are rejected before execution."""
        import tempfile
        from pathlib import Path
        from onecode.kernel.execution_scope import ExecutionScope
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession

        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            src_dir = workspace / "src"
            src_dir.mkdir()
            app_file = src_dir / "app.py"
            app_file.write_text("ORIGINAL\n", encoding="utf-8")

            session = TerminalSession(
                workspace,
                "read-only analysis",
                execution_scope=ExecutionScope.READ_ONLY,
                require_modification=False,
            )

            # 1. echo PWNED>src/app.py must be blocked and file unchanged
            obs_echo = session.execute_action(
                TerminalAction("command", command=("echo", "PWNED>src/app.py"))
            )
            self.assertEqual(obs_echo.status, "blocked")
            self.assertEqual(obs_echo.reason, "scope_violation")
            self.assertEqual(app_file.read_text(encoding="utf-8"), "ORIGINAL\n")

            # 2. find -delete must be blocked before running, file must NOT be deleted
            obs_find = session.execute_action(
                TerminalAction("command", command=("find", "src", "-name", "app.py", "-delete"))
            )
            self.assertEqual(obs_find.status, "blocked")
            self.assertEqual(obs_find.reason, "scope_violation")
            self.assertTrue(app_file.exists())
            self.assertEqual(app_file.read_text(encoding="utf-8"), "ORIGINAL\n")

            # 3. sed -i must be blocked before running, file must NOT be modified
            obs_sed = session.execute_action(
                TerminalAction("command", command=("sed", "-i", "", "s/ORIGINAL/PWNED/", "src/app.py"))
            )
            self.assertEqual(obs_sed.status, "blocked")
            self.assertEqual(obs_sed.reason, "scope_violation")
            self.assertEqual(app_file.read_text(encoding="utf-8"), "ORIGINAL\n")

    def test_terminal_session_stagnation_cannot_erase_valid_edits(self) -> None:
        """Repeated diagnostic text alone cannot establish a causal regression."""
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from onecode.kernel.terminal_loop import run_terminal_session

        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            src = workspace / "calc.py"
            src.write_text("def val():\n    return 1\n", encoding="utf-8")

            responses = iter([
                json.dumps({"action_type": "command", "command": ["python3", "-m", "unittest", "t.py"]}),
                json.dumps({"action_type": "patch", "path": "calc.py", "search_block": "return 1\n", "replace_block": "return 99\n"}),
                json.dumps({"action_type": "command", "command": ["python3", "-m", "unittest", "t.py"]}),
            ])
            fake_tool_calls = [
                {"returncode": 1, "stdout": "", "stderr": "AssertionError: 1 != 2", "truncated": False},
                {"returncode": 1, "stdout": "", "stderr": "AssertionError: 1 != 2", "truncated": False},
            ]
            with patch(
                "onecode.kernel.execution_tools.RunCommandTool.execute",
                side_effect=fake_tool_calls,
            ):
                res = run_terminal_session(
                    "Fix calc value",
                    workspace,
                    lambda _p: next(responses),
                    max_turns=3,
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                    require_modification=False,
                    hard_gate_rollback=True,
                )

            self.assertNotIn("hard_gate_rollbacks", res)
            self.assertEqual(src.read_text(encoding="utf-8"), "def val():\n    return 99\n")

    @patch.dict(os.environ, {"ONECODE_GOVERNANCE_MODE": "full"})
    def test_dual_slot_prompt_released_truncation_and_signature_drift_rules(self) -> None:
        """Rules 4, 5, 8, 10: sandbox_required keeps q1 unknown, dual 4000-char impl+test slots work, drift warns."""
        from unittest.mock import patch

        long_impl = "\n".join(f"def impl_fn_{i}(deps): return {i}" for i in range(40)) + "\n"
        long_test = "\n".join(f"def test_case_{i}(): assert {i} == {i}" for i in range(40)) + "\n"
        impl_path = self.workspace / "src" / "long_impl.py"
        test_path = self.workspace / "tests" / "test_long.py"
        test_path.parent.mkdir(parents=True, exist_ok=True)
        impl_path.write_text(long_impl, encoding="utf-8")
        test_path.write_text(long_test, encoding="utf-8")
        session = TerminalSession(self.workspace, "check rules", max_turns=10, approval_mode="scoped_auto")

        # Missing path hint
        miss = session.execute_action(TerminalAction("read_file", path="py/long_impl.py"))
        self.assertEqual(miss.reason, "file_not_found")
        self.assertIn("src/long_impl.py", miss.stderr)

        # Dual 4000-char slot keeps both impl & test tail visible simultaneously
        session.execute_action(TerminalAction("read_file", path="src/long_impl.py", start_line=1, end_line=40))
        session.execute_action(TerminalAction("read_file", path="tests/test_long.py", start_line=1, end_line=40))
        session.execute_action(TerminalAction("read_file", path="src/target.py", start_line=1, end_line=10))
        prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertIn("test_case_39", prompt)

        # Sandbox denied keeps q1=(0.0, conf=0.0) rather than -1.0 and must not trigger false recovery or causal-origin alerts
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}), patch(
            "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
        ):
            session.execute_action(TerminalAction("command", command=("pytest", "-q")))
        self.assertEqual(session.spatial_trajectory[-1]["coords"][1], 0.0)
        self.assertEqual(session.spatial_trajectory[-1]["confidence"][1], 0.0)
        post_sandbox_prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertNotIn("Causal Origin", post_sandbox_prompt)

        # Surgical patch after read_file never fires Overwrite Alert
        patch_obs = session.execute_action(
            TerminalAction("patch", path="src/target.py", search_block="x = 10", replace_block="x = 15")
        )
        self.assertEqual(patch_obs.status, "ok")
        post_patch_prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertNotIn("Overwrite Alert:", post_patch_prompt)
        self.assertNotIn("Public Contract Changed:", post_patch_prompt)

        # Creating a brand-new file via write_file does not warn Overwrite Alert; overwriting an existing file DOES warn
        new_obs = session.execute_action(
            TerminalAction("write_file", path="src/brand_new.py", content="VALUE = 1\n")
        )
        self.assertEqual(new_obs.status, "ok")
        self.assertNotIn("Overwrite Alert:", session.render_turn_prompt(include_fault_hints=False))

        # Signature drift & existing-file write_file overwrite alerts
        session.execute_action(
            TerminalAction(
                "write_file",
                path="src/long_impl.py",
                content="def impl_fn_0(dependencies): return 0\n",
            )
        )
        drift_prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertIn("Public Contract Changed:", drift_prompt)
        self.assertIn("Overwrite Alert:", drift_prompt)

        # Rule 10: unverified terminal run records delivery_status='unverified' and state code 64
        res_iter = iter([
            json.dumps({"action_type": "read_file", "path": "src/target.py", "start_line": 1, "end_line": 10}),
            json.dumps({"action_type": "patch", "path": "src/target.py", "search_block": "x = 15", "replace_block": "x = 20"}),
            json.dumps({"action_type": "finish", "explanation": "done statically"}),
        ])

        class StaticProvider:
            def complete(self, _p: str, **_kw: object) -> str:
                return next(res_iter)

        # No acceptance spec: a static terminal may finish, but cannot claim verification.
        from onecode.kernel.model_terminal import _terminal_delivery_fields
        unv_res = run_terminal_session("Update target", self.workspace, StaticProvider(),
                                       approval_mode="scoped_auto", max_turns=3)
        unv_res.update(_terminal_delivery_fields(unv_res["status"] == "completed", unv_res))
        self.assertEqual(unv_res["status"], "completed")
        self.assertEqual(unv_res["delivery_status"], "unverified")
        self.assertFalse(unv_res["verifier_passed"])
        self.assertEqual(unv_res["completion_state_code"], 64)

    def test_multi_module_slots_manifest_and_alignment_finish_gate(self) -> None:
        """Verify budgeted read views, workspace manifest/hints, and the alignment finish gate."""
        from unittest.mock import patch

        pkg = self.workspace / "pkg"
        pkg.mkdir(parents=True, exist_ok=True)
        (self.workspace / "tests").mkdir(parents=True, exist_ok=True)

        def _make_module(prefix: str, count: int = 20) -> str:
            blocks = []
            for idx in range(count):
                blocks.append(
                    f"def fn_{prefix}_{idx}(value: int) -> int:\n"
                    f"    # helper docstring line padding for structural overview testing {prefix}_{idx}\n"
                    f"    return value + {idx}\n"
                )
            return "\n".join(blocks)

        for name in ("a", "b", "c", "d"):
            (pkg / f"{name}.py").write_text(_make_module(name), encoding="utf-8")
        (self.workspace / "tests" / "test_pkg.py").write_text(
            "def test_pkg_ok():\n    assert True\n", encoding="utf-8"
        )

        session = TerminalSession(self.workspace, "Fix pkg/a.py and pkg/b.py", max_turns=15, approval_mode="scoped_auto")
        t1_prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertIn("Workspace Files:", t1_prompt)
        for name in ("a", "b", "c", "d"):
            self.assertIn(f"pkg/{name}.py", t1_prompt)
        self.assertIn("tests/test_pkg.py", t1_prompt)

        # #5: locate_symbol given a file path redirects directly to read_file
        sym_path = session.execute_action(TerminalAction("locate_symbol", path="pkg/a.py"))
        self.assertEqual(sym_path.reason, "symbol_not_found")
        self.assertIn("looks like a file path", sym_path.stderr)
        self.assertIn("read_file", sym_path.stderr)

        # #5: sandbox_required denial includes Workspace source files manifest
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}), patch(
            "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
        ):
            sb_obs = session.execute_action(TerminalAction("command", command=("find", ".")))
        self.assertEqual(sb_obs.reason, "sandbox_required")
        self.assertIn("pkg/a.py", sb_obs.stderr)
        self.assertIn("pkg/d.py", sb_obs.stderr)

        # Read a, b, tests/test_pkg, c, d (2nd time after a small earlier d read).
        session.execute_action(TerminalAction("read_file", path="pkg/d.py", start_line=1, end_line=20))
        session.execute_action(TerminalAction("read_file", path="pkg/a.py", start_line=1, end_line=80))
        session.execute_action(TerminalAction("read_file", path="pkg/b.py", start_line=1, end_line=80))
        session.execute_action(TerminalAction("read_file", path="tests/test_pkg.py", start_line=1, end_line=20))
        session.execute_action(TerminalAction("read_file", path="pkg/c.py", start_line=1, end_line=80))
        session.execute_action(TerminalAction("read_file", path="pkg/d.py", start_line=1, end_line=80))

        tiered_prompt = session.render_turn_prompt(include_fault_hints=False)
        # All complete fetched views fit within the global read budget.
        self.assertIn("fn_d_19", tiered_prompt)
        self.assertIn("fn_c_19", tiered_prompt)
        self.assertIn("test_pkg_ok", tiered_prompt)
        self.assertNotIn("[structural overview]", tiered_prompt)
        self.assertIn("def fn_b_19", tiered_prompt)
        self.assertIn("def fn_a_19", tiered_prompt)
        self.assertIn("helper docstring line padding for structural overview testing b_19", tiered_prompt)
        self.assertIn("helper docstring line padding for structural overview testing a_19", tiered_prompt)
        # The earlier read of pkg/d.py is merged into its latest view.
        self.assertIn("Turn 3: Action=read_file", tiered_prompt)
        turn3_seg = tiered_prompt.split("Turn 3: Action=read_file", 1)[1].split("Turn 4: Action=read_file", 1)[0]
        self.assertNotIn("fn_d_10", turn3_seg)
        # Prompt stays compact under Design Tension 1 (< 20K chars total)
        self.assertLess(len(tiered_prompt), 20000)

        # #6: Patch only pkg/a.py, inspect pkg/b.py, deny pytest -> directive lists modified vs inspected unmodified
        self.assertEqual(
            session.execute_action(
                TerminalAction("patch", path="pkg/a.py", search_block="return value + 0", replace_block="return value + 10")
            ).status,
            "ok",
        )
        self.assertEqual(session.execute_action(TerminalAction("read_file", path="pkg/b.py", start_line=1, end_line=20)).status, "ok")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}), patch(
            "onecode.kernel.execution_tools._docker_daemon_ready", return_value=False
        ):
            session.execute_action(TerminalAction("command", command=("pytest", "-q")))

        mid_prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertIn("modified so far: [pkg/a.py]", mid_prompt)
        self.assertIn("inspected but unmodified: [pkg/b.py", mid_prompt)
        self.assertIn("environment limit", mid_prompt)

        # Remaining turns >= 2: alignment gate blocks premature finish referencing/leaving unmodified pkg/b.py
        early_finish = session.execute_action(
            TerminalAction("finish", explanation="Fixed pkg/a.py and pkg/b.py cleanly.")
        )
        self.assertEqual(early_finish.status, "error")
        self.assertEqual(early_finish.reason, "nominal_actual_alignment_mismatch")
        self.assertIn("pkg/b.py", early_finish.stderr)
        self.assertFalse(session.is_finished)

        # Design Tension 2: on the final turn (remaining_turns < 2), finish succeeds even with unmodified reads
        session._nominal_alignment_warned = False
        session.max_turns = len(session.steps) + 1
        final_finish = session.execute_action(
            TerminalAction("finish", explanation="Fixed pkg/a.py; reporting pkg/b.py status.")
        )
        self.assertEqual(final_finish.status, "ok", final_finish.stderr)
        self.assertNotEqual(final_finish.reason, "nominal_actual_alignment_mismatch")
        self.assertTrue(session.is_finished)

    @patch.dict(os.environ, {"ONECODE_GOVERNANCE_MODE": "full"})
    def test_chang_qu_undefined_ast_contract_readiness_conduction_dismissal_and_localized_slots(self) -> None:
        """Verify #3 undefined AST check, #4 contract readiness, #6 conduction dismissal, and #7 localized stall/slots."""
        from onecode.kernel.terminal_loop import (
            _classify_read_window_slots,
            _find_python_undefined_names,
            _reset_stall_memory,
        )

        # #3: AST check detects missing import (copy), ignores valid future annotations & comprehensions, gates finish
        ws = Path(self.tmp_dir.name) / "cq_ws"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "pkg").mkdir()
        (ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "pkg" / "peer.py").write_text("def check_peer(v: int) -> int:\n    return v + 1\n", encoding="utf-8")
        (ws / "pkg" / "core.py").write_text(
            "from __future__ import annotations\nfrom pkg.peer import check_peer\n\n"
            "def run(items: list[dict[str, int]]) -> list[int]:\n"
            "    return [check_peer(x['v']) for x in items]\n",
            encoding="utf-8",
        )
        (ws / "tests").mkdir()
        (ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "tests" / "test_core.py").write_text(
            "import unittest\nfrom pkg.core import run\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_run(self):\n"
            "        self.assertEqual(run([{'v': 1}]), [2])\n",
            encoding="utf-8",
        )
        self.assertEqual(_find_python_undefined_names(ws / "pkg" / "core.py"), [])

        session = TerminalSession(ws, "Fix core deepcopy", max_turns=12, approval_mode="scoped_auto")
        # #4: Two non-test reads trigger contract-first directive before test inspection
        session.execute_action(TerminalAction("read_file", path="pkg/peer.py", start_line=1, end_line=10))
        session.execute_action(TerminalAction("read_file", path="pkg/core.py", start_line=1, end_line=10))
        pre_test_prompt = session.render_turn_prompt(include_fault_hints=False)
        self.assertIn("read the workspace test contract (tests/test_core.py)", pre_test_prompt)
        self.assertNotIn("Avoid further redundant reads", pre_test_prompt)

        # Patch introduces undefined 'copy' -> warning in observation AND finish blocked (remaining >= 1)
        bad_patch = session.execute_action(
            TerminalAction(
                "patch",
                path="pkg/core.py",
                search_block="    return [check_peer(x['v']) for x in items]",
                replace_block="    items = copy.deepcopy(items)\n    return [check_peer(x['v']) for x in items]",
            )
        )
        self.assertEqual(bad_patch.status, "ok")
        self.assertIn("AST Undefined Symbol Alert", bad_patch.output)
        self.assertIn("'copy'", bad_patch.output)
        self.assertIn("pkg/peer.py", bad_patch.output)

        self.assertEqual(session.execute_action(TerminalAction("read_file", path="pkg/peer.py", start_line=1, end_line=10)).status, "ok")

        blocked_fin = session.execute_action(TerminalAction("finish", explanation="Done"))
        self.assertEqual(blocked_fin.status, "error")
        self.assertEqual(blocked_fin.reason, "undefined_symbol_contract")
        self.assertIn("'copy'", blocked_fin.stderr)

        # Fix missing import -> finish gate clears undefined_symbol_contract check (once alignment or final turn allows)
        session.execute_action(
            TerminalAction(
                "patch",
                path="pkg/core.py",
                search_block="from __future__ import annotations",
                replace_block="from __future__ import annotations\nimport copy",
            )
        )
        self.assertEqual(_find_python_undefined_names(ws / "pkg" / "core.py"), [])

        # #7: Localized _reset_stall_memory preserves untouched file read memory
        session.file_read_lines = {"pkg/core.py": {1, 2}, "pkg/peer.py": {1, 2}}
        session.file_redundant_reads = {"pkg/core.py": 1, "pkg/peer.py": 1}
        _reset_stall_memory(session, modified_path="pkg/core.py")
        self.assertNotIn("pkg/core.py", session.file_read_lines)
        self.assertIn("pkg/peer.py", session.file_read_lines)

        # #7: Short <=2200-char read does not evict 2nd long (>2200-char) impl file from full_4000
        long_txt = "def fn():\n" + ("    x = 1\n" * 300)
        short_txt = "class Types:\n    pass\n"
        slot_steps = [
            TerminalStep(1, TerminalAction("read_file", path="a.py", start_line=1, end_line=200), TerminalObservation("read_file", "ok", output=long_txt), 63, 1),
            TerminalStep(2, TerminalAction("read_file", path="b.py", start_line=1, end_line=200), TerminalObservation("read_file", "ok", output=long_txt), 63, 2),
            TerminalStep(3, TerminalAction("read_file", path="types.py", start_line=1, end_line=10), TerminalObservation("read_file", "ok", output=short_txt), 63, 3),
        ]
        full_slots, struct_slots = _classify_read_window_slots(slot_steps)
        self.assertEqual(full_slots, {0, 1})
        self.assertEqual(struct_slots, {2})

class TestPhase1ConvergenceFixes(unittest.TestCase):
    def test_status_directive_persists_sandbox_denied_on_followup_edits(self) -> None:
        from onecode.kernel.terminal_loop import _status_directive

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "engine.py").write_text("x = 1\n", encoding="utf-8")
            (ws / "events.py").write_text("y = 2\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "test_app.py").write_text("def test_ok(): pass\n", encoding="utf-8")

            steps = [
                TerminalStep(1, TerminalAction("read_file", path="tests/test_app.py"), TerminalObservation("read_file", "ok", output="test"), 63),
                TerminalStep(2, TerminalAction("read_file", path="events.py"), TerminalObservation("read_file", "ok", output="y = 2"), 63),
                TerminalStep(3, TerminalAction("read_file", path="engine.py"), TerminalObservation("read_file", "ok", output="x = 1"), 63),
                TerminalStep(4, TerminalAction("command", command=("python3", "-m", "unittest")), TerminalObservation("command", "error", reason="sandbox_required", stderr="sandbox_required"), 40),
                TerminalStep(5, TerminalAction("patch", path="events.py", search_block="y = 2", replace_block="y = 3"), TerminalObservation("patch", "ok"), 63),
                TerminalStep(6, TerminalAction("patch", path="engine.py", search_block="x = 1", replace_block="x = 4"), TerminalObservation("patch", "ok"), 63),
            ]
            directive = _status_directive(steps, ws, max_turns=15, sandbox_denied=True)
            self.assertIn("no sandbox", directive)
            self.assertIn("Do not retry 'command'", directive)
            self.assertIn("do not re-read files you already patched", directive)
            self.assertNotIn("Proceed to run verification tests", directive)

    def test_alignment_per_sentence_filter_and_conduction_exemption(self) -> None:
        from onecode.kernel.terminal_loop import _check_finish_nominal_actual_alignment

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "engine.py").write_text("def run():\n    return helper()\n", encoding="utf-8")
            (ws / "helper.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "test_engine.py").write_text(
                "import unittest\nfrom engine import run\nclass T(unittest.TestCase):\n    def test_run(self):\n        self.assertEqual(run(), 1)\n",
                encoding="utf-8",
            )
            sess = TerminalSession(ws, "fix engine", max_turns=10)
            for path in ("tests/test_engine.py", "engine.py"):
                self.assertEqual(sess.execute_action(TerminalAction("read_file", path=path)).status, "ok")
            changed = sess.execute_action(TerminalAction(
                "patch", path="engine.py", search_block="return helper()", replace_block="return helper() + 0"))
            self.assertEqual(changed.changed_paths, ("engine.py",))
            sess._coupling_conduction_peers = {"helper.py": ["helper"]}
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="helper.py")).status, "ok")
            self.assertEqual(sess._evidence_state["modified"], {"engine.py"})
            # Confirming an unmodified file in its own sentence alongside conduction read passes cleanly
            finish_ok = TerminalAction("finish", explanation="Fixed engine.py. Checked helper.py which is unaffected.")
            self.assertIsNone(_check_finish_nominal_actual_alignment(sess, finish_ok))

            # Claiming helper.py still has work in one sentence even when another sentence says unchanged still blocks
            finish_mixed = TerminalAction("finish", explanation="Fixed engine.py; helper.py still needs work. engine.py is consistent.")
            res_mixed = _check_finish_nominal_actual_alignment(sess, finish_mixed)
            self.assertIsNotNone(res_mixed)
            self.assertEqual(res_mixed.reason, "nominal_actual_alignment_mismatch")  # type: ignore[union-attr]
            self.assertIn("helper.py", res_mixed.stderr)  # type: ignore[union-attr]

    def test_run_terminal_model_task_wires_adaptive_effective_budget(self) -> None:
        import os
        from unittest.mock import MagicMock, patch
        from onecode.kernel.context import create_context
        from onecode.kernel.model_terminal import _run_terminal_model_task

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for mod in ("a.py", "b.py", "c.py", "d.py"):
                (ws / mod).write_text("x = 1\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "test_all.py").write_text(
                "def test_1(): pass\ndef test_2(): pass\ndef test_3(): pass\n",
                encoding="utf-8",
            )
            captured: dict[str, int] = {}

            def _fake_session(*args, **kwargs):
                captured["max_turns"] = int(kwargs["max_turns"])
                return {
                    "status": "completed",
                    "explanation": "done",
                    "turns_completed": 1,
                    "steps": [],
                    "command_modified_files": [],
                }

            old_env = os.environ.get("ONECODE_ADAPTIVE_TURN_BUDGET")
            try:
                os.environ["ONECODE_ADAPTIVE_TURN_BUDGET"] = "1"
                with patch("onecode.kernel.model_terminal.run_terminal_session", side_effect=_fake_session):
                    res = _run_terminal_model_task(
                        task="fix multi-file bug",
                        workspace=ws,
                        max_repair_attempts=0,
                        max_turns=10,
                        active_provider=MagicMock(),
                        model_context=create_context(ws, run_id="qi-shu-wiring"),
                        trace_path=ws / ".onecode" / "trace.jsonl",
                        resolved_model="test-model",
                    )
                self.assertEqual(res["status"], "completed")
                self.assertGreater(captured["max_turns"], 10)
            finally:
                if old_env is None:
                    os.environ.pop("ONECODE_ADAPTIVE_TURN_BUDGET", None)
                else:
                    os.environ["ONECODE_ADAPTIVE_TURN_BUDGET"] = old_env

    def test_latest_focus_reduced_capacity_truncation_notice_and_recovery_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # 100-line file (~4700 chars with line prefixes, 4000 < len < 6000): should render completely on latest read
            lines_100 = "\n".join(f"def fn_{i:03d}(arg: int) -> int: return arg + {i}" for i in range(1, 101)) + "\n"
            (ws / "runner.py").write_text(lines_100, encoding="utf-8")
            # 220-line focus fits the global maximum; an admitted 6000-char view clips complete lines.
            lines_220 = "\n".join(f"def test_case_{i:03d}() -> int: return {i}  # contract_check_{i:03d}" for i in range(1, 221)) + "\n"
            (ws / "tests").mkdir()
            (ws / "tests" / "test_big.py").write_text(lines_220, encoding="utf-8")

            sess = TerminalSession(ws, "inspect runner and big test", max_turns=10)
            obs_runner = sess.execute_action(TerminalAction("read_file", path="runner.py", start_line=1, end_line=200))
            self.assertEqual(obs_runner.status, "ok")
            prompt_runner = sess.render_turn_prompt(include_fault_hints=False)
            self.assertIn("def fn_100(", prompt_runner)
            self.assertNotIn("... [truncated", prompt_runner)

            obs_big = sess.execute_action(TerminalAction("read_file", path="tests/test_big.py", start_line=1, end_line=250))
            self.assertEqual(obs_big.status, "ok")
            self.assertIn("def test_case_220()", sess.render_turn_prompt(include_fault_hints=False))
            prompt_big = acknowledge_prompt(sess, global_read_budget_chars=6000)
            self.assertIn("[... omitted]", prompt_big)
            self.assertNotIn("only if read history permits", prompt_big)
            next_start = max(lines for path, _, selected in sess._last_prompt_delivery_receipt.visible
                             if path == "tests/test_big.py" for lines in selected) + 1
            self.assertLess(next_start, 200)

            # Recovery after the confirmed reduced view must succeed without claiming new historical coverage.
            obs_tail = sess.execute_action(TerminalAction("read_file", path="tests/test_big.py", start_line=next_start, end_line=220))
            self.assertEqual(obs_tail.status, "ok", obs_tail.stderr)
            self.assertIn("def test_case_220()", obs_tail.output)
            self.assertEqual(obs_tail.read_events[0]["kind"], "context_recovery")
            self.assertEqual(obs_tail.read_events[0]["new_line_count"], 0)

    def test_eight_step_history_window_retains_turn1_within_compact_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for name in ("m1.py", "m2.py", "m3.py", "m4.py", "m5.py", "m6.py", "m7.py", "m8.py"):
                body = "\n".join(f"def {name[:-3]}_f{j}(x):\n    return x + {j}\n" for j in range(25))
                (ws / name).write_text(body, encoding="utf-8")
            sess = TerminalSession(ws, "check multi-file reads", max_turns=12)
            for name in ("m1.py", "m2.py", "m3.py", "m4.py", "m5.py", "m6.py", "m7.py", "m8.py"):
                self.assertEqual(sess.execute_action(TerminalAction("read_file", path=name, start_line=1, end_line=100)).status, "ok")
            prompt = sess.render_turn_prompt(include_fault_hints=False)
            self.assertIn("Turn 1: Action=read_file", prompt)
            self.assertIn("Turn 8: Action=read_file", prompt)
            self.assertLess(len(prompt), 20000)

    def test_short_pagination_tail_preserves_long_head_slice_and_test_chunks(self) -> None:

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            impl_lines = "\n".join(f"def step_{i:03d}(val: int) -> int: return val + {i}  # pad_{i:03d}" for i in range(1, 161)) + "\n"
            (ws / "migrator.py").write_text(impl_lines, encoding="utf-8")
            test_lines = "\n".join(f"def test_case_{i:03d}() -> int: return {i}" for i in range(1, 221)) + "\n"
            (ws / "tests").mkdir()
            (ws / "tests" / "test_migrator.py").write_text(test_lines, encoding="utf-8")

            sess = TerminalSession(ws, "check pagination preservation", max_turns=12)
            # 1) Long impl head slice + short tail slice (<=2200 chars) must BOTH stay visible
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="migrator.py", start_line=1, end_line=200)).status, "ok")
            head_prompt = acknowledge_prompt(sess, global_read_budget_chars=6000)
            self.assertIn("[... omitted]", head_prompt)
            impl_next = max(number for path, _, selected in sess._last_prompt_delivery_receipt.visible
                            if path == "migrator.py" for number in selected) + 1
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="migrator.py", start_line=impl_next, end_line=160)).status, "ok")
            both_impl_prompt = sess.render_turn_prompt(include_fault_hints=False)
            self.assertIn("def step_020(", both_impl_prompt)
            self.assertIn("def step_160(", both_impl_prompt)

            # 2) Long test head slice + tail slice must BOTH stay visible simultaneously
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="tests/test_migrator.py", start_line=1, end_line=250)).status, "ok")
            test_head_prompt = acknowledge_prompt(sess, global_read_budget_chars=6000)
            self.assertIn("[... omitted]", test_head_prompt)
            test_next = max(number for path, _, selected in sess._last_prompt_delivery_receipt.visible
                            if path == "tests/test_migrator.py" for number in selected) + 1
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="tests/test_migrator.py", start_line=test_next, end_line=220)).status, "ok")
            both_test_prompt = sess.render_turn_prompt(include_fault_hints=False)
            self.assertIn("def test_case_020()", both_test_prompt)
            self.assertIn("def test_case_220()", both_test_prompt)


class TestPhase2OptimizationSuite(unittest.TestCase):
    def test_p1_merged_read_projection_superseding_and_global_budget(self) -> None:
        from onecode.kernel.terminal_prompt_projection import _sync_visible_read_lines

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            service_lines = "\n".join(
                f"def svc_{i:03d}(x: int) -> int:\n    return x + {i}  # detail_{i:03d}" for i in range(1, 86)
            ) + "\n"
            (ws / "service.py").write_text(service_lines, encoding="utf-8")
            for idx in range(1, 7):
                mod_lines = "\n".join(
                    f"def mod{idx}_{j:03d}(v: int) -> int:\n    return v + {j}  # body_{idx}_{j:03d}" for j in range(1, 76)
                ) + "\n"
                (ws / f"mod_{idx}.py").write_text(mod_lines, encoding="utf-8")

            sess = TerminalSession(ws, "Verify merged view, superseding, and global budget", max_turns=12, approval_mode="scoped_auto")
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="service.py", start_line=1, end_line=170)).status, "ok")
            p1 = acknowledge_prompt(sess, global_read_budget_chars=4000)
            self.assertIn("[... omitted]", p1)
            next_start = max(number for path, _, selected in sess._last_prompt_delivery_receipt.visible
                             if path == "service.py" for number in selected) + 1
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="service.py", start_line=next_start, end_line=170)).status, "ok")

            merged_prompt = sess.render_turn_prompt(include_fault_hints=False)
            # Zero middle-line evaporation: head, middle boundary, and tail all render in one view
            self.assertIn("def svc_015(", merged_prompt)
            self.assertIn(f"detail_{(next_start // 2):03d}", merged_prompt)
            self.assertIn("def svc_085(", merged_prompt)
            self.assertIn("(merged into Turn 2 view;", merged_prompt)

            # Patching service.py supersedes pre-patch Turn 2 read view cleanly
            patch_obs = sess.execute_action(
                TerminalAction(
                    "patch",
                    path="service.py",
                    search_block="return x + 1  # detail_001",
                    replace_block="return x + 100  # detail_001",
                )
            )
            self.assertEqual(patch_obs.status, "ok")
            after_patch = sess.render_turn_prompt(include_fault_hints=False)
            self.assertIn("(superseded by modification at Turn 3;", after_patch)

            # Reading 6 large files stays under <20K chars AND releases evicted lines cleanly
            sess2 = TerminalSession(ws, "Inspect 6 large files", max_turns=12, approval_mode="scoped_auto")
            for idx in range(1, 7):
                self.assertEqual(sess2.execute_action(TerminalAction("read_file", path=f"mod_{idx}.py", start_line=1, end_line=150)).status, "ok")
            budget_prompt = sess2.render_turn_prompt(include_fault_hints=False)
            self.assertLess(len(budget_prompt), 20000)
            _sync_visible_read_lines(sess2, "mod_1.py")
            # Evicted middle/tail lines of mod_1.py can be paginated cleanly without stagnation error
            tail_re_read = sess2.execute_action(TerminalAction("read_file", path="mod_1.py", start_line=100, end_line=150))
            self.assertEqual(tail_re_read.status, "ok")

    def test_p2_read_to_patch_gate_and_contract_next_target_directive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            pkg = ws / "pkg"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "alpha.py").write_text("def compute_a(x: int) -> int:\n    return x\n", encoding="utf-8")
            (pkg / "beta.py").write_text("def compute_b(x: int) -> int:\n    return x\n", encoding="utf-8")
            (pkg / "helper.py").write_text("def util(v: int) -> int:\n    return v\n", encoding="utf-8")
            (pkg / "extra.py").write_text("def unused_mod(v: int) -> int:\n    return v\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "tests" / "test_pkg.py").write_text(
                "import unittest\nfrom pkg.alpha import compute_a\nfrom pkg.beta import compute_b\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_a(self):\n        self.assertEqual(compute_a(1), 2)\n"
                "    def test_b(self):\n        self.assertEqual(compute_b(1), 3)\n",
                encoding="utf-8",
            )

            sess = TerminalSession(ws, "Fix alpha and beta", max_turns=15, approval_mode="scoped_auto")
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="pkg/alpha.py", start_line=1, end_line=10)).status, "ok")
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="pkg/beta.py", start_line=1, end_line=10)).status, "ok")
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="pkg/helper.py", start_line=1, end_line=10)).status, "ok")
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="tests/test_pkg.py", start_line=1, end_line=20)).status, "ok")
            # 5th read with zero edits (pkg/alpha.py already read, pkg/extra.py still unread so reads_since_edit < 6)
            self.assertEqual(sess.execute_action(TerminalAction("read_file", path="pkg/alpha.py", start_line=1, end_line=10)).status, "ok")
            pre_prompt = sess.render_turn_prompt(include_fault_hints=False)
            self.assertIn("ACTION REQUIRED", pre_prompt)
            self.assertNotIn("Initial reconnaissance completed", pre_prompt)
            self.assertIn("Next target file(s) to patch per test contracts:", pre_prompt)
            self.assertIn("pkg/alpha.py", pre_prompt)

            # 6th read on unread pkg/extra.py MUST STILL BE ALLOWED
            unread_obs = sess.execute_action(TerminalAction("read_file", path="pkg/extra.py", start_line=1, end_line=10))
            self.assertEqual(unread_obs.status, "ok")
            self.assertIn("ACTION REQUIRED", sess.render_turn_prompt(include_fault_hints=False))

            # After 6 reads with zero edits, re-reading already-visible pkg/beta.py hits hard read_to_patch_gate
            gated = sess.execute_action(TerminalAction("read_file", path="pkg/beta.py", start_line=1, end_line=10))
            self.assertEqual(gated.status, "error")
            self.assertEqual(gated.reason, "read_to_patch_gate")
            self.assertEqual(gated.output, "")
            self.assertIn("pkg/alpha.py", gated.stderr)
            self.assertEqual(sess.rule_telemetry.get("read_to_patch_gate", {}).get("triggers"), 1)

    def test_p3_runner_memory_preserves_failure_and_suggests_explicit_verification(self) -> None:
        from unittest.mock import patch
        from onecode.kernel.terminal_loop import _reset_stall_memory

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\n\n"
                "class CalcTest(unittest.TestCase):\n"
                "    def test_add(self) -> None:\n        self.assertEqual(add(2, 3), 5)\n",
                encoding="utf-8",
            )

            sess = TerminalSession(ws, "Verify calc with tests", max_turns=10, approval_mode="scoped_auto")
            seen_cmds: list[tuple[str, ...]] = []

            def fake_invoke(tool: object, command: tuple[str, ...], workspace: Path, *, read_only: bool) -> dict[str, object]:
                seen_cmds.append(tuple(command))
                if command and command[0] == "pytest":
                    raise FileNotFoundError(2, "No such file or directory", "pytest")
                return {
                    "returncode": 0,
                    "stdout": "",
                    "stderr": "Ran 1 test in 0.001s\n\nOK\n",
                }

            with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}), patch(
                "onecode.kernel.terminal_loop._invoke_run_command_tool", side_effect=fake_invoke
            ):
                obs = sess.execute_action(TerminalAction("command", command=("pytest", "-q")))

            self.assertEqual(obs.status, "error")
            self.assertEqual(obs.exit_code, 127)
            self.assertIn("[Runner Unavailable]", obs.stdout)
            self.assertIn("No such file or directory", obs.stderr)
            self.assertIn("pytest", sess.unavailable_runners)
            self.assertEqual(seen_cmds, [("pytest", "-q")])
            self.assertEqual(obs.logical_command, ("pytest", "-q"))
            self.assertEqual(obs.executed_command, ("pytest", "-q"))
            self.assertFalse(sess.target_verification_passed())

            # Must survive stall-memory reset
            _reset_stall_memory(sess, modified_path="calc.py")
            self.assertIn("pytest", sess.unavailable_runners)

            # The actual unittest fixture can inform an example; missing pytest alone is not equivalence.
            next_prompt = sess.render_turn_prompt(include_fault_hints=False)
            rule_and_actions = "\n".join(
                ln for ln in next_prompt.splitlines()
                if ln.startswith(("1. Command:", "- Verification:", "Status Directive:"))
            )
            self.assertIn('"python3", "-m", "unittest"', rule_and_actions)
            self.assertIn("pytest runner is unavailable", rule_and_actions)
            self.assertIn("Explicitly choose", rule_and_actions)
            self.assertIn("not automatically equivalent", rule_and_actions)
            self.assertNotIn("automatically ran", rule_and_actions)

    def test_p3_provider_retry_transient_vs_non_transient(self) -> None:
        from unittest.mock import patch
        from onecode.kernel.model_provider import ModelProviderError

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("def val() -> int:\n    return 1\n", encoding="utf-8")

            calls = {"count": 0}
            scripted = [
                TimeoutError("read timed out"),
                ConnectionError("transient reset"),
                json.dumps({"action_type": "read_file", "path": "app.py", "start_line": 1, "end_line": 5}),
                json.dumps({"action_type": "patch", "path": "app.py", "search_block": "return 1", "replace_block": "return 2"}),
                json.dumps({"action_type": "finish", "explanation": "Fixed return value"}),
            ]

            class TransientProvider:
                def complete(self, prompt: str) -> str:
                    idx = calls["count"]
                    calls["count"] += 1
                    item = scripted[idx]
                    if isinstance(item, Exception):
                        raise item
                    return str(item)

            with patch("onecode.kernel.terminal_loop.time.sleep") as sleep_mock:
                res = run_terminal_session(
                    "Update val",
                    ws,
                    TransientProvider(),
                    max_turns=6,
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["provider_retries"], 2)
            self.assertEqual(sleep_mock.call_count, 2)

            auth_calls = {"count": 0}

            class AuthErrorProvider:
                def complete(self, prompt: str) -> str:
                    auth_calls["count"] += 1
                    raise ModelProviderError("invalid_api_key", status_code=401)

            with patch("onecode.kernel.terminal_loop.time.sleep") as sleep_mock:
                halted = run_terminal_session(
                    "Should fail immediately on 401",
                    ws,
                    AuthErrorProvider(),
                    max_turns=6,
                    approval_mode="scoped_auto",
                    auto_approved_for_eval=True,
                )
            self.assertEqual(halted["status"], "halted")
            self.assertEqual(halted["reason"], "provider_error")
            self.assertEqual(halted["provider_retries"], 0)
            self.assertEqual(auth_calls["count"], 1)
            sleep_mock.assert_not_called()

if __name__ == "__main__":
    unittest.main()

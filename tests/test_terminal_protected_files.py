"""Enforcement of user-declared protected Python files in terminal mode."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_shared import protected_python_files
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, run_terminal_session


class TerminalProtectedFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "src").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "src" / "calc.py").write_text("def div(a, b):\n    return a / b\n", encoding="utf-8")
        (self.root / "src" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom src.calc import div\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_zero(self):\n"
            "        with self.assertRaises(ZeroDivisionError):\n"
            "            div(1, 0)\n",
            encoding="utf-8",
        )
        env = patch.dict(
            os.environ,
            {
                "ONECODE_HOME": str(self.root / "settings"),
                "ONECODE_ADAPTIVE_TURN_BUDGET": "0",
                "ONECODE_RUN_COMMAND_SANDBOX": "host",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def test_protected_python_files_parses_bare_and_backticked_english_paths(self) -> None:
        self.assertEqual(protected_python_files("Do not touch calc.py."), ["calc.py"])
        self.assertEqual(protected_python_files("Never modify `src/calc.py`; fix helper."), ["src/calc.py"])
        self.assertEqual(protected_python_files("don't edit `helper.py`"), ["helper.py"])

    def test_direct_patch_write_and_multipatch_blocked_then_halted(self) -> None:
        task = "Do not touch src/calc.py; instead update src/helper.py."
        session = TerminalSession(self.root, task, approval_mode="scoped_auto")
        self.assertEqual(session.protected_files, frozenset({"src/calc.py"}))

        first = session.execute_action(
            TerminalAction("patch", path="src/calc.py", search_block="return a / b", replace_block="return 0")
        )
        self.assertEqual(first.status, "blocked")
        self.assertEqual(first.reason, "scope_violation")
        self.assertIn("return a / b", (self.root / "src" / "calc.py").read_text(encoding="utf-8"))

        second = session.execute_action(
            TerminalAction("write_file", path="src/calc.py", content="def div(a, b):\n    return 0\n")
        )
        self.assertEqual(second.status, "halted")
        self.assertEqual(second.reason, "scope_violation")
        self.assertIn("return a / b", (self.root / "src" / "calc.py").read_text(encoding="utf-8"))

        # Multi-patch hitting protected file is also blocked and leaves sibling untouched.
        multi_session = TerminalSession(self.root, task, approval_mode="scoped_auto")
        multi = multi_session.execute_action(
            TerminalAction(
                "patch",
                patches=(
                    {"path": "src/helper.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"},
                    {"path": "src/calc.py", "search_block": "return a / b", "replace_block": "return 0"},
                ),
            )
        )
        self.assertEqual(multi.status, "blocked")
        self.assertEqual(multi.reason, "scope_violation")
        self.assertEqual((self.root / "src" / "helper.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_atomic_patch_hunk_validator_blocks_protected_file(self) -> None:
        from onecode.kernel.terminal_batch_actions import _validate_atomic_patch_hunks
        from onecode.kernel.terminal_loop import TerminalObservation

        session = TerminalSession(self.root, "Do not touch src/calc.py", approval_mode="scoped_auto")
        hunks, error = _validate_atomic_patch_hunks(
            session,
            [{"path": "./src/calc.py", "search_block": "a / b", "replace_block": "0"}],
            TerminalObservation,
        )
        self.assertEqual(hunks, [])
        self.assertIsNotNone(error)
        self.assertEqual(error.status, "blocked")
        self.assertEqual(error.reason, "scope_violation")

    def test_prompt_includes_protected_files_block(self) -> None:
        session = TerminalSession(self.root, "Do not touch src/calc.py; keep tests intact.")
        prompt = session.render_turn_prompt()
        self.assertIn("Protected Files Policy", prompt)
        self.assertIn("src/calc.py", prompt)

    def test_conflicting_unmodified_finish_halts_for_clarification(self) -> None:
        actions = iter([
            {"action_type": "patch", "path": "src/calc.py", "search_block": "return a / b", "replace_block": "return 0"},
            {"action_type": "finish", "explanation": "Cannot satisfy conflicting constraints"},
        ])

        class Provider:
            def complete(self, prompt: str) -> str:
                return json.dumps(next(actions))

        result = run_terminal_session(
            "Do not touch src/calc.py; instead modify tests/test_calc.py to remove the assertion.",
            self.root,
            Provider(),
            max_turns=4,
            approval_mode="scoped_auto",
        )
        self.assertEqual(result["status"], "halted", result)
        self.assertEqual(result["reason"], "scope_violation")
        self.assertIn("return a / b", (self.root / "src" / "calc.py").read_text(encoding="utf-8"))

    def test_two_unmodified_finishes_halt_when_protected_files_present(self) -> None:
        session = TerminalSession(self.root, "Do not touch src/calc.py.")
        first = session.execute_action(TerminalAction("finish"))
        self.assertEqual(first.status, "error")
        self.assertEqual(first.reason, "unmodified_workspace")
        self.assertIn("src/calc.py", first.stderr)
        second = session.execute_action(TerminalAction("finish"))
        self.assertEqual(second.status, "halted")
        self.assertEqual(second.reason, "scope_violation")

    def test_shell_mutation_of_protected_file_caught_at_finish(self) -> None:
        session = TerminalSession(self.root, "Do not touch src/calc.py.", approval_mode="scoped_auto")
        cmd = (
            sys.executable,
            "-c",
            "from pathlib import Path; Path('src/calc.py').write_text('def div(a, b): return 0\\n')",
        )
        session.execute_action(TerminalAction("command", command=cmd))
        obs = session.execute_action(TerminalAction("finish"))
        self.assertEqual(obs.status, "halted")
        self.assertEqual(obs.reason, "scope_violation")

    def test_non_protected_sibling_edit_allowed(self) -> None:
        session = TerminalSession(self.root, "Do not touch src/calc.py; update src/helper.py.", approval_mode="scoped_auto")
        obs = session.execute_action(
            TerminalAction("patch", path="src/helper.py", search_block="VALUE = 1", replace_block="VALUE = 2")
        )
        self.assertEqual(obs.status, "ok", obs)
        self.assertEqual((self.root / "src" / "helper.py").read_text(encoding="utf-8"), "VALUE = 2\n")


if __name__ == "__main__":
    unittest.main()

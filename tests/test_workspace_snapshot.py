"""Unit tests for WorkspaceSnapshot and transactional rollback on failure."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import os
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import run_terminal_session
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot


class WorkspaceSnapshotTests(unittest.TestCase):
    def test_snapshot_restores_modified_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "app.py"
            target.write_text("def hello():\n    return 'initial'\n", encoding="utf-8")

            snapshot = WorkspaceSnapshot(workspace)
            snapshot.record_before_write("app.py")

            target.write_text("def hello():\n    return 'corrupted'\n", encoding="utf-8")
            self.assertIn("corrupted", target.read_text(encoding="utf-8"))

            res = snapshot.rollback()
            self.assertTrue(res["rolled_back"])
            self.assertIn("app.py", res["restored_files"])
            self.assertEqual(target.read_text(encoding="utf-8"), "def hello():\n    return 'initial'\n")

    def test_snapshot_removes_created_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            new_file = workspace / "dirty.py"

            snapshot = WorkspaceSnapshot(workspace)
            snapshot.record_before_write("dirty.py")

            new_file.write_text("uncommitted scratchpad\n", encoding="utf-8")
            self.assertTrue(new_file.exists())

            res = snapshot.rollback()
            self.assertTrue(res["rolled_back"])
            self.assertIn("dirty.py", res["removed_files"])
            self.assertFalse(new_file.exists())

    def test_snapshot_commit_clears_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "service.py"
            target.write_text("baseline\n", encoding="utf-8")

            snapshot = WorkspaceSnapshot(workspace)
            snapshot.record_before_write("service.py")
            target.write_text("updated\n", encoding="utf-8")

            commit_res = snapshot.commit()
            self.assertTrue(commit_res["committed"])

            res = snapshot.rollback()
            self.assertEqual(len(res["restored_files"]), 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "updated\n")

    def test_terminal_session_reverts_dirty_patch_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            src = workspace / "calc.py"
            src.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

            turns = [
                json.dumps({
                    "action_type": "patch",
                    "path": "calc.py",
                    "search_block": "    return a - b\n",
                    "replace_block": "    return a + b\n",
                }),
                # Turn 2: attempts to modify forbidden test path to trigger halt
                json.dumps({
                    "action_type": "command",
                    "command": ["rm", "-f", "tests/test_calc.py"],
                }),
            ]
            turn_iter = iter(turns)

            class HaltProvider:
                def complete(self, _prompt: str) -> str:
                    return next(turn_iter)

            res = run_terminal_session(
                "Fix add function",
                workspace,
                HaltProvider(),
                max_turns=3,
                auto_approved_for_eval=True,
                rollback_on_failure=True,
            )

            self.assertEqual(res["status"], "halted")
            self.assertIn("rollback", res)
            self.assertTrue(res["rollback"]["rolled_back"])
            self.assertIn("calc.py", res["rollback"]["restored_files"])
            # The corrupted/unverified patch must have been rolled back
            self.assertEqual(src.read_text(encoding="utf-8"), "def add(a, b):\n    return a - b\n")

    def test_terminal_session_keeps_clean_patch_on_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            src = workspace / "calc.py"
            src.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

            turns = [
                json.dumps({
                    "action_type": "patch",
                    "path": "calc.py",
                    "search_block": "    return a - b\n",
                    "replace_block": "    return a + b\n",
                }),
                json.dumps({
                    "action_type": "finish",
                    "explanation": "Fixed subtraction bug in add.",
                }),
            ]
            turn_iter = iter(turns)

            class FinishProvider:
                def complete(self, _prompt: str) -> str:
                    return next(turn_iter)

            res = run_terminal_session(
                "Fix add function",
                workspace,
                FinishProvider(),
                max_turns=3,
                auto_approved_for_eval=True,
                rollback_on_failure=True,
            )

            self.assertEqual(res["status"], "completed")
            self.assertNotIn("rollback", res)
            # The clean patch must be preserved
            self.assertEqual(src.read_text(encoding="utf-8"), "def add(a, b):\n    return a + b\n")

    def test_terminal_session_single_step_hard_gate_rollback_on_syntax_regression(self) -> None:
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            src = workspace / "app.py"
            src.write_text("VAL = 0\n", encoding="utf-8")

            session = TerminalSession(
                workspace,
                "Fix add function",
                auto_approved_for_eval=True,
                hard_gate_rollback=True,
            )
            obs1 = session.execute_action(
                TerminalAction(action_type="patch", path="app.py", search_block="VAL = 0\n", replace_block="VAL = 1\n")
            )
            self.assertEqual(obs1.status, "ok")
            self.assertEqual(src.read_text(encoding="utf-8"), "VAL = 1\n")
            self.assertNotIn("hard_gate_rollback", session.steps[-1].evidence or {})

            # Consecutive valid edit on the same file without verification does not discard healthy progress.
            obs2 = session.execute_action(
                TerminalAction(action_type="patch", path="app.py", search_block="VAL = 1\n", replace_block="VAL = 2\n")
            )
            self.assertEqual(obs2.status, "ok")
            self.assertEqual(src.read_text(encoding="utf-8"), "VAL = 2\n")
            self.assertNotIn("hard_gate_rollback", session.steps[-1].evidence or {})

            # Physical syntax regression via write_file triggers single-step rollback back to VAL = 2
            obs3 = session.execute_action(
                TerminalAction(action_type="write_file", path="app.py", content="def broken(:\n")
            )
            self.assertEqual(obs3.status, "ok")
            self.assertEqual(src.read_text(encoding="utf-8"), "VAL = 2\n")
            rb = (session.steps[-1].evidence or {}).get("hard_gate_rollback")
            self.assertIsNotNone(rb)
            self.assertTrue(rb["triggered"])
            self.assertEqual(rb["scope"], "single_step")
            self.assertIn("app.py", rb["restored_files"])
            prompt = session.render_turn_prompt()
            self.assertIn("Rollback Executed:", prompt)

            # Negative control: when hard_gate_rollback=False, repeat edit is NOT reverted
            src_no = workspace / "other.py"
            src_no.write_text("X = 0\n", encoding="utf-8")
            sess_no = TerminalSession(
                workspace,
                "Fix add function",
                auto_approved_for_eval=True,
                hard_gate_rollback=False,
            )
            sess_no.execute_action(TerminalAction(action_type="patch", path="other.py", search_block="X = 0\n", replace_block="X = 1\n"))
            sess_no.execute_action(TerminalAction(action_type="patch", path="other.py", search_block="X = 1\n", replace_block="X = 2\n"))
            self.assertEqual(src_no.read_text(encoding="utf-8"), "X = 2\n")

            # Negative control: task hash variation must NOT roll back a healthy Turn-1 write
            calc = workspace / "calc.py"
            calc.write_text("C = 0\n", encoding="utf-8")
            sess_clean = TerminalSession(
                workspace,
                "fix calc.py",
                auto_approved_for_eval=True,
                hard_gate_rollback=True,
            )
            obs_clean = sess_clean.execute_action(
                TerminalAction(action_type="patch", path="calc.py", search_block="C = 0\n", replace_block="C = 7\n")
            )
            self.assertEqual(obs_clean.status, "ok")
            self.assertEqual(calc.read_text(encoding="utf-8"), "C = 7\n")
            self.assertNotIn("hard_gate_rollback", sess_clean.steps[-1].evidence or {})

    def test_f08a_rollback_on_final_verifier_failure_restores_workspace(self) -> None:
        from onecode.kernel.model_loop import run_model_task
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "src").mkdir()
            (workspace / "tests").mkdir()
            (workspace / "src/a.py").write_text("VALUE = 1\n", encoding="utf-8")
            (workspace / "tests/test_smoke.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n def test_smoke(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            turns = [
                json.dumps({"action_type": "patch", "path": "src/a.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"}),
                json.dumps({"action_type": "finish", "explanation": "done"}),
            ]
            turn_iter = iter(turns)

            class FakeTermProvider:
                def complete(self, _prompt: str, **_kwargs) -> str:
                    return next(turn_iter)

            failed = VerifierResult(
                id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
                exit_code=1, duration_ms=1, stdout_tail="", stderr_tail="FAILED (failures=1)\n",
            )
            with patch("onecode.kernel.verifier.run_verifier", return_value=failed):
                result = run_model_task(
                    "change VALUE", workspace, provider=FakeTermProvider(), run_id="f08a", model="fake", api_key="test-key",
                    agent_mode="terminal", approval_mode="scoped_auto", max_turns=3,
                    rollback_on_failure=True, sandbox_config=SandboxConfig(workspace),
                )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["delivery_status"], "blocked")
            self.assertIn("rollback", result)
            self.assertTrue(result["rollback"]["rolled_back"])
            self.assertIn("src/a.py", result["rollback"]["restored_files"])
            self.assertEqual((workspace / "src/a.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_f08b_command_mutations_and_oversized_limits_in_rollback(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "input.txt").write_text("new\n", encoding="utf-8")
            (workspace / "output.txt").write_text("original\n", encoding="utf-8")

            class CmdProvider:
                def __init__(self, cmds: list[dict]) -> None:
                    self._it = iter(cmds)

                def complete(self, _prompt: str) -> str:
                    return json.dumps(next(self._it))

            cmds = [
                {"action_type": "command", "command": ["cp", "input.txt", "output.txt"]},
                {"action_type": "command", "command": ["cp", "input.txt", "created_by_cmd.txt"]},
            ]
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                result = run_terminal_session(
                    "copy local text", workspace, CmdProvider(cmds), max_turns=2,
                    approval_mode="scoped_auto", rollback_on_failure=True,
                )

            self.assertEqual(result["reason"], "turn_limit_exhausted")
            self.assertTrue(result["rollback"]["rolled_back"])
            self.assertEqual(result["rollback"]["errors"], [])
            self.assertEqual((workspace / "output.txt").read_text(encoding="utf-8"), "original\n")
            self.assertFalse((workspace / "created_by_cmd.txt").exists())

            # Negative limit test: file exceeding max_command_file_bytes reports rolled_back=False with error
            (workspace / "big.txt").write_text("0123456789abcdef_original_big_payload\n", encoding="utf-8")
            bounded_snapshot = WorkspaceSnapshot(workspace, max_command_file_bytes=8)
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                res_big = run_terminal_session(
                    "overwrite large file",
                    workspace,
                    CmdProvider([{"action_type": "command", "command": ["cp", "input.txt", "big.txt"]}]),
                    max_turns=1,
                    approval_mode="scoped_auto",
                    rollback_on_failure=True,
                    snapshot=bounded_snapshot,
                )
            self.assertFalse(res_big["rollback"]["rolled_back"])
            self.assertTrue(any("big.txt" in err for err in res_big["rollback"]["errors"]))

    def test_snapshot_rollback_prevents_symlink_escape_jailbreak(self) -> None:
        """Verify rollback unlinks symlink and never writes to external file target."""
        with tempfile.TemporaryDirectory() as external_tmp:
            external_dir = Path(external_tmp)
            external_victim = external_dir / "victim.txt"
            external_victim.write_text("victim_untouched\n", encoding="utf-8")

            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                ws_file = workspace / "out.txt"
                ws_file.write_text("workspace_initial\n", encoding="utf-8")

                snapshot = WorkspaceSnapshot(workspace)
                snapshot.record_before_write("out.txt")

                # Adversary action: replace out.txt with symlink to external victim file
                ws_file.unlink()
                ws_file.symlink_to(external_victim)
                self.assertTrue(ws_file.is_symlink())

                # Rollback must unlink the symlink and restore out.txt inside workspace
                res = snapshot.rollback()
                self.assertTrue(res["rolled_back"])
                self.assertEqual(res["errors"], [])
                self.assertIn("out.txt", res["restored_files"])

                # External victim must be completely untouched
                self.assertEqual(external_victim.read_text(encoding="utf-8"), "victim_untouched\n")

                # Workspace file must be restored as a regular file (not a symlink)
                self.assertFalse(ws_file.is_symlink())
                self.assertEqual(ws_file.read_text(encoding="utf-8"), "workspace_initial\n")


if __name__ == "__main__":
    unittest.main()

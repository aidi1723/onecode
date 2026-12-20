"""Regressions for execution facts and workspace progress in the agent cycle."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.benchmark import BenchmarkTask, run_benchmark_task
from onecode.kernel import execution_tools
from onecode.kernel.agent_cycle import _workspace_fingerprint, run_agent_cycle
from onecode.kernel.read_preface import read_only_registry_execute, survey_reads


def scripted_proposer(script):
    pending = iter(script)
    return lambda history, allowed: next(pending, [])


def call(tool_name, **params):
    return {"tool_name": tool_name, "params": params}


class RepeatedExecutionFactsTests(unittest.TestCase):
    def test_repeated_failed_command_keeps_benchmark_failed(self):
        action = call("run_command", argv=["controlled-command"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"ONECODE_HOME": str(root / "home"), "ONECODE_WORKLOAD_BUDGET": "0"}):
                for repeated in (False, True):
                    with self.subTest(repeated=repeated):
                        workspace = root / str(repeated)
                        workspace.mkdir()
                        task = BenchmarkTask(
                            "failed-command", "run controlled failing command", "completed", [], mode="agent",
                            input={"script": [action] * (2 if repeated else 1), "max_turns": 4},
                        )
                        with patch.object(execution_tools, "_run_command", return_value=(1, "failed", "")) as run:
                            result, score = run_benchmark_task(task, workspace)
                        self.assertEqual(run.call_count, 1)
                        self.assertEqual((result["status"], result["reason"]), ("halted", "no_progress"))
                        self.assertFalse(score.passed)

    def test_repeat_preserves_prior_outcome_and_explicit_nonexecution(self):
        outcomes = [
            {"status": "completed", "reason": None, "returncode": 1, "stdout": "failed"},
            {"status": "completed", "reason": "search_miss", "content": "missing"},
            {"status": "halted", "reason": "path_not_found", "content": "not found"},
        ]
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                action = call("read_text", path="note.txt")
                executed = []

                def execute(tool_name, params, executed=executed, outcome=outcome):
                    executed.append(tool_name)
                    return outcome

                result = run_agent_cycle(
                    propose=scripted_proposer([[action], [action]]), execute=execute, max_turns=4,
                )
                original, repeated = result["turns"]
                self.assertEqual(executed, ["read_text"])
                self.assertIs(original.get("executed"), True)
                self.assertIs(repeated.get("executed"), False)
                self.assertEqual(repeated["calls"], [])
                self.assertEqual(repeated["notice"], "repeated_action")
                for key in ("status", "reason", "returncode", "output"):
                    self.assertEqual(repeated.get(key), original.get(key))
                    self.assertEqual(repeated["prior_outcome"].get(key), original.get(key))
                self.assertIs(repeated["prior_outcome"]["executed"], True)

    def test_warning_then_repeat_halt_preserves_failed_execution(self):
        action = call("run_command", argv=["controlled-command"])
        executions = []

        def execute(tool_name, params):
            executions.append(tool_name)
            return {"status": "completed", "reason": None, "returncode": 7, "stdout": "failed"}

        result = run_agent_cycle(
            propose=lambda history, allowed: [action], execute=execute,
            approve=lambda tool_name, params: True, max_turns=6,
        )
        self.assertEqual(executions, ["run_command"])
        self.assertEqual(len(result["turns"]), 3)
        self.assertEqual(result["turns"][1]["cycle"]["cycle"], "model_continue")
        self.assertEqual(result["reason"], "repeated_action")
        for turn in result["turns"][1:]:
            self.assertIs(turn.get("executed"), False)
            self.assertEqual(turn["prior_outcome"]["returncode"], 7)
            self.assertEqual(turn["prior_outcome"]["status"], "completed")
            self.assertIsNone(turn["prior_outcome"]["reason"])

    def test_repeated_successful_command_can_finish(self):
        action = call("run_command", argv=["controlled-command"])
        result = run_agent_cycle(
            propose=scripted_proposer([[action], [action]]),
            execute=lambda tool, params: {"status": "completed", "reason": None, "returncode": 0},
            approve=lambda tool, params: True, max_turns=4,
        )
        self.assertEqual(result["status"], "completed")
        self.assertIs(result["turns"][1].get("executed"), False)

    def test_actual_fix_and_successful_verification_resolves_failed_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "value.txt"
            target.write_text("broken")
            verify = call("run_command", argv=["controlled-check"])
            fix = call("write_text", path="value.txt", content="fixed")
            executions = []

            def execute(tool_name, params):
                executions.append(tool_name)
                if tool_name == "write_text":
                    target.write_text(params["content"])
                    return {"status": "completed", "reason": None}
                passed = target.read_text() == "fixed"
                return {"status": "completed", "reason": None, "returncode": 0 if passed else 1}

            result = run_agent_cycle(
                propose=scripted_proposer([[verify], [verify], [fix], [verify]]), execute=execute,
                workspace=workspace, approve=lambda tool, params: True, max_turns=6,
            )
        self.assertEqual(executions, ["run_command", "write_text", "run_command"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["turns"][-1]["returncode"], 0)

    def test_survey_uses_only_executed_read_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "note.txt").write_text("unique read payload")
            action = call("read_text", path="note.txt")
            execute = read_only_registry_execute(workspace)
            result = survey_reads(
                workspace, "read note", scripted_proposer([[action], [action]]), execute, max_turns=4,
            )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["preface"].count("unique read payload"), 1)

    def test_survey_keeps_executed_call_from_turn_ending_in_repeat_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "note.txt").write_text("unique read payload")
            action = call("read_text", path="note.txt")
            result = survey_reads(
                workspace, "read note", scripted_proposer([[action, action]]),
                read_only_registry_execute(workspace), max_turns=3,
            )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["preface"].count("unique read payload"), 1)


class WorkspaceProgressFactsTests(unittest.TestCase):
    def _workspace(self, root, filler_count):
        for index in range(filler_count):
            (root / f"a{index:04d}.txt").write_text("fixed")
        target = root / "zz-target.txt"
        target.write_text("initial")
        return target

    def test_real_writes_after_the_old_fingerprint_boundary_complete(self):
        for filler_count in (1999, 2000):
            with self.subTest(filler_count=filler_count), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                target = self._workspace(workspace, filler_count)
                script = [call("write_text", path="zz-target.txt", content=f"draft-{index}") for index in range(3)]
                task = BenchmarkTask(
                    "full-fingerprint", "three real writes", "completed",
                    [{"type": "file_contains", "path": "zz-target.txt", "text": "draft-2"}], mode="agent",
                    input={"script": script, "max_turns": 5},
                )
                with patch.dict(os.environ, {"ONECODE_HOME": str(workspace / ".onecode"), "ONECODE_WORKLOAD_BUDGET": "0"}):
                    result, score = run_benchmark_task(task, workspace)
                self.assertEqual(result["status"], "completed")
                self.assertTrue(score.passed)
                self.assertEqual(sum(len(turn["calls"]) for turn in result["turns"]), 3)
                self.assertEqual(target.read_text(), "draft-2")
                before = _workspace_fingerprint(workspace)
                target.write_text("changed")
                self.assertNotEqual(_workspace_fingerprint(workspace), before)

    def test_unchanged_large_workspaces_still_stop_before_third_tool(self):
        for filler_count in (1999, 2000):
            with self.subTest(filler_count=filler_count), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                target = self._workspace(workspace, filler_count)
                executions = []

                def execute(tool_name, params, executions=executions):
                    executions.append(params)
                    return {"status": "completed", "reason": None}

                result = run_agent_cycle(
                    propose=lambda history, allowed: [call("write_text", path="zz-target.txt", content=str(len(history)))],
                    execute=execute, workspace=workspace, approve=lambda tool, params: True, max_turns=5,
                )
                self.assertEqual(len(executions), 2)
                self.assertEqual((result["status"], result["reason"]), ("halted", "no_progress"))
                self.assertEqual(target.read_text(), "initial")

    def test_fingerprint_ignores_symlinks_and_generated_directories(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as external:
            workspace, outside = Path(tmp), Path(external)
            target = outside / "external.txt"
            target.write_text("outside")
            (workspace / "file-link").symlink_to(target)
            (workspace / "dir-link").symlink_to(outside, target_is_directory=True)
            (workspace / "broken-link").symlink_to(outside / "absent")
            (workspace / "regular.txt").write_text("regular")
            ignored = (".git", ".onecode", "node_modules", ".venv", "__pycache__")
            for directory in ignored:
                (workspace / directory).mkdir()
                (workspace / directory / "ignored.txt").write_text("before")
            before = _workspace_fingerprint(workspace)
            target.write_text("after")
            for directory in ignored:
                (workspace / directory / "ignored.txt").write_text("after")
            self.assertEqual(_workspace_fingerprint(workspace), before)
            (workspace / "regular.txt").write_text("changed")
            self.assertNotEqual(_workspace_fingerprint(workspace), before)

    def test_unreadable_file_means_unknown_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "unreadable.txt").write_text("data")
            with patch.object(Path, "read_bytes", side_effect=PermissionError("unreadable")):
                self.assertIsNone(_workspace_fingerprint(workspace))

    def test_unreadable_directory_means_unknown_coverage(self):
        def unreadable_walk(workspace, *, onerror=None):
            if onerror is not None:
                onerror(PermissionError("directory unreadable"))
            return iter(())

        with patch("onecode.kernel.agent_cycle.os.walk", side_effect=unreadable_walk):
            self.assertIsNone(_workspace_fingerprint(Path("unreadable-workspace")))

    def test_unknown_fingerprints_are_bounded_by_turn_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("onecode.kernel.agent_cycle._workspace_fingerprint", return_value=None):
                result = run_agent_cycle(
                    propose=lambda history, allowed: [call("write_text", path="note.txt", content=str(len(history)))],
                    execute=lambda tool, params: {"status": "completed", "reason": None},
                    workspace=Path(tmp), approve=lambda tool, params: True, max_turns=4,
                )
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(sum(len(turn["calls"]) for turn in result["turns"]), 4)

    def test_unknown_fingerprint_neither_counts_nor_clears_proven_stalls(self):
        fingerprints = ["same", "same", None, None, "same", "same"]
        with tempfile.TemporaryDirectory() as tmp:
            with patch("onecode.kernel.agent_cycle._workspace_fingerprint", side_effect=fingerprints):
                result = run_agent_cycle(
                    propose=lambda history, allowed: [call("write_text", path="note.txt", content=str(len(history)))],
                    execute=lambda tool, params: {"status": "completed", "reason": None},
                    workspace=Path(tmp), approve=lambda tool, params: True, max_turns=6,
                )
        self.assertEqual(result["reason"], "no_progress")
        self.assertEqual(sum(len(turn["calls"]) for turn in result["turns"]), 3)


if __name__ == "__main__":
    unittest.main()

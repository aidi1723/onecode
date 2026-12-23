"""Execution closure: real effects must survive faults and deadline stops."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.kernel import execution_engine, runner
from onecode.kernel.execution_contracts import ExecutionPlan, ExecutionStep, GuardrailConfig, ToolCallSpec
from onecode.kernel.execution_engine import execute_plan
from onecode.kernel.execution_tools import RunCommandTool, ToolDefinition, ToolRegistry, WriteTextTool
from onecode.kernel.logos_gate import LogosGate
from onecode.kernel.run_inspection import inspect_run


class ProbeTool(ToolDefinition):
    def __init__(self, name, effect):
        super().__init__(name=name, requires_approval=False, runner_managed=False)
        object.__setattr__(self, "effect", effect)

    def plan_action(self, params):
        return {"action_type": self.name}

    def execute(self, params, workspace):
        return self.effect(workspace)


def step(name, tools, depends_on=()):
    return ExecutionStep(name, name, [ToolCallSpec(tool, params) for tool, params in tools], list(depends_on))


class ExecutionClosureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name) / "workspace"
        self.workspace.mkdir()
        for patcher in (
            patch.dict("os.environ", {"ONECODE_HOME": str(Path(self.temp.name) / "home")}),
            patch("onecode.kernel.execution_engine.load_mcp_servers"),
            patch("onecode.kernel.runner.select_validated_skill_evidence", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def execute(self, steps, tools, **kwargs):
        self.run_id = kwargs.pop("run_id", "closure")
        return execute_plan(ExecutionPlan("closure", steps), self.workspace,
                            run_id=self.run_id, tool_registry=ToolRegistry(tools),
                            require_explicit_approval=False, **kwargs)

    def evidence(self):
        _, summary = inspect_run(self.workspace, getattr(self, "run_id", "closure"))
        ledger = json.loads(Path(summary["ledger_path"]).read_text())
        manifest = json.loads(Path(summary["manifest_path"]).read_text())
        return ledger, manifest, summary

    def test_tool_exception_retains_earlier_tools_parallel_success_and_skipped_steps(self):
        for exception in (TypeError, KeyError):
            with self.subTest(exception=exception.__name__):
                def boom(_, exception=exception):
                    raise exception("tool exploded")
                def write(workspace):
                    (workspace / "marker").write_text("real effect")
                    return {"marker": "real effect"}
                trace = self.execute([
                    step("fault", [("probe", {}), ("boom", {})]),
                    step("parallel", [("probe", {})]),
                    step("after", [("probe", {})], ["fault"]),
                ], [ProbeTool("probe", write), ProbeTool("boom", boom)], run_id="closure-" + exception.__name__)
                self.assertFalse(trace.success)
                self.assertEqual([s.status for s in trace.step_results], ["failed", "completed", "skipped"])
                self.assertTrue(trace.step_results[0].tool_results[0].success)
                self.assertEqual(trace.step_results[0].tool_results[1].output["payload"]["error_type"], exception.__name__)
                self.assertEqual(trace.step_results[2].tool_results, [])
                self.assertTrue((self.workspace / "marker").exists())
                ledger, manifest, summary = self.evidence()
                self.assertEqual((ledger["status"], manifest["status"], summary["status"]), ("halted",) * 3)
                self.assertEqual((ledger["requested_count"], ledger["completed_count"], ledger["failed_count"], ledger["skipped_count"]), (3, 1, 1, 1))

    def test_later_exception_overwrites_runner_local_success_without_losing_checkpoint(self):
        def boom(_):
            raise TypeError("late failure")
        trace = self.execute([
            step("write", [("write_text", {"path": "kept.txt", "content": "kept"})]),
            step("fault", [("boom", {})], ["write"]),
            step("never", [("boom", {})], ["fault"]),
        ], [WriteTextTool(), ProbeTool("boom", boom)])
        self.assertFalse(trace.success)
        self.assertEqual((self.workspace / "kept.txt").read_text(), "kept")
        ledger, manifest, _ = self.evidence()
        self.assertEqual(ledger["status"], "halted")
        self.assertTrue(ledger["partial"])
        self.assertEqual(manifest["status"], "halted")
        self.assertTrue(any(c["status"] == "completed" and c["intent_type"] == "write_text" for c in manifest["checkpoints"]))
        self.assertEqual(ledger["requested_count"], 3)

    def test_preexecution_deadline_skips_every_step_without_tool_checkpoint(self):
        with patch.object(execution_engine, "time_budget_exceeded", return_value=True):
            trace = self.execute([step(str(i), [("probe", {})]) for i in range(3)],
                                 [ProbeTool("probe", lambda _: self.fail("must not start"))])
        self.assertFalse(trace.success)
        self.assertEqual(len(trace.step_results), 3)
        self.assertTrue(all(s.status == "skipped" and s.reason == "time_budget_exceeded" for s in trace.step_results))
        ledger, manifest, summary = self.evidence()
        self.assertEqual(ledger["requested_count"], 3)
        self.assertEqual(ledger["skipped_count"], 3)
        self.assertEqual(manifest["checkpoints"], [])
        self.assertEqual(summary["checkpoint_count"], 0)

    def test_plan_counts_steps_separately_from_multiple_tool_checkpoints(self):
        trace = self.execute([step("both", [("probe", {}), ("probe", {})])], [ProbeTool("probe", lambda _: {})])
        self.assertTrue(trace.success)
        ledger, manifest, summary = self.evidence()
        self.assertEqual((ledger["requested_count"], ledger["completed_count"]), (1, 1))
        self.assertEqual(ledger["checkpoint_count"], 2)
        self.assertEqual(len(manifest["checkpoints"]), 2)
        self.assertEqual(summary["requested_count"], 1)

    def test_last_tool_overrun_fails_step_but_retains_actual_tool_output(self):
        def slow_write(workspace):
            time.sleep(0.15)
            (workspace / "late").write_text("exists")
            return {"written": "late"}
        trace = self.execute([step("slow", [("slow", {})])], [ProbeTool("slow", slow_write)],
                             guardrails=GuardrailConfig(max_duration_ms=80))
        self.assertFalse(trace.success)
        self.assertEqual(trace.reason, "time_budget_exceeded")
        self.assertEqual(trace.step_results[0].status, "failed")
        self.assertTrue(trace.step_results[0].tool_results[0].success)
        self.assertTrue((self.workspace / "late").exists())
        ledger, manifest, _ = self.evidence()
        self.assertEqual(ledger["status"], "halted")
        self.assertEqual(manifest["checkpoints"][0]["status"], "completed")

    def test_deadline_stops_subsequent_tools_in_the_same_step(self):
        def slow(_):
            time.sleep(0.15)
            return {}
        trace = self.execute([step("slow", [("slow", {}), ("never", {})])],
                             [ProbeTool("slow", slow), ProbeTool("never", lambda _: self.fail("must not start"))],
                             guardrails=GuardrailConfig(max_duration_ms=80))
        self.assertEqual(trace.reason, "time_budget_exceeded")
        self.assertEqual(len(trace.step_results[0].tool_results), 1)

    def test_future_escape_still_closes_plan_and_preserves_parallel_success(self):
        real_execute_step = execution_engine.execute_step
        def escape(step, *args, **kwargs):
            if step.id == "fault":
                raise KeyError("future escape")
            return real_execute_step(step, *args, **kwargs)
        with patch.object(execution_engine, "execute_step", side_effect=escape):
            trace = self.execute([step("good", [("probe", {})]), step("fault", [("probe", {})])],
                                 [ProbeTool("probe", lambda _: {"real": True})])
        self.assertFalse(trace.success)
        self.assertEqual([s.status for s in trace.step_results], ["completed", "failed"])
        self.assertEqual(self.evidence()[0]["status"], "halted")

    def test_process_control_exceptions_propagate(self):
        for exception in (KeyboardInterrupt, SystemExit):
            def interrupt(_, exception=exception):
                raise exception()
            with self.subTest(exception=exception.__name__), self.assertRaises(exception):
                self.execute([step("interrupt", [("probe", {})])], [ProbeTool("probe", interrupt)],
                             run_id="closure-" + exception.__name__)

    def test_persistence_error_cannot_report_completed(self):
        with patch.object(execution_engine, "write_ledger", side_effect=OSError("disk full")), self.assertRaisesRegex(OSError, "disk full"):
            self.execute([step("ok", [("probe", {})])], [ProbeTool("probe", lambda _: {})])

    def test_engine_caps_command_timeout_to_remaining_budget(self):
        timeouts = []
        def command(argv, workspace, timeout, **kwargs):
            timeouts.append(timeout)
            return 0, "ok", ""
        with patch("onecode.kernel.execution_tools._run_command", side_effect=command):
            trace = self.execute([step("command", [("run_command", {"argv": ["probe"], "timeout_seconds": 60})])],
                                 [RunCommandTool()], guardrails=GuardrailConfig(max_duration_ms=500))
        self.assertTrue(trace.success)
        self.assertGreater(timeouts[0], 0)
        self.assertLessEqual(timeouts[0], 0.5)

    def test_command_timeout_is_execution_failure(self):
        with patch("onecode.kernel.execution_tools._run_command", side_effect=subprocess.TimeoutExpired(["probe"], 1)):
            result = RunCommandTool().execute({"argv": ["probe"]}, self.workspace)
        self.assertEqual(result["reason"], "command_timeout")

    def test_immediate_action_timeout_retains_exception_instead_of_wait_timeout(self):
        def raise_timeout():
            raise TimeoutError("local action deadline")
        with LogosGate(http_timeout_seconds=60) as gate:
            result = gate.run_bounded_action(raise_timeout)
        self.assertEqual(result["reason"], "action_exception")
        self.assertEqual(result["payload"], {"error_type": "TimeoutError", "error_message_tail": "local action deadline"})

    def test_runner_budget_after_real_write_keeps_completed_asset_and_checkpoint(self):
        real_run_intent = runner.run_intent
        def delayed(*args):
            result = real_run_intent(*args)
            time.sleep(0.15)
            return result
        with patch.object(runner, "run_intent", side_effect=delayed):
            result = runner.run_task("write", self.workspace, run_id="closure", write_path="kept.txt", write_content="kept", max_run_seconds=0.08)
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual((self.workspace / "kept.txt").read_text(), "kept")
        self.assertEqual(len(result["assets"]), 1)
        self.assertEqual(result["assets"][0]["status"], "completed")
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        self.assertTrue(any(c["status"] == "completed" and c["intent_type"] == "write_text" for c in manifest["checkpoints"]))
        self.assertEqual(manifest["status"], "halted")
        self.assertEqual(inspect_run(self.workspace, "closure")[0], 0)

    def test_runner_preexecution_deadline_prevents_write(self):
        with patch.object(runner, "run_deadline_breach", return_value={"budget": "max_run_seconds"}):
            result = runner.run_task("write", self.workspace, run_id="closure", write_path="never.txt", write_content="no")
        self.assertEqual(result["status"], "halted")
        self.assertFalse((self.workspace / "never.txt").exists())
        self.assertEqual(result["assets"], [])

    def test_progress_callback_failure_preserves_all_finished_parallel_steps(self):
        def callback(_):
            raise TypeError("progress consumer failed")
        trace = self.execute([step("one", [("probe", {})]), step("two", [("probe", {})]),
                              step("later", [("probe", {})], ["two"])],
                             [ProbeTool("probe", lambda _: {"done": True})], on_turn=callback)
        self.assertFalse(trace.success)
        self.assertEqual(len(trace.runner_results), 2)
        self.assertEqual(len(trace.step_results), 3)
        self.assertEqual(trace.step_results[-1].status, "skipped")
        self.assertTrue(all(s.tool_results[0].success for s in trace.step_results[:2]))
        self.assertEqual(self.evidence()[0]["status"], "halted")

    def test_final_layer_checks_time_spent_delivering_progress(self):
        trace = self.execute([step("one", [("probe", {})])], [ProbeTool("probe", lambda _: {})],
                             on_turn=lambda _: time.sleep(0.15), guardrails=GuardrailConfig(max_duration_ms=80))
        self.assertFalse(trace.success)
        self.assertEqual(trace.reason, "time_budget_exceeded")
        self.assertTrue(trace.step_results[0].tool_results[0].success)

    def test_inspection_detects_corrupted_checkpoint_and_step_counts(self):
        self.execute([step("both", [("probe", {}), ("probe", {})])], [ProbeTool("probe", lambda _: {})])
        ledger, _, summary = self.evidence()
        for field in ("completed_count", "checkpoint_count", "checkpoint_completed_count", "checkpoint_failed_count"):
            with self.subTest(field=field):
                corrupted = {**ledger, field: 999}
                Path(summary["ledger_path"]).write_text(json.dumps(corrupted))
                self.assertEqual(inspect_run(self.workspace, "closure")[1]["status"], "corrupt")
        Path(summary["ledger_path"]).write_text(json.dumps(ledger))

    def test_legacy_checkpoint_counts_remain_validated(self):
        self.execute([step("both", [("probe", {}), ("probe", {})])], [ProbeTool("probe", lambda _: {})])
        ledger, _, summary = self.evidence()
        legacy = {key: value for key, value in ledger.items() if not key.startswith("checkpoint_")}
        legacy.update(requested_count=2, completed_count=2)
        Path(summary["ledger_path"]).write_text(json.dumps(legacy))
        self.assertEqual(inspect_run(self.workspace, "closure")[0], 0)
        legacy["completed_count"] = 1
        Path(summary["ledger_path"]).write_text(json.dumps(legacy))
        self.assertEqual(inspect_run(self.workspace, "closure")[1]["status"], "corrupt")

    def test_runner_nonfailed_stop_cannot_complete_an_unfinished_batch(self):
        real_run_intent = runner.run_intent
        def soft_stop(*args):
            result, preflight = real_run_intent(*args)
            return {**result, "reason": "search_miss"}, preflight
        with patch.object(runner, "run_intent", side_effect=soft_stop):
            result = runner.run_task("two writes", self.workspace, run_id="closure", plan_actions=[
                {"action_type": "write_text", "path": "one.txt", "content": "one"},
                {"action_type": "write_text", "path": "two.txt", "content": "two"},
            ])
        self.assertEqual(result["status"], "halted")
        self.assertTrue(result["partial"])
        self.assertEqual(result["requested_count"], 2)
        self.assertEqual(len(result["assets"]), 1)
        self.assertTrue((self.workspace / "one.txt").exists())
        self.assertFalse((self.workspace / "two.txt").exists())
        self.assertEqual(inspect_run(self.workspace, "closure")[1]["status"], "halted")

    def test_preflight_exception_after_write_finalizes_run_without_fake_tool(self):
        class InvalidPlanTool(ProbeTool):
            def plan_action(self, params):
                raise KeyError("invalid tool planning state")
        trace = self.execute([
            step("write", [("write_text", {"path": "prior.txt", "content": "saved"})]),
            step("invalid", [("invalid", {})], ["write"]),
            step("never", [("invalid", {})], ["invalid"]),
        ], [WriteTextTool(), InvalidPlanTool("invalid", lambda _: self.fail("must not execute"))])
        self.assertFalse(trace.success)
        self.assertEqual([s.status for s in trace.step_results], ["completed", "failed", "skipped"])
        self.assertEqual(trace.step_results[1].tool_results, [])
        self.assertEqual(trace.step_results[1].error["error_type"], "KeyError")
        ledger, manifest, _ = self.evidence()
        self.assertEqual((ledger["status"], manifest["status"]), ("halted", "halted"))
        self.assertEqual(ledger["checkpoint_count"], 1)

    def test_approval_callback_exception_closes_earlier_completed_layer(self):
        def approve(current):
            if current.id == "second":
                raise TypeError("approval consumer failed")
            return True
        trace = self.execute([
            step("first", [("write_text", {"path": "first.txt", "content": "saved"})]),
            step("second", [("write_text", {"path": "second.txt", "content": "never"})], ["first"]),
        ], [WriteTextTool()], approval_callback=approve)
        self.assertFalse(trace.success)
        self.assertEqual([s.status for s in trace.step_results], ["completed", "failed"])
        self.assertTrue((self.workspace / "first.txt").exists())
        self.assertFalse((self.workspace / "second.txt").exists())
        self.assertEqual(self.evidence()[0]["status"], "halted")

    def test_host_command_honors_fractional_plan_budget(self):
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            started = time.monotonic()
            trace = self.execute([step("bounded", [("run_command", {
                "argv": [sys.executable, "-c", "import time; time.sleep(5)"], "timeout_seconds": 60,
            })])], [RunCommandTool()], guardrails=GuardrailConfig(max_duration_ms=150))
        self.assertFalse(trace.success)
        self.assertEqual(trace.reason, "command_timeout")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.evidence()[0]["status"], "halted")

    def test_approval_time_consumes_budget_before_tool_start(self):
        def approve(_):
            time.sleep(0.15)
            return True
        trace = self.execute([step("write", [("write_text", {"path": "never.txt", "content": "no"})])],
                             [WriteTextTool()], approval_callback=approve,
                             guardrails=GuardrailConfig(max_duration_ms=80))
        self.assertFalse(trace.success)
        self.assertEqual(trace.reason, "time_budget_exceeded")
        self.assertEqual(trace.step_results[0].status, "skipped")
        self.assertEqual(trace.step_results[0].tool_results, [])
        self.assertFalse((self.workspace / "never.txt").exists())

    def test_docker_fractional_budget_does_not_round_up_or_launch(self):
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "docker"}), patch(
            "onecode.kernel.sandbox.run_in_reused_sandbox"
        ) as launch:
            result = RunCommandTool().execute({"argv": ["probe"]}, self.workspace, deadline=time.monotonic() + 0.5)
        self.assertEqual(result["reason"], "command_timeout")
        launch.assert_not_called()

    def test_cli_projection_exposes_bounded_redacted_exception_detail(self):
        from onecode.kernel.execution_plan_loader import execution_trace_to_dict
        def fail(_):
            raise TypeError("x" * 2000 + " api_key=very_private_credential")
        trace = self.execute([step("bad", [("probe", {})])], [ProbeTool("probe", fail)])
        projected = execution_trace_to_dict(trace)
        error = projected["step_results"][0]["error"]
        self.assertEqual(error["error_type"], "TypeError")
        self.assertLessEqual(len(error["error_message_tail"]), 1024)
        self.assertNotIn("very_private_credential", json.dumps(projected))
        self.assertNotIn("very_private_credential", json.dumps(self.evidence()[0]))

    def test_cli_projection_omits_exception_detail_for_success(self):
        from onecode.kernel.execution_plan_loader import execution_trace_to_dict
        trace = self.execute([step("ok", [("probe", {})])], [ProbeTool("probe", lambda _: {})])
        self.assertNotIn("error", execution_trace_to_dict(trace)["step_results"][0])

    def test_inspection_rejects_malformed_plan_ids_without_raising(self):
        self.execute([step("one", [("probe", {})])], [ProbeTool("probe", lambda _: {})])
        ledger, _, summary = self.evidence()
        ledger["execution_step_results"][0]["step_id"] = []
        Path(summary["ledger_path"]).write_text(json.dumps(ledger))
        self.assertEqual(inspect_run(self.workspace, "closure")[1]["status"], "corrupt")

    def test_inspection_rejects_nonstring_plan_status_without_raising(self):
        self.execute([step("one", [("probe", {})])], [ProbeTool("probe", lambda _: {})])
        ledger, _, summary = self.evidence()
        for status in ([], {}, None):
            with self.subTest(status=status):
                ledger["execution_step_results"][0]["status"] = status
                Path(summary["ledger_path"]).write_text(json.dumps(ledger))
                code, inspected = inspect_run(self.workspace, "closure")
                self.assertEqual(code, 1)
                self.assertEqual(inspected["status"], "corrupt")
                self.assertEqual(inspected["corrupt_reason"], "execution_step_count_mismatch")

    def test_new_plan_evidence_requires_every_step_and_checkpoint_counter(self):
        self.execute([step("one", [("probe", {})])], [ProbeTool("probe", lambda _: {})])
        ledger, _, summary = self.evidence()
        fields = ("requested_count", "completed_count", "skipped_count", "failed_count",
                  "checkpoint_count", "checkpoint_completed_count", "checkpoint_skipped_count", "checkpoint_failed_count")
        for field in fields:
            with self.subTest(missing=field):
                corrupted = {key: value for key, value in ledger.items() if key != field}
                Path(summary["ledger_path"]).write_text(json.dumps(corrupted))
                code, inspected = inspect_run(self.workspace, "closure")
                self.assertEqual(code, 1)
                self.assertEqual(inspected["status"], "corrupt")
        # Specifically reproduce the bypass: missing base field hid a bad checkpoint total.
        corrupted = {key: value for key, value in ledger.items() if key != "requested_count"}
        corrupted["checkpoint_count"] = 999
        Path(summary["ledger_path"]).write_text(json.dumps(corrupted))
        self.assertEqual(inspect_run(self.workspace, "closure")[1]["status"], "corrupt")
        Path(summary["ledger_path"]).write_text(json.dumps(ledger))
        self.assertEqual(inspect_run(self.workspace, "closure")[0], 0)

    def test_new_plan_evidence_rejects_invalid_counter_types_and_values(self):
        self.execute([step("one", [("probe", {})])], [ProbeTool("probe", lambda _: {})])
        ledger, _, summary = self.evidence()
        fields = ("requested_count", "completed_count", "skipped_count", "failed_count",
                  "checkpoint_count", "checkpoint_completed_count", "checkpoint_skipped_count", "checkpoint_failed_count")
        for field in fields:
            for value in (True, False, "1", [], {}, None, -1):
                with self.subTest(field=field, value=value):
                    Path(summary["ledger_path"]).write_text(json.dumps({**ledger, field: value}))
                    code, inspected = inspect_run(self.workspace, "closure")
                    self.assertEqual(code, 1)
                    self.assertEqual(inspected["status"], "corrupt")
        Path(summary["ledger_path"]).write_text(json.dumps(ledger))
        self.assertEqual(inspect_run(self.workspace, "closure")[0], 0)

    def test_any_checkpoint_counter_marks_new_plan_evidence(self):
        self.execute([step("one", [("probe", {})])], [ProbeTool("probe", lambda _: {})])
        ledger, _, summary = self.evidence()
        fields = ("checkpoint_count", "checkpoint_completed_count", "checkpoint_skipped_count", "checkpoint_failed_count")
        for retained in fields:
            with self.subTest(only_counter=retained):
                corrupted = {key: value for key, value in ledger.items() if key not in fields or key == retained}
                Path(summary["ledger_path"]).write_text(json.dumps(corrupted))
                self.assertEqual(inspect_run(self.workspace, "closure")[1]["status"], "corrupt")

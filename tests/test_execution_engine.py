import tempfile
import threading
import unittest
import json
import hashlib
import time
from pathlib import Path
from unittest.mock import patch

from onecode.cli import main
from onecode.kernel.execution_contracts import (
    ExecutionPlan,
    ExecutionStep,
    GuardrailConfig,
    ToolCallSpec,
)
from onecode.kernel.execution_engine import execute_plan
from onecode.kernel.execution_guardrails import validate_plan
from onecode.kernel.execution_tools import default_tool_registry
from onecode.kernel.execution_plan_loader import execution_trace_to_dict
from tests.state_policy_adapter import StatePolicy
from onecode.kernel.run_inspection import inspect_run


class ExecutionEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._temp_home = tempfile.TemporaryDirectory()
        self._home_patch = patch.dict("os.environ", {"ONECODE_HOME": self._temp_home.name})
        self._home_patch.start()
        self.addCleanup(self._home_patch.stop)
        self.addCleanup(self._temp_home.cleanup)

    def test_guarded_step_requires_explicit_approval_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="guarded write",
                steps=[
                    ExecutionStep(
                        id="write",
                        description="write output",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "out.txt", "content": "blocked\n"},
                            )
                        ],
                    )
                ],
            )

            trace = execute_plan(plan, workspace=workspace, require_explicit_approval=True)

            self.assertFalse(trace.success)
            self.assertEqual(trace.reason, "approval_required")
            self.assertFalse((workspace / "out.txt").exists())

    def test_execute_plan_emits_each_step_as_it_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "a.txt").write_text("a\n", encoding="utf-8")
            seen: list[str] = []

            def on_turn(turn):
                seen.append(turn["step_id"])
                self.assertEqual(turn["tool_names"], ["read_text"])
                self.assertEqual(turn["status"], "completed")

            trace = execute_plan(
                ExecutionPlan(
                    task="read twice",
                    steps=[
                        ExecutionStep(
                            id="first",
                            description="read",
                            tool_calls=[ToolCallSpec(tool_name="read_text", params={"path": "a.txt"})],
                        ),
                        ExecutionStep(
                            id="second",
                            description="read again",
                            depends_on=["first"],
                            tool_calls=[ToolCallSpec(tool_name="read_text", params={"path": "a.txt"})],
                        ),
                    ],
                ),
                workspace=workspace,
                on_turn=on_turn,
            )

        self.assertTrue(trace.success)
        self.assertEqual(seen, ["first", "second"])

    def test_guardrail_config_rejects_boolean_numeric_limits(self):
        with self.assertRaisesRegex(ValueError, "max_steps must be positive"):
            GuardrailConfig(max_steps=True)
        with self.assertRaisesRegex(ValueError, "max_tool_calls_per_step must be positive"):
            GuardrailConfig(max_tool_calls_per_step=True)
        with self.assertRaisesRegex(ValueError, "max_duration_ms must be positive"):
            GuardrailConfig(max_duration_ms=True)
        with self.assertRaisesRegex(ValueError, "max_consecutive_failures must be positive"):
            GuardrailConfig(max_consecutive_failures=True)

    def test_validate_plan_rejects_excessive_steps_and_forbidden_tools(self):
        too_many_steps = ExecutionPlan(
            task="too large",
            steps=[
                ExecutionStep(id=f"s{index}", description="noop", tool_calls=[])
                for index in range(3)
            ],
        )

        excessive = validate_plan(too_many_steps, GuardrailConfig(max_steps=2))

        self.assertFalse(excessive.valid)
        self.assertEqual(excessive.reason, "max_steps_exceeded")

        forbidden_plan = ExecutionPlan(
            task="bad tool",
            steps=[
                ExecutionStep(
                    id="s1",
                    description="execute",
                    tool_calls=[ToolCallSpec(tool_name="bash_execution", params={})],
                )
            ],
        )

        forbidden = validate_plan(forbidden_plan, GuardrailConfig(forbidden_tools=["bash_execution"]))

        self.assertFalse(forbidden.valid)
        self.assertEqual(forbidden.reason, "forbidden_tool")

    def test_execute_plan_routes_write_and_patch_tools_through_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="build then patch",
                steps=[
                    ExecutionStep(
                        id="write",
                        description="create file",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/mesh.py", "content": "def status():\n    return False\n"},
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="patch",
                        description="patch file",
                        depends_on=["write"],
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="patch_text",
                                params={
                                    "path": "src/mesh.py",
                                    "search_block": "return False",
                                    "replace_block": "return True",
                                },
                            )
                        ],
                    ),
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="execution-plan-run",
                tool_registry=default_tool_registry(),
                approval_callback=lambda step: True,
            )

            self.assertTrue(trace.success)
            self.assertEqual([step.status for step in trace.step_results], ["completed", "completed"])
            self.assertEqual((workspace / "src" / "mesh.py").read_text(encoding="utf-8"), "def status():\n    return True\n")
            self.assertEqual(trace.runner_results[-1]["status"], "completed")
            self.assertEqual(trace.runner_results[-1]["intent_type"], "patch_text")

    def test_execute_plan_skips_step_when_dependency_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="failed dependency",
                steps=[
                    ExecutionStep(
                        id="bad",
                        description="bad patch",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="patch_text",
                                params={
                                    "path": "src/missing.py",
                                    "search_block": "missing",
                                    "replace_block": "new",
                                },
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="dependent",
                        description="should skip",
                        depends_on=["bad"],
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/after.py", "content": "AFTER = True\n"},
                            )
                        ],
                    ),
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="execution-dependency-run",
                tool_registry=default_tool_registry(),
                approval_callback=lambda step: True,
            )

            self.assertFalse(trace.success)
            self.assertEqual([step.status for step in trace.step_results], ["failed", "skipped"])
            self.assertEqual(trace.step_results[0].reason, "patch_target_not_found")
            self.assertEqual(trace.step_results[1].reason, "dependencies_not_met")
            self.assertFalse((workspace / "src" / "after.py").exists())

    def test_execute_plan_breaks_immediately_on_sovereignty_breach(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="unsafe then next",
                steps=[
                    ExecutionStep(
                        id="unsafe",
                        description="escape workspace",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "../outside.py", "content": "BAD = True\n"},
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="next",
                        description="must not run after safety breach",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/after.py", "content": "AFTER = True\n"},
                            )
                        ],
                    ),
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="execution-safety-break-run",
                tool_registry=default_tool_registry(),
                guardrails=GuardrailConfig(max_consecutive_failures=3),
                approval_callback=lambda step: True,
            )

            self.assertFalse(trace.success)
            self.assertEqual(len(trace.step_results), 2)
            self.assertEqual(trace.step_results[0].status, "failed")
            self.assertEqual(trace.step_results[0].reason, "sovereignty_breach")
            self.assertEqual(trace.step_results[1].status, "skipped")
            self.assertEqual(trace.step_results[1].tool_results, [])
            self.assertFalse((workspace / "src" / "after.py").exists())

    def test_execute_plan_runs_independent_steps_in_parallel_with_stable_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="parallel independent writes",
                steps=[
                    ExecutionStep(
                        id="first",
                        description="first independent write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/first.py", "content": "FIRST = True\n"},
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="second",
                        description="second independent write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/second.py", "content": "SECOND = True\n"},
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="after",
                        description="dependent write",
                        depends_on=["first", "second"],
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/after.py", "content": "AFTER = True\n"},
                            )
                        ],
                    ),
                ],
            )
            start_times: dict[str, float] = {}
            finish_times: dict[str, float] = {}
            lock = threading.Lock()
            barrier = threading.Barrier(2, timeout=2.0)

            def slow_run_task(task, *, workspace, run_id, resume_from_run_id, plan_actions, max_run_seconds):
                path = plan_actions[0]["path"]
                with lock:
                    start_times[path] = time.monotonic()
                if path in {"src/first.py", "src/second.py"}:
                    barrier.wait()
                target = workspace / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(plan_actions[0]["content"], encoding="utf-8")
                with lock:
                    finish_times[path] = time.monotonic()
                return {
                    "status": "completed",
                    "reason": None,
                    "payload": {"path": str(target), "sha256": hashlib.sha256(target.read_bytes()).hexdigest()},
                    "intent_type": plan_actions[0]["action_type"],
                }

            with patch("onecode.kernel.execution_engine.run_task", side_effect=slow_run_task):
                trace = execute_plan(
                    plan,
                    workspace=workspace,
                    run_id="parallel-run",
                    tool_registry=default_tool_registry(),
                    approval_callback=lambda step: True,
                )

            self.assertTrue(trace.success)
            self.assertEqual([step.step_id for step in trace.step_results], ["first", "second", "after"])
            self.assertGreaterEqual(
                start_times["src/after.py"],
                max(finish_times["src/first.py"], finish_times["src/second.py"]),
            )
            self.assertTrue(all(step.duration_ms >= 0 for step in trace.step_results))
            trace_dict = execution_trace_to_dict(trace)
            self.assertEqual(
                [step["duration_ms"] for step in trace_dict["step_results"]],
                [step.duration_ms for step in trace.step_results],
            )

    def test_parallel_steps_append_distinct_checkpoints_to_shared_run_manifest(self):
        from onecode.cli import inspect_run

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="parallel evidence",
                steps=[
                    ExecutionStep(
                        id="first",
                        description="first independent write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/first.py", "content": "FIRST = True\n"},
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="second",
                        description="second independent write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/second.py", "content": "SECOND = True\n"},
                            )
                        ],
                    ),
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="parallel-evidence",
                approval_callback=lambda step: True,
            )

            run_root = workspace / ".onecode" / "runs" / "parallel-evidence"
            manifest = json.loads((run_root / "manifest.json").read_text(encoding="utf-8"))
            checkpoint_paths = sorted((run_root / "checkpoints").glob("*.json"))
            ledger_lines = (run_root / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
            final_ledger = json.loads(ledger_lines[-1])
            inspect_exit_code, inspect_summary = inspect_run(workspace, "parallel-evidence")

            self.assertTrue(trace.success)
            self.assertEqual(len(manifest["checkpoints"]), 2)
            self.assertEqual([checkpoint.name for checkpoint in checkpoint_paths], ["0001.json", "0002.json"])
            self.assertEqual(len(ledger_lines), 3)
            self.assertEqual(final_ledger["intent_type"], "execution_plan")
            self.assertEqual(final_ledger["requested_count"], 2)
            self.assertEqual(final_ledger["completed_count"], 2)
            self.assertEqual(inspect_exit_code, 0)
            self.assertEqual(inspect_summary["status"], "completed")
            self.assertEqual(inspect_summary["requested_count"], 2)
            self.assertEqual(inspect_summary["completed_count"], 2)
            self.assertEqual(inspect_summary["checkpoint_count"], 2)

    def test_execute_plan_records_global_status_from_parallel_step_statuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="global status",
                steps=[
                    ExecutionStep(
                        id="ok",
                        description="completed write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/ok.py", "content": "OK = True\n"},
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="bad",
                        description="missing patch",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="patch_text",
                                params={
                                    "path": "src/missing.py",
                                    "search_block": "missing",
                                    "replace_block": "new",
                                },
                            )
                        ],
                    ),
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="global-status-run",
                tool_registry=default_tool_registry(),
                approval_callback=lambda step: True,
            )

            expected = StatePolicy.aggregate_status(
                [
                    StatePolicy.classify_outcome("completed", None),
                    StatePolicy.classify_outcome("halted", "patch_target_not_found"),
                ]
            )
            self.assertFalse(trace.success)
            self.assertEqual(trace.global_status_code, expected)
            self.assertEqual(trace.global_transition.action, StatePolicy.transition(expected).action)
            self.assertEqual(trace.global_entropy_decision, "accept")
            self.assertGreaterEqual(trace.global_entropy, StatePolicy.ENTROPY_THRESHOLD)

    def test_execute_plan_accepts_positive_low_entropy_parallel_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="entropy accepts all success",
                steps=[
                    ExecutionStep(
                        id="first",
                        description="first full-high write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/first.py", "content": "FIRST = True\n"},
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="second",
                        description="second full-high write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/second.py", "content": "SECOND = True\n"},
                            )
                        ],
                    ),
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="entropy-success-run",
                approval_callback=lambda step: True,
            )

            self.assertTrue(trace.success)
            self.assertEqual(trace.global_status_code, StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P111))
            self.assertEqual(trace.global_entropy_decision, "accept_positive_polarity")
            self.assertEqual(trace.global_transition.action, "cooldown")

    def test_execution_trace_dict_exports_global_status_and_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="trace global status",
                steps=[
                    ExecutionStep(
                        id="write",
                        description="create file",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/mesh.py", "content": "READY = True\n"},
                            )
                        ],
                    )
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="trace-global-run",
                approval_callback=lambda step: True,
            )
            trace_dict = execution_trace_to_dict(trace)

            self.assertEqual(trace_dict["global_status_code"], trace.global_status_code)
            self.assertEqual(trace_dict["global_transition"]["status_code"], trace.global_transition.status_code)
            self.assertEqual(trace_dict["global_transition"]["action"], trace.global_transition.action)
            self.assertEqual(trace_dict["global_transition"]["reason"], trace.global_transition.reason)
            self.assertEqual(trace_dict["global_entropy_decision"], trace.global_entropy_decision)
            self.assertEqual(trace_dict["global_entropy"], trace.global_entropy)
            self.assertEqual(trace_dict["global_entropy_reason"], trace.global_entropy_reason)
            self.assertEqual(trace_dict["shell_projection"]["status_label"], "completed")
            self.assertEqual(trace_dict["shell_projection"]["severity"], "ok")
            self.assertEqual(
                trace_dict["shell_projection"]["rule_state"]["status_code"],
                trace.global_status_code,
            )
            self.assertEqual(trace_dict["runner_results"][0]["shell_projection"]["run_id"], "trace-global-run")
            self.assertEqual(trace_dict["runner_results"][0]["shell_projection"]["severity"], "ok")
            self.assertEqual(
                trace_dict["runner_results"][0]["shell_projection"]["rule_state"]["status_code"],
                trace_dict["runner_results"][0]["status_code"],
            )

    def test_execute_plan_blocks_zero_bandwidth_steps_before_running_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="bandwidth block",
                steps=[
                    ExecutionStep(
                        id="blocked",
                        description="fire over metal cannot write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={
                                    "path": "src/blocked.py",
                                    "content": "BLOCKED = True\n",
                                    "status_code": StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P111),
                                },
                            )
                        ],
                    )
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="bandwidth-block-run",
                tool_registry=default_tool_registry(),
                approval_callback=lambda step: True,
            )

            self.assertFalse(trace.success)
            self.assertEqual(trace.step_results[0].reason, "safety_policy_halt")
            self.assertEqual(
                trace.step_results[0].status_code,
                StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P111),
            )
            self.assertFalse((workspace / "src" / "blocked.py").exists())

    def test_earth_damming_water_refuses_a_write_and_generation_still_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="dam then nourish",
                steps=[
                    ExecutionStep(
                        id="dam",
                        description="earth dams a write",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={
                                    "path": "src/dam.py",
                                    "content": "DAM = True\n",
                                    "status_code": StatePolicy.compute_status(StatePolicy.P000, StatePolicy.P010),
                                },
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="nourish",
                        description="earth generates a write",
                        depends_on=["dam"],
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={
                                    "path": "src/nourish.py",
                                    "content": "NOURISH = True\n",
                                    "status_code": StatePolicy.compute_status(StatePolicy.P000, StatePolicy.P011),
                                },
                            )
                        ],
                    ),
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="dam-write-run",
                tool_registry=default_tool_registry(),
                approval_callback=lambda step: True,
            )

            self.assertFalse(trace.success)
            self.assertEqual(trace.step_results[0].reason, "resource_throttle")
            self.assertFalse((workspace / "src" / "dam.py").exists())
            self.assertFalse((workspace / "src" / "nourish.py").exists())

    def test_execute_plan_requires_approval_for_guarded_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="approval",
                steps=[
                    ExecutionStep(
                        id="write",
                        description="create file",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/mesh.py", "content": "VALUE = 1\n"},
                            )
                        ],
                    )
                ],
            )

            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="execution-approval-run",
                tool_registry=default_tool_registry(),
                approval_callback=lambda step: False,
            )

            self.assertFalse(trace.success)
            self.assertEqual(trace.step_results[0].status, "skipped")
            self.assertEqual(trace.step_results[0].reason, "approval_rejected")
            self.assertFalse((workspace / "src" / "mesh.py").exists())

    def test_execute_plan_defaults_to_explicit_approval_for_write_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="default approval",
                steps=[
                    ExecutionStep(
                        id="write",
                        description="create file",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/mesh.py", "content": "VALUE = 1\n"},
                            )
                        ],
                    )
                ],
            )
            trace = execute_plan(plan, workspace=workspace, tool_registry=default_tool_registry())
            self.assertFalse(trace.success)
            self.assertEqual(trace.step_results[0].status, "failed")
            self.assertEqual(trace.step_results[0].reason, "approval_required")
            self.assertFalse((workspace / "src" / "mesh.py").exists())

    def test_execute_plan_writes_after_approval_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="approved write",
                steps=[
                    ExecutionStep(
                        id="write",
                        description="create file",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/mesh.py", "content": "VALUE = 1\n"},
                            )
                        ],
                    )
                ],
            )
            trace = execute_plan(
                plan,
                workspace=workspace,
                tool_registry=default_tool_registry(),
                approval_callback=lambda step: True,
            )
            self.assertTrue(trace.success)
            self.assertEqual((workspace / "src" / "mesh.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_cli_run_execution_plan_without_approve_halts_before_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "task": "cli execution",
                        "steps": [
                            {
                                "id": "write",
                                "description": "create file",
                                "tool_calls": [
                                    {
                                        "tool_name": "write_text",
                                        "params": {"path": "src/mesh.py", "content": "VALUE = 1\n"},
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with patch("builtins.print") as print_mock:
                exit_code = main(
                    [
                        "run-execution-plan",
                        "--workspace",
                        str(workspace),
                        "--plan",
                        str(plan_path),
                        "--run-id",
                        "cli-execution-plan",
                    ]
                )

            self.assertNotEqual(exit_code, 0)
            self.assertFalse((workspace / "src" / "mesh.py").exists())
            payload = json.loads(print_mock.call_args.args[0])
            self.assertFalse(payload["success"])
            self.assertEqual(payload["step_results"][0]["status"], "failed")
            self.assertEqual(payload["step_results"][0]["reason"], "approval_required")

    def test_cli_run_execution_plan_with_approve_loads_json_and_executes_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            plan_path = Path(tmp) / "plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "task": "cli execution",
                        "steps": [
                            {
                                "id": "write",
                                "description": "create file",
                                "tool_calls": [
                                    {
                                        "tool_name": "write_text",
                                        "params": {"path": "src/mesh.py", "content": "VALUE = 1\n"},
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with patch("builtins.print") as print_mock:
                exit_code = main(
                    [
                        "run-execution-plan",
                        "--workspace",
                        str(workspace),
                        "--plan",
                        str(plan_path),
                        "--run-id",
                        "cli-execution-plan",
                        "--approve",
                    ]
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual((workspace / "src" / "mesh.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            payload = json.loads(print_mock.call_args.args[0])
            self.assertTrue(payload["success"])
            self.assertEqual(payload["shell_projection"]["status_label"], "completed")
            self.assertEqual(payload["shell_projection"]["severity"], "ok")
            self.assertEqual(payload["step_results"][0]["status"], "completed")
            self.assertEqual(payload["runner_results"][0]["shell_projection"]["run_id"], "cli-execution-plan")
            self.assertEqual(payload["runner_results"][0]["shell_projection"]["severity"], "ok")

    def test_mcp_list_tools_halts_when_no_approval_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            config_dir = workspace / ".onecode"
            config_dir.mkdir(parents=True, exist_ok=True)
            config_path = config_dir / "mcp_servers.json"
            config_path.write_text(json.dumps({
                "mcpServers": {
                    "fixture": {
                        "command": ["python", "server.py"]
                    }
                }
            }), encoding="utf-8")
            
            plan = ExecutionPlan(
                task="test mcp",
                steps=[
                    ExecutionStep(
                        id="list",
                        description="list tools",
                        tool_calls=[ToolCallSpec(tool_name="mcp.fixture.list_tools", params={})],
                    )
                ]
            )
            
            with patch("subprocess.Popen") as mock_popen:
                trace = execute_plan(
                    plan=plan,
                    workspace=workspace,
                    run_id="test",
                    require_explicit_approval=False,
                )
                
            self.assertEqual(mock_popen.call_count, 0)
            self.assertEqual(len(trace.step_results), 1)
            self.assertEqual(trace.step_results[0].status, "failed")
            self.assertEqual(trace.step_results[0].reason, "approval_required")

    def test_missing_command_uses_action_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="missing binary",
                steps=[
                    ExecutionStep(
                        id="run",
                        description="run a missing program",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="run_command",
                                params={"argv": ["python-not-installed-for-onecode"]},
                            )
                        ],
                    )
                ],
            )
            trace = execute_plan(
                plan,
                workspace=workspace,
                approval_callback=lambda step: True,
            )
            self.assertFalse(trace.success)
            self.assertEqual(trace.step_results[0].reason, "action_exception")
            self.assertEqual(
                StatePolicy.classify_outcome("halted", trace.step_results[0].reason),
                StatePolicy.compute_status(StatePolicy.P100, StatePolicy.P000),
            )

    def test_parallel_layer_failure_retains_executed_sibling_and_halts_next_layer(self):
        from onecode.kernel.run_inspection import inspect_run

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="parallel partial completion with downstream barrier",
                steps=[
                    ExecutionStep(
                        id="fail",
                        description="missing read",
                        tool_calls=[ToolCallSpec(tool_name="read_text", params={"path": "missing.txt"})],
                    ),
                    ExecutionStep(
                        id="write",
                        description="write local file",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/executed.py", "content": "EXECUTED = True\n"},
                            )
                        ],
                    ),
                    ExecutionStep(
                        id="after",
                        description="must not run after safety break",
                        depends_on=["write"],
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/after.py", "content": "AFTER = True\n"},
                            )
                        ],
                    ),
                ],
            )
            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="parallel-f07",
                require_explicit_approval=False,
                guardrails=GuardrailConfig(max_consecutive_failures=1),
            )
            ledger = json.loads((workspace / ".onecode/runs/parallel-f07/ledger.json").read_text(encoding="utf-8"))
            inspect_code, inspected = inspect_run(workspace, "parallel-f07")

            self.assertFalse(trace.success)
            self.assertEqual([step.step_id for step in trace.step_results], ["fail", "write", "after"])
            self.assertEqual(trace.step_results[2].status, "skipped")
            self.assertEqual(trace.step_results[2].tool_results, [])
            self.assertTrue((workspace / "src/executed.py").exists())
            self.assertFalse((workspace / "src/after.py").exists())
            self.assertEqual(ledger["completed_count"], 1)
            self.assertEqual(ledger["failed_count"], 1)
            self.assertEqual(len(ledger["assets"]), 1)
            self.assertEqual(inspect_code, 0)
            self.assertEqual(inspected["status"], "halted")
            self.assertEqual(inspected["completed_count"], 1)
            self.assertEqual(inspected["checkpoint_count"], 2)

    def test_f07_multi_tool_step_aligns_checkpoint_count_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ExecutionPlan(
                task="multi-write step",
                steps=[
                    ExecutionStep(
                        id="multi-write",
                        description="two writes in one step",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/one.py", "content": "ONE = 1\n"},
                            ),
                            ToolCallSpec(
                                tool_name="write_text",
                                params={"path": "src/two.py", "content": "TWO = 2\n"},
                            ),
                        ],
                    ),
                ],
            )
            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="multi-write-run",
                require_explicit_approval=False,
            )
            self.assertTrue(trace.success)
            inspect_code, inspected = inspect_run(workspace, "multi-write-run")
            self.assertEqual(inspect_code, 0)
            self.assertEqual(inspected["status"], "completed")
            self.assertEqual(inspected["completed_count"], 1)
            self.assertEqual(inspected["requested_count"], 1)
            self.assertEqual(inspected["checkpoint_count"], 2)

    def test_f07_pure_read_plan_creates_manifest_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "sample.txt").write_text("hello\n", encoding="utf-8")
            plan = ExecutionPlan(
                task="read only",
                steps=[
                    ExecutionStep(
                        id="read",
                        description="read text",
                        tool_calls=[
                            ToolCallSpec(
                                tool_name="read_text",
                                params={"path": "sample.txt"},
                            ),
                        ],
                    ),
                ],
            )
            trace = execute_plan(
                plan,
                workspace=workspace,
                run_id="pure-read-run",
                require_explicit_approval=False,
            )
            self.assertTrue(trace.success)
            inspect_code, inspected = inspect_run(workspace, "pure-read-run")
            self.assertEqual(inspect_code, 0)
            self.assertEqual(inspected["status"], "completed")
            self.assertEqual(inspected["completed_count"], 1)
            self.assertEqual(inspected["checkpoint_count"], 1)

    def test_f07_repeated_run_id_preserves_aligned_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan1 = ExecutionPlan(
                task="write first",
                steps=[
                    ExecutionStep(
                        id="s1",
                        description="write a",
                        tool_calls=[ToolCallSpec(tool_name="write_text", params={"path": "a.txt", "content": "a\n"})],
                    ),
                ],
            )
            execute_plan(plan1, workspace=workspace, run_id="reuse-run", require_explicit_approval=False)
            plan2 = ExecutionPlan(
                task="write second",
                steps=[
                    ExecutionStep(
                        id="s2",
                        description="write b",
                        tool_calls=[ToolCallSpec(tool_name="write_text", params={"path": "b.txt", "content": "b\n"})],
                    ),
                ],
            )
            execute_plan(plan2, workspace=workspace, run_id="reuse-run", require_explicit_approval=False)
            inspect_code, inspected = inspect_run(workspace, "reuse-run")
            self.assertEqual(inspect_code, 0)
            self.assertEqual(inspected["status"], "completed")
            self.assertEqual(inspected["completed_count"], 1)
            self.assertEqual(inspected["requested_count"], 1)
            self.assertEqual(inspected["checkpoint_count"], 2)


if __name__ == "__main__":
    unittest.main()

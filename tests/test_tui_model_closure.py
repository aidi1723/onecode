import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import textual
except ImportError:
    textual = None

if textual is None:
    raise unittest.SkipTest("textual is not installed")

from onecode.kernel.execution_engine import execute_plan as execute_plan_impl
from onecode.tui.app import (
    OneCodeApp,
    format_execution_trace,
    format_spatial_hud_summary,
    format_tool_turn,
)

_EXEC_PLAN_JSON = (
    '{"task":"tui exec","steps":[{"id":"write","description":"create file",'
    '"tool_calls":[{"tool_name":"write_text","params":{"path":"src/mesh.py","content":"VALUE = 1\\n"}}]}]}'
)


class TuiModelClosureTests(unittest.TestCase):
    def test_plan_writes_exact_json_path_with_equals(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ONECODE_HOME": tmp}, clear=True):
            root = Path(tmp)
            plan = root / "plan.json"
            plan.write_text('{"assets":[{"path":"config=dev.json","content":"{}"}]}', encoding="utf-8")
            result = OneCodeApp(workspace=root)._plan_worker(plan)
            self.assertEqual(result["status"], "completed")
            self.assertEqual((root / "config=dev.json").read_text(encoding="utf-8"), "{}")
            self.assertFalse((root / "config").exists())

    def test_natural_language_task_routes_through_model_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict("os.environ", {"ONECODE_HOME": str(Path(tmp) / "home")}, clear=True):
                app = OneCodeApp(workspace=Path(tmp), model="test-model")

            with patch(
                "onecode.tui.app.run_model_task",
                return_value={
                    "status": "completed",
                    "run_id": "model-task",
                    "reason": None,
                    "transition_action": "continue",
                    "transition_reason": None,
                    "completed_count": 1,
                    "skipped_count": 0,
                    "failed_count": 0,
                },
            ) as run_model_task_mock:
                app._task_worker("create src/hello.py with a greeting function")

            run_model_task_mock.assert_called_once()
            _, kwargs = run_model_task_mock.call_args
            self.assertEqual(kwargs["workspace"], Path(tmp).resolve())
            self.assertEqual(kwargs["model"], "test-model")
            self.assertEqual(kwargs["provider_kind"], "openai-compatible")
            self.assertTrue(kwargs["require_explicit_approval"])

    def test_blocking_tui_workers_run_in_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "plan.json").write_text(
                '{"task":"tui exec","steps":[{"id":"write","description":"write","tool_calls":[]}]}',
                encoding="utf-8",
            )
            app = OneCodeApp(workspace=workspace, model="test-model")
            app.api_key = "test-key"

            with (
                patch.object(app, "run_worker") as run_worker_mock,
                patch.object(app, "_system"),
                patch.object(app, "_error"),
            ):
                app._run_chat("hello")
                app._run_kernel_task("create src/hello.py")
                app._run_plan_decision("plan-1", approved=False)
                app._run_write("src/hello.py=print('hi')\n")
                app._run_plan("plan.json")
                app._run_execution_plan("plan.json")
                app._run_doctor()
                app._run_inspect("run-1")
                app._run_list_runs()

            self.assertEqual(
                [kwargs.get("thread") for _, kwargs in run_worker_mock.call_args_list],
                [True] * 9,
            )
            self.assertEqual(
                [kwargs.get("exit_on_error") for _, kwargs in run_worker_mock.call_args_list],
                [False] * 9,
            )
            self.assertEqual(
                [kwargs.get("name") for _, kwargs in run_worker_mock.call_args_list],
                ["chat", "task", "task", "task", "task", "execution-plan", "doctor", "inspect", "list-runs"],
            )

    def test_execution_trace_feedback_lists_steps_tools_and_runner_ledger(self):
        trace = {
            "success": False,
            "reason": "patch_compile_error",
            "step_results": [
                {
                    "step_id": "asset-1",
                    "status": "completed",
                    "reason": None,
                    "tool_results": [{"tool_name": "write_text", "success": True, "reason": None}],
                },
                {
                    "step_id": "patch-1",
                    "status": "failed",
                    "reason": "patch_compile_error",
                    "tool_results": [{"tool_name": "patch_text", "success": False, "reason": "patch_compile_error"}],
                },
                {
                    "step_id": "after",
                    "status": "skipped",
                    "reason": "dependencies_not_met",
                    "tool_results": [],
                },
            ],
            "runner_results": [
                {
                    "run_id": "exec-run",
                    "status": "halted",
                    "completed_count": 0,
                    "skipped_count": 0,
                    "failed_count": 1,
                    "transition_action": "halt",
                    "transition_reason": "safety_boundary",
                }
            ],
        }

        feedback = format_execution_trace(trace)
        self.assertIn("Execution: [red]failed[/red]", feedback)
        self.assertIn("step asset-1: completed", feedback)
        self.assertIn("tool write_text: ok", feedback)
        self.assertIn("step patch-1: failed | patch_compile_error", feedback)
        self.assertIn("tool patch_text: failed | patch_compile_error", feedback)
        self.assertIn("step after: skipped | dependencies_not_met", feedback)
        self.assertIn("ledger: exec-run halted", feedback)
        self.assertIn("completed:0 skipped:0 failed:1", feedback)
        self.assertIn("action: halt | reason: safety_boundary", feedback)

    def test_task_fallback_preserves_failure_and_transition_details(self):
        result = {
            "status": "halted",
            "run_id": "fallback-run",
            "reason": "patch_compile_error",
            "completed_count": 2,
            "skipped_count": 0,
            "failed_count": 1,
            "transition_action": "halt",
            "transition_reason": "safety_boundary",
        }
        with (
            patch("onecode.tui.app.read_model_config", return_value={}),
            patch("onecode.tui.app.shell_projection_for", return_value={}),
        ):
            app = OneCodeApp(model="test-model")
            with patch.object(app, "_assistant") as assistant:
                app._handle_task(result)
            feedback = assistant.call_args.args[0]

        self.assertIn("[red]halted[/red] run:fallback-run", feedback)
        self.assertIn("completed:2 skipped:0 failed:1", feedback)
        self.assertIn("patch_compile_error", feedback)
        self.assertIn("halt", feedback)

    def test_task_compact_message_renders_neutral_transition_fields(self):
        result = {
            "status": "halted",
            "run_id": "compact-run",
            "reason": "patch_compile_error",
            "transition_action": "halt",
            "transition_reason": "safety_boundary",
        }
        with patch("onecode.tui.app.read_model_config", return_value={}):
            app = OneCodeApp(model="test-model")
            with patch.object(app, "_assistant") as assistant:
                app._handle_task(result)
            feedback = assistant.call_args.args[0]

        self.assertIn("OneCode run compact-run: halted", feedback)
        self.assertIn("patch_compile_error", feedback)
        self.assertIn("halt", feedback)

    def test_neutral_transitions_render_in_fallback_and_trace(self):
        result = {
            "status": "halted",
            "run_id": "neutral-transition-run",
            "transition_action": "halt",
            "transition_reason": "verification_failed",
        }
        with (
            patch("onecode.tui.app.read_model_config", return_value={}),
            patch("onecode.tui.app.shell_projection_for", return_value={}),
        ):
            app = OneCodeApp(model="test-model")
            with patch.object(app, "_assistant") as assistant:
                app._handle_task(result)
            fallback_feedback = assistant.call_args.args[0]
            trace_feedback = format_execution_trace({"success": False, "runner_results": [result]})

        for feedback in (fallback_feedback, trace_feedback):
            self.assertIn("neutral-transition-run", feedback)
            self.assertIn("action: halt | reason: verification_failed", feedback)

    def test_execution_plan_worker_loads_plan_and_returns_trace_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan_path = workspace / "plan.json"
            plan_path.write_text(
                '{"task":"tui exec","steps":[{"id":"write","description":"write",'
                '"tool_calls":[{"tool_name":"write_text","params":{"path":"src/a.py","content":"A = 1\\n"}}]}]}',
                encoding="utf-8",
            )
            app = OneCodeApp(workspace=workspace, model="test-model")

            with patch('onecode.kernel.execution_engine.should_require_approval', return_value=False):
                trace = app._execution_plan_worker(plan_path)

            self.assertTrue(trace["success"])
            self.assertEqual(trace["step_results"][0]["status"], "completed")
            self.assertEqual((workspace / "src" / "a.py").read_text(encoding="utf-8"), "A = 1\n")

    def test_task_handler_formats_model_execution_trace_when_present(self):
        app = OneCodeApp(model="test-model")
        result = {
            "status": "completed",
            "intent_type": "execution_plan",
            "execution_trace": {
                "success": True,
                "reason": None,
                "step_results": [
                    {
                        "step_id": "write",
                        "status": "completed",
                        "reason": None,
                        "tool_results": [{"tool_name": "write_text", "success": True, "reason": None}],
                    }
                ],
                "runner_results": [{"run_id": "r1", "status": "completed"}],
            },
        }

        with patch.object(app, "_assistant") as assistant:
            app._handle_task(result)

        assistant.assert_called_once()
        self.assertIn("Execution: [green]completed[/green]", assistant.call_args.args[0])
        self.assertIn("step write: completed", assistant.call_args.args[0])

    def test_task_handler_shows_repair_summary_for_repaired_result(self):
        app = OneCodeApp(model="test-model")
        result = {
            "status": "completed",
            "run_id": "repair-run",
            "reason": None,
            "completed_count": 1,
            "skipped_count": 0,
            "failed_count": 0,
            "repaired": True,
            "repair_attempt_count": 1,
            "initial_status": "halted",
            "initial_reason": "patch_compile_error",
        }

        with patch.object(app, "_assistant") as assistant:
            app._handle_task(result)

        self.assertIn("repair: attempts=1 initial=halted | patch_compile_error", assistant.call_args.args[0])

    def test_pending_approval_renders_diff_before_execution(self):
        app = OneCodeApp(model="test-model")
        result = {
            "status": "halted",
            "reason": "approval_required",
            "plan_id": "a" * 32,
            "plan_summary": {
                "actions": [
                    {"tool": "write_text", "path": "a.txt", "diff": "--- a/a.txt\n+++ b/a.txt\n+hello\n"}
                ]
            },
            "shell_projection": {"compact_message": "halted"},
        }

        with patch.object(app, "_assistant") as assistant:
            app._handle_task(result)

        text = assistant.call_args.args[0]
        self.assertIn("a" * 32, text)
        self.assertIn("+hello", text)
        self.assertNotIn("completed", text)

    def test_tui_handlers_prefer_shell_projection_compact_message(self):
        app = OneCodeApp(model="test-model")
        projected = {
            "status": "completed",
            "run_id": "raw-run",
            "shell_projection": {
                "compact_message": "OneCode run shell-run: completed; severity=ok; next=idle; evidence=wal",
                "status_label": "completed",
                "severity": "ok",
            },
        }

        with patch.object(app, "_assistant") as assistant:
            app._handle_task(projected)
            app._handle_inspect(projected)
            app._handle_list_runs({"runs": [projected]})

        messages = [call.args[0] for call in assistant.call_args_list]
        self.assertTrue(all("shell-run" in message for message in messages))
        self.assertTrue(all("raw-run" not in message for message in messages))

    def _schedule_exec_plan(self, app: OneCodeApp, argument: str):
        captured: dict = {}

        def capture(fn, **kwargs):
            captured["worker"] = fn
            captured["kwargs"] = kwargs

        with (
            patch.object(app, "run_worker", side_effect=capture),
            patch.object(app, "_system"),
            patch.object(app, "_error") as error,
        ):
            app._handle(f"/exec-plan {argument}")
        return captured, error

    def test_exec_plan_without_approve_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "plan.json").write_text(_EXEC_PLAN_JSON, encoding="utf-8")
            app = OneCodeApp(workspace=workspace, model="test-model")

            captured, error = self._schedule_exec_plan(app, "plan.json")

            self.assertFalse(error.called)
            with patch("onecode.kernel.execution_engine.execute_plan", wraps=execute_plan_impl) as execute_plan_mock:
                trace = captured["worker"]()

            self.assertFalse((workspace / "src" / "mesh.py").exists())
            self.assertFalse(trace["success"])
            self.assertEqual(trace["step_results"][0]["reason"], "approval_required")
            self.assertIsNone(execute_plan_mock.call_args.kwargs["approval_callback"])
            with patch.object(app, "_assistant") as assistant:
                app._handle_execution_trace(trace)
            self.assertIn("approval_required", assistant.call_args.args[0])

    def test_exec_plan_with_approve_writes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "plan.json").write_text(_EXEC_PLAN_JSON, encoding="utf-8")
            app = OneCodeApp(workspace=workspace, model="test-model")

            captured, error = self._schedule_exec_plan(app, "--approve plan.json")

            self.assertFalse(error.called)
            with patch("onecode.kernel.execution_engine.execute_plan", wraps=execute_plan_impl) as execute_plan_mock:
                trace = captured["worker"]()

            target = workspace / "src" / "mesh.py"
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertTrue(trace["success"])
            approval_callback = execute_plan_mock.call_args.kwargs["approval_callback"]
            self.assertTrue(approval_callback(object()))

    def test_format_tool_turn_neutral_terminal_loop(self):
        legacy = format_tool_turn({"tool_names": ["read_file"], "status": "completed", "reason": "ok"})
        self.assertEqual(legacy, "tool read_file: completed | ok")

        second_gen = format_tool_turn(
            {
                "turn": 2,
                "action": {"type": "edit_file", "path": "src/onecode/kernel/terminal_loop.py"},
                "observation": {"ok": True},
                "spatial_vector": {"hamiltonian": 1.42},
            }
        )
        self.assertEqual(second_gen, "turn 2 edit_file(src/onecode/kernel/terminal_loop.py): ok")

        real_schema_turn = format_tool_turn(
            {
                "turn": 3,
                "action": {"action_type": "command", "command": ["python3", "-m", "unittest", "test_calc.py"]},
                "observation": {"status": "ok", "exit_code": 0, "reason": None},
                "spatial_vector": {"hamiltonian": 0.35},
            }
        )
        self.assertEqual(real_schema_turn, "turn 3 command(python3 -m unittest test_calc.py): ok")

    def test_status_doctor_list_runs_and_inspect_handlers(self):
        app = OneCodeApp(model="test-model")
        with patch.object(app, "_assistant") as assistant:
            app._show_status()
            self.assertIn("Model: test-model", assistant.call_args.args[0])

            app._handle_doctor({"status": "ok", "checks": [{"name": "repo", "passed": True}]})
            self.assertIn("Doctor:", assistant.call_args.args[0])
            self.assertIn("repo", assistant.call_args.args[0])

            app._handle_list_runs({"runs": []})
            self.assertEqual(assistant.call_args.args[0], "No runs found.")

            app._handle_list_runs({"runs": [{"status": "completed", "run_id": "r1"}]})
            self.assertIn("1 runs:", assistant.call_args.args[0])
            self.assertIn("r1", assistant.call_args.args[0])

            assets = [{"status": "completed", "path": f"f{i}.py"} for i in range(8)]
            app._handle_inspect({"run_id": "r2", "status": "halted", "reason": "scope_violation", "assets": assets})
            inspect_msg = assistant.call_args.args[0]
            self.assertIn("scope_violation", inspect_msg)
            self.assertIn("+2 more", inspect_msg)

    def test_default_tui_hides_extended_governance_fields(self):
        turn = {
            "turn": 2,
            "action": {"type": "edit_file", "path": "src/app.py"},
            "observation": {"ok": True},
            "spatial_vector": {
                "hamiltonian": 1.42,
                "kinetic_energy": 0.25,
                "task_energy": 0.5,
                "dual_codes": [48, 32],
                "clifford_entangled": True,
                "clifford_trivector_norm": 0.123,
            },
        }
        result = {
            "status": "completed",
            "terminal_steps": [turn],
            "alignment_summary": {"state": "SYNC", "score": 0.91},
        }
        with patch.dict("os.environ", {}, clear=True):
            line = format_tool_turn(turn)
            hud = format_spatial_hud_summary(result)

        self.assertEqual(line, "turn 2 edit_file(src/app.py): ok")
        self.assertEqual(hud, "HUD steps=1")
        for forbidden in ("Spin(6)", "dual=", "alignment", "clifford"):
            self.assertNotIn(forbidden, line)
            self.assertNotIn(forbidden, hud)


if __name__ == "__main__":
    unittest.main()

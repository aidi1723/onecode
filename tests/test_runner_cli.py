import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.cli import main
from onecode.contracts import load_shell_projection_v4_schema
from onecode.kernel.rule_schema import RULE_SCHEMA_V2
from tests.state_policy_adapter import StatePolicy
from onecode.kernel.runner import run_deadline_breach, run_task, trace_budget_breach, validate_resource_budget


class RunnerTests(unittest.TestCase):
    def test_run_task_writes_manifest_and_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task("smoke", workspace=Path(tmp), run_id="runner-test")

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["state"], "000000")
            self.assertEqual(result["rule_schema"], RULE_SCHEMA_V2)
            self.assertFalse(result["partial"])
            manifest_path = Path(result["manifest_path"])
            ledger_path = Path(result["ledger_path"])
            self.assertTrue(manifest_path.exists())
            self.assertTrue(ledger_path.exists())

            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["checkpoints"][0]["status"], "completed")
            self.assertIn("duration_ms", result["assets"][0])
            self.assertEqual(result["assets"][0]["rule_schema"], RULE_SCHEMA_V2)
            self.assertEqual(result["assets"][0]["duration_ms"], manifest["checkpoints"][0]["duration_ms"])

    def test_run_task_writes_trace_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "trace smoke",
                workspace=Path(tmp),
                run_id="trace-runner-test",
                write_path="src/generated.py",
                write_content="value = 1\n",
            )

            trace_path = Path(result["trace_path"])
            events = [
                json.loads(line)
                for line in trace_path.read_text(encoding="utf-8").splitlines()
            ]

            self.assertTrue(trace_path.exists())
            self.assertEqual(result["trace_id"], "trace-runner-test")
            self.assertEqual(events[0]["event_type"], "run_started")
            self.assertIn("tool_call_started", [event["event_type"] for event in events])
            self.assertIn("tool_call_completed", [event["event_type"] for event in events])
            self.assertIn("checkpoint_written", [event["event_type"] for event in events])
            self.assertEqual(events[-1]["event_type"], "run_completed")
            self.assertTrue(all(event["run_id"] == "trace-runner-test" for event in events))

    def test_run_task_aggregates_progress_tick_trace_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "trace progress demo",
                workspace=Path(tmp),
                run_id="trace-progress-run",
                write_texts=["src/a.py=a = 1\n", "src/b.py=b = 2\n"],
                completed_evidence_mode="full",
            )

            events = [
                json.loads(line)
                for line in Path(result["trace_path"]).read_text(encoding="utf-8").splitlines()
                if line
            ]
            progress_events = [event for event in events if event["event_type"] == "progress_tick_aggregate"]

            self.assertEqual(len(progress_events), 1)
            self.assertEqual(progress_events[0]["capture_mode"], "aggregate")
            self.assertEqual(progress_events[0]["payload"]["count"], 2)
            self.assertEqual(events[-1]["event_type"], "run_completed")

    def test_run_task_records_evidence_metrics_in_result_and_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "trace metrics demo",
                workspace=Path(tmp),
                run_id="trace-metrics-run",
                write_texts=["src/a.py=a = 1\n", "src/b.py=b = 2\n"],
                completed_evidence_mode="full",
            )

            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))

            self.assertEqual(result["evidence_metrics"]["trace"]["aggregate_event_count"], 1)
            self.assertGreater(result["evidence_metrics"]["trace"]["total_bytes"], 0)
            self.assertEqual(
                ledger["evidence_metrics"]["trace"]["events_by_capture_mode"]["aggregate"],
                1,
            )

    def test_run_task_halts_when_final_critical_trace_write_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            from onecode.kernel import trace as trace_module

            original_write_trace_event = trace_module.write_trace_event

            def fail_run_completed(path, event):
                if event.event_type == "run_completed":
                    raise OSError("trace disk full")
                return original_write_trace_event(path, event)

            with patch("onecode.kernel.trace.write_trace_event", side_effect=fail_run_completed):
                with patch("onecode.kernel.runner.write_trace_event", side_effect=fail_run_completed):
                    result = run_task(
                        "trace final write failure",
                        workspace=Path(tmp),
                        run_id="trace-final-write-failure",
                        write_path="src/generated.py",
                        write_content="value = 1\n",
                    )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "run_exception")
            self.assertEqual(result["payload"]["error_type"], "OSError")
            self.assertIn("trace disk full", result["payload"]["error_message_tail"])

    def test_run_task_can_force_timeout_for_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "timeout",
                workspace=Path(tmp),
                http_timeout_seconds=0.01,
                run_id="timeout-test",
                simulated_action_seconds=0.05,
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["state"], "000000")
            self.assertTrue(result["partial"])
            self.assertEqual(result["reason"], "http_timeout")
            self.assertTrue(Path(result["manifest_path"]).exists())
            self.assertTrue(Path(result["ledger_path"]).exists())
            manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))
            self.assertIsInstance(ledger, dict)
            self.assertGreaterEqual(manifest["checkpoints"][0]["duration_ms"], 10)
            self.assertEqual(result["assets"][0]["duration_ms"], manifest["checkpoints"][0]["duration_ms"])

    def test_run_task_records_action_exception_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("onecode.kernel.runner.PathGuard.write_text", side_effect=OSError("disk write failed")):
                result = run_task(
                    "write fails",
                    workspace=Path(tmp),
                    run_id="action-exception-test",
                    write_path="src/generated.py",
                    write_content="value = 1\n",
                )

            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))
            manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "action_exception")
            self.assertEqual(result["payload"]["error_type"], "OSError")
            self.assertEqual(result["payload"]["error_message_tail"], "disk write failed")
            self.assertEqual(result["status_code"], StatePolicy.compute_status(StatePolicy.P100, StatePolicy.P000))
            self.assertEqual(result["transition_action"], "checkpoint")
            self.assertEqual(result["transition_reason"], "executor_fault_checkpoint")
            self.assertEqual(ledger["reason"], "action_exception")
            self.assertEqual(manifest["checkpoints"][0]["reason"], "action_exception")

    def test_run_task_records_run_exception_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("onecode.kernel.runner.write_checkpoint", side_effect=OSError("manifest write failed")):
                result = run_task(
                    "checkpoint fails",
                    workspace=Path(tmp),
                    run_id="run-exception-test",
                    write_path="src/generated.py",
                    write_content="value = 1\n",
                )

            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))
            trace_events = [
                json.loads(line)
                for line in Path(result["trace_path"]).read_text(encoding="utf-8").splitlines()
            ]

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "run_exception")
            self.assertEqual(result["payload"]["error_type"], "OSError")
            self.assertEqual(result["payload"]["error_message_tail"], "manifest write failed")
            self.assertEqual(result["status_code"], StatePolicy.compute_status(StatePolicy.P100, StatePolicy.P000))
            self.assertEqual(ledger["reason"], "run_exception")
            self.assertEqual(trace_events[-1]["event_type"], "run_completed")
            self.assertEqual(trace_events[-1]["status"], "halted")
            self.assertEqual(trace_events[-1]["payload"]["reason"], "run_exception")

    def test_run_task_rejects_oversized_write_content_as_resource_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "too large",
                workspace=Path(tmp),
                run_id="resource-budget-test",
                write_path="src/generated.py",
                write_content="x" * 33,
                max_write_bytes=32,
            )

            manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
            trace_events = [
                json.loads(line)
                for line in Path(result["trace_path"]).read_text(encoding="utf-8").splitlines()
            ]

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "resource_budget_exceeded")
            self.assertEqual(result["payload"]["budget"], "max_write_bytes")
            self.assertEqual(manifest["status"], "halted")
            self.assertEqual(manifest["checkpoints"][0]["reason"], "resource_budget_exceeded")
            self.assertEqual(manifest["checkpoints"][0]["intent_type"], "resource_budget")
            self.assertEqual(trace_events[-1]["event_type"], "run_completed")
            self.assertEqual(trace_events[-1]["status"], "halted")
            self.assertFalse((Path(tmp) / "src" / "generated.py").exists())

    def test_run_task_rejects_non_positive_resource_budget_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "max_actions must be positive"):
                run_task(
                    "invalid budget",
                    workspace=Path(tmp),
                    run_id="invalid-budget-test",
                    max_actions=0,
                )

    def test_resource_budget_helpers_reject_boolean_numeric_limits(self):
        with self.assertRaisesRegex(ValueError, "max_task_chars must be positive"):
            validate_resource_budget(
                "abc",
                [],
                max_task_chars=True,
                max_write_bytes=1024,
                max_actions=1,
            )
        with self.assertRaisesRegex(ValueError, "max_write_bytes must be positive"):
            validate_resource_budget(
                "abc",
                [],
                max_task_chars=1024,
                max_write_bytes=True,
                max_actions=1,
            )
        with self.assertRaisesRegex(ValueError, "max_actions must be positive"):
            validate_resource_budget(
                "abc",
                [],
                max_task_chars=1024,
                max_write_bytes=1024,
                max_actions=True,
            )
        with self.assertRaisesRegex(ValueError, "max_trace_bytes must be positive"):
            validate_resource_budget(
                "abc",
                [],
                max_task_chars=1024,
                max_write_bytes=1024,
                max_actions=1,
                max_trace_bytes=True,
            )
        with tempfile.TemporaryDirectory() as tmp:
            trace_path = Path(tmp) / "trace.jsonl"
            trace_path.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "max_trace_bytes must be positive"):
                trace_budget_breach(trace_path, True)
        with self.assertRaisesRegex(ValueError, "max_run_seconds must be positive"):
            run_deadline_breach(0.0, True)

    def test_run_task_halts_when_trace_budget_is_exceeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "trace budget",
                workspace=Path(tmp),
                run_id="trace-budget-test",
                write_path="src/generated.py",
                write_content="value = 1\n",
                max_trace_bytes=1,
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "resource_budget_exceeded")
            self.assertEqual(result["payload"]["budget"], "max_trace_bytes")
            self.assertTrue(Path(result["ledger_path"]).exists())
            self.assertTrue(Path(result["trace_path"]).exists())

    def test_run_task_halts_when_run_deadline_is_exceeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "deadline budget",
                workspace=Path(tmp),
                run_id="deadline-budget-test",
                write_path="src/generated.py",
                write_content="value = 1\n",
                simulated_action_seconds=0.02,
                max_run_seconds=0.001,
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "resource_budget_exceeded")
            self.assertEqual(result["payload"]["budget"], "max_run_seconds")
            self.assertTrue(Path(result["ledger_path"]).exists())

    def test_run_task_persists_run_metadata_in_single_ledger_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "metadata",
                workspace=Path(tmp),
                run_id="metadata-test",
                run_metadata={"plan_sha256": "abc123", "plan_asset_count": 2},
            )

            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))

            self.assertEqual(result["plan_sha256"], "abc123")
            self.assertEqual(result["plan_asset_count"], 2)
            self.assertEqual(ledger["plan_sha256"], "abc123")
            self.assertEqual(ledger["plan_asset_count"], 2)

    def test_run_task_metadata_cannot_override_rule_driven_result_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "metadata guarded",
                workspace=Path(tmp),
                run_id="metadata-guarded-test",
                run_metadata={
                    "status": "halted",
                    "reason": "external_override",
                    "status_code": 0,
                    "state_schema_version": 999,
                    "skill_selection": {"selection_reason": "external_override"},
                    "plan_sha256": "abc123",
                },
            )

            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))

            self.assertEqual(result["status"], "completed")
            self.assertIsNone(result["reason"])
            self.assertNotEqual(result["status_code"], 0)
            self.assertEqual(result["state_schema_version"], 2)
            self.assertNotEqual(result["skill_selection"]["selection_reason"], "external_override")
            self.assertEqual(result["plan_sha256"], "abc123")
            self.assertEqual(ledger["status"], "completed")
            self.assertIsNone(ledger["reason"])
            self.assertNotEqual(ledger["status_code"], 0)
            self.assertNotEqual(ledger["skill_selection"]["selection_reason"], "external_override")

    def test_run_task_rejects_invalid_skill_selection_before_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            invalid_selection = {
                "status": "ok",
                "selected_count": 1,
                "selected_skills": [
                    {
                        "name": "unsafe-skill",
                        "mode": "method_only",
                        "risk": "low",
                        "matched_capabilities": ["test"],
                        "content_sha256": "a" * 64,
                        "allowed_tools": ["shell"],
                    }
                ],
                "selection_reason": "capability_match",
                "selection_sha256": "b" * 64,
            }

            with patch("onecode.kernel.runner.select_skill_evidence", return_value=invalid_selection):
                result = run_task(
                    "invalid skill selection",
                    workspace=Path(tmp),
                    run_id="invalid-skill-selection",
                    completed_evidence_mode="full",
                )

            ledger_text = Path(result["ledger_path"]).read_text(encoding="utf-8")
            trace_text = Path(result["trace_path"]).read_text(encoding="utf-8")
            result_text = json.dumps(result, sort_keys=True)

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "run_exception")
            self.assertEqual(result["payload"]["error_type"], "RuntimeError")
            self.assertIn("invalid_skill_selection_evidence", result["payload"]["error_message_tail"])
            self.assertNotIn("skill_selection", result)
            self.assertNotIn("shell", result_text)
            self.assertNotIn("shell", ledger_text)
            self.assertNotIn("shell", trace_text)
            self.assertNotIn("unsafe-skill", result_text)
            self.assertNotIn("unsafe-skill", ledger_text)
            self.assertNotIn("unsafe-skill", trace_text)

    def test_empty_patch_replace_does_not_raise_while_building_intents(self):
        from onecode.kernel.action_intent import ActionType
        from onecode.kernel.runner import build_intents_from_plan_actions

        intents = build_intents_from_plan_actions(
            [{"action_type": "patch_text", "path": "src/a.py", "search_block": "x = 1\n", "replace_block": ""}]
        )

        self.assertEqual(intents[0].action_type, ActionType.INVALID_INTENT)


class CliTests(unittest.TestCase):
    def test_cli_shell_schema_prints_projection_contract(self):
        completed = subprocess.run(
            [sys.executable, "-m", "onecode", "shell-schema"],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": "src"},
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload, load_shell_projection_v4_schema())

    def test_cli_run_prints_json_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "smoke",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-test",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            self.assertEqual(result["run_id"], "cli-test")
            self.assertEqual(result["status"], "completed")
            self.assertFalse(result["partial"])
            self.assertEqual(result["evidence_mode"], "wal")
            self.assertIsNone(result["manifest_path"])
            self.assertIsNone(result["ledger_path"])
            self.assertIsNone(result["trace_path"])
            self.assertEqual(result["wal_path"], str((Path(tmp) / ".onecode" / "global-ledger.jsonl").resolve()))
            self.assertTrue(Path(result["wal_path"]).exists())
            self.assertEqual(result["evidence_metrics"]["global_wal"]["entry_count"], 1)
            self.assertEqual(result["evidence_metrics"]["global_wal"]["entries_by_capture_mode"]["full"], 1)
            self.assertEqual(result["shell_projection"]["run_id"], "cli-test")
            self.assertEqual(result["shell_projection"]["severity"], "ok")
            self.assertEqual(result["shell_projection"]["evidence_ref"]["mode"], "wal")
            self.assertEqual(
                result["shell_projection"]["rule_state"]["status_code"],
                result["status_code"],
            )

    def test_cli_run_projects_compact_skill_selection_for_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            skill_dir = workspace / ".onecode" / "skills"
            skill_dir.mkdir(parents=True)
            (skill_dir / "method.json").write_text(
                json.dumps(
                    {
                        "name": "private-method-skill",
                        "version": "1",
                        "mode": "method_only",
                        "risk": "low",
                        "capabilities": ["test", "verification"],
                        "description": "private skill body",
                        "allowed_tools": ["pytest"],
                    }
                ),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "please run test verification",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-skill-projection",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            control_state = result["shell_projection"]["control_state"]
            projection_text = json.dumps(result["shell_projection"], sort_keys=True)

            self.assertEqual(control_state["skill_context_status"], "ok")
            self.assertEqual(control_state["skill_selection_reason"], "capability_match")
            self.assertEqual(control_state["selected_skill_count"], 1)
            self.assertRegex(control_state["skill_selection_sha256"], r"^[0-9a-f]{64}$")
            self.assertNotIn("selected_skills", projection_text)
            self.assertNotIn("private-method-skill", projection_text)
            self.assertNotIn("private skill body", projection_text)
            self.assertNotIn("allowed_tools", projection_text)

    def test_cli_run_can_force_full_strict_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "strict evidence",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-strict",
                    "--completed-evidence-mode",
                    "full",
                    "--evidence-durability",
                    "strict",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["evidence_mode"], "full")
            self.assertTrue(Path(result["manifest_path"]).exists())
            self.assertTrue(Path(result["ledger_path"]).exists())

    def test_cli_run_uses_strict_evidence_profile_from_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            env["ONECODE_EVIDENCE_PROFILE"] = "strict"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "env strict",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-env-strict",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["evidence_mode"], "full")
            self.assertTrue(Path(result["manifest_path"]).exists())
            self.assertTrue(Path(result["ledger_path"]).exists())

    def test_cli_run_rejects_invalid_evidence_profile_without_creating_evidence_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            env["ONECODE_EVIDENCE_PROFILE"] = "heavy"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "bad env profile",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-bad-profile",
                ],
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertEqual(completed.returncode, 2)
            self.assertIn("ONECODE_EVIDENCE_PROFILE", completed.stderr)
            self.assertFalse((Path(tmp) / ".onecode").exists())

    def test_cli_run_rejects_invalid_wal_rotate_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            env["ONECODE_WAL_ROTATE_BYTES"] = "bad"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "bad wal rotate",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-bad-wal-rotate",
                ],
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertEqual(completed.returncode, 2)
            self.assertIn("ONECODE_WAL_ROTATE_BYTES", completed.stderr)
            self.assertFalse((Path(tmp) / ".onecode" / "global-ledger.jsonl").exists())

    def test_cli_run_accepts_resource_budget_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "too large",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-resource-budget",
                    "--write-path",
                    "src/generated.py",
                    "--write-content",
                    "xxxxxxxxx",
                    "--max-write-bytes",
                    "8",
                ],
                env=env,
                text=True,
                capture_output=True,
            )

            result = json.loads(completed.stdout)
            self.assertNotEqual(completed.returncode, 0)
            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "resource_budget_exceeded")
            self.assertEqual(result["payload"]["budget"], "max_write_bytes")

    def test_cli_run_accepts_wal_relaxed_evidence_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "wal relaxed cli",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-wal-relaxed",
                    "--completed-evidence-mode",
                    "wal",
                    "--evidence-durability",
                    "relaxed",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            wal_path = Path(tmp) / ".onecode" / "global-ledger.jsonl"

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["evidence_mode"], "wal")
            self.assertIsNone(result["ledger_path"])
            self.assertIsNone(result["manifest_path"])
            self.assertEqual(result["wal_path"], str(wal_path.resolve()))
            self.assertTrue(wal_path.exists())

    def test_cli_run_rejects_non_positive_resource_budget_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "invalid budget",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-invalid-budget",
                    "--max-actions",
                    "0",
                ],
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("argument --max-actions: must be a positive integer", completed.stderr)

    def test_cli_run_accepts_run_level_budget_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "trace budget",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-run-level-budget",
                    "--write-path",
                    "src/generated.py",
                    "--write-content",
                    "value = 1\n",
                    "--completed-evidence-mode",
                    "full",
                    "--evidence-durability",
                    "strict",
                    "--max-trace-bytes",
                    "1",
                    "--max-run-seconds",
                    "10",
                ],
                env=env,
                text=True,
                capture_output=True,
            )

            result = json.loads(completed.stdout)
            self.assertNotEqual(completed.returncode, 0)
            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "resource_budget_exceeded")
            self.assertEqual(result["payload"]["budget"], "max_trace_bytes")


class RunnerSovereigntyTests(unittest.TestCase):
    def test_run_task_write_text_creates_file_and_records_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_cwd = os.getcwd()
            os.chdir(tmp)
            self.addCleanup(os.chdir, original_cwd)
            workspace = Path("relative-workspace")
            result = run_task(
                "write",
                workspace=workspace,
                run_id="write-test",
                write_path="src/generated.py",
                write_content="print('ok')\n",
            )

            target = (workspace / "src" / "generated.py").resolve()
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["decision"], "allowed")
            self.assertTrue(target.exists())
            self.assertEqual(result["sha256"], result["payload"]["sha256"])
            self.assertEqual(result["payload"]["path"], str(target))

    def test_run_task_halts_illegal_write_without_creating_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp).parent / "outside.txt"
            if outside.exists():
                outside.unlink()

            result = run_task(
                "bad write",
                workspace=Path(tmp),
                run_id="bad-write-test",
                write_path="../outside.txt",
                write_content="blocked",
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["decision"], "halted")
            self.assertEqual(result["reason"], "sovereignty_breach")
            self.assertFalse(outside.exists())

    def test_run_task_denies_bash_execution_without_running_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "deny bash",
                workspace=Path(tmp),
                run_id="deny-bash-test",
                intent_type="bash_execution",
                command="echo no",
            )

            self.assertEqual(result["status"], "denied")
            self.assertEqual(result["decision"], "denied")
            self.assertEqual(result["reason"], "permission_denied")

    def test_run_task_unknown_intent_records_invalid_intent_halt(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "unknown intent",
                workspace=Path(tmp),
                run_id="unknown-intent-test",
                intent_type="teleport_asset",
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["decision"], "halted")
            self.assertEqual(result["reason"], "invalid_intent")
            self.assertEqual(result["transition_action"], "halt")
            self.assertEqual(result["transition_reason"], "safety_boundary")

    def test_run_task_incomplete_write_request_records_invalid_intent_halt(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_task(
                "incomplete write",
                workspace=Path(tmp),
                run_id="incomplete-write-test",
                write_path="src/missing_content.py",
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["decision"], "halted")
            self.assertEqual(result["reason"], "invalid_intent")
            self.assertEqual(result["transition_action"], "halt")
            self.assertEqual(result["transition_reason"], "safety_boundary")
            self.assertFalse((Path(tmp) / "src" / "missing_content.py").exists())


class CliSovereigntyTests(unittest.TestCase):
    def test_cli_write_text_creates_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "write",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-write",
                    "--write-path",
                    "src/cli_asset.py",
                    "--write-content",
                    "x = 1\n",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["decision"], "allowed")
            self.assertTrue((Path(tmp) / "src" / "cli_asset.py").exists())

    def test_cli_illegal_write_halts(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "bad write",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-bad-write",
                    "--write-path",
                    "../outside.txt",
                    "--write-content",
                    "blocked",
                ],
                env=env,
                text=True,
                capture_output=True,
            )

            result = json.loads(completed.stdout)
            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "sovereignty_breach")
            self.assertNotEqual(completed.returncode, 0)

    def test_cli_run_exit_code_delegates_to_state_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch(
                    "onecode.cli.run_task",
                    return_value={
                        "status": "halted",
                        "reason": "sovereignty_breach",
                    },
                ),
                patch("onecode.cli.process_exit_code", return_value=0) as process_exit_code,
                patch("builtins.print"),
            ):
                exit_code = main(["run", "delegated", "--workspace", tmp])

        self.assertEqual(exit_code, 0)
        process_exit_code.assert_called_once_with(status="halted", reason="sovereignty_breach")


class CliResumeFlagTests(unittest.TestCase):
    def test_cli_accepts_repeated_write_text_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "multi write",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-multi",
                    "--write-text",
                    "src/a.py=a = 1\n",
                    "--write-text",
                    "tests/test_a.py=def test_a():\n    assert True\n",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["requested_count"], 2)
            self.assertEqual(result["completed_count"], 2)
            self.assertEqual(len(result["assets"]), 2)
            self.assertEqual((Path(tmp) / "src" / "a.py").read_text(encoding="utf-8"), "a = 1\n")
            self.assertEqual(
                (Path(tmp) / "tests" / "test_a.py").read_text(encoding="utf-8"),
                "def test_a():\n    assert True\n",
            )

    def test_cli_rejects_mixed_write_interfaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "bad args",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-conflict",
                    "--write-path",
                    "src/a.py",
                    "--write-content",
                    "a = 1\n",
                    "--write-text",
                    "src/b.py=b = 1\n",
                ],
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("cannot combine --write-text with --write-path or --write-content", completed.stderr)

    def test_cli_rejects_invalid_write_text_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "bad write text",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "cli-bad-write-text",
                    "--write-text",
                    "missing-equals",
                ],
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("--write-text must use PATH=CONTENT with a non-empty path", completed.stderr)
            self.assertNotIn("Traceback", completed.stderr)

    def test_cli_accepts_resume_from_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "initial smoke",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "previous-run",
                    "--write-path",
                    "hello.txt",
                    "--write-content",
                    "hello\n",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "resume smoke",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "resume-cli",
                    "--resume-from",
                    "previous-run",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            self.assertEqual(result["run_id"], "resume-cli")
            self.assertEqual(result["resumed_from"], "previous-run")

    def test_cli_resume_skips_ready_asset_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            first = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "write ready",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "source-run",
                    "--write-path",
                    "src/mesh.py",
                    "--write-content",
                    "mesh = 'ready'\n",
                    "--completed-evidence-mode",
                    "full",
                    "--evidence-durability",
                    "strict",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            first_result = json.loads(first.stdout)
            first_sha = first_result["sha256"]

            second = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "resume ready",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "retry-run",
                    "--resume-from",
                    "source-run",
                    "--write-path",
                    "src/mesh.py",
                    "--write-content",
                    "mesh = 'ready'\n",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(second.stdout)
            target = Path(tmp) / "src" / "mesh.py"
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(result["reason"], "resumed_asset_ready")
            self.assertTrue(result["resumed"])
            self.assertEqual(result["sha256"], first_sha)
            self.assertEqual(target.read_text(encoding="utf-8"), "mesh = 'ready'\n")

    def test_cli_resume_skips_ready_asset_from_default_wal_only_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            first = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "write wal ready",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "source-wal-run",
                    "--write-path",
                    "src/mesh.py",
                    "--write-content",
                    "mesh = 'ready'\n",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            first_result = json.loads(first.stdout)
            second = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "resume wal ready",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "retry-wal-run",
                    "--resume-from",
                    "source-wal-run",
                    "--write-path",
                    "src/mesh.py",
                    "--write-content",
                    "mesh = 'ready'\n",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(second.stdout)
            target = Path(tmp) / "src" / "mesh.py"
            self.assertEqual(first_result["evidence_mode"], "wal")
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(result["reason"], "resumed_asset_ready")
            self.assertTrue(result["resumed"])
            self.assertEqual(target.read_text(encoding="utf-8"), "mesh = 'ready'\n")

    def test_cli_resume_writes_missing_asset_normally(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = "src"
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "write ready",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "source-run",
                    "--write-path",
                    "src/mesh.py",
                    "--write-content",
                    "mesh = 'ready'\n",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "onecode.cli",
                    "run",
                    "resume missing",
                    "--workspace",
                    tmp,
                    "--run-id",
                    "retry-run",
                    "--resume-from",
                    "source-run",
                    "--write-path",
                    "tests/test_mesh.py",
                    "--write-content",
                    "def test_mesh():\n    assert True\n",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )

            result = json.loads(completed.stdout)
            target = Path(tmp) / "tests" / "test_mesh.py"
            self.assertEqual(result["status"], "completed")
            self.assertFalse(result["resumed"])
            self.assertEqual(result["resumed_from"], "source-run")
            self.assertEqual(target.read_text(encoding="utf-8"), "def test_mesh():\n    assert True\n")


class RunnerMultiAssetTests(unittest.TestCase):
    def test_run_task_rejects_invalid_write_text_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "--write-text must use PATH=CONTENT"):
                run_task(
                    "invalid write text",
                    workspace=Path(tmp),
                    run_id="invalid-write-text",
                    write_texts=["missing-equals"],
                )

    def test_run_task_writes_multiple_assets_and_checkpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_task(
                "multi write",
                workspace=workspace,
                run_id="multi-write",
                write_texts=[
                    "src/a.py=a = 1\n",
                    "tests/test_a.py=def test_a():\n    assert True\n",
                ],
            )

            manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["requested_count"], 2)
            self.assertEqual(result["completed_count"], 2)
            self.assertEqual(result["skipped_count"], 0)
            self.assertEqual(result["failed_count"], 0)
            self.assertEqual(len(result["assets"]), 2)
            self.assertEqual([asset["index"] for asset in result["assets"]], [1, 2])
            self.assertEqual(result["assets"][0]["payload"]["path"], "src/a.py")
            self.assertEqual(result["assets"][1]["payload"]["path"], "tests/test_a.py")
            self.assertEqual(result["assets"][0]["balanced_status_code"], 0b011111)
            self.assertEqual(result["assets"][0]["balance_mask"], 0b100000)
            self.assertEqual(result["assets"][0]["balance_action"], "cooldown")
            self.assertEqual(result["assets"][0]["four_symbol_decision"], "overflow")
            self.assertEqual(result["assets"][0]["four_symbol_change_mask"], 0b100000)
            self.assertEqual(result["assets"][1]["balanced_status_code"], 0b011111)
            mutation = result["assets"][0]["balance_mutation"]
            original = StatePolicy.balance_mutation_evidence(
                result["assets"][0]["raw_status_code"], result["assets"][0]["balanced_status_code"]
            )
            self.assertEqual(mutation["evidence_version"], 2)
            self.assertEqual(mutation["mutation"], original["mutation"])
            for key in ("before", "after"):
                self.assertEqual(mutation[key], {
                    field: original[key][field]
                    for field in ("status_code", "binary", "transition", "dispatch_decision")
                })
            # The recorded code is the state whose rule produced the decision;
            # the carried-forward code is reported separately.
            self.assertEqual(result["assets"][0]["status_code"], 0b111111)
            self.assertEqual(result["assets"][0]["next_status_code"], 0b100111)
            self.assertEqual(result["assets"][0]["transition_action"], "cooldown")
            self.assertEqual(result["assets"][0]["balance_action"], "cooldown")
            self.assertEqual(
                result["balance_mutation_summary"],
                {
                    "asset_count": 2,
                    "changed_asset_count": 2,
                    "total_changed_line_count": 2,
                    "changed_bands": ["high"],
                    "latest_before_status_code": 0b111111,
                    "latest_after_status_code": 0b011111,
                },
            )
            self.assertEqual(result["global_entropy_decision"], "accept_positive_polarity")
            self.assertIsNone(result["global_entropy_reason"])
            self.assertEqual(result["global_status_code"], StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P111))
            self.assertEqual(result["global_transition_action"], "cooldown")
            self.assertIn("global_entropy", result)
            self.assertEqual(result["ledger_path"], str(Path(result["ledger_path"])))
            self.assertEqual(len(manifest["checkpoints"]), 2)
            self.assertEqual(
                manifest["checkpoints"][0]["balance_mutation_summary"],
                {
                    "asset_count": 1,
                    "changed_asset_count": 1,
                    "total_changed_line_count": 1,
                    "changed_bands": ["high"],
                    "latest_before_status_code": 0b111111,
                    "latest_after_status_code": 0b011111,
                },
            )
            self.assertEqual(manifest["balance_mutation_summary"], manifest["checkpoints"][-1]["balance_mutation_summary"])
            self.assertEqual(ledger["balance_mutation_summary"], result["balance_mutation_summary"])
            self.assertEqual(ledger["assets"][0]["balance_mutation"], result["assets"][0]["balance_mutation"])
            self.assertEqual(manifest["global_entropy_decision"], result["global_entropy_decision"])
            self.assertEqual(manifest["global_status_code"], result["global_status_code"])
            self.assertEqual((workspace / "src" / "a.py").read_text(encoding="utf-8"), "a = 1\n")
            self.assertEqual(
                (workspace / "tests" / "test_a.py").read_text(encoding="utf-8"),
                "def test_a():\n    assert True\n",
            )

    def test_run_task_reports_completed_when_multi_asset_run_ends_with_skipped_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            run_task(
                "write ready",
                workspace=workspace,
                run_id="source-run",
                write_path="src/ready.py",
                write_content="ready = True\n",
            )

            result = run_task(
                "resume mixed",
                workspace=workspace,
                run_id="mixed-run",
                resume_from_run_id="source-run",
                write_texts=[
                    "src/new.py=new = True\n",
                    "src/ready.py=ready = True\n",
                ],
            )

            self.assertEqual(result["status"], "completed")
            self.assertIsNone(result["reason"])
            self.assertEqual(result["completed_count"], 1)
            self.assertEqual(result["skipped_count"], 1)
            self.assertEqual(result["failed_count"], 0)
            self.assertEqual(result["assets"][0]["status"], "completed")
            self.assertEqual(result["assets"][1]["status"], "skipped")
            self.assertEqual(result["assets"][1]["reason"], "resumed_asset_ready")
            self.assertEqual((workspace / "src" / "ready.py").read_text(encoding="utf-8"), "ready = True\n")
            self.assertEqual((workspace / "src" / "new.py").read_text(encoding="utf-8"), "new = True\n")

    def test_run_task_skips_ready_asset_and_writes_missing_asset_in_one_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            first = run_task(
                "source",
                workspace=workspace,
                run_id="source-run",
                write_path="src/mesh.py",
                write_content="mesh = 'ready'\n",
            )

            result = run_task(
                "resume multi",
                workspace=workspace,
                run_id="retry-run",
                resume_from_run_id="source-run",
                write_texts=[
                    "src/mesh.py=mesh = 'ready'\n",
                    "tests/test_mesh.py=def test_mesh():\n    assert True\n",
                ],
            )

            manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["requested_count"], 2)
            self.assertEqual(result["completed_count"], 1)
            self.assertEqual(result["skipped_count"], 1)
            self.assertEqual(result["failed_count"], 0)
            self.assertEqual(result["assets"][0]["status"], "skipped")
            self.assertEqual(result["assets"][0]["sha256"], first["sha256"])
            self.assertEqual(result["assets"][1]["status"], "completed")
            self.assertEqual(len(manifest["checkpoints"]), 2)
            self.assertEqual((workspace / "src" / "mesh.py").read_text(encoding="utf-8"), "mesh = 'ready'\n")
            self.assertEqual(
                (workspace / "tests" / "test_mesh.py").read_text(encoding="utf-8"),
                "def test_mesh():\n    assert True\n",
            )

    def test_run_task_uses_ready_asset_policy_for_resume_skip_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            run_task(
                "source",
                workspace=workspace,
                run_id="source-run",
                write_path="src/mesh.py",
                write_content="mesh = 'ready'\n",
            )

            with patch("onecode.kernel.runner.ready_asset_should_skip", return_value=False) as decision:
                result = run_task(
                    "resume through state policy",
                    workspace=workspace,
                    run_id="retry-run",
                    resume_from_run_id="source-run",
                    write_path="src/mesh.py",
                    write_content="mesh = 'ready'\n",
                )

            decision.assert_called_once_with()
            self.assertEqual(result["status"], "completed")
            self.assertFalse(result["resumed"])
            self.assertEqual((workspace / "src" / "mesh.py").read_text(encoding="utf-8"), "mesh = 'ready'\n")

    def test_run_task_skips_ready_patch_without_reapplying(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "src" / "mesh.py"
            target.parent.mkdir(parents=True)
            target.write_text("def status():\n    return False\n", encoding="utf-8")

            source = run_task(
                "source patch",
                workspace=workspace,
                run_id="source-patch-run",
                patch_path="src/mesh.py",
                search_block="return False",
                replace_block="return True",
            )

            result = run_task(
                "resume patch",
                workspace=workspace,
                run_id="resume-patch-run",
                resume_from_run_id="source-patch-run",
                patch_path="src/mesh.py",
                search_block="return False",
                replace_block="return True",
            )

            self.assertEqual(result["status"], "skipped")
            self.assertEqual(result["reason"], "resumed_asset_ready")
            self.assertEqual(result["intent_type"], "patch_text")
            self.assertEqual(result["sha256"], source["sha256"])
            self.assertEqual(target.read_text(encoding="utf-8"), "def status():\n    return True\n")

    def test_run_task_halts_on_middle_asset_and_does_not_write_later_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_task(
                "fail fast",
                workspace=workspace,
                run_id="fail-fast",
                write_texts=[
                    "src/ok.py=ok = True\n",
                    "../outside.py=blocked\n",
                    "src/after.py=after = True\n",
                ],
            )

            manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))

            self.assertEqual(result["status"], "halted")
            self.assertTrue(result["partial"])
            self.assertEqual(result["reason"], "sovereignty_breach")
            self.assertEqual(result["requested_count"], 3)
            self.assertEqual(result["completed_count"], 1)
            self.assertEqual(result["skipped_count"], 0)
            self.assertEqual(result["failed_count"], 1)
            self.assertEqual(len(result["assets"]), 2)
            self.assertEqual(len(manifest["checkpoints"]), 2)
            self.assertTrue((workspace / "src" / "ok.py").exists())
            self.assertFalse((workspace / "src" / "after.py").exists())
            self.assertFalse((workspace.parent / "outside.py").exists())

    def test_run_task_uses_dispatch_decision_for_multi_asset_loop_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)

            with patch("onecode.kernel.runner.dispatch_decision", return_value="continue") as dispatch:
                result = run_task(
                    "kernel dispatch",
                    workspace=workspace,
                    run_id="kernel-dispatch",
                    write_texts=[
                        "src/ok.py=ok = True\n",
                        "../outside.py=blocked\n",
                        "src/after.py=after = True\n",
                    ],
                )

            dispatch.assert_any_call("halt")
            self.assertEqual(result["requested_count"], 3)
            self.assertEqual(len(result["assets"]), 3)
            self.assertTrue((workspace / "src" / "ok.py").exists())
            self.assertTrue((workspace / "src" / "after.py").exists())
            self.assertFalse((workspace.parent / "outside.py").exists())


if __name__ == "__main__":
    unittest.main()

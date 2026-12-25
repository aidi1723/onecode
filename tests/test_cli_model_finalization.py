"""CLI verifier and rollback publish the final model-run evidence."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.cli import main
from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset
from onecode.kernel.run_inspection import ledger_matches_workspace, read_global_wal_run_entry
from onecode.kernel.runner import run_task
from tests.sandbox_test_harness import install_sandbox_docker_stub


class ScriptedProvider:
    def __init__(self):
        self.actions = iter([
            {"action_type": "read_file", "path": "app.py"},
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"},
            {"action_type": "write_file", "path": "new.txt", "content": "new\n"},
            {"action_type": "finish", "explanation": "Updated app"},
        ])

    def complete(self, prompt, **kwargs):
        return json.dumps(next(self.actions))

    def create_plan(self, task, **kwargs):
        return ModelPlan(task=task, assets=[
            ModelPlanAsset(path="app.py", content="VALUE = 2\n"),
            ModelPlanAsset(path="new.txt", content="new\n"),
            ModelPlanAsset(path="keep.txt", content="keep\n"),
        ])


class CliModelFinalizationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "app.py").write_text("VALUE = 1\n")
        (self.workspace / "keep.txt").write_text("keep\n")
        environment = patch.dict(os.environ, {
            "ONECODE_HOME": str(self.root / "settings"), "ONECODE_AGENT_MODE": "",
            "ONECODE_PHASED_SESSION": "0", "ONECODE_ROLLBACK_ON_FAILURE": "0",
            "ONECODE_ADAPTIVE_TURN_BUDGET": "0", "ONECODE_EXECUTION_SCOPE": "",
            "ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_HOST_VERIFIER": "",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        install_sandbox_docker_stub(self)

    def run_cli(self, *, classic=False, passed=True, rollback=False):
        expected = 2 if passed else 99
        (self.workspace / "tests.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass ContractTests(unittest.TestCase):\n"
            f"    def test_value(self): self.assertEqual(Path('app.py').read_text(), 'VALUE = {expected}\\n')\n"
        )
        policy = self.root / "policy.json"
        policy.write_text(json.dumps({"verifiers": [{
            "id": "cli-contract", "command": [sys.executable, "-m", "unittest", "tests.ContractTests"],
            "cwd": ".", "timeout_ms": 5000,
        }]}))
        arguments = ["run-model", "Update app and create new.txt", "--workspace", str(self.workspace),
                     "--run-id", "cli-final", "--api-key", "offline", "--model", "offline", "--approve",
                     "--verifier-policy", str(policy), "--verifier", "cli-contract", "--max-turns", "4"]
        if classic:
            arguments += ["--agent-mode", "classic"]
        if rollback:
            arguments += ["--rollback-on-failure"]
        with patch("onecode.kernel.model_loop.build_provider", return_value=ScriptedProvider()), \
                patch("builtins.print") as printed:
            code = main(arguments)
        return code, json.loads(printed.call_args.args[0])

    def assert_final_evidence(self, result, *, wal_only):
        with patch("builtins.print") as printed:
            code = main(["inspect", "--workspace", str(self.workspace), "--run-id", result["run_id"]])
        inspected = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 0, inspected)
        for field in ("status", "reason", "partial", "delivery_status", "requested_count", "completed_count",
                      "skipped_count", "failed_count"):
            self.assertEqual(inspected[field], result[field], field)
        if wal_only:
            self.assertEqual(inspected["evidence_mode"], "wal")
            for field in ("verifier_passed", "next_action"):
                self.assertEqual(inspected[field], result[field], field)
            self.assertEqual(inspected["completion_state_code"], result["completion_state_code"])
            evidence = self.workspace / ".onecode" / "runs" / result["run_id"]
            self.assertFalse((evidence / "ledger.json").exists())
            self.assertFalse((evidence / "manifest.json").exists())
        entry, _, error = read_global_wal_run_entry(self.workspace, result["run_id"])
        self.assertIsNone(error)
        self.assertIsNotNone(entry)
        self.assertTrue(entry.get("as"), entry)
        for asset in entry["as"]:
            path = Path(asset["p"])
            path = path if path.is_absolute() else self.workspace / path
            if asset.get("d") is True:
                self.assertFalse(path.exists())
            else:
                self.assertEqual(asset["s"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertIsNone(ledger_matches_workspace(self.workspace))
        provider = ScriptedProvider()
        with patch("onecode.kernel.model_loop.build_provider", return_value=provider), patch("builtins.print") as printed:
            code = main(["run-model", "Write next assets", "--workspace", str(self.workspace), "--run-id", "next-model",
                         "--agent-mode", "classic", "--api-key", "offline", "--model", "offline", "--approve"])
        following = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 0, following)
        self.assertEqual(following["status"], "completed")
        followup = run_task("Write followup", self.workspace, run_id="after-cli", write_path="next.txt", write_content="next\n")
        self.assertEqual(followup["status"], "completed", followup)
        return inspected, entry

    def test_terminal_required_verifier_pass_updates_wal_projection_without_full_ledger(self):
        code, result = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(result["delivery_status"], "deliverable")
        self.assert_final_evidence(result, wal_only=True)

    def test_terminal_required_verifier_failure_stays_inspectable_without_rollback(self):
        code, result = self.run_cli(passed=False)
        self.assertEqual(code, 1)
        self.assertEqual(result["delivery_status"], "blocked")
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 2\n")
        self.assert_final_evidence(result, wal_only=True)

    def test_terminal_cli_rollback_updates_restored_and_deleted_receipts(self):
        code, result = self.run_cli(passed=False, rollback=True)
        self.assertEqual(code, 1)
        self.assertTrue(result["rollback"]["rolled_back"])
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 1\n")
        self.assertFalse((self.workspace / "new.txt").exists())
        inspected, entry = self.assert_final_evidence(result, wal_only=True)
        self.assertEqual(inspected["rollback"], result["rollback"])
        self.assertEqual(result["written"], [])
        self.assertTrue(any(item.get("d") is True and item["p"] == "new.txt" for item in entry["as"]))

    def test_classic_cli_rollback_updates_receipts_and_preserves_unchanged_asset_guard(self):
        code, result = self.run_cli(classic=True, passed=False, rollback=True)
        self.assertEqual(code, 1)
        self.assertTrue(result["rollback"]["rolled_back"])
        self.assertEqual(result["status"], "halted")
        self.assertFalse(result.get("repaired", False))
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 1\n")
        self.assertFalse((self.workspace / "new.txt").exists())
        _, entry = self.assert_final_evidence(result, wal_only=False)
        self.assertEqual({Path(item["p"]).name for item in entry["as"]}, {"app.py", "new.txt", "keep.txt"})

    def test_classic_rollback_does_not_clear_unaffected_asset_guard(self):
        _, result = self.run_cli(classic=True, passed=False, rollback=True)
        self.assertTrue(result["rollback"]["rolled_back"])
        self.assertIsNone(ledger_matches_workspace(self.workspace))
        (self.workspace / "keep.txt").write_text("tampered\n")
        self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")

    def test_failed_rollback_does_not_certify_unrestored_bytes(self):
        def fail_restore(snapshot, **kwargs):
            (self.workspace / "app.py").write_text("VALUE = -1\n")
            return {"rolled_back": False, "restored_files": [], "removed_files": [], "errors": ["restore failed"]}

        for classic in (False, True):
            with self.subTest(classic=classic):
                # Each mode needs its own fresh run, without previous failed guards.
                self.workspace = self.root / ("classic-failed" if classic else "terminal-failed")
                self.workspace.mkdir()
                (self.workspace / "app.py").write_text("VALUE = 1\n")
                (self.workspace / "keep.txt").write_text("keep\n")
                with patch("onecode.kernel.workspace_snapshot.WorkspaceSnapshot.rollback", autospec=True, side_effect=fail_restore):
                    code, result = self.run_cli(classic=classic, passed=False, rollback=True)
                self.assertEqual(code, 1)
                self.assertFalse(result["rollback"]["rolled_back"])
                self.assertEqual(result["delivery_status"], "blocked")
                self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")

    def test_partial_rollback_refreshes_successes_and_retains_failed_path_guard(self):
        def partial_restore(snapshot, **kwargs):
            (self.workspace / "app.py").write_text("VALUE = 1\n")
            (self.workspace / "new.txt").write_text("unrestored\n")
            return {"rolled_back": False, "restored_files": ["app.py"], "removed_files": [],
                    "errors": ["new.txt removal failed"]}

        for classic in (False, True):
            with self.subTest(classic=classic):
                self.workspace = self.root / ("classic-partial" if classic else "terminal-partial")
                self.workspace.mkdir()
                (self.workspace / "app.py").write_text("VALUE = 1\n")
                (self.workspace / "keep.txt").write_text("keep\n")
                with patch("onecode.kernel.workspace_snapshot.WorkspaceSnapshot.rollback", autospec=True, side_effect=partial_restore):
                    code, result = self.run_cli(classic=classic, passed=False, rollback=True)
                self.assertEqual(code, 1)
                self.assertFalse(result["rollback"]["rolled_back"])
                self.assertEqual(result["delivery_status"], "blocked")
                entry, _, error = read_global_wal_run_entry(self.workspace, result["run_id"])
                self.assertIsNone(error)
                receipts = {Path(asset["p"]).name: asset for asset in entry["as"]}
                self.assertEqual(receipts["app.py"]["s"], hashlib.sha256(b"VALUE = 1\n").hexdigest())
                if "s" in receipts["new.txt"]:
                    self.assertEqual(receipts["new.txt"]["s"], hashlib.sha256(b"new\n").hexdigest())
                else:
                    # The terminal hard gate may already have removed this new path.
                    self.assertTrue(receipts["new.txt"]["d"])
                self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")

    def test_explicit_verifier_replaces_implicit_tests_and_keeps_terminal_evidence_wal_only(self):
        tests = self.workspace / "tests"
        tests.mkdir()
        (tests / "test_internal.py").write_text(
            "import unittest\nfrom app import VALUE\nclass Internal(unittest.TestCase):\n"
            "    def test_value(self): self.assertEqual(VALUE, 2)\n"
        )
        # Keep the terminal's own target selection out of this post-session test.
        with patch("onecode.kernel.terminal_prompt_projection._detect_workspace_unittest_hint", return_value=False):
            code, result = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual([item["id"] for item in result["verifier_results"]], ["cli-contract"])
        self.assert_final_evidence(result, wal_only=True)

    def test_first_terminal_rollback_failure_preserves_executed_digest(self):
        def fail_restore(snapshot, **kwargs):
            (self.workspace / "app.py").write_text("VALUE = -1\n")
            return {"rolled_back": False, "restored_files": [], "removed_files": [], "errors": ["restore failed"]}

        with patch("onecode.kernel.workspace_snapshot.WorkspaceSnapshot.rollback", autospec=True, side_effect=fail_restore), \
                patch("onecode.kernel.model_loop.build_provider", return_value=ScriptedProvider()), \
                patch("builtins.print") as printed:
            code = main(["run-model", "Update app", "--workspace", str(self.workspace), "--run-id", "first-rollback",
                         "--api-key", "offline", "--model", "offline", "--approve", "--max-turns", "2",
                         "--rollback-on-failure"])
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 1)
        self.assertFalse(result["rollback"]["rolled_back"])
        self.assertEqual(result["reason"], "turn_limit_exhausted")
        entry, _, error = read_global_wal_run_entry(self.workspace, result["run_id"])
        self.assertIsNone(error)
        self.assertEqual(entry["as"][0]["s"], hashlib.sha256(b"VALUE = 2\n").hexdigest())
        self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")

    def test_selected_terminal_verifier_wal_failure_returns_explicit_error(self):
        with patch("onecode.kernel.run_inspection.write_global_wal", side_effect=OSError("disk full")):
            code, result = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(result["wal_write_status"], "failed")
        self.assertIn("disk full", result["warnings"][-1])

    def test_unresolved_rollback_blocks_next_run_even_if_known_receipts_still_match(self):
        failed = {"rolled_back": False, "restored_files": [], "removed_files": [], "errors": ["unknown restore failure"]}
        with patch("onecode.kernel.workspace_snapshot.WorkspaceSnapshot.rollback", return_value=failed):
            code, result = self.run_cli(classic=True, passed=False, rollback=True)
        self.assertEqual(code, 1)
        self.assertFalse(result["rollback"]["rolled_back"])
        self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")
        with patch("onecode.kernel.model_loop.build_provider", return_value=ScriptedProvider()), \
                patch.object(ScriptedProvider, "create_plan", side_effect=AssertionError("blocked before provider")) as plan, \
                patch("builtins.print") as printed:
            code = main(["run-model", "Next model run", "--workspace", str(self.workspace), "--run-id", "blocked-next",
                         "--agent-mode", "classic", "--api-key", "offline", "--model", "offline", "--approve"])
        following = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 1)
        self.assertEqual(following["reason"], "asset_hash_mismatch")
        plan.assert_not_called()

    def test_successful_empty_rollback_does_not_hide_previous_asset_guards(self):
        code, _ = self.run_cli(classic=True)
        self.assertEqual(code, 0)
        provider = ScriptedProvider()
        provider.actions = iter([{"action_type": "write_file", "path": "../outside.txt", "content": "denied"}])
        with patch("onecode.kernel.model_loop.build_provider", return_value=provider), patch("builtins.print") as printed:
            code = main(["run-model", "Denied action", "--workspace", str(self.workspace), "--run-id", "empty-rollback",
                         "--api-key", "offline", "--model", "offline", "--approve", "--max-turns", "1",
                         "--rollback-on-failure"])
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 1)
        self.assertTrue(result["rollback"]["rolled_back"])
        self.assertEqual(result["assets"], [])
        (self.workspace / "keep.txt").write_text("tampered\n")
        self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")

    def test_preflight_docker_unavailable_halts_without_calling_provider(self):
        policy = self.root / "policy.json"
        policy.write_text(json.dumps({"verifiers": [{
            "id": "cli-contract", "command": [sys.executable, "-m", "unittest"], "cwd": ".", "timeout_ms": 5000,
        }]}))
        arguments = ["run-model", "Update app.py", "--workspace", str(self.workspace),
                     "--run-id", "docker-down-cli", "--api-key", "offline", "--model", "offline", "--approve",
                     "--verifier-policy", str(policy), "--verifier", "cli-contract", "--max-turns", "4"]
        with patch("onecode.kernel.sandbox.probe_sandbox_availability",
                   return_value=("sandbox_required", "Sandbox required but Docker daemon is unavailable.")), \
                patch("onecode.kernel.model_loop.build_provider",
                      side_effect=AssertionError("provider must not be called when docker is unavailable")) as provider, \
                patch("builtins.print") as printed:
            code = main(arguments)
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 1)
        provider.assert_not_called()
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "sandbox_required")
        self.assertEqual(result["delivery_status"], "blocked")
        self.assertFalse(result["verifier_passed"])
        self.assertEqual(result["model_usage"]["call_count"], 0)
        self.assertEqual(result["model_usage"]["total_tokens"], 0)
        self.assertEqual(result["shell_projection"]["rule_state"]["rule_schema"], "onecode-state-v2")
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 1\n")
        with patch("builtins.print") as printed:
            self.assertEqual(main(["inspect", "--workspace", str(self.workspace), "--run-id", "docker-down-cli"]), 0)
        inspected = json.loads(printed.call_args.args[0])
        self.assertEqual(inspected["status"], "halted")
        self.assertEqual(inspected["reason"], "sandbox_required")
        self.assertEqual(inspected["delivery_status"], "blocked")
        self.assertEqual(inspected["shell_projection"]["rule_state"]["rule_schema"], "onecode-state-v2")

        with patch.dict(os.environ, {"ONECODE_EXTENDED_TELEMETRY": "1"}), \
                patch("onecode.kernel.sandbox.probe_sandbox_availability",
                      return_value=("sandbox_required", "Sandbox required but Docker daemon is unavailable.")), \
                patch("onecode.kernel.model_loop.build_provider",
                      side_effect=AssertionError("provider must not be called")), \
                patch("builtins.print") as printed:
            code = main(["run-model", "Update app.py", "--workspace", str(self.workspace),
                         "--run-id", "docker-down-sym", "--api-key", "offline", "--model", "offline", "--approve",
                         "--verifier-policy", str(policy), "--verifier", "cli-contract", "--max-turns", "4"])
        sym_result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 1)
        self.assertEqual(sym_result["shell_projection"]["rule_state"]["rule_schema"], "onecode-state-v2")


if __name__ == "__main__":
    unittest.main()

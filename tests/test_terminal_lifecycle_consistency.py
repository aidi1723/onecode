import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.kernel.checkpoint import append_global_wal_entry, wal_entry_hash
from onecode.kernel.context import create_context
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.run_inspection import inspect_run, ledger_matches_workspace, read_global_wal_run_entry
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import VerifierResult


class ScriptedProvider:
    def __init__(self, actions):
        self.actions = iter(actions)

    def complete(self, prompt, **kwargs):
        return json.dumps(next(self.actions))


class TerminalLifecycleConsistencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.source = self.workspace / "app.py"
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        env = patch.dict(os.environ, {
            "ONECODE_HOME": str(self.root / "settings"), "ONECODE_AGENT_MODE": "terminal",
            "ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_HOST_VERIFIER": "",
            "ONECODE_ROLLBACK_ON_FAILURE": "0", "ONECODE_PHASED_SESSION": "0",
        })
        env.start()
        self.addCleanup(env.stop)

    def run_actions(self, run_id, actions, **kwargs):
        return run_model_task(
            "Change app value to 2", self.workspace, run_id=run_id, api_key="offline-fixture",
            model="offline", provider=ScriptedProvider(actions), agent_mode="terminal",
            approval_mode="scoped_auto", max_turns=len(actions), **kwargs,
        )

    def patch_action(self):
        return {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"}

    def assert_inspection_matches(self, result):
        exit_code, inspected = inspect_run(self.workspace, result["run_id"])
        self.assertEqual(exit_code, 0, inspected)
        for field in ("status", "partial", "reason", "requested_count", "completed_count", "skipped_count",
                      "failed_count", "delivery_status", "next_action", "verifier_passed", "sandbox_denied"):
            self.assertEqual(inspected[field], result[field], field)
        self.assertEqual(result["evidence_mode"], "wal")
        self.assertEqual(inspected["evidence_mode"], "wal")
        self.assertEqual(result["wal_write_status"], "ok")
        self.assertGreaterEqual(result["requested_count"], sum(result[key] for key in ("completed_count", "skipped_count", "failed_count")))
        entry, _, error = read_global_wal_run_entry(self.workspace, result["run_id"])
        self.assertIsNone(error)
        self.assertEqual(entry["em"], "wal")
        for asset in entry.get("as", []):
            if asset.get("d") is True:
                self.assertFalse((self.workspace / asset["p"]).exists())
                self.assertFalse((self.workspace / asset["p"]).is_symlink())
                continue
            self.assertEqual(asset["s"], hashlib.sha256((self.workspace / asset["p"]).read_bytes()).hexdigest())
        self.assertIsNone(ledger_matches_workspace(self.workspace))
        return inspected, entry

    def test_completed_unverified_run_is_inspectable_with_actual_assets(self):
        result = self.run_actions("completed", [self.patch_action(), {"action_type": "finish", "explanation": "Updated"}])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["delivery_status"], "unverified")
        _, entry = self.assert_inspection_matches(result)
        self.assertEqual(entry["as"][0]["p"], "app.py")

    def test_completed_verified_run_keeps_target_verdict_in_inspection(self):
        tests = self.workspace / "tests"
        tests.mkdir()
        (tests / "test_app.py").write_text(
            "import unittest\nfrom app import VALUE\nclass AppTests(unittest.TestCase):\n"
            "    def test_value(self): self.assertEqual(VALUE, 2)\n", encoding="utf-8",
        )
        result = self.run_actions("verified", [
            {"action_type": "read_file", "path": "app.py"}, self.patch_action(),
            {"action_type": "command", "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]},
            {"action_type": "finish", "explanation": "Tests passed"},
        ])
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["verifier_passed"])
        self.assertEqual(result["delivery_status"], "deliverable")
        self.assert_inspection_matches(result)

    def test_halted_run_is_inspectable_even_without_a_write(self):
        result = self.run_actions("halted", [{"action_type": "write_file", "path": "../outside.py", "content": "bad"}])
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["delivery_status"], "blocked")
        self.assert_inspection_matches(result)

    def test_exhausted_run_persists_partial_artifact_evidence(self):
        result = self.run_actions("exhausted", [self.patch_action()])
        self.assertEqual(result["reason"], "turn_limit_exhausted")
        self.assertEqual(self.source.read_text(), "VALUE = 2\n")
        _, entry = self.assert_inspection_matches(result)
        self.assertEqual(entry["as"][0]["p"], "app.py")

    def test_rollback_records_restored_bytes_and_removes_obsolete_written_paths(self):
        result = self.run_actions("rolled-back", [self.patch_action()], rollback_on_failure=True)
        self.assertEqual(result["reason"], "turn_limit_exhausted")
        self.assertTrue(result["rollback"]["rolled_back"])
        self.assertEqual(self.source.read_text(), "VALUE = 1\n")
        inspected, entry = self.assert_inspection_matches(result)
        self.assertEqual(result["written"], [])
        self.assertEqual(result["modified_files"], [])
        self.assertEqual(inspected["rollback"], result["rollback"])
        self.assertEqual(entry["as"][0]["s"], hashlib.sha256(b"VALUE = 1\n").hexdigest())

    def test_missing_full_manifest_is_not_reclassified_as_valid_wal(self):
        context = create_context(self.workspace, run_id="broken-full")
        append_global_wal_entry(context, {
            "run_id": context.run_id, "status": "completed", "partial": False, "reason": None,
            "evidence_mode": "full", "requested_count": 1, "completed_count": 1,
            "skipped_count": 0, "failed_count": 0,
        })
        code, inspected = inspect_run(self.workspace, context.run_id)
        self.assertEqual(code, 1)
        self.assertEqual(inspected["status"], "missing")

    def test_malformed_or_inconsistent_terminal_evidence_is_not_deliverable(self):
        context = create_context(self.workspace, run_id="malformed")
        append_global_wal_entry(context, {
            "run_id": context.run_id, "status": "completed", "partial": False, "reason": None,
            "evidence_mode": "wal", "requested_count": 1, "completed_count": 1,
            "skipped_count": 0, "failed_count": 0,
        })
        wal = self.workspace / ".onecode/global-ledger.jsonl"
        base = json.loads(wal.read_text())
        good = {"agent_mode": "terminal", "verifier_passed": False, "sandbox_denied": False,
                "delivery_status": "unverified", "next_action": "verify", "completion_state_code": 64}
        invalid = [[], {**good, "agent_mode": []}, {**good, "verifier_passed": "true"},
                   {**good, "delivery_status": "deliverable"}, {**good, "status": "completed"},
                   {**good, "completion_state_code": True}]
        for evidence in invalid:
            with self.subTest(evidence=evidence):
                entry = {**base, "te": evidence}
                entry["hash"] = wal_entry_hash(entry)
                wal.write_text(json.dumps(entry) + "\n")
                code, inspected = inspect_run(self.workspace, context.run_id)
                self.assertEqual(code, 1)
                self.assertEqual(inspected["status"], "corrupt")

    def test_rollback_of_new_file_does_not_persist_a_nonexistent_asset(self):
        result = self.run_actions("rollback-created", [
            {"action_type": "write_file", "path": "new.txt", "content": "temporary"},
        ], rollback_on_failure=True)
        self.assertFalse((self.workspace / "new.txt").exists())
        self.assertEqual(result["written"], [])
        self.assertEqual(result["assets"][0]["payload"], {"path": "new.txt", "deleted": True})
        self.assert_inspection_matches(result)

    def test_deleted_artifact_has_absence_receipt_and_next_run_can_start(self):
        first = self.run_actions("create-artifact", [
            {"action_type": "write_file", "path": "artifact.txt", "content": "temporary"},
            {"action_type": "finish", "explanation": "Created"},
        ])
        self.assertEqual(first["status"], "completed")
        removed = self.run_actions("delete-artifact", [
            {"action_type": "command", "command": [sys.executable, "-c",
             "import os; os.remove('artifact.txt')"]},
            {"action_type": "finish", "explanation": "Removed"},
        ])
        self.assertEqual(removed["status"], "completed", removed.get("reason"))
        _, entry = self.assert_inspection_matches(removed)
        self.assertEqual(entry["as"], [{"p": "artifact.txt", "d": True}])
        following = self.run_actions("after-delete", [self.patch_action()])
        self.assertNotEqual(following["reason"], "asset_hash_mismatch")
        self.assertEqual(self.source.read_text(), "VALUE = 2\n")

    def test_absence_receipt_rejects_recreated_file_or_dangling_symlink(self):
        from onecode.kernel.run_inspection import _items_match_workspace

        receipt = [{"p": "gone.txt", "d": True}]
        self.assertIsNone(_items_match_workspace(self.workspace, receipt, "asset_hash_mismatch"))
        target = self.workspace / "gone.txt"
        target.write_text("recreated")
        self.assertEqual(_items_match_workspace(self.workspace, receipt, "asset_hash_mismatch"), "asset_hash_mismatch")
        target.unlink()
        target.symlink_to(self.workspace / "also-missing.txt")
        self.assertEqual(_items_match_workspace(self.workspace, receipt, "asset_hash_mismatch"), "asset_hash_mismatch")

    def test_final_sandbox_failure_is_recorded_after_rollback(self):
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests/test_contract.py").write_text("def test_contract(): pass\n")
        failed = VerifierResult("python-unittest", "failed", "verifier_failed", "assertion", 1, 1, "", "failed")
        with patch("onecode.kernel.verifier.run_verifier", return_value=failed):
            result = self.run_actions("sandbox-failed", [
                {"action_type": "read_file", "path": "app.py"}, self.patch_action(),
                {"action_type": "finish", "explanation": "Updated"},
            ], rollback_on_failure=True, sandbox_config=SandboxConfig(self.workspace))
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "verifier_failed")
        self.assertEqual(self.source.read_text(), "VALUE = 1\n")
        self.assertFalse(result["verifier_passed"])
        inspected, _ = self.assert_inspection_matches(result)
        self.assertEqual(inspected["verifier_results"][0]["status"], "failed")

    def test_wal_failure_is_explicit_for_a_halted_terminal(self):
        with patch("onecode.kernel.checkpoint.write_global_wal", side_effect=OSError("disk full")):
            result = self.run_actions("wal-failed", [self.patch_action()])
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["wal_write_status"], "failed")
        self.assertIn("disk full", result["warnings"][-1])
        self.assertEqual(inspect_run(self.workspace, result["run_id"])[1]["status"], "missing")

    def test_legacy_wal_without_terminal_verdict_stays_unverified(self):
        context = create_context(self.workspace, run_id="legacy")
        append_global_wal_entry(context, {
            "run_id": context.run_id, "status": "completed", "partial": False, "reason": None,
            "evidence_mode": "wal", "requested_count": 1, "completed_count": 1,
            "skipped_count": 0, "failed_count": 0,
        })
        code, inspected = inspect_run(self.workspace, context.run_id)
        self.assertEqual(code, 0)
        self.assertEqual(inspected["delivery_status"], "unverified")


if __name__ == "__main__":
    unittest.main()

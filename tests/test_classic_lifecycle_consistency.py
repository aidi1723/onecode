import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_loop import run_model_task
from onecode.kernel.model_provider import (
    ModelExecutionStep, ModelPlan, ModelPlanAsset, ModelPlanPatch, ModelProviderTimeout, ModelToolCall,
)
from onecode.kernel.run_inspection import inspect_run, ledger_matches_workspace, read_global_wal_run_entry
from onecode.kernel.sandbox import SandboxConfig
from tests.sandbox_test_harness import install_sandbox_docker_stub


class _SequenceProvider:
    def __init__(self, plans):
        self.plans = list(plans)

    def create_plan(self, task, **kwargs):
        value = self.plans.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class ClassicLifecycleConsistencyTests(unittest.TestCase):
    def setUp(self):
        install_sandbox_docker_stub(self)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        home_patch = patch.dict("os.environ", {"ONECODE_HOME": home.name})
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def _workspace(self, root):
        workspace = Path(root)
        (workspace / "tests").mkdir()
        (workspace / "tests/test_value.py").write_text(
            "import unittest\nfrom app import VALUE\n"
            "class ValueTests(unittest.TestCase):\n"
            "    def test_exact(self): self.assertEqual(VALUE, 2)\n"
            "    def test_positive(self): self.assertGreater(VALUE, 0)\n",
            encoding="utf-8",
        )
        (workspace / "image.bin").write_bytes(b"\x00\xfforiginal\x80")
        return workspace

    def _run(self, workspace, replacements, run_id="classic-final"):
        initial = ModelPlan(task="write implementation", assets=[
            ModelPlanAsset(path="app.py", content="VALUE = 1\n"),
            ModelPlanAsset(path="keep.txt", content="keep\n"),
        ])
        repairs = [ModelPlan(task="repair implementation", patches=[ModelPlanPatch(
            path="app.py", search_block="MISSING\n" if value is None else "VALUE = 1\n",
            replace_block=f"VALUE = {value}\n",
        )]) for value in replacements]
        return run_model_task(
            "Update app.py", workspace=workspace, run_id=run_id, agent_mode="classic",
            provider=_SequenceProvider([initial, *repairs]), api_key="offline", model="offline",
            max_repair_attempts=len(repairs), execution_approval=lambda _step: True,
            sandbox_config=SandboxConfig(workspace=workspace),
        )

    def _assert_consistent(self, workspace, result, expected_checkpoints):
        ledger = json.loads(Path(result["ledger_path"]).read_text())
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        code, inspected = inspect_run(workspace, result["run_id"])
        self.assertEqual(code, 0, inspected)
        self.assertEqual(len(manifest["checkpoints"]), expected_checkpoints)
        for field in ("status", "reason", "partial", "requested_count", "completed_count", "skipped_count", "failed_count"):
            self.assertEqual(ledger.get(field), result.get(field), field)
            self.assertEqual(inspected.get(field), result.get(field), field)
        for field in ("status", "reason", "partial"):
            self.assertEqual(manifest.get(field), result.get(field), field)
        self.assertEqual(result["checkpoint_count"], expected_checkpoints)
        for status in ("completed", "skipped", "failed"):
            statuses = {"denied", "halted"} if status == "failed" else {status}
            count = sum(item["status"] in statuses for item in manifest["checkpoints"])
            self.assertEqual(result[f"checkpoint_{status}_count"], count)
        self.assertEqual(inspected["checkpoint_count"], expected_checkpoints)
        self.assertEqual(result["task_completion_evidence"]["checkpoint_count"], expected_checkpoints)
        self.assertEqual(inspected["delivery_status"], result["delivery_status"])
        self.assertIsNone(ledger_matches_workspace(workspace))
        receipts = {}
        for asset in result["assets"]:
            if asset.get("status") != "completed":
                continue
            payload = asset["payload"]
            path = Path(payload["path"])
            path = path if path.is_absolute() else workspace / path
            self.assertNotIn(path.resolve(), receipts)
            receipts[path.resolve()] = payload["sha256"]
            self.assertEqual(payload["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(set(receipts), {(workspace / "app.py").resolve(), (workspace / "keep.txt").resolve()})
        entry, corrupt_path, corrupt_reason = read_global_wal_run_entry(workspace, result["run_id"])
        self.assertIsNone(corrupt_path)
        self.assertIsNone(corrupt_reason)
        self.assertIsNotNone(entry)
        self.assertEqual(len(entry["as"]), 2)
        self.assertEqual((workspace / "image.bin").read_bytes(), b"\x00\xfforiginal\x80")
        return manifest

    def test_equal_score_rollback_persists_restored_receipts_and_cumulative_counts(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = self._workspace(root)
            result = self._run(workspace, [3])
            self.assertEqual((workspace / "app.py").read_text(), "VALUE = 1\n")
            self.assertEqual(result["status"], "halted")
            manifest = self._assert_consistent(workspace, result, 3)
            last_path = Path(result["manifest_path"]).parent / manifest["checkpoints"][-1]["path"]
            checkpoint = json.loads(last_path.read_text())
            self.assertIn(hashlib.sha256(b"VALUE = 3\n").hexdigest(), json.dumps(checkpoint))

    def test_successful_patch_retains_unchanged_assets_and_all_checkpoints(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = self._workspace(root)
            result = self._run(workspace, [2])
            self.assertEqual(result["status"], "completed")
            self._assert_consistent(workspace, result, 3)
            following = run_model_task(
                "Write next.txt", workspace=workspace, run_id="after-classic", agent_mode="classic",
                provider=_SequenceProvider([ModelPlan(task="next", assets=[
                    ModelPlanAsset(path="next.txt", content="next\n"),
                ])]), api_key="offline", model="offline", max_repair_attempts=0,
                execution_approval=lambda _step: True,
            )
            self.assertEqual(following["status"], "completed", following.get("reason"))

    def test_workspace_alias_merges_absolute_write_and_relative_patch_receipts(self):
        with tempfile.TemporaryDirectory() as root:
            actual = Path(root) / "actual"
            actual.mkdir()
            workspace = self._workspace(actual)
            alias = Path(root) / "alias"
            alias.symlink_to(workspace, target_is_directory=True)
            result = self._run(alias, [2])
            self.assertEqual(result["status"], "completed")
            self._assert_consistent(alias, result, 3)

    def test_repeated_attempts_keep_historical_checkpoints_after_rollback(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = self._workspace(root)
            result = self._run(workspace, [3, 2])
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["repair_attempt_count"], 2)
            self._assert_consistent(workspace, result, 4)

    def test_failed_restore_does_not_bless_unrestored_bytes_with_a_fresh_digest(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = self._workspace(root)
            with patch("onecode.kernel.model_repair._restore_workspace_snapshot", return_value=None):
                result = self._run(workspace, [3])
            self.assertEqual((workspace / "app.py").read_text(), "VALUE = 3\n")
            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "asset_hash_mismatch")
            self.assertEqual(result["delivery_status"], "blocked")
            self.assertEqual(ledger_matches_workspace(workspace), "asset_hash_mismatch")

    def test_successful_repair_retains_failed_attempt_without_counting_it_as_current_failure(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = self._workspace(root)
            result = self._run(workspace, [None, 2])
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["delivery_status"], "deliverable")
            self.assertEqual(result["failed_count"], 0)
            self.assertEqual(result["checkpoint_failed_count"], 1)
            self.assertEqual(result["repair_attempt_count"], 2)
            self._assert_consistent(workspace, result, 4)

    def test_execution_failure_repair_keeps_original_successful_write_receipts(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = self._workspace(root)
            initial = ModelPlan(task="write and patch", execution_steps=[
                ModelExecutionStep(id="write", description="write files", tool_calls=[
                    ModelToolCall(tool_name="write_text", params={"path": "app.py", "content": "VALUE = 1\n"}),
                    ModelToolCall(tool_name="write_text", params={"path": "keep.txt", "content": "keep\n"}),
                ]),
                ModelExecutionStep(id="patch", description="broken patch", depends_on=["write"], tool_calls=[
                    ModelToolCall(tool_name="patch_text", params={
                        "path": "app.py", "search_block": "MISSING", "replace_block": "VALUE = 2",
                    }),
                ]),
            ])
            repair = ModelPlan(task="repair", patches=[ModelPlanPatch(
                path="app.py", search_block="VALUE = 1\n", replace_block="VALUE = 2\n",
            )])
            result = run_model_task(
                "Update app.py", workspace=workspace, run_id="execution-repair", agent_mode="classic",
                provider=_SequenceProvider([initial, repair]), api_key="offline", model="offline",
                max_repair_attempts=1, execution_approval=lambda _step: True,
            )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["failed_count"], 0)
            self.assertEqual(result["checkpoint_failed_count"], 2)
            self._assert_consistent(workspace, result, 5)

    def test_provider_failure_keeps_partial_execution_receipts(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = self._workspace(root)
            initial = ModelPlan(task="partial execution", assets=[
                ModelPlanAsset(path="app.py", content="VALUE = 1\n"),
                ModelPlanAsset(path="keep.txt", content="keep\n"),
            ], patches=[ModelPlanPatch(path="app.py", search_block="MISSING", replace_block="VALUE = 2")])
            result = run_model_task(
                "Update app.py", workspace=workspace, run_id="provider-failure", agent_mode="classic",
                provider=_SequenceProvider([initial, ModelProviderTimeout("offline timeout")]),
                api_key="offline", model="offline", max_repair_attempts=1,
                execution_approval=lambda _step: True,
            )
            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "model_provider_timeout")
            self._assert_consistent(workspace, result, 4)

    def test_read_only_classic_plan_does_not_erase_prior_artifact_guard(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = self._workspace(root)
            self._run(workspace, [2])
            plan = ModelPlan(task="read", execution_steps=[ModelExecutionStep(
                id="read", description="read app", tool_calls=[
                    ModelToolCall(tool_name="read_text", params={"path": "app.py"}),
                ],
            )])
            result = run_model_task(
                "Read app.py", workspace=workspace, run_id="read-only", agent_mode="classic",
                provider=_SequenceProvider([plan]), api_key="offline", model="offline",
                execution_approval=lambda _step: True,
            )
            self.assertEqual(result["status"], "completed")
            code, inspected = inspect_run(workspace, result["run_id"])
            self.assertEqual(code, 0, inspected)
            self.assertFalse(result.get("final_artifact_receipts"))
            (workspace / "app.py").write_text("tampered\n")
            self.assertEqual(ledger_matches_workspace(workspace), "asset_hash_mismatch")


if __name__ == "__main__":
    unittest.main()

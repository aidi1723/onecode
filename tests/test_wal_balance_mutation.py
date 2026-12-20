"""Empty mutation evidence stays valid across real WAL writer/reader boundaries."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.checkpoint import global_wal_entry
from onecode.kernel.context import create_context
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.model_provider import ModelExecutionStep, ModelPlan, ModelToolCall
from onecode.kernel.resumption import load_resume_state
from onecode.kernel.run_inspection import inspect_run, ledger_matches_workspace, list_runs
from onecode.kernel.runner import balance_mutation_summary, run_task
from onecode.kernel.wal import (
    decode_balance_mutation_tuple,
    read_unsafe_raw_global_wal_entries,
    read_validated_global_wal_entries,
    wal_entry_hash,
)


class _ReadOnlyProvider:
    def create_plan(self, *_args, **_kwargs):
        return ModelPlan(task="Read the existing file", execution_steps=[
            ModelExecutionStep(id="read", description="Read", tool_calls=[
                ModelToolCall(tool_name="read_text", params={"path": "ready.txt"}),
            ]),
        ])


class WalBalanceMutationTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        home = patch.dict("os.environ", {"ONECODE_HOME": str(self.root / "home")})
        home.start()
        self.addCleanup(home.stop)

    def workspace_with_empty_mutation_run(self, kind):
        workspace = self.root / kind
        workspace.mkdir()
        source = run_task("Write ready file", workspace, run_id="source", write_path="ready.txt",
                          write_content="ready\n", completed_evidence_mode="wal")
        self.assertEqual(source["status"], "completed")
        if kind == "classic_read":
            result = run_model_task(
                "Read ready.txt", workspace, run_id=kind, provider=_ReadOnlyProvider(),
                agent_mode="classic", api_key="offline", model="offline", max_repair_attempts=0,
                execution_approval=lambda _step: True,
            )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["intent_type"], "execution_plan")
        else:
            result = run_task("Stop before writing", workspace, run_id=kind, write_path="later.txt",
                              write_content="later\n", max_run_seconds=1e-12)
            self.assertEqual(result["reason"], "resource_budget_exceeded")
            self.assertFalse((workspace / "later.txt").exists())
        entries = read_unsafe_raw_global_wal_entries(workspace)
        self.assertEqual(entries[-1]["bm"], [0, 0, None, None])
        return workspace

    def test_empty_summary_writer_and_decoder_agree_without_inventing_status_codes(self):
        context = create_context(self.root / "empty", run_id="empty")
        entry = global_wal_entry(context, {"balance_mutation_summary": balance_mutation_summary([])})
        self.assertEqual(entry["bm"], [0, 0, None, None])
        self.assertEqual(decode_balance_mutation_tuple(entry["bm"]), {
            "changed_asset_count": 0,
            "total_changed_line_count": 0,
            "latest_before_status_code": None,
            "latest_after_status_code": None,
            "changed_bands": [],
        })

    def test_real_empty_mutation_runs_do_not_break_wal_inspection(self):
        for kind in ("classic_read", "early_stop"):
            with self.subTest(kind=kind):
                workspace = self.workspace_with_empty_mutation_run(kind)
                code, summary = inspect_run(workspace, "source")
                self.assertEqual(code, 0, summary)
                self.assertEqual(summary["status"], "completed")
                self.assertEqual(inspect_run(workspace, kind)[0], 0)
                self.assertIsNone(ledger_matches_workspace(workspace))
                self.assertTrue(read_validated_global_wal_entries(workspace))

    def test_real_empty_mutation_runs_do_not_break_run_listing(self):
        for kind in ("classic_read", "early_stop"):
            with self.subTest(kind=kind):
                workspace = self.workspace_with_empty_mutation_run(kind)
                summaries = list_runs(workspace)["runs"]
                self.assertEqual({item["run_id"] for item in summaries}, {"source", kind})
                self.assertNotIn("corrupt", {item["status"] for item in summaries})

    def test_real_empty_mutation_runs_do_not_break_wal_resume(self):
        for kind in ("classic_read", "early_stop"):
            with self.subTest(kind=kind):
                workspace = self.workspace_with_empty_mutation_run(kind)
                state = load_resume_state(workspace, "source")
                self.assertIn("ready.txt", state.ready_assets)
                resumed = run_task("Resume ready file", workspace, run_id="resumed", resume_from_run_id="source",
                                   write_path="ready.txt", write_content="ready\n")
                self.assertEqual(resumed["status"], "skipped")
                self.assertEqual(resumed["reason"], "resumed_asset_ready")

    def test_partial_null_and_malformed_mutations_remain_rejected(self):
        malformed = [
            [0, 0, None, 0], [0, 0, 0, None], [1, 1, None, None],
            [False, 0, None, None], [0, False, None, None],
            [0, 0, True, 0], [0, 0, 0, False], [0, 0, "0", 0],
            [0, 0, -1, 0], [0, 0, 0, 64], [-1, 0, 0, 0],
            [0, 1, 0, 0], [1, 7, 63, 31], [0, 0, None], {},
        ]
        for value in malformed:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid_global_wal_balance_mutation"):
                decode_balance_mutation_tuple(value)
        self.assertIsNone(decode_balance_mutation_tuple(None))
        self.assertEqual(decode_balance_mutation_tuple([0, 0, 63, 63])["latest_before_status_code"], 63)
        self.assertEqual(decode_balance_mutation_tuple([1, 1, 63, 31])["changed_asset_count"], 1)

    def test_writer_rejects_invalid_summary_before_it_can_poison_the_wal(self):
        context = create_context(self.root / "invalid", run_id="invalid")
        with self.assertRaisesRegex(ValueError, "invalid_global_wal_balance_mutation"):
            global_wal_entry(context, {"balance_mutation_summary": {
                "changed_asset_count": 1, "total_changed_line_count": 1,
                "latest_before_status_code": None, "latest_after_status_code": None,
            }})

    def test_inspection_and_listing_report_corrupt_mutation_instead_of_raising(self):
        workspace = self.root / "corrupt"
        workspace.mkdir()
        run_task("Write file", workspace, run_id="source", write_path="ready.txt",
                 write_content="ready\n", completed_evidence_mode="wal")
        entry = read_unsafe_raw_global_wal_entries(workspace)[-1]
        entry["bm"] = [0, 0, None, 63]
        entry["hash"] = wal_entry_hash(entry)
        (workspace / ".onecode/global-ledger.jsonl").write_text(json.dumps(entry) + "\n")
        code, summary = inspect_run(workspace, "source")
        self.assertEqual(code, 1)
        self.assertEqual(summary["corrupt_reason"], "invalid_global_wal_balance_mutation")
        self.assertEqual(list_runs(workspace)["runs"][0]["corrupt_reason"], "invalid_global_wal_balance_mutation")
        self.assertEqual(ledger_matches_workspace(workspace), "invalid_global_wal_balance_mutation")

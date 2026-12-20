import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.checkpoint import append_global_wal_entry
from onecode.kernel.context import create_context
from onecode.kernel.run_inspection import inspect_run
from onecode.kernel.runner import run_task


class InspectPartialArtifactsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        environment = patch.dict(os.environ, {"ONECODE_HOME": str(self.root / "settings")})
        environment.start()
        self.addCleanup(environment.stop)

    def _assert_partial_full_evidence_is_corrupt(self, missing_name):
        for keep_full_wal in (False, True):
            with self.subTest(keep_full_wal=keep_full_wal):
                workspace = self.root / str(keep_full_wal)
                result = run_task(
                    "write receipt fixture", workspace, run_id="partial", write_path="asset.txt",
                    write_content="written", completed_evidence_mode="full",
                )
                self.assertEqual(result["status"], "completed")
                missing_path = Path(result[f"{missing_name}_path"])
                missing_path.unlink()
                if not keep_full_wal:
                    (workspace / ".onecode/global-ledger.jsonl").unlink()
                code, inspected = inspect_run(workspace, "partial")
                self.assertEqual(code, 1)
                self.assertEqual(inspected["status"], "corrupt")
                self.assertEqual(inspected["corrupt_reason"], f"missing_{missing_name}")
                self.assertEqual(inspected["corrupt_path"], str(missing_path))

    def test_manifest_without_ledger_is_corrupt(self):
        self._assert_partial_full_evidence_is_corrupt("ledger")

    def test_ledger_without_manifest_is_corrupt(self):
        self._assert_partial_full_evidence_is_corrupt("manifest")

    def test_absent_run_remains_missing(self):
        code, inspected = inspect_run(self.root, "absent")
        self.assertEqual((code, inspected["status"]), (1, "missing"))

    def test_valid_wal_mode_still_supports_one_partial_full_evidence_file(self):
        for present_name in ("manifest", "ledger"):
            with self.subTest(present_name=present_name):
                workspace = self.root / present_name
                context = create_context(workspace, run_id="wal-backed")
                append_global_wal_entry(context, {
                    "run_id": context.run_id, "evidence_mode": "wal", "status": "completed",
                    "reason": None, "partial": False, "requested_count": 1, "completed_count": 1,
                    "skipped_count": 0, "failed_count": 0,
                })
                context.evidence_root.mkdir(parents=True, exist_ok=True)
                (context.evidence_root / f"{present_name}.json").write_text(
                    json.dumps({"status": "completed"}), encoding="utf-8",
                )
                code, inspected = inspect_run(workspace, context.run_id)
                self.assertEqual((code, inspected["status"]), (0, "completed"))
                self.assertEqual(inspected["evidence_mode"], "wal")


if __name__ == "__main__":
    unittest.main()

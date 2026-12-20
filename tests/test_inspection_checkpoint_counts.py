import copy
import tempfile
import unittest
from pathlib import Path

from onecode.kernel.inspection import LEDGER_COUNT_FIELDS
from onecode.kernel.run_inspection import validate_run_documents
from onecode.kernel.runner import run_task
from onecode.kernel.inspection import read_json


class InspectionCheckpointCountTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        first = run_task("two writes", self.workspace, run_id="counts", write_texts=["a.txt=a", "b.txt=b"],
                         completed_evidence_mode="full")
        self.manifest_path = Path(first["manifest_path"])
        self.ledger_path = Path(first["ledger_path"])
        self.manifest = read_json(self.manifest_path)[0]
        self.ledger = read_json(self.ledger_path)[0]
        self.ledger.update(requested_count=1, completed_count=1, skipped_count=0, failed_count=0,
                           checkpoint_count=2, checkpoint_completed_count=2,
                           checkpoint_skipped_count=0, checkpoint_failed_count=0)

    def validate(self, ledger):
        return validate_run_documents("counts", self.manifest, ledger, self.manifest_path, self.ledger_path)[2]

    def test_classic_current_counts_can_differ_from_strict_checkpoint_history(self):
        self.assertIsNone(self.validate(self.ledger))

    def test_classic_count_mode_does_not_invent_execution_step_projection(self):
        ledger = {**self.ledger, "intent_type": "execution_plan", "checkpoint_count_mode": "classic"}
        self.assertIsNone(self.validate(ledger))
        ledger["checkpoint_failed_count"] = 1
        self.assertEqual(self.validate(ledger)["corrupt_reason"], "checkpoint_count_mismatch")

    def test_execution_plan_without_classic_marker_keeps_step_projection_checks(self):
        ledger = {**self.ledger, "intent_type": "execution_plan", "final_artifact_receipts": True}
        self.assertEqual(self.validate(ledger)["corrupt_reason"], "execution_step_count_mismatch")

    def test_invalid_count_mode_cannot_disable_execution_step_validation(self):
        for mode in (True, [], "unknown", None):
            with self.subTest(mode=mode):
                ledger = {**self.ledger, "intent_type": "execution_plan", "checkpoint_count_mode": mode}
                self.assertEqual(self.validate(ledger)["corrupt_reason"], "invalid_checkpoint_count_mode")

    def test_each_explicit_checkpoint_count_is_checked_against_manifest(self):
        for key in ("checkpoint_count", "checkpoint_completed_count", "checkpoint_skipped_count", "checkpoint_failed_count"):
            with self.subTest(key=key):
                ledger = copy.deepcopy(self.ledger)
                ledger[key] += 1
                error = self.validate(ledger)
                self.assertIsNotNone(error)
                self.assertEqual(error["corrupt_reason"], "checkpoint_count_mismatch")

    def test_partial_invalid_or_boolean_checkpoint_counts_remain_corrupt(self):
        for key in ("checkpoint_count", "checkpoint_completed_count", "checkpoint_skipped_count", "checkpoint_failed_count"):
            for value in (None, True, -1):
                with self.subTest(key=key, value=value):
                    ledger = copy.deepcopy(self.ledger)
                    ledger[key] = value
                    self.assertIsNotNone(self.validate(ledger))
        for key in LEDGER_COUNT_FIELDS:
            ledger = copy.deepcopy(self.ledger)
            ledger.pop(key)
            self.assertIsNotNone(self.validate(ledger))


if __name__ == "__main__":
    unittest.main()

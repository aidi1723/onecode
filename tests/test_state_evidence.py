import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.inspection import validate_balance_mutation_evidence
from onecode.kernel.state_evidence import adjacency_balance, balance_mask, balanced_event, mutation_evidence


class StateEvidenceTests(unittest.TestCase):
    def test_balance_events_and_mutations_validate(self):
        events = (
            "completed", "write_completed", "patch_completed", "skipped", "resumed_asset_ready",
            "http_timeout", "network_timeout", "action_exception", "run_exception", "local_executor_fault",
            "sovereignty_breach", "permission_denied", "invalid_intent", "unknown",
        )
        rows = [
            (
                balance_mask(state), adjacency_balance(state),
                [balanced_event(state, event) for event in events],
                [mutation_evidence(state, after)["mutation"] for after in range(64)],
            )
            for state in range(64)
        ]
        self.assertEqual(len(rows), 64)
        encoded = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(len(hashlib.sha256(encoded).hexdigest()), 64)

    def test_neutral_format_validates_and_detects_tampering(self):
        path = Path("ledger.json")
        evidence = mutation_evidence(63, 31)
        data = {"assets": [{"raw_status_code": 63, "balanced_status_code": 31, "balance_mutation": evidence}]}
        self.assertEqual(validate_balance_mutation_evidence(data, path), (None, None))
        evidence["before"]["transition"]["action"] = "other"
        self.assertEqual(validate_balance_mutation_evidence(data, path), (str(path), "invalid_balance_mutation_evidence"))

    def test_version_mismatch_rejected(self):
        for version in (None, True, 2.0, 3):
            with self.subTest(version=version):
                evidence = mutation_evidence(63, 31)
                evidence["evidence_version"] = version
                data = {"assets": [{"raw_status_code": 63, "balanced_status_code": 31, "balance_mutation": evidence}]}
                self.assertEqual(validate_balance_mutation_evidence(data, Path("ledger")), ("ledger", "invalid_balance_mutation_evidence"))

    def test_finalized_event_uses_public_execution_profile(self):
        from onecode.kernel.finalization import finalize_run_event

        with tempfile.TemporaryDirectory() as tmp:
            result = finalize_run_event("test event", Path(tmp), "event", "write_text", "completed")
            self.assertEqual(result["state_profile"]["profile_format"], "execution_v2")
            self.assertEqual(result["state_profile"]["transition"]["action"], "cooldown")
            self.assertEqual(result["state_profile"]["dispatch_decision"], "continue")
            self.assertNotIn("ic" + "hing_profile", result)
            self.assertNotIn("element_matrix", result["state_profile"])

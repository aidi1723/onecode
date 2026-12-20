import tempfile
import unittest
from pathlib import Path

from onecode.kernel.checkpoint import global_wal_entry
from onecode.kernel.context import create_context


class TerminalWalProjectionTests(unittest.TestCase):
    def test_terminal_verdict_and_rollback_survive_wal_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = create_context(Path(tmp), run_id="terminal")
            evidence = {
                "agent_mode": "terminal", "verifier_passed": False, "sandbox_denied": False,
                "delivery_status": "blocked", "next_action": "repair",
                "completion_state_code": 40,
            }
            result = {"run_id": "terminal", "status": "halted", "evidence_mode": "wal",
                      "agent_mode": "terminal", "terminal_evidence": evidence,
                      "rollback": {"rolled_back": True}}
            entry = global_wal_entry(context, result)
            self.assertEqual(entry.get("te"), evidence)
            self.assertEqual(entry.get("rb"), result["rollback"])

    def test_unrelated_run_cannot_attach_terminal_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = create_context(Path(tmp), run_id="classic")
            entry = global_wal_entry(context, {"run_id": "classic", "status": "completed",
                                              "terminal_evidence": {"verifier_passed": True}})
            self.assertNotIn("te", entry)

    def test_raw_pass_cannot_override_goal_and_malformed_mismatches_remain_corrupt(self):
        from onecode.kernel.run_inspection import _terminal_wal_fields

        evidence = {'agent_mode': 'terminal', 'verifier_passed': False, 'sandbox_denied': False,
                    'delivery_status': 'blocked', 'next_action': 'resume', 'completion_state_code': 40}
        entry = {'te': evidence, 'st': 'halted', 'pc': True, 'rc': 1, 'cc': 0, 'sc': 0, 'fc': 1,
                 'vr': [{'id': 'target', 'status': 'passed', 'exit_code': 0, 'required': True}]}
        self.assertFalse(_terminal_wal_fields(entry)['verifier_passed'])
        invalid = [
            {**entry, 'vr': [{'status': 'passed', 'exit_code': 0}]},
            {**entry, 'vr': [{'id': 'target', 'status': 'passed', 'exit_code': None}]},
            {**entry, 'vr': [{'id': 'target', 'status': 'passed', 'exit_code': False}]},
            {**entry, 'vr': [{'id': 'target', 'status': 'passed', 'exit_code': 1}]},
            {**entry, 'te': {**evidence, 'verifier_passed': True},
             'vr': [{'id': 'target', 'status': 'failed', 'exit_code': 1}]},
            {**entry, 'st': 'completed', 'pc': False, 'cc': 1, 'fc': 0,
             'te': {**evidence, 'delivery_status': 'unverified', 'next_action': 'verify', 'completion_state_code': 64}},
        ]
        for malformed in invalid:
            with self.subTest(entry=malformed), self.assertRaisesRegex(ValueError, 'terminal_wal_verification_mismatch'):
                _terminal_wal_fields(malformed)

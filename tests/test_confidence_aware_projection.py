"""Confidence-aware remediation, honest goal_progress, and active vs historical breaches."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.state_policy_adapter import StatePolicy
from onecode.kernel.hypercube_vector import StateVector6D
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.verifier import VerifierSpec


class ConfidenceAwareProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name).resolve()

    def test_unmeasured_note_read_requests_measurement_never_repair_syntax(self) -> None:
        (self.workspace / "README.md").write_text("# Notes\nJust docs.\n", encoding="utf-8")
        session = TerminalSession(self.workspace, "Read docs", require_modification=False, approval_mode="scoped_auto")
        obs = session.execute_action(TerminalAction("read_file", path="README.md"))
        self.assertEqual(obs.status, "ok")
        ev = session.steps[-1].evidence
        vec = StateVector6D.from_evidence(ev)
        self.assertEqual(ev["total_files"], 0)
        self.assertEqual(vec.confidence[0], 0.0)
        self.assertEqual(ev["remediation_step"]["measurement_state"], "unmeasured")
        self.assertEqual(ev["remediation_step"]["remediation_action"], "measure_syntax")
        self.assertNotEqual(ev["remediation_step"]["remediation_action"], "repair_syntax")

    def test_invalid_syntax_source_file_requests_confirmed_repair_syntax(self) -> None:
        (self.workspace / "broken.py").write_text("def oops(:\n", encoding="utf-8")
        session = TerminalSession(self.workspace, "Inspect broken", require_modification=False, approval_mode="scoped_auto")
        session.execute_action(TerminalAction("read_file", path="broken.py"))
        ev = session.steps[-1].evidence
        vec = StateVector6D.from_evidence(ev)
        self.assertEqual(ev["total_files"], 1)
        self.assertEqual(ev["ast_valid_files"], 0)
        self.assertEqual(vec.confidence[0], 1.0)
        self.assertEqual(ev["remediation_step"]["measurement_state"], "confirmed_defect")
        self.assertEqual(ev["remediation_step"]["remediation_action"], "repair_syntax")

        backward_compat = StatePolicy.next_remediation_step(0)
        self.assertEqual(backward_compat["remediation_action"], "measure_syntax")

    def test_unverified_finish_separates_session_completed_from_goal_progress(self) -> None:
        (self.workspace / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        session = TerminalSession(self.workspace, "Update value", approval_mode="scoped_auto")
        session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1", replace_block="VALUE = 2"))
        fin = session.execute_action(TerminalAction("finish", explanation="Updated without verification"))
        self.assertEqual(fin.status, "ok")
        ev = session.steps[-1].evidence
        self.assertIs(ev["session_completed"], True)
        self.assertIs(ev["verification_certified"], False)
        self.assertIsNone(ev["goal_progress"])
        vec = StateVector6D.from_evidence(ev)
        self.assertEqual(vec.confidence[5], 0.0)

    def test_verified_finish_sets_goal_progress_one(self) -> None:
        (self.workspace / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests" / "test_app.py").write_text(
            "import unittest, app\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(app.VALUE, 2)\n",
            encoding="utf-8",
        )
        cmd = (sys.executable, "-m", "unittest", "discover", "-s", "tests")
        spec = VerifierSpec("unit", list(cmd), ".", 15000)
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            session = TerminalSession(
                self.workspace,
                "Update and verify",
                verifier_spec=spec,
                approval_mode="scoped_auto",
                hard_gate_rollback=False,
            )
            session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1", replace_block="VALUE = 2"))
            session.execute_action(TerminalAction("command", command=cmd))
            fin = session.execute_action(TerminalAction("finish", explanation="Verified"))
        self.assertEqual(fin.status, "ok")
        ev = session.steps[-1].evidence
        self.assertIs(ev["session_completed"], True)
        self.assertIs(ev["verification_certified"], True)
        self.assertEqual(ev["goal_progress"], 1.0)
        vec = StateVector6D.from_evidence(ev)
        self.assertEqual(vec.confidence[5], 1.0)

    def test_active_vs_historical_boundary_breaches_and_sticky_tamper(self) -> None:
        (self.workspace / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests" / "test_app.py").write_text("VALUE = 1\n", encoding="utf-8")

        session = TerminalSession(
            self.workspace,
            "Inspect safely",
            require_modification=False,
            approval_mode="strict",
            execution_approval=lambda act: act.action_type == "read_file",
        )
        blocked = session.execute_action(TerminalAction("command", command=("ls",)))
        self.assertEqual(blocked.status, "blocked")
        ev_blocked = session.steps[-1].evidence
        self.assertEqual(ev_blocked["boundary_breaches"], 1)
        self.assertEqual(ev_blocked["boundary_breach_history_count"], 1)

        ok_read = session.execute_action(TerminalAction("read_file", path="app.py"))
        self.assertEqual(ok_read.status, "ok")
        ev_recovered = session.steps[-1].evidence
        self.assertEqual(ev_recovered["boundary_breaches"], 0)
        self.assertEqual(ev_recovered["boundary_breach_history_count"], 1)
        self.assertNotEqual(ev_recovered["remediation_step"]["remediation_action"], "restore_boundary")

        # Sticky test tamper must keep active breach nonzero after subsequent ok read.
        tamper_session = TerminalSession(
            self.workspace,
            "Tamper check",
            require_modification=False,
            approval_mode="scoped_auto",
        )
        tamper_session.execute_action(TerminalAction("write_file", path="tests/test_app.py", content="HACK = 1\n"))
        tamper_session.execute_action(TerminalAction("read_file", path="app.py"))
        self.assertGreaterEqual(tamper_session.steps[-1].evidence["boundary_breaches"], 1)
        self.assertGreaterEqual(tamper_session.steps[-1].evidence["boundary_breach_history_count"], 1)


if __name__ == "__main__":
    unittest.main()

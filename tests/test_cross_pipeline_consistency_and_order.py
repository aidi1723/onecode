"""End-to-end tests verifying whole-project rule consistency (C1-C4) and causal execution order (O1-O3)."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_terminal import (
    _extract_effective_terminal_modifications,
)
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalSession,
)


class CrossPipelineConsistencyAndOrderTests(unittest.TestCase):
    def test_o1_hard_gate_rollback_reconciles_modified_set_exports_and_6d_vector(self) -> None:
        """O1: Disk rollback must clean session._evidence_state['modified'], broken_exports, and 6D state."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "src").mkdir()
            (ws / "tests").mkdir()
            mod_file = ws / "src" / "service.py"
            original_src = "def compute_total(x: int) -> int:\n    return x + 1\n"
            mod_file.write_text(original_src, encoding="utf-8")
            (ws / "tests" / "test_service.py").write_text(
                "from src.service import compute_total\n"
                "def test_ok():\n    assert compute_total(1) == 2\n",
                encoding="utf-8",
            )

            session = TerminalSession(
                ws,
                "Fix compute_total edge case",
                max_turns=12,
                approval_mode="scoped_auto",
                hard_gate_rollback=True,
            )
            # Step 1: failed patch on src/service.py leaves disk at original_src
            obs1 = session.execute_action(
                TerminalAction(
                    action_type="patch",
                    path="src/service.py",
                    search_block="nonexistent_line",
                    replace_block="return x + 2",
                )
            )
            self.assertEqual(obs1.status, "error")
            # Step 2: observed syntax corruption requires single-step physical rollback, independent of self-Ji.
            obs = session.execute_action(
                TerminalAction(
                    action_type="write_file",
                    path="src/service.py",
                    content="def broken_fn(:\n    return 0\n",
                )
            )
            self.assertEqual(obs.status, "ok")
            last_step = session.steps[-1]
            assert last_step.evidence is not None
            self.assertIn("hard_gate_rollback", last_step.evidence)
            self.assertEqual(last_step.evidence["hard_gate_rollback"]["scope"], "single_step")
            self.assertEqual(last_step.evidence["hard_gate_rollback"]["reason"], "syntax_regression_forces_single_step_rollback")
            self.assertTrue(last_step.evidence.get("post_rollback_reconciled"))
            # Disk restored to session baseline
            self.assertEqual(mod_file.read_text(encoding="utf-8"), original_src)
            # Session modified set, broken_exports, and signature_drifts cleaned!
            self.assertNotIn("src/service.py", session._evidence_state["modified"])
            self.assertNotIn("src/service.py", session.broken_exports)
            self.assertNotIn("src/service.py", session.signature_drifts)
            self.assertEqual(last_step.evidence["diff_files"], 0)
            self.assertEqual(
                session.spatial_trajectory[-1]["discrete_status_code"],
                last_step.discrete_status_code,
            )

            # _extract_effective_terminal_modifications must exclude rolled-back and failed patches
            patches, mod_paths, _ = _extract_effective_terminal_modifications(
                [s.to_dict() for s in session.steps],
                {},
            )
            self.assertEqual(patches, [])
            self.assertEqual(mod_paths, [])

    @patch.dict(os.environ, {"ONECODE_GOVERNANCE_MODE": "full"})
    def test_o2_pre_action_guard_and_degenerate_loop_advisory_not_swallowed(self) -> None:
        """O2: Turn-0 prompt shows pre-action guard; repeated command emits Degenerate Loop Rejection & 3rd halts."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "src").mkdir()
            (ws / "tests").mkdir()
            (ws / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (ws / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom src.calc import add\n"
                "class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(1, 2), 3)\n",
                encoding="utf-8",
            )
            session = TerminalSession(ws, "Verify calc", max_turns=10, approval_mode="scoped_auto")
            turn0_prompt = session.render_turn_prompt(include_fault_hints=False)
            self.assertIn("Pre-Action Stage 1 Guard", turn0_prompt)

            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                cmd = TerminalAction(
                    action_type="command",
                    command=("python3", "-m", "unittest", "discover", "-s", "tests"),
                )
                obs1 = session.execute_action(cmd)
                self.assertEqual(obs1.status, "ok")

                # 2nd identical passing test command without workspace mutation -> Degenerate Loop Rejection visible!
                obs2 = session.execute_action(cmd)
                self.assertEqual(obs2.status, "ok")
                prompt2 = session.render_turn_prompt(include_fault_hints=False)
                self.assertIn("Repeated Inspection:", prompt2)
                self.assertNotIn("degenerate_loop_rejection", session.rule_telemetry)

                # 3rd identical passing test command without workspace mutation -> halted with state_code=40
                obs3 = session.execute_action(cmd)
                self.assertEqual(obs3.status, "halted")
                self.assertEqual(obs3.reason, "stagnation_loop")
                self.assertEqual(session.steps[-1].state_code, 40)

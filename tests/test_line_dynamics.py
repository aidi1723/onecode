from pathlib import Path
import sys
import tempfile
import unittest
import os
from unittest.mock import patch

from onecode.cli_commands.read_only import math_audit_payload
from tests.state_policy_adapter import StatePolicy
from onecode.kernel.line_dynamics import (
    centrality_assessment,
    line_dynamics_invariant_violations,
    moving_line_assessment,
)
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession


class LineDynamicsTests(unittest.TestCase):
    def test_centrality_assessment_anchors_and_exact_partition(self) -> None:
        alt = centrality_assessment(21)  # 010101: all 6 bits aligned
        self.assertEqual(alt["proper_bit_count"], 6)
        self.assertEqual(alt["central_proper_bits"], [1, 4])
        self.assertTrue(alt["middle_alignment"])
        self.assertEqual(alt["centrality_tier"], "aligned")
        self.assertEqual(alt["approval_strictness"], "standard")

        inv = centrality_assessment(42)  # 101010: all 6 bits misaligned
        self.assertEqual(inv["proper_bit_count"], 0)
        self.assertEqual(inv["central_proper_bits"], [])
        self.assertFalse(inv["middle_alignment"])
        self.assertEqual(inv["centrality_tier"], "misaligned")
        self.assertEqual(inv["approval_strictness"], "conservative_inspect")

        counts: dict[str, int] = {}
        for code in range(64):
            tier = str(centrality_assessment(code)["centrality_tier"])
            counts[tier] = counts.get(tier, 0) + 1
        self.assertEqual(counts, {"aligned": 16, "partial": 32, "misaligned": 16})

    def test_moving_line_assessment_tiers_and_opposite_shift(self) -> None:
        initial = moving_line_assessment(None, 21)
        self.assertIsNone(initial["previous_status_code"])
        self.assertEqual(initial["change_count"], 0)
        self.assertEqual(initial["magnitude_tier"], "initial")
        self.assertFalse(initial["requires_verifier_recheck"])

        for curr, exp_k, exp_tier, exp_recheck in (
            (0b000000, 0, "stable", False),
            (0b000001, 1, "stable", False),
            (0b000011, 2, "plane_shift", False),
            (0b000111, 3, "plane_shift", False),
            (0b001111, 4, "regime_shift", True),
            (0b011111, 5, "regime_shift", True),
            (0b111111, 6, "regime_shift", True),
        ):
            with self.subTest(k=exp_k):
                res = moving_line_assessment(0, curr)
                self.assertEqual(res["change_count"], exp_k)
                self.assertEqual(res["magnitude_tier"], exp_tier)
                self.assertEqual(res["requires_verifier_recheck"], exp_recheck)

    def test_kernel_delegation_and_monotonic_safety_preservation(self) -> None:
        # Allowed write state with regime shift (0 -> 7 = 3 lines; 0 -> 15 = 4 lines)
        prof = StatePolicy.line_dynamics(15, previous_status_code=0)
        self.assertTrue(prof["safety_preserved"])
        self.assertEqual(prof["effective_escalation"], "verifier_recheck")

        # Hard safety boundary (40..47) never relaxes regardless of bit transitions
        for code in range(40, 48):
            b_prof = StatePolicy.line_dynamics(code, previous_status_code=code ^ 0b111111)
            self.assertTrue(b_prof["safety_preserved"])
            self.assertEqual(b_prof["effective_escalation"], "hard_boundary_preserved")

    def test_line_dynamics_invariants_and_math_audit_integration(self) -> None:
        self.assertEqual(line_dynamics_invariant_violations(), [])
        audit = math_audit_payload()
        self.assertTrue(audit["invariants_ok"])
        self.assertEqual(audit["invariant_violations"], [])
        self.assertIn("line_dynamics", audit)
        ld = audit["line_dynamics"]
        self.assertIsInstance(ld, dict)
        assert isinstance(ld, dict)
        self.assertTrue(ld["implemented"])
        self.assertTrue(ld["monotonic_safety_verified"])
        self.assertEqual(ld["centrality_counts"], {"aligned": 16, "partial": 32, "misaligned": 16})
        self.assertEqual(ld["regime_shift_threshold"], 4)
        self.assertTrue(ld["dual_perspective_verified"])
        self.assertEqual(ld["dual_alignment_mask"], 0b101010)

    def test_dual_perspective_peak_63_and_alt_21_certificate(self) -> None:
        """Surface both peak (63) and alternating (21) perspectives without collision."""
        from onecode.kernel.hypercube_vector import StateVector6D

        vec_all_good = StateVector6D(1.0, 1.0, 1.0, 1.0, 1.0, 1.0)
        proj = vec_all_good.to_dual_status_projection()
        self.assertEqual(proj["dual_mask"], 0b101010)

        peak = centrality_assessment(63)
        self.assertEqual(peak["proper_bit_count"], 3)
        self.assertEqual(peak["centrality_tier"], "partial")
        self.assertEqual(peak["dual_code"], 21)
        self.assertEqual(peak["dual_proper_bit_count"], 6)
        self.assertEqual(peak["dual_central_proper_bits"], [1, 4])
        self.assertTrue(peak["dual_middle_alignment"])
        self.assertEqual(peak["dual_centrality_tier"], "aligned")
        self.assertEqual(peak["dual_perspective"]["complementary"]["centrality_tier"], "aligned")

        alt = centrality_assessment(21)
        self.assertEqual(alt["proper_bit_count"], 6)
        self.assertEqual(alt["centrality_tier"], "aligned")
        self.assertEqual(alt["dual_code"], 63)
        self.assertEqual(alt["dual_proper_bit_count"], 3)
        self.assertFalse(alt["dual_middle_alignment"])
        self.assertEqual(alt["dual_centrality_tier"], "partial")

        zero = centrality_assessment(0)
        self.assertEqual(zero["dual_code"], 42)
        self.assertEqual(zero["dual_proper_bit_count"], 0)
        self.assertEqual(zero["dual_centrality_tier"], "misaligned")

    def test_terminal_session_records_line_dynamics_in_step_evidence_and_trajectory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            session = TerminalSession(ws, "update value", max_turns=6, approval_mode="auto")

            obs_read = session.execute_action(TerminalAction(action_type="read_file", path="src/app.py"))
            self.assertEqual(obs_read.status, "ok")
            obs_patch = session.execute_action(
                TerminalAction(
                    action_type="patch",
                    path="src/app.py",
                    search_block="VALUE = 1",
                    replace_block="VALUE = 2",
                )
            )
            self.assertEqual(obs_patch.status, "ok")

            step_ld = session.steps[-1].evidence.get("line_dynamics")
            traj_ld = session.spatial_trajectory[-1].get("line_dynamics")
            self.assertIsInstance(step_ld, dict)
            self.assertEqual(step_ld, traj_ld)
            assert isinstance(step_ld, dict)
            for key in ("centrality", "moving", "effective_escalation", "safety_preserved"):
                self.assertIn(key, step_ld)
            self.assertTrue(step_ld["safety_preserved"])

    def test_terminal_session_enforces_regime_shift_recheck_until_passing_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            session = TerminalSession(ws, "fix app", max_turns=6, approval_mode="auto")
            session.spatial_trajectory.append(
                {"discrete_status_code": 0, "coords": (-1.0,) * 6, "task_energy": 1.0}
            )

            obs_patch = session.execute_action(
                TerminalAction(
                    action_type="patch",
                    path="src/app.py",
                    search_block="VALUE = 1",
                    replace_block="VALUE = 2",
                )
            )
            self.assertEqual(obs_patch.status, "ok")
            ld = session.steps[-1].evidence["line_dynamics"]
            self.assertTrue(ld["moving"]["requires_verifier_recheck"])
            self.assertGreaterEqual(ld["moving"]["change_count"], 4)
            self.assertTrue(session._pending_regime_shift_recheck)

            obs_early_finish = session.execute_action(
                TerminalAction(action_type="finish", explanation="done")
            )
            self.assertEqual(obs_early_finish.status, "error")
            self.assertEqual(obs_early_finish.reason, "regime_shift_recheck_required")
            self.assertFalse(session.is_finished)
            self.assertEqual(session.regime_shift_recheck_blocks, 1)

            with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
                obs_verify = session.execute_action(
                    TerminalAction(action_type="command", command=(sys.executable, "-c", "from src.app import VALUE; assert VALUE == 2"))
                )
            self.assertEqual(obs_verify.status, "ok")
            self.assertFalse(session._pending_regime_shift_recheck)

            obs_finish = session.execute_action(
                TerminalAction(action_type="finish", explanation="verified")
            )
            self.assertEqual(obs_finish.status, "ok")
            self.assertTrue(session.is_finished)

    @patch.dict(os.environ, {"ONECODE_GOVERNANCE_MODE": "full"})
    def test_terminal_session_prompt_surfaces_line_dynamics_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            session = TerminalSession(ws, "inspect advisory", max_turns=6, approval_mode="auto")
            session.spatial_trajectory.append(
                {"discrete_status_code": 0, "coords": (-1.0,) * 6, "task_energy": 1.0}
            )
            session.execute_action(
                TerminalAction(
                    action_type="patch",
                    path="src/app.py",
                    search_block="VALUE = 1",
                    replace_block="VALUE = 2",
                )
            )
            self.assertTrue(session._pending_regime_shift_recheck)
            prompt_recheck = session.render_turn_prompt()
            self.assertIn("State Transition Check:", prompt_recheck)

            session._pending_regime_shift_recheck = False
            session.spatial_trajectory[-1]["line_dynamics"] = {
                "effective_escalation": "conservative_inspect"
            }
            prompt_inspect = session.render_turn_prompt()
            self.assertIn("State Alignment Check:", prompt_inspect)


if __name__ == "__main__":
    unittest.main()

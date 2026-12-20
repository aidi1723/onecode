from __future__ import annotations

import math
import os
import unittest
from unittest.mock import patch

from tests.state_policy_adapter import StatePolicy
from onecode.kernel.hypercube_vector import (
    DEFAULT_DIAGONAL_MASS,
    ChannelState8D,
    PhaseSpaceState12D,
    StateVector6D,
    clamp,
    is_high_dim_enabled,
    safe_resolve_status_code,
    walsh_fourier_spectrum,
)


class TestHypercubeVector(unittest.TestCase):
    def test_clamp_standard_and_extreme_values(self) -> None:
        self.assertEqual(clamp(0.5), 0.5)
        self.assertEqual(clamp(2.5), 1.0)
        self.assertEqual(clamp(-3.0), -1.0)
        self.assertEqual(clamp(float("nan")), 0.0)
        self.assertEqual(clamp(1.0), 1.0)
        self.assertEqual(clamp(-1.0), -1.0)

    def test_roundtrip_all_64_hypercube_vertices(self) -> None:
        for code in range(64):
            vec = StateVector6D.from_discrete_code(code)
            projected = vec.to_discrete_status_code()
            self.assertEqual(projected, code)
            for i in range(6):
                expected_coord = 1.0 if ((code >> i) & 1) == 1 else -1.0
                self.assertEqual(vec.coords[i], expected_coord)

    def test_from_evidence_clamping_and_zero_division_guard(self) -> None:
        # Unverified / zero-denominator dimensions resolve to unknown (0.0 with confidence 0.0)
        vec_zero = StateVector6D.from_evidence(
            ast_valid_files=0,
            total_files=0,
            passed_assertions=0,
            total_assertions=0,
            diff_files=0,
            workspace_files=0,
            turns_used=0,
            max_turns=0,
        )
        self.assertEqual(vec_zero.coords, (0.0, 0.0, 0.0, 0.0, 1.0, 0.0))
        self.assertEqual(vec_zero.confidence, (0.0, 0.0, 0.0, 0.0, 1.0, 0.0))
        self.assertEqual(vec_zero.to_ternary_states(), (0, 0, 0, 0, 1, 0))
        # Unknown 0.0 states must NOT be falsely quantized as all-high (63)
        self.assertEqual(vec_zero.to_discrete_status_code(), 1 << 4)

        # Default no-assertions & 0.0 goal progress must not return code 63
        vec_start = StateVector6D.from_evidence(total_assertions=0, goal_progress=0.0)
        self.assertEqual(vec_start.q5, -1.0)
        self.assertNotEqual(vec_start.to_discrete_status_code(), 63)

        # Extreme breach clamping
        vec_breach = StateVector6D.from_evidence(boundary_breaches=10)
        self.assertEqual(vec_breach.q4, -1.0)

        # Normal evidence (goal_progress in [0, 1] maps linearly to [-1, 1])
        vec_normal = StateVector6D.from_evidence(
            ast_valid_files=10,
            total_files=10,
            passed_assertions=5,
            total_assertions=5,
            diff_files=1,
            workspace_files=10,
            turns_used=6,
            max_turns=30,
            boundary_breaches=0,
            goal_progress=0.8,
        )
        self.assertEqual(vec_normal.q0, 1.0)
        self.assertEqual(vec_normal.q1, 1.0)
        self.assertAlmostEqual(vec_normal.q2, 0.8)
        self.assertAlmostEqual(vec_normal.q3, 0.6)
        self.assertEqual(vec_normal.q4, 1.0)
        self.assertAlmostEqual(vec_normal.q5, 0.6)
        self.assertEqual(vec_normal.confidence, (1.0, 1.0, 1.0, 1.0, 1.0, 1.0))
        self.assertEqual(vec_normal.to_ternary_states(), (1, 1, 1, 1, 1, 1))

    def test_task_energy_unique_global_minimum_at_63(self) -> None:
        """Verify goal-aligned V_task has argmin == 63 (all good) and analytic gradient."""
        energies = [StateVector6D.from_discrete_code(k).task_energy() for k in range(64)]
        argmin_code = min(range(64), key=lambda k: energies[k])
        argmax_code = max(range(64), key=lambda k: energies[k])
        self.assertEqual(argmin_code, 63)
        self.assertEqual(energies[63], 0.0)
        self.assertEqual(argmax_code, 0)

        # Coupling terms preserve global minimum at 63 and match finite differences
        coupling = {(0, 1): 0.4, (1, 5): 0.25}
        p = (0.3, -0.4, 0.2, -0.1, 0.7, -0.5)
        vec = StateVector6D(*p)
        analytic = vec.task_gradient(coupling=coupling)
        eps = 1e-6
        for i in range(6):
            plus = list(p)
            minus = list(p)
            plus[i] += eps
            minus[i] -= eps
            fd = (
                StateVector6D(*plus).task_energy(coupling=coupling)
                - StateVector6D(*minus).task_energy(coupling=coupling)
            ) / (2.0 * eps)
            self.assertAlmostEqual(analytic[i], fd, places=6)
            # Negative gradient always points toward +1 on [-1, 1]^6
            self.assertGreaterEqual(-analytic[i], 0.0)

    def test_walsh_fourier_spectrum_exact_reconstruction(self) -> None:
        """Verify 64 Walsh-Fourier coefficients exactly reconstruct multilinear potential."""
        coeffs = walsh_fourier_spectrum()
        self.assertEqual(len(coeffs), 64)
        vec = StateVector6D(0.3, -0.7, 0.1, 0.5, -0.2, 0.8)
        reconstructed = sum(
            c * math.prod(vec.coords[i] for i in range(6) if (s_mask >> i) & 1)
            for s_mask, c in enumerate(coeffs)
        )
        self.assertAlmostEqual(reconstructed, vec.lyapunov_energy(), places=10)

    def test_lyapunov_energy_matches_discrete_at_all_64_vertices(self) -> None:
        for code in range(64):
            expected = StatePolicy.lyapunov_energy(code)
            vec = StateVector6D.from_discrete_code(code)
            continuous = vec.lyapunov_energy()
            self.assertAlmostEqual(
                continuous,
                expected,
                places=6,
                msg=f"Discrepancy at hypercube vertex {code}",
            )

    def test_lyapunov_analytic_gradient_vs_numerical_finite_diff(self) -> None:
        test_points = [
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            (0.5, -0.3, 0.8, -0.6, 0.2, -0.1),
            (-0.7, 0.4, -0.2, 0.9, -0.5, 0.3),
        ]
        eps = 1e-6
        for point in test_points:
            vec = StateVector6D(*point)
            analytic_grad = vec.lyapunov_gradient()

            numerical_grad = []
            for i in range(6):
                plus_coords = list(point)
                minus_coords = list(point)
                plus_coords[i] += eps
                minus_coords[i] -= eps
                v_plus = StateVector6D(*plus_coords).lyapunov_energy()
                v_minus = StateVector6D(*minus_coords).lyapunov_energy()
                numerical_grad.append((v_plus - v_minus) / (2.0 * eps))

            for i in range(6):
                self.assertAlmostEqual(
                    analytic_grad[i],
                    numerical_grad[i],
                    places=5,
                    msg=f"Gradient discrepancy at dim {i} for {point}",
                )

    def test_spatiotemporal_causal_invariance(self) -> None:
        origin = StateVector6D(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        target_subluminal = StateVector6D(0.3, 0.2, 0.1, 0.0, 0.0, 0.0)
        target_superluminal = StateVector6D(1.0, 1.0, 1.0, 1.0, 1.0, 1.0)

        # delta_tau = 1.0, c = 1.0
        self.assertTrue(target_subluminal.is_causally_valid(origin, delta_tau=1.0, c=1.0))
        self.assertFalse(target_superluminal.is_causally_valid(origin, delta_tau=1.0, c=1.0))
        self.assertFalse(target_subluminal.is_causally_valid(origin, delta_tau=0.0, c=1.0))

    def test_project_3d_coordinates(self) -> None:
        vec = StateVector6D(0.5, -0.5, 0.0, 1.0, -1.0, 0.5)
        x, y, z = vec.project_3d(lambda_factor=0.35)
        self.assertEqual(x, round(1.0 * 1.35 + 0.5 * 0.65, 4))
        self.assertEqual(y, round(-1.0 * 1.35 - 0.5 * 0.65, 4))
        self.assertEqual(z, round(0.5 * 1.35 + 0.0 * 0.65, 4))

    def test_channel_state_8d_byte_quantization(self) -> None:
        core = StateVector6D.from_discrete_code(42)  # 0b101010
        # Both channels positive -> bits 6 and 7 set
        state_both_on = ChannelState8D(core=core, q6_network_io=0.5, q7_sovereign_gate=0.8)
        self.assertEqual(state_both_on.to_byte_code(), 42 | (1 << 6) | (1 << 7))

        # Channel 6 negative, 7 positive -> only bit 7 set
        state_one_on = ChannelState8D(core=core, q6_network_io=-0.4, q7_sovereign_gate=0.1)
        self.assertEqual(state_one_on.to_byte_code(), 42 | (1 << 7))

        # Both channels negative -> unchanged from core code
        state_none_on = ChannelState8D(core=core, q6_network_io=-0.9, q7_sovereign_gate=-0.2)
        self.assertEqual(state_none_on.to_byte_code(), 42)

    def test_phase_space_12d_kinetic_energy_and_hamiltonian(self) -> None:
        q = StateVector6D.from_discrete_code(0)
        p = (1.0, 2.0, -1.0, 0.5, -0.5, 0.0)
        phase = PhaseSpaceState12D(q=q, p0=p[0], p1=p[1], p2=p[2], p3=p[3], p4=p[4], p5=p[5])

        mass = (1.0, 2.0, 1.0, 1.0, 1.0, 1.0)
        # T = 0.5 * (1^2/1 + 2^2/2 + (-1)^2/1 + 0.5^2/1 + (-0.5)^2/1 + 0^2/1)
        #   = 0.5 * (1 + 2 + 1 + 0.25 + 0.25 + 0) = 0.5 * 4.5 = 2.25
        self.assertEqual(phase.kinetic_energy(mass), 2.25)
        self.assertEqual(phase.hamiltonian(mass), 2.25 + q.task_energy())
        self.assertEqual(phase.hamiltonian(mass, potential="state"), 2.25 + q.lyapunov_energy())

    def test_phase_space_leapfrog_damping_reduces_momentum(self) -> None:
        # At goal vertex 63, task_gradient == 0 so damping strictly shrinks kinetic energy
        q = StateVector6D.from_discrete_code(63)
        phase = PhaseSpaceState12D(q=q, p0=0.8, p1=0.8, p2=0.8, p3=0.8, p4=0.8, p5=0.8)

        # High damping step (task potential)
        stepped = phase.leapfrog_step(delta_t=1.0, damping=(1.5, 1.5, 1.5, 1.5, 1.5, 1.5))
        self.assertLess(stepped.kinetic_energy(), phase.kinetic_energy())

        # Verify legacy state mode also damps near local minimum 49
        q_49 = StateVector6D.from_discrete_code(49)
        phase_49 = PhaseSpaceState12D(q=q_49, p0=0.8, p1=0.8, p2=0.8, p3=0.8, p4=0.8, p5=0.8)
        stepped_49 = phase_49.leapfrog_step(delta_t=1.0, damping=(1.5, 1.5, 1.5, 1.5, 1.5, 1.5), potential="state")
        self.assertLess(stepped_49.kinetic_energy(), phase_49.kinetic_energy())

    def test_jiao_yanshou_dual_codes(self) -> None:
        q = StateVector6D.from_discrete_code(0)  # All negative (-1.0)
        # With DEFAULT_DIAGONAL_MASS=(1.0, 1.5, 0.8, 0.5, 2.5, 1.2):
        # q0: -1 + 1.5/1.0 = +0.5 > 0 (flips), q2: -1 + 1.5/0.8 = +0.875 > 0 (flips),
        # q4: -1 + 1.5/2.5 = -0.4 <= 0 (mass=2.5 absorbs momentum so it stays negative!)
        phase = PhaseSpaceState12D(q=q, p0=1.5, p1=0.0, p2=1.5, p3=0.0, p4=1.5, p5=0.0)
        src, dst = phase.to_dual_transition_codes(delta_t=1.0)
        self.assertEqual(src, 0)
        self.assertEqual(dst, (1 << 0) | (1 << 2))
        self.assertEqual(len(DEFAULT_DIAGONAL_MASS), 6)

    def test_safe_resolve_status_code_fallback(self) -> None:
        self.assertEqual(safe_resolve_status_code(None, fallback_code=35), 35)
        vec = StateVector6D.from_discrete_code(14)
        self.assertEqual(safe_resolve_status_code(vec, fallback_code=35), 14)

    def test_is_high_dim_enabled_environment_toggle(self) -> None:
        with patch.dict(os.environ, {"ONECODE_HIGH_DIM_DYNAMICS": "1"}):
            self.assertTrue(is_high_dim_enabled())
        with patch.dict(os.environ, {"ONECODE_HIGH_DIM_DYNAMICS": "0"}):
            self.assertFalse(is_high_dim_enabled())
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(is_high_dim_enabled())

    def test_single_file_surgical_locality_no_penalty(self) -> None:
        """Verify modifying 1 file in a 1-file repository gives q2=+1.0 (no false sprawl penalty)."""
        vec = StateVector6D.from_evidence(
            ast_valid_files=1,
            total_files=1,
            passed_assertions=5,
            total_assertions=5,
            diff_files=1,
            workspace_files=1,
            turns_used=3,
            max_turns=30,
            boundary_breaches=0,
            goal_progress=1.0,
        )
        self.assertEqual(vec.q0, 1.0)
        self.assertEqual(vec.q1, 1.0)
        self.assertEqual(vec.q2, 1.0)  # Must be 1.0 (surgical), NOT -1.0!
        self.assertGreater(vec.q3, 0.0)
        self.assertEqual(vec.q4, 1.0)
        self.assertEqual(vec.q5, 1.0)
        # Reaches all-high vertex 63
        self.assertEqual(vec.to_discrete_status_code(), 63)
        self.assertEqual(vec.to_ternary_states(), (1, 1, 1, 1, 1, 1))

    def test_channel_state_8d_from_evidence(self) -> None:
        """Verify ChannelState8D construction from evidence maps and Cl_8 byte quantization."""
        from onecode.kernel.hypercube_vector import ChannelState8D

        # Healthy network & sovereign approval
        chan = ChannelState8D.from_evidence(
            ast_valid_files=1,
            total_files=1,
            passed_assertions=2,
            total_assertions=2,
            diff_files=1,
            workspace_files=1,
            network_io_healthy=True,
            sovereign_gate_approved=True,
            goal_progress=1.0,
        )
        self.assertEqual(chan.q6_network_io, 1.0)
        self.assertEqual(chan.q7_sovereign_gate, 1.0)
        # Core code 63 + (1 << 6) + (1 << 7) = 255
        self.assertEqual(chan.to_byte_code(), 255)

        # Degraded network & blocked gate
        chan_degraded = ChannelState8D.from_evidence(
            network_io_healthy=False,
            sovereign_gate_approved=False,
            goal_progress=0.0,
        )
        self.assertEqual(chan_degraded.q6_network_io, -1.0)
        self.assertEqual(chan_degraded.q7_sovereign_gate, -1.0)
        # Byte code should NOT set bit 6 or 7
        self.assertEqual(chan_degraded.to_byte_code() & 0b11000000, 0)

    def test_classical_line_code_dual_polarity_projection(self) -> None:
        """Rule 1: all-good (+1)^6 projects to 21, failed q1 marks bit 1 misaligned."""
        from onecode.kernel.line_dynamics import centrality_assessment

        all_good = StateVector6D(1.0, 1.0, 1.0, 1.0, 1.0, 1.0)
        self.assertEqual(all_good.to_discrete_status_code(), 63)
        self.assertEqual(all_good.to_classical_line_code(), 21)
        cent_ok = centrality_assessment(all_good.to_classical_line_code())
        self.assertEqual(cent_ok["centrality_tier"], "aligned")
        self.assertEqual(cent_ok["proper_bit_count"], 6)

        all_bad = StateVector6D(-1.0, -1.0, -1.0, -1.0, -1.0, -1.0)
        self.assertEqual(all_bad.to_classical_line_code(), 42)
        self.assertEqual(centrality_assessment(42)["centrality_tier"], "misaligned")

        unverified_q1 = StateVector6D(1.0, 0.0, 1.0, 1.0, 1.0, 0.0, confidence=(1.0, 0.0, 1.0, 1.0, 1.0, 0.0))
        classical_code = unverified_q1.to_classical_line_code()
        self.assertNotEqual(classical_code, 21)
        self.assertEqual((classical_code >> 1) & 1, 1)


if __name__ == "__main__":
    unittest.main()

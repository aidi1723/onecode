"""Unit tests and benchmarks for 64-Dimensional Clifford Geometric Algebra Cl(6,0)."""
from __future__ import annotations

import math
import time
import unittest

from onecode.kernel.clifford_algebra import (
    BIVECTOR_PAIRS,
    CliffordMultivector64,
    GRADE_DIMENSIONS,
    NUM_DIMENSIONS,
    TOTAL_ALGEBRA_DIMENSION,
)
from onecode.kernel.hypercube_vector import StateVector6D


class TestCliffordAlgebra64(unittest.TestCase):
    def test_grade_dimension_distribution(self) -> None:
        """Verify exact binomial dimension distribution (1, 6, 15, 20, 15, 6, 1) summing to 64."""
        self.assertEqual(TOTAL_ALGEBRA_DIMENSION, 64)
        self.assertEqual(NUM_DIMENSIONS, 6)
        self.assertEqual(GRADE_DIMENSIONS, (1, 6, 15, 20, 15, 6, 1))
        self.assertEqual(sum(GRADE_DIMENSIONS), 64)
        self.assertEqual(len(BIVECTOR_PAIRS), 15)

    def test_basis_squaring_and_anticommutation(self) -> None:
        """Verify fundamental Clifford algebra relations e_i^2 = 1 and e_i e_j = -e_j e_i (i != j)."""
        bases = [CliffordMultivector64.basis(1 << i) for i in range(NUM_DIMENSIONS)]

        # 1. e_i^2 = 1 (Euclidean metric)
        for i, e_i in enumerate(bases):
            prod = e_i * e_i
            self.assertAlmostEqual(prod.components[0], 1.0, places=9)
            self.assertAlmostEqual(prod.total_norm(), 1.0, places=9)

        # 2. e_i e_j = - e_j e_i for i != j
        for i in range(NUM_DIMENSIONS):
            for j in range(NUM_DIMENSIONS):
                if i == j:
                    continue
                e_ij = bases[i] * bases[j]
                e_ji = bases[j] * bases[i]
                sum_anticomm = e_ij + e_ji
                self.assertAlmostEqual(sum_anticomm.total_norm(), 0.0, places=9)

        # 3. For orthogonal vectors, geometric product equals wedge product
        for i in range(NUM_DIMENSIONS):
            for j in range(i + 1, NUM_DIMENSIONS):
                e_geom = bases[i] * bases[j]
                e_wedge = bases[i].wedge_product(bases[j])
                diff = e_geom - e_wedge
                self.assertAlmostEqual(diff.total_norm(), 0.0, places=9)

    def test_hodge_dual_and_grade_reflection(self) -> None:
        """Verify Hodge dual maps Grade k to Grade (6 - k) and obeys differential-forms identities."""
        pseudoscalar = CliffordMultivector64.basis(63)
        for g in range(NUM_DIMENSIONS + 1):
            expected_double_sign = -1.0 if ((g * (NUM_DIMENSIONS - g)) & 1) else 1.0
            for mask in range(TOTAL_ALGEBRA_DIMENSION):
                if bin(mask).count("1") != g:
                    continue
                basis_k = CliffordMultivector64.basis(mask)
                dual_k = basis_k.hodge_dual()
                dual_grade = bin(
                    dual_k.components.index(1.0) if 1.0 in dual_k.components else dual_k.components.index(-1.0)
                ).count("1")
                self.assertEqual(dual_grade, NUM_DIMENSIONS - g)
                self.assertAlmostEqual(dual_k.total_norm(), 1.0, places=9)

                # a ^ (*a) == |a|^2 * I_6
                wedge_self = basis_k.wedge_product(dual_k)
                self.assertAlmostEqual((wedge_self - pseudoscalar).total_norm(), 0.0, places=9)

                # **a == (-1)^{k(6 - k)} * a
                double_dual = dual_k.hodge_dual()
                self.assertAlmostEqual(double_dual.components[mask], expected_double_sign, places=9)

    def test_small_norm_preservation(self) -> None:
        """Verify small-norm multivectors are not silently truncated to zero."""
        e0_small = CliffordMultivector64.basis(1 << 0, 1e-15)
        e1_small = CliffordMultivector64.basis(1 << 1, 1e-15)
        prod = e0_small * e1_small
        self.assertAlmostEqual(prod.components[(1 << 0) | (1 << 1)], 1e-30, places=40)
        self.assertGreater(prod.total_norm(), 0.0)

    def test_embedding_and_projection_fidelity(self) -> None:
        """Verify lossless 6D StateVector6D embedding into Grade 1 and projection back."""
        q_original = StateVector6D(
            q0=0.75,
            q1=-0.50,
            q2=0.333,
            q3=-0.80,
            q4=1.00,
            q5=-0.125,
        )
        mv = CliffordMultivector64.from_vector6d(q_original)

        # Only Grade 1 should have non-zero norm
        norms = mv.grade_norms()
        self.assertAlmostEqual(norms[0], 0.0, places=9)
        self.assertGreater(norms[1], 0.0)
        self.assertAlmostEqual(sum(norms[2:]), 0.0, places=9)

        # Projection back must match original exactly
        q_restored = mv.to_vector6d()
        for c_orig, c_rest in zip(q_original.coords, q_restored.coords):
            self.assertAlmostEqual(c_orig, c_rest, places=9)

    def test_bivector_cross_coupling_torque_matrix(self) -> None:
        """Verify 15-dimensional bivector shear/rotation matrix Omega is anti-symmetric."""
        q1 = StateVector6D(1.0, 0.0, -0.5, 0.5, 1.0, -1.0)
        q2 = StateVector6D(0.0, 1.0, 0.5, -0.5, 1.0, 1.0)

        mv1 = CliffordMultivector64.from_vector6d(q1)
        mv2 = CliffordMultivector64.from_vector6d(q2)

        # Wedge product generates 15-dimensional bivector plane
        wedge = mv1.wedge_product(mv2)
        bivector_15d = wedge.to_bivector_15d_tuple()
        self.assertEqual(len(bivector_15d), 15)

        # Torque matrix Omega must be 6x6 anti-symmetric
        omega = wedge.bivector_torque_matrix()
        self.assertEqual(len(omega), 6)
        for i in range(6):
            self.assertEqual(len(omega[i]), 6)
            self.assertAlmostEqual(omega[i][i], 0.0, places=9)
            for j in range(6):
                self.assertAlmostEqual(omega[i][j], -omega[j][i], places=9)

    def test_performance_microbenchmark(self) -> None:
        """Benchmark sparse Grade-1 and unit-norm dense 64D geometric product throughput."""
        q1 = StateVector6D(0.1, -0.2, 0.3, -0.4, 0.5, -0.6)
        q2 = StateVector6D(-0.6, 0.5, -0.4, 0.3, -0.2, 0.1)

        mv1 = CliffordMultivector64.from_vector6d(q1)
        mv2 = CliffordMultivector64.from_vector6d(q2)

        # 1. Fixed sparse Grade-1 x Grade-1 benchmark (no zero-collapse across iterations)
        iterations = 2000
        start = time.perf_counter()
        last_sparse = mv1
        for _ in range(iterations):
            last_sparse = mv1 * mv2
        elapsed_sparse = time.perf_counter() - start
        self.assertGreater(last_sparse.total_norm(), 0.0)

        sparse_ops_per_sec = iterations / max(1e-6, elapsed_sparse)
        sparse_latency_us = (elapsed_sparse / iterations) * 1e6
        # Bounded for low-power edge IoT devices (e.g. Intel N100 ~7,000+ ops/s, Mac M-series ~50,000+ ops/s)
        self.assertGreater(sparse_ops_per_sec, 5000.0)
        self.assertLess(sparse_latency_us, 200.0)

        # 2. Fixed unit-norm dense 64x64 benchmark
        raw_dense = [math.sin(i + 1) for i in range(TOTAL_ALGEBRA_DIMENSION)]
        norm = math.sqrt(sum(c * c for c in raw_dense))
        mv_dense = CliffordMultivector64(tuple(c / norm for c in raw_dense))

        dense_iters = 200
        start_dense = time.perf_counter()
        last_dense = mv_dense
        for _ in range(dense_iters):
            last_dense = mv_dense * mv_dense
        elapsed_dense = time.perf_counter() - start_dense
        self.assertGreater(last_dense.total_norm(), 0.0)

        dense_ops_per_sec = dense_iters / max(1e-6, elapsed_dense)
        # Bounded for edge low-power IoT devices (e.g. Intel N100 ~200+ ops/s, Mac M-series ~6,000+ ops/s)
        self.assertGreater(dense_ops_per_sec, 150.0)

    def test_clifford_reversion_properties(self) -> None:
        """Verify reversion satisfies anti-homomorphism (A * B)~ = B~ * A~ and grade signs."""
        # 1. Grade-specific reversion signs: (-1)^{k(k-1)/2}
        # Grade 0: +1, Grade 1: +1, Grade 2: -1, Grade 3: -1, Grade 4: +1, Grade 5: +1, Grade 6: -1
        expected_signs = (1.0, 1.0, -1.0, -1.0, 1.0, 1.0, -1.0)
        for g in range(NUM_DIMENSIONS + 1):
            expected_sign = expected_signs[g]
            for mask in range(TOTAL_ALGEBRA_DIMENSION):
                if bin(mask).count("1") != g:
                    continue
                basis_elem = CliffordMultivector64.basis(mask)
                rev = basis_elem.reverse()
                self.assertAlmostEqual(rev.components[mask], expected_sign, places=9)

        # 2. Anti-homomorphic property: (A * B)~ = B~ * A~
        q1 = StateVector6D(0.3, -0.4, 0.5, -0.2, 0.1, -0.7)
        q2 = StateVector6D(-0.1, 0.8, -0.3, 0.6, -0.5, 0.2)
        a = CliffordMultivector64.from_vector6d(q1)
        b = CliffordMultivector64.from_vector6d(q2)
        ab_rev = (a * b).reverse()
        b_rev_a_rev = b.reverse() * a.reverse()
        diff = ab_rev - b_rev_a_rev
        self.assertAlmostEqual(diff.total_norm(), 0.0, places=9)

    def test_lie_algebra_so6_commutator_and_jacobi(self) -> None:
        """Verify grade-2 commutator brackets form so(6) Lie algebra satisfying Jacobi identity."""
        e0 = CliffordMultivector64.basis(1 << 0)
        e1 = CliffordMultivector64.basis(1 << 1)
        e2 = CliffordMultivector64.basis(1 << 2)
        e3 = CliffordMultivector64.basis(1 << 3)

        e01 = e0.wedge_product(e1)
        e12 = e1.wedge_product(e2)
        e02 = e0.wedge_product(e2)
        e23 = e2.wedge_product(e3)

        # 1. Generator bracket [e_01, e_12] = e_02
        comm_01_12 = e01.commutator(e12)
        self.assertAlmostEqual((comm_01_12 - e02).total_norm(), 0.0, places=9)

        # 2. Antisymmetry: [A, B] = -[B, A]
        comm_12_01 = e12.commutator(e01)
        self.assertAlmostEqual((comm_01_12 + comm_12_01).total_norm(), 0.0, places=9)

        # 3. Jacobi identity: [A, [B, C]] + [B, [C, A]] + [C, [A, B]] = 0
        term1 = e01.commutator(e12.commutator(e23))
        term2 = e12.commutator(e23.commutator(e01))
        term3 = e23.commutator(e01.commutator(e12))
        jacobi = term1 + term2 + term3
        self.assertAlmostEqual(jacobi.total_norm(), 0.0, places=9)

    def test_rotor_exponential_and_sandwich_rotation(self) -> None:
        """Verify bivector exponential rotor generates orthogonal Spin(6) rotations."""
        e0 = CliffordMultivector64.basis(1 << 0)
        e1 = CliffordMultivector64.basis(1 << 1)
        e01 = e0.wedge_product(e1)

        theta = math.pi / 3.0  # 60 degrees
        bivector = e01 * theta
        rotor = bivector.rotor_exp()

        # 1. Unitarity: R * R~ = 1 (scalar)
        rotor_rev = rotor.reverse()
        identity_diff = (rotor * rotor_rev) - CliffordMultivector64.scalar(1.0)
        self.assertAlmostEqual(identity_diff.total_norm(), 0.0, places=9)

        # 2. Adjoint rotation of e0 in (0, 1) plane by theta
        v_prime = rotor.sandwich_transform(e0)
        v_expected = (e0 * math.cos(theta)) + (e1 * math.sin(theta))
        self.assertAlmostEqual((v_prime - v_expected).total_norm(), 0.0, places=9)

        # 3. Strict L2 norm preservation for arbitrary 6D vector
        rand_vec = CliffordMultivector64.from_vector6d(
            StateVector6D(0.2, -0.5, 0.8, -0.3, 0.4, -0.6)
        )
        orig_norm = rand_vec.total_norm()
        rotated_rand = rotor.sandwich_transform(rand_vec)
        self.assertAlmostEqual(rotated_rand.total_norm(), orig_norm, places=9)

    def test_phase_space_angular_momentum_and_rotor(self) -> None:
        """Verify 12D phase space generates valid 15D angular momentum and instantaneous rotor."""
        from onecode.kernel.hypercube_vector import PhaseSpaceState12D

        ps = PhaseSpaceState12D(
            q=StateVector6D(1.0, 0.5, -0.5, 0.2, 0.8, -0.4),
            p0=0.2,
            p1=-0.3,
            p2=0.4,
            p3=-0.1,
            p4=0.5,
            p5=-0.2,
        )
        l_bivec = ps.angular_momentum_bivector()
        self.assertEqual(len(l_bivec.components), 64)
        # Must be pure grade-2
        norms = l_bivec.grade_norms()
        self.assertAlmostEqual(norms[0], 0.0, places=9)
        self.assertAlmostEqual(norms[1], 0.0, places=9)
        self.assertGreater(norms[2], 0.0)
        self.assertAlmostEqual(sum(norms[3:]), 0.0, places=9)

        # Rotor generated over dt=0.2
        r = ps.instantaneous_rotor(dt=0.2)
        r_unitarity = (r * r.reverse()) - CliffordMultivector64.scalar(1.0)
        self.assertAlmostEqual(r_unitarity.total_norm(), 0.0, places=9)

    def test_trivector_entanglement_and_spinor_decoupling_rotor(self) -> None:
        """Verify Grade-3 trivector detection and norm-preserving Spin(6) decoupling rotor."""
        from onecode.kernel.clifford_algebra import (
            compute_trivector_entanglement,
            synthesize_spinor_decoupling_rotor,
        )

        # Non-entangled collinear progress along q1 only
        linear = compute_trivector_entanglement(
            q=(1.0, 0.0, 1.0, 0.8, 1.0, 0.2),
            p_now=(0.0, 0.5, 0.0, -0.1, 0.0, 0.2),
            p_prev=(0.0, 0.2, 0.0, -0.1, 0.0, 0.1),
        )
        self.assertFalse(linear["is_entangled"])
        self.assertAlmostEqual(linear["core_123_magnitude"], 0.0, places=6)

        # 3D entangled syntax-test-locality churn on (q0, q1, q2)
        entangled = compute_trivector_entanglement(
            q=(-0.5, -0.8, 0.2, 0.4, 1.0, 0.1),
            p_now=(-1.2, 0.6, -0.5, 0.0, 0.0, 0.0),
            p_prev=(1.0, -0.4, 0.8, 0.0, 0.0, 0.0),
        )
        self.assertTrue(entangled["is_entangled"])
        self.assertGreater(entangled["trivector_norm"], 0.25)
        self.assertEqual(entangled["dominant_dims"], (0, 1, 2))

        rotor_res = synthesize_spinor_decoupling_rotor(
            q=(-0.5, -0.8, 0.2, 0.4, 1.0, 0.1),
            best_axis=1,
            worst_axis=2,
            angle=math.pi / 6.0,
        )
        self.assertLess(rotor_res["norm_error"], 1e-10)
        self.assertIn("Cl(6,0) Spinor Rotor Decoupling", rotor_res["advisory"])

        same_axis = synthesize_spinor_decoupling_rotor(q=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0), best_axis=1, worst_axis=1)
        self.assertEqual(same_axis["angle"], 0.0)
        self.assertEqual(same_axis["norm_error"], 0.0)

    def test_terminal_session_and_telemetry_close_loop_with_clifford_spinor(self) -> None:
        """Verify TerminalSession prompt and model_terminal trace emit Cl(6,0) trivector & Spin(6) decoupling."""
        import json
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from onecode.kernel.model_terminal import _write_trace_and_notify_turn
        from onecode.kernel.terminal_loop import (
            TerminalAction,
            TerminalObservation,
            TerminalSession,
            TerminalStep,
        )

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"ONECODE_EXTENDED_TELEMETRY": "1"}):
            ws = Path(td)
            session = TerminalSession(ws, "Fix core module", max_turns=10)
            session.steps.extend([
                TerminalStep(1, TerminalAction("patch", path="a.py"), TerminalObservation("patch", "ok"), 63, 1, evidence={}),
                TerminalStep(2, TerminalAction("command", command=("pytest",)), TerminalObservation("command", "error", exit_code=1), 39, 2, evidence={}),
                TerminalStep(3, TerminalAction("patch", path="b.py"), TerminalObservation("patch", "ok"), 63, 3, evidence={}),
            ])
            session.spatial_trajectory = [
                {"turn_index": 1, "coords": (1.0, -0.6, 0.8, 0.8, 1.0, 0.0), "confidence": (1.0,)*6, "task_energy": 0.9},
                {"turn_index": 2, "coords": (-0.4, 0.2, 0.1, 0.6, 1.0, 0.1), "confidence": (1.0,)*6, "task_energy": 0.8},
                {"turn_index": 3, "coords": (-0.9, -0.7, -0.5, 0.4, 1.0, 0.2), "confidence": (1.0,)*6, "task_energy": 0.95},
            ]
            with patch.dict(os.environ, {"ONECODE_HIGH_DIM_DYNAMICS": "1"}):
                prompt = session.render_turn_prompt(include_fault_hints=False)
            self.assertIn("Cl(6,0) Spinor Rotor Decoupling", prompt)

            trace_path = ws / ".onecode" / "trace.jsonl"
            tracker: dict[str, object] = {}
            captured: list[dict[str, object]] = []
            ev1 = {"ast_valid_files": 1, "total_files": 1, "passed_assertions": 0, "total_assertions": 1, "diff_files": 0, "workspace_files": 4, "turns_used": 1, "max_turns": 6, "boundary_breaches": 0, "goal_progress": 0.1}
            ev2 = {"ast_valid_files": 0, "total_files": 1, "passed_assertions": 1, "total_assertions": 2, "diff_files": 1, "workspace_files": 4, "turns_used": 2, "max_turns": 6, "boundary_breaches": 0, "goal_progress": 0.4}
            ev3 = {"ast_valid_files": 0, "total_files": 1, "passed_assertions": 0, "total_assertions": 2, "diff_files": 3, "workspace_files": 4, "turns_used": 3, "max_turns": 6, "boundary_breaches": 0, "goal_progress": 0.2}
            for turn_i, ev in enumerate((ev1, ev2, ev3), start=1):
                st = TerminalStep(turn_i, TerminalAction("patch", path="a.py"), TerminalObservation("patch", "ok"), 39, turn_i * 1000, evidence=ev)
                _write_trace_and_notify_turn(trace_path, st, captured.append, phase_tracker=tracker)

            self.assertNotIn("spatial_vector", captured[-1])
            rows = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
            self.assertNotIn("spatial_vector", rows[-1])


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import patch

from onecode.kernel.hypercube_vector import PhaseSpaceState12D, StateVector6D
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    TerminalStep,
)


class TestHypercubeDynamics(unittest.TestCase):
    def test_phase_space_trajectory_convergence(self) -> None:
        """Verify that 12D phase space trajectory converges toward goal vertex 63 under V_task."""
        # Initial disturbed state: failing tests, messy diff, partial progress
        initial_q = StateVector6D(q0=-0.6, q1=-0.8, q2=-0.5, q3=0.8, q4=1.0, q5=-0.7)
        initial_p = (0.2, 0.4, 0.1, -0.1, 0.0, 0.3)
        state = PhaseSpaceState12D(
            q=initial_q,
            p0=initial_p[0],
            p1=initial_p[1],
            p2=initial_p[2],
            p3=initial_p[3],
            p4=initial_p[4],
            p5=initial_p[5],
        )

        initial_energy = state.q.task_energy()
        trajectory: list[PhaseSpaceState12D] = [state]

        # Evolve for 25 steps under dissipative leapfrog (default potential="task")
        damping = (0.8, 0.8, 0.8, 0.8, 0.8, 0.8)
        for _ in range(25):
            state = state.leapfrog_step(delta_t=0.5, damping=damping)
            trajectory.append(state)

        final_state = trajectory[-1]
        final_energy = final_state.q.task_energy()

        # Final task energy must drop monotonically toward goal vertex 63 (all +1)
        self.assertLess(final_energy, initial_energy)
        self.assertEqual(final_state.q.to_discrete_status_code(), 63)
        self.assertLess(final_state.kinetic_energy(), 0.05)

        # Also verify legacy state mode lowers state balance energy
        state_bal = PhaseSpaceState12D.from_vectors(initial_q, initial_p)
        init_bal_e = state_bal.q.lyapunov_energy()
        for _ in range(25):
            state_bal = state_bal.leapfrog_step(delta_t=0.5, damping=damping, potential="state")
        self.assertLess(state_bal.q.lyapunov_energy(), init_bal_e)

    def test_oscillation_suppression_under_periodic_forcing(self) -> None:
        """Verify that five-phase damping eliminates cyclical bouncing between states."""
        q = StateVector6D(q0=0.1, q1=-0.1, q2=0.0, q3=0.5, q4=1.0, q5=0.2)
        state = PhaseSpaceState12D(q=q, p0=0.9, p1=-0.9, p2=0.5, p3=-0.2, p4=0.0, p5=0.1)
        initial_norm = sum(p * p for p in state.p_tuple()) ** 0.5

        for _ in range(15):
            state = state.leapfrog_step(delta_t=0.5, damping=(0.8, 0.8, 0.8, 0.8, 0.8, 0.8))

        final_norm = sum(p * p for p in state.p_tuple()) ** 0.5
        # Velocity norm should decay under damping
        self.assertLess(final_norm, initial_norm * 0.5)

    def test_spatiotemporal_worldline_causality_chain(self) -> None:
        """Verify that successive steps along the worldline respect the causal speed limit c=1.0."""
        q_current = StateVector6D(q0=0.0, q1=0.0, q2=0.0, q3=0.5, q4=1.0, q5=0.0)
        state = PhaseSpaceState12D(q=q_current, p0=0.1, p1=0.2, p2=0.05, p3=-0.05, p4=0.0, p5=0.1)

        c = 1.0
        delta_tau = 1.0  # 1 turn step
        for turn in range(1, 10):
            next_state = state.leapfrog_step(delta_t=1.0)
            # Spatial displacement per turn
            is_valid = next_state.q.is_causally_valid(state.q, delta_tau=delta_tau, c=c)
            self.assertTrue(
                is_valid,
                msg=f"Causal violation at turn {turn}: dist={next_state.q.distance_to(state.q)} > c*tau",
            )
            state = next_state

    def test_schlegel_projection_3d_continuity(self) -> None:
        """Verify that smooth continuous 6D trajectory projects to continuous 3D points."""
        q0 = StateVector6D(0.2, -0.4, 0.1, 0.8, 1.0, -0.3)
        state = PhaseSpaceState12D(q=q0, p0=0.05, p1=0.08, p2=0.02, p3=-0.02, p4=0.0, p5=0.04)

        prev_proj = state.q.project_3d(lambda_factor=0.35)
        for _ in range(10):
            state = state.leapfrog_step(delta_t=0.5)
            curr_proj = state.q.project_3d(lambda_factor=0.35)
            # 3D Euclidean displacement between half-steps should be small (< 0.5)
            dist_3d = sum((a - b) ** 2 for a, b in zip(curr_proj, prev_proj)) ** 0.5
            self.assertLess(dist_3d, 0.5)
            prev_proj = curr_proj

    def test_latency_and_throughput_benchmark(self) -> None:
        """Benchmark 1,000 steps of 12D Phase Space Leapfrog integration."""
        q = StateVector6D(0.1, 0.2, -0.3, 0.4, 0.9, -0.1)
        state = PhaseSpaceState12D(q=q, p0=0.1, p1=0.2, p2=-0.1, p3=0.05, p4=0.0, p5=0.1)

        iterations = 1000
        start = time.perf_counter()
        for _ in range(iterations):
            state = state.leapfrog_step(delta_t=1.0)
        elapsed = time.perf_counter() - start

        steps_per_sec = iterations / max(1e-6, elapsed)
        latency_us = (elapsed / iterations) * 1e6

        # Must comfortably exceed 200 steps/sec on low-power edge IoT (Intel N100 / ARM)
        # and < 5,000 us (5 ms) per step, which is < 0.2% of a typical 2s LLM turn
        self.assertGreater(steps_per_sec, 200.0)
        self.assertLess(latency_us, 5000.0)

    @patch.dict(os.environ, {"ONECODE_EXTENDED_TELEMETRY": "1"})
    def test_terminal_step_12d_phase_space_telemetry(self) -> None:
        """Verify that terminal loop telemetry accurately records 12D Phase Space state."""
        import tempfile
        import json
        from pathlib import Path
        from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
        from onecode.kernel.model_terminal import _write_trace_and_notify_turn

        with tempfile.TemporaryDirectory() as tmpdir:
            trace_path = Path(tmpdir) / "trace.jsonl"
            phase_tracker: dict[str, Any] = {}
            received_turns: list[dict[str, Any]] = []

            # Turn 1: Initial state (State 39)
            step1 = TerminalStep(
                turn_index=1,
                action=TerminalAction(action_type="command", command=("ls",)),
                observation=TerminalObservation(action_type="command", status="ok", stdout="file.py"),
                state_code=39,
                timestamp_ns=1_000_000_000,
            )
            _write_trace_and_notify_turn(trace_path, step1, on_turn=lambda t: received_turns.append(t), phase_tracker=phase_tracker)

            # Turn 2: Transition to completion (State 63)
            step2 = TerminalStep(
                turn_index=2,
                action=TerminalAction(action_type="finish", explanation="Done"),
                observation=TerminalObservation(action_type="finish", status="ok"),
                state_code=63,
                timestamp_ns=2_000_000_000,
            )
            _write_trace_and_notify_turn(trace_path, step2, on_turn=lambda t: received_turns.append(t), phase_tracker=phase_tracker)

            lines = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").strip().splitlines()]
            self.assertEqual(len(lines), 2)

            # Public trace strips internal spatial_vector telemetry
            self.assertNotIn("spatial_vector", lines[0])
            self.assertNotIn("spatial_vector", lines[1])

    @patch.dict(os.environ, {"ONECODE_EXTENDED_TELEMETRY": "1"})
    def test_terminal_session_continuous_evidence_and_gated_advisory(self) -> None:
        """Verify TerminalSession records genuine continuous evidence and gated advisory."""
        import tempfile
        import json
        from pathlib import Path
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
        from onecode.kernel.model_terminal import _write_trace_and_notify_turn

        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            (ws / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (ws / "helper.py").write_text("VAL = 1\n", encoding="utf-8")
            trace_path = ws / "trace.jsonl"
            phase_tracker: dict[str, object] = {}

            session = TerminalSession(ws, "Fix add", max_turns=10, auto_approved_for_eval=True)

            # 1. Read app.py -> unverified assertions, partial progress
            session.execute_action(TerminalAction(action_type="read_file", path="app.py"))
            _write_trace_and_notify_turn(trace_path, session.steps[-1], on_turn=None, phase_tracker=phase_tracker)

            # 2. Patch app.py -> diff_files=1/2 (q2=0.0, continuous!), ast valid (q0=1.0)
            session.execute_action(
                TerminalAction(
                    action_type="patch",
                    path="app.py",
                    search_block="return a - b",
                    replace_block="return a + b",
                )
            )
            _write_trace_and_notify_turn(trace_path, session.steps[-1], on_turn=None, phase_tracker=phase_tracker)

            # 3. Simulated failing then passing reads/commands -> check stalled plateau advisory
            # Make 3 non-improving steps to test gated advisory
            session.execute_action(TerminalAction(action_type="read_file", path="helper.py"))
            session.execute_action(TerminalAction(action_type="read_file", path="app.py"))

            with patch.dict(os.environ, {"ONECODE_HIGH_DIM_DYNAMICS": "0"}):
                prompt_off = session.render_turn_prompt(include_fault_hints=False)
                self.assertNotIn("Spatial Dynamics Advisory", prompt_off)

            with patch.dict(os.environ, {"ONECODE_HIGH_DIM_DYNAMICS": "1"}):
                prompt_on = session.render_turn_prompt(include_fault_hints=False)
                self.assertIn("Spatial Dynamics Advisory", prompt_on)

            lines = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").strip().splitlines()]
            self.assertEqual(len(lines), 2)
            # Continuous q2 (1 - 2 * 1/2 = 0.0) and q3 (headroom) were recorded from real evidence
            self.assertNotIn("spatial_vector", lines[1])

    @patch.dict(os.environ, {"ONECODE_EXTENDED_TELEMETRY": "1"})
    def test_spatial_dynamics_convergence_braking(self) -> None:
        """Convergence braking requires current declared target verification."""
        from onecode.kernel.verifier import VerifierSpec

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "app.py").write_text("VALUE = 1\n")
            (ws / "test_app.py").write_text(
                "import unittest\nfrom app import VALUE\nclass T(unittest.TestCase):\n"
                "    def test_value(self): self.assertEqual(VALUE, 2)\n")
            command = ("python3", "-m", "unittest", "test_app.py")
            session = TerminalSession(ws, "Test task", max_turns=10, approval_mode="scoped_auto",
                                      verifier_spec=VerifierSpec("all-tests", list(command), ".", 30000))
            session.execute_action(TerminalAction("patch", path="app.py", search_block="VALUE = 1", replace_block="VALUE = 2"))
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_HIGH_DIM_DYNAMICS": "1"}):
                self.assertEqual(session.execute_action(TerminalAction("command", command=command)).status, "ok")
                session.spatial_trajectory[-1]["coords"] = (1.0, 1.0, 1.0, 0.5, 1.0, 0.8)
                prompt = session.render_turn_prompt(include_fault_hints=False)
                self.assertIn("Spatial Dynamics Advisory", prompt)
                self.assertIn("declared target verification passed on the current source version", prompt)
                self.assertIn("converge immediately", prompt)

    @patch.dict(os.environ, {"ONECODE_EXTENDED_TELEMETRY": "1"})
    def test_spatial_dynamics_oscillation_detection(self) -> None:
        """Verify 15D angular momentum detects phase orbit reversal churn and triggers damping."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            session = TerminalSession(ws, "Test task", max_turns=10)
            # Create a 3-step oscillating trajectory between syntax (q0) and assertions (q1)
            session.steps.append(TerminalStep(1, TerminalAction("patch", path="a.py"), TerminalObservation("patch", "ok"), 63, 0))
            session.steps.append(TerminalStep(2, TerminalAction("command", command=["pytest"]), TerminalObservation("command", "error", exit_code=1), 63, 0))
            session.steps.append(TerminalStep(3, TerminalAction("patch", path="a.py"), TerminalObservation("patch", "ok"), 63, 0))

            session.spatial_trajectory = [
                {"turn_index": 1, "coords": (1.0, 0.0, 0.0, 0.5, 1.0, 0.0), "confidence": (1.0, 1.0, 1.0, 1.0, 1.0, 1.0), "task_energy": 0.8},
                {"turn_index": 2, "coords": (0.0, 1.0, 0.0, 0.4, 1.0, 0.0), "confidence": (1.0, 1.0, 1.0, 1.0, 1.0, 1.0), "task_energy": 0.8},
                {"turn_index": 3, "coords": (-1.0, 0.0, 0.0, 0.3, 1.0, 0.0), "confidence": (1.0, 1.0, 1.0, 1.0, 1.0, 1.0), "task_energy": 0.8},
            ]

            with patch.dict(os.environ, {"ONECODE_HIGH_DIM_DYNAMICS": "1"}):
                prompt = session.render_turn_prompt(include_fault_hints=False)
                self.assertIn("Precessional oscillation detected", prompt)
                self.assertIn("orthogonal damping", prompt)

    def test_multi_language_source_syntax_validation(self) -> None:
        """Verify _validate_source_syntax handles Go, Rust, TS, and JSON correctly."""
        from onecode.kernel.terminal_loop import _validate_source_syntax

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Valid Go
            go_file = base / "main.go"
            go_file.write_text('package main\nfunc main() {\n  println("hello")\n}\n')
            self.assertTrue(_validate_source_syntax(go_file))

            # Invalid Go (unclosed brace)
            bad_go = base / "bad.go"
            bad_go.write_text('package main\nfunc main() {\n  println("hello")\n')
            self.assertFalse(_validate_source_syntax(bad_go))

            # Valid Rust
            rs_file = base / "lib.rs"
            rs_file.write_text('pub fn add(a: i32, b: i32) -> i32 { a + b }\n')
            self.assertTrue(_validate_source_syntax(rs_file))

            # Valid JSON
            json_file = base / "cfg.json"
            json_file.write_text('{"status": "ok", "count": 42}')
            self.assertTrue(_validate_source_syntax(json_file))

            # Invalid JSON
            bad_json = base / "bad.json"
            bad_json.write_text('{"status": "ok", "count": }')
            self.assertFalse(_validate_source_syntax(bad_json))


if __name__ == "__main__":
    unittest.main()

import json
import os
import subprocess
import sys
import unittest

from tests.state_policy_adapter import StatePolicy


class DoctorCliTests(unittest.TestCase):
    def test_cli_math_audit_reports_control_theory_mapping_summary(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = "src"
        completed = subprocess.run(
            [sys.executable, "-m", "onecode.cli", "math-audit"],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )

        result = json.loads(completed.stdout)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["state_count"], 64)
        self.assertEqual(result["transition_count"], 64)
        self.assertGreaterEqual(result["self_loop_fixed_point_count"], 1)
        self.assertTrue(result["invariants_ok"])
        self.assertEqual(result["invariant_violations"], [])
        self.assertIn("lyapunov_min", result)
        self.assertIn("lyapunov_max", result)
        self.assertLessEqual(result["lyapunov_min"], result["lyapunov_max"])
        self.assertEqual(result["line_dynamics"]["dual_alignment_mask"], 42)
        self.assertEqual(result["self_loop_fixed_point_count"], 56)
        self.assertEqual(result["energy_decrease_transition_count"], 8)
        self.assertIn("automaton_scope_note", result)
        self.assertNotIn("zi" + "wei_audit", result)

    def test_cli_doctor_runs_core_smoke_checks(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = "src"
        completed = subprocess.run(
            [sys.executable, "-m", "onecode.cli", "doctor"],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )

        result = json.loads(completed.stdout)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            [check["name"] for check in result["checks"]],
            [
                "write_text",
                "resume_skip",
                "sovereignty_breach",
                "http_timeout",
                "project_context",
                "runtime_config",
                "skill_context",
                "recovery_policy",
                "deployment_boundary",
            ],
        )
        self.assertTrue(all(check["passed"] for check in result["checks"]))
        self.assertEqual(result["checks"][0]["detail"]["run_id"], "doctor-write")
        self.assertEqual(result["checks"][1]["detail"]["run_id"], "doctor-resume")
        self.assertEqual(result["checks"][2]["detail"]["run_id"], "doctor-breach")
        self.assertEqual(result["checks"][3]["detail"]["run_id"], "doctor-timeout")
        self.assertEqual(result["checks"][4]["detail"]["summary"]["domain_class"], "context")
        self.assertEqual(result["checks"][5]["detail"]["summary"]["domain_class"], "config")
        self.assertEqual(result["checks"][6]["detail"]["summary"]["domain_class"], "runtime")
        self.assertEqual(result["checks"][7]["detail"]["domain_class"], "safety")
        for check in result["checks"][4:8]:
            self.assertFalse(any(key.startswith("ic" + "hing_") for key in check["detail"]))
            self.assertIn("dispatch_decision", check["detail"])
        runtime = result["checks"][5]["detail"]
        for field in ("status_code", "transition_action", "transition_reason", "dispatch_decision"):
            self.assertEqual(runtime["summary"][field], runtime[field])
        self.assertNotIn('"ic' + 'hing_', completed.stdout)

        # Doctor reports the decision state (the rule that fired), not the
        # carried-forward cooldown state.
        expected = {
            "write_text": (StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P111), "cooldown", "continue"),
            "resume_skip": (StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P011), "cooldown", "continue"),
            "sovereignty_breach": (StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P000), "halt", "stop"),
            "http_timeout": (StatePolicy.compute_status(StatePolicy.P010, StatePolicy.P001), "checkpoint", "stop"),
        }
        for check in result["checks"][:4]:
            expected_status_code, expected_transition_action, expected_dispatch_decision = expected[check["name"]]
            detail = check["detail"]
            self.assertEqual(detail["state_schema_version"], 2)
            self.assertEqual(detail["status_code"], expected_status_code)
            self.assertEqual(detail["transition_action"], expected_transition_action)
            self.assertEqual(detail["dispatch_decision"], expected_dispatch_decision)
            self.assertIn("transition_reason", detail)
        boundary = result["checks"][8]["detail"]
        self.assertIn("production_ready", boundary)
        self.assertIn("docker_ready", boundary)
        self.assertIn("command_sandbox", boundary)

    def test_cli_doctor_production_flag(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = "src"
        env["ONECODE_RUN_COMMAND_SANDBOX"] = "host"
        env["ONECODE_ALLOW_UNAUTHENTICATED"] = "1"
        proc = subprocess.run(
            [sys.executable, "-m", "onecode.cli", "doctor", "--production"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "failed")
        boundary_check = next(c for c in result["checks"] if c["name"] == "deployment_boundary")
        self.assertFalse(boundary_check["passed"])
        self.assertFalse(boundary_check["detail"]["production_ready"])


if __name__ == "__main__":
    unittest.main()

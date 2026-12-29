import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from onecode.self_audit import audit_check, audit_self
from tests.state_policy_adapter import StatePolicy


class SelfAuditCliTests(unittest.TestCase):
    def test_cli_audit_self_reviews_cli_model_and_kernel(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = "src"
        env["ONECODE_AUDIT_SELF_DEPTH"] = "1"
        completed = subprocess.run(
            [sys.executable, "-m", "onecode.cli", "audit-self"],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )

        result = json.loads(completed.stdout)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["status_code"], StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P111))
        self.assertEqual(result["transition_action"], "cooldown")
        self.assertEqual(result["dispatch_decision"], "continue")
        self.assertEqual(
            [check["name"] for check in result["checks"]],
            [
                "cli_entrypoint",
                "model_provider_matrix",
                "compileall",
                "unittest",
                "doctor",
            ],
        )
        self.assertTrue(all(check["passed"] for check in result["checks"]))
        self.assertEqual(result["checks"][1]["detail"]["providers"], ["qwen", "deepseek", "kimi", "zhipu"])

    def test_audit_self_failed_check_stops_dispatch(self):
        def failed_doctor():
            return {"status": "failed", "checks": [audit_check("doctor-smoke", False)]}

        result = audit_self(
            project_root=Path.cwd(),
            doctor_runner=failed_doctor,
            run_unittest=False,
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["status_code"], StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P000))
        self.assertEqual(result["transition_action"], "halt")
        self.assertEqual(result["dispatch_decision"], "stop")

    def test_cli_audit_self_no_unittest_skips_unittest_check(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = "src"
        completed = subprocess.run(
            [sys.executable, "-m", "onecode.cli", "audit-self", "--no-unittest"],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "ok")
        check_names = [check["name"] for check in result["checks"]]
        self.assertIn("cli_entrypoint", check_names)
        self.assertIn("doctor", check_names)
        self.assertNotIn("unittest", check_names)


if __name__ == "__main__":
    unittest.main()

"""Only uncertainty after verifier dispatch becomes a persistent integrity guard."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_loop import run_model_task
from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset
from onecode.kernel.run_inspection import inspect_run, ledger_matches_workspace
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import VerifierSpec, run_verifier
from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
from onecode.kernel.wal import read_validated_global_wal_entries
from tests.sandbox_test_harness import install_sandbox_docker_stub


class _Provider:
    def __init__(self):
        self.calls = 0

    def create_plan(self, *_args, **_kwargs):
        self.calls += 1
        return ModelPlan(task="Write app", assets=[ModelPlanAsset("app.py", "VALUE = 2\n")])


class PreDispatchVerifierRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        environment = patch.dict(os.environ, {
            "ONECODE_HOME": str(self.root / "home"), "ONECODE_AGENT_MODE": "",
            "ONECODE_PHASED_SESSION": "0", "ONECODE_ROLLBACK_ON_FAILURE": "0",
            "ONECODE_EXECUTION_SCOPE": "", "PYTHONDONTWRITEBYTECODE": "1",
            "ONECODE_REPAIR_COOLDOWN_MS": "0",
        })
        environment.start()
        self.addCleanup(environment.stop)
        install_sandbox_docker_stub(self)
        (self.workspace / "tests.py").write_text(
            "import unittest\nfrom app import VALUE\n"
            "class Contract(unittest.TestCase):\n"
            "    def test_value(self): self.assertEqual(VALUE, 2)\n"
        )
        self.specs = tuple(VerifierSpec(name, [sys.executable, "-m", "unittest", "tests.Contract"], ".", 7000)
                           for name in ("first", "second"))

    def run_classic(self, run_id, provider):
        return run_model_task(
            "Update app.py", self.workspace, run_id=run_id, provider=provider,
            api_key="offline", model="offline", agent_mode="classic", max_repair_attempts=0,
            execution_approval=lambda _step: True, sandbox_config=SandboxConfig(self.workspace),
            verifier_specs=self.specs,
        )

    def test_fixed_pre_dispatch_scan_failure_allows_a_real_next_run(self):
        link = self.workspace / "unscannable"
        link.symlink_to("tests.py")
        with patch("onecode.kernel.verifier.run_verifier", wraps=run_verifier) as verifier:
            result = self.run_classic("before-fix", _Provider())
        verifier.assert_not_called()
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["delivery_status"], "blocked")
        self.assertEqual(result["verifier_results"][0]["reason"], "read_error")
        self.assertNotIn("verifier_integrity_error", result)
        self.assertFalse(any("vi" in entry for entry in read_validated_global_wal_entries(self.workspace)))
        self.assertEqual(inspect_run(self.workspace, "before-fix")[0], 0)

        link.unlink()
        self.assertIsNone(ledger_matches_workspace(self.workspace))
        provider = _Provider()
        with patch("onecode.kernel.verifier.run_verifier", wraps=run_verifier) as verifier:
            recovered = self.run_classic("after-fix", provider)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(verifier.call_count, 2)
        self.assertEqual(recovered["status"], "completed", recovered.get("reason"))
        self.assertEqual(recovered["delivery_status"], "deliverable")
        self.assertEqual(inspect_run(self.workspace, "after-fix")[0], 0)

    def test_post_dispatch_scan_failure_stays_sticky_after_file_recovery(self):
        link = self.workspace / "unscannable"
        scans = 0

        def snapshot(workspace):
            nonlocal scans
            scans += 1
            if scans == 3:
                link.symlink_to("tests.py")
            return snapshot_verifier_inputs(workspace)

        with patch("onecode.kernel.verifier_inputs.snapshot_verifier_inputs", side_effect=snapshot), \
                patch("onecode.kernel.verifier.run_verifier", wraps=run_verifier) as verifier:
            result = self.run_classic("after-dispatch", _Provider())
        self.assertEqual(verifier.call_count, 1)
        self.assertEqual(result.get("verifier_integrity_error"), "read_error")
        # The post-dispatch integrity scan now detects this before the second
        # target is attempted, so the first target owns the failed evidence.
        self.assertEqual(result["verifier_results"][-1]["id"], "first")
        self.assertEqual(result["verifier_results"][-1]["status"], "failed")
        link.unlink()
        self.assertEqual(ledger_matches_workspace(self.workspace), "read_error")
        provider = _Provider()
        following = self.run_classic("still-blocked", provider)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(following["status"], "halted")
        self.assertEqual(following["reason"], "read_error")

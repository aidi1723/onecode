"""Human diagnostics must survive large guarded unittest receipts."""
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import (
    TAIL_LIMIT,
    VerifierSpec,
    guarded_unittest_progress,
    run_verifier,
)


class VerifierDiagnosticFeedbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        (self.workspace / "tests").mkdir()
        self.spec = VerifierSpec(
            "large-suite", [sys.executable, "-m", "unittest", "discover", "-s", "tests"], ".", 15000,
        )
        self.case_count = 96

    def write_suite(self, *, failing):
        methods = []
        for index in range(self.case_count):
            body = 'self.fail("expected edge-case mismatch")' if failing and index == 0 else "self.assertTrue(True)"
            methods.append(f"    def test_contract_behavior_{index:03d}(self):\n        {body}\n")
        (self.workspace / "tests" / "test_large.py").write_text(
            "import unittest\nclass LargeSuite(unittest.TestCase):\n" + "".join(methods), encoding="utf-8",
        )

    def run_suite(self, *, alter_stderr=None):
        captured = []

        def run_local_fixture(config, command):
            # Execute the real guarded suite; only the sandbox transport is replaced.
            completed = subprocess.run(
                [sys.executable, *command[1:]], cwd=self.workspace, capture_output=True,
                text=True, timeout=config.timeout_seconds, check=False,
            )
            if alter_stderr is not None:
                completed.stderr = alter_stderr(completed.stderr)
            captured.append(completed)
            return completed

        config = SandboxConfig(workspace=self.workspace)
        with patch("onecode.kernel.verifier.with_runnable_image", return_value=config), \
                patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), \
                patch("onecode.kernel.verifier.run_in_sandbox", side_effect=run_local_fixture):
            result = run_verifier(self.workspace, self.spec, sandbox_config=config)
        self.assertEqual(len(captured), 1)
        return result, captured[0]

    def test_large_failed_suite_keeps_traceback_summary_and_complete_evidence(self):
        self.write_suite(failing=True)
        result, completed = self.run_suite()
        cases_line = next(line for line in completed.stderr.splitlines() if line.startswith("ONECODE_UNITTEST_CASES="))
        self.assertGreater(len(cases_line.encode()), TAIL_LIMIT)
        self.assertEqual((result.status, result.exit_code), ("failed", 1))
        self.assertIn("Traceback (most recent call last):", result.stderr_tail)
        self.assertIn("AssertionError: expected edge-case mismatch", result.stderr_tail)
        self.assertIn("Ran 96 tests", result.stderr_tail)
        self.assertIn("FAILED (failures=1)", result.stderr_tail)
        self.assertNotIn("ONECODE_UNITTEST_CASES=", result.stderr_tail)
        self.assertLessEqual(len(result.stderr_tail.encode()), TAIL_LIMIT)
        self.assertEqual(guarded_unittest_progress(result.stdout_tail, result.stderr_tail, result.exit_code), (95, 96))
        self.assert_evidence_preserved(result, completed, failed=1)

    def test_large_passed_suite_keeps_summary_and_complete_evidence(self):
        self.write_suite(failing=False)
        result, completed = self.run_suite()
        self.assertEqual((result.status, result.exit_code), ("passed", 0))
        self.assertIn("Ran 96 tests", result.stderr_tail)
        self.assertIn("\nOK\n", result.stderr_tail)
        self.assertNotIn("ONECODE_UNITTEST_CASES=", result.stderr_tail)
        self.assertEqual(guarded_unittest_progress(result.stdout_tail, result.stderr_tail, result.exit_code), (96, 96))
        self.assert_evidence_preserved(result, completed, failed=0)

    def test_unparsed_case_metadata_remains_visible(self):
        self.write_suite(failing=True)
        result, completed = self.run_suite(
            alter_stderr=lambda stderr: stderr.replace('ONECODE_UNITTEST_CASES={', 'ONECODE_UNITTEST_CASES=invalid{'),
        )
        self.assertIsNone(result.verification_run)
        self.assertEqual(result.stderr_tail, completed.stderr.encode()[-TAIL_LIMIT:].decode())
        self.assertEqual(result.stderr_sha256, hashlib.sha256(completed.stderr.encode()).hexdigest())

    def assert_evidence_preserved(self, result, completed, *, failed):
        self.assertEqual(result.stdout_sha256, hashlib.sha256(completed.stdout.encode()).hexdigest())
        self.assertEqual(result.stderr_sha256, hashlib.sha256(completed.stderr.encode()).hexdigest())
        run = result.verification_run
        self.assertIsNotNone(run)
        self.assertTrue(run["completed"])
        self.assertTrue(run["trusted_runner"])
        self.assertEqual(run["evidence_origin"], "guarded_unittest_receipt")
        self.assertEqual(len(run["collected_ids"]), self.case_count)
        self.assertEqual(len(run["outcomes"]), self.case_count)
        self.assertEqual(sum(row["status"] == "failed" for row in run["outcomes"]), failed)
        self.assertEqual(sum(row["status"] == "passed" for row in run["outcomes"]), self.case_count - failed)
        self.assertIn("ONECODE_UNITTEST_COMPLETE=", result.stderr_tail)

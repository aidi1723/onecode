"""Docker provisioning faults must be classified as environment faults.

A refused bind mount means the container VM cannot see the workspace, so no
workspace code ran. Treating that as ``verifier_failed`` would blame the code
for a host configuration problem and emit the same machine codes as a real
regression (status code 40 / ``halt``).
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from onecode.kernel.execution_tools import _run_command
from tests.state_policy_adapter import StatePolicy
from onecode.kernel.sandbox import (
    SandboxConfig,
    docker_sandbox_unavailable,
)
from onecode.kernel.verifier import VerifierSpec, run_host_verifier, run_verifier

MOUNT_STDERR = (
    'docker: Error response from daemon: invalid mount config for type "bind": '
    "bind source path does not exist: /private/var/folders/xy/onecode-workspace\n"
    "Run 'docker run --help' for more information\n"
)
DAEMON_STDERR = (
    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
    "Is the docker daemon running?"
)
# Captured verbatim from `docker run --rm python:9.99-nonexistent true`.
IMAGE_MISSING_STDERR = (
    "Unable to find image 'python:9.99-nonexistent' locally\n"
    'docker: Error response from daemon: failed to resolve reference '
    '"docker.io/library/python:9.99-nonexistent": '
    "docker.io/library/python:9.99-nonexistent: not found\n"
    "\n"
    "Run 'docker run --help' for more information\n"
)
# Captured verbatim from `docker run --rm nosuchuser12345/nosuchimage:latest true`.
IMAGE_PULL_DENIED_STDERR = (
    "Unable to find image 'nosuchuser12345/nosuchimage:latest' locally\n"
    "docker: Error response from daemon: pull access denied for "
    "nosuchuser12345/nosuchimage, repository does not exist or may require 'docker login'\n"
    "\n"
    "Run 'docker run --help' for more information\n"
)


def _unittest_spec() -> VerifierSpec:
    return VerifierSpec(
        id="python-unittest",
        command=[sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=".",
        timeout_ms=5000,
    )


def _sandbox(workspace: Path) -> SandboxConfig:
    return SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none")


class ProvisionFaultDetectionTests(unittest.TestCase):
    def test_refused_bind_mount_is_a_provision_fault(self):
        self.assertTrue(docker_sandbox_unavailable(MOUNT_STDERR))

    def test_missing_daemon_is_a_provision_fault(self):
        self.assertTrue(docker_sandbox_unavailable(DAEMON_STDERR))

    def test_test_failure_output_is_not_a_provision_fault(self):
        self.assertFalse(
            docker_sandbox_unavailable(
                "FAIL: test_total (tests.test_order.OrderTests)\nAssertionError: 540.0 != 575.1\n"
            )
        )

    def test_unrelated_oci_failure_is_reported_through_the_grave_detail(self):
        # A plain non-zero unittest exit stays a workspace failure.
        self.assertFalse(docker_sandbox_unavailable("Ran 3 tests in 0.001s\n\nFAILED (failures=1)\n"))

    def test_missing_image_is_a_provision_fault(self):
        self.assertTrue(docker_sandbox_unavailable(IMAGE_MISSING_STDERR))

    def test_pull_denied_is_a_provision_fault(self):
        self.assertTrue(docker_sandbox_unavailable(IMAGE_PULL_DENIED_STDERR))

    def test_registry_manifest_unknown_is_a_provision_fault(self):
        self.assertTrue(
            docker_sandbox_unavailable(
                "docker: Error response from daemon: manifest unknown: manifest unknown.\n"
            )
        )

    def test_missing_local_image_is_a_provision_fault(self):
        self.assertTrue(
            docker_sandbox_unavailable("Error response from daemon: No such image: python:3.12-slim\n")
        )


class VerifierImageProvisionFaultTests(unittest.TestCase):
    """F8: an image the daemon cannot resolve is an environment fault."""

    def test_sandboxed_verifier_reports_unresolvable_image_as_provision_fault(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), patch(
                "onecode.kernel.verifier.run_in_sandbox",
                return_value=CompletedProcess(
                    args=["docker"], returncode=125, stdout="", stderr=IMAGE_MISSING_STDERR
                ),
            ):
                result = run_verifier(workspace, _unittest_spec(), sandbox_config=_sandbox(workspace))

        self.assertEqual(result.reason, "sandbox_required")
        self.assertEqual(result.failure_kind, "exception")
        self.assertIsNone(result.exit_code)
        self.assertIn("9.99-nonexistent", result.stderr_tail)
        transition = StatePolicy.transition(StatePolicy.classify_outcome("halted", result.reason))
        self.assertEqual(transition.action, "checkpoint")
        self.assertEqual(transition.status_code, StatePolicy.compute_status(StatePolicy.P100, StatePolicy.P000))

    def test_sandboxed_verifier_keeps_a_real_failure_when_the_image_is_fine(self):
        # Same exit family (non-zero) but nothing about provisioning: still a regression.
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), patch(
                "onecode.kernel.verifier.run_in_sandbox",
                return_value=CompletedProcess(
                    args=["docker"],
                    returncode=1,
                    stdout="",
                    stderr="FAIL: test_x\nAssertionError: 1 != 2\n",
                ),
            ):
                result = run_verifier(workspace, _unittest_spec(), sandbox_config=_sandbox(workspace))

        self.assertEqual(result.reason, "verifier_failed")


class VerifierProvisionFaultTests(unittest.TestCase):
    def test_sandboxed_verifier_reports_provision_fault_not_regression(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), patch(
                "onecode.kernel.verifier.run_in_sandbox",
                return_value=CompletedProcess(args=["docker"], returncode=125, stdout="", stderr=MOUNT_STDERR),
            ):
                result = run_verifier(workspace, _unittest_spec(), sandbox_config=_sandbox(workspace))

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.reason, "sandbox_required")
        self.assertEqual(result.failure_kind, "exception")
        transition = StatePolicy.transition(StatePolicy.classify_outcome("halted", result.reason))
        self.assertEqual(transition.action, "checkpoint")
        self.assertEqual(transition.status_code, StatePolicy.compute_status(StatePolicy.P100, StatePolicy.P000))

    def test_sandboxed_verifier_keeps_real_assertion_failures_as_regressions(self):
        assertion_stderr = (
            "FAIL: test_total (tests.test_order.OrderTests)\n"
            "AssertionError: 540.0 != 575.1\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), patch(
                "onecode.kernel.verifier.run_in_sandbox",
                return_value=CompletedProcess(
                    args=["docker"], returncode=1, stdout="", stderr=assertion_stderr
                ),
            ):
                result = run_verifier(workspace, _unittest_spec(), sandbox_config=_sandbox(workspace))

        self.assertEqual(result.reason, "verifier_failed")
        transition = StatePolicy.transition(StatePolicy.classify_outcome("halted", result.reason))
        self.assertEqual(transition.action, "halt")
        self.assertEqual(transition.status_code, 40)

    def test_container_verifier_reports_provision_fault(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            verifier = workspace / "verifier.py"
            verifier.write_text("print('{}')\n", encoding="utf-8")
            with patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), patch(
                "onecode.kernel.verifier.shutil.which", return_value="/usr/bin/docker"
            ), patch(
                "onecode.kernel.verifier.subprocess.run",
                return_value=CompletedProcess(args=["docker"], returncode=125, stdout="", stderr=MOUNT_STDERR),
            ):
                result, reward = run_host_verifier(workspace, verifier, sandbox_config=_sandbox(workspace))

        self.assertEqual(result.reason, "sandbox_required")
        self.assertEqual(reward, "ungraded")
        self.assertNotEqual(
            StatePolicy.classify_outcome("halted", result.reason),
            StatePolicy.classify_outcome("halted", "verifier_failed"),
        )


class CommandSandboxProvisionFaultTests(unittest.TestCase):
    def test_refused_mount_returns_sandbox_required(self):
        with patch("onecode.kernel.execution_tools._docker_daemon_ready", return_value=True), patch(
            "onecode.kernel.sandbox.run_in_reused_sandbox",
            return_value=CompletedProcess(args=["docker"], returncode=125, stdout="", stderr=MOUNT_STDERR),
        ), patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "auto"}, clear=True):
            code, out, err = _run_command(["echo", "hi"], Path(tempfile.gettempdir()), 10)

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(err, "sandbox_required")


if __name__ == "__main__":
    unittest.main()

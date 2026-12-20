"""One boundary decision must agree across public adapters and config consumers."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.deployment_boundary import deployment_boundary
from onecode.kernel.execution_tools import _run_command
from onecode.kernel.mcp_client import _mcp_host_execution
from onecode.kernel.mcp_server import _workspace, handle_mcp_message
from onecode.kernel.model_planning import _resolve_governance_mode, execute_model_plan
from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset
from onecode.kernel.verifier import UNITTEST_GUARD, guarded_unittest_command
from onecode.web.workspace import workspace_from_value


class FoundationBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.allowed = self.base / "allowed"
        self.outside = self.base / "outside"
        self.allowed.mkdir()
        self.outside.mkdir()
        (self.outside / "module.py").write_text("def outside_symbol():\n    return 1\n")
        (self.allowed / "module.py").write_text("def allowed_symbol():\n    return 1\n")

    def call(self, name, workspace, **arguments):
        response = handle_mcp_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": {"workspace": str(workspace), **arguments}}})
        return response["result"], json.loads(response["result"]["content"][0]["text"])

    def test_all_mcp_workspace_tools_reject_configured_outside_before_dispatch(self):
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"ONECODE_ALLOWED_WORKSPACE_ROOTS": str(self.allowed)}, clear=True))
            handlers = [stack.enter_context(patch(f"onecode.kernel.mcp_server.{name}", return_value={"status": "completed"}))
                        for name in ["_ledger", "_sandbox", "_verify", "_locate", "_audit"]]
            for name in ["onecode_ledger", "onecode_sandbox", "onecode_verify", "onecode_locate", "onecode_audit"]:
                with self.subTest(tool=name):
                    result, body = self.call(name, self.outside, symbol="outside_symbol")
                    self.assertTrue(result["isError"])
                    self.assertIn("outside allowed workspace roots", body["reason"])
            for handler in handlers:
                handler.assert_not_called()

    def test_web_and_mcp_reject_symlink_escape(self):
        link = self.allowed / "linked"
        link.symlink_to(self.outside, target_is_directory=True)
        with patch.dict(os.environ, {"ONECODE_ALLOWED_WORKSPACE_ROOTS": str(self.allowed)}, clear=True):
            for resolve in [workspace_from_value, _workspace]:
                with self.subTest(resolve=resolve.__module__):
                    with self.assertRaisesRegex(ValueError, "outside allowed workspace roots"):
                        resolve(str(link))

    def test_mcp_accepts_allowed_nested_and_second_root(self):
        nested = self.allowed / "nested"
        nested.mkdir()
        with patch.dict(os.environ, {"ONECODE_ALLOWED_WORKSPACE_ROOTS": os.pathsep.join([str(self.allowed), str(self.outside)])}, clear=True):
            self.assertEqual(_workspace(str(nested)), nested)
            result, body = self.call("onecode_locate", self.outside, symbol="outside_symbol")
            self.assertFalse(result.get("isError", False))
            self.assertEqual(body["symbol_definitions"][0]["name"], "outside_symbol")

    def test_workspace_root_fallback_applies_to_both_adapters(self):
        with patch.dict(os.environ, {"ONECODE_WORKSPACE_ROOT": str(self.allowed)}, clear=True):
            for resolve in [workspace_from_value, _workspace]:
                with self.subTest(resolve=resolve.__module__):
                    with self.assertRaisesRegex(ValueError, "outside allowed workspace roots"):
                        resolve(str(self.outside))

    def test_unconfigured_local_mcp_keeps_explicit_workspace_compatibility(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_workspace(str(self.outside)), self.outside)

    def test_shared_root_policy_is_owned_by_kernel(self):
        from onecode.kernel import path_guard
        from onecode.web import workspace
        self.assertTrue(hasattr(path_guard, "require_allowed_workspace"))
        self.assertIs(workspace.require_allowed_workspace, path_guard.require_allowed_workspace)

    def test_prompt_governance_mode_never_selects_planning_posture(self):
        for mode in ["off", "evidence", "full"]:
            with self.subTest(mode=mode), patch.dict(os.environ, {"ONECODE_GOVERNANCE_MODE": mode}, clear=True):
                self.assertEqual(_resolve_governance_mode({}), "autonomous")

    def test_planning_mode_has_its_own_validated_enum(self):
        for mode in ["autonomous", "guarded", "degraded"]:
            with self.subTest(mode=mode), patch.dict(os.environ, {"ONECODE_PLANNING_MODE": f" {mode.upper()} ", "ONECODE_GOVERNANCE_MODE": "off"}, clear=True):
                self.assertEqual(_resolve_governance_mode({}), mode)
        with patch.dict(os.environ, {"ONECODE_PLANNING_MODE": "typo"}, clear=True):
            self.assertEqual(_resolve_governance_mode({}), "autonomous")

    def test_invalid_metadata_does_not_bypass_state_derived_posture(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_resolve_governance_mode({"governance_mode": "full", "status_code": 1}), "degraded")
            self.assertEqual(_resolve_governance_mode({"runtime_profile": {"governance_mode": "off"}, "status_code": 1}), "degraded")

    def test_valid_metadata_and_state_precede_environment(self):
        with patch.dict(os.environ, {"ONECODE_PLANNING_MODE": "autonomous"}, clear=True):
            self.assertEqual(_resolve_governance_mode({"governance_mode": "guarded"}), "guarded")
            self.assertEqual(_resolve_governance_mode({"status_code": 1}), "degraded")

    def test_degraded_planning_config_blocks_full_rewrite_before_execution(self):
        target = self.allowed / "module.py"
        before = target.read_bytes()
        plan = ModelPlan(task="edit existing module", assets=[ModelPlanAsset(path="module.py", content="VALUE = 2\n")])
        with patch.dict(os.environ, {"ONECODE_PLANNING_MODE": "degraded", "ONECODE_GOVERNANCE_MODE": "off"}, clear=True):
            result = execute_model_plan(plan, self.allowed, 5, "boundary-fixture", None, {})
        self.assertEqual(result["reason"], "degraded_mode_disallows_full_file_rewrite")
        self.assertEqual(target.read_bytes(), before)

    def test_sandbox_alias_agrees_in_execution_mcp_and_doctor(self):
        with patch.dict(os.environ, {"ONECODE_COMMAND_SANDBOX": "host"}, clear=True), patch("onecode.kernel.deployment_boundary._docker_daemon_ready", return_value=False), patch("onecode.kernel.deployment_boundary.api_token", return_value=""):
            self.assertEqual(_run_command([sys.executable, "-c", "print(123)"], self.allowed, 5)[0], 0)
            self.assertTrue(_mcp_host_execution())
            self.assertEqual(deployment_boundary()["command_sandbox"], "host")
            self.assertFalse(deployment_boundary()["sandbox_effective"])

    def test_primary_sandbox_setting_precedes_alias(self):
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "docker", "ONECODE_COMMAND_SANDBOX": "host"}, clear=True), patch("onecode.kernel.deployment_boundary._docker_daemon_ready", return_value=False), patch("onecode.kernel.deployment_boundary.api_token", return_value=""):
            self.assertFalse(_mcp_host_execution())
            self.assertEqual(deployment_boundary()["command_sandbox"], "docker")
            self.assertTrue(deployment_boundary()["sandbox_effective"])

    def test_blank_primary_uses_alias_and_unknown_primary_does_not_allow_host(self):
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "", "ONECODE_COMMAND_SANDBOX": "off"}, clear=True), patch("onecode.kernel.deployment_boundary._docker_daemon_ready", return_value=False), patch("onecode.kernel.deployment_boundary.api_token", return_value=""):
            self.assertTrue(_mcp_host_execution())
            self.assertEqual(deployment_boundary()["command_sandbox"], "off")
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "typo", "ONECODE_COMMAND_SANDBOX": "host"}, clear=True), patch("onecode.kernel.deployment_boundary._docker_daemon_ready", return_value=False), patch("onecode.kernel.execution_tools._docker_daemon_ready", return_value=False), patch("onecode.kernel.deployment_boundary.api_token", return_value=""):
            self.assertFalse(_mcp_host_execution())
            self.assertEqual(deployment_boundary()["command_sandbox"], "auto")
            self.assertEqual(_run_command([sys.executable, "-c", "print(123)"], self.allowed, 5)[2], "sandbox_required")

    def test_exact_guard_runs_real_tests_without_scanning_its_implementation_as_user_code(self):
        tests = self.allowed / "tests"
        tests.mkdir()
        (tests / "test_ok.py").write_text("import unittest\nclass TestOK(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, 1)\n")
        logical = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}, clear=True):
            code, stdout, stderr = _run_command(guarded_unittest_command(logical), self.allowed, 5)
        self.assertEqual(code, 0, stderr)
        self.assertIn("Ran 1 test", stdout + stderr)
        self.assertIn("OK", stdout + stderr)

    def test_modified_guard_does_not_receive_trusted_wrapper_exception(self):
        argv = guarded_unittest_command([sys.executable, "-m", "unittest", "discover", "-s", "tests"])
        argv[argv.index(UNITTEST_GUARD)] += "\nprint('untrusted-wrapper')\n"
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}, clear=True):
            code, stdout, stderr = _run_command(argv, self.allowed, 5)
        self.assertEqual(code, 1)
        self.assertIn("control_plane_protected", stderr)
        self.assertNotIn("untrusted-wrapper", stdout)

    def test_exact_guard_still_checks_logical_test_selection_paths(self):
        for start, expected in [("../outside", "workspace_escape_denied"), ("/etc", "workspace_escape_denied"), (".git", "sensitive_read_denied")]:
            with self.subTest(start=start), patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}, clear=True):
                argv = guarded_unittest_command([sys.executable, "-m", "unittest", "discover", "-s", start])
                code, _, stderr = _run_command(argv, self.allowed, 5)
                self.assertEqual(code, 1)
                self.assertIn(expected, stderr)


if __name__ == "__main__":
    unittest.main()

"""Public phased sessions retain declared acceptance and integrity evidence."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from onecode.kernel.phased_terminal import run_phased_terminal_session
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import VerifierResult, VerifierSpec
from tests.sandbox_test_harness import install_sandbox_docker_stub


class ActionProvider:
    def __init__(self, *actions):
        self.actions = iter(actions)
        self.prompts = []

    def complete(self, prompt):
        self.prompts.append(prompt)
        return json.dumps(next(self.actions))


class PhasedExplicitVerifierTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()
        (self.workspace / "app.py").write_text("VALUE = 1\n")
        environment = patch.dict(os.environ, {
            "ONECODE_HOME": str(self.workspace / "settings"),
            "ONECODE_ADAPTIVE_TURN_BUDGET": "0",
            "ONECODE_RUN_COMMAND_SANDBOX": "host",
        })
        environment.start()
        self.addCleanup(environment.stop)
        original_run = subprocess.run
        install_sandbox_docker_stub(self)
        self.executions = []

        def run_at_declared_cwd(config, command, **kwargs):
            self.executions.append((config.workdir, config.timeout_seconds))
            relative = config.workdir.removeprefix("/workspace").lstrip("/")
            command = list(command)
            if command[0] in {"python", "python3"}:
                command[0] = sys.executable
            return original_run(command, cwd=self.workspace / relative, capture_output=True,
                                text=True, timeout=config.timeout_seconds)

        runner = patch("onecode.kernel.verifier.run_in_sandbox", side_effect=run_at_declared_cwd)
        runner.start()
        self.addCleanup(runner.stop)
        specs = []
        for name, threshold, timeout in (("first", 2, 4000), ("second", 3, 5000)):
            folder = self.workspace / name / "tests"
            folder.mkdir(parents=True)
            (folder / "test_contract.py").write_text(
                "import unittest\nfrom pathlib import Path\nclass Contract(unittest.TestCase):\n"
                f"    def test_value(self): self.assertGreaterEqual(int(Path('../app.py').read_text().split('=')[1]), {threshold})\n"
            )
            specs.append(VerifierSpec(name, [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                                      name, timeout))
        self.specs = tuple(specs)

    def test_first_prompt_declares_targets_and_phase_two_runs_all_then_recovers(self):
        provider = ActionProvider(
            {"action_type": "finish", "explanation": "Update app.py VALUE, then run both declared targets."},
            {"action_type": "write_file", "path": "app.py", "content": "VALUE = 2\n"},
            {"action_type": "finish"},
            {"action_type": "write_file", "path": "app.py", "content": "VALUE = 3\n"},
            {"action_type": "finish"},
        )
        observed = []
        execution_counts = []

        def on_step(step):
            observed.append(step)
            execution_counts.append(len(self.executions))

        result = run_phased_terminal_session(
            "Set VALUE to at least 3", self.workspace, provider, max_turns=8, plan_turns=2,
            approval_mode="scoped_auto", verifier_specs=self.specs,
            sandbox_config=SandboxConfig(self.workspace), on_step=on_step,
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(result["verifier_passed"])
        self.assertEqual((result["phase1_turns"], result["phase2_turns"]), (1, 4))
        self.assertEqual([item["id"] for item in result["verifier_results"]], ["first", "second"])
        self.assertTrue(all(item["status"] == "passed" for item in result["verifier_results"]))
        self.assertEqual([item["cwd"] for item in result["verifier_results"]], ["first", "second"])
        for spec in self.specs:
            for prompt in (provider.prompts[0], provider.prompts[1]):
                self.assertIn(spec.id, prompt)
                self.assertIn(repr(spec.command), prompt)
                self.assertIn(f"cwd={spec.cwd!r}", prompt)
                self.assertIn(str(spec.timeout_ms), prompt)
        self.assertIn("PHASE 1", provider.prompts[0])
        self.assertIn("PHASE 2", provider.prompts[1])
        self.assertIn("second: status=failed", provider.prompts[3])
        self.assertIn("FAIL", provider.prompts[3])
        self.assertEqual(execution_counts, [0, 0, 2, 2, 4])
        self.assertEqual(self.executions, [("/workspace/first", 4), ("/workspace/second", 5)] * 2)
        self.assertEqual([step.turn_index for step in observed], [1, 2, 3, 4, 5])

    def test_phase_two_verifier_integrity_error_survives_final_assembly(self):
        provider = ActionProvider(
            {"action_type": "finish", "explanation": "Run the required acceptance targets in Phase 2."},
            {"action_type": "finish"}, {"action_type": "finish"}, {"action_type": "finish"},
        )

        def mutating_verifier(workspace, spec, **kwargs):
            (workspace / "app.py").write_text("VALUE = 99\n")
            return VerifierResult(spec.id, "passed", None, None, 0, 1, "", "",
                                  cwd=spec.cwd, command=spec.command)

        with patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=mutating_verifier) as verifier:
            result = run_phased_terminal_session(
                "Check the required targets", self.workspace, provider, max_turns=4, plan_turns=2,
                require_modification=False, approval_mode="scoped_auto", verifier_specs=self.specs,
                sandbox_config=SandboxConfig(self.workspace),
            )
        self.assertEqual(verifier.call_count, 1)
        self.assertEqual(result["phase1_status"], "completed")
        self.assertEqual(result["status"], "halted")
        self.assertFalse(result["verifier_passed"])
        self.assertEqual(result["verifier_results"][0]["status"], "failed")
        self.assertEqual(result.get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(result["steps"][1]["observation"]["changed_paths"], ["app.py"])


if __name__ == "__main__":
    unittest.main()

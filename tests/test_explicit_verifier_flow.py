"""Explicit public verifier policies participate in model candidate evaluation."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.cli import main
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset, ModelPlanPatch
from onecode.kernel.run_inspection import inspect_run, ledger_matches_workspace
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import VerifierSpec
from tests.sandbox_test_harness import install_sandbox_docker_stub


class Plans:
    def __init__(self, values=(1, 2)):
        self.values = iter(values)
        self.calls = []

    def create_plan(self, task, *, planning_context=None, **kwargs):
        self.calls.append((task, planning_context))
        value = next(self.values)
        if len(self.calls) == 1:
            return ModelPlan(task="Implement value", assets=[ModelPlanAsset("app.py", f"VALUE = {value}\n")])
        return ModelPlan(task="Repair value", patches=[ModelPlanPatch("app.py", "VALUE = 1", f"VALUE = {value}")])


class ExplicitVerifierFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        environment = patch.dict(os.environ, {
            "ONECODE_HOME": str(self.root / "settings"), "ONECODE_AGENT_MODE": "",
            "ONECODE_PHASED_SESSION": "0", "ONECODE_ROLLBACK_ON_FAILURE": "0",
            "ONECODE_ADAPTIVE_TURN_BUDGET": "0", "ONECODE_EXECUTION_SCOPE": "",
            "PYTHONDONTWRITEBYTECODE": "1", "ONECODE_REPAIR_COOLDOWN_MS": "0",
        })
        environment.start()
        self.addCleanup(environment.stop)
        install_sandbox_docker_stub(self)
        (self.workspace / "tests.py").write_text(
            "import unittest\nfrom app import VALUE\n"
            "class Positive(unittest.TestCase):\n    def test_positive(self): self.assertGreater(VALUE, 0)\n"
            "class Exact(unittest.TestCase):\n    def test_exact(self): self.assertEqual(VALUE, 2)\n"
        )
        self.specs = tuple(VerifierSpec(name, [sys.executable, "-m", "unittest", f"tests.{name}"], ".", 7000)
                           for name in ("Positive", "Exact"))

    def run_classic(self, provider, *, specs=None, sandbox=True, attempts=1, run_id="explicit", **kwargs):
        return run_model_task(
            "Update app.py to satisfy the public contracts", self.workspace,
            provider=provider, api_key="offline", model="offline", agent_mode="classic", run_id=run_id,
            execution_approval=lambda step: True, max_repair_attempts=attempts,
            sandbox_config=SandboxConfig(self.workspace) if sandbox else None,
            verifier_specs=specs, **kwargs,
        )

    def test_classic_all_targets_fail_repair_then_pass_and_initial_context_lists_policy(self):
        provider = Plans()
        result = self.run_classic(provider, specs=self.specs)
        self.assertEqual(result["status"], "completed", result.get("reason"))
        self.assertEqual(result["delivery_status"], "deliverable")
        self.assertEqual(len(provider.calls), 2)
        self.assertIn("test_exact", provider.calls[1][0])
        self.assertEqual([item["id"] for item in provider.calls[0][1]["verifier_targets"]], ["Positive", "Exact"])
        self.assertEqual([(item["id"], item["status"]) for item in result["verifier_results"]],
                         [("Positive", "passed"), ("Exact", "passed")])
        self.assertTrue(all(item["required"] for item in result["verifier_results"]))
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 2\n")
        self.assertEqual(inspect_run(self.workspace, result["run_id"])[0], 0)
        self.assertIsNone(ledger_matches_workspace(self.workspace))

    def test_initial_execution_patch_mismatch_reaches_repair_even_with_verifiers(self):
        (self.workspace / 'app.py').write_text('VALUE = 1\n')
        class RepairProvider:
            def __init__(self): self.calls = 0
            def create_plan(self, task, **kwargs):
                self.calls += 1
                search = 'VALUE = nonexistent' if self.calls == 1 else 'VALUE = 1'
                return ModelPlan(task='Update app.py', patches=[ModelPlanPatch('app.py', search, 'VALUE = 2')])
        provider = RepairProvider()
        result = self.run_classic(provider, specs=self.specs, run_id='execution-repair')
        self.assertEqual(provider.calls, 2)
        self.assertEqual(result['status'], 'completed', result.get('reason'))
        self.assertEqual(result['delivery_status'], 'deliverable')
        self.assertEqual(inspect_run(self.workspace, result['run_id'])[0], 0)
        self.assertIsNone(ledger_matches_workspace(self.workspace))

    def test_cli_terminal_verifier_runs_once_for_unchanged_revision(self):
        (self.workspace / 'app.py').write_text('VALUE = 1\n')
        (self.workspace / 'tests.py').write_text(
            "import unittest\nfrom pathlib import Path\nfrom app import VALUE\nclass Count(unittest.TestCase):\n"
            " def test_value(self):\n  cache=Path('__pycache__'); cache.mkdir(exist_ok=True)\n"
            "  marker=cache/'verifier-count'; count=int(marker.read_text()) if marker.exists() else 0\n"
            "  marker.write_text(str(count+1)); self.assertEqual(VALUE,2)\n")
        policy=self.root/'once-policy.json'
        policy.write_text(json.dumps({'verifiers':[{'id':'count','command':[sys.executable,'-m','unittest','tests.Count'],
                                                  'cwd':'.','timeout_ms':7000}]}))
        class Provider:
            def __init__(self):
                self.actions=iter([{'action_type':'patch','path':'app.py','search_block':'VALUE = 1','replace_block':'VALUE = 2'},
                                   {'action_type':'finish','explanation':'Complete'}])
            def complete(self,prompt,**kwargs): return json.dumps(next(self.actions))
        with patch('onecode.kernel.model_loop.build_provider',return_value=Provider()), patch('builtins.print') as printed:
            code=main(['run-model','Update app.py','--workspace',str(self.workspace),'--run-id','once',
                       '--agent-mode','terminal','--api-key','offline','--model','offline','--approve',
                       '--max-turns','2','--verifier-policy',str(policy),'--verifier','count'])
        result=json.loads(printed.call_args.args[0])
        self.assertEqual(code,0,result)
        self.assertEqual((self.workspace/'__pycache__/verifier-count').read_text(),'1')
        self.assertTrue(result.get('verifier_receipt'))
        self.assertEqual(inspect_run(self.workspace,'once')[0],0)

    def test_cli_explicit_failure_can_be_repaired_before_the_final_required_check(self):
        policy = self.root / "policy.json"
        policy.write_text(json.dumps({"verifiers": [
            {"id": spec.id, "command": spec.command, "cwd": spec.cwd, "timeout_ms": spec.timeout_ms}
            for spec in self.specs
        ]}))
        provider = Plans()
        with patch("onecode.kernel.model_loop.build_provider", return_value=provider), patch("builtins.print") as printed:
            code = main(["run-model", "Update app.py", "--workspace", str(self.workspace), "--run-id", "cli-explicit",
                         "--agent-mode", "classic", "--api-key", "offline", "--model", "offline", "--approve",
                         "--max-repair-attempts", "1", "--verifier-policy", str(policy),
                         "--verifier", "Positive", "--verifier", "Exact"])
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 0, result.get("reason"))
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(result["delivery_status"], "deliverable")
        self.assertEqual(inspect_run(self.workspace, "cli-explicit")[0], 0)

    def test_explicit_selection_does_not_run_implicit_unittest(self):
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests/test_unselected.py").write_text("raise RuntimeError('must not run unselected tests')\n")
        spec = VerifierSpec("compile", [sys.executable, "-m", "compileall", "src", "tests"], ".", 6000)
        result = self.run_classic(Plans((2,)), specs=(spec,), attempts=0)
        self.assertEqual(result["status"], "completed", result.get("reason"))
        self.assertEqual(result["delivery_status"], "deliverable")
        self.assertEqual([item["id"] for item in result["verifier_results"]], ["compile"])

    def test_empty_selection_and_missing_sandbox_do_not_certify_delivery(self):
        for name, specs, sandbox in (("empty", (), True), ("environment", self.specs, False)):
            with self.subTest(name=name):
                provider = Plans((2,))
                result = self.run_classic(provider, specs=specs, sandbox=sandbox, run_id=name)
                self.assertEqual(len(provider.calls), 1)
                self.assertEqual(result["delivery_status"], "unverified")
                self.assertNotEqual(result.get("verifier_passed"), True)
                if not sandbox:
                    self.assertEqual([item["reason"] for item in result["verifier_results"]], ["sandbox_required"] * 2)

    def test_zero_selected_tests_does_not_trigger_code_repair_or_delivery(self):
        (self.workspace / "tests.py").write_text("import unittest\nclass Empty(unittest.TestCase): pass\n")
        spec = VerifierSpec("empty", [sys.executable, "-m", "unittest", "tests.Empty"], ".", 7000)
        provider = Plans((2,))
        result = self.run_classic(provider, specs=(spec,))
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(result["delivery_status"], "unverified")
        self.assertEqual(result["verifier_results"][0]["reason"], "no_unittest_collected")

    def test_explicit_cwd_and_timeout_reach_real_sandbox_execution(self):
        package = self.workspace / "package"
        package.mkdir()
        (package / "tests.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass Cwd(unittest.TestCase):\n"
            "    def test_cwd(self): self.assertEqual(Path.cwd().name, 'package')\n"
        )
        spec = VerifierSpec("cwd", [sys.executable, "-m", "unittest", "tests.Cwd"], "package", 3210)
        actual_run = subprocess.run
        seen = []

        def execute(config, command):
            seen.append((config.workdir, config.timeout_seconds))
            return actual_run([sys.executable, *command[1:]], cwd=package, text=True, capture_output=True, check=False)

        with patch("onecode.kernel.verifier.run_in_sandbox", side_effect=execute):
            result = self.run_classic(Plans((2,)), specs=(spec,), attempts=0)
        self.assertEqual(result["delivery_status"], "deliverable")
        self.assertEqual(seen, [("/workspace/package", 4)])
        self.assertEqual(result["verifier_results"][0]["cwd"], "package")

    def test_multiple_required_targets_score_cannot_be_the_first_passing_target(self):
        from onecode.kernel.model_repair import _verifier_progress_score

        result = {"verifier_results": [
            {"id": "positive", "required": True, "status": "passed", "stdout_tail": "Ran 1 test\nOK"},
            {"id": "exact", "required": True, "status": "failed", "reason": "verifier_failed",
             "stderr_tail": "Ran 1 test\nFAILED (failures=1)"},
        ]}
        self.assertEqual(_verifier_progress_score(result), 0.5)

    def test_read_only_wrapper_can_finish_without_auto_inferred_tests_or_modification(self):
        from onecode.kernel import terminal_acceptance  # noqa: F401

        (self.workspace / "app.py").write_text("VALUE = 1\n")
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests/test_never.py").write_text(
            "import unittest\nclass Failing(unittest.TestCase):\n    def test_failure(self): self.fail('not selected')\n"
        )

        class Reader:
            actions = iter([{"action_type": "read_file", "path": "app.py"},
                            {"action_type": "finish", "explanation": "Read the implementation"}])

            def complete(self, prompt, **kwargs):
                return json.dumps(next(self.actions))

        with patch("onecode.kernel.verifier.run_verifier", side_effect=AssertionError("implicit verifier forbidden")), \
                patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=AssertionError("implicit verifier forbidden")):
            result = run_model_task("Inspect app.py", self.workspace, provider=Reader(), api_key="offline", model="offline",
                                    agent_mode="terminal", execution_scope="read_only", run_id="read-only", max_turns=2,
                                    execution_approval=lambda step: True, sandbox_config=SandboxConfig(self.workspace))
        self.assertEqual(result["status"], "completed", result.get("reason"))
        self.assertEqual(result["delivery_status"], "unverified")
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 1\n")
        self.assertEqual(inspect_run(self.workspace, "read-only")[0], 0)

    def test_invalid_explicit_targets_fail_before_provider_or_workspace_changes(self):
        invalid = [
            (VerifierSpec("escape", self.specs[0].command, "../", 7000),),
            (VerifierSpec("shell", ["sh", "-c", "echo unsafe"], ".", 7000),),
            (self.specs[0], self.specs[0]),
        ]
        for specs in invalid:
            with self.subTest(specs=specs):
                provider = Plans((2,))
                with self.assertRaises(ValueError):
                    self.run_classic(provider, specs=specs)
                self.assertEqual(provider.calls, [])
                self.assertFalse((self.workspace / "app.py").exists())

    def test_selected_verifier_cannot_change_implementation_then_certify_it(self):
        (self.workspace / "tests.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass Mutator(unittest.TestCase):\n"
            "    def test_mutate(self):\n        Path('app.py').write_text('VALUE = 99\\n')\n        self.assertTrue(True)\n"
        )
        spec = VerifierSpec("mutator", [sys.executable, "-m", "unittest", "tests.Mutator"], ".", 7000)
        provider = Plans((2,))
        result = self.run_classic(provider, specs=(spec,))
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["delivery_status"], "blocked")
        self.assertEqual(result["verifier_results"][0]["status"], "failed")
        self.assertEqual(result["verifier_results"][0]["reason"], "asset_hash_mismatch")
        self.assertEqual(len(provider.calls), 1)

    def test_verifier_mutation_of_unowned_input_persists_guard_for_next_model_run(self):
        (self.workspace / "settings.txt").write_text("before\n")
        (self.workspace / "tests.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass Mutator(unittest.TestCase):\n"
            "    def test_mutate(self):\n        Path('settings.txt').write_text('after\\n')\n        self.assertTrue(True)\n"
        )
        spec = VerifierSpec("mutator", [sys.executable, "-m", "unittest", "tests.Mutator"], ".", 7000)
        result = self.run_classic(Plans((2,)), specs=(spec,))
        self.assertEqual(result.get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(inspect_run(self.workspace, result["run_id"])[1].get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")
        following_provider = Plans((2,))
        following = self.run_classic(following_provider, specs=(), run_id="after-integrity-error")
        self.assertEqual(following["status"], "halted")
        self.assertEqual(following_provider.calls, [])

    def test_targets_cannot_pass_on_different_revisions_between_verifier_calls(self):
        from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
        from onecode.kernel.verifier import run_verifier

        snapshots = 0

        def snapshot(root):
            nonlocal snapshots
            snapshots += 1
            if snapshots == 3:
                (root / "settings.txt").write_text("external update\n")
            return snapshot_verifier_inputs(root)

        (self.workspace / "settings.txt").write_text("before\n")
        with patch("onecode.kernel.verifier_inputs.snapshot_verifier_inputs", side_effect=snapshot), \
                patch("onecode.kernel.verifier.run_verifier", wraps=run_verifier) as verifier:
            result = self.run_classic(Plans((2,)), specs=self.specs, attempts=0)
        self.assertEqual(result.get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(result["delivery_status"], "blocked")
        self.assertEqual(verifier.call_count, 1)

    def test_terminal_verifier_mutation_keeps_the_pre_verifier_action_receipt(self):
        import hashlib

        (self.workspace / "app.py").write_text("VALUE = 1\n")
        (self.workspace / "tests.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass Mutator(unittest.TestCase):\n"
            "    def test_mutate(self):\n        Path('app.py').write_text('VALUE = 99\\n')\n        self.assertTrue(True)\n"
        )
        spec = VerifierSpec("mutator", [sys.executable, "-m", "unittest", "tests.Mutator"], ".", 7000)

        class Terminal:
            actions = iter([{"action_type": "read_file", "path": "app.py"},
                            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"},
                            {"action_type": "finish", "explanation": "Done"}])

            def complete(self, prompt, **kwargs):
                return json.dumps(next(self.actions))

        result = run_model_task("Update app.py", self.workspace, provider=Terminal(), api_key="offline", model="offline",
                                agent_mode="terminal", run_id="terminal-integrity", max_turns=3,
                                execution_approval=lambda step: True, sandbox_config=SandboxConfig(self.workspace),
                                verifier_specs=(spec,))
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result.get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(result["assets"][0]["payload"]["sha256"], hashlib.sha256(b"VALUE = 2\n").hexdigest())
        inspected = inspect_run(self.workspace, result["run_id"])[1]
        self.assertEqual(inspected.get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")

    def test_explicit_verifier_rejects_a_different_sandbox_workspace_before_planning(self):
        other = self.root / "other"
        other.mkdir()
        provider = Plans((2,))
        with self.assertRaisesRegex(ValueError, "sandbox workspace mismatch"):
            run_model_task("Update app.py", self.workspace, provider=provider, api_key="offline", model="offline",
                           agent_mode="classic", run_id="wrong-sandbox", verifier_specs=self.specs,
                           execution_approval=lambda step: True, sandbox_config=SandboxConfig(other))
        self.assertEqual(provider.calls, [])
        self.assertFalse((self.workspace / "app.py").exists())

    def test_host_grade_cannot_override_explicit_verifier_integrity_failure(self):
        from onecode.kernel.model_repair import apply_sanitized_host_grade

        result = {"status": "halted", "reason": "asset_hash_mismatch", "delivery_status": "blocked",
                  "verifier_integrity_error": "asset_hash_mismatch", "verifier_results": [
                      {"id": "explicit", "status": "failed", "reason": "asset_hash_mismatch", "required": True},
                  ]}
        for reward in (0.0, 1.0):
            with self.subTest(reward=reward):
                graded = apply_sanitized_host_grade(result, reward, {})
                self.assertEqual(graded["status"], "halted")
                self.assertEqual(graded["reason"], "asset_hash_mismatch")
                self.assertEqual(graded["verifier_results"], result["verifier_results"])

    def test_cli_final_verifier_cannot_mutate_unowned_input_after_inner_pass(self):
        (self.workspace / "settings.txt").write_text("before\n")
        (self.workspace / "tests.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass Stateful(unittest.TestCase):\n"
            "    def test_final(self):\n"
            "        cache = Path('__pycache__'); cache.mkdir(exist_ok=True)\n"
            "        marker = cache / 'verifier-count'; count = int(marker.read_text()) if marker.exists() else 0\n"
            "        marker.write_text(str(count + 1))\n"
            "        if count >= 1: Path('settings.txt').write_text('changed at final check\\n')\n"
            "        self.assertTrue(True)\n"
        )
        policy = self.root / "final-policy.json"
        policy.write_text(json.dumps({"verifiers": [{"id": "stateful", "command": [
            sys.executable, "-m", "unittest", "tests.Stateful"], "cwd": ".", "timeout_ms": 7000}]}))
        with patch("onecode.kernel.verifier_receipts.verifier_receipt_is_current", return_value=False), \
                patch("onecode.kernel.model_loop.build_provider", return_value=Plans((2,))), patch("builtins.print") as printed:
            code = main(["run-model", "Update app.py", "--workspace", str(self.workspace), "--run-id", "final-integrity",
                         "--agent-mode", "classic", "--api-key", "offline", "--model", "offline", "--approve",
                         "--verifier-policy", str(policy), "--verifier", "stateful"])
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 1)
        self.assertEqual(result.get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(result["verifier_results"][0]["status"], "failed")
        self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")
        self.assertEqual(inspect_run(self.workspace, result["run_id"])[1].get("verifier_integrity_error"), "asset_hash_mismatch")

    def test_cli_final_verifier_retains_effective_read_only_workspace_mount(self):
        from onecode.kernel.verifier import run_verifier

        (self.workspace / "app.py").write_text("VALUE = 2\n")
        policy = self.root / "readonly-policy.json"
        policy.write_text(json.dumps({"verifiers": [{"id": "positive", "command": self.specs[0].command,
                                                    "cwd": ".", "timeout_ms": 7000}]}))

        class Reader:
            def complete(self, prompt, **kwargs):
                return json.dumps({"action_type": "finish", "explanation": "Read-only verification complete"})

        with patch("onecode.kernel.verifier_receipts.verifier_receipt_is_current", return_value=False), \
                patch.dict(os.environ, {"ONECODE_EXECUTION_SCOPE": "read_only"}), \
                patch("onecode.kernel.model_loop.build_provider", return_value=Reader()), \
                patch("onecode.cli.run_verifier", wraps=run_verifier) as final_verifier, patch("builtins.print") as printed:
            code = main(["run-model", "Inspect app.py", "--workspace", str(self.workspace), "--run-id", "readonly-final",
                         "--api-key", "offline", "--model", "offline", "--approve", "--max-turns", "1",
                         "--verifier-policy", str(policy), "--verifier", "positive"])
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 0, result.get("reason"))
        self.assertEqual(final_verifier.call_count, 1)
        self.assertTrue(final_verifier.call_args.kwargs["sandbox_config"].workspace_read_only)

    def test_cli_final_runner_exception_still_persists_integrity_failure(self):
        policy = self.root / "exception-policy.json"
        policy.write_text(json.dumps({"verifiers": [{"id": "positive", "command": self.specs[0].command,
                                                    "cwd": ".", "timeout_ms": 7000}]}))

        def fail_after_mutation(*args, **kwargs):
            (self.workspace / "settings.txt").write_text("mutation before exception\n")
            raise OSError("verifier output unavailable")

        with patch("onecode.kernel.verifier_receipts.verifier_receipt_is_current", return_value=False), \
                patch("onecode.kernel.model_loop.build_provider", return_value=Plans((2,))), \
                patch("onecode.cli.run_verifier", side_effect=fail_after_mutation), patch("builtins.print") as printed:
            code = main(["run-model", "Update app.py", "--workspace", str(self.workspace), "--run-id", "cli-exception",
                         "--agent-mode", "classic", "--api-key", "offline", "--model", "offline", "--approve",
                         "--verifier-policy", str(policy), "--verifier", "positive"])
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 1)
        self.assertEqual(result.get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(inspect_run(self.workspace, result["run_id"])[1].get("verifier_integrity_error"), "asset_hash_mismatch")

    def test_terminal_wrapper_verifier_exception_does_not_leave_completed_wal(self):
        from onecode.kernel import terminal_acceptance  # noqa: F401

        (self.workspace / "app.py").write_text("VALUE = 2\n")

        class Reader:
            def complete(self, prompt, **kwargs):
                return json.dumps({"action_type": "finish", "explanation": "Done"})

        with patch("onecode.kernel.verifier_receipts.verifier_receipt_is_current", return_value=False), \
                patch("onecode.kernel.verifier.run_verifier", side_effect=OSError("cannot collect verifier evidence")):
            result = run_model_task("Inspect app.py", self.workspace, provider=Reader(), api_key="offline", model="offline",
                                    agent_mode="terminal", execution_scope="read_only", run_id="wrapper-exception", max_turns=1,
                                    execution_approval=lambda step: True, sandbox_config=SandboxConfig(self.workspace),
                                    verifier_specs=(self.specs[0],))
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result.get("verifier_integrity_error"), "read_error")
        code, inspected = inspect_run(self.workspace, result["run_id"])
        self.assertEqual(code, 0)
        self.assertEqual(inspected.get("verifier_integrity_error"), "read_error")

    def run_wrapper_rollback(self, *, fail_snapshot=False):
        from onecode.kernel import terminal_acceptance  # noqa: F401
        from onecode.kernel.verifier import run_verifier
        from onecode.kernel.workspace_snapshot import WorkspaceSnapshot

        (self.workspace / "app.py").write_text("VALUE = 1\n")
        (self.workspace / "settings.txt").write_text("original settings\n")
        (self.workspace / "tests.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass Stateful(unittest.TestCase):\n"
            "    def test_final(self):\n"
            "        cache = Path('__pycache__'); cache.mkdir(exist_ok=True)\n"
            "        marker = cache / 'verifier-count'; count = int(marker.read_text()) if marker.exists() else 0\n"
            "        marker.write_text(str(count + 1))\n"
            "        if count >= 1: Path('settings.txt').write_text('wrapper mutation\\n')\n"
            "        self.assertTrue(True)\n"
        )
        policy = self.root / "wrapper-policy.json"
        policy.write_text(json.dumps({"verifiers": [{"id": "stateful", "command": [
            sys.executable, "-m", "unittest", "tests.Stateful"], "cwd": ".", "timeout_ms": 7000}]}))

        class Terminal:
            actions = iter([{"action_type": "read_file", "path": "app.py"},
                            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"},
                            {"action_type": "finish", "explanation": "Done"}])

            def complete(self, prompt, **kwargs):
                return json.dumps(next(self.actions))

        original_capture = WorkspaceSnapshot.capture_workspace_baseline
        post_wrapper = False

        def wrapper_verifier(*args, **kwargs):
            nonlocal post_wrapper
            checked = run_verifier(*args, **kwargs)
            post_wrapper = True
            return checked

        def capture(snapshot, **kwargs):
            if fail_snapshot and post_wrapper:
                raise OSError("cannot observe wrapper side effects")
            return original_capture(snapshot, **kwargs)

        with patch("onecode.kernel.verifier_receipts.verifier_receipt_is_current", return_value=False), \
                patch("onecode.kernel.model_loop.build_provider", return_value=Terminal()), \
                patch("onecode.kernel.verifier.run_verifier", side_effect=wrapper_verifier), \
                patch.object(WorkspaceSnapshot, "capture_workspace_baseline", autospec=True, side_effect=capture), \
                patch("builtins.print") as printed:
            code = main(["run-model", "Update app.py", "--workspace", str(self.workspace), "--run-id", "wrapper-rollback",
                         "--api-key", "offline", "--model", "offline", "--approve", "--max-turns", "3",
                         "--rollback-on-failure", "--verifier-policy", str(policy), "--verifier", "stateful"])
        return code, json.loads(printed.call_args.args[0])

    def test_wrapper_verifier_side_effects_rollback_and_restored_receipts_match_baseline(self):
        import hashlib

        code, result = self.run_wrapper_rollback()
        self.assertEqual(code, 1)
        self.assertTrue(result["rollback"]["rolled_back"])
        self.assertEqual((self.workspace / "settings.txt").read_text(), "original settings\n")
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 1\n")
        receipts = {item["payload"]["path"]: item["payload"]["sha256"] for item in result["assets"]}
        self.assertEqual(receipts["app.py"], hashlib.sha256(b"VALUE = 1\n").hexdigest())
        self.assertEqual(receipts["settings.txt"], hashlib.sha256(b"original settings\n").hexdigest())
        self.assertEqual(result.get("verifier_integrity_error"), "asset_hash_mismatch")
        self.assertEqual(inspect_run(self.workspace, result["run_id"])[0], 0)
        self.assertEqual(ledger_matches_workspace(self.workspace), "asset_hash_mismatch")

    def test_wrapper_snapshot_failure_cannot_claim_successful_rollback(self):
        code, result = self.run_wrapper_rollback(fail_snapshot=True)
        self.assertEqual(code, 1)
        self.assertFalse(result["rollback"]["rolled_back"])
        self.assertTrue(any("cannot observe wrapper side effects" in error for error in result["rollback"]["errors"]))
        self.assertEqual(result["delivery_status"], "blocked")
        self.assertIn(result.get("verifier_integrity_error"), {"read_error", "asset_hash_mismatch"})
        self.assertEqual(inspect_run(self.workspace, result["run_id"])[0], 0)


if __name__ == "__main__":
    unittest.main()

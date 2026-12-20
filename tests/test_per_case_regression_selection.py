"""Per-case regression detection across classic repair and terminal unittest runs."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_loop import run_model_task
from onecode.kernel.model_provider import ModelPlan, ModelPlanPatch
from onecode.kernel.model_repair import _apply_scored_repair, _deliver_best_repair, _snapshot_workspace_files
from onecode.kernel.repair_comparison import compare_checked_results
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.verifier import VerifierSpec, run_verifier
from onecode.kernel.terminal_governance_hook import maybe_extend_turn_budget
from tests.sandbox_test_harness import install_sandbox_docker_stub


_SIX_CASE_SUITE = """import unittest
import app

class ContractTests(unittest.TestCase):
    def test_0(self): self.assertTrue(app.F0)
    def test_1(self): self.assertTrue(app.F1)
    def test_2(self): self.assertTrue(app.F2)
    def test_3(self): self.assertTrue(app.F3)
    def test_4(self): self.assertTrue(app.F4)
    def test_5(self): self.assertTrue(app.F5)
"""

_FOUR_CASE_SUITE = """import unittest
import app

class TerminalCaseTests(unittest.TestCase):
    def test_1(self): self.assertTrue(app.F1)
    def test_2(self): self.assertTrue(app.F2)
    def test_3(self): self.assertTrue(app.F3)
    def test_4(self): self.assertTrue(app.F4)
"""


def _flags_source(*true_indices: int) -> str:
    return "".join(f"F{i} = {i in true_indices}\n" for i in range(6))


class PerCaseRegressionSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name).resolve()
        install_sandbox_docker_stub(self)

    def _setup_six_case_workspace(self, *true_indices: int) -> VerifierSpec:
        (self.workspace / "app.py").write_text(_flags_source(*true_indices), encoding="utf-8")
        (self.workspace / "tests").mkdir(exist_ok=True)
        (self.workspace / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.workspace / "tests" / "test_contract.py").write_text(_SIX_CASE_SUITE, encoding="utf-8")
        return VerifierSpec("unit", [sys.executable, "-m", "unittest", "discover", "-s", "tests"], ".", 15000)

    def _run_classic_repair(self, plans: list[ModelPlan], *, max_repair_attempts: int = 1) -> tuple[dict, list[str]]:
        spec = self._setup_six_case_workspace()
        prompts: list[str] = []
        queue = list(plans)

        class Provider:
            def create_plan(self, task: str, **_kwargs) -> ModelPlan:
                prompts.append(task)
                return queue.pop(0)

        result = run_model_task(
            "Make all 6 tests pass",
            self.workspace,
            run_id="classic-cmp",
            api_key="offline",
            model="offline",
            provider=Provider(),
            agent_mode="classic",
            max_repair_attempts=max_repair_attempts,
            execution_approval=lambda step: True,
            sandbox_config=SandboxConfig(workspace=self.workspace),
            verifier_specs=(spec,),
        )
        return result, prompts

    def test_live_run_verifier_unittest_populates_verification_run(self) -> None:
        spec = self._setup_six_case_workspace(0, 1)
        vr = run_verifier(self.workspace, spec, sandbox_config=SandboxConfig(workspace=self.workspace))
        self.assertEqual(vr.status, "failed")
        self.assertIsInstance(vr.verification_run, dict)
        self.assertEqual(len(vr.verification_run["collected_ids"]), 6)
        self.assertEqual(
            {row["test_id"]: row["status"] for row in vr.verification_run["outcomes"]},
            {
                "test_contract.ContractTests.test_0": "passed",
                "test_contract.ContractTests.test_1": "passed",
                "test_contract.ContractTests.test_2": "failed",
                "test_contract.ContractTests.test_3": "failed",
                "test_contract.ContractTests.test_4": "failed",
                "test_contract.ContractTests.test_5": "failed",
            },
        )

    def test_classic_2_to_4_losing_prior_passes_rolls_back_and_blocks_extension(self) -> None:
        initial = ModelPlan(
            task="initial 2/6",
            patches=[ModelPlanPatch(path="app.py", search_block=_flags_source(), replace_block=_flags_source(0, 1))],
        )
        regressing_4_of_6 = ModelPlan(
            task="break 0 and 1 for 2..5",
            patches=[ModelPlanPatch(path="app.py", search_block=_flags_source(0, 1), replace_block=_flags_source(2, 3, 4, 5))],
        )
        result, prompts = self._run_classic_repair(
            [initial, regressing_4_of_6, regressing_4_of_6, regressing_4_of_6],
            max_repair_attempts=1,
        )
        # Candidate 2..5 (4/6) must NOT promote over 0..1 (2/6), nor extend budget past 1.
        self.assertEqual(len(prompts), 2)
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), _flags_source(0, 1))
        self.assertEqual(result.get("delivery_status"), "blocked")
        self.assertFalse(result.get("repaired", False))
        cmp_info = result.get("verification_comparison")
        self.assertIsInstance(cmp_info, dict)
        self.assertTrue(cmp_info["regressed"])
        self.assertFalse(cmp_info["progress"])
        self.assertEqual(
            cmp_info["lost_passed"],
            ["test_contract.ContractTests.test_0", "test_contract.ContractTests.test_1"],
        )

    def test_classic_prompt_surfaces_lost_passed_ids_on_followup_attempt(self) -> None:
        initial = ModelPlan(
            task="initial 2/6",
            patches=[ModelPlanPatch(path="app.py", search_block=_flags_source(), replace_block=_flags_source(0, 1))],
        )
        regressing_4_of_6 = ModelPlan(
            task="break 0 and 1 for 2..5",
            patches=[ModelPlanPatch(path="app.py", search_block=_flags_source(0, 1), replace_block=_flags_source(2, 3, 4, 5))],
        )
        fixing_all = ModelPlan(
            task="fix all 6",
            patches=[ModelPlanPatch(path="app.py", search_block=_flags_source(0, 1), replace_block=_flags_source(0, 1, 2, 3, 4, 5))],
        )
        result, prompts = self._run_classic_repair([initial, regressing_4_of_6, fixing_all], max_repair_attempts=2)
        self.assertEqual(result["delivery_status"], "deliverable")
        self.assertTrue(result["repaired"])
        self.assertEqual(len(prompts), 3)
        self.assertIn("lost_passed=", prompts[2])
        self.assertIn("test_contract.ContractTests.test_0", prompts[2])

    def test_classic_monotone_2_to_4_promotes_and_updates_snapshot(self) -> None:
        spec = self._setup_six_case_workspace(0, 1)
        best_res = {"verifier_results": [run_verifier(self.workspace, spec, sandbox_config=SandboxConfig(self.workspace)).to_dict()]}
        best_snap = _snapshot_workspace_files(self.workspace)

        (self.workspace / "app.py").write_text(_flags_source(0, 1, 2, 3), encoding="utf-8")
        cur_res = {
            "verifier_results": [run_verifier(self.workspace, spec, sandbox_config=SandboxConfig(self.workspace)).to_dict()],
            "modified_paths": ["app.py"],
        }
        cur_out, new_best, new_snap, _, _, _, _ = _apply_scored_repair(
            self.workspace, cur_res, best_res, best_snap, 2 / 6, 0, 2,
        )
        self.assertEqual(new_best, cur_out)
        self.assertNotEqual(new_snap, best_snap)
        self.assertTrue(cur_out["verification_comparison"]["progress"])
        self.assertFalse(cur_out["verification_comparison"]["regressed"])
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), _flags_source(0, 1, 2, 3))

    def test_collection_drop_is_incomparable_and_rejected_by_best_repair_selection(self) -> None:
        full_spec = self._setup_six_case_workspace(0, 1)
        best_res = {"verifier_results": [run_verifier(self.workspace, full_spec, sandbox_config=SandboxConfig(self.workspace)).to_dict()]}
        best_snap = _snapshot_workspace_files(self.workspace)

        (self.workspace / "app.py").write_text(_flags_source(2, 3), encoding="utf-8")
        subset_spec = VerifierSpec(
            "unit",
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-k", "test_2"],
            ".",
            15000,
        )
        subset_res = {"verifier_results": [run_verifier(self.workspace, subset_spec, sandbox_config=SandboxConfig(self.workspace)).to_dict()]}
        cmp_info = compare_checked_results(best_res, subset_res)
        self.assertIsNotNone(cmp_info)
        self.assertFalse(cmp_info["comparable"])
        self.assertTrue(cmp_info["regressed"])

        delivered = _deliver_best_repair(self.workspace, subset_res, best_res, best_snap)
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), _flags_source(0, 1))
        self.assertTrue(delivered["verification_comparison"]["regressed"])

    def test_terminal_guarded_unittest_regression_blocks_extension_and_alerts_prompt(self) -> None:
        (self.workspace / "app.py").write_text(_flags_source(), encoding="utf-8")
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests" / "test_cases.py").write_text(_FOUR_CASE_SUITE, encoding="utf-8")
        cmd = (sys.executable, "-m", "unittest", "discover", "-s", "tests")
        spec = VerifierSpec("unit", list(cmd), ".", 15000)

        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host", "ONECODE_ADAPTIVE_TURN_BUDGET": "1"}):
            session = TerminalSession(
                self.workspace,
                "Fix all 4 tests.",
                max_turns=12,
                verifier_spec=spec,
                auto_approved_for_eval=True,
                hard_gate_rollback=False,
            )
            session.execute_action(TerminalAction("read_file", path="app.py"))
            session.execute_action(
                TerminalAction("patch", path="app.py", search_block=_flags_source(), replace_block=_flags_source(1, 2))
            )
            obs1 = session.execute_action(TerminalAction("command", command=cmd))
            self.assertEqual(obs1.exit_code, 1)
            self.assertEqual((session.steps[-1].evidence["passed_assertions"], session.steps[-1].evidence["total_assertions"]), (2, 4))

            # Patch breaks test_1 while fixing test_3 and test_4 (aggregate rises 2/4 -> 3/4).
            session.execute_action(
                TerminalAction("patch", path="app.py", search_block=_flags_source(1, 2), replace_block=_flags_source(2, 3, 4))
            )
            session.execute_action(TerminalAction('read_file', path='app.py'))
            discarded_read_version = session.file_read_history['app.py']['version']
            session.failed_commands_since_mod['old-failure'] = 2
            obs2 = session.execute_action(TerminalAction("command", command=cmd))
            self.assertEqual(obs2.exit_code, 1)
            ev2 = session.steps[-1].evidence
            # Regressed candidate is restored; historical passes cannot certify the restored bytes.
            self.assertEqual((ev2["passed_assertions"], ev2["total_assertions"]), (0, 0))
            self.assertEqual((self.workspace / 'app.py').read_text(), _flags_source(1, 2))
            self.assertIn("verification_comparison", ev2)
            self.assertIn("test_cases.TerminalCaseTests.test_1", ev2["verification_comparison"]["lost_passed"])
            restoration = ev2['verification_comparison']['restoration']
            self.assertNotEqual(restoration['observed_command_revision'], restoration['current_revision'])
            self.assertEqual(restoration['current_verification_state'], 'unverified_after_restoration')
            self.assertNotEqual(session.file_read_history['app.py']['version'], discarded_read_version)
            self.assertFalse(session.file_read_history['app.py']['lines'])
            self.assertNotIn('old-failure', session.failed_commands_since_mod)

            prompt = session.render_turn_prompt(include_fault_hints=False)
            self.assertIn("Verification regression alert:", prompt)
            self.assertIn("test_cases.TerminalCaseTests.test_1", prompt)

            # Simulate turn max_turns - 1 cleanly with high complexity tier: regression still blocks turn extension.
            while len(session.steps) < session.max_turns - 1:
                session.steps.append(session.steps[-1])
            session.consecutive_stalls = 0
            session.consecutive_read_stalls = 0
            session._evidence_state["workload_envelope"] = {"complexity_tier": 6}
            self.assertIsNone(maybe_extend_turn_budget(session))

    def test_mixed_verifier_improvement_with_flat_unittest_promotes_candidate(self) -> None:
        unit_spec = self._setup_six_case_workspace(0, 1)
        (self.workspace / "note.txt").write_text("PENDING\n", encoding="utf-8")
        check_spec = VerifierSpec(
            "check_note",
            [sys.executable, "-c", "import pathlib; raise SystemExit(0 if 'READY' in pathlib.Path('note.txt').read_text() else 1)"],
            ".",
            15000,
        )
        sb = SandboxConfig(self.workspace)

        def _collect() -> list[dict]:
            v1 = run_verifier(self.workspace, unit_spec, sandbox_config=sb).to_dict()
            v1["required"] = True
            v2 = run_verifier(self.workspace, check_spec, sandbox_config=sb).to_dict()
            v2["required"] = True
            return [v1, v2]

        best_res = {"verifier_results": _collect()}
        best_snap = _snapshot_workspace_files(self.workspace)

        # Modify note.txt so non-unittest verifier v2 improves from failed to passed while v1 stays 2/6 passed.
        (self.workspace / "note.txt").write_text("READY\n", encoding="utf-8")
        cur_res = {"verifier_results": _collect(), "modified_paths": ["note.txt"]}
        cur_out, new_best, new_snap, _, _, _, stop = _apply_scored_repair(
            self.workspace, cur_res, best_res, best_snap, 0.166667, 0, 2,
        )
        self.assertFalse(stop)
        self.assertEqual(new_best, cur_out)
        self.assertNotEqual(new_snap, best_snap)
        self.assertTrue(cur_out["verification_comparison"]["comparable"])
        self.assertFalse(cur_out["verification_comparison"]["regressed"])
        self.assertFalse(cur_out["verification_comparison"]["progress"])
        self.assertEqual((self.workspace / "note.txt").read_text(encoding="utf-8"), "READY\n")


if __name__ == "__main__":
    unittest.main()

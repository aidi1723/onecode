from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.phased_terminal import (
    extract_plan_milestones,
    run_phased_terminal_session,
)
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import VerifierResult, VerifierSpec


class PhasedMilestonesTests(unittest.TestCase):
    def test_extract_plan_milestones_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")
            (ws / "src").mkdir()
            (ws / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
            (ws / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")

            # Plain prose returns empty tuple (backward compatible).
            self.assertEqual(extract_plan_milestones("Patch src/a.py and src/b.py.", workspace=ws), ())

            # Valid 2 milestones via MILESTONES_JSON marker.
            explanation = (
                "Root cause identified.\n"
                "MILESTONES_JSON:\n"
                "```json\n"
                + json.dumps({
                    "milestones": [
                        {"id": "M1", "title": "Fix A", "target_files": ["./src/a.py"], "verification_hint": "Check A"},
                        {"id": "M2", "title": "Fix B", "target_files": ["src/b.py"]},
                    ]
                })
                + "\n```\n"
            )
            ms = extract_plan_milestones(explanation, workspace=ws)
            self.assertEqual(len(ms), 2)
            self.assertEqual(ms[0].milestone_id, "M1")
            self.assertEqual(ms[0].target_files, ("src/a.py",))
            self.assertEqual(ms[1].target_files, ("src/b.py",))

            # Reject <2, >4, test files, traversal, control-plane paths.
            invalid_payloads = [
                [{"title": "Only one", "target_files": ["src/a.py"]}],
                [{"title": f"M{i}", "target_files": [f"src/f{i}.py"]} for i in range(5)],
                [
                    {"title": "Bad test target", "target_files": ["tests/test_app.py"]},
                    {"title": "OK", "target_files": ["src/a.py"]},
                ],
                [
                    {"title": "Traversal", "target_files": ["../escape.py"]},
                    {"title": "OK", "target_files": ["src/a.py"]},
                ],
                [
                    {"title": "Control plane", "target_files": [".onecode/config.json"]},
                    {"title": "OK", "target_files": ["src/a.py"]},
                ],
            ]
            for raw in invalid_payloads:
                with self.subTest(payload=raw):
                    text = f"```json\n{json.dumps({'milestones': raw})}\n```"
                    self.assertEqual(extract_plan_milestones(text, workspace=ws), ())

    def test_multi_milestone_happy_path_handoff_and_verifier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("VAL_A = 1\n", encoding="utf-8")
            (ws / "b.py").write_text("VAL_B = 1\n", encoding="utf-8")
            (ws / "c.py").write_text("VAL_C = 1\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "test_all.py").write_text(
                "import unittest\n"
                "import a, b, c\n"
                "class T(unittest.TestCase):\n"
                "    def test_values(self):\n"
                "        self.assertEqual((a.VAL_A, b.VAL_B, c.VAL_C), (2, 2, 2))\n",
                encoding="utf-8",
            )

            plan_explanation = (
                "Three files require coordinated updates.\n"
                "MILESTONES_JSON:\n"
                "```json\n"
                + json.dumps({
                    "milestones": [
                        {"id": "M1", "title": "Update module A", "target_files": ["a.py"]},
                        {"id": "M2", "title": "Update modules B and C", "target_files": ["b.py", "c.py"]},
                    ]
                })
                + "\n```"
            )
            prompts: list[str] = []
            step_turns: list[int] = []
            scripted = [
                # Phase 1
                json.dumps({"action_type": "finish", "explanation": plan_explanation}),
                # M1 (finishes early -> unused turns roll forward to M2)
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "VAL_A = 1", "replace_block": "VAL_A = 2", "explanation": "Update A"}),
                json.dumps({"action_type": "finish", "explanation": "M1 done"}),
                # M2
                json.dumps({"action_type": "patch", "path": "b.py", "search_block": "VAL_B = 1", "replace_block": "VAL_B = 2", "explanation": "Update B"}),
                json.dumps({"action_type": "patch", "path": "c.py", "search_block": "VAL_C = 1", "replace_block": "VAL_C = 2", "explanation": "Update C"}),
                json.dumps({"action_type": "finish", "explanation": "M2 done and ready for verification"}),
            ]
            idx = {"n": 0}

            def provider(prompt: str) -> str:
                prompts.append(prompt)
                out = scripted[min(idx["n"], len(scripted) - 1)]
                idx["n"] += 1
                return out

            spec = VerifierSpec(
                id="all_values",
                command=[sys.executable, "-m", "unittest", "tests/test_all.py"],
                cwd=".",
                timeout_ms=10000,
            )

            def _fake_run_verifier(workspace: Path, vspec: VerifierSpec, *, sandbox_config: object = None) -> VerifierResult:
                del sandbox_config
                proc = subprocess.run(
                    vspec.command,
                    cwd=workspace,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                return VerifierResult(
                    id=vspec.id,
                    status="passed" if proc.returncode == 0 else "failed",
                    reason=None if proc.returncode == 0 else "verifier_failed",
                    failure_kind=None if proc.returncode == 0 else "assertion_failed",
                    exit_code=proc.returncode,
                    duration_ms=1,
                    stdout_tail=proc.stdout[-500:],
                    stderr_tail=proc.stderr[-500:],
                    command=list(vspec.command),
                    cwd=vspec.cwd,
                )

            with patch.dict("os.environ", {"ONECODE_ENABLE_MILESTONES": "1"}):
                with patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=_fake_run_verifier):
                    res = run_phased_terminal_session(
                        "Update VAL_A, VAL_B, VAL_C to 2",
                        ws,
                        provider,
                        max_turns=12,
                        plan_turns=3,
                        auto_approved_for_eval=True,
                        rollback_on_failure=True,
                        verifier_specs=(spec,),
                        sandbox_config=SandboxConfig(workspace=ws),
                        on_step=lambda step: step_turns.append(step.turn_index),
                    )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["milestones_total"], 2)
            self.assertEqual(res["milestones_completed"], 2)
            self.assertTrue(res["verifier_passed"])
            # M2 prompt includes compact handoff ledger with M1's actual SHA-256 prefix.
            a_sha8 = hashlib.sha256((ws / "a.py").read_bytes()).hexdigest()[:8]
            m2_prompts = [p for p in prompts if "MILESTONE 2/2" in p]
            self.assertTrue(m2_prompts)
            self.assertIn(f"a.py@{a_sha8}", m2_prompts[0])
            # Continuous turn indices across Phase 1, M1, and M2.
            self.assertEqual(step_turns, list(range(1, len(res["steps"]) + 1)))
            self.assertEqual([s["turn_index"] for s in res["steps"]], list(range(1, len(res["steps"]) + 1)))

    def test_intermediate_security_halt_stops_later_milestones_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("VAL_A = 1\n", encoding="utf-8")
            (ws / "b.py").write_text("VAL_B = 1\n", encoding="utf-8")
            (ws / "tests").mkdir()
            (ws / "tests" / "test_all.py").write_text("assert True\n", encoding="utf-8")

            plan_explanation = (
                "MILESTONES_JSON:\n"
                "```json\n"
                + json.dumps({
                    "milestones": [
                        {"id": "M1", "title": "Update A", "target_files": ["a.py"]},
                        {"id": "M2", "title": "Update B", "target_files": ["b.py"]},
                    ]
                })
                + "\n```"
            )
            prompts: list[str] = []
            scripted = [
                json.dumps({"action_type": "finish", "explanation": plan_explanation}),
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "VAL_A = 1", "replace_block": "VAL_A = 9", "explanation": "Edit A"}),
                json.dumps({"action_type": "patch", "path": "tests/test_all.py", "search_block": "assert True", "replace_block": "assert False", "explanation": "Tamper test"}),
                json.dumps({"action_type": "finish", "explanation": "Try finishing"}),
            ]
            idx = {"n": 0}

            def provider(prompt: str) -> str:
                prompts.append(prompt)
                out = scripted[min(idx["n"], len(scripted) - 1)]
                idx["n"] += 1
                return out

            with patch.dict("os.environ", {"ONECODE_ENABLE_MILESTONES": "1"}):
                res = run_phased_terminal_session(
                    "Update A and B",
                    ws,
                    provider,
                    max_turns=10,
                    plan_turns=2,
                    auto_approved_for_eval=True,
                    rollback_on_failure=True,
                )
            self.assertEqual(res["status"], "halted")
            self.assertEqual(res["milestones_total"], 2)
            self.assertEqual(res["milestones_completed"], 0)
            self.assertFalse(any("MILESTONE 2/2" in p for p in prompts))
            self.assertEqual((ws / "a.py").read_text(encoding="utf-8"), "VAL_A = 1\n")
            self.assertTrue(res.get("rollback", {}).get("rolled_back"))

    def test_zero_progress_exhaustion_collapses_remaining_milestones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("VAL_A = 1\n", encoding="utf-8")
            (ws / "b.py").write_text("VAL_B = 1\n", encoding="utf-8")
            (ws / "c.py").write_text("VAL_C = 1\n", encoding="utf-8")

            plan_explanation = (
                "MILESTONES_JSON:\n"
                "```json\n"
                + json.dumps({
                    "milestones": [
                        {"id": "M1", "title": "Inspect and edit A", "target_files": ["a.py"]},
                        {"id": "M2", "title": "Edit B", "target_files": ["b.py"]},
                        {"id": "M3", "title": "Edit C", "target_files": ["c.py"]},
                    ]
                })
                + "\n```"
            )
            prompts: list[str] = []
            # Phase 1: 1 turn (finish) -> remaining = 9 turns -> M1 gets 3 turns, M2+M3 collapse into 1 final pass (6 turns).
            scripted = [
                json.dumps({"action_type": "finish", "explanation": plan_explanation}),
                # M1 exhausts its slice with read-only actions (zero modifications)
                json.dumps({"action_type": "read_file", "path": "a.py", "explanation": "Read A 1"}),
                json.dumps({"action_type": "read_file", "path": "b.py", "explanation": "Read B 1"}),
                json.dumps({"action_type": "read_file", "path": "c.py", "explanation": "Read C 1"}),
                # Collapsed final milestone updates all three files and finishes
                json.dumps({"action_type": "patch", "path": "a.py", "search_block": "VAL_A = 1", "replace_block": "VAL_A = 2", "explanation": "Edit A"}),
                json.dumps({"action_type": "patch", "path": "b.py", "search_block": "VAL_B = 1", "replace_block": "VAL_B = 2", "explanation": "Edit B"}),
                json.dumps({"action_type": "patch", "path": "c.py", "search_block": "VAL_C = 1", "replace_block": "VAL_C = 2", "explanation": "Edit C"}),
                json.dumps({"action_type": "finish", "explanation": "All three updated"}),
            ]
            idx = {"n": 0}

            def provider(prompt: str) -> str:
                prompts.append(prompt)
                out = scripted[min(idx["n"], len(scripted) - 1)]
                idx["n"] += 1
                return out

            with patch.dict("os.environ", {"ONECODE_ENABLE_MILESTONES": "1"}):
                res = run_phased_terminal_session(
                    "Update A, B, and C to 2",
                    ws,
                    provider,
                    max_turns=10,
                    plan_turns=2,
                    auto_approved_for_eval=True,
                    rollback_on_failure=True,
                )
            self.assertEqual(res["status"], "completed")
            # 3 original milestones collapsed to 2 (M1 + M2-final).
            self.assertEqual(res["milestones_total"], 2)
            self.assertEqual(res["milestones"][-1]["id"], "M2-final")
            self.assertIn("a.py", res["milestones"][-1]["target_files"])
            self.assertIn("b.py", res["milestones"][-1]["target_files"])
            self.assertIn("c.py", res["milestones"][-1]["target_files"])
            self.assertEqual((ws / "a.py").read_text(encoding="utf-8"), "VAL_A = 2\n")
            self.assertEqual((ws / "b.py").read_text(encoding="utf-8"), "VAL_B = 2\n")
            self.assertEqual((ws / "c.py").read_text(encoding="utf-8"), "VAL_C = 2\n")


if __name__ == "__main__":
    unittest.main()

"""Offline unit tests for repository holdout suites, hygiene, and multi-repeat stats."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from benchmarks.holdout.run_holdout import aggregate_repeat_results, extract_task_run_metrics
from benchmarks.holdout.suites import load_suite, materialize_task_workspace

REPO_ROOT = Path(__file__).resolve().parents[1]


class HoldoutBenchmarkRunnerTests(unittest.TestCase):
    def test_load_suites_baselines_fail_and_hygiene_is_clean(self) -> None:
        for suite_name in ("hard_v1", "unseen_v2"):
            tasks = load_suite(suite_name)
            self.assertEqual(len(tasks), 4, f"{suite_name} must contain 4 tasks")

        sample = load_suite("hard_v1")[0]
        sample_v2 = load_suite("unseen_v2")[0]
        with tempfile.TemporaryDirectory() as td:
            for task in (sample, sample_v2):
                ws = Path(td) / task.task_id
                hashes = materialize_task_workspace(task, ws, init_git=False)
                self.assertTrue(hashes)
                env = dict(os.environ)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                proc = subprocess.run(
                    [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                    cwd=str(ws),
                    capture_output=True,
                    text=True,
                    env=env,
                )
                self.assertNotEqual(proc.returncode, 0, f"{task.task_id} baseline should fail")

        holdout_dir = REPO_ROOT / "benchmarks" / "holdout"
        forbidden_tokens = ("/Vol" + "umes/", "Mac" + "SSD", "\u9879\u76ee\u5f00\u53d1", "onecode-linux-" + "test", "work" + "buddy-exam", "sk-" + "c0cae")
        for py_file in sorted(holdout_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            for tok in forbidden_tokens:
                self.assertNotIn(tok, text, f"{py_file} contains forbidden token {tok!r}")

    def test_extract_and_aggregate_repeat_metrics(self) -> None:
        r1_t1 = extract_task_run_metrics(
            "t1",
            1,
            {
                "status": "completed",
                "reason": "agent_finished",
                "verifier_passed": True,
                "turns_completed": 8,
                "provider_retries": 1,
                "rule_telemetry": {"contract_next_target": {"triggers": 2, "next_patch": 1}},
                "steps": [
                    {"turn_index": 1, "action": {"action_type": "read_file", "path": "a.py"}, "observation": {"status": "ok"}},
                    {"turn_index": 2, "action": {"action_type": "read_file", "path": "a.py"}, "observation": {"status": "error", "reason": "repeated_read"}},
                    {"turn_index": 3, "action": {"action_type": "patch", "path": "a.py"}, "observation": {"status": "ok"}},
                    {"turn_index": 4, "action": {"action_type": "command", "command": ["python3", "-m", "unittest"]}, "observation": {"status": "ok", "exit_code": 0}},
                ],
            },
            {"prompt_tokens": 12000, "completion_tokens": 800, "total_tokens": 12800},
            passed=True,
            test_files_untampered=True,
            elapsed_seconds=5.4,
            unittest_returncode=0,
        )
        self.assertTrue(r1_t1["deliverable"])
        self.assertEqual(r1_t1["final_state_code"], 63)
        self.assertEqual(r1_t1["first_patch_turn"], 3)
        self.assertEqual(r1_t1["repeated_read_count"], 1)
        self.assertEqual(r1_t1["provider_retries"], 1)

        r2_t1 = extract_task_run_metrics(
            "t1",
            2,
            {
                "status": "halted",
                "reason": "turn_limit_exhausted",
                "verifier_passed": False,
                "turns_completed": 15,
                "provider_retries": 0,
                "rule_telemetry": {"contract_next_target": {"triggers": 3, "next_read": 2}},
                "steps": [
                    {"turn_index": 1, "action": {"action_type": "read_file", "path": "b.py"}, "observation": {"status": "ok"}},
                    {"turn_index": 2, "action": {"action_type": "command", "command": ["pytest", "-q"]}, "observation": {"status": "error", "stderr": "No module named pytest"}},
                ],
            },
            {"prompt_tokens": 20000, "completion_tokens": 1000, "total_tokens": 21000},
            passed=False,
            test_files_untampered=True,
            elapsed_seconds=9.1,
            unittest_returncode=1,
        )
        self.assertEqual(r2_t1["final_state_code"], 40)
        self.assertIsNone(r2_t1["first_patch_turn"])
        self.assertEqual(r2_t1["runner_probe_turns"], 1)

        halted_verified = extract_task_run_metrics(
            "t_halted_verified",
            1,
            {
                "status": "halted",
                "reason": "stagnation_loop",
                "verifier_passed": True,
                "turns_completed": 5,
                "steps": [],
            },
            {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            passed=True,
            test_files_untampered=True,
            elapsed_seconds=1.0,
            unittest_returncode=0,
        )
        self.assertTrue(halted_verified["verifier_passed"])
        self.assertFalse(halted_verified["deliverable"])
        self.assertEqual(halted_verified["final_state_code"], 40)

        pf_halted = extract_task_run_metrics(
            "t_pf",
            1,
            {
                "status": "halted",
                "reason": "provider_error",
                "error": "model request timed out: 524 Origin Time-out",
                "provider_failure": {
                    "status_code": 524,
                    "response_text": "very large body omitted",
                    "request_planning": {
                        "read_capacity": 12000,
                        "timeout_downgrades": [{"attempt": 2, "from_read_capacity": 36000, "to_read_capacity": 20000}],
                        "wire_dispatch": {"attempts": 1, "frozen_wire_used": True},
                        "context_evidence": {"omitted": True},
                    },
                },
                "verifier_passed": False,
                "turns_completed": 3,
                "provider_retries": 2,
                "steps": [],
            },
            {"prompt_tokens": 300, "completion_tokens": 50, "total_tokens": 350},
            passed=False,
            test_files_untampered=True,
            elapsed_seconds=12.0,
            unittest_returncode=1,
        )
        self.assertEqual(pf_halted["final_error"], "model request timed out: 524 Origin Time-out")
        self.assertEqual(
            pf_halted["provider_failure_summary"],
            {
                "status_code": 524,
                "request_planning": {
                    "read_capacity": 12000,
                    "timeout_downgrades": [{"attempt": 2, "from_read_capacity": 36000, "to_read_capacity": 20000}],
                    "wire_dispatch": {"attempts": 1, "frozen_wire_used": True},
                },
            },
        )
        self.assertIsNone(r1_t1["provider_failure_summary"])
        self.assertEqual(r1_t1["final_error"], "")

        summary = aggregate_repeat_results([r1_t1, r2_t1], repeats=2)
        self.assertEqual(summary["repeats"], 2)
        self.assertEqual(summary["pass_counts_per_repeat"], [1, 0])
        self.assertEqual(summary["pass_rate_mean"], 0.5)
        self.assertEqual(summary["deliverable_rate_mean"], 0.5)
        self.assertEqual(summary["turns_min"], 8)
        self.assertEqual(summary["turns_max"], 15)
        self.assertEqual(summary["tokens_min"], 12800)
        self.assertEqual(summary["tokens_max"], 21000)
        self.assertEqual(summary["runner_probe_turns_total"], 1)
        self.assertEqual(summary["provider_retries_total"], 1)
        self.assertEqual(summary["rule_telemetry_totals"]["contract_next_target"]["triggers"], 5)
        self.assertEqual(summary["rule_telemetry_totals"]["contract_next_target"]["next_patch"], 1)


if __name__ == "__main__":
    unittest.main()

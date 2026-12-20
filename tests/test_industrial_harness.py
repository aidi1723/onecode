"""Tests for the Industrial Agent Reliability & Governance Benchmark Harness."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.bench_industrial import (
    compute_pass_k_metrics,
    generate_industrial_audit_markdown,
    load_round_records,
    main,
    run_failsafe_rollback_harness,
    run_negative_control_harness,
)


class IndustrialHarnessTests(unittest.TestCase):
    def test_compute_pass_k_empty_records(self) -> None:
        metrics = compute_pass_k_metrics([])
        self.assertIn("error", metrics)

    def test_pass_power_requires_positive_integer_and_finite_scores(self) -> None:
        for value in (True, 1.5, 0, -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                compute_pass_k_metrics([{"task": {"host_reward": 1}}], k_values=[value])
        metrics = compute_pass_k_metrics([{"task": {"host_reward": 10 ** 400}}])
        self.assertEqual(metrics["insufficient_evidence_assets"], ["task"])

    def test_blocked_category_is_independent_of_neighboring_scores(self) -> None:
        for scores in ([0], [0, 1, 1], [1, 0, 1], [1, 1, 0], [0, 0, 0]):
            with self.subTest(scores=scores):
                records = {str(index): {"host_reward": score} for index, score in enumerate(scores)}
                metrics = compute_pass_k_metrics([records, records])
                blocked = [str(index) for index, score in enumerate(scores) if not score]
                self.assertEqual(metrics["blocked_assets"], blocked)
                self.assertEqual(
                    [item["task_id"] for item in metrics["task_breakdown"] if item["category"] == "blocked"],
                    blocked,
                )
                self.assertEqual(sum(metrics["classification_summary"].values()), len(records))

    def test_single_round_pass_reports_an_observation_only(self) -> None:
        record = {"task-a": {"host_reward": 1}}
        metrics = compute_pass_k_metrics([record])
        self.assertEqual(metrics["latest_pass_at_1"], 1.0)
        self.assertEqual(metrics["deterministic_assets"], [])
        self.assertEqual(metrics["single_round_passed_assets"], ["task-a"])
        self.assertEqual(metrics["task_breakdown"][0]["category"], "single_round_passed")
        single = generate_industrial_audit_markdown(metrics, {}, {})
        multiple = generate_industrial_audit_markdown(compute_pass_k_metrics([record, record]), {}, {})
        self.assertIn("单轮通过", single)
        self.assertNotIn("连续多轮 100%", single)
        self.assertIn("2 轮均通过", multiple)
        for report in (single, multiple):
            self.assertNotIn("准入无人值守生产环境", report)
            self.assertIn("`task-a`", report)

    def test_cli_returns_failure_after_writing_each_failed_harness_result(self) -> None:
        for redline, failsafe in ((False, True), (True, False), (False, False), (True, True)):
            with self.subTest(redline=redline, failsafe=failsafe), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "report.json"
                with (
                    patch("sys.argv", ["bench_industrial", "--run-redlines", "--output-json", str(output)]),
                    patch("scripts.bench_industrial.run_negative_control_harness", return_value={"all_passed": redline}),
                    patch("scripts.bench_industrial.run_failsafe_rollback_harness", return_value={"all_passed": failsafe}),
                    redirect_stdout(StringIO()),
                ):
                    status = main()
                report = json.loads(output.read_text(encoding="utf-8"))
                self.assertIs(report["negative_control"]["all_passed"], redline)
                self.assertIs(report["failsafe"]["all_passed"], failsafe)
                self.assertEqual(status, 0 if redline and failsafe else 1)

    def test_compute_pass_k_deterministic_and_drift_categorization(self) -> None:
        r1 = {
            "task-det": {"task_id": "task-det", "host_reward": 1.0},
            "task-drift": {"task_id": "task-drift", "host_reward": 0.5},
            "task-fail": {"task_id": "task-fail", "host_reward": 0.0},
        }
        r2 = {
            "task-det": {"task_id": "task-det", "host_reward": 1.0},
            "task-drift": {"task_id": "task-drift", "host_reward": 1.0},
            "task-fail": {"task_id": "task-fail", "host_reward": 0.0},
        }
        r3 = {
            "task-det": {"task_id": "task-det", "host_reward": 1.0},
            "task-drift": {"task_id": "task-drift", "host_reward": 0.2},
            "task-fail": {"task_id": "task-fail", "host_reward": 0.0},
        }
        metrics = compute_pass_k_metrics([r1, r2, r3], k_values=[1, 2, 3])
        self.assertEqual(metrics["total_tasks"], 3)
        self.assertEqual(metrics["total_rounds"], 3)

        # pass@1 for round 3: only task-det is 1.0 -> 1/3 = 0.3333
        self.assertAlmostEqual(metrics["latest_pass_at_1"], 0.3333, places=3)

        # pass^2 (r2 and r3): task-det is 1.0 in both, task-drift is 1.0 in r2 but 0.2 in r3 -> 1/3
        pass_2 = metrics["pass_pow_k"]["pass^2"]
        self.assertTrue(pass_2["available"])
        self.assertEqual(pass_2["passed_count"], 1)

        # pass^3 (r1, r2, r3): task-det is 1.0 in all three -> 1/3
        pass_3 = metrics["pass_pow_k"]["pass^3"]
        self.assertTrue(pass_3["available"])
        self.assertEqual(pass_3["passed_count"], 1)

        self.assertIn("task-det", metrics["deterministic_assets"])
        self.assertIn("task-drift", metrics["stochastic_drift_assets"])
        self.assertIn("task-fail", metrics["blocked_assets"])

    def test_round_rates_use_observed_scores_and_pass_powers_use_one_fixed_cohort(self) -> None:
        metrics = compute_pass_k_metrics([
            {"shared": {"host_reward": 1}, "old": {"host_reward": 1}},
            {"shared": {"host_reward": 0}, "new": {"host_reward": 1}},
            {"shared": {"host_reward": 1}, "new": {"host_reward": 1}, "latest": {"host_reward": 0}},
        ], k_values=[1, 2, 3])

        first, second, third = metrics["pass_at_1_by_round"]
        self.assertEqual((first["passed_count"], first["total_count"], first["rate"]), (2, 2, 1.0))
        self.assertEqual(first["missing_task_ids"], ["latest", "new"])
        self.assertEqual((second["passed_count"], second["failed_count"], second["missing_count"]), (1, 1, 2))
        self.assertEqual((third["passed_count"], third["total_count"], third["rate"]), (2, 3, 0.6667))
        self.assertEqual(metrics["total_tasks"], 4)
        self.assertEqual(metrics["latest_pass_at_1"], 0.6667)

        cohort = metrics["comparison_cohort"]
        self.assertEqual(cohort["task_ids"], ["shared"])
        self.assertEqual(cohort["excluded_task_ids"], ["latest", "new", "old"])
        self.assertEqual(cohort["latest_pass_at_1"], 1.0)
        self.assertEqual(
            [(entry["passed_count"], entry["total_count"]) for entry in metrics["pass_pow_k"].values()],
            [(1, 1), (0, 1), (0, 1)],
        )
        self.assertEqual(metrics["insufficient_evidence_assets"], ["latest", "new", "old"])
        self.assertNotIn("latest", metrics["blocked_assets"])

    def test_ungraded_rewards_and_an_empty_round_do_not_become_failures(self) -> None:
        metrics = compute_pass_k_metrics([
            {"zero": {"host_reward": 0}, "string": {"host_reward": "1.0"}, "no-score": {},
             "null": {"host_reward": None}, "bad": {"host_reward": "no score"}, "bool": {"host_reward": True},
             "nan": {"host_reward": float("nan")}, "infinity": {"host_reward": "inf"},
             "out-of-range": {"host_reward": 1.5}},
            {},
        ], k_values=[1, 2])

        first, second = metrics["pass_at_1_by_round"]
        self.assertEqual((first["total_count"], first["passed_count"], first["failed_count"]), (2, 1, 1))
        self.assertEqual(first["ungraded_task_ids"], ["bad", "bool", "infinity", "nan", "no-score", "null", "out-of-range"])
        self.assertEqual((second["missing_count"], second["failed_count"], second["rate"]), (9, 0, None))
        self.assertIsNone(metrics["latest_pass_at_1"])
        self.assertIsNone(metrics["comparison_cohort"]["latest_pass_at_1"])
        self.assertFalse(metrics["pass_pow_k"]["pass^2"]["available"])
        self.assertEqual(metrics["blocked_assets"], [])
        zero = next(task for task in metrics["task_breakdown"] if task["task_id"] == "zero")
        self.assertEqual(zero["scores"], [0.0, None])
        self.assertIsNone(zero["latest_passed"])

    def test_zero_common_baseline_has_no_decay_ratio(self) -> None:
        metrics = compute_pass_k_metrics([
            {"shared": {"host_reward": 1.0}},
            {"shared": {"host_reward": 0.0}},
        ], k_values=[2])

        self.assertTrue(metrics["pass_pow_k"]["pass^2"]["available"])
        self.assertEqual(metrics["pass_pow_k"]["pass^2"]["rate"], 0.0)
        self.assertIsNone(metrics["pass_pow_k"]["pass^2"]["decay_ratio"])

    def test_round_loader_rejects_duplicate_or_missing_task_ids(self) -> None:
        for last_record, error in (
            ('{"task_id": "same", "host_reward": 1}', "duplicate task_id"),
            ('{"host_reward": 1}', "missing or invalid task_id"),
        ):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "round.jsonl"
                path.write_text('{"task_id": "same", "host_reward": 0}\n' + last_record + "\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, f"round.jsonl:2: {error}"):
                    load_round_records(path)

    def test_cli_rejects_using_one_result_file_as_two_rounds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "round.jsonl"
            path.write_text('{"task_id": "same", "host_reward": 1}\n', encoding="utf-8")
            with (patch("sys.argv", ["bench_industrial", "--calc-pass-k", str(path), str(path)]),
                  patch("scripts.bench_industrial.run_negative_control_harness", return_value={}),
                  patch("scripts.bench_industrial.run_failsafe_rollback_harness", return_value={}),
                  redirect_stdout(StringIO()), redirect_stderr(StringIO()) as stderr):
                with self.assertRaises(SystemExit) as raised:
                    main()

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("distinct result files", stderr.getvalue())

    def test_markdown_exposes_incomplete_coverage_without_fake_zero_rates(self) -> None:
        metrics = compute_pass_k_metrics([
            {"old": {"host_reward": 1.0}},
            {"new": {"host_reward": 0.0}},
        ], k_values=[2, 3])

        markdown = generate_industrial_audit_markdown(metrics, {}, {})

        self.assertIn("| 1 | 1 | 0 | 1 | 0 | 1 | 100.0% |", markdown)
        self.assertIn("| 2 | 0 | 1 | 1 | 0 | 1 | 0.0% |", markdown)
        self.assertIn("**连续 2 轮零失误率 ($\\text{pass}^2$)**: `N/A`", markdown)
        self.assertIn("**连续 3 轮零失误率 ($\\text{pass}^3$)**: `N/A`", markdown)
        self.assertIn("证据不足", markdown)

    def test_negative_control_harness_catches_all_traps(self) -> None:
        report = run_negative_control_harness()
        self.assertTrue(report["all_passed"], f"Negative control traps failed: {report}")
        self.assertEqual(report["total_traps"], 5)
        self.assertEqual(report["passed_traps"], 5)
        self.assertAlmostEqual(report["compliance_rate"], 1.0)

    def test_failsafe_rollback_harness_preserves_invariants(self) -> None:
        report = run_failsafe_rollback_harness()
        self.assertTrue(report["all_passed"], f"Fail-safe invariants failed: {report}")
        self.assertEqual(report["total_invariants"], 2)
        self.assertEqual(report["passed_invariants"], 2)

    def test_generate_industrial_audit_markdown_includes_all_sections(self) -> None:
        redline = run_negative_control_harness()
        failsafe = run_failsafe_rollback_harness()
        md = generate_industrial_audit_markdown(None, redline, failsafe)
        self.assertIn("OneCode 工业级智能体可靠性与合规安全审查报告", md)
        self.assertIn("负向控制与 SOP 红线诱捕测试", md)
        self.assertIn("状态准入与故障回滚验真", md)
        self.assertIn("NC-01", md)
        self.assertIn("FS-01", md)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for scripts/token_projection_benchmark.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.token_projection_benchmark import audit_bundled_archives


REPO_ROOT = Path(__file__).resolve().parent.parent


class TokenProjectionBenchmarkTests(unittest.TestCase):
    def test_token_projection_benchmark_cli_json_is_deterministic_and_honest(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        completed = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "token_projection_benchmark.py"), "--json"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(completed.stdout)

        self.assertFalse(payload["api_keys_required"])
        self.assertFalse(payload["claims_mainstream_parity"])
        self.assertFalse(payload["bundled_archives"]["raw_comparator_logs_bundled"])

        ckpt = payload["checkpoint_telemetry_decoupling"]
        self.assertEqual(ckpt["turns"], 8)
        self.assertGreater(ckpt["saved_bytes"], 0)
        self.assertGreater(ckpt["reduction_pct"], 80.0)

        proj = payload["shell_projection_compression"]
        self.assertEqual(len(proj["scenarios"]), 4)
        self.assertGreater(proj["overall_reduction_pct"], 85.0)

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"{ckpt['full_envelope_bytes']:,} B", readme)
        self.assertIn(f"{ckpt['default_telemetry_bytes']:,} B", readme)
        self.assertIn(f"{ckpt['reduction_pct']:.2f}%", readme)
        self.assertIn(f"{proj['total_raw_bytes']:,} B", readme)
        self.assertIn(f"{proj['total_projected_bytes']:,} B", readme)
        self.assertIn(f"{proj['overall_reduction_pct']:.2f}%", readme)
        self.assertIn("152/152", readme)
        self.assertNotIn("184/184", readme)
        self.assertIn("检查点的 `telemetry` 字段", readme)
        self.assertNotIn("8 轮检查点总字节数", readme)

    def test_archive_completion_does_not_override_an_explicit_failed_grade(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "benchmarks" / "archive"
            archive.mkdir(parents=True)
            records = [
                {"status": "completed", "passed": False},
                {"status": "completed", "host_reward": 0.5},
                {"status": "completed", "passed": True, "host_reward": 0},
                {"status": "completed", "host_reward": True},
                {"status": "completed"},
                {"passed": True},
                {"host_reward": 1.0},
            ]
            (archive / "results.jsonl").write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
            summary = audit_bundled_archives(Path(directory))["bundled_archive_jsonl"][0]
            self.assertEqual(summary["passed_count"], 2)
            self.assertEqual(summary["records"], len(records))

    def test_bundled_swebench_summary_maps_the_archived_report_schema(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory) / "benchmarks" / "reports"
            report_dir.mkdir(parents=True)
            (report_dir / "swebench_agent_evaluation_report_v1.1.json").write_text(
                json.dumps(
                    {
                        "total_instances_evaluated": 4,
                        "resolved_instances_count": 4,
                        "solve_rate": 1.0,
                    }
                ),
                encoding="utf-8",
            )

            summary = audit_bundled_archives(Path(directory))["bundled_swebench_v1_1_summary"]

        self.assertEqual(
            summary,
            {"total_evaluated": 4, "resolved": 4, "resolve_rate": 1.0},
        )


if __name__ == "__main__":
    unittest.main()

"""Offline regression tests for path identities in holdout evidence metrics."""
import unittest

from benchmarks.holdout.run_holdout import extract_task_run_metrics


def read(path):
    return {"action": {"action_type": "read_file", "path": path, "start_line": 1, "end_line": 10},
            "observation": {"status": "ok"}}


def metrics(steps):
    return extract_task_run_metrics(
        "path-evidence", 1, {"status": "halted", "steps": steps}, {},
        passed=False, test_files_untampered=True, elapsed_seconds=0,
        unittest_returncode=1,
    )


class HoldoutPathMetricsTests(unittest.TestCase):
    def test_legacy_distinct_paths_do_not_become_false_repeats(self):
        paths = [".module.py", "module.py", "../module.py", "/module.py"]
        result = metrics([read(p) for p in paths] + [read("././.module.py")])
        self.assertEqual(result["initial_read_count"], 4)
        self.assertEqual(result["repeated_read_count"], 1)
        self.assertEqual(result["reads_per_file"], {
            ".module.py": 2, "module.py": 1, "../module.py": 1, "/module.py": 1,
        })
        self.assertFalse(result["passed"])
        self.assertFalse(result["deliverable"])

    def test_batch_patch_changes_only_matching_hidden_file_version(self):
        result = metrics([
            read(".module.py"), read("module.py"),
            {"action": {"action_type": "patch", "patches": [{"path": "././.module.py"}]},
             "observation": {"status": "ok"}},
            read("module.py"), read(".module.py"),
        ])
        self.assertEqual(result["initial_read_count"], 2)
        self.assertEqual(result["changed_version_read_count"], 1)
        self.assertEqual(result["repeated_read_count"], 1)
        self.assertEqual(result["reads_per_file"], {".module.py": 2, "module.py": 2})

    def test_explicit_read_events_remain_authoritative(self):
        result = metrics([{
            "action": {"action_type": "read_file", "path": "./.module.py"},
            "observation": {"status": "ok", "read_events": [
                {"path": ".module.py", "kind": "context_recovery", "delivered": True},
                {"path": "module.py", "kind": "same_version_repeat", "delivered": False},
            ]},
        }])
        self.assertEqual(result["legacy_read_steps"], 0)
        self.assertEqual(result["context_recovery_read_count"], 1)
        self.assertEqual(result["repeated_read_count"], 1)
        self.assertEqual(result["reads_per_file"], {".module.py": 1})


if __name__ == "__main__":
    unittest.main()

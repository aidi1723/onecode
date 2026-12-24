"""Structured verification remains versioned evidence, never a success-string heuristic."""
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.verification_evidence import (
    TestOutcome,
    VerificationLedger,
    VerificationRun,
    compare_verification_runs,
    run_verified_unittest,
    snapshot_verification_files,
)


def evidence(*, outcomes=None, source=None, tests=None, collected=None, **updates):
    result = VerificationRun(
        run_id="r1", command=("python", "-m", "unittest"), cwd="/workspace",
        selection=(), source_hashes=source or {"app.py": "old"},
        test_hashes=tests or {"test_app.py": "test-v1"}, environment_id="env-1",
        collected_ids=tuple(collected or ("test.A", "test.B")),
        outcomes=tuple(outcomes or (TestOutcome("test.A", "passed"), TestOutcome("test.B", "failed"))),
        returncode=1, completed=True, trusted_runner=True,
    )
    return replace(result, **updates)


class VerificationComparisonTests(unittest.TestCase):
    def test_changed_source_with_rerun_preserved_passes_is_progress(self):
        old = evidence()
        new = evidence(source={"app.py": "new"}, outcomes=[TestOutcome("test.A", "passed"), TestOutcome("test.B", "passed")], returncode=0)
        check = compare_verification_runs(old, new)
        self.assertTrue(check.comparable)
        self.assertTrue(check.progress)
        self.assertEqual(check.new_passed, ("test.B",))

    def test_larger_pass_count_cannot_hide_regression(self):
        old = evidence(collected=["test.A", "test.B", "test.C"])
        new = evidence(collected=["test.A", "test.B", "test.C"], outcomes=[TestOutcome("test.A", "failed"), TestOutcome("test.B", "passed"), TestOutcome("test.C", "passed")])
        check = compare_verification_runs(old, new)
        self.assertFalse(check.progress)
        self.assertEqual(check.lost_passed, ("test.A",))

    def test_partial_rerun_never_unions_historical_passes(self):
        old = evidence()
        new = evidence(outcomes=[TestOutcome("test.B", "passed")], collected=["test.B"], selection=("test.B",), returncode=0)
        check = compare_verification_runs(old, new)
        self.assertFalse(check.comparable)
        self.assertFalse(check.progress)
        self.assertEqual(check.unknown_previous_passes, ("test.A",))

    def test_skip_and_test_deletion_are_not_progress(self):
        old = evidence()
        skipped = evidence(outcomes=[TestOutcome("test.A", "skipped"), TestOutcome("test.B", "passed")])
        self.assertFalse(compare_verification_runs(old, skipped).progress)
        deleted = evidence(tests={"test_app.py": "test-v2"}, outcomes=[TestOutcome("test.A", "passed")], collected=["test.A"])
        self.assertFalse(compare_verification_runs(old, deleted).comparable)

    def test_changing_failed_tests_to_skips_cannot_hide_behind_other_progress(self):
        old = evidence(outcomes=[TestOutcome("test.A", "failed"), TestOutcome("test.B", "failed")])
        new = evidence(outcomes=[TestOutcome("test.A", "skipped"), TestOutcome("test.B", "passed")], returncode=0)
        self.assertFalse(compare_verification_runs(old, new).progress)

    def test_duplicate_outcome_and_exit_inconsistency_reject_progress(self):
        old = evidence()
        duplicate = evidence(outcomes=[TestOutcome("test.A", "passed"), TestOutcome("test.A", "failed"), TestOutcome("test.B", "passed")])
        self.assertFalse(compare_verification_runs(old, duplicate).progress)
        nonzero = evidence(outcomes=[TestOutcome("test.A", "passed"), TestOutcome("test.B", "passed")], returncode=2)
        self.assertFalse(compare_verification_runs(old, nonzero).progress)
        zero = evidence(returncode=0)
        self.assertFalse(compare_verification_runs(old, zero).comparable)

    def test_incomplete_dependency_graph_never_keeps_stale_passes_current(self):
        ledger = VerificationLedger()
        ledger.record(evidence(source={"app.py": "old", "util.py": "same"}))
        status = ledger.freshness({"app.py": "new", "util.py": "same"}, test_hashes={"test_app.py": "test-v1"}, environment_id="env-1", dependencies={"test.A": {"util.py"}}, dependencies_complete=False)
        self.assertEqual(status["test.A"], "stale")
        absent = ledger.freshness({"app.py": "new", "util.py": "same"}, test_hashes={"test_app.py": "test-v1"}, environment_id="env-1", dependencies={"test.A": {"missing.py"}}, dependencies_complete=True)
        self.assertEqual(absent["test.A"], "stale")

    def test_failure_to_execution_error_cannot_hide_behind_other_passes(self):
        old = evidence(outcomes=[TestOutcome("test.A", "failed"), TestOutcome("test.B", "failed")])
        new = evidence(outcomes=[TestOutcome("test.A", "error"), TestOutcome("test.B", "passed")])
        self.assertFalse(compare_verification_runs(old, new).progress)

    def test_changed_subtest_collection_cannot_manufacture_progress(self):
        old = evidence(outcomes=[TestOutcome("test.A", "passed"), TestOutcome("test.B", "failed"), TestOutcome("test.B (n=1)", "failed", parent_id="test.B")])
        new = evidence(outcomes=[TestOutcome("test.A", "passed"), TestOutcome("test.B", "passed"), TestOutcome("test.B (n=2)", "passed", parent_id="test.B")], returncode=0)
        self.assertFalse(compare_verification_runs(old, new).comparable)
        self.assertFalse(compare_verification_runs(old, new).progress)

    def test_environment_change_and_collection_error_block_comparison(self):
        old = evidence()
        self.assertFalse(compare_verification_runs(old, evidence(environment_id="env-2")).comparable)
        self.assertFalse(compare_verification_runs(old, evidence(collection_errors=("import failed",))).comparable)
        self.assertFalse(compare_verification_runs(old, evidence(trusted_runner=False)).comparable)

    def test_ledger_marks_unrun_evidence_stale_after_unknown_dependency_change(self):
        ledger = VerificationLedger()
        ledger.record(evidence())
        status = ledger.freshness({"app.py": "new"}, test_hashes={"test_app.py": "test-v1"}, environment_id="env-1")
        self.assertEqual(status, {"test.A": "stale", "test.B": "stale"})

    def test_known_complete_dependencies_can_preserve_unaffected_evidence(self):
        ledger = VerificationLedger()
        ledger.record(evidence(source={"app.py": "old", "util.py": "same"}))
        status = ledger.freshness({"app.py": "new", "util.py": "same"}, test_hashes={"test_app.py": "test-v1"}, environment_id="env-1", dependencies={"test.A": {"util.py"}}, dependencies_complete=True)
        self.assertEqual(status["test.A"], "current")
        self.assertEqual(status["test.B"], "stale")

    def test_ledger_does_not_treat_corrupt_exit_evidence_as_current(self):
        ledger = VerificationLedger()
        ledger.record(evidence(outcomes=[TestOutcome("test.A", "passed"), TestOutcome("test.B", "passed")], returncode=2))
        self.assertEqual(ledger.freshness({"app.py": "old"}, test_hashes={"test_app.py": "test-v1"}, environment_id="env-1"), {"test.A": "unknown", "test.B": "unknown"})

    def test_ledger_keeps_latest_actual_result_and_persists(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "ledger.jsonl"
            ledger = VerificationLedger(path)
            ledger.record(evidence())
            ledger.record(evidence(run_id="r2", collected=["test.B"], outcomes=[TestOutcome("test.B", "passed")], source={"app.py": "new"}, returncode=0))
            status = ledger.freshness({"app.py": "new"}, test_hashes={"test_app.py": "test-v1"}, environment_id="env-1")
            self.assertEqual(status, {"test.A": "stale", "test.B": "current"})
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([row["run_id"] for row in rows], ["r1", "r2"])
            restored = VerificationLedger(path)
            self.assertEqual(restored.runs, ledger.runs)


class StructuredRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name) / "workspace"
        self.ws.mkdir()
        self.out = Path(self.tmp.name) / "evidence.json"

    def run_suite(self, code, args=(), **kwargs):
        (self.ws / "test_app.py").write_text(code)
        return run_verified_unittest(self.ws, ("python", "-m", "unittest", *args), evidence_path=self.out, **kwargs)

    def test_structured_outcomes_ignore_forged_stdout_and_capture_subtests(self):
        run = self.run_suite('''import unittest
class TestApp(unittest.TestCase):
    def test_good(self):
        print("999 passed")
    def test_sub(self):
        for n in range(2):
            with self.subTest(n=n):
                self.assertEqual(n, 0)
    @unittest.skip("not available")
    def test_skip(self): pass
    @unittest.expectedFailure
    def test_xfail(self): self.fail("expected")
    @unittest.expectedFailure
    def test_unexpected(self): pass
''')
        self.assertTrue(run.trusted_runner)
        self.assertTrue(run.completed)
        self.assertNotEqual(run.returncode, 0)
        statuses = {row.test_id: row.status for row in run.outcomes}
        self.assertEqual(statuses["test_app.TestApp.test_good"], "passed")
        self.assertEqual(statuses["test_app.TestApp.test_sub"], "failed")
        self.assertEqual(statuses["test_app.TestApp.test_sub (n=1)"], "failed")
        self.assertEqual(statuses["test_app.TestApp.test_skip"], "skipped")
        self.assertEqual(statuses["test_app.TestApp.test_xfail"], "xfail")
        self.assertEqual(statuses["test_app.TestApp.test_unexpected"], "unexpected_success")
        self.assertIn("999 passed", run.stdout)
        self.assertEqual(json.loads(self.out.read_text())["run_id"], run.run_id)
        self.assertTrue(self.out.with_suffix(".events.jsonl").exists())

    def test_failed_import_records_collection_failure(self):
        run = self.run_suite("raise ImportError('broken import')\n")
        self.assertTrue(run.collection_errors)
        self.assertFalse(compare_verification_runs(run, run).comparable)

    def test_selected_run_has_exact_collection(self):
        run = self.run_suite('''import unittest
class TestApp(unittest.TestCase):
    def test_a(self): pass
    def test_b(self): pass
''', ("test_app.TestApp.test_a",))
        self.assertEqual(run.collected_ids, ("test_app.TestApp.test_a",))
        self.assertEqual(run.returncode, 0)

    def test_inflight_source_mutation_invalidates_evidence(self):
        (self.ws / "app.py").write_text("x = 1\n")
        run = self.run_suite('''import pathlib, unittest
class TestApp(unittest.TestCase):
    def test_mutate(self): pathlib.Path('app.py').write_text('x = 2\\n')
''')
        self.assertFalse(run.trusted_runner)
        self.assertIn("source_changed_during_verification", run.errors)

    def test_timeout_keeps_partial_events_and_records_unknown(self):
        run = self.run_suite('''import time, unittest
class TestApp(unittest.TestCase):
    def test_a(self): pass
    def test_b(self): time.sleep(10)
''', timeout=0.6)
        self.assertFalse(run.completed)
        self.assertIn("timeout", run.errors)
        self.assertTrue(self.out.exists())
        self.assertIn("test_app.TestApp.test_a", {row.test_id for row in run.outcomes})

    def test_failfast_preserves_selection_and_marks_unrun_unknown(self):
        run = self.run_suite("import unittest\nclass TestApp(unittest.TestCase):\n    def test_a(self): self.fail('stop')\n    def test_b(self): pass\n", ("-f",))
        statuses = {row.test_id: row.status for row in run.outcomes}
        self.assertEqual(statuses["test_app.TestApp.test_b"], "unknown")
        self.assertFalse(compare_verification_runs(run, run).comparable)

    def test_zero_collected_is_explicitly_unknown(self):
        run = self.run_suite("# no test cases\n")
        self.assertEqual(run.collected_ids, ())
        self.assertIn("empty_collection", run.errors)
        self.assertFalse(run.trusted_runner)
        self.assertFalse(compare_verification_runs(run, run).comparable)

    def test_sensitive_environment_never_reaches_durable_events_or_output(self):
        token = "known-test-only-sensitive-value"
        run = self.run_suite("import os, unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        print(os.environ['EXAMPLE_API_KEY'])\n        self.fail(os.environ['EXAMPLE_API_KEY'])\n", env={**os.environ, "EXAMPLE_API_KEY": token})
        self.assertNotIn(token, self.out.read_text())
        self.assertNotIn(token, self.out.with_suffix(".events.jsonl").read_text())
        self.assertNotIn(token, run.stdout + run.stderr)
        self.assertIn("[REDACTED]", run.stdout)

    def test_explicit_redactor_applies_to_run_and_ledger_persistence(self):
        def redact(value):
            if isinstance(value, str): return value.replace("specific-marker", "[REDACTED]")
            if isinstance(value, dict): return {k: redact(v) for k,v in value.items()}
            if isinstance(value, (list, tuple)): return [redact(v) for v in value]
            return value
        run = self.run_suite("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail('specific-marker')\n", redact=redact)
        self.assertNotIn("specific-marker", self.out.read_text())
        self.assertNotIn("specific-marker", self.out.with_suffix(".events.jsonl").read_text())
        ledger_path = Path(self.tmp.name) / "ledger.jsonl"
        ledger = VerificationLedger(ledger_path, redact=redact)
        ledger.record(replace(run, stdout="specific-marker"))
        self.assertNotIn("specific-marker", ledger_path.read_text())

    def test_env_redactor_ignores_boolean_auth_env_flags(self):
        from onecode.kernel.verification_evidence import _redactor

        clean = _redactor({"ONECODE_ALLOW_UNAUTHENTICATED": "true", "REAL_API_KEY": "super-secret-value"})
        self.assertEqual(
            clean('{"completed":true,"integrity":true,"token":"super-secret-value"}'),
            '{"completed":true,"integrity":true,"token":"[REDACTED]"}',
        )

    def test_environment_changes_are_hashed_without_exposing_secrets(self):
        code = "import unittest\nclass TestApp(unittest.TestCase):\n    def test_ok(self): pass\n"
        first = self.run_suite(code, env={**os.environ, "PRIVATE_TOKEN": "alpha-sensitive"})
        second = self.run_suite(code, env={**os.environ, "PRIVATE_TOKEN": "beta-sensitive"})
        self.assertNotEqual(first.environment_id, second.environment_id)
        self.assertNotIn("beta-sensitive", self.out.read_text())
        self.assertFalse(compare_verification_runs(first, second).comparable)
        self.assertFalse(second.tamper_resistant)
        self.assertEqual(second.evidence_origin, "controlled_unittest_observer")

    def test_configuration_changes_make_validation_incomparable(self):
        code = "import unittest\nclass TestApp(unittest.TestCase):\n    def test_ok(self): pass\n"
        (self.ws / "pyproject.toml").write_text('[tool.example]\nmode="old"\n')
        first = self.run_suite(code)
        (self.ws / "pyproject.toml").write_text('[tool.example]\nmode="new"\n')
        second = self.run_suite(code)
        self.assertNotEqual(first.environment_id, second.environment_id)
        self.assertFalse(compare_verification_runs(first, second).comparable)

    def test_unsupported_command_is_not_executed(self):
        with self.assertRaises(ValueError):
            run_verified_unittest(self.ws, ("python", "-c", "print('passed')"), evidence_path=self.out)
        self.assertFalse(self.out.exists())

    def test_external_test_source_is_not_treated_as_bound(self):
        external = Path(self.tmp.name) / "external"
        external.mkdir()
        (external / "external_checks.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")
        run = run_verified_unittest(self.ws, ("python", "-m", "unittest", "external_checks"), evidence_path=self.out, env={**os.environ, "PYTHONPATH": str(external)})
        self.assertIn("unbound_collected_test_source", run.errors)
        self.assertFalse(run.trusted_runner)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFO")
    def test_fifo_does_not_block_source_snapshot(self):
        os.mkfifo(self.ws / "fixture.pipe")
        self.assertNotIn("fixture.pipe", snapshot_verification_files(self.ws)[0])

    def test_custom_discovery_binds_actual_collected_test_source(self):
        target = self.ws / "checks.py"
        target.write_text("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail('old')\n")
        command = ("python", "-m", "unittest", "discover", "-p", "checks*.py")
        first = run_verified_unittest(self.ws, command, evidence_path=self.out)
        self.assertIn("checks.py", first.test_hashes)
        target.write_text("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")
        second = run_verified_unittest(self.ws, command, evidence_path=self.out)
        self.assertFalse(compare_verification_runs(first, second).comparable)

    def test_load_tests_helper_definitions_are_bound(self):
        (self.ws / "helpers.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")
        run = self.run_suite("from helpers import T\ndef load_tests(loader, tests, pattern):\n    return loader.loadTestsFromTestCase(T)\n")
        self.assertIn("helpers.py", run.test_hashes)
        self.assertEqual(run.returncode, 0)

    def test_duplicate_subtest_identity_is_explicitly_untrusted(self):
        run = self.run_suite("import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        for n in [0,1]:\n            with self.subTest(): self.assertEqual(n,1)\n")
        self.assertIn("duplicate_subtest_identity", run.errors)
        self.assertFalse(run.trusted_runner)
        self.assertFalse(compare_verification_runs(run, run).comparable)

    def test_default_discovery_patterns_and_local_data_are_hashed(self):
        (self.ws / "testSomething.py").write_text("import unittest")
        (self.ws / "fixture.csv").write_text("name,count\nexample,2\n")
        (self.ws / "fixture.bin").write_bytes(b"\x01\x02")
        source, tests = snapshot_verification_files(self.ws)
        self.assertIn("testSomething.py", tests)
        self.assertIn("fixture.csv", source)
        self.assertIn("fixture.bin", source)
        before = source["fixture.csv"]
        (self.ws / "fixture.csv").write_text("name,count\nexample,3\n")
        self.assertNotEqual(snapshot_verification_files(self.ws)[0]["fixture.csv"], before)

    def test_snapshots_exclude_secrets_cache_and_outside_symlinks(self):
        (self.ws / "app.py").write_text("x=1")
        (self.ws / ".env").write_text("SECRET=hidden")
        (self.ws / "test_app.py").write_text("import unittest")
        (self.ws / "alias.py").symlink_to(Path(self.tmp.name) / "elsewhere.py")
        (Path(self.tmp.name) / "elsewhere.py").write_text("secret")
        source, tests = snapshot_verification_files(self.ws)
        self.assertEqual(set(source), {"app.py", "test_app.py"})
        self.assertEqual(set(tests), {"test_app.py"})
        before = source["app.py"]
        old_stat = (self.ws / "app.py").stat()
        (self.ws / "app.py").write_text("x=2")
        os.utime(self.ws / "app.py", ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        self.assertNotEqual(snapshot_verification_files(self.ws)[0]["app.py"], before)


if __name__ == "__main__":
    unittest.main()

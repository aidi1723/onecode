"""Regression coverage for declared target scope and current-content evidence."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

from onecode.kernel.terminal_prompt_projection import _is_test_command, _parse_test_assertion_counts
from onecode.kernel.verifier import VerifierSpec


FULL_COMMAND = (sys.executable, "-m", "unittest", "discover", "-s", "tests")
FULL_PASS = "..\n----------------------------------------------------------------------\nRan 2 tests in 0.001s\n\nOK\n"


class TestAssertionCountHygiene(unittest.TestCase):
    def counts(self, text: str, code: int = 0, command: tuple[str, ...] = FULL_COMMAND):
        return _parse_test_assertion_counts(command, "", text, code)

    def test_zero_tests_stays_zero(self):
        self.assertEqual(self.counts("Ran 0 tests in 0.000s\n\nOK\n"), (0, 0))

    def test_skipped_tests_are_not_passed(self):
        self.assertEqual(self.counts("Ran 2 tests in 0.001s\n\nOK (skipped=1)\n"), (1, 2))

    def test_unittest_requires_completion_summary(self):
        self.assertIsNone(self.counts("Ran 2 tests in 0.001s\n"))

    def test_summary_cannot_override_failure_exit(self):
        self.assertNotEqual(self.counts("2 passed in 0.1s", 1, ("pytest", "tests")), (2, 2))
        self.assertNotEqual(self.counts(FULL_PASS, 1), (2, 2))

    def test_pytest_unresolved_and_error_results_remain_in_total(self):
        self.assertEqual(self.counts("1 passed, 1 error in 0.1s", 1, ("pytest", "tests")), (1, 2))
        self.assertEqual(self.counts("2 passed, 1 skipped in 0.1s", 0, ("pytest", "tests")), (2, 3))
        self.assertEqual(self.counts("1 passed, 1 xfailed in 0.1s", 0, ("pytest", "tests")), (1, 2))

    def test_printed_assert_and_test_names_are_not_test_commands(self):
        for payload in ('print("assert hello")', 'print("test_x pytest unittest")'):
            command = (sys.executable, "-c", payload)
            with self.subTest(payload=payload):
                self.assertFalse(_is_test_command(command))
                self.assertIsNone(self.counts(FULL_PASS, command=command))

    def test_multiple_run_summaries_and_reported_failures_are_not_full_success(self):
        self.assertIsNone(self.counts(FULL_PASS + FULL_PASS))
        self.assertNotEqual(self.counts("FAIL: test_x (tests.Test.test_x)\n" + FULL_PASS), (2, 2))
        self.assertNotEqual(self.counts("ERROR tests/test_x.py - boom\n2 passed in 0.1s", 0,
                                       ("pytest", "tests")), (2, 2))

    def test_missing_runner_output_is_unknown(self):
        self.assertIsNone(self.counts(""))

    def test_real_inline_assert_remains_local_evidence(self):
        self.assertEqual(self.counts("", command=(sys.executable, "-c", "import app; assert app.value() == 4")), (1, 1))
        for trivial in ("assert 2 + 2 == 4", "assert [1]", "assert True or False", "x = 1; assert x == 1"):
            with self.subTest(trivial=trivial):
                self.assertIsNone(self.counts("", command=(sys.executable, "-c", trivial)))
        self.assertIsNone(self.counts("", command=(sys.executable, "-O", "-c", "assert False")))


class TestTargetVerificationClosure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        self.spec = VerifierSpec("full-tests", list(FULL_COMMAND), ".", 30000)
        self.sources = {"app.py": "source-sha"}
        self.tests = {"tests/test_app.py": "test-sha"}

    def record(self, *, spec=True, command=FULL_COMMAND, output=FULL_PASS, code=0,
               before=None, after=None, changed=(), **observation_fields):
        from onecode.kernel.terminal_verification import record_target_verification
        observation = SimpleNamespace(status="ok" if code == 0 else "error", exit_code=code,
                                      stdout="", stderr=output, reason=None, **observation_fields)
        return record_target_verification(
            self.spec if spec is True else spec, command, observation, workspace=self.workspace,
            source_before=self.sources if before is None else before,
            source_after=self.sources if after is None else after, test_hashes=self.tests,
            changed_paths=changed,
        )

    def current(self, record, **kwargs):
        from onecode.kernel.terminal_verification import target_verification_is_current
        values = dict(workspace=self.workspace, source_hashes=self.sources, test_hashes=self.tests)
        values.update(kwargs)
        return target_verification_is_current(record, self.spec, **values)

    def test_no_declared_target_does_not_verify(self):
        self.assertIsNone(self.record(spec=None))
        self.assertFalse(self.current(None))

    def test_exact_full_target_pass_is_current(self):
        record = self.record()
        self.assertTrue(record.passed)
        self.assertTrue(self.current(record))

    def test_canonical_python_and_benign_verbosity_match(self):
        self.assertTrue(self.current(self.record(command=("python3", *FULL_COMMAND[1:], "-v"))))

    def test_subset_and_ordinary_print_do_not_verify_full_scope(self):
        self.assertIsNone(self.record(command=(*FULL_COMMAND, "-k", "test_x")))
        self.assertIsNone(self.record(command=(sys.executable, "-c", 'print("test_x")')))
        self.assertIsNone(self.record(command=(sys.executable, "-m", "unittest", "tests.test_app")))

    def test_zero_skips_failure_and_empty_output_cannot_verify(self):
        for output, code in (("Ran 0 tests in 0s\nOK\n", 0),
                             ("Ran 2 tests in 0s\nOK (skipped=1)\n", 0),
                             (FULL_PASS, 1), ("", 0)):
            with self.subTest(output=output, code=code):
                record = self.record(output=output, code=code)
                self.assertFalse(record.passed)
                self.assertFalse(self.current(record))

    def test_command_mutation_and_current_drift_invalidate(self):
        changed = {"app.py": "changed-sha"}
        self.assertFalse(self.current(self.record(after=changed)))
        self.assertFalse(self.current(self.record(changed=("app.py",))))
        self.assertFalse(self.current(self.record(), source_hashes=changed))
        self.assertFalse(self.current(self.record(), test_hashes={"tests/test_app.py": "new-test-sha"}))
        self.assertFalse(self.current(self.record(), test_integrity_ok=False))

    def test_same_content_noop_preserves_verification(self):
        record = self.record()
        self.assertTrue(self.current(record, source_hashes=dict(self.sources), test_hashes=dict(self.tests)))
        self.sources["app.py"] = "changed-sha"
        self.assertFalse(self.current(record))

    def test_explicit_cwd_and_python_executable_are_part_of_identity(self):
        from onecode.kernel.terminal_verification import target_command_matches
        self.assertFalse(target_command_matches(self.spec, FULL_COMMAND, workspace=self.workspace,
                                               cwd=self.workspace / "other"))
        self.assertFalse(target_command_matches(self.spec, ("/unknown/python3", *FULL_COMMAND[1:]),
                                               workspace=self.workspace))

    def test_declaring_plain_print_cannot_make_it_a_target_test(self):
        command = (sys.executable, "-c", 'print("Ran 2 tests in 0s\\nOK")')
        spec = VerifierSpec("print", list(command), ".", None)
        record = self.record(spec=spec, command=command)
        self.assertFalse(record.passed)


class TestFailureOutputSummary(unittest.TestCase):
    def test_early_failure_ids_and_assertions_survive_long_output(self):
        from onecode.kernel.terminal_verification import format_failure_output
        stderr = ("FAIL: test_x (test_app.Tests.test_x)\n" + "Traceback detail\n" * 60
                  + "AssertionError: 0 != 1\n" + "noise\n" * 1000
                  + "ERROR: test_y (test_app.Tests.test_y)\nValueError: invalid y\n"
                  + "tail\n" * 500 + "Ran 2 tests in 0.1s\nFAILED (failures=1, errors=1)\n")
        text = format_failure_output("diagnostic stdout\n" + "stdout-noise\n" * 1000, stderr, max_chars=1200)
        self.assertLessEqual(len(text), 1200)
        for key in ("test_x", "test_y", "AssertionError: 0 != 1", "ValueError: invalid y", "truncated", "stdout", "stderr"):
            self.assertIn(key, text)

    def test_short_output_is_retained_with_stream_labels(self):
        from onecode.kernel.terminal_verification import format_failure_output
        text = format_failure_output("hello", "AssertionError: bad")
        self.assertIn("stdout", text)
        self.assertIn("hello", text)
        self.assertIn("stderr", text)
        self.assertIn("AssertionError: bad", text)


class TestTargetCallerWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        self.spec = VerifierSpec("full-tests", list(FULL_COMMAND), ".", 30000)

    def test_phased_forwards_only_execution_phase_target(self):
        from unittest.mock import patch
        from onecode.kernel.phased_terminal import run_phased_terminal_session
        result = {"status": "completed", "steps": [{"turn_index": 1}], "explanation": "plan"}
        with patch("onecode.kernel.phased_terminal.run_terminal_session", return_value=result) as run:
            run_phased_terminal_session("fix", self.workspace, object(), max_turns=6, verifier_spec=self.spec)
        self.assertIsNone(run.call_args_list[0].kwargs.get("verifier_spec"))
        self.assertIs(run.call_args_list[1].kwargs["verifier_spec"], self.spec)
        with patch("onecode.kernel.phased_terminal.run_terminal_session", return_value=result) as run:
            run_phased_terminal_session("fix", self.workspace, object(), max_turns=3, verifier_spec=self.spec)
        self.assertIs(run.call_args.kwargs["verifier_spec"], self.spec)

    def test_phased_result_preserves_net_modification_filter(self):
        from onecode.kernel.phased_terminal import _assemble_phased_result
        from onecode.kernel.model_terminal import _extract_effective_terminal_modifications
        result = _assemble_phased_result(
            p1_steps=[], phase1_result={}, phase2_result={"status": "completed", "steps": [],
                "command_modified_files": ["app.py"], "net_modified_files": []},
            plan_summary="plan", approval_mode="strict", auto_approved_for_eval=False,
        )
        self.assertEqual(result.get("net_modified_files"), [])
        _, modified, command_modified = _extract_effective_terminal_modifications([], result)
        self.assertEqual(modified, [])
        self.assertEqual(command_modified, [])

    def test_model_caller_declares_target_only_for_supported_unittest_project(self):
        from unittest.mock import patch
        from onecode.kernel.model_runtime_context import ModelTaskRuntimeContext
        from onecode.kernel.model_terminal import _run_terminal_model_task
        from onecode.kernel.terminal_verification import target_command_matches
        from onecode.kernel.context import create_context
        ctx = ModelTaskRuntimeContext(task="fix", workspace=self.workspace, max_repair_attempts=0,
                                      active_provider=object(), model_context=create_context(self.workspace, run_id="test"),
                                      trace_path=self.workspace / "trace.jsonl", max_turns=2)
        cases = (
            ("absent", None, None, False),
            ("empty", None, "", False),
            ("javascript", "test_app.js", "test('works', () => {});\n", False),
            ("pytest_functions", "test_app.py", "def test_app(): assert True\n", False),
            ("pytest_import", "test_app.py", "import pytest\ndef test_app(): assert True\n", False),
            ("unittest", "test_app.py", "import unittest\nclass AppTests(unittest.TestCase):\n"
             "    def test_app(self): self.assertTrue(True)\n", True),
        )
        for phased in (False, True):
            for label, filename, contents, supported in cases:
                with self.subTest(phased=phased, project=label):
                    from dataclasses import replace
                    tests_dir = self.workspace / "tests"
                    if contents is not None:
                        tests_dir.mkdir()
                    if filename is not None:
                        (tests_dir / filename).write_text(contents)
                    try:
                        target = ("onecode.kernel.phased_terminal.run_phased_terminal_session" if phased
                                  else "onecode.kernel.model_terminal.run_terminal_session")
                        with patch(target, return_value={"status": "halted", "steps": []}) as run:
                            _run_terminal_model_task(replace(ctx, phased=phased))
                        spec = run.call_args.kwargs.get("verifier_spec")
                        if supported:
                            self.assertTrue(target_command_matches(spec, FULL_COMMAND, workspace=self.workspace))
                        else:
                            self.assertIsNone(spec)
                    finally:
                        if filename is not None:
                            (tests_dir / filename).unlink()
                        if tests_dir.exists():
                            tests_dir.rmdir()

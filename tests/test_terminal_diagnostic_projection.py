"""Keep human terminal diagnostics separate from guarded unittest audit records."""
from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_verification import format_failure_output, record_target_verification
from onecode.kernel.verifier import VerifierSpec, guarded_unittest_command, guarded_unittest_progress


def _receipt_lines(case_count: int = 7, *, failed: bool = True) -> tuple[str, str]:
    identities = [f"test_cache.CacheTests.test_contract_{index:03d}" for index in range(case_count)]
    successes = identities[1:] if failed else identities

    def digest(values):
        return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()

    complete = {
        "version": 2 if failed else 1, "completed": True, "integrity": True,
        "collected": case_count, "ran": case_count, "started": case_count, "stopped": case_count,
        "succeeded": len(successes), "nonpass": int(failed), "bad": int(failed),
        "collected_ids": digest(identities), "started_ids": digest(identities),
        "stopped_ids": digest(identities), "succeeded_ids": digest(successes),
    }
    if failed:
        complete.update(outcomes={"failures": 1, "errors": 0, "skipped": 0,
                                  "expected failures": 0, "unexpected successes": 0},
                        expected_succeeded_ids=digest(successes), outcomes_accounted=True)
    cases = {
        "version": 1, "collected": identities, "collected_ids": digest(identities),
        "succeeded": successes, "succeeded_ids": digest(successes),
        "failures": identities[:1] if failed else [], "errors": [], "skipped": [],
        "expected_failures": [], "unexpected_successes": [],
    }
    return tuple(prefix + json.dumps(data, sort_keys=True, separators=(",", ":"))
                 for prefix, data in (("ONECODE_UNITTEST_COMPLETE=", complete), ("ONECODE_UNITTEST_CASES=", cases)))


class TerminalDiagnosticProjectionTests(unittest.TestCase):
    def test_decoder_returns_immutable_provenance_without_verification_authority(self):
        from onecode.kernel.terminal_diagnostics import decode_diagnostic_stream
        receipts = _receipt_lines()
        frame = '  File "/workspace/cache.py", line 195, in build'
        raw = "FAIL: test_contract\n" + frame + "\nAssertionError: stale\n" + "\n".join(receipts)
        decoded = decode_diagnostic_stream(raw)
        self.assertEqual(decoded.raw_sha256, hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(decoded.text, "FAIL: test_contract\n" + frame + "\nAssertionError: stale")
        self.assertEqual([(record.kind, record.version, record.raw_line_number)
                          for record in decoded.protocol_records], [("unittest_complete", 2, 4), ("unittest_cases", 1, 5)])
        self.assertEqual(decoded.protocol_records[1].raw_sha256, hashlib.sha256(receipts[1].encode()).hexdigest())
        self.assertEqual([(item.path, item.line_number, item.function, item.text)
                          for item in decoded.frames], [("/workspace/cache.py", 195, "build", frame)])
        self.assertEqual(decoded.failure_line_indices, (0, 2))
        self.assertFalse(hasattr(decoded, "passed"))
        with self.assertRaises(FrozenInstanceError):
            decoded.text = "forged"
        with self.assertRaises(FrozenInstanceError):
            decoded.frames[0].line_number = 1
        self.assertEqual(decode_diagnostic_stream(raw), decoded)

    def test_decoder_retains_crlf_diagnostics_and_does_not_parse_lookalike_frames(self):
        from onecode.kernel.terminal_diagnostics import decode_diagnostic_stream
        complete, _ = _receipt_lines()
        raw = 'diagnostic\r\n  File "module.py", line 7\r\n' + complete + '\r\n  File fake, line 9\r\n'
        decoded = decode_diagnostic_stream(raw)
        self.assertEqual(decoded.text, 'diagnostic\r\n  File "module.py", line 7\r\n  File fake, line 9')
        self.assertEqual(len(decoded.frames), 1)
        self.assertEqual(decoded.frames[0].function, None)

    def test_protocol_output_has_no_legacy_cost_mode_bypass(self):
        import importlib.util
        self.assertIsNone(importlib.util.find_spec('onecode.kernel.terminal_projection_compat'))
        complete, cases = _receipt_lines()
        raw = "AssertionError: stale\n" + complete + "\n" + cases
        self.assertEqual(format_failure_output("", raw), "stderr:\nAssertionError: stale")

    def test_protocol_record_requires_a_whole_physical_line(self):
        from onecode.kernel.terminal_diagnostics import decode_diagnostic_stream
        complete, _ = _receipt_lines()
        for suffix in ("\v", "\u2028", "\r\r"):
            with self.subTest(suffix=repr(suffix)):
                decoded = decode_diagnostic_stream("start\n" + complete + suffix + "\nend")
                self.assertEqual(decoded.protocol_records, ())
                self.assertIn(complete, decoded.text)

    def test_complete_and_case_records_are_removed_from_both_display_streams(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                complete, cases = _receipt_lines(failed=failed)
                shown = format_failure_output(f"stdout diagnostic\n{complete}\n{cases}\n",
                                              f"stderr diagnostic\n{cases}\n{complete}\n")
                self.assertEqual(shown, "stdout:\nstdout diagnostic\nstderr:\nstderr diagnostic")

    def test_audit_only_stream_does_not_use_diagnostic_budget(self):
        receipts = "\n".join(_receipt_lines(96))
        diagnostic = "AssertionError: " + "important explanation " * 30
        self.assertEqual(format_failure_output(receipts, diagnostic, max_chars=800), "stderr:\n" + diagnostic.strip())
        self.assertEqual(format_failure_output(receipts, ""), "")

    def test_marker_like_user_diagnostics_are_not_hidden(self):
        complete, cases = _receipt_lines()
        samples = [
            "ONECODE_UNITTEST_COMPLETE=please inspect the receipt",
            'ONECODE_UNITTEST_COMPLETE={"version":2,"message":"failure"}',
            "ONECODE_UNITTEST_CASES=[]",
            'ONECODE_UNITTEST_CASES={"version":1}',
            complete + " trailing diagnostic",
            "prefix " + cases,
            "  " + complete,
            complete.replace('"version":2', '"version":3'),
            complete.replace('"bad":1', '"bad":true'),
            complete.replace('"bad":1', '"bad":-1'),
            cases.replace('"version":1', '"version":true'),
            cases.replace('"errors":[]', '"errors":[42]'),
            complete.replace('"completed":true', '"completed":"true"'),
            complete.replace('"bad":1', '"extra":"diagnostic","bad":1'),
            complete.replace('"bad":1', '"bad":1,"bad":1'),
            complete.replace('"bad":1', '"bad": 1'),
            complete + " ",
            "ONECODE_UNITTEST_CASES=" + "x" * 32769,
            "ONECODE_UNITTEST_COMPLETE=" + "[" * 1100,
        ]
        for text in samples:
            with self.subTest(sample=text[:100]):
                self.assertEqual(format_failure_output("", "diagnostic\n" + text + "\nend", max_chars=40000),
                                 "stderr:\ndiagnostic\n" + text + "\nend")

    def test_large_case_record_does_not_displace_python_file_and_line(self):
        stderr = ("FAIL: test_contract (test_cache.CacheTests.test_contract)\n"
                  "Traceback (most recent call last):\n"
                  '  File "/workspace/tests/test_cache.py", line 195, in test_contract\n'
                  '    self.assertEqual(result.built, ["A", "B"])\n'
                  "AssertionError: Lists differ: ['A'] != ['A', 'B']\n"
                  "Ran 96 tests in 0.1s\nFAILED (failures=1)\n" + "\n".join(_receipt_lines(96)))
        shown = format_failure_output("", stderr)
        self.assertLessEqual(len(shown), 2400)
        self.assertIn('File "/workspace/tests/test_cache.py", line 195', shown)
        self.assertIn("AssertionError: Lists differ", shown)
        self.assertIn("FAILED (failures=1)", shown)
        self.assertNotIn("ONECODE_UNITTEST_", shown)
        self.assertNotIn("collected_ids", shown)

    def test_long_human_output_keeps_frames_and_failure_summary(self):
        stderr = ("FAIL: test_contract (test_cache.CacheTests.test_contract)\n"
                  + "setup detail\n" * 500
                  + '  File "/workspace/tests/test_cache.py", line 195, in test_contract\n'
                  + '  File "/workspace/cache.py", line 48, in build\n'
                  + "AssertionError: stale artifact\n"
                  + "cleanup detail\n" * 500
                  + "Ran 7 tests in 0.1s\nFAILED (failures=1)\n"
                  + "\n".join(_receipt_lines()))
        shown = format_failure_output("stdout detail\n" * 500, stderr, max_chars=1200)
        self.assertLessEqual(len(shown), 1200)
        for expected in ("test_contract", 'File "/workspace/tests/test_cache.py", line 195',
                         'File "/workspace/cache.py", line 48', "AssertionError: stale artifact",
                         "Ran 7 tests", "FAILED (failures=1)", "truncated"):
            self.assertIn(expected, shown)

    def test_deep_traceback_retains_innermost_frame_and_final_summary(self):
        stderr = ("FAIL: test_deep (test_cache.CacheTests.test_deep)\n"
                  + "".join(f'  File "/workspace/module_{index}.py", line {index}, in recurse\n' for index in range(100))
                  + '  File "/workspace/cache.py", line 195, in build\n'
                  + "AssertionError: stale artifact\nRan 7 tests in 0.1s\nFAILED (failures=1)\n"
                  + "cleanup detail\n" * 100)
        shown = format_failure_output("", stderr, max_chars=900)
        self.assertLessEqual(len(shown), 900)
        for expected in ('File "/workspace/cache.py", line 195', "AssertionError: stale artifact",
                         "Ran 7 tests", "FAILED (failures=1)"):
            self.assertIn(expected, shown)

    def test_long_frame_keeps_line_number_and_function_name(self):
        frame = '  File "/workspace/' + "long_directory/" * 50 + 'cache.py", line 195, in build'
        stderr = "FAIL: test_contract\n" + frame + "\nAssertionError: stale artifact\n" + "detail\n" * 1000
        shown = format_failure_output("", stderr, max_chars=900)
        self.assertIn('cache.py", line 195, in build', shown)
        self.assertIn("AssertionError: stale artifact", shown)
        self.assertLessEqual(len(shown), 900)

    def test_many_failure_lines_do_not_displace_final_counts_or_all_frames(self):
        stderr = "".join(f"FAIL: test_contract_{index:03d} (test_cache.CacheTests.test_contract_{index:03d})\n"
                         for index in range(50))
        stderr += ('  File "/workspace/cache.py", line 195, in build\n'
                   + "AssertionError: stale artifact\nRan 50 tests in 0.1s\nFAILED (failures=50)\n")
        shown = format_failure_output("", stderr, max_chars=900)
        for expected in ('File "/workspace/cache.py", line 195', "AssertionError: stale artifact",
                         "Ran 50 tests", "FAILED (failures=50)"):
            self.assertIn(expected, shown)
        self.assertLessEqual(len(shown), 900)

    def test_all_small_budgets_are_respected(self):
        text = "FAIL: test_contract\nAssertionError: stale artifact\n" + "detail\n" * 500
        for budget in (-1, 0, 1, 6, 7, 8, 25, 26, 27, 50, 100, 2400):
            with self.subTest(budget=budget):
                self.assertLessEqual(len(format_failure_output(text, text, max_chars=budget)), max(0, budget))

    def test_display_does_not_change_raw_guarded_evidence_or_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            tests = workspace / "tests"
            tests.mkdir()
            (tests / "test_example.py").write_text(
                "import unittest\nclass Example(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n"
                "    def test_failure(self): self.fail('stale artifact')\n", encoding="utf-8")
            command = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
            executed = guarded_unittest_command(command)
            result = subprocess.run(executed, cwd=workspace, capture_output=True, text=True, timeout=10)
            observation = SimpleNamespace(stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode,
                                          status="error", reason=None, executed_command=executed)
            spec = VerifierSpec("tests", command, ".", 10000)
            values = dict(workspace=workspace, source_before={"cache.py": "source-sha"},
                          source_after={"cache.py": "source-sha"}, test_hashes={"tests/test_example.py": "test-sha"},
                          require_guarded_unittest=True)
            before = dict(vars(observation))
            hashes = tuple(hashlib.sha256(text.encode()).hexdigest() for text in (result.stdout, result.stderr))
            counts = guarded_unittest_progress(result.stdout, result.stderr, result.returncode)
            record = record_target_verification(spec, command, observation, **values)
            shown = format_failure_output(observation.stdout, observation.stderr)
            self.assertIn("AssertionError: stale artifact", shown)
            self.assertNotIn("ONECODE_UNITTEST_", shown)
            self.assertEqual(vars(observation), before)
            self.assertEqual(tuple(hashlib.sha256(text.encode()).hexdigest()
                                   for text in (observation.stdout, observation.stderr)), hashes)
            self.assertEqual(counts, (1, 2))
            self.assertEqual(guarded_unittest_progress(observation.stdout, observation.stderr, observation.exit_code), counts)
            self.assertEqual(record_target_verification(spec, command, observation, **values), record)
            self.assertEqual(record.counts, (1, 2))
            self.assertFalse(record.passed)

            # Exercise the final prompt's ordinary history branch with this real
            # observation, without replacing the executor or verification result.
            from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep
            session = TerminalSession(workspace, "Fix the failed contract")
            real_observation = TerminalObservation("command", "error", result.returncode,
                                                  stdout=result.stdout, stderr=result.stderr,
                                                  executed_command=tuple(executed))
            session.steps.append(TerminalStep(1, TerminalAction("command", command=tuple(command)), real_observation))
            prompt = session.render_turn_prompt(include_fault_hints=False)
            self.assertIn('tests/test_example.py", line 4', prompt)
            self.assertIn("AssertionError: stale artifact", prompt)
            self.assertNotIn("ONECODE_UNITTEST_", prompt)
            self.assertEqual(real_observation.stderr, result.stderr)

    def test_actual_terminal_command_prompt_and_finish_keep_failed_evidence(self):
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (workspace / "tests").mkdir()
            (workspace / "tests/test_contract.py").write_text(
                "import unittest\nfrom app import VALUE\nclass Contract(unittest.TestCase):\n"
                "    def test_value(self): self.assertEqual(VALUE, 2)\n", encoding="utf-8")
            with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host",
                                         "ONECODE_GOVERNANCE_MODE": "off", "ONECODE_ADAPTIVE_TURN_BUDGET": "0"}):
                session = TerminalSession(workspace, "Fix the contract", require_modification=False)
                observation = session.execute_action(TerminalAction(
                    "command", command=(sys.executable, "-m", "unittest", "discover", "-s", "tests")))
                self.assertEqual(observation.exit_code, 1)
                self.assertIn("ONECODE_UNITTEST_COMPLETE=", observation.stderr)
                self.assertIn("ONECODE_UNITTEST_CASES=", observation.stderr)
                before = json.dumps(session.steps[-1].to_dict(), sort_keys=True)
                prompt = session.render_turn_prompt(include_fault_hints=False)
                self.assertIn('tests/test_contract.py", line 4', prompt)
                self.assertIn("AssertionError: 1 != 2", prompt)
                self.assertNotIn("ONECODE_UNITTEST_", prompt)
                self.assertEqual(json.dumps(session.steps[-1].to_dict(), sort_keys=True), before)
                self.assertEqual(guarded_unittest_progress(observation.stdout, observation.stderr, 1), (0, 1))
                refused = session.execute_action(TerminalAction("finish"))
                self.assertNotEqual(refused.status, "ok")
                self.assertFalse(session.is_finished)


if __name__ == "__main__":
    unittest.main()

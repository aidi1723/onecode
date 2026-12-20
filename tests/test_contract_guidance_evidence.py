"""Editing guidance uses delivered contract evidence without claiming acceptance."""
from pathlib import Path
from types import SimpleNamespace
from copy import deepcopy
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, TerminalSession, TerminalStep, _reads_since_last_edit,
)
from onecode.kernel.terminal_prompt_projection import (
    _has_verified_test_contract, _status_directive, _status_directive_pre_edit,
    _record_projected_read_delivery,
    bind_prompt_delivery, commit_prompt_delivery,
)


def read_step(*, path="tests/test_calc.py", text="    self.assertEqual(calc(1), 2)",
              delivered=True, delivered_lines=(7,), kind="initial", version="v1", status="ok"):
    event = {"path": path, "kind": kind, "delivered": delivered,
             "delivered_lines": list(delivered_lines), "content_sha256": version,
             "start_line": 7, "end_line": 7,
             "new_line_count": int(kind == "initial" and delivered)}
    return TerminalStep(1, TerminalAction("read_file", path=path),
                        TerminalObservation("read_file", status,
                                            output=f"## {path} (lines 7-7 of 10)\n   7 | {text}",
                                            read_events=(event,)))


def confirm_projection(session, step, text):
    """Explicitly acknowledge this synthetic versioned provider request."""
    session.steps = [step]
    _record_projected_read_delivery(session, [step], {0: text})
    bind_prompt_delivery(session, text)
    with patch('onecode.kernel.terminal_prompt_projection.refresh_read_versions', return_value={}):
        assert commit_prompt_delivery(session, text)


def command_step(*, command=("python3", "-m", "unittest", "discover", "-s", "tests"),
                 executed=True, status="ok", code=0, stdout="", stderr="Ran 2 tests in 0.01s\n\nOK\n",
                 reason=None, changed_paths=None):
    return TerminalStep(1, TerminalAction("command", command=command),
                        TerminalObservation("command", status, exit_code=code, stdout=stdout, stderr=stderr,
                                            reason=reason, executed_command=command if executed else (),
                                            changed_paths=changed_paths))


class TestContractEvidence(unittest.TestCase):
    def test_batch_success_does_not_establish_undelivered_test_contract(self):
        source = read_step(path="calc.py", text="assert value", delivered_lines=(7,))
        hidden_test = read_step(delivered=False, delivered_lines=(), kind="projection_limited")
        batch = TerminalStep(1, TerminalAction("read_file", paths=("calc.py", "tests/test_calc.py")),
                             TerminalObservation("read_file", "ok", output=source.observation.output,
                                                 read_events=source.observation.read_events + hidden_test.observation.read_events))
        self.assertFalse(_has_verified_test_contract([batch]))

    def test_requested_test_path_without_delivery_provenance_is_not_evidence(self):
        step = TerminalStep(1, TerminalAction("read_file", path="tests/test_calc.py"),
                            TerminalObservation("read_file", "ok", output="   7 | assert calc(1) == 2"))
        self.assertFalse(_has_verified_test_contract([step]))

    def test_headers_imports_and_undelivered_assertions_are_not_contracts(self):
        for text in ("", "# assert calc(1) == 2", "import unittest", "from calc import calc",
                     "def test_calc():", 'LABEL = "assert calc(1) == 2"'):
            with self.subTest(text=text):
                self.assertFalse(_has_verified_test_contract([read_step(text=text)]))
        self.assertFalse(_has_verified_test_contract([read_step(delivered_lines=(1,))]))
        self.assertFalse(_has_verified_test_contract([read_step(delivered_lines=())]))

    def test_actual_delivered_assertion_excerpt_is_limited_contract_evidence(self):
        for text in ("    self.assertEqual(calc(1), 2)", "assert calc(1) == 2",
                     "with pytest.raises(ValueError):", "expect(calc(1)).toBe(2);"):
            with self.subTest(text=text):
                self.assertTrue(_has_verified_test_contract([read_step(text=text)]))

    def test_test_event_cannot_borrow_another_file_assertion(self):
        test = read_step(text="import unittest")
        source = read_step(path="calc.py", text="assert value")
        batch = TerminalStep(1, TerminalAction("read_file", paths=("calc.py", "tests/test_calc.py")),
                             TerminalObservation("read_file", "ok",
                                                 output=source.observation.output + "\n\n" + test.observation.output,
                                                 read_events=source.observation.read_events + test.observation.read_events))
        self.assertFalse(_has_verified_test_contract([batch]))

    def test_new_test_version_invalidates_previous_contract_excerpt(self):
        old = read_step()
        new = read_step(version="v2", delivered=False, delivered_lines=(), kind="projection_limited")
        self.assertFalse(_has_verified_test_contract([old, new]))

    def test_denied_and_unexecuted_test_commands_are_not_contract_evidence(self):
        for reason in ("preset_test_immutable", "workspace_escape_denied", "invalid_action", "sandbox_required"):
            with self.subTest(reason=reason):
                self.assertFalse(_has_verified_test_contract([
                    command_step(executed=False, status="blocked", code=None, stderr=reason, reason=reason)]))
                self.assertFalse(_has_verified_test_contract([
                    command_step(executed=True, status="blocked", reason=reason)]))
        self.assertFalse(_has_verified_test_contract([command_step(executed=False)]))

    def test_runner_must_execute_with_usable_test_results(self):
        for stderr, code in (("", 0), ("runner unavailable", 127), ("Ran 0 tests in 0.0s\n\nOK\n", 0),
                             ("no tests ran in 0.01s", 5), ("usage: pytest [options]", 4)):
            with self.subTest(stderr=stderr):
                self.assertFalse(_has_verified_test_contract([
                    command_step(stderr=stderr, code=code, status="ok" if code == 0 else "error")]))
        self.assertFalse(_has_verified_test_contract([
            command_step(command=("python3", "-c", "print('Ran 2 tests\\nOK')"))]))

    def test_real_failed_test_run_can_supply_contract_evidence(self):
        self.assertTrue(_has_verified_test_contract([command_step()]))
        self.assertTrue(_has_verified_test_contract([
            command_step(status="error", code=1, stderr="FAIL: test_calc (tests.test_calc.Calc)\n"
                         "AssertionError: 1 != 2\nRan 2 tests in 0.01s\n\nFAILED (failures=1)\n")]))
        self.assertTrue(_has_verified_test_contract([
            command_step(command=("pytest", "tests/test_calc.py"), status="error", code=1,
                         stderr="", stdout="1 failed, 1 passed in 0.01s")]))

    def test_inline_assert_with_arbitrary_output_does_not_prove_workspace_contract(self):
        self.assertFalse(_has_verified_test_contract([
            command_step(command=("python3", "-c", "assert True; print('hello')"), stderr="", stdout="hello")]))
        self.assertFalse(_has_verified_test_contract([
            command_step(command=("python3", "-c", "import missing; assert True"),
                         status="error", code=1, stderr="ModuleNotFoundError: missing")]))

    def test_later_projected_assertion_counts_without_rewriting_original_event(self):
        step = read_step(delivered=False, delivered_lines=(), kind="projection_limited")
        original_events = deepcopy(step.observation.read_events)
        session = SimpleNamespace(
            file_read_history={"tests/test_calc.py": {"version": "v1", "lines": set(), "delivered": False}},
            file_read_lines={}, last_read_signature="", last_read_lines=set(),
        )
        confirm_projection(session, step, step.observation.output)
        delivered = {(path, item["version"]): set(item["lines"])
                     for path, item in session.file_read_history.items()}
        self.assertTrue(_has_verified_test_contract([step], delivered_lines_by_version=delivered))
        self.assertEqual(step.observation.read_events, original_events)

    def test_later_contract_delivery_survives_subsequent_prompt_eviction(self):
        step = read_step(delivered=False, delivered_lines=(), kind="projection_limited")
        session = SimpleNamespace(
            file_read_history={"tests/test_calc.py": {"version": "v1", "lines": set(), "delivered": False}},
            file_read_lines={}, last_read_signature="", last_read_lines=set(),
        )
        confirm_projection(session, step, step.observation.output)
        confirm_projection(session, step, "")
        self.assertEqual(session.file_read_lines["tests/test_calc.py"], set())
        delivered = {(path, item["version"]): set(item["lines"])
                     for path, item in session.file_read_history.items()}
        self.assertTrue(_has_verified_test_contract([step], delivered_lines_by_version=delivered))

    def test_current_delivery_version_cannot_borrow_old_hash_or_file_assertions(self):
        old = read_step()
        for delivered in ({("tests/test_calc.py", "v2"): set()}, {("tests/test_calc.py", "v2"): {7}}):
            with self.subTest(delivered=delivered):
                self.assertFalse(_has_verified_test_contract([old], delivered_lines_by_version=delivered))
        hidden = read_step(delivered=False, delivered_lines=())
        self.assertFalse(_has_verified_test_contract(
            [hidden], delivered_lines_by_version={("tests/test_other.py", "v1"): {7}}))


class TestPreEditGuidance(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_calc.py").write_text("assert calc(1) == 2\n")
        (self.root / "calc.py").write_text("def calc(n):\n    return n\n")

    def test_missing_contract_blocks_patch_nudge_without_claiming_all_assertions_verified(self):
        steps = [read_step(path="calc.py", text="return n", kind="context_recovery") for _ in range(5)]
        directive = _status_directive_pre_edit(steps, self.root, pending_targets=("calc.py",))
        self.assertIn("read the workspace test contract", directive)
        self.assertNotIn("ACTION REQUIRED", directive)
        self.assertNotIn("every assertion invariant is verified", directive)

    def test_delivered_excerpt_does_not_claim_complete_reconnaissance_or_acceptance(self):
        steps = [read_step(), read_step(path="calc.py", text="return n")]
        directive = _status_directive_pre_edit(steps, self.root, pending_targets=())
        self.assertIn("Test-contract evidence", directive)
        self.assertNotIn("Initial reconnaissance completed", directive)
        self.assertNotIn("every assertion", directive)
        self.assertIn("remaining", directive)

    def test_recovery_turns_trigger_advisory_without_becoming_new_exploration(self):
        steps = [read_step()]
        steps.extend(read_step(path="calc.py", text="return n", kind="context_recovery") for _ in range(4))
        directive = _status_directive_pre_edit(steps, self.root, pending_targets=("calc.py",))
        self.assertIn("ACTION REQUIRED", directive)
        self.assertIn("5", directive)
        self.assertIn("current", directive)
        self.assertNotIn("is blocked", directive)
        session = TerminalSession(self.root, "repair", max_turns=30)
        session.steps.extend(steps)
        self.assertEqual(_reads_since_last_edit(session), (1, False))

    def test_noop_edit_does_not_reset_reminder(self):
        steps = [read_step() for _ in range(3)]
        steps.append(TerminalStep(4, TerminalAction("patch", path="calc.py"),
                                  TerminalObservation("patch", "ok", changed_paths=())))
        steps.extend(read_step(kind="repair_recovery") for _ in range(2))
        self.assertIn("ACTION REQUIRED", _status_directive_pre_edit(steps, self.root, pending_targets=()))

    def test_physical_mutation_resets_reminder_even_if_command_failed(self):
        for modification in (
            TerminalStep(6, TerminalAction("patch", path="calc.py"),
                         TerminalObservation("patch", "ok", changed_paths=("calc.py",))),
            command_step(status="error", code=1, changed_paths=("calc.py",)),
        ):
            with self.subTest(modification=modification):
                steps = [read_step() for _ in range(5)] + [modification, read_step(kind="context_recovery")]
                self.assertNotIn("ACTION REQUIRED", _status_directive_pre_edit(steps, self.root, pending_targets=()))

    def test_undelivered_or_failed_reads_do_not_inflate_advisory(self):
        steps = [read_step(), read_step(path="calc.py", text="return n")]
        steps.extend(read_step(delivered=False, delivered_lines=(), kind="projection_limited") for _ in range(5))
        steps.extend(read_step(status="error", delivered=False, delivered_lines=(), kind="failure") for _ in range(5))
        self.assertNotIn("ACTION REQUIRED", _status_directive_pre_edit(steps, self.root, pending_targets=()))

    def test_status_directive_consumes_later_delivery_without_new_exploration(self):
        steps = [read_step(delivered=False, delivered_lines=(), kind="projection_limited")]
        steps.extend(read_step(path="calc.py", text="return n", kind="context_recovery") for _ in range(2))
        directive = _status_directive(
            steps, self.root, current_modified_paths=(),
            delivered_lines_by_version={("tests/test_calc.py", "v1"): {7}},
        )
        self.assertIn("Test-contract evidence is available", directive)
        self.assertNotIn("read the workspace test contract", directive)
        session = TerminalSession(self.root, "repair")
        session.steps.extend(steps)
        self.assertEqual(_reads_since_last_edit(session), (0, False))


if __name__ == "__main__":
    unittest.main()

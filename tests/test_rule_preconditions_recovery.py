"""Missing-context facts remain true while separate durable read costs stop loops."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.execution_scope import ExecutionScope
from onecode.kernel.terminal_loop import TerminalAction, _reads_since_last_edit
from tests.read_delivery_harness import AcknowledgedTerminalSession as TerminalSession, acknowledge_prompt
from onecode.kernel.terminal_prompt_projection import (
    _build_merged_read_projection,
    _read_history_summary,
    _sync_visible_read_lines,
)


class RulePreconditionsRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)
        self.enterContext(patch.dict(os.environ, {
            "ONECODE_GOVERNANCE_MODE": "off", "ONECODE_ADAPTIVE_TURN_BUDGET": "0",
        }))
        for index in range(6):
            (self.ws / f"mod{index}.py").write_text("".join(
                f"VALUE_{line:03} = {line}  # " + "x" * 25 + "\n" for line in range(1, 91)
            ))
        (self.ws / "lookup.py").write_text("def alpha():\n    return 1\ndef beta():\n    return 2\n" +
                                         ''.join(f'def evict_{i}():\n    return {i}\n' for i in range(100)))

    def session(self, **kwargs):
        return TerminalSession(self.ws, "inspect source and explain the findings", max_turns=120, **kwargs)

    def take(self, session, path="mod0.py", start=1, end=90, **kwargs):
        result = session.execute_action(TerminalAction(
            "read_file", path=path, start_line=start, end_line=end, **kwargs,
        ))
        session.render_turn_prompt(include_fault_hints=False)
        self.assertLessEqual(sum(map(len, _build_merged_read_projection(session.steps[-8:]).values())), 15500)
        return result

    def evict_with_locate(self, session):
        seq = getattr(session, "_evict_seq", 0) + 1
        session._evict_seq = seq
        for index in range(5):
            result = session.execute_action(TerminalAction("locate_symbol", path=f'evict_{seq * 5 + index}'))
            self.assertEqual(result.status, "ok", result.stderr)
            session.render_turn_prompt(include_fault_hints=False)
        _sync_visible_read_lines(session, "mod0.py")
        # Confirm an admitted request whose read capacity is zero. This tests
        # recovery eligibility independently of fair working-set distribution.
        acknowledge_prompt(session, global_read_budget_chars=0)
        self.assertFalse(session.file_read_lines["mod0.py"])

    def exhaust_broad_recovery(self, session):
        for index in range(6):
            self.assertEqual(self.take(session, f"mod{index}.py").status, "ok")
        # Establish the specific exhausted range through real eviction, without
        # depending on which lines the global budget happened to preserve.
        self.evict_with_locate(session)
        recovered = self.take(session, start=19, end=31)
        self.assertEqual(recovered.status, "ok", recovered.stderr)
        self.assertEqual(recovered.read_events[0]["kind"], "context_recovery")
        self.assertFalse(recovered.read_events[0].get("targeted_recovery"))
        self.evict_with_locate(session)
        self.assertTrue(set(range(19, 32)).issubset(session.file_read_history["mod0.py"]["recovered_lines"]))

    def test_six_ninety_line_files_cannot_repeat_targeted_recovery_forever(self):
        session = self.session()
        for index in range(6):
            self.assertEqual(self.take(session, f"mod{index}.py").status, "ok")
        repeated = []
        for index in range(32):
            result = self.take(session, f"mod{index % 4}.py", end=89)
            repeated.append(result)
            if result.status == "halted":
                break
        self.assertEqual(repeated[-1].reason, "exploration_budget_exhausted")
        self.assertLess(len(repeated), 32)
        self.assertTrue(all(result.read_events[0]["kind"] == "context_recovery" for result in repeated))
        # Fair allocation may keep the prefixes visible and reject the repeat
        # before targeted recovery is needed; either path must stay bounded.
        self.assertTrue(all(result.read_events[0]["new_line_count"] == 0 for result in repeated))
        self.assertEqual(_reads_since_last_edit(session)[0], 6)

    def assert_paging_stops(self, session, *, path="mod0.py", start=20, end=25, prune=False, paths=()):
        outcomes = []
        for _ in range(12):
            self.evict_with_locate(session)
            if prune:
                session.steps[:] = session.steps[-8:]
            result = self.take(session, path=path, start=start, end=end, paths=paths)
            outcomes.append(result)
            self.assertEqual(result.read_events[0]["kind"], "context_recovery")
            self.assertEqual(result.read_events[0]["new_line_count"], 0)
            if result.status == "halted":
                break
        self.assertEqual(outcomes[-1].reason, "exploration_budget_exhausted")
        self.assertLessEqual(len(outcomes), 9)
        self.assertGreater(outcomes[-1].read_events[0]["read_effort"]["paging_cost"], 0)
        return outcomes

    def test_small_six_line_recovery_after_repeated_locate_hits_separate_budget(self):
        session = self.session()
        self.exhaust_broad_recovery(session)
        outcomes = self.assert_paging_stops(session)
        self.assertEqual(outcomes[0].status, "ok")
        self.assertTrue(outcomes[0].read_events[0]["targeted_recovery"])
        self.assertTrue(all(result.read_events[0]["missing_line_ranges"] for result in outcomes))

    def test_shifted_and_alias_ranges_cannot_reset_paging_budget(self):
        (self.ws / "alias.py").symlink_to("mod0.py")
        session = self.session()
        self.exhaust_broad_recovery(session)
        variants = [("./mod0.py", 20, 25), ("alias.py", 20, 25),
                    ("mod0.py", 21, 26), ("mod0.py", 19, 24)]
        costs = []
        for index in range(12):
            self.evict_with_locate(session)
            path, start, end = variants[index % len(variants)]
            result = self.take(session, path, start, end)
            self.assertEqual(result.read_events[0]["kind"], "context_recovery")
            costs.append(result.read_events[0]["read_effort"]["total_cost"])
            self.assertNotIn("alias.py", session.file_read_history)
            self.assertNotIn("./mod0.py", session.file_redundant_reads)
            if result.status == "halted":
                break
        self.assertEqual(result.reason, "exploration_budget_exhausted")
        self.assertEqual(costs, sorted(set(costs)))

    def test_first_targeted_recovery_visible_repeat_and_missing_overlap(self):
        session = self.session()
        self.exhaust_broad_recovery(session)
        first = self.take(session, start=20, end=25)
        self.assertEqual(first.status, "ok", first.stderr)
        self.assertEqual(first.read_events[0]["delivered_lines"], list(range(20, 26)))
        self.assertEqual(first.read_events[0]["new_line_count"], 0)
        self.assertEqual(session.file_read_history["mod0.py"]["targeted_recovered_lines"], set(range(20, 26)))
        visible = self.take(session, start=20, end=25)
        self.assertEqual(visible.reason, "read_to_patch_gate")
        self.assertEqual(visible.read_events[0]["kind"], "same_version_repeat")
        self.evict_with_locate(session)
        shifted = self.take(session, start=21, end=26)
        self.assertEqual(shifted.status, "ok")
        self.assertEqual(shifted.read_events[0]["kind"], "context_recovery")
        self.assertEqual(shifted.read_events[0]["new_line_count"], 0)

    def test_paging_cost_survives_pruning_action_history(self):
        session = self.session()
        self.exhaust_broad_recovery(session)
        self.assertEqual(self.take(session, start=20, end=25).status, "ok")
        self.assert_paging_stops(session, prune=True)
        self.assertTrue(set(range(1, 91)).issubset(session.file_read_history["mod0.py"]["lines"]))

    def test_targeted_overlap_does_not_poison_other_missing_historical_lines(self):
        session = self.session()
        self.exhaust_broad_recovery(session)
        self.take(session, start=20, end=25)
        self.evict_with_locate(session)
        self.assertTrue(set(range(1, 5)) - session.file_read_history["mod0.py"]["recovered_lines"])
        recovered = self.take(session, start=1, end=25)
        self.assertEqual(recovered.status, "ok", recovered.stderr)
        self.assertEqual(recovered.read_events[0]["kind"], "context_recovery")
        self.assertEqual(recovered.read_events[0]["missing_line_ranges"], [[1, 25]])
        self.assertEqual(recovered.read_events[0]["new_line_count"], 0)

    def test_new_page_can_overlap_consumed_targeted_lines(self):
        session = self.session()
        self.take(session, end=60)
        self.evict_with_locate(session)
        self.assertEqual(self.take(session, end=60).read_events[0]["kind"], "context_recovery")
        self.evict_with_locate(session)
        targeted = self.take(session, start=20, end=25)
        self.assertTrue(targeted.read_events[0]["targeted_recovery"])
        self.evict_with_locate(session)
        page = self.take(session, start=20, end=75)
        self.assertEqual(page.status, "ok", page.stderr)
        self.assertEqual(page.read_events[0]["kind"], "pagination")
        self.assertEqual(page.read_events[0]["new_line_count"], 15)

    def test_true_version_change_and_unseen_pages_remain_progress(self):
        session = self.session()
        self.exhaust_broad_recovery(session)
        first = self.take(session, start=20, end=25)
        self.assertTrue(first.read_events[0]["targeted_recovery"])
        source = self.ws / "mod0.py"
        source.write_text(source.read_text().replace("VALUE_020 = 20", "VALUE_020 = 21"))
        changed = self.take(session, "./mod0.py", start=20, end=25)
        self.assertEqual(changed.status, "ok", changed.stderr)
        self.assertEqual(changed.read_events[0]["kind"], "changed_version")
        self.assertEqual(changed.read_events[0]["content_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertNotEqual(changed.read_events[0]["content_sha256"], first.read_events[0]["content_sha256"])
        self.assertEqual(session.file_read_history["mod0.py"].get("targeted_recovered_lines", set()), set())
        page = self.take(session, start=26, end=40)
        self.assertEqual(page.status, "ok", page.stderr)
        self.assertEqual(page.read_events[0]["kind"], "pagination")
        self.assertEqual(page.read_events[0]["new_line_count"], 15)

    def test_failed_patch_keeps_one_repair_read_without_reopening_targeted_budget(self):
        session = self.session()
        self.exhaust_broad_recovery(session)
        self.take(session, start=20, end=25)
        failed = session.execute_action(TerminalAction(
            "patch", path="./mod0.py", search_block="MISSING = 0", replace_block="VALUE = 2",
        ))
        self.assertEqual(failed.reason, "patch_mismatch")
        repaired = self.take(session, "mod0.py", start=20, end=25)
        self.assertEqual(repaired.status, "ok", repaired.stderr)
        self.assertEqual(repaired.read_events[0]["kind"], "repair_recovery")
        self.assertEqual(session.repair_read_exemption, "")
        self.assert_paging_stops(session)

    def test_batch_aliases_cannot_reset_paging_cost(self):
        session = self.session()
        self.exhaust_broad_recovery(session)
        outcomes = self.assert_paging_stops(session, path="", paths=("mod0.py", "./mod0.py"))
        self.assertTrue(all(len(result.read_events) == 1 for result in outcomes))

    def test_read_only_can_locate_and_finish_after_duplicate_denial(self):
        session = self.session(execution_scope=ExecutionScope.READ_ONLY, require_modification=False)
        self.exhaust_broad_recovery(session)
        self.assertEqual(self.take(session, start=20, end=25).status, "ok")
        repeated = self.take(session, start=20, end=25)
        self.assertEqual(repeated.reason, "read_to_patch_gate")
        self.assertNotIn("Apply a surgical 'patch' now", repeated.stderr)
        self.assertIn("finish", repeated.stderr)
        located = session.execute_action(TerminalAction("locate_symbol", path="alpha"))
        self.assertEqual(located.status, "ok", located.stderr)
        finished = session.execute_action(TerminalAction("finish", explanation="Inspected the requested source."))
        self.assertEqual(finished.status, "ok", finished.stderr)
        self.assertTrue(session.is_finished)

    def test_history_summary_explains_per_version_targeted_eligibility(self):
        session = self.session()
        self.exhaust_broad_recovery(session)
        self.take(session, start=20, end=25)
        summary = _read_history_summary(session)
        self.assertIn("separate finite paging budget", summary)
        self.assertIn("Only a fully visible requested range is a repeat", summary)


if __name__ == "__main__":
    unittest.main()

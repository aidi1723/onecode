"""Read-summary guidance reports current missing facts independently of paging cost."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from onecode.kernel.terminal_loop import TerminalAction
from tests.read_delivery_harness import AcknowledgedTerminalSession as TerminalSession, acknowledge_prompt
from onecode.kernel.terminal_prompt_projection import _read_history_summary, _sync_visible_read_lines


def history_entry(lines, recovered=()):
    return {"version": "abcdef1234567890", "lines": set(lines), "recovered_lines": set(recovered),
            "recovered_ranges": set(), "delivered": True}


class ReadSummaryGuidanceTests(unittest.TestCase):
    def test_exhausted_file_allows_explicit_missing_subrange_without_new_progress(self):
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            for index in range(5):
                (workspace / f"mod{index}.py").write_text("".join(f"X{line:02} = {line}\n" for line in range(30)))
            session = TerminalSession(workspace, "summary allowance replay", max_turns=80)
            for index in range(5):
                session.execute_action(TerminalAction("read_file", path=f"mod{index}.py", start_line=1, end_line=30))
            for batch in range(2):
                fill_paths = [f"fill_{batch}_{idx}.py" for idx in range(4)]
                for idx, path in enumerate(fill_paths):
                    (workspace / path).write_text("".join(
                        f"F_{batch}_{idx}_{line:03} = {line}  # " + "y" * 60 + "\n" for line in range(1, 86)
                    ))
                fill_obs = session.execute_action(TerminalAction("read_file", paths=fill_paths, start_line=1, end_line=85))
                self.assertEqual(fill_obs.status, "ok", fill_obs.stderr)
                acknowledge_prompt(session, global_read_budget_chars=0)
                if batch == 0:
                    recovered = session.execute_action(TerminalAction("read_file", path="mod0.py", start_line=1, end_line=30))
                    self.assertEqual(recovered.read_events[0]["kind"], "context_recovery")
            _sync_visible_read_lines(session, "mod0.py")
            self.assertFalse(session.file_read_lines["mod0.py"])
            row = next(row for row in _read_history_summary(session).splitlines() if row.startswith("- mod0.py"))
            self.assertIn("30 previously read line(s) omitted from the current view", row)
            result = session.execute_action(TerminalAction("read_file", path="mod0.py", start_line=20, end_line=30))
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.read_events[0]["kind"], "context_recovery")
            self.assertEqual(result.read_events[0]["new_line_count"], 0)
            self.assertTrue(result.read_events[0]["targeted_recovery"])

    def test_all_exhausted_summaries_do_not_invite_context_recovery(self):
        session = SimpleNamespace(file_read_history={"a.py": history_entry(range(1, 31), range(1, 31)),
                                                     "b.py": history_entry([5], [5])})
        summary = _read_history_summary(session)
        self.assertEqual(summary.count("omitted from the current view"), 2)
        self.assertIn("separate finite paging budget", summary)
        self.assertNotIn("Recover omitted text", summary)
        self.assertNotIn("Request context recovery", summary)

    def test_partial_allowance_scopes_the_instruction_to_unspent_lines(self):
        session = SimpleNamespace(file_read_history={"a.py": history_entry([1, 2], [1, 2]),
                                                     "b.py": history_entry([1, 2, 3], [1, 2])})
        summary = _read_history_summary(session)
        b_row = next(row for row in summary.splitlines() if row.startswith("- b.py"))
        self.assertIn("3 previously read line(s) omitted from the current view", b_row)
        self.assertIn("Missing historical lines permit context recovery", summary)
        self.assertIn("not new exploration", summary)

    def test_exhaustion_checks_set_inclusion_not_matching_counts(self):
        session = SimpleNamespace(file_read_history={"a.py": history_entry([1, 2], [3, 4])})
        summary = _read_history_summary(session)
        self.assertNotIn("(recovery exhausted)", summary)
        self.assertIn("2 previously read line(s) omitted from the current view", summary)

    def test_hidden_older_entry_does_not_enable_recovery_instruction(self):
        entries = {"older.py": history_entry([1])}
        entries.update({f"new{i}.py": history_entry([1], [1]) for i in range(16)})
        summary = _read_history_summary(SimpleNamespace(file_read_history=entries))
        self.assertNotIn("older.py", summary)
        self.assertNotIn("Request context recovery", summary)

    def test_no_delivered_entries_emit_no_summary(self):
        item = history_entry([1])
        item["delivered"] = False
        self.assertEqual(_read_history_summary(SimpleNamespace(file_read_history={"a.py": item})), "")

    def test_all_currently_visible_files_do_not_invite_context_recovery(self):
        session = SimpleNamespace(
            file_read_history={
                "a.py": history_entry(range(1, 6)),
                "b.py": history_entry(range(1, 4)),
            },
            file_read_lines={
                "a.py": set(range(1, 6)),
                "b.py": set(range(1, 4)),
            },
        )
        summary = _read_history_summary(session)
        self.assertIn("(currently visible in prompt; do not re-read)", summary)
        self.assertNotIn("Request context recovery", summary)
        self.assertNotIn("outside the visible window", summary)
        self.assertNotIn("recovery allowance remaining", summary)

    def test_mixed_visible_and_omitted_files_preserve_recovery_guidance_for_omitted_only(self):
        session = SimpleNamespace(
            file_read_history={
                "visible.py": history_entry(range(1, 6)),
                "evicted.py": history_entry(range(1, 11)),
            },
            file_read_lines={
                "visible.py": set(range(1, 6)),
                "evicted.py": set(),
            },
        )
        summary = _read_history_summary(session)
        vis_row = next(row for row in summary.splitlines() if row.startswith("- visible.py"))
        ev_row = next(row for row in summary.splitlines() if row.startswith("- evicted.py"))
        self.assertIn("(currently visible in prompt; do not re-read)", vis_row)
        self.assertIn("10 previously read line(s) omitted from the current view", ev_row)
        self.assertIn("Missing historical lines permit context recovery", summary)


if __name__ == "__main__":
    unittest.main()

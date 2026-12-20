"""Opt-in signature projection stays versioned, read-bound, and state-neutral."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_prompt_projection import _read_history_summary
from tests.read_delivery_harness import acknowledge_prompt


class SemanticSummaryProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"ONECODE_SEMANTIC_SUMMARY": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def session(self, source="def visible(a: int = 1) -> int:\n    return a\n", *, lines=None):
        (self.root / "source.py").write_text(source, encoding="utf-8")
        nums = set(range(1, len(source.splitlines()) + 1)) if lines is None else set(lines)
        entry = {"version": hashlib.sha256(source.encode()).hexdigest(), "lines": nums,
                 "recovered_lines": set(nums), "recovered_ranges": set(), "delivered": True}
        return SimpleNamespace(workspace=self.root, steps=[], file_read_history={"source.py": entry},
                               file_read_lines={"source.py": set()}, max_turns=30, turn_index=12,
                               file_redundant_reads={"source.py": 2}, permission="read_only")

    def test_feature_off_is_byte_identical_and_does_not_read_source(self):
        session = self.session()
        with patch.dict(os.environ, {"ONECODE_SEMANTIC_SUMMARY": "0"}):
            before = _read_history_summary(session)
        with patch.dict(os.environ, {"ONECODE_SEMANTIC_SUMMARY": ""}), patch(
            "onecode.kernel.semantic_summary.summarize_source", side_effect=AssertionError("unexpected read")
        ):
            self.assertEqual(_read_history_summary(session), before)
        self.assertNotIn("Versioned syntax", before)

    def test_evicted_same_version_includes_signature_without_state_changes(self):
        session = self.session()
        before = deepcopy(session.__dict__)
        output = _read_history_summary(session)
        self.assertIn("def visible(a: int=1) -> int:", output)
        self.assertIn("read_definition_spans_only", output)
        self.assertIn("2 previously read line(s) omitted from the current view", output)
        self.assertEqual(session.__dict__, before)
        self.assertNotIn("Request context recovery", output)

    def test_changed_source_cannot_be_presented_as_old_read_evidence(self):
        session = self.session()
        (self.root / "source.py").write_text("def changed(secret=9):\n    pass\n", encoding="utf-8")
        before = deepcopy(session.__dict__)
        output = _read_history_summary(session)
        self.assertNotIn("def changed", output)
        self.assertNotIn("def visible", output)
        self.assertEqual(session.__dict__, before)

    def test_partial_read_only_exposes_fully_observed_definition(self):
        session = self.session(
            "def known(x):\n    return x\n\ndef concealed(token='unseen'):\n    return token\n", lines={1, 2}
        )
        output = _read_history_summary(session)
        self.assertIn("def known(x):", output)
        self.assertNotIn("concealed", output)
        self.assertNotIn("unseen", output)
        self.assertIn("1 signatures", output)

    def test_multiline_signature_and_qualified_parent_cannot_leak_unread_parts(self):
        source = "def first(\n    secret: str = 'hidden',\n):\n    return secret\n"
        session = self.session(source, lines={1})
        self.assertNotIn("Versioned syntax", _read_history_summary(session))
        session = self.session("class HiddenParent:\n    def known(self):\n        pass\n", lines={2, 3})
        output = _read_history_summary(session)
        self.assertNotIn("HiddenParent", output)
        self.assertNotIn("def known", output)

    def test_live_visible_file_is_not_duplicated_even_if_visibility_cache_is_stale(self):
        self.session()
        session = TerminalSession(self.root, "read source", max_turns=30)
        session.execute_action(TerminalAction("read_file", path="source.py", start_line=1, end_line=2))
        acknowledge_prompt(session)
        session.file_read_lines["source.py"] = set()
        before = deepcopy(session.file_read_history)
        self.assertNotIn("Versioned syntax", _read_history_summary(session))
        self.assertEqual(session.file_read_history, before)
        self.assertEqual(session.file_read_lines["source.py"], set())

    def test_actual_window_eviction_does_not_refresh_budget_or_history(self):
        self.session()
        session = TerminalSession(self.root, "read source", max_turns=30)
        session.execute_action(TerminalAction("read_file", path="source.py", start_line=1, end_line=2))
        acknowledge_prompt(session)
        fill_paths = [f"_fill_{idx}.py" for idx in range(4)]
        for idx, path in enumerate(fill_paths):
            (self.root / path).write_text("".join(
                f"FILL_{idx}_{line:03} = {line}  # " + "z" * 55 + "\n" for line in range(1, 61)
            ))
        fill_obs = session.execute_action(TerminalAction("read_file", paths=fill_paths, start_line=1, end_line=60))
        self.assertEqual(fill_obs.status, "ok", fill_obs.stderr)
        acknowledge_prompt(session, global_read_budget_chars=0)
        history = deepcopy(session.file_read_history)
        visible = deepcopy(session.file_read_lines)
        steps = len(session.steps)
        output = _read_history_summary(session, projected_reads={})
        self.assertIn("def visible", output)
        self.assertEqual(session.file_read_history, history)
        self.assertEqual(session.file_read_lines, visible)
        self.assertEqual(session.max_turns, 30)
        self.assertEqual(len(session.steps), steps)

    def test_undelivered_and_outside_last_sixteen_files_are_not_summarized(self):
        session = self.session()
        session.file_read_history["source.py"]["delivered"] = False
        self.assertEqual(_read_history_summary(session), "")
        session.file_read_history["source.py"]["delivered"] = True
        for index in range(16):
            session.file_read_history[f"missing_{index}.py"] = deepcopy(session.file_read_history["source.py"])
        self.assertNotIn("def visible", _read_history_summary(session))

    def test_global_budget_is_clamped_and_invalid_budget_falls_back(self):
        session = self.session("\n".join(f"def f{i}(a):\n    return a" for i in range(100)))
        with patch.dict(os.environ, {"ONECODE_SEMANTIC_SUMMARY": "0"}):
            baseline = _read_history_summary(session)
        for configured, limit in (("100000000", 3000), ("garbage", 3000), ("500", 500), ("-1", 0), ("0", 0)):
            with self.subTest(configured=configured), patch.dict(
                os.environ, {"ONECODE_SEMANTIC_SUMMARY_MAX_CHARS": configured}
            ):
                output = _read_history_summary(session)
                self.assertTrue(output.startswith(baseline))
                self.assertLessEqual(len(output) - len(baseline), limit + (2 if limit else 0))
                if not limit:
                    self.assertEqual(output, baseline)


if __name__ == "__main__":
    unittest.main()

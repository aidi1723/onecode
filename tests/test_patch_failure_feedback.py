import re
import tempfile
import unittest
from pathlib import Path

from onecode.kernel.execution_tools import PatchTextTool
from onecode.kernel.patching import find_closest_patch_context
from onecode.kernel.terminal_batch_actions import format_patch_failure_detail


class PatchFailureFeedbackTests(unittest.TestCase):
    def test_bounded_context_keeps_best_match_and_reports_only_displayed_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            lines = [f"unrelated_{i} = '{'x' * 80}'" for i in range(80)]
            lines[40] = "def calculate_discount(price_cents, tier):"
            lines[41] = "    return price_cents * 0.8"
            (workspace / "service.py").write_text("\n".join(lines), encoding="utf-8")
            context = find_closest_patch_context(
                workspace, "service.py",
                "def calculate_discount(price_cents, level):\n    return price_cents * 0.85",
            )

            detail = format_patch_failure_detail({"closest_context": context})

            self.assertIn("41: def calculate_discount(price_cents, tier):", detail)
            self.assertIn("42:     return price_cents * 0.8", detail)
            displayed = re.findall(r"(?m)^(\d+): ", detail)
            self.assertLess(int(displayed[0]), 41)
            self.assertGreater(int(displayed[-1]), 42)
            self.assertIn(f"(lines {displayed[0]}-{displayed[-1]})", detail)
            self.assertLessEqual(len(detail.split(":\n", 1)[1]), 700)

    def test_single_long_match_is_bounded_and_identifies_the_displayed_line(self):
        context = {
            "found": True, "start_line": 8, "end_line": 10,
            "match_start_line": 9, "match_end_line": 9,
            "excerpt": "8: before\n9: target_value = '" + "x" * 900 + "'\n10: after",
        }

        detail = format_patch_failure_detail({"closest_context": context})

        self.assertIn("9: target_value = '", detail)
        self.assertIn("(lines 9-9)", detail)
        self.assertTrue(detail.endswith("…"))
        self.assertLessEqual(len(detail.split(":\n", 1)[1]), 700)

    def test_ambiguity_retains_distinct_reason_and_candidate_spans_without_writing(self):
        original = "def first():\n    return 1   \n\ndef second():\n    return 1\t\n"
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "service.py"
            target.write_text(original, encoding="utf-8")

            result = PatchTextTool().execute(
                {"path": "service.py", "search_block": "return 1", "replace_block": "return 2"},
                workspace,
            )

            self.assertEqual(result["reason"], "patch_search_ambiguous")
            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["match_count"], 2)
            self.assertEqual(result["candidate_locations"], [
                {"start_line": 2, "end_line": 2}, {"start_line": 5, "end_line": 5},
            ])
            detail = format_patch_failure_detail(result)
            self.assertIn("lines 2-2", detail)
            self.assertIn("lines 5-5", detail)
            self.assertIn("unique surrounding", detail)
            self.assertNotIn("Closest context", detail)
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_ambiguity_candidates_are_bounded_but_count_is_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            original = "value = 1\nvalue += 1\n" * 12
            target = workspace / "service.py"
            target.write_text(original, encoding="utf-8")

            result = PatchTextTool().execute(
                {"path": "service.py", "search_block": "value = 1\nvalue += 1", "replace_block": "value = 2"},
                workspace,
            )

            self.assertEqual(result["reason"], "patch_search_ambiguous")
            self.assertEqual(result["match_count"], 12)
            self.assertEqual(len(result["candidate_locations"]), 5)
            self.assertEqual(result["candidate_locations"][0], {"start_line": 1, "end_line": 2})
            self.assertTrue(result["candidate_locations_truncated"])
            self.assertIn("5 of 12", format_patch_failure_detail(result))
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_similar_candidates_remain_diagnostic_and_never_apply_a_fuzzy_patch(self):
        original = "def first():\n    return price * 0.8\n\ndef second():\n    return price * 0.9\n"
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "service.py"
            target.write_text(original, encoding="utf-8")

            result = PatchTextTool().execute(
                {"path": "service.py", "search_block": "return price * 0.85", "replace_block": "return 0"},
                workspace,
            )

            self.assertEqual(result["reason"], "patch_mismatch")
            self.assertTrue(result["closest_context"]["found"])
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_atomic_ambiguity_reports_candidates_and_rolls_back_prior_hunks(self):
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            original = "ALPHA = 1\nBETA = 2\nBETA = 2\n"
            target = workspace / "service.py"
            target.write_text(original, encoding="utf-8")
            session = TerminalSession(workspace, "patch ambiguous block", max_turns=5, auto_approved_for_eval=True)

            observation = session.execute_action(TerminalAction.from_dict({
                "action_type": "patch", "patches": [
                    {"path": "service.py", "search_block": "ALPHA = 1", "replace_block": "ALPHA = 10"},
                    {"path": "service.py", "search_block": "BETA = 2", "replace_block": "BETA = 20"},
                ],
            }))

            self.assertEqual(observation.status, "error")
            self.assertEqual(observation.reason, "patch_search_ambiguous")
            self.assertIn("Candidate locations", observation.stderr)
            self.assertIn("rolled back at hunk 2/2", observation.stderr)
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_atomic_failure_labels_intermediate_line_spans_after_rollback(self):
        from onecode.kernel.terminal_loop import TerminalAction, TerminalSession

        for search, reason, diagnostic in (
            ("BETA = 2", "patch_search_ambiguous", "lines 4-4, lines 5-5"),
            ("BETA = 999", "patch_mismatch", "4: BETA = 2\n5: BETA = 2"),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                original = "ALPHA = 1\nBETA = 2\nBETA = 2\n"
                target = workspace / "service.py"
                target.write_text(original, encoding="utf-8")
                session = TerminalSession(workspace, "repair batch", max_turns=5, auto_approved_for_eval=True)

                observation = session.execute_action(TerminalAction.from_dict({
                    "action_type": "patch", "patches": [
                        {"path": "service.py", "search_block": "ALPHA = 1",
                         "replace_block": "ALPHA = 10\nINSERTED = 20\nEXTRA = 30"},
                        {"path": "service.py", "search_block": search, "replace_block": "BETA = 20"},
                    ],
                }))

                self.assertEqual(observation.status, "error")
                self.assertEqual(observation.reason, reason)
                self.assertEqual(target.read_text(encoding="utf-8"), original)
                self.assertIn(diagnostic, observation.stderr)
                self.assertIn("intermediate file version before rollback", observation.stderr)
                self.assertIn("Read the restored current file before patching again", observation.stderr)


if __name__ == "__main__":
    unittest.main()

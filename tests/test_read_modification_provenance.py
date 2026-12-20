"""A revision observation is not evidence that the observing action wrote it."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import unittest

from onecode.kernel import terminal_prompt_projection as projection
from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep


PATH = "app.py"


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def read(turn: int, text: str, *, path: str = PATH, start: int = 1,
         end: int | None = None) -> TerminalStep:
    lines = text.splitlines()
    end = len(lines) if end is None else end
    output = f"## {path} (lines {start}-{end} of {len(lines)})\n" + "\n".join(
        f"{number:4d} | {line}" for number, line in enumerate(lines[start - 1:end], start)
    )
    event = {"path": path, "content_sha256": digest(text), "start_line": start,
             "end_line": end, "projection_eligible": True, "delivered": False,
             "new_line_count": 0}
    return TerminalStep(turn, TerminalAction("read_file", path=path, start_line=start, end_line=end),
                        TerminalObservation("read_file", "ok", output=output, read_events=(event,)))


def mutation(turn: int, before: str, after: str, *, action: str = "patch",
             status: str = "ok") -> TerminalStep:
    return TerminalStep(turn, TerminalAction(action, path=PATH), TerminalObservation(
        action, status, changed_paths=(PATH,) if before != after else (),
        content_changes={PATH: {"before_sha256": digest(before), "after_sha256": digest(after)}}))


def command(turn: int) -> TerminalStep:
    return TerminalStep(turn, TerminalAction("command", command=("python", "-m", "unittest")),
                        TerminalObservation("command", "ok", exit_code=0, changed_paths=()))


class ReadModificationProvenanceTests(unittest.TestCase):
    old = "VALUE = 'old'\n"
    new = "VALUE = 'new'\n"

    def project(self, steps, *, current=None, budget=16000, window=0):
        snapshots = deepcopy(steps)
        rendered = projection._build_merged_read_projection(
            steps, current_versions=current, global_budget_chars=budget, history_window_start=window)
        self.assertEqual(steps, snapshots, "projection must not mutate observations or delivery state")
        self.assertLessEqual(sum(map(len, rendered.values())), budget)
        return rendered

    def test_patch_source_does_not_drift_after_nonmutating_command(self):
        steps = [read(11, self.old), mutation(12, self.old, self.new)]
        first = self.project(steps, current={PATH: digest(self.new)})[0]
        steps.append(command(13))
        second = self.project(steps, current={PATH: digest(self.new)})[0]
        self.assertIn("modification at Turn 12;", first)
        self.assertIn("modification at Turn 12;", second)
        self.assertNotIn("modification at Turn 13", second)

    def test_reading_other_file_does_not_replace_patch_source(self):
        steps = [read(1, self.old), mutation(2, self.old, self.new), read(3, "OTHER = 1\n", path="other.py")]
        rendered = self.project(steps, current={PATH: digest(self.new)})
        self.assertIn("modification at Turn 2;", rendered[0])
        self.assertNotIn("modification at Turn 3", rendered[0])

    def test_rereading_current_version_keeps_patch_source_and_points_to_visible_body(self):
        steps = [read(1, self.old), mutation(2, self.old, self.new), read(3, self.new)]
        rendered = self.project(steps, current={PATH: digest(self.new)})
        self.assertIn("modification at Turn 2;", rendered[0])
        self.assertIn("body visible", rendered[0])
        self.assertNotIn("re-read", rendered[0])
        self.assertNotIn("old", "\n".join(rendered.values()))
        self.assertIn("VALUE = 'new'", rendered[2])

    def test_unattributed_external_change_does_not_blame_command_or_read(self):
        for tail in (command(2), read(2, self.new)):
            with self.subTest(action=tail.action.action_type):
                rendered = self.project([read(1, self.old), tail], current={PATH: digest(self.new)})
                self.assertIn("modification source unknown", rendered[0])
                self.assertNotIn("modification at Turn", rendered[0])
                self.assertNotIn("VALUE = 'old'", "\n".join(rendered.values()))

    def test_external_change_after_known_patch_is_not_assigned_to_that_patch(self):
        external = "VALUE = 'external'\n"
        for tail in (command(3), read(3, external)):
            with self.subTest(action=tail.action.action_type):
                rendered = self.project([read(1, self.old), mutation(2, self.old, self.new), tail],
                                        current={PATH: digest(external)})
                self.assertIn("modification source unknown", rendered[0])
                self.assertNotIn("modification at Turn", rendered[0])

    def test_version_filter_also_operates_without_filesystem_version_map(self):
        rendered = self.project([read(1, self.old), read(2, self.new)])
        self.assertIn("modification source unknown", rendered[0])
        self.assertNotIn("VALUE = 'old'", "\n".join(rendered.values()))

    def test_window_clipping_keeps_absolute_modification_turn(self):
        steps = [command(101), read(105, self.old), mutation(108, self.old, self.new), command(110)]
        rendered = self.project(steps, current={PATH: digest(self.new)}, window=1)
        self.assertIn("modification at Turn 108;", rendered[1])
        self.assertNotIn("Turn 110", rendered[1])
        clipped = self.project(steps[1:], current={PATH: digest(self.new)})
        self.assertIn("modification at Turn 108;", clipped[0])
        hidden = self.project(steps, current={PATH: digest(self.new)}, window=2)
        self.assertEqual(hidden[1], "")

    def test_no_change_patch_does_not_supersede_unchanged_read(self):
        rendered = self.project([read(1, self.old), mutation(2, self.old, self.old), command(3)],
                                current={PATH: digest(self.old)})
        self.assertIn("VALUE = 'old'", rendered[0])
        self.assertNotIn("superseded", rendered[0])

    def test_measured_command_side_effect_is_a_real_modification_even_on_failure(self):
        for status in ("ok", "error"):
            with self.subTest(status=status):
                steps = [read(1, self.old), mutation(2, self.old, self.new, action="command", status=status),
                         command(3), read(4, self.new)]
                rendered = self.project(steps, current={PATH: digest(self.new)})
                self.assertIn("modification at Turn 2;", rendered[0])
                self.assertIn("body visible", rendered[0])

    def test_partial_current_read_does_not_claim_complete_visibility(self):
        new = "FIRST = 1\nSECOND = 2\n"
        steps = [read(1, self.old), mutation(2, self.old, new), read(3, new, end=1)]
        rendered = self.project(steps, current={PATH: digest(new)})
        self.assertIn("body partial", rendered[0])
        self.assertNotIn("re-read", rendered[0])
        self.assertNotIn("SECOND = 2", "\n".join(rendered.values()))

    def test_budget_omitted_current_body_is_not_claimed_visible(self):
        new = "VALUE = '" + "x" * 2000 + "'\n"
        steps = [read(1, self.old), mutation(2, self.old, new), read(3, new)]
        rendered = self.project(steps, current={PATH: digest(new)}, budget=450)
        visible = projection._verified_projected_read_lines(steps, rendered)
        self.assertFalse(visible.get((PATH, digest(new))))
        self.assertIn("body omitted", rendered[0])
        self.assertNotIn("body visible", rendered[0])
        self.assertNotIn("body partial", rendered[0])

    def test_normalized_mutation_path_still_checks_resulting_content_identity(self):
        changed = mutation(2, self.old, self.new)
        changed = replace(changed, observation=replace(changed.observation,
            changed_paths=("./app.py",), content_changes={"./app.py": changed.observation.content_changes[PATH]}))
        external = "VALUE = 'external'\n"
        rendered = self.project([read(1, self.old), changed, command(3)], current={PATH: digest(external)})
        self.assertIn("modification source unknown", rendered[0])
        self.assertNotIn("modification at Turn", rendered[0])

    def test_rollback_invalidates_intermediate_read_without_blame_on_following_command(self):
        rolled_back = replace(command(3), evidence={"hard_gate_rollback": {
            "triggered": True, "restored_files": [PATH], "removed_files": []}})
        steps = [mutation(1, self.old, self.new), read(2, self.new), rolled_back, command(4), read(5, self.old)]
        rendered = self.project(steps, current={PATH: digest(self.old)})
        self.assertIn("modification source unknown", rendered[1])
        self.assertNotIn("modification at Turn", rendered[1])
        self.assertNotIn("VALUE = 'new'", "\n".join(rendered.values()))
        self.assertIn("body visible", rendered[1])

    def test_external_change_after_rollback_cannot_inherit_rollback_source(self):
        external = "VALUE = 'external'\n"
        for scope in ("single_step", "checkpoint"):
            for tail in (command(4), read(4, external)):
                with self.subTest(scope=scope, action=tail.action.action_type):
                    rollback = replace(command(3), evidence={"hard_gate_rollback": {
                        "triggered": True, "scope": scope, "restored_files": [PATH], "removed_files": []}})
                    steps = [read(1, self.old), mutation(2, self.old, self.new), rollback, tail]
                    rendered = self.project(steps, current={PATH: digest(external)})
                    self.assertIn("modification source unknown", rendered[0])
                    self.assertNotIn("modification at Turn", rendered[0])
                    self.assertNotIn("VALUE = 'old'", "\n".join(rendered.values()))
                    if tail.action.action_type == "read_file":
                        self.assertIn("body visible", rendered[0])
                    else:
                        self.assertIn("body omitted", rendered[0])

    def test_measured_mutation_after_unknown_rollback_reestablishes_provenance(self):
        external = "VALUE = 'external'\n"
        rollback = replace(command(3), evidence={"hard_gate_rollback": {
            "triggered": True, "restored_files": [PATH], "removed_files": []}})
        steps = [read(1, self.old), mutation(2, self.old, self.new), rollback,
                 mutation(4, self.old, external), read(5, external)]
        rendered = self.project(steps, current={PATH: digest(external)})
        self.assertIn("modification at Turn 4;", rendered[0])
        self.assertNotIn("modification at Turn 3", rendered[0])

    def test_batch_retains_current_neighbor_and_attributes_each_stale_member(self):
        old_read, neighbor = read(1, self.old), read(1, "OTHER = 1\n", path="other.py")
        batch = replace(old_read, action=TerminalAction("read_file", paths=(PATH, "other.py")),
            observation=replace(old_read.observation, output=old_read.observation.output + "\n\n" + neighbor.observation.output,
                                read_events=old_read.observation.read_events + neighbor.observation.read_events))
        steps = [batch, mutation(2, self.old, self.new), read(3, self.new)]
        rendered = self.project(steps, current={PATH: digest(self.new)})
        self.assertIn("modification at Turn 2;", rendered[0])
        self.assertIn("body visible", rendered[0])
        self.assertIn("OTHER = 1", rendered[0])
        self.assertNotIn("VALUE = 'old'", "\n".join(rendered.values()))

    def test_visibility_notes_match_exact_budgeted_current_lines(self):
        new = "\n".join(f"LINE_{index} = " + "'" + "x" * 60 + "'" for index in range(12)) + "\n"
        steps = [read(1, self.old), mutation(2, self.old, new), read(3, new)]
        for budget in (0, 80, 180, 300, 500, 800, 1400, 16000):
            with self.subTest(budget=budget):
                rendered = self.project(steps, current={PATH: digest(new)}, budget=budget)
                lines = projection._verified_projected_read_lines(steps, rendered).get((PATH, digest(new)), set())
                note = rendered[0]
                if "body visible" in note:
                    self.assertEqual(lines, set(range(1, 13)))
                elif "body partial" in note:
                    self.assertTrue(lines)
                    self.assertLess(len(lines), 12)
                elif "body omitted" in note:
                    self.assertFalse(lines)

    def test_external_recreation_after_measured_deletion_has_unknown_source(self):
        deleted = replace(mutation(2, self.old, self.new), observation=TerminalObservation(
            "patch", "ok", changed_paths=(PATH,), content_changes={PATH: {
                "before_sha256": digest(self.old), "after_sha256": None}}))
        steps = [read(1, self.old), deleted, command(3)]
        missing = self.project(steps, current={PATH: "unavailable"})
        self.assertIn("modification at Turn 2;", missing[0])
        recreated = self.project(steps, current={PATH: digest(self.new)})
        self.assertIn("modification source unknown", recreated[0])
        self.assertNotIn("modification at Turn", recreated[0])

    def test_unnumbered_legacy_read_cannot_bypass_revision_filter(self):
        old_read = read(1, self.old)
        old_read = replace(old_read, observation=replace(old_read.observation, output=self.old))
        rendered = self.project([old_read, read(2, self.new)], current={PATH: digest(self.new)})
        self.assertIn("modification source unknown", rendered[0])
        self.assertNotIn("VALUE = 'old'", "\n".join(rendered.values()))

    def test_supersession_notice_does_not_cost_more_than_original_notice(self):
        for tail in ([mutation(2, self.old, self.new), read(3, self.new)], [read(2, self.new)]):
            with self.subTest(action=tail[0].action.action_type):
                rendered = self.project([read(1, self.old), *tail], current={PATH: digest(self.new)})
                if tail[0].action.action_type == "patch":
                    original = f"  (superseded by modification at Turn 2; re-read '{PATH}' if needed)"
                else:
                    original = f"  (superseded source version; re-read '{PATH}' if needed)"
                self.assertLessEqual(len(rendered[0]), len(original))

    def test_legacy_mutation_without_result_hash_cannot_explain_external_revision(self):
        legacy = TerminalStep(2, TerminalAction("patch", path=PATH), TerminalObservation("patch", "ok"))
        rendered = self.project([read(1, self.old), legacy, command(3)], current={PATH: digest(self.new)})
        self.assertIn("source unknown", rendered[0])
        self.assertNotIn("modification at Turn", rendered[0])

    def test_failed_rollback_with_no_restored_files_does_not_claim_modification(self):
        rollback = replace(command(2), evidence={"hard_gate_rollback": {
            "triggered": True, "restored_files": [], "removed_files": [], "errors": ["Failed to restore app.py"]}})
        rendered = self.project([read(1, self.old), rollback, command(3)], current={PATH: digest(self.new)})
        self.assertIn("source unknown", rendered[0])
        self.assertNotIn("modification at Turn", rendered[0])


if __name__ == "__main__":
    unittest.main()

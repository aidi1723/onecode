"""Experimental plans remain pure suggestions and never reset sessions or permissions."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.execution_scope import ExecutionScope
from onecode.kernel.long_task_experiments import (
    plan_prompt_compaction,
    plan_failure_focus,
    shadow_read_request,
)
from onecode.kernel.verification_evidence import VerificationComparison


class CompactionPlanTests(unittest.TestCase):
    def test_capacity_trigger_reserves_next_tool_space_without_claiming_progress(self):
        plan = plan_prompt_compaction(prompt_chars=8100, capacity_chars=10000, reserve_chars=2500)
        self.assertTrue(plan.should_compact)
        self.assertEqual(plan.triggers, ("capacity_maintenance",))
        self.assertFalse(plan.semantic_progress)
        self.assertEqual(plan.target_chars, 7500)
        self.assertFalse(plan.rollback_workspace)
        self.assertFalse(plan.reset_budgets)
        self.assertIn("user_constraints", plan.preserve)
        self.assertIn("raw_trace", plan.preserve)

    def test_semantic_progress_is_separate_from_capacity_trigger(self):
        check = VerificationComparison(True, True, (), ("new",), (), ())
        plan = plan_prompt_compaction(prompt_chars=100, capacity_chars=10000, reserve_chars=2000, comparison=check)
        self.assertEqual(plan.triggers, ("verified_stage_progress",))
        self.assertTrue(plan.semantic_progress)
        plan = plan_prompt_compaction(prompt_chars=100, capacity_chars=10000, reserve_chars=2000, comparison=replace(check, comparable=False))
        self.assertFalse(plan.should_compact)

    def test_invalid_capacity_is_not_silently_accepted(self):
        with self.assertRaises(ValueError):
            plan_prompt_compaction(prompt_chars=10, capacity_chars=10, reserve_chars=10)


class FocusPlanTests(unittest.TestCase):
    def test_dependency_order_and_scc_are_explanations_not_root_cause_proof(self):
        # A depends on B and B depends on C; C/B form one atomic cycle.
        focus = plan_failure_focus({"a.py"}, {"a.py": {"b.py"}, "b.py": {"c.py"}, "c.py": {"b.py"}, "unused.py": set()})
        self.assertEqual(focus.components, (("b.py", "c.py"), ("a.py",)))
        self.assertEqual(focus.observed_failure_paths, ("a.py",))
        self.assertNotIn("unused.py", focus.candidate_paths)
        self.assertFalse(focus.root_cause_proven)
        self.assertFalse(focus.restrict_edits)

    def test_unknown_graph_does_not_invent_dependencies_or_cause(self):
        focus = plan_failure_focus({"missing.py"}, {})
        self.assertEqual(focus.components, (("missing.py",),))
        self.assertEqual(focus.unknown_dependency_paths, ("missing.py",))
        self.assertFalse(focus.dependency_graph_complete)

    def test_input_graph_is_not_mutated(self):
        graph = {"a.py": {"b.py"}, "b.py": set()}
        before = {k: set(v) for k, v in graph.items()}
        plan_failure_focus({"a.py"}, graph)
        self.assertEqual(graph, before)


class ShadowReadTests(unittest.TestCase):
    def setUp(self):
        self.request = {"action_type": "read_file", "path": "a.py", "start_line": 1, "end_line": 10}
        self.event = {"path": "a.py", "content_sha256": "a" * 64, "kind": "same_version_repeat", "start_line": 1, "end_line": 10, "new_line_count": 0, "delivered": False}

    def test_specific_repeat_is_shadow_only_and_keeps_exact_evidence(self):
        result = shadow_read_request(self.request, [self.event], scope=ExecutionScope.READ_ONLY,
                                     alternatives=[{"action_type": "patch", "path": "a.py"}, {"action_type": "command", "command": ["python3", "-c", "print(1)"]}, {"action_type": "locate_symbol", "path": "f"}])
        self.assertTrue(result.shadow_would_block)
        self.assertFalse(result.enforced)
        self.assertEqual(result.candidates[0]["content_sha256"], "a" * 64)
        self.assertEqual(result.request, self.request)
        self.assertEqual(result.scope_compatible_alternatives, ({"action_type": "locate_symbol", "path": "f"},))
        self.assertFalse(result.alternatives_authorized)

    def test_recovery_changed_version_and_mixed_batch_not_blocked(self):
        for kind in ("context_recovery", "repair_recovery", "pagination", "changed_version", "initial"):
            event = {**self.event, "kind": kind}
            self.assertFalse(shadow_read_request(self.request, [event], scope="read_only").shadow_would_block)
        mixed = [{**self.event}, {**self.event, "path": "b.py", "kind": "pagination", "new_line_count": 2}]
        result = shadow_read_request({"action_type": "read_file", "paths": ["a.py", "b.py"]}, mixed, scope="read_only")
        self.assertFalse(result.shadow_would_block)
        self.assertEqual(len(result.candidates), 1)

    def test_missing_hash_range_scope_and_legal_alternatives_prevent_claim(self):
        for event in ({**self.event, "content_sha256": ""}, {**self.event, "start_line": None}, {**self.event, "new_line_count": 1}):
            self.assertFalse(shadow_read_request(self.request, [event], scope="read_only").shadow_would_block)
        self.assertFalse(shadow_read_request(self.request, [self.event], scope="invalid").shadow_would_block)
        result = shadow_read_request(self.request, [self.event], scope="read_only", alternatives=[])
        self.assertTrue(result.shadow_would_block)
        self.assertTrue(result.no_scope_compatible_alternative)
        self.assertFalse(result.enforced)

    def test_incomplete_or_mismatched_read_events_do_not_block_request(self):
        request = {"action_type": "read_file", "paths": ["a.py", "b.py"]}
        self.assertFalse(shadow_read_request(request, [self.event], scope="read_only").shadow_would_block)
        self.assertFalse(shadow_read_request(self.request, [{**self.event, "path": "b.py"}], scope="read_only").shadow_would_block)
        self.assertFalse(shadow_read_request({**self.request, "end_line": 20}, [self.event], scope="read_only").shadow_would_block)

    def test_path_escape_alternative_is_excluded(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "a.py").write_text("x=1")
            result = shadow_read_request(self.request, [self.event], scope="read_only", workspace=Path(td),
                                         alternatives=[{"action_type": "read_file", "path": "../outside.py"}])
            self.assertEqual(result.scope_compatible_alternatives, ())


if __name__ == "__main__":
    unittest.main()

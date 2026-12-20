from __future__ import annotations

import unittest

from onecode.kernel import execution_state_policy as policy
from tests.state_policy_adapter import StatePolicy


PINNED_TRANSITION_DIGEST = "f970927485cf5859957378295b2e681c2a849fce228c35fc8cc0ab1c1f43f3dc"


class ExecutionStatePolicyTests(unittest.TestCase):
    def test_all_64_transitions_match_legacy_oracle_and_digest(self) -> None:
        self.assertEqual(policy.table_validation_errors(), [])
        self.assertEqual(policy.transition_table_digest(), PINNED_TRANSITION_DIGEST)
        self.assertEqual(StatePolicy.transition_table_digest(), PINNED_TRANSITION_DIGEST)
        self.assertEqual(StatePolicy.transition_invariant_violations(), [])
        for state in range(policy.STATE_COUNT):
            with self.subTest(state=state):
                expected = StatePolicy.transition(state)
                actual = policy.transition_for_state(state)
                self.assertEqual(actual.source_state, expected.source_status_code)
                self.assertEqual(actual.target_state, expected.status_code)
                self.assertEqual(actual.action, expected.action)
                self.assertEqual(
                    policy.LEGACY_REASON_BY_ID.get(actual.reason_id) if actual.reason_id else None,
                    expected.reason,
                )

    def test_classification_reason_sets_match_legacy_contract(self) -> None:
        for name in (
            "SOVEREIGNTY_REASONS",
            "POLICY_HALT_REASONS",
            "TIMEOUT_REASONS",
            "SOFT_MISS_REASONS",
            "EXECUTION_FAULT_REASONS",
            "INVALID_PLAN_REASONS",
            "COMPLETION_REASONS",
            "SELF_AUDIT_REASONS",
            "STEP_RECOVERABLE_TOOL_REASONS",
        ):
            with self.subTest(reason_set=name):
                self.assertEqual(getattr(policy, name), getattr(StatePolicy, name))
        self.assertEqual(policy.known_outcome_reasons(), StatePolicy.known_outcome_reasons())

    def test_outcome_classification_matches_legacy_for_known_reasons(self) -> None:
        for status in ("completed", "skipped", "halted", "denied", "error"):
            for reason in policy.known_outcome_reasons() | {None}:
                with self.subTest(status=status, reason=reason):
                    self.assertEqual(
                        policy.classify_outcome(status, reason),
                        StatePolicy.classify_outcome(status, reason),
                    )
        self.assertEqual(policy.classify_outcome_checked("error", "new_unknown"), (40, False))

    def test_resume_classification_matches_legacy_contract(self) -> None:
        cases = (
            ("ready", None),
            ("ignored", "path_outside_workspace"),
            ("ignored", "malformed_manifest"),
            ("ignored", "invalid_checkpoint_evidence"),
            ("ignored", "checkpoint_sha_mismatch"),
            ("ignored", "missing_file"),
            ("ignored", "sha256_mismatch"),
            ("apply_patch", "patch_base_ready"),
            ("halted", "patch_resume_conflict"),
            ("ignored", "patch_target_unreadable"),
            ("ignored", "patch_replace_block_missing"),
        )
        for status, reason in cases:
            with self.subTest(status=status, reason=reason):
                self.assertEqual(
                    policy.classify_resume_audit(status, reason),
                    StatePolicy.classify_resume_audit(status, reason),
                )

    def test_action_permission_matrix_matches_legacy(self) -> None:
        actions = (
            "read_text", "list_files", "search_text", "glob_files", "git_status", "git_diff",
            "outline", "write_text", "patch_text", "run_command", "execute_pytest", "unknown",
        )
        for state in range(policy.STATE_COUNT):
            for action in actions:
                with self.subTest(state=state, action=action):
                    legacy = StatePolicy.action_ruling(state, action)
                    neutral = policy.action_ruling(state, action)
                    self.assertEqual(neutral["outcome"], legacy["outcome"])
                    self.assertEqual(
                        policy.action_reason(neutral["reason_id"]),
                        legacy["reason"],
                    )

    def test_state_aggregation_and_entropy_match_legacy_oracle(self) -> None:
        samples = [[], *([state] for state in range(64))]
        samples.extend([left, right] for left in range(64) for right in range(64))
        samples.extend(
            [left, middle, right]
            for left in (0, 7, 17, 40, 47, 63)
            for middle in (0, 7, 17, 40, 47, 63)
            for right in range(64)
        )
        for states in samples:
            with self.subTest(states=states):
                expected = StatePolicy.entropy_regulated_status(states)
                actual = policy.entropy_regulated_state(states)
                self.assertEqual(actual, expected)
                self.assertEqual(policy.aggregate_state(states), StatePolicy.aggregate_status(states))

    def test_degraded_state_classification_matches_legacy_for_all_states(self) -> None:
        from onecode.kernel.runtime_telemetry import is_degraded_status

        for state in range(64):
            with self.subTest(state=state):
                self.assertEqual(policy.is_degraded_state(state), is_degraded_status(state))


if __name__ == "__main__":
    unittest.main()

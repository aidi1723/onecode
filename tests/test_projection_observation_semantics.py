"""Continuous sign projections do not certify contracts or diagnose heuristic defects."""
import unittest

from tests.state_policy_adapter import StatePolicy
from onecode.kernel.hypercube_vector import StateVector6D


class ProjectionObservationSemanticsTests(unittest.TestCase):
    def test_majority_pass_bits_preserve_actual_failures(self):
        evidence = {'ast_valid_files': 2, 'total_files': 3, 'passed_assertions': 6,
                    'total_assertions': 10, 'diff_files': 0, 'workspace_files': 10,
                    'turns_used': 1, 'max_turns': 10, 'goal_progress': 0.8}
        vector = StateVector6D.from_evidence(evidence)
        self.assertEqual(vector.to_discrete_status_code(), 63)
        diagnostics = vector.diagnostic_projection(evidence)
        self.assertEqual(diagnostics['dimensions'][0]['state'], 'confirmed_defect')
        self.assertEqual(diagnostics['dimensions'][1]['state'], 'confirmed_defect')
        step = StatePolicy.next_remediation_step(63, confidence=vector.confidence, evidence=evidence)
        self.assertEqual(step['target_line'], 0)
        self.assertEqual(step['measurement_state'], 'confirmed_defect')
        self.assertNotEqual(step['remediation_action'], 'converged_finish')

    def test_patch_locality_and_elapsed_turns_are_heuristic_observations(self):
        evidence = {'ast_valid_files': 1, 'total_files': 1, 'passed_assertions': 3,
                    'total_assertions': 3, 'diff_files': 1, 'workspace_files': 2,
                    'turns_used': 7, 'max_turns': 10, 'goal_progress': 1.0,
                    'verification_certified': True}
        vector = StateVector6D.from_evidence(evidence)
        self.assertEqual(vector.q2, 0.0)
        self.assertLess(vector.q3, 0)
        diagnostics = vector.diagnostic_projection(evidence)
        self.assertEqual(diagnostics['dimensions'][2]['state'], 'locality_observation')
        self.assertEqual(diagnostics['dimensions'][3]['state'], 'resource_observation')
        self.assertTrue(diagnostics['verification_certified'])
        self.assertNotEqual(StatePolicy.next_remediation_step(vector.to_discrete_status_code(),
            confidence=vector.confidence, evidence=evidence)['measurement_state'], 'confirmed_defect')

    def test_projection_peak_alone_is_not_verification(self):
        vector = StateVector6D.from_discrete_code(63)
        diagnostics = vector.diagnostic_projection({})
        self.assertFalse(diagnostics['verification_certified'])
        self.assertEqual(diagnostics['dimensions'][0]['state'], 'unmeasured')


if __name__ == '__main__':
    unittest.main()

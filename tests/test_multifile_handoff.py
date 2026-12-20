"""Offline multi-file handoff and declared acceptance regressions."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.long_task_experiments import phased_effort_metrics
from onecode.kernel.phased_terminal import (
    _extract_phase1_inspected_impl_files,
    _extract_plan_summary,
    run_phased_terminal_session,
)
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import VerifierSpec
from tests.sandbox_test_harness import install_sandbox_docker_stub


class MultiFileHandoffTests(unittest.TestCase):
    def test_effort_uses_versioned_delivered_lines_and_not_just_path_recurrence(self):
        event = {'path': 'a.py', 'delivered': True, 'delivered_lines': [1, 2], 'content_sha256': 'a' * 64}
        steps = [
            {'action': {'action_type': 'read_file'}, 'observation': {'read_events': [event]}},
            {'action': {'action_type': 'read_file'}, 'observation': {'read_events': [
                dict(event, delivered_lines=[2]), dict(event, delivered_lines=[2, 3]),
                dict(event, content_sha256='b' * 64), dict(event, delivered=False),
            ]}},
            {'action': {'action_type': 'patch'}, 'observation': {'status': 'ok', 'content_changes': {
                'a.py': {'before_sha256': 'b' * 64, 'after_sha256': 'b' * 64},
            }}},
        ]
        metrics = phased_effort_metrics(steps, phase1_turns=1, verified_finish=False)
        self.assertEqual(metrics['versioned_file_reads'], 4)
        self.assertEqual(metrics['repeated_file_reads'], 1)
        self.assertEqual(metrics['repeated_read_ratio'], 0.25)
        self.assertIsNone(metrics['first_effective_edit_turn'])
        self.assertIsNone(metrics['first_acceptance_passed'])
        self.assertIsNone(metrics['verification_to_completion_turns'])

    def test_partial_batch_only_hands_off_delivered_receipts(self):
        steps = [{
            'action': {'action_type': 'read_file', 'paths': ['a.py', 'missing.py', 'tests/test_a.py']},
            'observation': {'status': 'ok', 'read_events': [
                {'path': './a.py', 'delivered': True},
                {'path': 'missing.py', 'delivered': False, 'kind': 'failure'},
                {'path': 'tests/test_a.py', 'delivered': True},
            ]},
        }]
        self.assertEqual(_extract_phase1_inspected_impl_files(steps), ['a.py'])
        summary = _extract_plan_summary({'steps': steps})
        self.assertIn('Inspected source files: a.py', summary)
        self.assertIn('Inspected test files: tests/test_a.py', summary)
        self.assertNotIn('missing.py', summary)

    def test_plan_preserves_verified_reads_and_early_failure_alongside_explanation(self):
        summary = _extract_plan_summary({
            'explanation': 'Correct the calculation.',
            'steps': [
                {'action': {'action_type': 'read_file', 'paths': ['./source.py', 'consumer.py']},
                 'observation': {'status': 'ok'}},
                {'action': {'action_type': 'read_file', 'path': 'source.py'}, 'observation': {'status': 'ok'}},
                {'action': {'action_type': 'read_file', 'path': 'missing.py'}, 'observation': {'status': 'error'}},
                {'action': {'action_type': 'command', 'command': ['python', '-m', 'unittest']},
                 'observation': {'status': 'error', 'exit_code': 1,
                                 'stderr': 'FAIL: test_total (tests.Invoice)\nAssertionError: 7 != 9\n' + 'noise\n' * 400}},
            ],
        })
        self.assertIn('Correct the calculation.', summary)
        self.assertEqual(summary.count('source.py'), 1)
        self.assertIn('consumer.py', summary)
        self.assertNotIn('missing.py', summary)
        self.assertIn('test_total', summary)
        self.assertIn('AssertionError: 7 != 9', summary)
        self.assertLessEqual(len(summary), 4096)

    def test_long_explanation_does_not_displace_observed_paths_or_final_repair_step(self):
        summary = _extract_plan_summary({
            'explanation': 'investigate ' * 2500 + 'repair here',
            'steps': [{'action': {'action_type': 'read_file', 'read_ranges': [{'path': 'observed.py'}]},
                       'observation': {'status': 'ok', 'output': 'do not dump source'}}],
        })
        self.assertLessEqual(len(summary), 4096)
        self.assertIn('observed.py', summary)
        self.assertIn('investigate', summary)
        self.assertIn('repair here', summary)
        self.assertNotIn('do not dump source', summary)

    def exercise_invoice(self, repair):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (workspace / 'input_data.py').write_text('QUANTITY = 1\n')
        (workspace / 'price.py').write_text('PRICE = 2\n')
        (workspace / 'invoice.py').write_text(
            'from input_data import QUANTITY\nfrom price import PRICE\nTOTAL = PRICE + QUANTITY\n')
        (workspace / 'tests').mkdir()
        (workspace / 'tests/test_invoice.py').write_text(
            'import unittest\nfrom invoice import TOTAL\nclass Invoice(unittest.TestCase):\n'
            '    def test_total(self): self.assertEqual(TOTAL, 15)\n')
        install_sandbox_docker_stub(self)
        spec = VerifierSpec('invoice-contract', [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'], '.', 5000)
        actions = [
            {'action_type': 'read_file', 'paths': ['input_data.py', 'price.py']},
            {'action_type': 'read_file', 'path': 'invoice.py'},
            {'action_type': 'read_file', 'path': 'tests/test_invoice.py'},
            {'action_type': 'finish', 'explanation': 'Correct the calculation.'},
            {'action_type': 'patch', 'path': 'input_data.py', 'search_block': 'QUANTITY = 1', 'replace_block': 'QUANTITY = 3'},
            {'action_type': 'patch', 'path': 'price.py', 'search_block': 'PRICE = 2', 'replace_block': 'PRICE = 5'},
            {'action_type': 'finish'},
        ]
        if repair:
            actions.append({'action_type': 'patch', 'path': 'invoice.py',
                            'search_block': 'TOTAL = PRICE + QUANTITY', 'replace_block': 'TOTAL = (PRICE * QUANTITY)'})
        prompts = []
        replies = iter(actions)

        def provider(prompt):
            prompts.append(prompt)
            return json.dumps(next(replies, {'action_type': 'finish'}))

        with patch.dict(os.environ, {
            'ONECODE_HOME': str(workspace / 'settings'), 'ONECODE_ADAPTIVE_TURN_BUDGET': '0',
            'ONECODE_RUN_COMMAND_SANDBOX': 'host', 'ONECODE_EXTENDED_TELEMETRY': '0',
            'ONECODE_GOVERNANCE_MODE': 'evidence',
        }):
            result = run_phased_terminal_session(
                'Set quantity to 3 and price to 5. Calculate total as their product.', workspace, provider,
                max_turns=12, plan_turns=4, approval_mode='strict', execution_approval=lambda _: True,
                verifier_specs=(spec,), sandbox_config=SandboxConfig(workspace))
        self.assertEqual(result['phase1_turns'], 4)
        self.assertIn('phase_alignment', result)
        self.assertNotIn('syn' + 'astry_profile', result)
        for path in ('input_data.py', 'price.py', 'invoice.py', 'tests/test_invoice.py'):
            self.assertIn(path, result['phase1_summary'])
            self.assertIn(path, prompts[4])
        self.assertIn('invoice-contract', prompts[7])
        self.assertIn('test_total', prompts[7])
        self.assertEqual(result['turns_completed'], len(prompts))
        self.assertIn('invoice.py:1-3', result['phase1_summary'])
        metrics = result['effort_metrics']
        self.assertEqual(metrics['first_effective_edit_turn'], 5)
        self.assertEqual(metrics['versioned_file_reads'], 4)
        self.assertEqual(metrics['repeated_read_ratio'], 0)
        self.assertEqual(metrics['first_acceptance_turn'], 7)
        self.assertIs(metrics['first_acceptance_passed'], False)
        return result

    def test_failed_first_finish_repairs_the_third_file_and_reverifies(self):
        result = self.exercise_invoice(repair=True)
        self.assertEqual(result['status'], 'completed', result.get('reason'))
        self.assertTrue(result['verifier_passed'])
        self.assertEqual(result['turns_completed'], 9)
        self.assertEqual(result['effort_metrics']['verified_finish_turn'], 9)
        self.assertEqual(result['effort_metrics']['verification_to_completion_turns'], 0)
        self.assertCountEqual(result['net_modified_files'], ('input_data.py', 'price.py', 'invoice.py'))

    def test_partial_cross_file_changes_cannot_be_certified(self):
        result = self.exercise_invoice(repair=False)
        self.assertEqual(result['status'], 'halted')
        self.assertFalse(result['verifier_passed'])
        self.assertIsNone(result['effort_metrics']['verified_finish_turn'])
        self.assertIsNone(result['effort_metrics']['verification_to_completion_turns'])
        self.assertLessEqual(result['turns_completed'], 12)
        self.assertEqual(result['verifier_results'][0]['status'], 'failed')

"""Controlled terminal integration, never a live-model success measurement.

Only the provider's decisions are scripted. Patches, unittest subprocesses,
candidate restoration, acceptance, WAL persistence and inspect use real code.
No external API, synthetic verifier result or preloaded session state is used.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.cli import main
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.run_inspection import ledger_matches_workspace, read_global_wal_run_entry
from onecode.kernel.terminal_progress import selection_key
from onecode.kernel.verification_evidence import VerificationRun
from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
from tests.test_p5e_restoration_guidance import TEST_SOURCE


COMMAND = [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']
MATCHED = 'Current inputs match the restored candidate'
EXPECTED_IDS = {f'test_thresholds.Thresholds.test_{i}' for i in range(1, 7)}


def command(*extra):
    return {'action_type': 'command', 'command': [*COMMAND, *extra]}


def change(old, new):
    return {'action_type': 'patch', 'path': 'app.py',
            'search_block': f'VALUE = {old}', 'replace_block': f'VALUE = {new}'}


def recovery_actions():
    return [
        {'action_type': 'read_file', 'paths': ['app.py', 'tests/test_thresholds.py']},
        change(0, 5), command(), change(5, 2), command(),
    ]


class ScriptedRestorationProvider:
    """Records actual received prompts and disk bytes; does not claim wire usage."""

    def __init__(self, workspace, actions, *, interrupt=False):
        self.workspace = workspace
        self.actions = iter(actions)
        self.interrupt = interrupt
        self.received = []

    def complete(self, prompt, **kwargs):
        inputs = snapshot_verifier_inputs(self.workspace)
        self.received.append({
            'prompt': prompt,
            'app_bytes': (self.workspace / 'app.py').read_bytes(),
            'test_bytes': (self.workspace / 'tests/test_thresholds.py').read_bytes(),
            'input_revision': hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest(),
        })
        try:
            action = next(self.actions)
        except StopIteration:
            if self.interrupt:
                # Non-retryable controlled interruption before a response/receipt.
                raise ValueError('controlled offline provider interruption') from None
            raise AssertionError('Unexpected provider call beyond the frozen action script') from None
        return json.dumps(action)


class ControlledRestorationDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        (self.workspace / 'app.py').write_text('VALUE = 0\n')
        (self.workspace / 'tests').mkdir()
        self.test_path = self.workspace / 'tests/test_thresholds.py'
        self.test_path.write_text(TEST_SOURCE)
        self.original_tests = self.test_path.read_bytes()
        self.test_digest = hashlib.sha256(self.original_tests).hexdigest()
        environment = patch.dict(os.environ, {
            'ONECODE_HOME': str(self.root / 'settings'),
            'ONECODE_AGENT_MODE': 'terminal', 'ONECODE_GOVERNANCE_MODE': 'off',
            'ONECODE_PHASED_SESSION': '0', 'ONECODE_ROLLBACK_ON_FAILURE': '0',
            'ONECODE_EXECUTION_SCOPE': '', 'ONECODE_RUN_COMMAND_SANDBOX': 'host',
            'ONECODE_HOST_VERIFIER': '', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0',
            'ONECODE_SEMANTIC_SUMMARY': '0', 'ONECODE_LONG_TASK_SHADOW': '0',
            'ONECODE_PROVIDER_RETRY_BASE_SLEEP': '0', 'PYTHONDONTWRITEBYTECODE': '1',
        })
        environment.start()
        self.addCleanup(environment.stop)

    def run_controlled(self, actions, *, interrupt=False, max_turns=None):
        self.provider = ScriptedRestorationProvider(self.workspace, actions, interrupt=interrupt)
        # The explicit dummy configuration prevents credential discovery. Any
        # accidental transport call is a test failure, never an external request.
        with patch('onecode.kernel.model_provider._SAFE_OPENER.open',
                   side_effect=AssertionError('External API forbidden in controlled coverage')) as network:
            result = run_model_task(
                'Make all six original threshold tests pass', self.workspace,
                run_id='controlled-p6-restoration', provider=self.provider,
                provider_kind='openai-compatible', endpoint='https://offline.invalid/v1',
                api_key='offline-fixture-not-a-credential', model='offline-scripted',
                agent_mode='terminal', require_explicit_approval=False,
                max_turns=max_turns if max_turns is not None else len(actions),
                rollback_on_failure=False,
            )
        network.assert_not_called()
        self.assertEqual(self.test_path.read_bytes(), self.original_tests)
        for received in self.provider.received:
            self.assertEqual(received['test_bytes'], self.original_tests)
        self.assertEqual(result['wal_write_status'], 'ok')
        self.assertEqual(result['provider_retries'], 0)
        self.assertEqual(len(result['terminal_steps']), len(actions))
        return result

    def runs(self, result):
        return [(step, VerificationRun.from_dict(step['evidence']['verification_run']))
                for step in result['terminal_steps'] if 'verification_run' in step.get('evidence', {})]

    def assert_recovery(self, result):
        rows = self.runs(result)
        baseline, regressed = rows[0][1], rows[1][1]
        self.assertEqual((len(baseline.passed_ids), len(regressed.passed_ids)), (5, 2))
        self.assertEqual(set(baseline.collected_ids), EXPECTED_IDS)
        self.assertEqual(set(regressed.collected_ids), EXPECTED_IDS)
        self.assertEqual(selection_key(baseline), selection_key(regressed))
        self.assertEqual(baseline.test_hashes, regressed.test_hashes)
        self.assertEqual(baseline.test_hashes['tests/test_thresholds.py'], self.test_digest)
        for run in (baseline, regressed):
            self.assertTrue(run.completed)
            self.assertTrue(run.trusted_runner)
            self.assertFalse(run.errors)
            self.assertFalse(run.collection_errors)
        self.assertEqual(baseline.source_hashes['app.py'], hashlib.sha256(b'VALUE = 5\n').hexdigest())
        self.assertEqual(regressed.source_hashes['app.py'], hashlib.sha256(b'VALUE = 2\n').hexdigest())
        restoration = rows[1][0]['evidence']['verification_comparison']['restoration']
        self.assertTrue(restoration['rolled_back'])
        self.assertEqual(restoration['errors'], [])
        self.assertTrue(restoration['requires_reverification'])
        self.assertEqual(restoration['current_verification_state'], 'unverified_after_restoration')
        self.assertNotEqual(restoration['observed_command_revision'], restoration['current_revision'])
        restored_inputs = {**baseline.source_hashes, **baseline.test_hashes}
        self.assertEqual(restoration['current_revision'], hashlib.sha256(
            json.dumps(restored_inputs, sort_keys=True).encode()).hexdigest())
        self.assertFalse(rows[1][0]['evidence']['verification_run_current'])
        self.assertEqual(self.provider.received[5]['app_bytes'], b'VALUE = 5\n')
        prompt = self.provider.received[5]['prompt']
        self.assertIn(MATCHED, prompt)
        self.assertIn('not yet reverified', prompt.lower())
        self.assertIn(selection_key(baseline), prompt)
        self.assertIn('same selection', prompt)
        events = [step for step in result['terminal_steps']
                  if (step.get('evidence', {}).get('verification_comparison') or {}).get('restoration')]
        self.assertEqual(len(events), 1, 'Historical comparisons must not be recounted as restorations')
        return rows, restoration

    def assert_confirmed_followup(self, result, restoration):
        evidence = result['terminal_steps'][5]['evidence']
        receipt = evidence['prompt_delivery']
        self.assertEqual(receipt['status'], 'response_confirmed')
        self.assertEqual(receipt['source_step_count'], 5)
        self.assertEqual(receipt['prompt_sha256'], hashlib.sha256(
            self.provider.received[5]['prompt'].encode()).hexdigest())
        self.assertEqual(self.provider.received[5]['input_revision'], restoration['current_revision'])
        self.assertNotIn('wire_body_sha256', receipt, 'Scripted provider is not remote wire evidence')

    def assert_inspect_and_wal(self, result):
        with patch('builtins.print') as printed:
            code = main(['inspect', '--workspace', str(self.workspace), '--run-id', result['run_id']])
        self.assertEqual(code, 0)
        inspected = json.loads(printed.call_args.args[0])
        for field in ('status', 'reason', 'partial', 'delivery_status', 'verifier_passed', 'next_action'):
            self.assertEqual(inspected[field], result[field], field)
        entry, _, error = read_global_wal_run_entry(self.workspace, result['run_id'])
        self.assertIsNone(error)
        self.assertTrue(entry['as'])
        for asset in entry['as']:
            path = Path(asset['p'])
            path = path if path.is_absolute() else self.workspace / path
            self.assertEqual(asset['s'], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertIsNone(ledger_matches_workspace(self.workspace))
        self.assertEqual(self.test_path.read_bytes(), self.original_tests)

    def test_real_restoration_prompt_reverification_finish_and_wal_delivery(self):
        actions = [*recovery_actions(), command(), {'action_type': 'finish'},
                   change(5, 6), command(), {'action_type': 'finish', 'explanation': 'All six verified'}]
        result = self.run_controlled(actions)
        rows, restoration = self.assert_recovery(result)
        self.assert_confirmed_followup(result, restoration)
        self.assertEqual([len(run.passed_ids) for _, run in rows], [5, 2, 5, 6])
        reverified = rows[2][1]
        self.assertEqual(selection_key(reverified), selection_key(rows[0][1]))
        self.assertEqual(reverified.source_hashes, rows[0][1].source_hashes)
        self.assertEqual(reverified.test_hashes, rows[0][1].test_hashes)
        self.assertTrue(rows[2][0]['evidence']['verification_run_current'])
        rejected_finish = result['terminal_steps'][6]
        self.assertEqual(rejected_finish['observation']['status'], 'error')
        self.assertEqual(rejected_finish['observation']['reason'], 'failing_verification_tests')
        self.assertNotIn(MATCHED, self.provider.received[6]['prompt'])
        self.assertIn('test_thresholds.Thresholds.test_6', self.provider.received[6]['prompt'])
        final_run = rows[-1][1]
        self.assertEqual(set(final_run.passed_ids), EXPECTED_IDS)
        self.assertEqual(set(final_run.collected_ids), EXPECTED_IDS)
        self.assertEqual(final_run.returncode, 0)
        self.assertTrue(final_run.completed)
        self.assertTrue(final_run.trusted_runner)
        self.assertFalse(final_run.errors)
        self.assertFalse(final_run.collection_errors)
        self.assertEqual(final_run.source_hashes['app.py'], hashlib.sha256(b'VALUE = 6\n').hexdigest())
        self.assertEqual(final_run.test_hashes['tests/test_thresholds.py'], self.test_digest)
        self.assertEqual(result['terminal_steps'][-1]['action']['action_type'], 'finish')
        self.assertEqual(result['terminal_steps'][-1]['observation']['status'], 'ok')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['delivery_status'], 'deliverable')
        self.assertTrue(result['verifier_passed'])
        self.assertEqual((self.workspace / 'app.py').read_bytes(), b'VALUE = 6\n')
        self.assert_inspect_and_wal(result)

    def test_five_of_six_reverification_and_rejected_finish_exhaust_without_delivery(self):
        result = self.run_controlled([*recovery_actions(), command(), {'action_type': 'finish'}])
        rows, restoration = self.assert_recovery(result)
        self.assert_confirmed_followup(result, restoration)
        self.assertEqual(len(rows[-1][1].passed_ids), 5)
        self.assertEqual(rows[-1][1].failed_ids, {'test_thresholds.Thresholds.test_6'})
        self.assertNotEqual(result['status'], 'completed')
        self.assertEqual(result['reason'], 'turn_limit_exhausted')
        self.assertEqual(result['delivery_status'], 'blocked')
        self.assertFalse(result['verifier_passed'])
        self.assertEqual(result['terminal_steps'][-1]['observation']['status'], 'error')
        self.assertEqual((self.workspace / 'app.py').read_bytes(), b'VALUE = 5\n')
        self.assert_inspect_and_wal(result)

    def test_six_of_six_without_finish_is_still_not_deliverable(self):
        result = self.run_controlled([*recovery_actions(), command(), change(5, 6), command()])
        rows, restoration = self.assert_recovery(result)
        self.assert_confirmed_followup(result, restoration)
        self.assertEqual(set(rows[-1][1].passed_ids), EXPECTED_IDS)
        self.assertFalse(any(step['action']['action_type'] == 'finish' for step in result['terminal_steps']))
        self.assertNotEqual(result['status'], 'completed')
        self.assertEqual(result['reason'], 'turn_limit_exhausted')
        self.assertEqual(result['delivery_status'], 'blocked')
        self.assertEqual((self.workspace / 'app.py').read_bytes(), b'VALUE = 6\n')
        self.assert_inspect_and_wal(result)

    def test_interruption_after_restore_has_no_confirmation_or_false_delivery(self):
        result = self.run_controlled(recovery_actions(), interrupt=True, max_turns=8)
        self.assert_recovery(result)
        interrupted_digest = hashlib.sha256(self.provider.received[5]['prompt'].encode()).hexdigest()
        confirmed = [step.get('evidence', {}).get('prompt_delivery', {}).get('prompt_sha256')
                     for step in result['terminal_steps']]
        self.assertNotIn(interrupted_digest, confirmed)
        self.assertEqual(result['reason'], 'provider_error')
        self.assertEqual(result['delivery_status'], 'blocked')
        self.assertFalse(result['verifier_passed'])
        self.assertEqual((self.workspace / 'app.py').read_bytes(), b'VALUE = 5\n')
        self.assert_inspect_and_wal(result)

    def test_different_selection_success_cannot_replace_recovery_obligation(self):
        result = self.run_controlled([*recovery_actions(), command('-k', 'test_1'), {'action_type': 'finish'}])
        rows, restoration = self.assert_recovery(result)
        self.assert_confirmed_followup(result, restoration)
        self.assertEqual(len(rows[-1][1].passed_ids), 1)
        self.assertEqual(rows[-1][1].returncode, 0)
        self.assertNotEqual(selection_key(rows[-1][1]), selection_key(rows[0][1]))
        self.assertIn(MATCHED, self.provider.received[6]['prompt'])
        self.assertEqual(result['delivery_status'], 'blocked')
        self.assertFalse(result['verifier_passed'])
        self.assertEqual(result['terminal_steps'][-1]['observation']['status'], 'error')
        self.assert_inspect_and_wal(result)


if __name__ == '__main__':
    unittest.main()

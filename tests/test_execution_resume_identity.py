import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.kernel.execution_contracts import ExecutionPlan, ExecutionStep, ToolCallSpec
from onecode.kernel.execution_engine import execute_plan
from onecode.kernel.run_inspection import inspect_run, ledger_matches_workspace


def step(name, tool, params, depends=()):
    return ExecutionStep(name, name, [ToolCallSpec(tool, params)], list(depends))


class ExecutionResumeIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        env = patch.dict(os.environ, {'ONECODE_HOME': str(self.root / 'home'),
                                    'ONECODE_RUN_COMMAND_SANDBOX': 'host'})
        env.start()
        self.addCleanup(env.stop)

    def run_plan(self, plan, run_id, source=None):
        return execute_plan(plan, self.workspace, run_id=run_id, resume_from_run_id=source,
                            approval_callback=lambda _: True)

    def shipment(self):
        return ExecutionPlan('Shipment', [
            step('draft', 'write_text', {'path': 'status.txt', 'content': 'draft'}),
            step('label', 'read_text', {'path': 'label.txt'}, ['draft']),
            step('pack', 'write_text', {'path': 'status.txt', 'content': 'packed'}, ['label']),
        ])

    def append_plan(self):
        return ExecutionPlan('Append once', [
            step('append', 'run_command', {'argv': [sys.executable, '-c',
                 "with open('orders.txt','a') as f: f.write('order-17\\n')"]}),
            step('label', 'read_text', {'path': 'label.txt'}, ['append']),
        ])

    def test_same_path_later_step_executes_and_resume_chain_preserves_final_artifact(self):
        plan = self.shipment()
        first = self.run_plan(plan, 'first')
        self.assertFalse(first.success)
        self.assertEqual((self.workspace / 'status.txt').read_text(), 'draft')
        (self.workspace / 'label.txt').write_text('ready')
        second = self.run_plan(plan, 'second', 'first')
        self.assertTrue(second.success)
        self.assertEqual((self.workspace / 'status.txt').read_text(), 'packed')
        third = self.run_plan(plan, 'third', 'second')
        self.assertTrue(third.success)
        self.assertEqual((self.workspace / 'status.txt').read_text(), 'packed')
        for name in ('second', 'third'):
            code, inspection = inspect_run(self.workspace, name)
            self.assertEqual((code, inspection['status']), (0, 'completed'))
        self.assertIsNone(ledger_matches_workspace(self.workspace))

    def test_fresh_same_path_plan_final_asset_evidence_uses_last_write(self):
        (self.workspace / 'label.txt').write_text('ready')
        self.assertTrue(self.run_plan(self.shipment(), 'first').success)
        self.assertIsNone(ledger_matches_workspace(self.workspace))
        (self.workspace / 'status.txt').write_text('tampered')
        self.assertEqual(ledger_matches_workspace(self.workspace), 'asset_hash_mismatch')

    def test_repeated_same_run_identity_cannot_reexecute_append(self):
        (self.workspace / 'label.txt').write_text('ready')
        plan = self.append_plan()
        self.assertTrue(self.run_plan(plan, 'first').success)
        journal = self.workspace / '.onecode/runs/first/execution-operations.json'
        before = journal.read_bytes()
        repeated = self.run_plan(plan, 'first')
        self.assertFalse(repeated.success)
        self.assertEqual(repeated.reason, 'run_id_already_used')
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual((self.workspace / 'orders.txt').read_text().splitlines(), ['order-17'])

    def test_default_run_id_still_records_recoverable_operation_identity(self):
        from onecode.kernel.execution_plan_loader import execution_trace_to_dict

        result = execute_plan(self.append_plan(), self.workspace, approval_callback=lambda _: True)
        payload = execution_trace_to_dict(result)
        run_id = payload.get('run_id')
        self.assertIsInstance(run_id, str)
        self.assertTrue((self.workspace / '.onecode/runs' / run_id / 'execution-operations.json').is_file())
        (self.workspace / 'label.txt').write_text('ready')
        self.assertTrue(self.run_plan(self.append_plan(), 'second', run_id).success)
        self.assertEqual((self.workspace / 'orders.txt').read_text().splitlines(), ['order-17'])

    def test_changed_plan_cannot_hide_uncertain_effect_under_existing_run_id(self):
        from onecode.kernel.execution_resume import ExecutionJournal

        plan = self.append_plan()
        journal = ExecutionJournal(self.workspace, 'first', plan, None)
        journal.start(plan.steps[0], 0, plan.steps[0].tool_calls[0])
        changed = ExecutionPlan('Different task', plan.steps)
        result = self.run_plan(changed, 'first')
        self.assertFalse(result.success)
        self.assertFalse((self.workspace / 'orders.txt').exists())

    def test_resume_destination_with_existing_journal_is_not_overwritten(self):
        (self.workspace / 'label.txt').write_text('ready')
        plan = self.append_plan()
        self.run_plan(plan, 'first')
        self.run_plan(plan, 'second', 'first')
        journal = self.workspace / '.onecode/runs/second/execution-operations.json'
        before = journal.read_bytes()
        result = self.run_plan(plan, 'second', 'first')
        self.assertFalse(result.success)
        self.assertEqual(journal.read_bytes(), before)

    def test_revised_plan_retains_previous_artifacts_and_validates_archive_chain(self):
        first = ExecutionPlan('First', [step('a', 'write_text', {'path': 'a.txt', 'content': 'a'})])
        second = ExecutionPlan('Second', [step('b', 'write_text', {'path': 'b.txt', 'content': 'b'})])
        self.assertTrue(self.run_plan(first, 'same').success)
        self.assertTrue(self.run_plan(second, 'same').success)
        (self.workspace / 'a.txt').write_text('tampered')
        self.assertEqual(ledger_matches_workspace(self.workspace), 'asset_hash_mismatch')
        (self.workspace / 'a.txt').write_text('a')
        current = self.workspace / '.onecode/runs/same/execution-operations.json'
        previous = json.loads(current.read_text())['previous_revision']
        current.with_name('execution-operations-' + previous + '.json').unlink()
        resumed = self.run_plan(second, 'after', 'same')
        self.assertFalse(resumed.success)
        self.assertEqual(resumed.reason, 'source_evidence_corrupt')

    def test_unknown_started_command_is_not_replayed(self):
        from onecode.kernel.execution_resume import ExecutionJournal

        plan = self.append_plan()
        journal = ExecutionJournal(self.workspace, 'first', plan, None)
        journal.start(plan.steps[0], 0, plan.steps[0].tool_calls[0])
        result = self.run_plan(plan, 'second', 'first')
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'resume_effect_unresolved')
        self.assertFalse((self.workspace / 'orders.txt').exists())

    def test_truncated_or_corrupt_operation_journal_stops_before_effect(self):
        self.run_plan(self.append_plan(), 'first')
        path = self.workspace / '.onecode/runs/first/execution-operations.json'
        data = json.loads(path.read_text())
        data['operations']['append:0']['state'] = 'started'
        path.write_text(json.dumps(data))
        result = self.run_plan(self.append_plan(), 'second', 'first')
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'source_evidence_corrupt')
        self.assertEqual((self.workspace / 'orders.txt').read_text().splitlines(), ['order-17'])

    def test_recomputed_plain_checksum_does_not_authenticate_forged_receipt(self):
        from onecode.kernel.execution_resume import ExecutionJournal, _digest

        plan = self.append_plan()
        journal = ExecutionJournal(self.workspace, 'first', plan, None)
        journal.start(plan.steps[0], 0, plan.steps[0].tool_calls[0])
        data = json.loads(journal.path.read_text())
        data['operations']['append:0']['state'] = 'completed'
        data['hash'] = _digest({k: v for k, v in data.items() if k != 'hash'})
        journal.path.write_text(json.dumps(data))
        result = self.run_plan(plan, 'second', 'first')
        self.assertEqual(result.reason, 'source_evidence_corrupt')
        self.assertFalse((self.workspace / 'orders.txt').exists())

    def test_symlinked_run_directory_does_not_write_outside_workspace(self):
        outside = self.root / 'outside'
        outside.mkdir()
        runs = self.workspace / '.onecode/runs'
        runs.mkdir(parents=True)
        (runs / 'first').symlink_to(outside, target_is_directory=True)
        result = self.run_plan(self.append_plan(), 'first')
        self.assertFalse(result.success)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.workspace / 'orders.txt').exists())

    def test_source_active_or_same_run_cannot_rewrite_active_run_evidence(self):
        from onecode.kernel.execution_resume import ExecutionJournal, execution_lease

        plan = self.append_plan()
        journal = ExecutionJournal(self.workspace, 'first', plan, None)
        original = journal.path.read_bytes()
        with execution_lease(self.workspace, 'first'):
            second = self.run_plan(plan, 'second', 'first')
            same = self.run_plan(plan, 'first')
        self.assertFalse(second.success)
        self.assertFalse(same.success)
        self.assertEqual(journal.path.read_bytes(), original)
        self.assertFalse((journal.path.parent / 'ledger.json').exists())

    def test_approval_time_artifact_change_cannot_be_reported_as_reused_success(self):
        plan = ExecutionPlan('Write', [step('write', 'write_text', {'path': 'a.txt', 'content': 'good'})])
        self.assertTrue(self.run_plan(plan, 'first').success)

        def approve(_):
            (self.workspace / 'a.txt').write_text('external change')
            return True

        result = execute_plan(plan, self.workspace, run_id='second', resume_from_run_id='first',
                              approval_callback=approve)
        self.assertFalse(result.success)
        self.assertEqual((self.workspace / 'a.txt').read_text(), 'external change')

    def test_missing_manifest_of_finalized_source_is_corruption(self):
        self.run_plan(self.append_plan(), 'first')
        (self.workspace / '.onecode/runs/first/manifest.json').unlink()
        (self.workspace / 'label.txt').write_text('ready')
        result = self.run_plan(self.append_plan(), 'second', 'first')
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'source_evidence_corrupt')

    def test_on_turn_mutation_after_reuse_cannot_leave_completed_outcome(self):
        plan = ExecutionPlan('Write', [step('write', 'write_text', {'path': 'a.txt', 'content': 'good'})])
        self.assertTrue(self.run_plan(plan, 'first').success)
        result = execute_plan(plan, self.workspace, run_id='second', resume_from_run_id='first',
                              approval_callback=lambda _: True,
                              on_turn=lambda _: (self.workspace / 'a.txt').write_text('changed'))
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'resume_artifact_mismatch')

    def test_partial_multi_call_step_does_not_repeat_completed_call(self):
        append = self.append_plan().steps[0].tool_calls[0]
        plan = ExecutionPlan('Multi-call', [ExecutionStep('one', 'one', [
            append, ToolCallSpec('read_text', {'path': 'label.txt'})])])
        self.assertFalse(self.run_plan(plan, 'first').success)
        (self.workspace / 'label.txt').write_text('ready')
        self.assertTrue(self.run_plan(plan, 'second', 'first').success)
        self.assertEqual((self.workspace / 'orders.txt').read_text().splitlines(), ['order-17'])

    def test_failed_resumed_run_preserves_unvisited_completed_effect_receipts(self):
        plan = ExecutionPlan('Read then append', [
            step('label', 'read_text', {'path': 'label.txt'}),
            step('append', 'run_command', self.append_plan().steps[0].tool_calls[0].params, ['label']),
        ])
        (self.workspace / 'label.txt').write_text('ready')
        self.assertTrue(self.run_plan(plan, 'first').success)
        (self.workspace / 'label.txt').unlink()
        self.assertFalse(self.run_plan(plan, 'second', 'first').success)
        (self.workspace / 'label.txt').write_text('ready')
        self.assertTrue(self.run_plan(plan, 'third', 'second').success)
        self.assertEqual((self.workspace / 'orders.txt').read_text().splitlines(), ['order-17'])

    def test_completed_append_is_not_replayed(self):
        plan = self.append_plan()
        self.assertFalse(self.run_plan(plan, 'first').success)
        (self.workspace / 'label.txt').write_text('ready')
        self.assertTrue(self.run_plan(plan, 'second', 'first').success)
        self.assertEqual((self.workspace / 'orders.txt').read_text().splitlines(), ['order-17'])

    def test_missing_source_stops_command_before_effect(self):
        result = self.run_plan(self.append_plan(), 'second', 'absent')
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'source_evidence_corrupt')
        self.assertFalse((self.workspace / 'orders.txt').exists())

    def test_changed_plan_input_does_not_reuse_old_receipt(self):
        plan = self.shipment()
        self.run_plan(plan, 'first')
        changed = self.shipment()
        changed.steps[0].tool_calls[0].params['content'] = 'different draft'
        (self.workspace / 'label.txt').write_text('ready')
        result = self.run_plan(changed, 'second', 'first')
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'resume_plan_mismatch')
        self.assertEqual((self.workspace / 'status.txt').read_text(), 'draft')

    def test_mutated_latest_artifact_refuses_resume_before_other_effects(self):
        plan = self.shipment()
        self.run_plan(plan, 'first')
        (self.workspace / 'status.txt').write_text('external change')
        (self.workspace / 'label.txt').write_text('ready')
        result = self.run_plan(plan, 'second', 'first')
        self.assertFalse(result.success)
        self.assertEqual(result.reason, 'resume_artifact_mismatch')
        self.assertEqual((self.workspace / 'status.txt').read_text(), 'external change')

    def test_failed_command_with_effect_is_not_replayed(self):
        plan = ExecutionPlan('Partial effect', [step('append', 'run_command', {
            'argv': [sys.executable, '-c', "open('orders.txt','a').write('one\\n'); raise SystemExit(1)"]})])
        self.assertFalse(self.run_plan(plan, 'first').success)
        second = self.run_plan(plan, 'second', 'first')
        self.assertFalse(second.success)
        self.assertEqual(second.reason, 'resume_effect_unresolved')
        self.assertEqual((self.workspace / 'orders.txt').read_text().splitlines(), ['one'])

    def test_receipt_binds_step_call_and_input_without_storing_command_text(self):
        self.run_plan(self.append_plan(), 'first')
        journal = self.workspace / '.onecode/runs/first/execution-operations.json'
        self.assertTrue(journal.exists())
        data = json.loads(journal.read_text())
        first = data['operations']['append:0']
        self.assertEqual(first['step_id'], 'append')
        self.assertEqual(first['call_index'], 0)
        self.assertEqual(len(first['input_sha256']), 64)
        self.assertEqual(first['state'], 'completed')
        self.assertNotIn('order-17', journal.read_text())

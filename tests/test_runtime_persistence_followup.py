"""Lifecycle evidence and rollback retain actual runtime facts."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_repair import apply_sanitized_host_grade
from onecode.kernel.workspace_snapshot import WorkspaceSnapshot


class PersistenceFollowupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {'ONECODE_HOME':str(self.root / 'settings')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_command_rollback_restores_original_mode_and_new_directories(self):
        workspace = self.root / 'workspace'; workspace.mkdir()
        source = workspace / 'script.sh'; source.write_text('old\n'); source.chmod(0o755)
        snap = WorkspaceSnapshot(workspace)
        before, data, oversized = snap.capture_workspace_baseline()
        source.write_text('new\n'); source.chmod(0o600)
        (workspace / 'new/nested').mkdir(parents=True)
        (workspace / 'new/nested/out.txt').write_text('generated')
        after, _, _ = snap.capture_workspace_baseline(capture_bytes=False)
        snap.record_command_changes(before, data, oversized, after)
        result = snap.rollback()
        self.assertTrue(result['rolled_back'], result)
        self.assertEqual(source.read_text(), 'old\n')
        self.assertEqual(source.stat().st_mode & 0o777, 0o755)
        self.assertFalse((workspace / 'new').exists())

    def test_failed_capture_cannot_claim_successful_rollback(self):
        workspace = self.root / 'workspace'; workspace.mkdir()
        source = workspace / 'app.txt'; source.write_text('before')
        snap = WorkspaceSnapshot(workspace)
        with patch('onecode.kernel.workspace_snapshot.PathGuard.open_contained', side_effect=OSError('lost capture')):
            snap.record_before_write('app.txt')
        source.write_text('after')
        result = snap.rollback()
        self.assertFalse(result['rolled_back'])
        self.assertTrue(result['errors'])

    def test_host_grade_preserves_required_targets_and_cannot_override_failure(self):
        required = {'id':'required', 'required':True, 'status':'failed', 'reason':'verifier_failed'}
        value = {'status':'halted','reason':'verifier_failed','verifier_results':[required]}
        for score in (0.5, 1.0):
            with self.subTest(score=score):
                result = apply_sanitized_host_grade(value, score, {})
                self.assertIn(required, result['verifier_results'])
                self.assertEqual(result['status'], 'halted')

    def test_empty_classic_plan_is_inspectable_without_exception(self):
        from onecode.kernel.runner import run_task
        from onecode.kernel.run_inspection import inspect_run
        workspace = self.root / 'workspace'; workspace.mkdir()
        result = run_task('No operations', workspace, run_id='empty', plan_actions=[])
        self.assertNotEqual(result.get('reason'), 'run_exception')
        self.assertEqual(result['requested_count'], 0)
        code, inspected = inspect_run(workspace, 'empty')
        self.assertEqual(code, 0, inspected)

    def test_recovery_adoption_binds_head_and_inputs_without_certifying_tests(self):
        from onecode.kernel.context import create_context
        from onecode.kernel.checkpoint import write_global_wal
        from onecode.kernel.run_inspection import ledger_matches_workspace
        from onecode.kernel.workspace_recovery import recovery_preview, adopt_workspace_baseline
        workspace = self.root / 'workspace'; workspace.mkdir()
        source = workspace / 'app.py'; source.write_text('VALUE = 1\n')
        ctx = create_context(workspace, run_id='broken')
        write_global_wal(ctx, {'run_id':'broken','status':'halted','partial':True,'reason':'read_error',
            'intent_type':'noop','evidence_mode':'wal','requested_count':0,'completed_count':0,
            'skipped_count':0,'failed_count':0,'verifier_integrity_error':'read_error'})
        self.assertEqual(ledger_matches_workspace(workspace), 'read_error')
        preview = recovery_preview(workspace)
        with self.assertRaisesRegex(ValueError, 'changed'):
            adopt_workspace_baseline(workspace, expected_wal_head='stale',
                expected_input_sha256=preview['input_sha256'], reason='Operator reviewed current state')
        adopted = adopt_workspace_baseline(workspace, expected_wal_head=preview['wal_head'],
            expected_input_sha256=preview['input_sha256'], reason='Operator reviewed current state')
        self.assertFalse(adopted['verifier_passed'])
        self.assertEqual(adopted['delivery_status'], 'unverified')
        self.assertIsNone(ledger_matches_workspace(workspace))
        source.write_text('VALUE = 2\n')
        self.assertEqual(ledger_matches_workspace(workspace), 'asset_hash_mismatch')

    def test_usage_is_written_to_wal_after_provider_returns(self):
        from onecode.kernel.model_loop import run_model_task
        from onecode.kernel.model_provider import note_model_usage
        from onecode.kernel.run_inspection import read_global_wal_run_entry
        workspace = self.root / 'workspace'; workspace.mkdir()
        class Provider:
            def complete(self, prompt, **kwargs):
                note_model_usage({'usage':{'prompt_tokens':7,'completion_tokens':3,'total_tokens':10}})
                return json.dumps({'action_type':'finish','explanation':'Inspection complete'})
        result = run_model_task('Inspect',workspace,provider=Provider(),agent_mode='terminal',
            execution_scope='read_only',max_turns=1,run_id='usage')
        entry, _, error = read_global_wal_run_entry(workspace,'usage')
        self.assertIsNone(error)
        self.assertEqual(entry['mu'], result['model_usage'])
        self.assertEqual(entry['mu']['total_tokens'],10)

    def test_governance_off_skips_wrapper_budget_estimation(self):
        from onecode.kernel.model_loop import run_model_task
        workspace=self.root/'workspace';workspace.mkdir()
        class Reader:
            def complete(self,prompt,**kwargs): return json.dumps({'action_type':'finish','explanation':'Inspected'})
        with patch.dict(os.environ,{'ONECODE_GOVERNANCE_MODE':'off'}), \
                patch('onecode.kernel.terminal_loop.resolve_adaptive_turn_budget',side_effect=AssertionError('adaptive budget called')):
            result=run_model_task('Inspect',workspace,provider=Reader(),agent_mode='terminal',execution_scope='read_only',
                                  max_turns=12,run_id='budget-off')
        self.assertEqual(result['status'],'completed')

    def test_authenticated_verifier_receipt_reuses_exact_revision_only(self):
        from onecode.kernel.verifier import VerifierSpec
        from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
        from onecode.kernel.verifier_receipts import issue_verifier_receipt, verifier_receipt_is_current
        workspace = self.root / 'workspace'; workspace.mkdir()
        source = workspace / 'app.py'; source.write_text('VALUE = 1\n')
        specs = (VerifierSpec('required',['python3','-m','unittest'],'.',1000),)
        rows = [{'id':'required','status':'passed','required':True}]
        revision = snapshot_verifier_inputs(workspace)
        receipt = issue_verifier_receipt(workspace,specs,None,rows,revision)
        result = {'verifier_results':rows,'verifier_receipt':receipt}
        self.assertTrue(verifier_receipt_is_current(result,workspace,specs,None))
        source.write_text('VALUE = 2\n')
        self.assertFalse(verifier_receipt_is_current(result,workspace,specs,None))
        self.assertIsNone(issue_verifier_receipt(workspace,specs,None,rows,revision))

    def test_terminal_resume_starts_fresh_episode_without_replaying_commands(self):
        from onecode.kernel.model_loop import run_model_task
        from onecode.kernel.run_inspection import inspect_run
        workspace = self.root / 'workspace'; workspace.mkdir()
        (workspace / 'app.py').write_text('VALUE = 1\n')
        class Reader:
            def __init__(self): self.prompts=[]
            def complete(self,prompt,**kwargs):
                self.prompts.append(prompt)
                return json.dumps({'action_type':'finish','explanation':'Inspected'})
        first=Reader()
        a=run_model_task('Inspect',workspace,provider=first,agent_mode='terminal',execution_scope='read_only',max_turns=1,run_id='first')
        self.assertEqual(a['status'],'completed')
        second=Reader()
        b=run_model_task('Continue inspect',workspace,provider=second,agent_mode='terminal',execution_scope='read_only',
                         max_turns=1,run_id='second',resume_from_run_id='first')
        self.assertEqual(b['status'],'completed')
        self.assertIn('fresh_episode',second.prompts[0])
        self.assertIn('not replayed',second.prompts[0])
        self.assertEqual(b['resumed_from'],'first')
        code,inspected=inspect_run(workspace,'second')
        self.assertEqual(code,0)
        self.assertEqual(inspected['resumed_from'],'first')
        self.assertEqual(inspected['resume_mode'],'fresh_episode')

    def test_recovery_cli_failed_rollback_next_run_and_tampered_evidence(self):
        from onecode.cli import main
        from onecode.kernel.context import create_context
        from onecode.kernel.checkpoint import write_global_wal
        from onecode.kernel.model_loop import run_model_task
        from onecode.kernel.run_inspection import ledger_matches_workspace
        workspace=self.root/'workspace';workspace.mkdir()
        (workspace/'app.py').write_text('VALUE = 1\n')
        write_global_wal(create_context(workspace,run_id='failed'),
            {'run_id':'failed','status':'halted','reason':'verifier_failed','partial':True,'evidence_mode':'wal',
             'rollback':{'rolled_back':False,'errors':['I/O failure']}})
        with patch('builtins.print') as output:
            self.assertEqual(main(['recover-workspace','--workspace',str(workspace)]),0)
        preview=json.loads(output.call_args.args[0])
        with patch('builtins.print') as output:
            self.assertEqual(main(['recover-workspace','--workspace',str(workspace),'--accept-current-baseline',
                '--expected-wal-head',preview['wal_head'],'--expected-input-sha256',preview['input_sha256'],
                '--reason','Reviewed files after failed rollback']),0)
        adoption=json.loads(output.call_args.args[0])
        self.assertEqual(adoption['delivery_status'],'unverified')
        class Reader:
            def complete(self,prompt,**kwargs): return json.dumps({'action_type':'finish','explanation':'Inspected'})
        result=run_model_task('Inspect',workspace,provider=Reader(),agent_mode='terminal',execution_scope='read_only',
                              max_turns=1,run_id='after-recovery')
        self.assertEqual(result['status'],'completed',result)
        evidence=workspace/adoption['workspace_recovery']['evidence_path']
        evidence.write_text('{}')
        self.assertEqual(ledger_matches_workspace(workspace),'asset_hash_mismatch')

    def test_scored_repair_cannot_trade_required_compile_pass_for_unittest_progress(self):
        from onecode.kernel.model_repair import _apply_scored_repair, _snapshot_workspace_files
        workspace=self.root/'workspace';workspace.mkdir()
        source=workspace/'app.py';source.write_text('VALUE = 1\n')
        best={'verifier_results':[{'id':'compile','required':True,'status':'passed'}]}
        snapshot=_snapshot_workspace_files(workspace)
        source.write_text('VALUE = 2\n')
        tested={'verifier_results':[{'id':'compile','required':True,'status':'failed'}]}
        with patch('onecode.kernel.repair_comparison.compare_checked_results',return_value={'progress':True,'regressed':False,'comparable':True}), \
                patch('onecode.kernel.model_repair._verifier_progress_score',side_effect=[0.8,0.5]):
            result=_apply_scored_repair(workspace,tested,best,snapshot,0.5,0,3)
        self.assertEqual(source.read_text(),'VALUE = 1\n')
        self.assertTrue(result[0]['verification_comparison']['regressed'])

    def test_final_delivery_vetoes_required_regression_even_with_higher_host_score(self):
        from onecode.kernel.model_repair import _deliver_best_repair, _snapshot_workspace_files
        workspace=self.root/'workspace';workspace.mkdir()
        source=workspace/'app.py';source.write_text('VALUE = 1\n')
        best={'status':'halted','reason':'verifier_failed','host_reward':0.5,
              'verifier_results':[{'id':'compile','required':True,'status':'passed'}]}
        snapshot=_snapshot_workspace_files(workspace)
        source.write_text('VALUE = 2\n')
        current={'status':'halted','reason':'verifier_failed','host_reward':1.0,
                 'verifier_results':[{'id':'compile','required':True,'status':'failed'}]}
        with patch('onecode.kernel.repair_comparison.compare_checked_results',return_value={'progress':True,'regressed':False,'comparable':True}):
            result=_deliver_best_repair(workspace,current,best,snapshot)
        self.assertEqual(source.read_text(),'VALUE = 1\n')
        self.assertEqual(result['host_reward'],0.5)

    def test_snapshot_failure_blocks_restored_candidate(self):
        from onecode.kernel.model_repair import _deliver_best_repair
        workspace=self.root/'workspace';workspace.mkdir()
        with patch('onecode.kernel.model_repair._restore_workspace_snapshot',return_value=['permission denied']):
            result=_deliver_best_repair(workspace,{'host_reward':0.5},{'status':'completed','host_reward':1.0},{'app.py':'old'})
        self.assertEqual(result['status'],'halted')
        self.assertEqual(result['verifier_integrity_error'],'read_error')
        self.assertFalse(result['rollback']['rolled_back'])

    def test_mode_only_change_and_directory_symlink_are_tracked(self):
        workspace=self.root/'workspace';workspace.mkdir()
        source=workspace/'app.sh';source.write_text('echo ok\n');source.chmod(0o755)
        directory=workspace/'target';directory.mkdir()
        link=workspace/'link';link.symlink_to('target',target_is_directory=True)
        snap=WorkspaceSnapshot(workspace)
        before,data,oversized=snap.capture_workspace_baseline()
        source.chmod(0o600);link.unlink();link.symlink_to('.',target_is_directory=True)
        after,_,_=snap.capture_workspace_baseline(capture_bytes=False)
        snap.record_command_changes(before,data,oversized,after)
        result=snap.rollback()
        self.assertTrue(result['rolled_back'],result)
        self.assertEqual(source.stat().st_mode & 0o777,0o755)
        self.assertEqual(os.readlink(link),'target')

    def test_classic_snapshot_caps_file_bytes_without_deleting_uncaptured_inputs(self):
        from onecode.kernel.model_repair import _snapshot_workspace_files, _restore_workspace_snapshot
        workspace=self.root/'workspace';workspace.mkdir()
        source=workspace/'large.bin';source.write_bytes(b'x'*32)
        with patch('onecode.kernel.model_repair._SNAPSHOT_MAX_FILE_BYTES',16):
            snapshot=_snapshot_workspace_files(workspace)
        self.assertIsNone(snapshot['large.bin']['content_base64'])
        source.write_bytes(b'current')
        errors=_restore_workspace_snapshot(workspace,snapshot)
        self.assertTrue(errors)
        self.assertEqual(source.read_bytes(),b'current')

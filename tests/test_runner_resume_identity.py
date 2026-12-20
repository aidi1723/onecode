"""Plain task resume reuses only matching inputs and currently matching bytes."""
import hashlib
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.action_intent import ActionIntent
from onecode.kernel.context import create_context
from onecode.kernel.logos_gate import LogosGate
from onecode.kernel.resumption import ReadyAsset, ResumeState, checkpoint_to_ready_asset
from onecode.kernel.runner import run_intent, run_task


class RunnerResumeIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        env = patch.dict(os.environ, {'ONECODE_HOME': str(self.workspace / 'settings'), 'PYTHONDONTWRITEBYTECODE': '1'})
        env.start()
        self.addCleanup(env.stop)

    def write_source(self):
        return run_task('write', workspace=self.workspace, run_id='source', write_path='app.py', write_content='VALUE = 1\n')

    def patch_source(self):
        (self.workspace / 'app.py').write_text('VALUE = 1\n')
        return run_task('patch', workspace=self.workspace, run_id='source', intent_type='patch_text',
                        patch_path='app.py', search_block='VALUE = 1', replace_block='VALUE = 2')

    def test_identical_write_skips_but_changed_content_executes(self):
        self.write_source()
        same = run_task('same', workspace=self.workspace, run_id='same', resume_from_run_id='source',
                        write_path='app.py', write_content='VALUE = 1\n')
        self.assertEqual(same['status'], 'skipped')
        changed = run_task('changed', workspace=self.workspace, run_id='changed', resume_from_run_id='source',
                           write_path='app.py', write_content='VALUE = 3\n')
        self.assertEqual(changed['status'], 'completed')
        self.assertEqual((self.workspace / 'app.py').read_text(), 'VALUE = 3\n')

    def test_same_patch_skips_changed_patch_executes_and_skipped_run_resumes_again(self):
        self.patch_source()
        same = run_task('same', workspace=self.workspace, run_id='same', resume_from_run_id='source',
                        intent_type='patch_text', patch_path='app.py', search_block='VALUE = 1', replace_block='VALUE = 2')
        self.assertEqual(same['status'], 'skipped')
        again = run_task('again', workspace=self.workspace, run_id='again', resume_from_run_id='same',
                         intent_type='patch_text', patch_path='app.py', search_block='VALUE = 1', replace_block='VALUE = 2')
        self.assertEqual(again['status'], 'skipped')
        changed = run_task('changed', workspace=self.workspace, run_id='changed', resume_from_run_id='source',
                           intent_type='patch_text', patch_path='app.py', search_block='VALUE = 2', replace_block='VALUE = 3')
        self.assertEqual(changed['status'], 'completed')
        self.assertEqual((self.workspace / 'app.py').read_text(), 'VALUE = 3\n')

    def test_different_write_in_same_sequence_is_not_reused(self):
        self.write_source()
        resumed = run_task('sequence', workspace=self.workspace, run_id='sequence', resume_from_run_id='source',
                           write_texts=['app.py=VALUE = 1\n', 'app.py=VALUE = 4\n'])
        self.assertEqual([a['status'] for a in resumed['assets']], ['skipped', 'completed'])
        self.assertEqual((self.workspace / 'app.py').read_text(), 'VALUE = 4\n')

    def test_loaded_ready_hash_is_rechecked_immediately_before_skip(self):
        self.write_source()
        context = create_context(workspace_root=self.workspace, run_id='late', resume_from_run_id='source')
        (self.workspace / 'app.py').write_text('VALUE = 9\n')
        with LogosGate() as gate:
            result, _ = run_intent('retry', context, gate, ActionIntent.write_text('app.py', 'VALUE = 1\n'), 0)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual((self.workspace / 'app.py').read_text(), 'VALUE = 1\n')

    def test_legacy_patch_without_input_evidence_is_not_reused(self):
        target = self.workspace / 'app.py'
        target.write_text('VALUE = 2\n')
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        context = create_context(workspace_root=self.workspace, run_id='legacy')
        context = replace(context, resume_state=ResumeState('legacy-source', {
            'app.py': ReadyAsset('app.py', digest, 'legacy-source', 1, 'patch_text'),
        }, []))
        with LogosGate() as gate:
            result, _ = run_intent('new patch', context, gate, ActionIntent.patch_text('app.py', 'VALUE = 2', 'VALUE = 3'), 0)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(target.read_text(), 'VALUE = 3\n')

    def test_legacy_patch_replacement_substring_does_not_prove_current_artifact(self):
        target = self.workspace / 'app.py'
        target.write_text('VALUE = 2\nUNRELATED = True\n')
        checkpoint = {'status': 'completed', 'intent_type': 'patch_text', 'decision': 'allowed', 'turn_index': 1,
                      'payload': {'path': 'app.py', 'sha256': hashlib.sha256(b'VALUE = 2\n').hexdigest(),
                                  'search_block': 'VALUE = 1', 'replace_block': 'VALUE = 2'}}
        ready, _ = checkpoint_to_ready_asset(self.workspace, 'legacy', checkpoint)
        self.assertIsNone(ready)

    def test_wal_patch_identity_survives_resumed_again_chain(self):
        (self.workspace / 'app.py').write_text('VALUE = 1\n')
        common = dict(workspace=self.workspace, intent_type='patch_text', patch_path='app.py',
                      search_block='VALUE = 1', replace_block='VALUE = 2', completed_evidence_mode='wal')
        source = run_task('source', run_id='source', **common)
        self.assertEqual(source['status'], 'completed')
        first = run_task('first', run_id='first', resume_from_run_id='source', **common)
        self.assertEqual(first['status'], 'skipped')
        second = run_task('second', run_id='second', resume_from_run_id='first', **common)
        self.assertEqual(second['status'], 'skipped')

    def test_same_path_write_and_patch_are_distinct_operations(self):
        self.write_source()
        result = run_task('new patch', workspace=self.workspace, run_id='patch', resume_from_run_id='source',
                          intent_type='patch_text', patch_path='app.py', search_block='VALUE = 1', replace_block='VALUE = 5')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual((self.workspace / 'app.py').read_text(), 'VALUE = 5\n')

    def test_patch_with_same_replacement_but_different_search_is_not_reused(self):
        self.patch_source()
        result = run_task('different search', workspace=self.workspace, run_id='different', resume_from_run_id='source',
                          intent_type='patch_text', patch_path='app.py', search_block='VALUE = 2', replace_block='VALUE = 2')
        self.assertEqual(result['status'], 'completed')
        self.assertNotEqual(result.get('reason'), 'resumed_asset_ready')

    def test_loaded_patch_ready_hash_cannot_skip_a_modified_file(self):
        self.patch_source()
        context = create_context(workspace_root=self.workspace, run_id='late', resume_from_run_id='source')
        target = self.workspace / 'app.py'
        target.write_text('VALUE = 9\n')
        with LogosGate() as gate:
            result, _ = run_intent('retry', context, gate, ActionIntent.patch_text('app.py', 'VALUE = 1', 'VALUE = 2'), 0)
        self.assertEqual(result['status'], 'halted')
        self.assertEqual(result['reason'], 'patch_search_not_found')
        self.assertEqual(target.read_text(), 'VALUE = 9\n')


if __name__ == '__main__':
    unittest.main()

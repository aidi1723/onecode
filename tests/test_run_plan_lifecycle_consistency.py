"""Run-plan repairs publish final asset evidence without rewriting history."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.cli import main
from onecode.kernel.model_provider import ModelPlan, ModelPlanPatch
from onecode.kernel.run_inspection import inspect_run
from onecode.kernel.runner import run_task
from onecode.kernel.wal import read_validated_global_wal_entries
from tests.sandbox_test_harness import install_sandbox_docker_stub


class RunPlanLifecycleConsistencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        env = patch.dict(os.environ, {
            'ONECODE_HOME': str(self.workspace / 'settings'),
            'PYTHONDONTWRITEBYTECODE': '1',
            'ONECODE_ADAPTIVE_TURN_BUDGET': '0',
        })
        env.start()
        self.addCleanup(env.stop)
        install_sandbox_docker_stub(self)

    def run_repaired_plan(self, patches, *, source_first=True, initial_alias=False):
        plan = self.workspace / 'plan.json'
        assets = [
            {'path': 'app.py', 'content': 'VALUE = 1\n'},
            {'path': 'retained.txt', 'content': 'keep this asset\n'},
            {'path': 'tests/test_app.py', 'content':
             'import unittest\nfrom app import VALUE\nclass Tests(unittest.TestCase):\n'
             '    def test_value(self): self.assertEqual(VALUE, 2)\n'},
        ]
        if not source_first:
            assets.append(assets.pop(0))
        if initial_alias:
            assets.append({'path': './app.py', 'content': 'VALUE = 1\n'})
        plan.write_text(json.dumps({'task': 'correct value', 'assets': assets}))
        policy = self.workspace / 'policy.json'
        policy.write_text(json.dumps({'verifiers': [{
            'id': 'target', 'command': [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'],
            'cwd': '.', 'timeout_ms': 5000,
        }]}))

        class Provider:
            def create_plan(self, *args, **kwargs):
                return ModelPlan(task='repair value', patches=patches)

        with patch('onecode.cli.build_provider', return_value=Provider()), patch('builtins.print') as printed:
            code = main([
                'run-plan', '--workspace', str(self.workspace), '--plan', str(plan), '--run-id', 'repaired',
                '--verifier-policy', str(policy), '--verifier', 'target',
                '--repair-api-key', 'fixture-key', '--max-repair-attempts', '1',
            ])
        return code, json.loads(printed.call_args.args[0])

    @staticmethod
    def good_patch():
        return ModelPlanPatch(path='app.py', search_block='VALUE = 1', replace_block='VALUE = 2')

    def test_repaired_assets_and_wal_match_bytes_and_next_task_passes_integrity(self):
        code, result = self.run_repaired_plan([self.good_patch()])
        self.assertEqual(code, 0)
        self.assertEqual(result['delivery_status'], 'deliverable')
        self.assertTrue(result['repaired'])
        self.assertEqual(result['repair_results'][0]['status'], 'completed')
        expected = {path: hashlib.sha256((self.workspace / path).read_bytes()).hexdigest()
                    for path in ('app.py', 'retained.txt', 'tests/test_app.py')}
        final_assets = {asset['payload']['path']: asset['payload']['sha256'] for asset in result['assets']}
        self.assertEqual(final_assets, expected)
        entries = read_validated_global_wal_entries(self.workspace)
        latest = next(entry for entry in reversed(entries) if entry.get('rid') == 'repaired')
        self.assertEqual({asset['p']: asset['s'] for asset in latest['as']}, expected)
        self.assertEqual(inspect_run(self.workspace, 'repaired')[1]['delivery_status'], 'deliverable')
        history = [asset for entry in entries for asset in entry.get('as', []) if asset['p'] == 'app.py']
        self.assertEqual(history[-1]['s'], expected['app.py'])
        initial = {asset['payload']['path']: asset['payload']['sha256'] for asset in result['initial_assets']}
        self.assertEqual(initial['app.py'], hashlib.sha256(b'VALUE = 1\n').hexdigest())
        manifest_path = Path(result['manifest_path'])
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(len(manifest['checkpoints']), 4)
        first_checkpoint = json.loads((manifest_path.parent / manifest['checkpoints'][0]['path']).read_text())
        self.assertEqual(first_checkpoint['payload']['sha256'], initial['app.py'])
        followup = run_task('followup', workspace=self.workspace, run_id='followup', write_texts=['next.txt=next\n'])
        self.assertEqual(followup['status'], 'completed', followup)
        self.assertNotEqual(followup.get('reason'), 'asset_hash_mismatch')

    def test_failed_repair_remains_blocked_even_when_required_verifier_passes(self):
        code, result = self.run_repaired_plan([
            self.good_patch(),
            ModelPlanPatch(path='retained.txt', search_block='missing text', replace_block='unapplied'),
        ])
        self.assertNotEqual(code, 0)
        self.assertEqual(result['repair_results'][0]['status'], 'halted')
        self.assertEqual(result['repair_verifier_results'][-1][0]['status'], 'passed')
        self.assertEqual(result['status'], 'halted')
        self.assertEqual(result['reason'], 'patch_search_not_found')
        self.assertEqual(result['delivery_status'], 'blocked')
        self.assertFalse(result['repaired'])
        self.assertEqual(inspect_run(self.workspace, 'repaired')[1]['delivery_status'], 'blocked')
        assets = {asset['payload']['path']: asset['payload']['sha256'] for asset in result['assets']}
        self.assertEqual(assets['app.py'], hashlib.sha256(b'VALUE = 2\n').hexdigest())
        self.assertEqual(assets['retained.txt'], hashlib.sha256(b'keep this asset\n').hexdigest())

    def test_final_primary_payload_does_not_keep_superseded_source_hash(self):
        code, result = self.run_repaired_plan([self.good_patch()], source_first=False)
        self.assertEqual(code, 0)
        self.assertEqual(result['payload']['path'], 'app.py')
        self.assertEqual(result['payload']['sha256'], hashlib.sha256(b'VALUE = 2\n').hexdigest())
        self.assertEqual(result['sha256'], result['payload']['sha256'])

    def test_repair_path_alias_replaces_the_original_effective_asset(self):
        alias_patch = ModelPlanPatch(path='./app.py', search_block='VALUE = 1', replace_block='VALUE = 2')
        code, result = self.run_repaired_plan([alias_patch])
        self.assertEqual(code, 0)
        assets = result['assets']
        self.assertEqual(len(assets), 3)
        self.assertEqual({asset['payload']['path'] for asset in assets}, {'app.py', 'retained.txt', 'tests/test_app.py'})
        source = next(asset for asset in assets if asset['payload']['path'] == 'app.py')
        self.assertEqual(source['payload']['sha256'], hashlib.sha256(b'VALUE = 2\n').hexdigest())

    def test_new_plan_with_initial_aliases_is_rejected_before_any_write(self):
        with patch('sys.stderr', new_callable=io.StringIO) as stderr, self.assertRaises(SystemExit) as stopped:
            self.run_repaired_plan([self.good_patch()], initial_alias=True)
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn('duplicate path ./app.py', stderr.getvalue())
        for path in ('app.py', 'retained.txt', 'tests/test_app.py', '.onecode/runs/repaired'):
            self.assertFalse((self.workspace / path).exists(), path)

    def test_initial_aliases_are_deduplicated_in_final_assets_but_kept_in_history(self):
        def replay_legacy_writes(task, *, plan_actions, **kwargs):
            writes = [f"{action['path']}={action['content']}" for action in plan_actions]
            return run_task(task, write_texts=[*writes, './app.py=VALUE = 1\n'], **kwargs)

        with patch('onecode.cli.run_task', side_effect=replay_legacy_writes):
            code, result = self.run_repaired_plan([self.good_patch()])
        self.assertEqual(code, 0)
        self.assertEqual(len(result['initial_assets']), 4)
        self.assertEqual(result['initial_assets'][-1]['payload']['path'], './app.py')
        self.assertEqual(len(result['assets']), 3)
        final_wal = read_validated_global_wal_entries(self.workspace)[-1]['as']
        app_assets = [asset for asset in final_wal if Path(asset['p']).name == 'app.py']
        self.assertEqual(len(app_assets), 1)
        self.assertEqual(app_assets[0]['s'], hashlib.sha256(b'VALUE = 2\n').hexdigest())
        following = run_task('followup', workspace=self.workspace, run_id='alias-followup', write_texts=['next.txt=next\n'])
        self.assertEqual(following['status'], 'completed', following)


if __name__ == '__main__':
    unittest.main()

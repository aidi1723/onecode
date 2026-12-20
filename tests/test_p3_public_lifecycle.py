"""The public task/WAL/inspect path retains writer views and honest acceptance."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_loop import run_model_task
from onecode.kernel.run_inspection import inspect_run
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession


class P3PublicLifecycleTests(unittest.TestCase):
    def test_declared_finish_runs_are_append_only_dependency_evidence(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierSpec
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot
        from tests.sandbox_test_harness import install_sandbox_docker_stub
        install_sandbox_docker_stub(self)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'app.py').write_text('VALUE = 1\n')
            (root / 'tests.py').write_text('import unittest, app\nclass T(unittest.TestCase):\n'
                                         ' def test_value(self): self.assertEqual(app.VALUE, 2)\n')
            command = [sys.executable, '-m', 'unittest', 'tests.T']
            with patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_CONTEXT_PIN_BYTES': '4096'}):
                session = TerminalSession(root, 'Fix value', require_modification=False,
                    verifier_specs=(VerifierSpec('target', command, '.', 10000),), sandbox_config=SandboxConfig(root))
            session.execute_action(TerminalAction('finish'))
            original = json.loads(json.dumps(session.steps[-1].evidence.get('declared_verification_runs', [])))
            self.assertEqual(len(original), 1, 'finish executions must retain structured identity in their own step')
            self.assertEqual(original[0]['status'], 'failed')
            dependencies = capture_prompt_snapshot(session, include_fault_hints=False).dependencies
            failed = [dep for dep in dependencies.dependencies if dep.authority == 'verified_failure']
            self.assertTrue(failed)
            session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 1', replace_block='VALUE = 2'))
            self.assertEqual(json.loads(json.dumps(session.steps[0].evidence['declared_verification_runs'])), original)
            self.assertTrue(all(not dep.released_by for dep in capture_prompt_snapshot(session, include_fault_hints=False).dependencies.dependencies))
            session.execute_action(TerminalAction('finish'))
            self.assertEqual(session.steps[-1].observation.status, 'ok')
            final = capture_prompt_snapshot(session, include_fault_hints=False).dependencies
            self.assertTrue(all(dep.released_by for dep in final.dependencies if dep.authority == 'verified_failure'))

    def test_read_patch_verify_finish_needs_no_fictitious_postpatch_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / 'workspace'
            root.mkdir()
            (root / 'app.py').write_text('VALUE = 1\n')
            (root / 'tests').mkdir()
            (root / 'tests/test_app.py').write_text(
                'import unittest, app\nclass T(unittest.TestCase):\n'
                '    def test_value(self): self.assertEqual(app.VALUE, 2)\n')
            command = (sys.executable, '-m', 'unittest', 'discover', '-s', 'tests')
            actions = iter([
                {'action_type': 'read_file', 'paths': ['app.py', 'tests/test_app.py']},
                {'action_type': 'patch', 'path': 'app.py', 'search_block': 'VALUE = 1', 'replace_block': 'VALUE = 2'},
                {'action_type': 'command', 'command': command},
                {'action_type': 'finish'},
            ])
            prompts = []
            class Provider:
                def complete(self, prompt, **kwargs):
                    prompts.append(prompt)
                    return json.dumps(next(actions))
            with patch.dict(os.environ, {'ONECODE_HOME': str(base / 'settings'), 'ONECODE_PHASED_SESSION': '0',
                    'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0',
                    'ONECODE_RUN_COMMAND_SANDBOX': 'host', 'ONECODE_CONTEXT_PIN_BYTES': '4096'}):
                result = run_model_task('Set VALUE to 2 and validate', root, provider=Provider(), api_key='offline-fixture',
                    model='offline', agent_mode='terminal', approval_mode='scoped_auto', max_turns=4,
                    run_id='p3-source-lifecycle')
                code, inspection = inspect_run(root, 'p3-source-lifecycle')
            self.assertEqual(result['status'], 'completed', result)
            self.assertEqual(code, 0, inspection)
            self.assertEqual(inspection['delivery_status'], 'deliverable', inspection)
            self.assertEqual((root / 'app.py').read_text(), 'VALUE = 2\n')
            self.assertIn('   1 | VALUE = 2', prompts[2])
            steps = result['terminal_steps']
            self.assertEqual([row['action']['action_type'] for row in steps], ['read_file', 'patch', 'command', 'finish'])
            self.assertFalse(steps[1]['observation'].get('read_events'))
            self.assertEqual(steps[1]['observation']['applied_sources'][0]['origin'], 'applied_patch')
            source_views = steps[2]['evidence']['prompt_delivery']['source_views']
            self.assertTrue(any(row['path'] == 'app.py' and row['origin'] == 'applied_patch' for row in source_views))

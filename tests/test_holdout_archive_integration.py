"""Offline trial integration: archival changes neither actions nor provider inputs."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.holdout.run_holdout import run_single_task_trial
from benchmarks.holdout.suites import HoldoutTask


class ArchiveTrialIntegrationTests(unittest.TestCase):
    def test_trial_keeps_prompt_and_temperature_and_final_workspace(self) -> None:
        task = HoldoutTask('sample', 'fix it', {'value.py': 'VALUE=0\n',
            'tests/test_value.py': 'import unittest\nfrom value import VALUE\nclass Test(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE,1)\n'})
        calls = []
        class Provider:
            def complete(self, prompt, **kwargs):
                calls.append((prompt, kwargs))
                return '{"action_type":"finish"}'
        def session(prompt, ws, provider, **kwargs):
            self.assertEqual(prompt, 'fix it')
            spec = kwargs.get('verifier_spec')
            self.assertIsNotNone(spec)
            self.assertEqual(tuple(spec.command), task.test_cmd)
            self.assertEqual(spec.cwd, '.')
            self.assertEqual(provider.complete('exact input'), '{"action_type":"finish"}')
            (ws / 'value.py').write_text('VALUE=1\n')
            return {'status':'completed', 'steps':[], 'turns_completed':1}
        with tempfile.TemporaryDirectory() as td, patch('benchmarks.holdout.run_holdout.build_provider', return_value=Provider()), patch('benchmarks.holdout.run_holdout.run_terminal_session', side_effect=session):
            archive = Path(td) / 'trial'
            result = run_single_task_trial(task, repeat_index=1, api_key='private-test-value', endpoint='https://example.test/v1', model='test', max_turns=4, sandbox='host', adaptive_budget=False, density='compact', archive_dir=archive)
            self.assertTrue(result['passed'])
            self.assertTrue((archive / 'result.json').is_file())
            self.assertEqual((archive / 'snapshots/final/files/value.py').read_text(), 'VALUE=1\n')
            events = [json.loads(line) for line in (archive/'events.jsonl').read_text().splitlines()]
            self.assertTrue(any(e['kind']=='provider_request' for e in events))
            self.assertFalse(any('private-test-value' in p.read_text(errors='replace') for p in archive.rglob('*') if p.is_file()))
        self.assertEqual(calls[0][0], 'exact input')
        self.assertEqual(calls[0][1]['temperature'], 0.2)

    def test_controlled_evidence_is_opt_in_and_binds_final_test_ids(self) -> None:
        task = HoldoutTask('sample', 'fix it', {'value.py': 'VALUE=0\n',
            'tests/test_value.py': 'import unittest\nfrom value import VALUE\nclass Test(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE,1)\n'})
        def session(prompt, ws, provider, **kwargs):
            self.assertFalse(kwargs['replay_baseline'])
            from onecode.kernel.terminal_loop import TerminalSession
            checked = TerminalSession(ws, prompt, verifier_spec=kwargs['verifier_spec'],
                                      baseline_verification=kwargs['baseline_verification'])
            self.assertEqual(checked.baseline_handoff['status'], 'validated_historical')
            self.assertFalse(checked._evidence_state.get('best_candidates'))
            (ws / 'value.py').write_text('VALUE=1\n')
            return {'status':'completed', 'steps':[], 'turns_completed':1}
        with tempfile.TemporaryDirectory() as td, patch('benchmarks.holdout.run_holdout.build_provider', return_value=object()), patch('benchmarks.holdout.run_holdout.run_terminal_session', side_effect=session):
            archive = Path(td) / 'trial'
            result = run_single_task_trial(task, repeat_index=1, api_key='private-test-value', endpoint='https://example.test', model='test', max_turns=4, sandbox='host', adaptive_budget=False, density='compact', archive_dir=archive, verification_evidence=True)
            self.assertTrue(result['passed'])
            evidence=json.loads((archive/'verification-final.json').read_text())
            self.assertTrue(evidence['collected_ids'])
            comparison=json.loads((archive/'verification-comparison.json').read_text())
            self.assertTrue(comparison['progress'])
            self.assertEqual(len((archive/'verification-ledger.jsonl').read_text().splitlines()),2)

    def test_replay_is_an_explicit_protocol_choice(self) -> None:
        from benchmarks.holdout.run_holdout import _parse_args, main

        self.assertFalse(_parse_args(['--suite', 'unseen_v2']).replay_baseline)
        self.assertTrue(_parse_args(['--suite', 'unseen_v2', '--replay-baseline']).replay_baseline)
        self.assertEqual(main(['--suite', 'unseen_v2', '--replay-baseline']), 2)
        task = HoldoutTask('sample', 'fix', {'source.py': 'x=1\n'})
        with self.assertRaisesRegex(ValueError, 'structured verification'):
            run_single_task_trial(task, repeat_index=1, api_key='offline', endpoint='https://example.test',
                                  model='offline', max_turns=4, sandbox='host', adaptive_budget=False,
                                  density='compact', replay_baseline=True)

    def test_completed_trace_survives_final_verifier_error(self) -> None:
        import subprocess
        task=HoldoutTask('sample','fix',{'source.py':'x=1\n'})
        with tempfile.TemporaryDirectory() as td, patch('benchmarks.holdout.run_holdout.build_provider', return_value=object()), patch('benchmarks.holdout.run_holdout.run_terminal_session', return_value={'status':'completed','steps':[], 'turns_completed':1}), patch('benchmarks.holdout.run_holdout._verify_unittest', side_effect=[subprocess.CompletedProcess([],1,'','failed'), OSError('verifier unavailable')]):
            archive=Path(td)/'trial'
            with self.assertRaises(OSError):
                run_single_task_trial(task,repeat_index=1,api_key='private-test-value',endpoint='https://example.test',model='test',max_turns=4,sandbox='host',adaptive_budget=False,density='compact',archive_dir=archive)
            self.assertEqual(json.loads((archive/'terminal-result.json').read_text())['status'],'completed')

    def test_archive_finalization_does_not_replace_original_interrupt(self) -> None:
        task=HoldoutTask('sample','fix',{'tests/test_a.py':'import unittest\nclass T(unittest.TestCase):\n def test_a(self): self.fail()\n'})
        with tempfile.TemporaryDirectory() as td, patch('benchmarks.holdout.run_holdout.build_provider', return_value=object()), patch('benchmarks.holdout.run_holdout.run_terminal_session', side_effect=KeyboardInterrupt()), patch('benchmarks.holdout.run_holdout.TrialArchive.capture_workspace', side_effect=OSError('archive unavailable')):
            with self.assertRaises(KeyboardInterrupt):
                run_single_task_trial(task,repeat_index=1,api_key='private-test-value',endpoint='https://example.test',model='test',max_turns=4,sandbox='host',adaptive_budget=False,density='compact',archive_dir=Path(td)/'trial')

    def test_interrupt_persists_failure_and_workspace(self) -> None:
        task=HoldoutTask('sample','fix',{'tests/test_a.py':'import unittest\nclass T(unittest.TestCase):\n def test_a(self): self.fail()\n'})
        with tempfile.TemporaryDirectory() as td, patch('benchmarks.holdout.run_holdout.build_provider', return_value=object()), patch('benchmarks.holdout.run_holdout.run_terminal_session', side_effect=KeyboardInterrupt()):
            archive=Path(td)/'trial'
            with self.assertRaises(KeyboardInterrupt):
                run_single_task_trial(task,repeat_index=1,api_key='private-test-value',endpoint='https://example.test',model='test',max_turns=4,sandbox='host',adaptive_budget=False,density='compact',archive_dir=archive)
            self.assertEqual(json.loads((archive/'failure.json').read_text())['type'],'KeyboardInterrupt')
            self.assertTrue((archive/'snapshots/final/manifest.json').is_file())

if __name__ == '__main__':
    unittest.main()

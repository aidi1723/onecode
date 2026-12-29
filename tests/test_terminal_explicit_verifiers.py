"""Declared acceptance targets execute inside finish and remain revision bound."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import subprocess
from unittest.mock import patch

from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, run_terminal_session
from onecode.kernel.verifier import VerifierResult, VerifierSpec
from tests.sandbox_test_harness import install_sandbox_docker_stub


class TerminalExplicitVerifierTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / 'app.py').write_text('VALUE = 1\n')
        self.env = patch.dict(os.environ, {'ONECODE_HOME': str(self.root / 'settings'),
            'ONECODE_ADAPTIVE_TURN_BUDGET': '0', 'ONECODE_RUN_COMMAND_SANDBOX': 'host'})
        self.env.start()
        self.addCleanup(self.env.stop)
        install_sandbox_docker_stub(self)
        original_run = subprocess.run

        def run_at_declared_cwd(config, command, **kwargs):
            relative = config.workdir.removeprefix('/workspace').lstrip('/')
            cwd = self.root / relative
            command = list(command)
            if command[0] in {'python', 'python3'}:
                command[0] = sys.executable
            return original_run(command, cwd=cwd, capture_output=True, text=True, timeout=config.timeout_seconds)

        runner = patch('onecode.kernel.verifier.run_in_sandbox', side_effect=run_at_declared_cwd)
        runner.start()
        self.addCleanup(runner.stop)
        self.specs = []
        for name, expected in (('first', 2), ('second', 3)):
            folder = self.root / name
            folder.mkdir()
            tests = folder / 'tests'
            tests.mkdir()
            (tests / 'test_contract.py').write_text(
                'import unittest\nfrom pathlib import Path\nclass Contract(unittest.TestCase):\n'
                f'    def test_value(self): self.assertGreaterEqual(int(Path("../app.py").read_text().split("=")[1]), {expected})\n')
            self.specs.append(VerifierSpec(name, [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'], name, 4000))

    def session(self, **kwargs):
        return TerminalSession(self.root, 'Set value to at least 3',
            verifier_specs=tuple(self.specs), sandbox_config=SandboxConfig(self.root), **kwargs)

    def write_value(self, session, value):
        result = session.execute_action(TerminalAction('write_file', path='app.py', content=f'VALUE = {value}\n'))
        self.assertEqual(result.status, 'ok', result)

    def test_finish_runs_all_targets_and_returns_failure_then_repairs_in_same_session(self):
        session = self.session()
        self.write_value(session, 2)
        failed = session.execute_action(TerminalAction('finish'))
        self.assertEqual(failed.reason, 'target_verification_required')
        self.assertIn('second', failed.stderr)
        self.assertFalse(session.is_finished)
        prompt = session.render_turn_prompt()
        self.assertIn('second', prompt)
        self.assertIn('FAIL', prompt)
        self.write_value(session, 3)
        passed = session.execute_action(TerminalAction('finish'))
        self.assertEqual(passed.status, 'ok', passed)
        self.assertTrue(session.target_verification_passed())

    def test_first_prompt_lists_full_spec_identity(self):
        prompt = self.session().render_turn_prompt()
        for spec in self.specs:
            self.assertIn(spec.id, prompt)
            self.assertIn(spec.cwd, prompt)
        self.assertIn('4000', prompt)
        self.assertIn('unittest', prompt)
        rule = next(line for line in prompt.splitlines() if line.startswith('- Verification:'))
        self.assertIn('all declared acceptance targets', rule)
        self.assertIn('finish', rule)

    def test_current_all_pass_evidence_becomes_stale_after_source_change(self):
        session = self.session()
        self.write_value(session, 3)
        self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'ok')
        self.assertTrue(session.target_verification_passed())
        (self.root / 'app.py').write_text('VALUE = 1\n')
        self.assertFalse(session.target_verification_passed())

    def test_empty_explicit_collection_is_unverified(self):
        session = TerminalSession(self.root, 'Inspect', verifier_specs=(), require_modification=False)
        self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'ok')
        self.assertFalse(session.target_verification_passed())

    def test_missing_sandbox_does_not_waive_required_acceptance(self):
        session = TerminalSession(self.root, 'Inspect', verifier_specs=tuple(self.specs), require_modification=False)
        observation = session.execute_action(TerminalAction('finish'))
        self.assertEqual(observation.reason, 'target_verification_required')
        self.assertFalse(session.is_finished)

    def test_zero_collected_tests_do_not_pass(self):
        empty = self.root / 'empty'
        empty.mkdir()
        (empty / 'tests').mkdir()
        session = TerminalSession(self.root, 'Inspect', require_modification=False,
            verifier_specs=(VerifierSpec('empty', [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'], 'empty', 4000),),
            sandbox_config=SandboxConfig(self.root))
        self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'target_verification_required')
        self.assertFalse(session.target_verification_passed())

    def test_compileall_contract_can_pass_without_unittest_receipt(self):
        (self.root / 'src').mkdir()
        (self.root / 'tests').mkdir()
        (self.root / 'src/app.py').write_text('VALUE = 1\n')
        session = TerminalSession(self.root, 'Compile', require_modification=False,
            verifier_specs=(VerifierSpec('compile', [sys.executable, '-m', 'compileall', 'src', 'tests'], '.', 4000),),
            sandbox_config=SandboxConfig(self.root))
        self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'ok')
        assert session._explicit_verifiers is not None
        self.assertTrue(session._explicit_verifiers.current())
        self.assertIsNone(session._explicit_verifiers.receipt())
        self.assertFalse(session.target_verification_passed())

    def test_duplicate_ids_rejected_before_session_can_execute(self):
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            TerminalSession(self.root, 'Inspect', verifier_specs=(self.specs[0], self.specs[0]))

    def test_verifier_mutation_cannot_certify_new_bytes(self):
        session = self.session(require_modification=False)

        def mutating(workspace, spec, **kwargs):
            (workspace / 'app.py').write_text('VALUE = 99\n')
            return VerifierResult(spec.id, 'passed', None, None, 0, 1, '', '', cwd=spec.cwd, command=spec.command)

        with patch('onecode.kernel.terminal_acceptance.run_verifier', side_effect=mutating):
            observed = session.execute_action(TerminalAction('finish'))
        self.assertEqual(observed.reason, 'target_verification_required')
        self.assertFalse(session.target_verification_passed())

    def test_public_loop_exposes_verifier_results_and_finish_failure_to_next_turn(self):
        actions = iter([
            {'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 2\n'},
            {'action_type': 'finish'},
            {'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 3\n'},
            {'action_type': 'finish'},
        ])
        prompts = []

        class Provider:
            def complete(self, prompt):
                prompts.append(prompt)
                return json.dumps(next(actions))

        result = run_terminal_session('Set value', self.root, Provider(), max_turns=4,
            approval_mode='scoped_auto', verifier_specs=tuple(self.specs), sandbox_config=SandboxConfig(self.root))
        self.assertEqual(result['status'], 'completed', result)
        self.assertTrue(result['verifier_passed'])
        self.assertEqual([r['id'] for r in result['verifier_results']], ['first', 'second'])
        self.assertIn('second', prompts[2])

    def test_current_declared_pass_does_not_hide_earlier_unknown_execution(self):
        from onecode.kernel.terminal_loop import TerminalObservation

        (self.root / 'src').mkdir()
        (self.root / 'tests').mkdir()
        target = VerifierSpec('compile', [sys.executable, '-m', 'compileall', 'src', 'tests'], '.', 4000)
        self.specs = [target]
        session = self.session()
        self.write_value(session, 3)
        unknown = (sys.executable, '-c', 'raise RuntimeError("unknown operation")')
        session._record_step(TerminalAction('command', command=unknown), TerminalObservation(
            'command', 'error', reason='command_execution_error', stderr='execution result was lost',
            logical_command=unknown, command_attempted=True, changed_paths=(),
        ), state_code=39)
        declared = tuple(target.command)
        session._record_step(TerminalAction('command', command=declared), TerminalObservation(
            'command', 'error', exit_code=1, stderr='earlier compile failed',
            logical_command=declared, executed_command=declared, command_attempted=True, changed_paths=(),
        ), state_code=39)
        passed = VerifierResult(target.id, 'passed', None, None, 0, 1, '', '',
                                cwd=target.cwd, command=target.command)
        with patch('onecode.kernel.terminal_acceptance.run_verifier', return_value=passed) as verifier:
            observed = session.execute_action(TerminalAction('finish'))
        verifier.assert_called_once()
        self.assertEqual(observed.reason, 'failing_verification_tests')
        self.assertFalse(session.is_finished)

    def test_current_declared_pass_does_not_clear_unrelated_failed_command(self):
        from onecode.kernel.terminal_loop import TerminalObservation

        session = self.session()
        self.write_value(session, 3)
        unrelated = (sys.executable, '-c', 'assert False, "unresolved reproduction"')
        session._record_step(TerminalAction('command', command=unrelated), TerminalObservation(
            'command', 'error', exit_code=1, stderr='AssertionError: unresolved reproduction',
            logical_command=unrelated, executed_command=unrelated, command_attempted=True, changed_paths=(),
        ), state_code=39)
        observed = session.execute_action(TerminalAction('finish'))
        self.assertTrue(all(item['status'] == 'passed' for item in session._explicit_verifiers.results))
        self.assertEqual(observed.reason, 'failing_verification_tests')
        self.assertFalse(session.is_finished)

    def test_sandbox_infra_failure_halts_immediately_without_stagnation_loop(self):
        actions = iter([
            {'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 3\n'},
            {'action_type': 'finish'},
            {'action_type': 'write_file', 'path': 'app.py', 'content': 'VALUE = 4\n'},
        ])
        calls = 0

        class Provider:
            def complete(self, prompt):
                nonlocal calls
                calls += 1
                return json.dumps(next(actions))

        def infra_fail(workspace, spec, **kwargs):
            return VerifierResult(
                spec.id, 'failed', 'sandbox_required', 'exception', None, 0,
                '', 'Sandbox required but Docker daemon is unavailable.',
                cwd=spec.cwd, command=spec.command,
            )

        with patch('onecode.kernel.terminal_acceptance.run_verifier', side_effect=infra_fail):
            result = run_terminal_session(
                'Set value', self.root, Provider(), max_turns=6,
                approval_mode='scoped_auto', verifier_specs=tuple(self.specs),
                sandbox_config=SandboxConfig(self.root),
            )
        self.assertEqual(result['status'], 'halted', result)
        self.assertEqual(result['reason'], 'target_verification_required')
        self.assertEqual(calls, 2)


if __name__ == '__main__':
    unittest.main()

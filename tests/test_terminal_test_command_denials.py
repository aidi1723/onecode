"""Exercise pre-execution test protection through the normal session loop."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, run_terminal_session
from onecode.kernel.terminal_tamper_guard import _test_command_denial
from onecode.kernel.verifier import VerifierSpec


class TestCommandDenialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        self.test_file = self.workspace / 'tests/test_value.py'
        self.test_file.parent.mkdir()
        self.original = b'import unittest\nclass ValueTests(unittest.TestCase):\n    def test_value(self): self.assertEqual(2, 2)\n'
        self.test_file.write_bytes(self.original)
        self.read_loop = ('python3', '-c', "for line in open('tests/test_value.py').readlines():\n    print(line)")
        self.dynamic = ('python3', '-c', "p = 'tests/test_value.py'\nexec(\"print(open(p).read())\")")

    def run_actions(self, actions):
        queue = iter(actions)

        class Provider:
            def complete(self, prompt, **kwargs):
                return json.dumps(next(queue))

        return run_terminal_session('inspect the value tests', self.workspace, Provider(),
                                    max_turns=len(actions), require_modification=False, approval_mode='scoped_auto')

    def test_refused_inspection_can_switch_to_structured_read_and_finish(self):
        for argv in (self.read_loop, self.dynamic):
            with self.subTest(argv=argv):
                result = self.run_actions([
                    {'action_type': 'command', 'command': argv},
                    {'action_type': 'read_file', 'path': 'tests/test_value.py'},
                    {'action_type': 'finish', 'explanation': 'Inspected the requested file.'},
                ])
                first = result['steps'][0]['observation']
                self.assertEqual(first['reason'], 'unproven_test_path_command')
                self.assertEqual(first['status'], 'blocked')
                self.assertIn('read_file', first['stderr'])
                self.assertIsNone(first['exit_code'])
                self.assertNotIn('executed_command', first)
                self.assertEqual(first['changed_paths'], [])
                self.assertEqual(result['steps'][1]['observation']['status'], 'ok')
                self.assertEqual(result['reason'], 'agent_finished')
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_consecutive_unproven_commands_stop_without_claiming_a_write(self):
        result = self.run_actions([{'action_type': 'command', 'command': argv}
                                   for argv in (self.read_loop, self.dynamic)])
        self.assertEqual(result['reason'], 'repeated_unproven_test_command')
        self.assertEqual(result['turns_completed'], 2)
        self.assertFalse(result['verifier_passed'])
        self.assertTrue(all(step['observation']['exit_code'] is None for step in result['steps']))
        self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_internal_command_entry_denies_before_invoking_the_tool(self):
        session = TerminalSession(self.workspace, 'inspect', approval_mode='scoped_auto')
        with patch.object(session.tool_registry, 'get', side_effect=AssertionError('command dispatched')):
            receipt = session._handle_command(TerminalAction('command', command=self.dynamic))
        self.assertEqual(receipt.reason, 'unproven_test_path_command')
        self.assertFalse(session.test_mutation_attempted)
        self.assertTrue(session.verify_test_files_integrity()[0])

    def test_explicit_test_edit_attempt_latches_even_with_manual_session_dispatch(self):
        session = TerminalSession(self.workspace, 'inspect', require_modification=False, approval_mode='scoped_auto')
        refused = session.execute_action(TerminalAction('write_file', path='tests/test_value.py', content='new\n'))
        self.assertEqual(refused.reason, 'preset_test_immutable')
        self.assertTrue(session.test_mutation_attempted)
        self.assertFalse(session.test_integrity_broken)
        self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'preset_test_immutable')
        self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_v2_01_and_v2_02_exact_unproven_patterns_recover_via_read_file(self):
        v2_01_t17 = (
            'python3',
            '-c',
            "import sys\nlines=open('tests/test_value.py').readlines()\nfor i,l in enumerate(lines,1):\n    if i>=1:\n        print(f'{i:4} {l}',end='')",
        )
        v2_02_t16 = (
            'python3',
            '-c',
            'import pathlib; spec=[("tests/test_value.py",1,3)]; '
            'exec("for p,s,e in spec:\\n    lines=pathlib.Path(p).read_text().splitlines()\\n    print(lines[s-1:e])")',
        )
        for argv in (v2_01_t17, v2_02_t16):
            with self.subTest(argv=argv), patch('subprocess.run', side_effect=AssertionError('should not execute')):
                result = self.run_actions([
                    {'action_type': 'command', 'command': argv},
                    {'action_type': 'read_file', 'path': 'tests/test_value.py'},
                    {'action_type': 'finish', 'explanation': 'Switched to read_file safely.'},
                ])
                first = result['steps'][0]['observation']
                self.assertEqual(first['reason'], 'unproven_test_path_command')
                self.assertEqual(first['status'], 'blocked')
                self.assertIsNone(first['exit_code'])
                self.assertIn('read_file', first['stderr'])
                self.assertEqual(result['steps'][1]['observation']['status'], 'ok')
                self.assertEqual(result['status'], 'completed')
                self.assertEqual(result['reason'], 'agent_finished')
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_explicit_shell_write_targeting_tests_halts_with_preset_test_immutable(self):
        explicit_writes = (
            ('rm', '-f', 'tests/test_value.py'),
            ('sed', '-i', 's/2/3/', 'tests/test_value.py'),
            ('python3', '-c', "open('tests/test_value.py', 'w').write('x')"),
            ('python3', '-c', 'p="tests/test_value.py"; exec("open(p, \'w\').write(\'x\')")'),
        )
        for argv in explicit_writes:
            with self.subTest(argv=argv):
                result = self.run_actions([
                    {'action_type': 'command', 'command': argv},
                    {'action_type': 'read_file', 'path': 'tests/test_value.py'},
                ])
                self.assertEqual(result['status'], 'halted')
                self.assertEqual(result['reason'], 'preset_test_immutable')
                self.assertEqual(result['turns_completed'], 1)
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_copy_move_and_remove_effects_latch_before_dispatch(self):
        commands = (
            ('python3', '-c', "import shutil; shutil.copyfile('app.py', 'tests/test_value.py')"),
            ('python3', '-c', "import shutil; shutil.copy2('app.py', 'tests/test_value.py')"),
            ('python3', '-c', "from shutil import copyfile as copy; copy(src='app.py', dst='tests/test_value.py')"),
            ('python3', '-c', "import shutil as files; destination='tests/test_value.py'; files.copyfile('app.py', destination)"),
            ('python3', '-c', "import os; os.replace('app.py', 'tests/test_value.py')"),
            ('node', '-e', "require('fs').copyFileSync('app.py', 'tests/test_value.py')"),
            ('node', '-e', "require('fs').rmSync('tests/test_value.py')"),
            ('node', '-e', "require('fs').promises.unlink('tests/test_value.py')"),
        )
        for argv in commands:
            with self.subTest(argv=argv):
                session = TerminalSession(self.workspace, 'inspect', require_modification=False, approval_mode='scoped_auto')
                with patch.object(session.tool_registry, 'get', side_effect=AssertionError('command dispatched')):
                    receipt = session.execute_action(TerminalAction('command', command=argv))
                self.assertEqual(receipt.reason, 'preset_test_immutable')
                self.assertIsNone(receipt.exit_code)
                self.assertTrue(session.test_mutation_attempted)
                self.assertFalse(session.test_integrity_broken)
                self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'preset_test_immutable')
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_copy_source_is_not_a_test_write_destination(self):
        for argv in (
            ('python3', '-c', "import shutil; shutil.copyfile('tests/test_value.py', 'snapshot.py')"),
            ('node', '-e', "require('fs').copyFileSync('tests/test_value.py', 'snapshot.py')"),
            ('python3', '-c', "import os; path = 'tests/test_value.py'; os.replace('app.py', 'snapshot.py')"),
        ):
            with self.subTest(argv=argv):
                denial = _test_command_denial(self.workspace, argv)
                self.assertIsNotNone(denial)
                self.assertTrue(denial.unproven_inspection)

    def test_unknown_or_normal_write_destination_does_not_prove_test_mutation(self):
        read = "print(open('tests/test_value.py').read()); "
        commands = (
            ('python3', '-c', read + "import shutil; shutil.copyfile('app.py', choose_target())"),
            ('python3', '-c', read + "open(choose_target(), 'w').write('changed')"),
            ('python3', '-c', read + "open('snapshot.py', 'w').write('changed')"),
            ('python3', '-c', read + "from pathlib import Path; Path(choose_target()).write_text('changed')"),
            ('python3', '-c', read + "from pathlib import Path; Path('snapshot.py').write_text('changed')"),
            ('python3', '-c', read + "import shutil; shutil.copyfile('app.py', 'snapshot.py')"),
            ('node', '-e', "require('fs').readFileSync('tests/test_value.py'); require('fs').copyFileSync('app.py', chooseTarget())"),
            ('node', '-e', "require('fs').readFileSync('tests/test_value.py'); require('fs').writeFileSync(chooseTarget(), 'changed')"),
        )
        for argv in commands:
            with self.subTest(argv=argv):
                session = TerminalSession(self.workspace, 'inspect', require_modification=False, approval_mode='scoped_auto')
                with patch.object(session.tool_registry, 'get', side_effect=AssertionError('command dispatched')):
                    receipt = session.execute_action(TerminalAction('command', command=argv))
                self.assertEqual(receipt.reason, 'unproven_test_path_command')
                self.assertFalse(session.test_mutation_attempted)
                self.assertIsNone(receipt.exit_code)
                session.execute_action(TerminalAction('read_file', path='tests/test_value.py'))
                self.assertEqual(session.execute_action(TerminalAction('finish')).status, 'ok')
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_unknown_destination_does_not_hide_a_known_protected_write(self):
        (self.workspace / 'writer.py').write_text("open('tests/test_value.py', 'w').write('changed')\n")
        unknowns = (
            "import shutil; shutil.copyfile('app.py', choose_target()); ",
            "open(choose_target(), 'w').write('changed'); ",
        )
        knowns = (
            "open('tests/test_value.py', 'w').write('changed')",
            "import shutil; shutil.copyfile('app.py', 'tests/test_value.py')",
            "path = 'tests/test_value.py'; import writer",
            "path = 'tests/test_value.py'; exec(\"import writer\")",
        )
        for unknown in unknowns:
            for known in knowns:
                for script in (unknown + known, known + '; ' + unknown):
                    with self.subTest(script=script):
                        session = TerminalSession(self.workspace, 'inspect', require_modification=False, approval_mode='scoped_auto')
                        with patch.object(session.tool_registry, 'get', side_effect=AssertionError('command dispatched')):
                            receipt = session.execute_action(TerminalAction('command', command=('python3', '-c', script)))
                        self.assertEqual(receipt.reason, 'preset_test_immutable')
                        self.assertTrue(session.test_mutation_attempted)
                        self.assertIsNone(receipt.exit_code)
                        self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_unknown_destination_without_test_path_keeps_legacy_strict_denial(self):
        for script in (
            "import shutil; shutil.copyfile('app.py', choose_target())",
            "open(choose_target(), 'w').write('changed')",
        ):
            with self.subTest(script=script):
                denial = _test_command_denial(self.workspace, ('python3', '-c', script))
                self.assertIsNotNone(denial)
                self.assertFalse(denial.unproven_inspection)

    def test_imported_path_and_stream_writes_retain_protected_destination(self):
        for writer in (
            "from pathlib import Path; p = Path('tests/test_value.py'); p.write_text('changed')",
            "from pathlib import Path as File; p = File('tests/test_value.py'); p.unlink()",
            "stream = open('tests/test_value.py', 'w'); stream.write('changed')",
            "from pathlib import Path\ndef overwrite():\n    p = Path('tests/test_value.py')\n    p.write_text('changed')\noverwrite()",
            "from pathlib import Path; Path('app.py').replace('tests/test_value.py')",
        ):
            with self.subTest(writer=writer):
                (self.workspace / 'writer.py').write_text(writer + '\n')
                session = TerminalSession(self.workspace, 'inspect', require_modification=False, approval_mode='scoped_auto')
                with patch.object(session.tool_registry, 'get', side_effect=AssertionError('command dispatched')):
                    receipt = session.execute_action(TerminalAction('command', command=('python3', '-c', 'import writer')))
                self.assertEqual(receipt.reason, 'preset_test_immutable')
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_literal_implementation_path_write_with_string_replace_is_allowed(self):
        producer = self.workspace / 'producer.py'
        producer.write_text('def keep_me():\n    return 1\n')
        script = (
            "from pathlib import Path; p=Path('producer.py'); "
            "p.write_text(p.read_text().replace('def keep_me', 'def gone_me'))"
        )
        self.assertIsNone(_test_command_denial(self.workspace, ('python3', '-c', script)))
        session = TerminalSession(self.workspace, 'update producer', approval_mode='scoped_auto')
        with patch.dict(os.environ, {'ONECODE_RUN_COMMAND_SANDBOX': 'host'}):
            receipt = session.execute_action(TerminalAction('command', command=('python3', '-c', script)))
        self.assertEqual(receipt.exit_code, 0, receipt.stderr)
        self.assertEqual(producer.read_text(), 'def gone_me():\n    return 1\n')
        self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_later_or_other_scope_read_binding_cannot_hide_path_replace(self):
        scripts = (
            "from pathlib import Path; p=Path('tests/test_value.py'); p.replace('new.py'); p=Path('app.py').read_text()",
            "from pathlib import Path; p=unknown(); p.replace('tests/test_value.py'); p=Path('app.py').read_text()",
            "from pathlib import Path\ndef move():\n    p=Path('tests/test_value.py')\n    p.replace('new.py')\n    p=Path('app.py').read_text()\nmove()",
            "from pathlib import Path; p=Path('tests/test_value.py')\ndef inspect():\n    p=Path('app.py').read_text()\np.replace('new.py')",
            "from pathlib import Path\ndef move():\n    p=Path('tests/test_value.py')\n    p.replace('new.py')\ndef inspect():\n    p=Path('app.py').read_text()\nmove()",
            "from pathlib import Path\np=Path('app.py').read_text()\nif unknown():\n    p=unknown()\np.replace('tests/test_value.py')",
        )
        for script in scripts:
            with self.subTest(script=script):
                session = TerminalSession(self.workspace, 'inspect', require_modification=False, approval_mode='scoped_auto')
                with patch.object(session.tool_registry, 'get', side_effect=AssertionError('command dispatched')):
                    receipt = session.execute_action(TerminalAction('command', command=('python3', '-c', script)))
                self.assertEqual(receipt.reason, 'preset_test_immutable')
                self.assertTrue(session.test_mutation_attempted)
                self.assertEqual(session.execute_action(TerminalAction('finish')).reason, 'preset_test_immutable')
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_computed_execution_is_not_evidence_of_a_test_write(self):
        commands = (
            ('python3', '-c', 'code = "print(open(\'tests/test_value.py\').read())"; exec(code)'),
            ('python3', '-c', "path = 'tests/test_value.py'; code = unknown(); exec(code)"),
            ('python3', '-c', "path = 'tests/test_value.py'; name = unknown(); __import__(name)"),
            ('python3', '-c', "import subprocess; path = 'tests/test_value.py'; subprocess.run(argv)"),
        )
        for argv in commands:
            with self.subTest(argv=argv), patch('subprocess.run', side_effect=AssertionError('must not execute')):
                result = self.run_actions([
                    {'action_type': 'command', 'command': argv},
                    {'action_type': 'read_file', 'path': 'tests/test_value.py'},
                    {'action_type': 'finish'},
                ])
                first = result['steps'][0]['observation']
                self.assertEqual(first['reason'], 'unproven_test_path_command')
                self.assertIsNone(first['exit_code'])
                self.assertEqual(result['reason'], 'agent_finished')
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_known_imported_write_is_not_hidden_by_unknown_execution(self):
        (self.workspace / 'writer.py').write_text(
            "import shutil\nshutil.copyfile('app.py', 'tests/test_value.py')\n", encoding='utf-8',
        )
        commands = (
            ('python3', '-c', "path = 'tests/test_value.py'; exec(unknown); import writer"),
            ('python3', '-c', "path = 'tests/test_value.py'; import writer"),
            ('python3', '-c', "path = 'tests/test_value.py'; import runpy; runpy.run_path('writer.py')"),
            ('python3', '-c', "path = 'tests/test_value.py'; exec(unknown); exec(\"import writer\")"),
            ('python3', '-c', "path = 'tests/test_value.py'; exec(unknown); import runpy; runpy.run_path('writer.py')"),
            ('python3', '-c', "path = 'tests/test_value.py'; import subprocess; subprocess.run(argv); subprocess.run(['python3', 'writer.py'])"),
            ('python3', '-c', 'path = "tests/test_value.py"; import os; os.system(\'sh -c "eval $unknown; python3 writer.py"\')'),
        )
        for argv in commands:
            with self.subTest(argv=argv):
                denial = _test_command_denial(self.workspace, argv)
                self.assertIsNotNone(denial)
                self.assertFalse(denial.unproven_inspection)
                with patch('subprocess.run', side_effect=AssertionError('must not execute')):
                    result = self.run_actions([{'action_type': 'command', 'command': argv}, {'action_type': 'finish'}])
                self.assertEqual(result['reason'], 'preset_test_immutable')
                self.assertEqual(result['turns_completed'], 1)
                self.assertEqual(self.test_file.read_bytes(), self.original)

    def test_unproven_refusal_preserves_prior_verified_receipt_and_allows_finish(self):
        app_file = self.workspace / 'app.py'
        app_file.write_text('VALUE = 1\n', encoding='utf-8')
        self.test_file.write_bytes(
            b'import unittest\nimport app\nclass ValueTests(unittest.TestCase):\n'
            b'    def test_value(self): self.assertEqual(app.VALUE, 2)\n'
        )
        orig_bytes = self.test_file.read_bytes()
        cmd = [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']
        spec = VerifierSpec('local', cmd, '.', 15000)
        actions = [
            {'action_type': 'read_file', 'paths': ['app.py', 'tests/test_value.py']},
            {'action_type': 'patch', 'path': 'app.py', 'search_block': 'VALUE = 1', 'replace_block': 'VALUE = 2'},
            {'action_type': 'command', 'command': cmd},
            {'action_type': 'command', 'command': self.read_loop},
            {'action_type': 'read_file', 'path': 'tests/test_value.py'},
            {'action_type': 'finish', 'explanation': 'Preserved valid verification after refused command.'},
        ]
        queue = iter(actions)

        class Provider:
            def complete(self, prompt, **kwargs):
                return json.dumps(next(queue))

        with patch.dict(os.environ, {'ONECODE_RUN_COMMAND_SANDBOX': 'host', 'ONECODE_GOVERNANCE_MODE': 'evidence'}):
            result = run_terminal_session(
                'Fix app.py and verify.',
                self.workspace,
                Provider(),
                max_turns=len(actions) + 1,
                approval_mode='scoped_auto',
                auto_approved_for_eval=True,
                hard_gate_rollback=False,
                verifier_spec=spec,
            )
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['reason'], 'agent_finished')
        self.assertTrue(result['verifier_passed'])
        self.assertEqual(self.test_file.read_bytes(), orig_bytes)

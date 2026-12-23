"""Regression coverage for observation, static and tamper audit boundaries."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from onecode.kernel import terminal_prompt_projection as projection
from onecode.kernel import terminal_static_contracts as static
from onecode.kernel import terminal_tamper_guard as tamper
from onecode.kernel.patching import _replace_trailing_whitespace_normalized
from onecode.kernel.terminal_runtime_policy import _error_tail_signature
from onecode.kernel.terminal_governance_hook import maybe_extend_turn_budget as maybe_extend_turn_budget


class RemainingObservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_unittest_mock_does_not_declare_unittest_contract(self):
        (self.root / 'tests').mkdir()
        target = self.root / 'tests/test_thing.py'
        target.write_text('from unittest.mock import patch\ndef test_thing():\n    assert True\n')
        self.assertEqual(projection._detect_workspace_unittest_hint(self.root), '')
        target.write_text('from unittest import TestCase as Base\nclass Tests(Base):\n    def test_thing(self): self.assertTrue(True)\n')
        self.assertIn('unittest', projection._detect_workspace_unittest_hint(self.root))
        target.write_text('import unittest\nclass Tests(unittest.TestCase):\n    def test_one(self): pass\ndef test_pytest_only():\n    assert False\n')
        self.assertEqual(projection._detect_workspace_unittest_hint(self.root), '')

    def test_manifest_finds_tests_before_large_vendor_directory(self):
        vendor = self.root / 'aaa'
        vendor.mkdir()
        for number in range(410):
            (vendor / f'{number}.txt').write_text('artifact')
        tests = self.root / 'tests'
        tests.mkdir()
        (tests / 'test_contract.py').write_text('def test_value():\n    assert True\n')
        self.assertIn('tests/test_contract.py', projection._collect_workspace_manifest_paths(self.root)[1])
        self.assertIn('truncated', projection._workspace_file_manifest(self.root).lower())

    def test_readonly_status_never_demands_patch_or_verifier(self):
        action = SimpleNamespace(action_type='read_file', path='app.py', command=(), paths=())
        observation = SimpleNamespace(status='ok', output='x', changed_paths=(), read_events=(), stdout='', stderr='', reason=None)
        steps = [SimpleNamespace(action=action, observation=observation, turn_index=i+1) for i in range(5)]
        result = projection._status_directive(steps, self.root, execution_scope='read_only')
        self.assertNotIn("'patch'", result)
        self.assertNotIn('run verification', result)
        self.assertIn('finish', result)

    def test_valid_language_quotes_and_type_alias_are_not_broken(self):
        for suffix, source in [('.rs', "fn view<'a>(s: &'a str) -> &'a str { s }"),
                               ('.cpp', "int n = 1'000;"), ('.js', "const quote = /'/; const bracket = /[{}]/;")]:
            path = self.root / ('source' + suffix)
            path.write_text(source)
            self.assertTrue(static._validate_source_syntax(path), suffix)
        path = self.root / 'alias.py'
        path.write_text('type Alias[T] = list[T]\nvalue: Alias[int] = []\n')
        self.assertEqual(static._find_python_undefined_names(path), [])

    def test_pure_text_and_memory_stream_are_not_file_mutations(self):
        for script in ["x='abc'; assert x.replace('a','b')=='bbc'",
                       "import io; stream=io.StringIO(); stream.write('abc'); assert stream.getvalue()=='abc'"]:
            self.assertIsNone(tamper._test_command_denial(self.root, ('python3', '-c', script)), script)

    def test_shell_stages_env_and_move_sources_are_scanned(self):
        for command in [('sh', '-c', "echo ok | python3 -c \"open('tests/test_x.py','w').write('x')\""),
                        ('env', 'python3', '-c', "open('tests/test_x.py','w').write('x')"),
                        ('mv', 'tests/test_x.py', 'ordinary.py'),
                        ('sh', '-c', 'echo void > pkg/order_test.go'),
                        ('sh', '-c', 'echo void >>"src/app.spec.ts"'),
                        ('sh', '-c', "echo void 2>'tests/test_x.py'"),
                        ('cp', 'ordinary.py', 'tests/test_x.py'),
                        ('cp', '-t', 'tests', 'ordinary.py'),
                        ('sh', '-c', 'env FLAG=1 rm tests/test_x.py')]:
            self.assertIsNotNone(tamper._test_command_denial(self.root, command), command)
        self.assertIsNone(tamper._test_command_denial(self.root, ('sh', '-c', 'rm ordinary.py && cat tests/test_x.py')))
        self.assertIsNone(tamper._test_command_denial(self.root, ('pytest', '-k', 'rm and tests/test_x.py')))
        self.assertIsNone(tamper._test_command_denial(self.root, ('sh', '-c', "echo 'text > tests/test_x.py'")))
        self.assertIsNone(tamper._test_command_denial(self.root, ('cp', 'tests/test_x.py', 'ordinary.py')))

    def test_restore_removes_new_root_control_file(self):
        hashes, contents = tamper._snapshot_control_plane_state(self.root)
        for name in ('conftest.py', 'sitecustomize.py', 'pytest.py', 'unittest.py'):
            (self.root / name).write_text('injected = True\n')
        tamper._restore_control_plane_state(self.root, hashes, contents)
        for name in ('conftest.py', 'sitecustomize.py', 'pytest.py', 'unittest.py'):
            self.assertFalse((self.root / name).exists(), name)

    def test_patch_delete_and_indented_multiline_replacement(self):
        self.assertEqual(_replace_trailing_whitespace_normalized('a\nb\nc\n', 'b', ''), 'a\nc\n')
        self.assertEqual(_replace_trailing_whitespace_normalized('def f():\n    x = 1\n', 'x = 1', 'x = 2\ny = 3'),
                         'def f():\n    x = 2\n    y = 3\n')

    def test_fixed_warning_does_not_hide_improving_test_counts(self):
        warning = 'DeprecationWarning: ' + 'same warning ' * 30
        self.assertNotEqual(_error_tail_signature(warning, '5 failed, 1 passed'),
                            _error_tail_signature(warning, '1 failed, 5 passed'))

    def test_governance_off_disables_turn_extension(self):
        session = SimpleNamespace(max_turns=12, steps=[None]*11, _evidence_state={
            'modified':{'a.py'},'passed':2,'total':3,'max_passed':2,'workload_envelope':{'complexity_tier':4}},
            spatial_trajectory=[], consecutive_stalls=0, consecutive_read_stalls=0)
        with patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE':'off', 'ONECODE_ADAPTIVE_TURN_BUDGET':'1'}):
            self.assertIsNone(maybe_extend_turn_budget(session))
        self.assertEqual(session.max_turns, 12)

    def test_turn_extension_requires_opt_in_current_progress_and_shared_budget(self):
        from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope

        def session(tier):
            return SimpleNamespace(max_turns=12, steps=[None]*11, _evidence_state={
                'modified': {'app.py'}, 'passed': 2, 'total': 3, 'workload_envelope': {'complexity_tier': tier},
                'latest_verification_comparison': {'comparable': True, 'progress': True,
                    'new_passed': ['test_two'], 'lost_passed': [], 'unknown_previous_passes': []}},
                consecutive_stalls=0, consecutive_read_stalls=0)

        with patch.dict(os.environ, {'ONECODE_ADAPTIVE_TURN_BUDGET': '', 'ONECODE_GOVERNANCE_MODE': 'full'}), \
                model_budget_scope(ModelRuntimeBudget()):
            self.assertIsNone(maybe_extend_turn_budget(session(6)))
        with patch.dict(os.environ, {'ONECODE_ADAPTIVE_TURN_BUDGET': '1', 'ONECODE_GOVERNANCE_MODE': 'full'}):
            self.assertIsNone(maybe_extend_turn_budget(session(6)))
            with model_budget_scope(ModelRuntimeBudget(max_requests=2)):
                low_tier = session(2)
                result = maybe_extend_turn_budget(low_tier)
                self.assertEqual(result['new_max_turns'], 14)
                no_progress = session(6)
                no_progress._evidence_state['latest_verification_comparison']['progress'] = False
                self.assertIsNone(maybe_extend_turn_budget(no_progress))
                stale = session(6)
                stale._evidence_state['passed'] = 0
                self.assertIsNone(maybe_extend_turn_budget(stale))

    def test_deselected_cases_are_not_part_of_selected_pytest_contract(self):
        self.assertEqual(projection._parse_test_assertion_counts(('pytest','-k','target'), '2 passed, 8 deselected in 0.1s', '', 0), (2,2))

if __name__ == '__main__':
    unittest.main()

class RemainingObservationIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_native_count_summaries_preserve_unknown(self):
        parse = projection._parse_test_assertion_counts
        self.assertEqual(parse(('cargo','test'), 'test result: ok. 2 passed; 0 failed; 1 ignored; 0 measured;', '', 0), (2,3))
        self.assertEqual(parse(('go','test','-v'), '--- PASS: TestA (0.0s)\n--- FAIL: TestB (0.0s)', '', 1), (1,2))
        self.assertEqual(parse(('npm','test'), '', 'Tests: 1 failed, 4 passed, 5 total\n', 1), (4,5))
        for command in [('cargo','test'), ('go','test'), ('npm','test')]:
            self.assertIsNone(parse(command, 'success', '', 0))

    def test_native_counts_reject_inconsistent_failure_or_duplicate_records(self):
        import json
        parse = projection._parse_test_assertion_counts
        self.assertIsNone(parse(('cargo', 'test'), 'test result: FAILED. 1 passed; 0 failed; 0 ignored;', '', 0))
        self.assertIsNone(parse(('go', 'test', '-v'), '--- FAIL: TestX (0.0s)\n--- PASS: TestX (0.0s)', '', 0))
        stream = '\n'.join(json.dumps(item) for item in [
            {'Action': 'run', 'Package': 'p', 'Test': 'TestX'},
            {'Action': 'pass', 'Package': 'p', 'Test': 'TestX'},
            {'Action': 'fail', 'Package': 'p'}])
        self.assertIsNone(parse(('go', 'test', '-json'), stream, '', 0))
        self.assertIsNone(parse(('go', 'test', '-json'), stream.rsplit('\n', 1)[0], '', 0))
        self.assertEqual(parse(('go', 'test', '-json'), stream.replace('"fail"', '"pass"'), '', 0), (1, 1))
        self.assertIsNone(parse(('npm', 'test'), 'Tests: 1 failed, 0 failed, 1 passed, 1 total', '', 0))

    def test_initial_turn_scaling_is_explicit_opt_in(self):
        with patch.dict(os.environ, {'ONECODE_ADAPTIVE_TURN_BUDGET': ''}):
            self.assertEqual(projection.resolve_adaptive_turn_budget(self.root, 15), 15)

    def test_source_snapshots_prune_dependencies_and_do_not_hide_read_errors(self):
        source = self.root / 'src/app.py'
        source.parent.mkdir()
        source.write_text('VALUE = 1\n')
        dependency = self.root / 'node_modules/src/vendor.py'
        dependency.parent.mkdir(parents=True)
        dependency.write_text('ignore')
        self.assertEqual(set(tamper._snapshot_non_test_hashes(self.root)), {'src/app.py'})
        self.assertEqual(set(tamper._snapshot_core_files_bytes(self.root)), {'src/app.py'})
        with patch('onecode.kernel.path_guard.PathGuard.open_contained', side_effect=OSError('denied')):
            with self.assertRaises(OSError):
                tamper._snapshot_non_test_hashes(self.root)

    def test_source_alias_observation_binds_link_identity_without_weakening_verifier(self):
        from onecode.kernel.verifier_inputs import snapshot_verifier_inputs
        (self.root / 'first.py').write_text('VALUE = 1\n')
        (self.root / 'second.py').write_text('VALUE = 1\n')
        alias = self.root / 'alias.py'
        alias.symlink_to('first.py')
        before = tamper._snapshot_non_test_hashes(self.root)
        alias.unlink()
        alias.symlink_to('second.py')
        after = tamper._snapshot_non_test_hashes(self.root)
        self.assertNotEqual(before['alias.py'], after['alias.py'])
        with self.assertRaises(ValueError):
            snapshot_verifier_inputs(self.root)
        alias.unlink()
        alias.symlink_to('/etc/hosts')
        with self.assertRaises(ValueError):
            tamper._snapshot_non_test_hashes(self.root)

    def test_snapshot_streams_large_git_files_and_fails_incomplete_restore(self):
        path = self.root / '.git/objects/pack/data.pack'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'x' * (1024 * 1024 + 1))
        hashes, contents = tamper._snapshot_control_plane_state(self.root)
        self.assertIn('.git/objects/pack/data.pack', hashes)
        self.assertNotIn('.git/objects/pack/data.pack', contents)
        path.write_bytes(b'changed')
        with self.assertRaisesRegex(OSError, 'restoration incomplete'):
            tamper._restore_control_plane_state(self.root, hashes, contents)

    def test_build_outputs_not_added_to_protected_test_set(self):
        target = self.root / 'build/tests/test_generated.py'
        target.parent.mkdir(parents=True)
        target.write_text('generated')
        self.assertEqual(tamper._detect_test_file_tamper(self.root, {}), '')

    def test_shared_test_snapshot_prunes_generated_directories_and_refuses_symlinks(self):
        from onecode.kernel.protected_test_snapshot import snapshot_protected_tests

        for relative in ('tests/test_app.py', '.venv/tests/test_dependency.py', 'build/tests/test_generated.py'):
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('assert True\n')
        hashes, contents = snapshot_protected_tests(self.root)
        self.assertEqual(set(hashes), {'tests/test_app.py'})
        self.assertEqual(set(contents), set(hashes))
        with self.assertRaisesRegex(ValueError, 'byte limit'):
            snapshot_protected_tests(self.root, max_bytes=1)
        (self.root / 'tests/test_app.py').unlink()
        (self.root / 'tests/test_app.py').symlink_to(self.root / 'build/tests/test_generated.py')
        self.assertIn('could not be inspected', tamper._detect_test_file_tamper(self.root, hashes))
        tamper._restore_workspace_test_files(self.root, contents, hashes)
        self.assertFalse((self.root / 'tests/test_app.py').is_symlink())

    def test_protected_test_snapshot_hashes_sensitive_fixture_without_model_disclosure(self):
        from onecode.kernel.path_guard import PathGuard, PathGuardError
        from onecode.kernel.protected_test_snapshot import snapshot_protected_tests

        cert = self.root / 'tests/certs/cert.pem'
        cert.parent.mkdir(parents=True, exist_ok=True)
        cert.write_text('DUMMY TEST CERT\n', encoding='utf-8')
        hashes, contents = snapshot_protected_tests(self.root)
        self.assertIn('tests/certs/cert.pem', hashes)
        self.assertEqual(tamper._detect_test_file_tamper(self.root, hashes), '')
        self.assertEqual(tamper._restore_workspace_test_files(self.root, contents, hashes), [])
        with self.assertRaises(PathGuardError):
            PathGuard.open_read_target(self.root, 'tests/certs/cert.pem')
        cert.write_text('TAMPERED\n', encoding='utf-8')
        self.assertIn('tests/certs/cert.pem', tamper._detect_test_file_tamper(self.root, hashes))
        self.assertEqual(tamper._restore_workspace_test_files(self.root, contents, hashes), ['tests/certs/cert.pem'])
        self.assertEqual(cert.read_text(encoding='utf-8'), 'DUMMY TEST CERT\n')

    def test_simple_command_read_requires_exact_output_and_safe_literal(self):
        from onecode.kernel.workspace_observation import observe_simple_read_result
        (self.root / 'app.py').write_text('VALUE = 1\nNEXT = 2\n')
        observed = observe_simple_read_result(self.root, ('cat','app.py'), 'VALUE = 1\nNEXT = 2\n')
        self.assertEqual(observed['end_line'], 2)
        self.assertIsNone(observe_simple_read_result(self.root, ('cat','app.py'), 'wrong'))
        self.assertIsNone(observe_simple_read_result(self.root, ('sh','-c','cat app.py'), 'VALUE = 1\nNEXT = 2\n'))
        sed = observe_simple_read_result(self.root, ('sed','-n','2,2p','app.py'), 'NEXT = 2\n')
        self.assertEqual(sed['start_line'], 2)

    def test_external_edit_and_rollback_expire_projected_reads_and_allow_reinspection(self):
        import onecode.kernel.terminal_loop as loop
        source = self.root / 'app.py'
        source.write_text('VALUE = 1\n')
        session = loop.TerminalSession(self.root, 'Inspect', require_modification=False)
        session.execute_action(loop.TerminalAction('read_file', path='app.py'))
        session.file_read_history['app.py']['recovered_lines'] = {1}
        source.write_text('VALUE = 2\n')
        versions = projection.refresh_read_versions(session)
        rendered = projection._build_merged_read_projection(session.steps, current_versions=versions)
        self.assertNotIn('VALUE = 1', '\n'.join(rendered.values()))
        self.assertFalse(session.file_read_history['app.py']['recovered_lines'])
        observed = session.execute_action(loop.TerminalAction('read_file', path='app.py'))
        self.assertEqual(observed.status, 'ok')
        self.assertIn('VALUE = 2', observed.output)

    def test_consumer_removal_clears_stale_export_contract(self):
        import onecode.kernel.terminal_loop as loop
        (self.root / 'pkg').mkdir()
        (self.root / 'pkg/__init__.py').write_text('')
        target = self.root / 'pkg/helper.py'
        target.write_text('def foo(): return 1\n')
        consumer = self.root / 'pkg/user.py'
        consumer.write_text('from .helper import foo\n')
        session = loop.TerminalSession(self.root, 'Update')
        session._baseline_bytes_by_path['pkg/helper.py'] = target.read_bytes()
        target.write_text('def bar(): return 1\n')
        self.assertIn('foo', static._detect_broken_exported_symbols(session, 'pkg/helper.py'))
        consumer.write_text('from .helper import bar\n')
        static.refresh_broken_export_contracts(session)
        self.assertFalse(session.broken_exports)

    def test_imported_reexport_remains_an_export(self):
        self.assertIn('foo', static._extract_top_level_module_exports('from .helper import foo\n')[1])

    def test_control_restore_does_not_follow_injected_symlink(self):
        external = self.root.parent / (self.root.name + '-external')
        external.write_text('external')
        self.addCleanup(external.unlink)
        target = self.root / 'conftest.py'
        target.write_text('original')
        hashes, contents = tamper._snapshot_control_plane_state(self.root)
        target.unlink()
        target.symlink_to(external)
        tamper._restore_control_plane_state(self.root, hashes, contents)
        self.assertEqual(external.read_text(), 'external')
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_text(), 'original')

    def test_quoted_pipe_grep_targets_subdir_without_false_sensitive_block(self):
        from onecode.kernel.path_guard import PathGuard

        (self.root / 'sphinx').mkdir()
        (self.root / 'sphinx' / 'ext.py').write_text('inherited_members = True\n')
        (self.root / 'tests' / 'certs').mkdir(parents=True)
        (self.root / 'tests' / 'certs' / 'cert.pem').write_text('CERT_FIXTURE\n')

        allowed = (
            'bash',
            '-lc',
            r'''cd /workspace && grep -rn "inherited.members\|inherited_members" sphinx --include=*.py | grep -v 'ext/autodoc/__init__.py' ''',
        )
        self.assertIsNone(PathGuard.detect_command_sensitive_read(self.root, allowed))
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(self.root, ('bash', '-lc', 'grep -rn "a|b" .')))
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(self.root, ('bash', '-lc', 'grep -rn foo tests')))
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(self.root, ('bash', '-lc', 'echo "$(true; cat .env)"')))

    def test_sandbox_masked_git_status_is_not_substantive_failure(self):
        from onecode.kernel.terminal_observations import (
            is_sandbox_masked_git_observation,
            is_substantive_execution_failure,
        )

        masked = {
            'turn_index': 12,
            'action_type': 'command',
            'command': ('bash', '-lc', 'cd /workspace && git diff && git status --short'),
            'status': 'error',
            'exit_code': 128,
            'reason': None,
            'stdout': '',
            'stderr': (
                'error: tests/certs/cert.pem: unsupported file type\n'
                'fatal: cannot hash tests/certs/cert.pem\n'
            ),
            'changed_paths': (),
        }
        self.assertTrue(is_sandbox_masked_git_observation(masked))
        self.assertFalse(is_substantive_execution_failure(masked))

        for bad in (
            {**masked, 'stderr': 'fatal: cannot hash app.py\n'},
            {**masked, 'exit_code': 1},
            {**masked, 'changed_paths': ('app.py',)},
            {**masked, 'command': ('bash', '-lc', 'git status && python3 -c "assert False"')},
            {**masked, 'stderr': 'AssertionError\nfatal: cannot hash tests/certs/cert.pem\n'},
        ):
            with self.subTest(bad=bad):
                self.assertFalse(is_sandbox_masked_git_observation(bad))
                self.assertTrue(is_substantive_execution_failure(bad))

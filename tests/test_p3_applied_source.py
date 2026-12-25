"""Published writer bytes, rather than requested replacements, seed source views."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.path_guard import PathGuard
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession


class AppliedSourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        env = patch.dict('os.environ', {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_EXECUTION_SCOPE': '',
                                      'ONECODE_ADAPTIVE_TURN_BUDGET': '0'})
        env.start()
        self.addCleanup(env.stop)

    def session(self, source='FIRST = 1\nSECOND = 2\n', **kwargs):
        (self.root / 'app.py').write_text(source)
        return TerminalSession(self.root, 'edit', max_turns=20, auto_approved_for_eval=True, **kwargs)

    def patch(self, session, search='FIRST = 1', replacement='FIRST = 3'):
        return session.execute_action(TerminalAction('patch', path='app.py', search_block=search,
                                                    replace_block=replacement))

    def test_unread_single_patch_uses_final_full_changed_line_and_no_read_event(self):
        session = self.session('def value():\n    return 1   \n')
        observation = self.patch(session, 'return 1', 'return 3')
        sources = getattr(observation, 'applied_sources', ())
        self.assertEqual(len(sources), 1, 'successful published bytes must produce a trusted source')
        source = sources[0]
        self.assertEqual(source.rows, ((2, '    return 3'),))
        self.assertEqual(source.total_lines, 2)
        self.assertEqual(source.after_sha256, hashlib.sha256((self.root / 'app.py').read_bytes()).hexdigest())
        self.assertEqual(source.before_sha256, hashlib.sha256(b'def value():\n    return 1   \n').hexdigest())
        self.assertEqual(source.origin, 'applied_patch')
        self.assertEqual(observation.read_events, ())
        self.assertEqual(session.file_read_history, {})
        self.assertEqual(session._read_effort.progress_epoch, 1)
        self.assertEqual(session._read_effort.coverage, {})
        serialized = observation.to_dict()['applied_sources'][0]
        self.assertEqual(serialized['rows'], [[2, '    return 3']])
        self.assertNotIn('raw_bytes', json.dumps(serialized))

    def test_multihunk_same_path_uses_original_to_final_ranges_only(self):
        session = self.session()
        observation = session.execute_action(TerminalAction.from_dict({'action_type': 'patch', 'patches': [
            {'path': 'app.py', 'search_block': 'FIRST = 1', 'replace_block': 'FIRST = 10\nEXTRA = 8'},
            {'path': 'app.py', 'search_block': 'FIRST = 10\nEXTRA = 8', 'replace_block': 'FIRST = 3'},
            {'path': 'app.py', 'search_block': 'SECOND = 2', 'replace_block': 'SECOND = 4'},
        ]}))
        sources = getattr(observation, 'applied_sources', ())
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].rows, ((1, 'FIRST = 3'), (2, 'SECOND = 4')))

    def test_new_file_patch_nested_write_capture_is_not_lost(self):
        session = self.session()
        observation = session.execute_action(TerminalAction('patch', path='new.py', search_block='',
                                                            replace_block='CREATED = 1\n'))
        sources = getattr(observation, 'applied_sources', ())
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].rows, ((1, 'CREATED = 1'),))
        self.assertIsNone(sources[0].before_sha256)

    def test_crlf_and_no_final_newline_follow_actual_written_bytes(self):
        session = self.session()
        (self.root / 'app.py').write_bytes(b'FIRST = 1\r\nSECOND = 2\r\n')
        observation = self.patch(session)
        source = getattr(observation, 'applied_sources', ())[0]
        self.assertEqual((self.root / 'app.py').read_bytes(), b'FIRST = 3\r\nSECOND = 2\r\n')
        self.assertEqual(source.rows, ((1, 'FIRST = 3'),))
        observation = session.execute_action(TerminalAction('write_file', path='app.py', content='FIRST = 3\nSECOND = 2'))
        self.assertEqual(observation.applied_sources[0].rows, ((1, 'FIRST = 3'), (2, 'SECOND = 2')))

    def test_deletion_empty_and_oversized_line_never_invent_neighbor_rows(self):
        session = self.session()
        observation = self.patch(session, 'FIRST = 1', '')
        self.assertEqual(getattr(observation, 'applied_sources', ())[0].rows, ())
        self.assertEqual(observation.applied_sources[0].total_lines, 1)
        observation = session.execute_action(TerminalAction('write_file', path='app.py', content=''))
        self.assertEqual(observation.applied_sources[0].rows, ())
        self.assertEqual(observation.applied_sources[0].total_lines, 0)
        line = 'LONG = "' + 'x' * 20000 + '"'
        observation = session.execute_action(TerminalAction('write_file', path='app.py', content=line))
        self.assertEqual(observation.applied_sources[0].rows, ((1, line),))

    def test_failed_atomic_patch_and_hard_rollback_have_no_applied_source(self):
        session = self.session(hard_gate_rollback=True)
        observation = session.execute_action(TerminalAction.from_dict({'action_type': 'patch', 'patches': [
            {'path': 'app.py', 'search_block': 'FIRST = 1', 'replace_block': 'FIRST = 3'},
            {'path': 'app.py', 'search_block': 'MISSING = 4', 'replace_block': 'OTHER = 5'},
        ]}))
        self.assertNotEqual(observation.status, 'ok')
        self.assertEqual(getattr(observation, 'applied_sources', ()), ())
        observation = session.execute_action(TerminalAction('write_file', path='app.py', content='def broken(:\n'))
        self.assertTrue(session.steps[-1].evidence['hard_gate_rollback']['triggered'])
        self.assertEqual(getattr(observation, 'applied_sources', ()), ())
        self.assertEqual(getattr(session.steps[-1].observation, 'applied_sources', ()), ())
        self.assertEqual((self.root / 'app.py').read_text(), 'FIRST = 1\nSECOND = 2\n')

    def test_multifile_sources_are_final_separate_and_do_not_persist_across_actions(self):
        session = self.session()
        (self.root / 'other.py').write_text('OTHER = 1\n')
        observation = session.execute_action(TerminalAction.from_dict({'action_type': 'patch', 'patches': [
            {'path': 'app.py', 'search_block': 'FIRST = 1', 'replace_block': 'FIRST = 3'},
            {'path': 'other.py', 'search_block': 'OTHER = 1', 'replace_block': 'OTHER = 4'},
        ]}))
        self.assertEqual([(source.path, source.rows) for source in observation.applied_sources],
                         [('app.py', ((1, 'FIRST = 3'),)), ('other.py', ((1, 'OTHER = 4'),))])
        observation = self.patch(session, 'SECOND = 2', 'SECOND = 5')
        self.assertEqual([(source.path, source.rows) for source in observation.applied_sources],
                         [('app.py', ((2, 'SECOND = 5'),))])

    def test_nested_capture_is_workspace_bound_and_failed_publish_produces_no_record(self):
        from onecode.kernel.terminal_applied_source import capture_committed_writes
        other = self.root / 'other'
        other.mkdir()
        with capture_committed_writes(self.root) as outer:
            with capture_committed_writes(self.root) as inner, capture_committed_writes(other) as elsewhere:
                PathGuard.write_text(self.root, 'app.py', 'VALUE = 1\n')
                PathGuard.write_text(other, 'outside.py', 'OTHER = 2\n')
            with patch('onecode.kernel.path_guard._publish_staged_text', side_effect=OSError('failed publish')):
                with self.assertRaises(OSError):
                    PathGuard.write_text(self.root, 'uncommitted.py', 'SECRET = 4\n')
        self.assertEqual(set(outer), {'app.py'})
        self.assertEqual(inner, outer)
        self.assertEqual(set(elsewhere), {'outside.py'})
        self.assertFalse((self.root / 'uncommitted.py').exists())

    def test_pure_source_builder_rejects_inconsistent_or_unknown_original_identity(self):
        from onecode.kernel.terminal_applied_source import CommittedWrite, build_applied_sources
        before, after = b'VALUE = 1\n', b'VALUE = 2\n'
        old_hash, new_hash = hashlib.sha256(before).hexdigest(), hashlib.sha256(after).hexdigest()
        changes = {'app.py': {'before_sha256': old_hash, 'after_sha256': new_hash}}
        written = {'app.py': CommittedWrite('app.py', new_hash, after)}
        self.assertTrue(build_applied_sources({'app.py': before}, written, changes, succeeded=True))
        for prior, candidate in [({}, written), ({'app.py': b'WRONG'}, written),
                ({'app.py': before}, {'app.py': CommittedWrite('app.py', '0' * 64, after)})]:
            self.assertEqual(build_applied_sources(prior, candidate, changes, succeeded=True), ())
        self.assertEqual(build_applied_sources({'app.py': before}, written, changes, succeeded=False), ())

    def test_tool_claim_without_writer_and_postwrite_drift_do_not_become_sources(self):
        for publish in (False, True):
            with self.subTest(publish=publish):
                session = self.session()
                def execute(_params, workspace, publish=publish):
                    if publish:
                        PathGuard.write_text(workspace, 'app.py', 'FIRST = 3\n')
                    (workspace / 'app.py').write_text('UNATTRIBUTED = 9\n')
                    return {'status': 'completed', 'sha256': hashlib.sha256(b'UNATTRIBUTED = 9\n').hexdigest()}
                tool = session.tool_registry.get('patch_text')
                with patch.object(type(tool), 'execute', side_effect=execute):
                    observation = self.patch(session)
                self.assertEqual(observation.status, 'ok')
                self.assertEqual(getattr(observation, 'applied_sources', ()), ())

    def test_noop_scope_denial_and_test_tamper_never_seed_sources(self):
        session = self.session()
        self.assertEqual(getattr(self.patch(session, replacement='FIRST = 1'), 'applied_sources', ()), ())
        session = TerminalSession(self.root, 'inspect', execution_scope='read_only')
        self.assertEqual(getattr(self.patch(session), 'applied_sources', ()), ())
        (self.root / 'test_app.py').write_text('VALUE = 1\n')
        observation = session.execute_action(TerminalAction('write_file', path='test_app.py', content='VALUE = 2\n'))
        self.assertEqual(observation.reason, 'preset_test_immutable')
        self.assertEqual(getattr(observation, 'applied_sources', ()), ())

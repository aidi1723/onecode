"""Write payload presence survives parsing, serialization and execution."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, _parse_model_action


class TerminalWritePayloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / 'app.py'
        self.target.write_text('VALUE = 123\n')
        self.original = self.target.read_bytes()
        env = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off'})
        env.start()
        self.addCleanup(env.stop)

    def test_missing_payload_aliases_are_rejected_before_approval_or_disk_effects(self):
        for name in ('write_file', 'write_text', 'create_file'):
            for path in ('app.py', 'new.py'):
                with self.subTest(name=name, path=path):
                    approval = Mock(return_value=True)
                    session = TerminalSession(self.root, 'Write', hard_gate_rollback=True,
                                              execution_approval=approval)
                    action = _parse_model_action(json.dumps({'action_type': name, 'path': path}))
                    observed = session.execute_action(action)
                    self.assertEqual(observed.reason, 'invalid_action')
                    self.assertEqual(observed.changed_paths, ())
                    approval.assert_not_called()
                    self.assertEqual(self.target.read_bytes(), self.original)
                    self.assertFalse((self.root / 'new.py').exists())
                    self.assertEqual(session.hard_gate_rollbacks, [])

    def test_invalid_payload_types_cannot_fall_back_to_another_field(self):
        for value in (None, 0, False, [], {}):
            for field in ('content', 'text'):
                with self.subTest(value=value, field=field):
                    other = 'text' if field == 'content' else 'content'
                    action = TerminalAction.from_dict({'action_type': 'write_file', 'path': 'app.py',
                                                       field: value, other: 'VALUE = 999\n'})
                    self.assertEqual(action.action_type, 'invalid_action')
                    observed = TerminalSession(self.root, 'Write').execute_action(action)
                    self.assertEqual(observed.reason, 'invalid_action')
                    self.assertEqual(self.target.read_bytes(), self.original)

    def test_explicit_empty_payload_roundtrips_and_writes_empty(self):
        for field in ('content', 'text'):
            with self.subTest(field=field):
                self.target.write_bytes(self.original)
                action = TerminalAction.from_dict({'action_type': 'write_file', 'path': 'app.py', field: ''})
                self.assertEqual(action.to_dict().get('content'), '')
                restored = TerminalAction.from_dict(action.to_dict())
                self.assertEqual(restored, action)
                observed = TerminalSession(self.root, 'Empty app').execute_action(restored)
                self.assertEqual(observed.status, 'ok')
                self.assertEqual(self.target.read_bytes(), b'')

    def test_content_empty_wins_over_text_and_patch_replacement_fallbacks(self):
        action = TerminalAction.from_dict({'action_type': 'write_file', 'path': 'app.py',
                                          'content': '', 'text': 'VALUE = 999\n',
                                          'replace_block': 'VALUE = 888\n'})
        self.assertEqual(action.content, '')
        observed = TerminalSession(self.root, 'Empty app').execute_action(action)
        self.assertEqual(observed.status, 'ok')
        self.assertEqual(self.target.read_bytes(), b'')

    def test_direct_action_without_payload_cannot_gain_one_during_revalidation(self):
        action = TerminalAction('write_file', path='app.py')
        observed = TerminalSession(self.root, 'Write').execute_action(action)
        self.assertEqual(observed.reason, 'invalid_action')
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_direct_explicit_empty_action_does_not_use_replace_block(self):
        action = TerminalAction('write_file', path='app.py', content='', replace_block='VALUE = 999\n')
        observed = TerminalSession(self.root, 'Empty app').execute_action(action)
        self.assertEqual(observed.status, 'ok')
        self.assertEqual(self.target.read_bytes(), b'')

    def test_text_alias_preserves_nonempty_content(self):
        action = TerminalAction.from_dict({'action_type': 'write_text', 'path': 'app.py', 'text': 'VALUE = 456\n'})
        observed = TerminalSession(self.root, 'Write').execute_action(action)
        self.assertEqual(observed.status, 'ok')
        self.assertEqual(self.target.read_text(), 'VALUE = 456\n')


if __name__ == '__main__':
    unittest.main()

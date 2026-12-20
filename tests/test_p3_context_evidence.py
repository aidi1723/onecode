"""Planning metadata records final residency without granting delivery authority."""
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, _complete_planned_turn
from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot


class ContextEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'app.py').write_text('PRIVATE_BODY = 123\nKEEP = 2\nTAIL = 3\n')
        with patch.dict(os.environ, {'ONECODE_CONTEXT_PIN_BYTES': '4096'}):
            self.session = TerminalSession(self.root, 'inspect', max_turns=10)
        self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=1))

    def test_final_capacity_controls_metadata_and_frozen_policy(self):
        with patch.dict(os.environ, {'ONECODE_CONTEXT_PIN_BYTES': '0'}):
            snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        full = render_prompt_snapshot(snapshot, 15500, True, 'full')
        zero = render_prompt_snapshot(snapshot, 0, False, 'shrink_l1')
        data = json.loads(full.context_evidence_json)
        small = json.loads(zero.context_evidence_json)
        self.assertEqual(data['dependencies']['policy']['pin_cap_bytes'], 4096)
        self.assertEqual(data['dependencies']['dependencies'][0]['visible_ranges'], [[1, 1]])
        self.assertEqual(small['dependencies']['dependencies'][0]['missing_ranges'], [[1, 1]])
        self.assertEqual(small['dependencies']['dependencies'][0]['visible_ranges'], [])
        self.assertEqual(data['working_set']['view_count'], 0)
        self.assertNotIn('PRIVATE_BODY', full.context_evidence_json)
        self.assertNotIn('confirmed', full.context_evidence_json)
        self.assertFalse(self.session.file_read_history['app.py']['lines'])

    def test_metadata_binds_plan_hash_without_changing_prompt_or_leaking_mutation(self):
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        view = render_prompt_snapshot(snapshot, 15500, False, 'no_aux')
        changed = replace(view, context_evidence_json='{}')
        self.assertEqual(view.serialize(), changed.serialize())
        self.assertEqual(view.prompt_sha256, changed.prompt_sha256)
        self.assertNotEqual(view.plan_sha256, changed.plan_sha256)
        decoded = json.loads(view.context_evidence_json)
        decoded['dependencies'].clear()
        self.assertTrue(json.loads(view.context_evidence_json)['dependencies'])

    def test_no_send_failure_records_candidate_never_confirmation(self):
        class NoSend:
            def complete(self, prompt):
                raise ValueError('controlled no send')
        prompt, _, error = _complete_planned_turn(NoSend(), self.session)
        self.assertIsInstance(error, ValueError)
        facts = self.session._request_planning
        self.assertEqual(facts['context_evidence_status'], 'admitted_candidate')
        self.assertEqual(facts['context_evidence'], json.loads(self.session._last_view_plan.context_evidence_json))
        self.assertEqual(prompt, self.session._last_view_plan.serialize())
        self.assertIsNone(self.session._last_prompt_delivery_receipt)
        self.assertFalse(self.session.file_read_history['app.py']['lines'])

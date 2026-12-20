"""Composition checks across source, required obligations and frozen prompt views."""
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider
from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep, _complete_planned_turn
from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
from onecode.kernel.terminal_prompt_projection import _verified_projected_read_lines
from onecode.kernel.terminal_semantic_view import capture_semantic_view, render_semantic_view


class P2IntegrationReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'app.py').write_text('VALUE = 1\n')
        self.session = TerminalSession(self.root, 'inspect', max_turns=30)

    def test_withheld_read_body_cannot_bypass_zero_capacity_as_obligation_diagnostic(self):
        payload = 'SHOULD_STAY_WITHHELD = 1'
        version = hashlib.sha256((payload + '\n').encode()).hexdigest()
        event = {'path': 'app.py', 'content_sha256': version, 'start_line': 1, 'end_line': 1,
                 'projection_eligible': False, 'kind': 'projection_limited'}
        observation = TerminalObservation('read_file', 'error', reason='repeated_read',
            output=f'## app.py (lines 1-1 of 1)\n   1 | {payload}',
            stderr='Requested range was withheld by the read gate.', read_events=(event,))
        self.session.steps = [TerminalStep(1, TerminalAction('read_file', path='app.py'), observation)]
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        view = render_prompt_snapshot(snapshot, 0, False, 'shrink_l1')
        self.assertFalse(view.visible)
        self.assertIn('Requested range was withheld', view.serialize())
        self.assertNotIn(payload, view.serialize(), 'source output cannot escape source admission in an obligation')

    def test_required_out_of_window_diagnostic_keeps_traceback_and_identity(self):
        failure = TerminalStep(1, TerminalAction('command', command=('python', '-c', 'assert x')),
            TerminalObservation('command', 'error', exit_code=1,
                stderr='Traceback (most recent call last):\n  File "app.py", line 12, in check\nAssertionError: mismatch',
                changed_paths=(), environment_id='host-test'))
        later = [TerminalStep(index, TerminalAction('locate_symbol', path='unknown'),
                    TerminalObservation('locate_symbol', 'ok', output='No symbol found.')) for index in range(2, 11)]
        self.session.steps = [failure, *later]
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        for auxiliary in (True, False):
            view = render_prompt_snapshot(snapshot, 0, auxiliary, 'shrink_l1')
            self.assertIn('File "app.py", line 12', view.serialize())
            self.assertIn('host-test', view.serialize())
            self.assertIn('AssertionError: mismatch', view.serialize())
            self.assertEqual(view.serialize().count('AssertionError: mismatch'), 1)

    def test_frozen_snapshot_rows_match_final_receipt_after_no_send_failure(self):
        self.session.execute_action(TerminalAction('read_file', path='app.py'))
        original_steps = deepcopy(self.session.steps)
        provider = OpenAIChatCompletionsProvider('unused')
        with model_budget_scope(ModelRuntimeBudget(max_total_tokens=50000)), \
                patch.object(provider, 'complete_prepared', side_effect=ValueError('controlled no send')):
            prompt, _, error = _complete_planned_turn(provider, self.session)
        self.assertIsInstance(error, ValueError)
        view = self.session._last_view_plan
        self.assertEqual(view.serialize(), prompt)
        actual = _verified_projected_read_lines(self.session.steps, dict(view.source_slots))
        planned = {(path, version): set(lines) for path, version, lines in view.visible}
        self.assertEqual(actual, planned)
        self.assertEqual(self.session.steps, original_steps)
        self.assertFalse(self.session.file_read_history['app.py']['lines'])

    def test_opt_in_semantic_summary_survives_live_snapshot_migration(self):
        from onecode.kernel.terminal_prompt_projection import commit_prompt_delivery
        (self.root / 'app.py').write_text('def observed(x: int) -> int:\n    return x\n')
        self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=2))
        self.assertTrue(commit_prompt_delivery(self.session, self.session.render_turn_prompt(include_fault_hints=False)))
        with patch.dict('os.environ', {'ONECODE_SEMANTIC_SUMMARY': '1'}):
            snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        output = render_prompt_snapshot(snapshot, 0, True, 'full').serialize()
        self.assertIn('Versioned syntax', output)
        self.assertIn('def observed', output)
        self.assertNotIn('Versioned syntax', render_prompt_snapshot(snapshot, 0, False, 'shrink_l1').serialize())


class P2SemanticViewBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict('os.environ', {'ONECODE_SEMANTIC_SUMMARY': '1',
                                               'ONECODE_SEMANTIC_SUMMARY_MAX_CHARS': '3000'})
        environment.start()
        self.addCleanup(environment.stop)

    def session(self, source, confirmed=None):
        (self.root / 'source.py').write_text(source, encoding='utf-8')
        lines = set(range(1, len(source.splitlines()) + 1)) if confirmed is None else set(confirmed)
        return SimpleNamespace(workspace=self.root, file_read_history={
            'source.py': {'version': hashlib.sha256(source.encode()).hexdigest(), 'lines': lines, 'delivered': True}})

    def test_capture_is_state_neutral_and_render_is_immutable_after_file_and_env_change(self):
        session = self.session('def known(x):\n    return x\n')
        before = deepcopy(session.__dict__)
        snapshot = capture_semantic_view(session)
        self.assertEqual(session.__dict__, before)
        (self.root / 'source.py').write_text('def changed(secret):\n    return secret\n')
        with patch.dict('os.environ', {'ONECODE_SEMANTIC_SUMMARY': '0'}), patch(
                'onecode.kernel.terminal_semantic_view.summarize_source', side_effect=AssertionError('render I/O')):
            output = render_semantic_view(snapshot, ())
        self.assertIn('def known(x):', output)
        self.assertNotIn('changed', output)
        self.assertNotIn('known', render_semantic_view(capture_semantic_view(session), ()))

    def test_capture_does_not_expose_unconfirmed_multiline_signature_or_parent(self):
        cases = [('def known(\n    secret="hidden",\n):\n    return secret\n', {1}),
                 ('class HiddenParent:\n    def child(self):\n        pass\n', {2, 3})]
        for source, lines in cases:
            with self.subTest(source=source):
                session = self.session(source, lines)
                self.assertEqual(render_semantic_view(capture_semantic_view(session), ()), '')
        session = self.session('def known(x):\n    return x\n\ndef secret():\n    pass\n', {1, 2})
        output = render_semantic_view(capture_semantic_view(session), ())
        self.assertIn('def known(x)', output)
        self.assertNotIn('secret', output)

    def test_current_visible_signature_suppresses_hint_even_when_body_is_omitted(self):
        source = 'def known(\n    x: int,\n) -> int:\n    return x\n'
        snapshot = capture_semantic_view(self.session(source))
        prefix = '## source.py (lines 1-4 of 4)\n   1 | def known(\n   2 |     x: int,\n'
        self.assertIn('def known', render_semantic_view(snapshot, ((0, prefix),)))
        completed = prefix + '   3 | ) -> int:\n[... omitted]'
        self.assertEqual(render_semantic_view(snapshot, ((0, completed),)), '')

    def test_capture_opt_out_empty_budget_and_unconfirmed_reads_perform_no_source_io(self):
        session = self.session('def known():\n    pass\n')
        configurations = [{'ONECODE_SEMANTIC_SUMMARY': '0'}, {'ONECODE_SEMANTIC_SUMMARY_MAX_CHARS': '-1'}]
        for config in configurations:
            with self.subTest(config=config), patch.dict('os.environ', config), patch(
                    'onecode.kernel.terminal_semantic_view.summarize_source', side_effect=AssertionError('unexpected I/O')):
                self.assertEqual(render_semantic_view(capture_semantic_view(session), ()), '')
        session.file_read_history['source.py']['delivered'] = False
        with patch('onecode.kernel.terminal_semantic_view.summarize_source', side_effect=AssertionError('unconfirmed I/O')):
            self.assertEqual(render_semantic_view(capture_semantic_view(session), ()), '')

    def test_summary_budget_clamp_and_last_sixteen_file_boundary(self):
        session = self.session('\n'.join(f'def f{i}(a):\n    return a' for i in range(100)))
        for config, limit in [('1000000', 3000), ('invalid', 3000), ('500', 500), ('0', 0)]:
            with self.subTest(config=config), patch.dict('os.environ', {'ONECODE_SEMANTIC_SUMMARY_MAX_CHARS': config}):
                output = render_semantic_view(capture_semantic_view(session), ())
                self.assertLessEqual(len(output), limit)
        for index in range(16):
            session.file_read_history[f'missing_{index}.py'] = deepcopy(session.file_read_history['source.py'])
        self.assertEqual(render_semantic_view(capture_semantic_view(session), ()), '')

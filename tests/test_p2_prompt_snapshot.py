"""A captured turn is a pure view input, never a delivery or a fresh disk read."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, TerminalStep, TerminalObservation


class PromptSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'app.py').write_text('VALUE = 1\n')
        self.session = TerminalSession(self.root, 'Inspect current implementation', max_turns=20)
        self.session.execute_action(TerminalAction('read_file', path='app.py'))

    def test_snapshot_render_is_pure_and_does_not_observe_later_file_change(self):
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
        snap = capture_prompt_snapshot(self.session, include_fault_hints=False)
        before = deepcopy((self.session.steps, self.session.file_read_history, self.session.rule_telemetry))
        (self.root / 'app.py').write_text('VALUE = 2\n')
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('render disk read')), \
                patch.object(Path, 'read_text', side_effect=AssertionError('render disk read')), \
                patch('subprocess.run', side_effect=AssertionError('render subprocess')):
            first = render_prompt_snapshot(snap, 15500, True, 'full')
            second = render_prompt_snapshot(snap, 439, False, 'shrink_l1')
            self.assertEqual(first.serialize(), render_prompt_snapshot(snap, 15500, True, 'full').serialize())
        self.assertIn('VALUE = 1', first.serialize())
        self.assertNotIn('VALUE = 2', second.serialize())
        self.assertEqual(before, (self.session.steps, self.session.file_read_history, self.session.rule_telemetry))
        self.assertFalse(self.session.file_read_history['app.py']['lines'])

    def test_every_suffix_is_in_view_plan_and_render_has_no_receipt_side_effect(self):
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
        from onecode.kernel.model_budget import model_budget_scope, ModelRuntimeBudget
        with model_budget_scope(ModelRuntimeBudget(max_total_tokens=10000)):
            snap = capture_prompt_snapshot(self.session, include_fault_hints=False)
        pending = self.session._pending_prompt_receipt if hasattr(self.session, '_pending_prompt_receipt') else None
        view = render_prompt_snapshot(snap, 0, False, 'shrink_l1')
        self.assertIn('Model resource budget', view.serialize())
        self.assertIn('Read view reduced', view.serialize())
        self.assertEqual(view.serialize(), '\n'.join(block.text for block in view.blocks))
        self.assertIs(getattr(self.session, '_pending_prompt_receipt', None), pending)

    def test_pressure_removes_auxiliary_but_preserves_real_failures_and_scope(self):
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
        self.session.steps.append(TerminalStep(2, TerminalAction('patch', path='app.py'),
            TerminalObservation('patch', 'ok', output='Cross-Module Coupling Alert: ' + 'advice ' * 200)))
        with patch('onecode.kernel.terminal_loop._build_code_contract_checklist', return_value='static-optional ' * 200):
            snap = capture_prompt_snapshot(self.session, include_fault_hints=False)
        full = render_prompt_snapshot(snap, 15500, True, 'full').serialize()
        compact = render_prompt_snapshot(snap, 15500, False, 'no_aux').serialize()
        self.assertIn('static-optional', full)
        self.assertNotIn('static-optional', compact)
        self.assertNotIn('Cross-Module Coupling Alert', compact)
        self.assertIn('strictly immutable', compact)
        self.assertIn('Action=patch', compact)

    def test_unresolved_diagnostic_survives_window_once_with_complete_identity(self):
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
        failed = TerminalStep(2, TerminalAction('command', command=('python', '-c', 'assert False')),
            TerminalObservation('command', 'error', exit_code=1,
                stderr='Traceback (most recent call last):\n  File "app.py", line 81, in run\nAssertionError: unmet contract',
                environment_id='host-fixture'))
        self.session.steps.append(failed)
        for index in range(3, 13):
            self.session.steps.append(TerminalStep(index, TerminalAction('locate_symbol', path='other'),
                TerminalObservation('locate_symbol', 'ok', output='No symbol')))
        snap = capture_prompt_snapshot(self.session, include_fault_hints=False)
        for auxiliary in (True, False):
            view = render_prompt_snapshot(snap, 439, auxiliary, 'shrink_l1')
            self.assertIn('File "app.py", line 81', view.serialize())
            self.assertIn('unmet contract', view.serialize())
            self.assertEqual(view.serialize().count('host-fixture'), 1)

    def test_source_levels_preserve_slot_bytes_and_distinguish_focus_from_related_rows(self):
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
        (self.root / 'other.py').write_text('OTHER = 2\n')
        self.session.execute_action(TerminalAction('read_file', path='other.py'))
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        view = render_prompt_snapshot(snapshot, 15500, True, 'full')
        source = [block for block in view.blocks if block.key.startswith('source:')]
        self.assertTrue(any(block.level == 1 and 'OTHER = 2' in block.text for block in source))
        self.assertTrue(any(block.level == 2 and 'VALUE = 1' in block.text for block in source))
        for slot, text in view.source_slots:
            pieces = [block.text for block in source if block.key.startswith(f'source:{slot}:')]
            self.assertEqual('\n'.join(pieces), text)

    def test_failure_identities_in_distinct_environments_survive_pressure(self):
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
        for index, environment in enumerate(('host-identity', 'sandbox-identity'), 2):
            self.session.steps.append(TerminalStep(index,
                TerminalAction('command', command=('python', '-c', 'assert False')),
                TerminalObservation('command', 'error', exit_code=1, stderr='AssertionError',
                                    environment_id=environment)))
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        view = render_prompt_snapshot(snapshot, 0, False, 'shrink_l1')
        canonical = [block for block in view.blocks if block.key.startswith('obligation:')]
        self.assertEqual(len(canonical), 2)
        self.assertEqual(len({block.key for block in canonical}), 2)
        self.assertTrue(all(block.level == 0 for block in canonical))
        for environment in ('host-identity', 'sandbox-identity'):
            self.assertEqual(view.serialize().count(environment), 1)

    def test_historical_baseline_carries_full_identity_without_current_acceptance(self):
        import json
        import sys
        from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
        from onecode.kernel.verification_evidence import run_verified_unittest
        from onecode.kernel.verifier import VerifierSpec
        (self.root / 'tests').mkdir()
        (self.root / 'tests/test_app.py').write_text(
            'import unittest, app\nclass T(unittest.TestCase):\n'
            '    def test_value(self): self.assertEqual(app.VALUE, 2)\n')
        command = (sys.executable, '-m', 'unittest', 'discover', '-s', 'tests')
        evidence = tempfile.TemporaryDirectory()
        self.addCleanup(evidence.cleanup)
        baseline = run_verified_unittest(self.root, command, evidence_path=Path(evidence.name) / 'baseline.json')
        session = TerminalSession(self.root, 'Fix app', verifier_spec=VerifierSpec('target', list(command), '.', 10000),
                                  baseline_verification=baseline)
        self.assertEqual(session.baseline_handoff['status'], 'validated_historical')
        snapshot = capture_prompt_snapshot(session, include_fault_hints=False)
        view = render_prompt_snapshot(snapshot, 0, False, 'shrink_l1')
        block = next(block for block in view.blocks if block.key == 'historical_baseline')
        facts = json.loads(block.text.split(': ', 1)[1])
        self.assertEqual(facts['identity']['source_hashes'], dict(baseline.source_hashes))
        self.assertEqual(facts['identity']['test_hashes'], dict(baseline.test_hashes))
        self.assertEqual(facts['identity']['selection'], list(baseline.selection))
        self.assertEqual(facts['identity']['environment'], baseline.environment_id)
        self.assertFalse(facts['current_acceptance'])
        self.assertFalse(session.target_verification_passed())

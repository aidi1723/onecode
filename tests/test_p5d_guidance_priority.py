"""Advice composition must not prescribe read-first and immediate repair together."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
from onecode.kernel.terminal_prompt_projection import _status_directive, _status_directive_pre_edit
from tests.test_batch1_failure_identity import command_step, run_record
from tests.test_p5c_read_convergence_guidance import _read_step


class GuidancePriorityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'app.py').write_text('VALUE = 2\n')
        (self.root / 'tests').mkdir()
        (self.root / 'tests/test_app.py').write_text('assert True\n')

    def post_failure_steps(self, reads):
        steps = [TerminalStep(1, TerminalAction('patch', path='app.py'),
            TerminalObservation('patch', 'ok', changed_paths=('app.py',))),
            command_step(run_record(ids=('test_app.T.failure',)), 2)]
        steps.extend(_read_step(turn, path='app.py', start_line=1, end_line=90)
                     for turn in range(3, 3 + reads))
        return steps

    def directive(self, steps, remaining):
        return _status_directive(steps, self.root,
            max_turns=None if remaining is None else len(steps) + remaining,
            current_modified_paths=('app.py',))

    def test_final_and_late_failure_repairs_do_not_also_require_a_fresh_read(self):
        for remaining in (1, 2, 3):
            with self.subTest(remaining=remaining):
                steps = self.post_failure_steps(1)
                before = deepcopy(steps)
                text = self.directive(steps, remaining)
                self.assertIn('remains unresolved', text)
                self.assertNotIn('Inspect ONE target file', text)
                if remaining == 1:
                    self.assertIn('Do not spend the final turn re-reading', text)
                    self.assertIn("Submit 'finish'", text)
                    self.assertIn('incomplete/unverified', text)
                    self.assertNotIn("'patch'", text)
                else:
                    self.assertIn("verification with 'command'", text)
                    self.assertIn("then submit 'finish'", text)
                    if remaining == 3:
                        self.assertIn('reserve two actions', text)
                    else:
                        self.assertNotIn("'patch'", text)
                self.assertEqual(steps, before)

    def test_repeated_read_convergence_wins_even_without_a_finite_turn_limit(self):
        for remaining in (None, 12, 3, 1):
            with self.subTest(remaining=remaining):
                text = self.directive(self.post_failure_steps(2), remaining)
                self.assertNotIn('Inspect ONE target file', text)
                self.assertIn('re-reading', text)
                self.assertIn("'finish'" if remaining == 1 else "'patch'", text)

    def test_early_failure_inspection_still_allows_local_read_guidance(self):
        for remaining in (None, 4, 12):
            with self.subTest(remaining=remaining):
                text = self.directive(self.post_failure_steps(1), remaining)
                self.assertIn('Inspect ONE target file in a <=32-line slice', text)
                self.assertNotIn('Stop re-reading', text)

    def test_pre_edit_action_required_does_not_send_model_back_to_read_first(self):
        steps = [command_step(run_record(ids=('test_app.T.failure',)), 1)]
        steps.extend(_read_step(i, path='app.py', start_line=1, end_line=90)
                     for i in range(2, 5))
        for remaining in (None, 12, 3, 1):
            with self.subTest(remaining=remaining):
                text = _status_directive_pre_edit(steps, self.root, pending_targets=('app.py',),
                    max_turns=None if remaining is None else len(steps) + remaining)
                self.assertIn('ACTION REQUIRED', text)
                self.assertIn('patch its current implementation lines', text)
                self.assertNotIn('Inspect ONE target file', text)

    def test_pre_edit_evidence_collection_and_missing_contract_keep_their_scope(self):
        initial = [command_step(run_record(ids=('test_app.T.failure',)), 1),
                   _read_step(2, path='app.py', start_line=1, end_line=90)]
        text = _status_directive_pre_edit(initial, self.root, pending_targets=(), max_turns=15)
        self.assertIn('Inspect ONE target file', text)
        no_contract = [_read_step(i, path='app.py', start_line=1, end_line=90) for i in range(1, 5)]
        text = _status_directive_pre_edit(no_contract, self.root, pending_targets=(), max_turns=5)
        self.assertIn('read the workspace test contract', text)
        self.assertNotIn('ACTION REQUIRED', text)

    def test_verified_finish_and_read_only_remain_authoritative(self):
        steps = self.post_failure_steps(2)
        verified = _status_directive(steps, self.root, max_turns=5,
            current_modified_paths=('app.py',), verification_current=True)
        self.assertIn("Submit 'finish' NOW", verified)
        self.assertNotIn('Inspect ONE target file', verified)
        readonly = _status_directive(steps, self.root, max_turns=5, execution_scope='read_only')
        self.assertIn("Submit 'finish'", readonly)
        self.assertIn('Do not modify files', readonly)
        self.assertNotIn("apply a targeted 'patch'", readonly)

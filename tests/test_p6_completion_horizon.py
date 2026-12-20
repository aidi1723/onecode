"""Closure advice reserves explicit finish without changing actions or acceptance."""
from copy import deepcopy
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep
from onecode.kernel.terminal_prompt_projection import _status_directive
from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
from onecode.kernel.terminal_restoration_view import RegressionView, RestorationView
from tests.test_batch1_failure_identity import command_step, run_record
from tests.test_p5c_read_convergence_guidance import _read_step


class CompletionHorizonTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'app.py').write_text('VALUE = 2\n')
        (self.root / 'tests').mkdir()
        (self.root / 'tests/test_app.py').write_text('assert True\n')
        environment = patch.dict(os.environ, {'ONECODE_GOVERNANCE_MODE': 'off', 'ONECODE_ADAPTIVE_TURN_BUDGET': '0'})
        environment.start()
        self.addCleanup(environment.stop)

    def failure_steps(self):
        return [TerminalStep(1, TerminalAction('patch', path='app.py'),
                    TerminalObservation('patch', 'ok', changed_paths=('app.py',))),
                command_step(run_record(ids=('test_app.failure',)), 2),
                _read_step(3, path='app.py', start_line=1, end_line=40)]

    def directive(self, steps=None, remaining=1, **kwargs):
        steps = self.failure_steps() if steps is None else steps
        return _status_directive(steps, self.root, max_turns=len(steps) + remaining,
                                 current_modified_paths=('app.py',), **kwargs)

    def test_final_failure_preserves_diagnostic_but_does_not_prescribe_unconsumable_actions(self):
        steps = self.failure_steps()
        before = deepcopy(steps)
        text = self.directive(steps)
        self.assertIn('FINAL TURN', text)
        self.assertIn('exited with code 1', text)
        self.assertIn("Submit 'finish'", text)
        self.assertIn('incomplete', text)
        self.assertIn('no subsequent model turn', text)
        self.assertNotIn("apply your targeted 'patch' now", text)
        self.assertNotIn('Then run verification', text)
        self.assertEqual(steps, before)

    def test_two_turns_reserve_verification_and_explicit_finish(self):
        text = self.directive(remaining=2)
        self.assertIn("verification with 'command'", text)
        self.assertIn("then submit 'finish'", text)
        self.assertIn('two actions', text)
        self.assertNotIn("apply a targeted 'patch' now", text)
        self.assertNotIn('reserve at least 1 turn', text)

    def test_three_turns_reserve_both_verification_and_finish_after_repair(self):
        text = self.directive(remaining=3)
        self.assertIn("'patch'", text)
        self.assertIn('reserve two actions', text)
        self.assertIn("verification with 'command'", text)
        self.assertIn("then submit 'finish'", text)

    def test_explicit_verifiers_have_a_distinct_two_action_path(self):
        text = self.directive(remaining=2, finish_runs_verifiers=True)
        self.assertIn("'patch'", text)
        self.assertIn("then submit 'finish' to execute all declared acceptance verifiers", text)
        self.assertNotIn("verification with 'command'", text)
        final = self.directive(finish_runs_verifiers=True)
        self.assertIn("Submit 'finish' to execute all declared acceptance verifiers", final)
        self.assertIn('failure keeps', final)

    def test_missing_contract_on_final_turn_does_not_request_another_read(self):
        steps = [_read_step(i, path='app.py') for i in range(1, 5)]
        text = self.directive(steps)
        self.assertIn('test-contract evidence', text.lower())
        self.assertIn("Submit 'finish'", text)
        self.assertNotIn('read the workspace test contract', text)

    def test_zero_collection_and_unavailable_runner_facts_survive_final_guidance(self):
        for code, stderr, runner in ((5, 'no tests ran', 'pytest'),
                                     (1, 'No module named pytest', 'pytest')):
            with self.subTest(stderr=stderr):
                step = TerminalStep(1, TerminalAction('command', command=('python3', '-m', runner)),
                    TerminalObservation('command', 'error', exit_code=code, stderr=stderr,
                        logical_command=('python3', '-m', runner),
                        executed_command=('python3', '-m', runner), command_attempted=True))
                text = self.directive([step], unavailable_runners={'pytest'} if code == 1 else set())
                self.assertIn('zero collection' if code == 5 else 'unavailable', text.lower())
                self.assertIn("Submit 'finish'", text)
                self.assertNotIn("apply a targeted 'patch'", text)

    def test_read_only_sandbox_and_absent_target_keep_their_limits(self):
        readonly = self.directive(execution_scope='read_only')
        self.assertIn('Do not modify files or run execution commands', readonly)
        self.assertIn("Submit 'finish'", readonly)
        self.assertNotIn("'patch'", readonly)
        denied = TerminalStep(1, TerminalAction('command', command=('python3', '-m', 'unittest')),
            TerminalObservation('command', 'blocked', reason='sandbox_required', stderr='sandbox_required'))
        sandbox = self.directive([denied], sandbox_denied=True)
        self.assertIn('no sandbox', sandbox)
        self.assertIn('unverified', sandbox)
        absent = self.directive(target_declared=False)
        self.assertIn('No acceptance target was declared', absent)
        self.assertIn('unverified', absent)

    def test_read_only_inspection_remains_available_before_final_turn(self):
        for remaining in (2, 3):
            text = self.directive(remaining=remaining, execution_scope='read_only')
            self.assertIn('Continue read-only inspection', text)
            self.assertIn('Do not modify files or run execution commands', text)

    def test_resolved_historical_sandbox_denial_does_not_disable_current_verification(self):
        denied = TerminalStep(2, TerminalAction('command', command=('python3', '-m', 'unittest')),
            TerminalObservation('command', 'blocked', reason='sandbox_required', stderr='sandbox_required'))
        success = command_step(run_record(passed=True), 3)
        steps = [self.failure_steps()[0], denied, success]
        text = self.directive(steps, remaining=2, sandbox_denied=True)
        self.assertNotIn('no sandbox', text)
        self.assertNotIn('do not retry commands', text.lower())
        self.assertIn("verification with 'command'", text)

    def test_restored_revision_gets_reverification_before_more_repair(self):
        view = RestorationView((RegressionView('selection', 'command=original cwd=. environment=host',
            ('test_app.lost',), (), observed_revision='a' * 64, restored_revision='b' * 64,
            current_relation='restored', restoration_index=0),))
        for remaining in (2, 3):
            for explicit, target in ((False, True), (True, True), (False, False)):
                with self.subTest(remaining=remaining, explicit=explicit, target=target):
                    text = self.directive([_read_step(1, path='app.py')], remaining=remaining,
                        restoration_view=view, finish_runs_verifiers=explicit, target_declared=target)
                    self.assertIn('same selection', text)
                    self.assertNotIn("apply one 'patch'", text)
                    self.assertIn("Submit 'finish' to execute" if explicit else "verification with 'command'", text)

    def test_restoration_status_is_bounded_while_full_identity_stays_in_regression_block(self):
        lengths = []
        for count in (1, 150):
            row = RegressionView('selection', 'command=' + 'long-argument ' * count,
                tuple(f'test_app.lost_{i}' for i in range(count)), (),
                observed_revision='a' * 64, restored_revision='b' * 64,
                current_relation='restored', restoration_index=0)
            text = self.directive([_read_step(1, path='app.py')], restoration_view=RestorationView((row,)))
            lengths.append(len(text))
            self.assertIn('regression', text.lower())
            self.assertNotIn('long-argument', text)
        self.assertLess(lengths[1] - lengths[0], 40)

    def test_current_approval_denial_remains_visible_and_does_not_create_permission(self):
        blocked = TerminalStep(1, TerminalAction('patch', path='app.py'),
            TerminalObservation('patch', 'blocked', reason='approval_denied', stderr='Approval denied.'))
        text = self.directive([blocked], remaining=3)
        self.assertIn('approval_denied', text)
        self.assertIn('permissions', text)

    def test_fresh_three_turn_task_without_declared_target_can_make_a_limited_repair(self):
        text = self.directive([], remaining=3, target_declared=False)
        self.assertIn('No acceptance target was declared', text)
        self.assertIn("'patch'", text)
        self.assertIn('limited', text)
        self.assertIn("then submit 'finish'", text)
        self.assertIn('unverified', text)

    def test_current_verified_target_still_has_immediate_finish_priority(self):
        text = self.directive(verification_current=True)
        self.assertIn("Current-version target verification passed. Submit 'finish' NOW", text)
        self.assertNotIn('incomplete', text)

    def test_restoration_identity_and_newer_failure_survive_final_guidance(self):
        view = RestorationView((RegressionView('selection', 'command=original cwd=. environment=host',
            ('test_app.lost',), (), observed_revision='a' * 64, restored_revision='b' * 64,
            current_relation='restored', restoration_index=0),))
        for current_failure in (False, True):
            steps = [_read_step(1, path='app.py')]
            if current_failure:
                steps.append(command_step(run_record(ids=('test_app.current_failure',)), 2))
            text = self.directive(steps, restoration_view=view)
            self.assertIn('Current inputs match the restored candidate', text)
            self.assertIn('not yet reverified', text)
            self.assertIn('same selection, cwd and environment', text)
            self.assertIn('regression', text.lower())
            self.assertIn("Submit 'finish'", text)
            self.assertNotIn('Re-run the original verification command', text)
            if current_failure:
                self.assertIn('exited with code 1', text)

    def test_four_or_more_turns_keep_existing_inspection_guidance(self):
        text = self.directive(remaining=4)
        self.assertIn('Inspect ONE target file in a <=32-line slice', text)
        self.assertNotIn('Closure horizon', text)

    def test_final_guidance_survives_all_render_stages_and_cannot_grant_acceptance(self):
        session = TerminalSession(self.root, 'Repair VALUE', max_turns=4, auto_approved_for_eval=True)
        session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 2', replace_block='VALUE = 3'))
        session.steps.extend(self.failure_steps()[1:])
        snapshot = capture_prompt_snapshot(session, include_fault_hints=False)
        before = deepcopy((session.steps, session.max_turns, session._evidence_state))
        for capacity, auxiliary, stage in ((15500, True, 'full'), (15500, False, 'no_aux'), (0, False, 'shrink_l1')):
            view = render_prompt_snapshot(snapshot, capacity, auxiliary, stage)
            status = next(block for block in view.blocks if block.key == 'status')
            self.assertEqual(status.level, 0)
            self.assertIn('no subsequent model turn', status.text)
            self.assertIn('test_app.failure', view.serialize())
        self.assertEqual((session.steps, session.max_turns, session._evidence_state), before)
        self.assertFalse(session.is_finished)
        self.assertFalse(session.goal_acceptance_passed())
        result = session.execute_action(TerminalAction('finish', explanation='Incomplete; target still fails.'))
        self.assertEqual(result.reason, 'failing_verification_tests')
        self.assertFalse(session.is_finished)


if __name__ == '__main__':
    unittest.main()

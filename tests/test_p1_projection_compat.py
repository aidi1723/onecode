"""P1 provenance guarantees retained after the P2 compatibility bridge removal."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider, ModelRequestAdmissionError
from onecode.kernel.terminal_request_planning import plan_terminal_view
from onecode.kernel.terminal_view_plan import ContextBlock, ViewPlan
from onecode.kernel import terminal_prompt_projection as projection
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession, _complete_planned_turn
from tests.test_read_modification_provenance import read, mutation, command, digest


class CompatibilityTests(unittest.TestCase):
    def test_correct_body_still_requires_complete_admission(self):
        provider = OpenAIChatCompletionsProvider('unused')
        budget = ModelRuntimeBudget(max_total_tokens=900)
        def render(capacity, auxiliary, stage):
            return ViewPlan('revision', 'policy', (ContextBlock('required', 0, 'fact' * 1000),), capacity, stage=stage)
        with model_budget_scope(budget):
            with self.assertRaises(ModelRequestAdmissionError):
                plan_terminal_view(provider, render, focus_capacity=0, minimum_focus_capacity=0)
        self.assertEqual(budget.requests, 0)

    def test_fixed_capacity_all_valid_lines_preserved_across_notice_corrections(self):
        before = "OLD = 1\n"
        after = ''.join(f'VALUE_{n} = {n}  # ' + 'x' * 32 + '\n' for n in range(35))
        steps = [read(1, before), mutation(2, before, after), command(3), read(4, after),
                 read(5, 'OTHER = 1\n' * 45, path='other.py')]
        saved = deepcopy(steps)
        previous = {}
        for capacity in range(0, 2401):
            kwargs = dict(current_versions={'app.py': digest(after)}, global_budget_chars=capacity)
            new = projection._build_merged_read_projection(steps, **kwargs)
            visible = projection._verified_projected_read_lines(steps, new)
            for identity, lines in previous.items():
                self.assertLessEqual(lines, visible.get(identity, set()), capacity)
            previous = visible
            self.assertLessEqual(sum(map(len, new.values())), capacity)
        self.assertEqual(steps, saved)

    def test_actual_planned_turn_never_sends_cost_prose_or_confirms_failed_transport(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'app.py').write_text('VALUE = 1\n')
            session = TerminalSession(root, 'inspect', max_turns=20)
            session.execute_action(TerminalAction('read_file', path='app.py'))
            # Real immutable steps with a measured patch, then a nonmutating read.
            session.steps = [read(1, 'VALUE = 1\n'), mutation(2, 'VALUE = 1\n', 'VALUE = 2\n'),
                             command(3), read(4, 'VALUE = 2\n')]
            (root / 'app.py').write_text('VALUE = 2\n')
            provider = OpenAIChatCompletionsProvider('unused')
            captured = []
            def fail(request):
                captured.append(str(request.body))
                raise ValueError('controlled no-send failure')
            with model_budget_scope(ModelRuntimeBudget(max_total_tokens=50000)), \
                    patch.object(provider, 'complete_prepared', side_effect=fail):
                prompt, result, error = _complete_planned_turn(provider, session)
            self.assertIsNone(result)
            self.assertIsInstance(error, ValueError)
            self.assertIn('modification at Turn 2;', prompt)
            self.assertNotIn('modification at Turn 4', prompt)
            self.assertNotIn("re-read 'app.py'", prompt)
            self.assertEqual(len(captured), 1)
            self.assertNotIn('modification at Turn 4', captured[0])
            self.assertFalse(session.file_read_history['app.py']['lines'])

class CurrentVersionVisibilityTests(unittest.TestCase):
    def test_old_longer_revision_does_not_make_complete_new_revision_partial(self):
        old, new = 'FIRST = 1\nSECOND = 2\n', 'FIRST = 3\n'
        steps = [read(1, old), mutation(2, old, new), read(3, new)]
        rendered = projection._build_merged_read_projection(steps, current_versions={'app.py': digest(new)})
        self.assertIn('body visible', rendered[0])
        self.assertNotIn('body partial', rendered[0])

class LegacySourceBoundaryTests(unittest.TestCase):
    def test_clipped_unnumbered_old_source_is_invalidated(self):
        from dataclasses import replace
        step = read(1, 'OLD = 1\n' * 1000)
        step = replace(step, observation=replace(step.observation, output='OLD = 1\n' * 1000))
        result = projection._build_merged_read_projection([step], current_versions={'app.py': digest('NEW = 2\n')})
        self.assertNotIn('OLD = 1', '\n'.join(result.values()))

    def test_hashless_old_rows_do_not_inherit_new_anchor_revision(self):
        from dataclasses import replace
        old = read(1, 'OLD_1 = 1\nOLD_2 = 2\n')
        old = replace(old, observation=replace(old.observation, read_events=()))
        new = read(2, 'NEW_1 = 1\nNEW_2 = 2\n', end=1)
        for current in (None, {}, {'other.py': digest('other')}):
            result = projection._build_merged_read_projection([old, new], current_versions=current)
            self.assertIn('NEW_1 = 1', '\n'.join(result.values()))
            self.assertNotIn('OLD_2 = 2', '\n'.join(result.values()))

"""Opt-in shadow diagnostics observe without changing prompts or gates."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import run_terminal_session


class RuntimeShadowTests(unittest.TestCase):
    def _run(self, workspace, enabled):
        prompts = []
        actions = iter(['{"action_type":"read_file","path":"a.py"}',
                        '{"action_type":"read_file","path":"a.py"}'])
        class Provider:
            def complete(self, prompt):
                prompts.append(prompt)
                return next(actions)
        with patch.dict(os.environ, {'ONECODE_LONG_TASK_SHADOW': enabled}):
            result = run_terminal_session('inspect', workspace, Provider(), max_turns=2,
                execution_scope='read_only', require_modification=False)
        return prompts, result

    def test_shadow_does_not_change_prompts_actions_or_budget(self):
        with tempfile.TemporaryDirectory() as td:
            ws=Path(td); (ws/'a.py').write_text('def f(x):\n    return x\n')
            off_prompts,off=self._run(ws,'0')
            on_prompts,on=self._run(ws,'1')
        self.assertEqual(off_prompts,on_prompts)
        self.assertNotIn('long_task_shadow',off)
        self.assertEqual(on['turns_completed'],off['turns_completed'])
        self.assertEqual([s['observation'] for s in off['steps']], [s['observation'] for s in on['steps']])
        self.assertEqual(len(on['long_task_shadow']),2)
        self.assertFalse(on['long_task_shadow'][0]['compaction']['rollback_workspace'])
        self.assertFalse(on['long_task_shadow'][1]['read_filter']['enforced'])
        self.assertTrue(on['long_task_shadow'][1]['read_filter']['shadow_would_block'])
        self.assertEqual(copy.deepcopy(on['long_task_shadow']),on['long_task_shadow'])

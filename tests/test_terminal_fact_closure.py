"""Regressions for measured mutations and lossless input validation."""
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import onecode.kernel.terminal_loop as loop


class TerminalFactClosureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host", "PYTHONDONTWRITEBYTECODE": "1"})
        env.start()
        self.addCleanup(env.stop)
        (self.root / 'a.py').write_text('X = 1\n')
        self.session = loop.TerminalSession(self.root, 'repair', auto_approved_for_eval=True)

    def test_noop_write_patch_and_batch_preserve_verification_and_stalls(self):
        actions = [
            loop.TerminalAction('write_file', path='a.py', content='X = 1\n'),
            loop.TerminalAction('patch', path='a.py', search_block='X = 1', replace_block='X = 1'),
            loop.TerminalAction('patch', path='a.py', replace_block='X = 1\n'),
            loop.TerminalAction.from_dict({'action_type':'patch','patches':[
                {'path':'a.py','search_block':'X = 1','replace_block':'X = 2'},
                {'path':'a.py','search_block':'X = 2','replace_block':'X = 1'}]}),
        ]
        for action in actions:
            with self.subTest(action=action):
                self.session._evidence_state.update(passed=2, total=2)
                self.session.file_redundant_reads['a.py'] = 2
                with patch.object(loop, '_reset_stall_memory', wraps=loop._reset_stall_memory) as reset:
                    obs = self.session.execute_action(action)
                self.assertEqual(obs.status, 'ok')
                self.assertEqual((self.session._evidence_state['passed'], self.session._evidence_state['total']), (2, 2))
                self.assertEqual(reset.call_count, 0)
                self.assertEqual(obs.changed_paths, ())
                self.assertEqual(self.session.file_redundant_reads['a.py'], 2)

    def test_command_reediting_known_file_invalidates_even_on_failure(self):
        self.session.execute_action(loop.TerminalAction('patch',path='a.py',search_block='X = 1',replace_block='X = 2'))
        for value, code in [(3, 0), (4, 1)]:
            self.session._evidence_state.update(passed=2,total=2)
            obs = self.session.execute_action(loop.TerminalAction('command',command=(sys.executable,'-c',
                f"from pathlib import Path; Path('a.py').write_text('X = {value}\\n'); raise SystemExit({code})")))
            self.assertEqual(obs.exit_code, code)
            self.assertEqual(self.session._evidence_state['total'], 0)
            self.assertEqual(obs.changed_paths, ('a.py',))

    def test_batch_real_change_resets_each_path_once(self):
        a=loop.TerminalAction.from_dict({'action_type':'patch','patches':[{'path':'a.py','search_block':'X = 1','replace_block':'X = 2'}]})
        with patch.object(loop,'_reset_stall_memory',wraps=loop._reset_stall_memory) as reset:
            obs=self.session.execute_action(a)
        self.assertEqual(obs.status,'ok')
        self.assertEqual(reset.call_count,1)
        self.assertEqual(obs.changed_paths,('a.py',))

    def test_restore_via_command_has_no_net_workspace_modification(self):
        for value in (2,1):
            self.session.execute_action(loop.TerminalAction('command',command=(sys.executable,'-c',
                f"from pathlib import Path; Path('a.py').write_text('X = {value}\\n')")))
        self.assertIn('a.py',self.session.command_modified_files)  # historical audit retained
        self.assertEqual(self.session._evidence_state['modified'],set())
        self.assertEqual(self.session._handle_finish(loop.TerminalAction('finish')).reason,'unmodified_workspace')

    def test_raw_lists_and_ranges_rejected_without_loss_or_exemption(self):
        valid={'path':'a.py','search_block':'X = 1','replace_block':'X = 2'}
        invalid=[{'action_type':'read_file','paths':['a.py']*5},
                 {'action_type':'patch','patches':[valid]*13},
                 {'action_type':'patch','patches':[valid,'invalid',valid]},
                 {'action_type':'patch','path':'a.py','search_block':'X = 1'},
                 {'action_type':'read_file','path':'a.py','start_line':0},
                 {'action_type':'read_file','path':'a.py','start_line':9,'end_line':2},
                 {'action_type':'read_file','path':'a.py','paths':['b.py']}]
        for raw in invalid:
            with self.subTest(raw=raw):
                a=loop._parse_model_action(json.dumps(raw))
                self.assertEqual(a.action_type,'invalid_action')
                obs=self.session.execute_action(a)
                self.assertEqual(obs.reason,'invalid_action')
                self.assertFalse(self.session.repair_read_exemption)
                self.assertEqual((self.root/'a.py').read_text(),'X = 1\n')

    def test_partial_command_exception_still_invalidates_and_resets_old_version_guards(self):
        self.session._evidence_state.update(passed=2, total=2)
        self.session.file_redundant_reads['a.py'] = 2
        self.session.failed_commands_since_mod['old'] = 2
        def write_then_raise(*args, **kwargs):
            (self.root / 'a.py').write_text('X = 9\n')
            raise RuntimeError('runner failed after write')
        with patch.object(loop, '_run_command_with_runner_adaptation', side_effect=write_then_raise):
            obs = self.session.execute_action(loop.TerminalAction('command', command=('python3', '-c', 'print(1)')))
        self.assertEqual(obs.status, 'error')
        self.assertEqual(obs.changed_paths, ('a.py',))
        self.assertEqual(self.session._evidence_state['total'], 0)
        self.assertNotIn('a.py', self.session.file_redundant_reads)
        self.assertFalse(self.session.failed_commands_since_mod)

    def test_direct_actions_and_missing_replacement_are_validated_before_execution(self):
        invalid = [loop.TerminalAction('read_file', path='a.py', start_line=0),
                   loop.TerminalAction('read_file', paths=('a.py',)*5),
                   loop.TerminalAction('patch', patches=({'path':'a.py','search_block':'X = 1'},)),
                   loop.TerminalAction('patch', patches=('invalid',))]
        for action in invalid:
            with self.subTest(action=action):
                obs = self.session.execute_action(action)
                self.assertEqual(obs.reason, 'invalid_action')
                self.assertFalse(self.session.repair_read_exemption)
                self.assertEqual((self.root / 'a.py').read_text(), 'X = 1\n')
        self.assertEqual(loop._parse_model_action('{"action_type":"command","command":42}').action_type, 'invalid_action')

    def test_diagnostic_success_cannot_clear_regime_verification_requirement(self):
        self.session._pending_regime_shift_recheck = True
        loop._update_line_dynamics_state(self.session, loop.TerminalAction('command', command=('python3', '-c', 'print(1)')),
                                        loop.TerminalObservation('command', 'ok', exit_code=0), 63)
        self.assertTrue(self.session._pending_regime_shift_recheck)

    def test_broken_syntax_preserves_existing_opt_in_rollback_boundary(self):
        self.session.hard_gate_rollback = True
        obs = self.session.execute_action(loop.TerminalAction('write_file', path='a.py', content='def broken(:\n'))
        self.assertEqual(obs.status, 'ok')
        self.assertEqual((self.root / 'a.py').read_text(), 'X = 1\n')
        self.assertEqual(self.session.steps[-1].evidence['hard_gate_rollback']['reason'], 'syntax_regression_forces_single_step_rollback')
        self.assertEqual(self.session._evidence_state['modified'], set())

    def test_invalid_action_does_not_terminate_provider_loop(self):
        actions=iter([json.dumps({'action_type':'read_file','paths':['a.py']*5}),json.dumps({'action_type':'finish'})])
        class Provider:
            def complete(self,prompt,**kwargs): return next(actions)
        result=loop.run_terminal_session('inspect',self.root,Provider(),max_turns=2,require_modification=False)
        self.assertEqual(result['status'],'completed')
        self.assertEqual(result['steps'][0]['observation']['reason'],'invalid_action')

if __name__=='__main__': unittest.main()

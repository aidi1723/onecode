"""Latest successful resolved reads own source focus independently of action syntax."""
from dataclasses import replace
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalSession, TerminalStep
from onecode.kernel import terminal_prompt_projection as projection


def read_step(path, turn, *, count=80, width=65, explicit=False, action_type='read_file', status='ok', eligible=True):
    source = ''.join(f'VALUE_{index} = {index} # ' + 'x' * width + '\n' for index in range(1, count + 1))
    version = hashlib.sha256(source.encode()).hexdigest()
    excerpt = f'## {path} (lines 1-{count} of {count})\n' + '\n'.join(
        f'{number:4d} | {line}' for number, line in enumerate(source.splitlines(), 1))
    action = TerminalAction(action_type, path=path, start_line=1 if explicit else None,
        end_line=count if explicit else None, command=('head', '-n', str(count), path) if action_type == 'command' else ())
    observation = TerminalObservation(action_type, status, output=excerpt, read_events=({
        'path':path, 'content_sha256':version, 'start_line':1, 'end_line':count,
        'projection_eligible':eligible, 'delivered':False, 'new_line_count':0},))
    return TerminalStep(turn, action, observation)


def coverage(steps, capacity=7000):
    rendered = projection._build_merged_read_projection(steps, global_budget_chars=capacity,
        history_window_start=max(0,len(steps)-8))
    assert sum(map(len, rendered.values())) <= capacity
    return projection._verified_projected_read_lines(steps, rendered)


class LatestResolvedReadFocusTests(unittest.TestCase):
    def test_default_range_supersedes_older_explicit_request(self):
        old = read_step('old.py', 1, explicit=True)
        latest = read_step('needed.py', 2, count=50)
        visible = coverage([old, latest])
        identity = ('needed.py', latest.observation.read_events[0]['content_sha256'])
        self.assertEqual(visible.get(identity, set()), set(range(1,51)))

    def test_latest_default_batch_keeps_every_requested_file_before_old_context(self):
        old = read_step('old.py', 1, explicit=True)
        members = [read_step(name,2,count=20,width=35) for name in ('a.py','b.py','c.py')]
        action = TerminalAction('read_file', paths=('a.py','b.py','c.py'))
        observation = TerminalObservation('read_file','ok', output='\n\n'.join(x.observation.output for x in members),
            read_events=tuple(x.observation.read_events[0] for x in members))
        visible = coverage([old,TerminalStep(2,action,observation)],capacity=4000)
        for event in observation.read_events:
            self.assertEqual(visible.get((event['path'],event['content_sha256']), set()), set(range(1,21)))

    def test_resolved_default_and_explicit_syntax_have_identical_projection(self):
        old = read_step('old.py',1,explicit=True)
        implicit = read_step('needed.py',2,count=50)
        explicit = read_step('needed.py',2,count=50,explicit=True)
        self.assertEqual(coverage([old,implicit]), coverage([old,explicit]))

    def test_successful_versioned_inspection_read_can_take_focus(self):
        old = read_step('old.py',1,explicit=True)
        latest = read_step('needed.py',2,count=50,action_type='command')
        identity = ('needed.py',latest.observation.read_events[0]['content_sha256'])
        self.assertEqual(coverage([old,latest]).get(identity,set()),set(range(1,51)))

    def test_failed_read_does_not_displace_successful_focus(self):
        prior = read_step('needed.py',1,count=50,explicit=True)
        failed = read_step('failed.py',2,status='error',explicit=True,eligible=False)
        identity = ('needed.py',prior.observation.read_events[0]['content_sha256'])
        self.assertEqual(coverage([prior,failed]).get(identity,set()),set(range(1,51)))

    def test_failed_same_file_slice_does_not_replace_last_successful_range(self):
        older = read_step('other.py',1,explicit=True)
        prior = read_step('needed.py',2,count=50)
        failed = read_step('needed.py',3,count=50,status='error',explicit=True,eligible=False)
        failed.observation.read_events[0]['start_line'] = 45
        failed.observation.read_events[0]['end_line'] = 50
        failed = replace(failed, observation=replace(failed.observation,
            output='## needed.py (lines 45-50 of 50)\n' + '\n'.join(failed.observation.output.splitlines()[45:])))
        identity = ('needed.py',prior.observation.read_events[0]['content_sha256'])
        self.assertEqual(coverage([older,prior,failed]).get(identity,set()),set(range(1,51)))

    def test_inspection_without_eligible_source_receipt_does_not_take_focus(self):
        prior = read_step('needed.py',1,count=50,explicit=True)
        inspection = read_step('other.py',2,action_type='command',eligible=False)
        identity = ('needed.py',prior.observation.read_events[0]['content_sha256'])
        self.assertEqual(coverage([prior,inspection]).get(identity,set()),set(range(1,51)))

    def test_locate_does_not_revoke_last_successful_read_focus(self):
        old = read_step('old.py',1,explicit=True)
        latest = read_step('needed.py',2,count=50)
        locate = TerminalStep(3,TerminalAction('locate_symbol',path='VALUE'),TerminalObservation('locate_symbol','ok',output='VALUE'))
        identity = ('needed.py',latest.observation.read_events[0]['content_sha256'])
        self.assertEqual(coverage([old,latest,locate]).get(identity,set()),set(range(1,51)))

    def test_latest_failed_changed_version_cannot_revive_old_body(self):
        old = read_step('a.py', 1, count=50, explicit=True)
        failed = read_step('a.py', 2, count=50, status='error', eligible=False)
        failed.observation.read_events[0]['content_sha256'] = 'new-version'
        before = deepcopy([step.to_dict() for step in (old, failed)])
        rendered = projection._build_merged_read_projection([old, failed], global_budget_chars=7000,
            current_versions={'a.py': 'new-version'})
        visible = projection._verified_projected_read_lines([old, failed], rendered)
        self.assertNotIn(('a.py', old.observation.read_events[0]['content_sha256']), visible)
        self.assertEqual([step.to_dict() for step in (old, failed)], before)

    def test_stale_latest_read_is_removed_before_earlier_current_focus_selection(self):
        prior = read_step('a.py', 1, count=50, explicit=True)
        stale = read_step('b.py', 2, count=80)
        version = prior.observation.read_events[0]['content_sha256']
        before = deepcopy([step.to_dict() for step in (prior, stale)])
        rendered = projection._build_merged_read_projection([prior, stale], global_budget_chars=7000,
            current_versions={'a.py': version, 'b.py': 'new-version'})
        visible = projection._verified_projected_read_lines([prior, stale], rendered)
        self.assertEqual(visible.get(('a.py', version)), set(range(1, 51)))
        self.assertFalse(any(path == 'b.py' for path, _ in visible))
        self.assertEqual([step.to_dict() for step in (prior, stale)], before)


class LatestReadFocusSessionTests(unittest.TestCase):
    def test_latest_default_mixed_batch_preserves_complete_source_and_failure_receipt(self):
        for capacity in (0, 4000, 15500):
            with self.subTest(capacity=capacity), tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory)
                old_text = ''.join(f'OLD_{number} = {number} # ' + 'x' * 90 + '\n' for number in range(100))
                new_text = ''.join(f'VALUE_{number} = {number}\n' for number in range(1, 31))
                (workspace / 'old.py').write_text(old_text)
                (workspace / 'needed.py').write_text(new_text)
                version = hashlib.sha256(new_text.encode()).hexdigest()
                session = TerminalSession(workspace, 'Inspect requested source and unavailable file', max_turns=8)
                session.execute_action(TerminalAction('read_file', path='old.py', start_line=1, end_line=100))
                self.assertTrue(projection.commit_prompt_delivery(session, session.render_turn_prompt()))
                observation = session.execute_action(TerminalAction('read_file', paths=('needed.py', 'missing.py')))
                self.assertEqual(observation.status, 'ok')
                success, failure = observation.read_events
                self.assertEqual(success['content_sha256'], version)
                self.assertEqual((success['start_line'], success['end_line']), (1, 30))
                self.assertEqual(failure['kind'], 'failure')
                self.assertFalse(success['delivered'])
                before = deepcopy(observation.read_events)
                prompt = session.render_turn_prompt(global_read_budget_chars=capacity, compact_auxiliary=True)
                history = prompt[prompt.index('Execution History:'):]
                self.assertIn('missing.py', history)
                self.assertIn("File 'missing.py' does not exist.", history)
                self.assertIn('failed_items', history)
                self.assertNotIn('withheld_items', history)
                self.assertEqual(observation.read_events, before)
                receipt = session._pending_prompt_receipt
                self.assertEqual(receipt.prompt_sha256, hashlib.sha256(prompt.encode()).hexdigest())
                actual = {(path, digest): set(lines) for path, digest, lines in receipt.visible}
                expected = set(range(1, 31)) if capacity else set()
                self.assertEqual(actual.get(('needed.py', version), set()), expected)
                self.assertFalse(any(path == 'missing.py' for path, _ in actual))
                self.assertFalse(session.file_read_history['needed.py']['lines'])
                self.assertTrue(projection.commit_prompt_delivery(session, prompt))
                self.assertEqual(session.file_read_history['needed.py']['lines'], expected)
                self.assertEqual(success['delivered_lines'], sorted(expected))
                self.assertEqual(success['new_line_count'], len(expected))
                self.assertFalse(failure['delivered'])
                confirmed = projection.confirmed_prompt_delivery(session)
                self.assertEqual(confirmed['prompt_sha256'], hashlib.sha256(prompt.encode()).hexdigest())
                needed_views = [view for view in confirmed['read_views'] if view['path'] == 'needed.py']
                self.assertEqual(needed_views, ([{'path': 'needed.py', 'content_sha256': version,
                                                 'line_ranges': [[1, 30]]}] if capacity else []))


if __name__ == '__main__':
    unittest.main()

"""P5a: non-source prompt floor slimming and Context-L3 working-set guidance."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.execution_scope import ExecutionScope
from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
from onecode.kernel.model_provider import OpenAIChatCompletionsProvider
from onecode.kernel.terminal_dependencies import PinPolicy, render_dependency_residency
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalObservation,
    TerminalSession,
    TerminalStep,
)
from onecode.kernel.terminal_prompt_projection import (
    _workspace_file_manifest,
    commit_prompt_delivery,
)
from onecode.kernel.terminal_prompt_snapshot import (
    capture_prompt_snapshot,
    render_prompt_snapshot,
)
from onecode.kernel.terminal_request_planning import plan_terminal_view
from onecode.kernel.terminal_source_view import allocate_source_view
from onecode.kernel.verification_evidence import run_verified_unittest
from onecode.kernel.verifier import VerifierSpec
from tests.test_batch1_failure_identity import command_step, run_record


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class P5PromptEfficiencyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / 'workspace'
        self.root.mkdir()
        (self.root / 'app.py').write_text('VALUE = 1\n', encoding='utf-8')
        (self.root / 'tests').mkdir()
        (self.root / 'tests/test_app.py').write_text(
            'import unittest, app\n'
            'class T(unittest.TestCase):\n'
            '    def test_value(self):\n'
            '        self.assertEqual(app.VALUE, 2)\n',
            encoding='utf-8',
        )
        self.command = (sys.executable, '-m', 'unittest', 'discover', '-s', 'tests')
        self.spec = VerifierSpec('target', list(self.command), '.', 10000)

    def test_obligation_block_uses_compact_revision_digest_without_raw_hash_dicts(self):
        src_hashes = {f'pkg/mod_{i}.py': _sha256_bytes(f'src-{i}'.encode()) for i in range(6)}
        test_hashes = {'tests/test_app.py': _sha256_bytes(b'test-file')}
        tb = 'Traceback (most recent call last):\n  File "app.py", line 12, in check\nAssertionError: unmet\n'
        run = run_record(
            self.command,
            passed=False,
            ids=('test_app.T.test_value',),
            source_hashes=src_hashes,
            test_hashes=test_hashes,
            stderr=tb,
            environment_id='host-p5a',
        )
        step = command_step(run, 2)
        step = TerminalStep(
            step.turn_index,
            step.action,
            TerminalObservation(
                'command', 'error', exit_code=1, stderr=tb,
                changed_paths=(), logical_command=run.command,
                executed_command=run.command, command_attempted=True,
                environment_id='host-p5a',
            ),
            evidence=step.evidence,
        )
        session = TerminalSession(self.root, 'Fix app', verifier_spec=self.spec, max_turns=20)
        session.steps.append(step)

        snap = capture_prompt_snapshot(session, include_fault_hints=False)
        view = render_prompt_snapshot(snap, 0, False, 'shrink_l1')
        ob_block = next(b for b in view.blocks if b.key.startswith('obligation:'))
        self.assertEqual(ob_block.level, 0)
        first_line, diag = ob_block.text.split('\n  Diagnostic:\n', 1)
        facts = json.loads(first_line[2:])
        expected_rev = _sha256_bytes(
            json.dumps({'source_hashes': src_hashes, 'test_hashes': test_hashes}, sort_keys=True).encode()
        )[:12]
        self.assertEqual(facts['revision'], expected_rev)
        self.assertEqual(facts['run_id'], run.run_id)
        self.assertEqual(facts['command'], list(run.command))
        self.assertEqual(facts['cwd'], run.cwd)
        self.assertEqual(facts['environment'], 'host-p5a')
        self.assertEqual(facts['selection'], list(run.selection))
        self.assertEqual(facts['not_passed'], ['test_app.T.test_value'])
        self.assertTrue(facts['complete'])
        self.assertNotIn('"source_hashes"', ob_block.text)
        self.assertNotIn('"test_hashes"', ob_block.text)
        for digest in list(src_hashes.values()) + list(test_hashes.values()):
            self.assertNotIn(digest, ob_block.text)
        self.assertIn('File "app.py", line 12', diag)
        self.assertIn('AssertionError: unmet', diag)

        # Changing one file hash in source_hashes must still change the obligation block key!
        altered_hashes = {**src_hashes, 'pkg/mod_0.py': _sha256_bytes(b'changed')}
        altered_run = run_record(
            self.command, passed=False, ids=('test_app.T.test_value',),
            source_hashes=altered_hashes, test_hashes=test_hashes,
            stderr=tb, environment_id='host-p5a',
        )
        altered_step = command_step(altered_run, 2)
        session2 = TerminalSession(self.root, 'Fix app', verifier_spec=self.spec, max_turns=20)
        session2.steps.append(altered_step)
        view2 = render_prompt_snapshot(capture_prompt_snapshot(session2, include_fault_hints=False), 0, False, 'shrink_l1')
        ob_block2 = next(b for b in view2.blocks if b.key.startswith('obligation:'))
        self.assertNotEqual(ob_block.key, ob_block2.key)

    def test_historical_baseline_keeps_full_identity_before_local_run_and_folds_after_local_run(self):
        baseline = run_verified_unittest(self.root, self.command, evidence_path=self.base / 'baseline.json')
        session = TerminalSession(
            self.root, 'Fix app', verifier_spec=self.spec, baseline_verification=baseline, max_turns=20
        )
        snap_pre = capture_prompt_snapshot(session, include_fault_hints=False)
        view_pre = render_prompt_snapshot(snap_pre, 0, False, 'shrink_l1')
        hb_pre = next(b for b in view_pre.blocks if b.key == 'historical_baseline')
        facts_pre = json.loads(hb_pre.text.split(': ', 1)[1])
        self.assertEqual(facts_pre['identity']['source_hashes'], dict(baseline.source_hashes))
        self.assertEqual(facts_pre['identity']['test_hashes'], dict(baseline.test_hashes))
        self.assertEqual(facts_pre['identity']['selection'], list(baseline.selection))
        self.assertEqual(facts_pre['identity']['environment'], baseline.environment_id)
        self.assertFalse(facts_pre['current_acceptance'])
        self.assertNotIn('environment_id', facts_pre)
        self.assertNotIn('observed_cwd', facts_pre)
        self.assertNotIn('command', facts_pre)

        for passed in (False, True):
            with self.subTest(passed=passed):
                s = TerminalSession(
                    self.root, 'Fix app', verifier_spec=self.spec, baseline_verification=baseline, max_turns=20
                )
                local_run = run_record(
                    self.command, passed=passed,
                    ids=('test_app.T.test_value',),
                    source_hashes=dict(baseline.source_hashes),
                    test_hashes=dict(baseline.test_hashes),
                    environment_id='local-host',
                )
                s.steps.append(command_step(local_run, 1))
                snap_post = capture_prompt_snapshot(s, include_fault_hints=False)
                view_post = render_prompt_snapshot(snap_post, 0, False, 'shrink_l1')
                hb_post = next(b for b in view_post.blocks if b.key == 'historical_baseline')
                self.assertEqual(hb_post.level, 0)
                self.assertTrue(hb_post.text.startswith('Historical baseline (external environment; not current acceptance): '))
                facts_post = json.loads(hb_post.text.split(': ', 1)[1])
                self.assertFalse(facts_post['current_acceptance'])
                self.assertTrue(facts_post['superseded_by_local_run'])
                self.assertEqual(facts_post['environment'], baseline.environment_id)
                self.assertEqual(facts_post['run_id'], baseline.run_id)
                self.assertIn('status', facts_post)
                self.assertIn('passed', facts_post)
                self.assertIn('total', facts_post)
                self.assertNotIn('source_hashes', hb_post.text)
                self.assertNotIn('test_hashes', hb_post.text)
                self.assertLess(len(hb_post.text.encode('utf-8')), 350)

    def test_revision_changes_and_obligation_ref_are_compact_with_full_block_reference(self):
        session = TerminalSession(self.root, 'Fix app', verifier_spec=self.spec, max_turns=20)
        before_sha, after_sha = 'a' * 64, 'b' * 64
        session.steps.append(
            TerminalStep(
                1,
                TerminalAction('patch', path='a.py', search_block='x', replace_block='y'),
                TerminalObservation(
                    'patch', 'ok', changed_paths=('a.py',),
                    content_changes={'a.py': {'before_sha256': before_sha, 'after_sha256': after_sha}},
                ),
            )
        )
        run = run_record(self.command, passed=False, ids=('test_app.T.test_value',), environment_id='host-p5a')
        session.steps.append(command_step(run, 2))
        snap = capture_prompt_snapshot(session, include_fault_hints=False)
        view = render_prompt_snapshot(snap, 0, False, 'shrink_l1')
        prompt = view.serialize()
        self.assertIn(f'a.py:{before_sha[:12]}->{after_sha[:12]}', prompt)
        self.assertNotIn(before_sha, prompt)
        self.assertNotIn(after_sha, prompt)
        cmd_block = next(b for b in view.blocks if b.key == 'history:1')
        ob_block = next(b for b in view.blocks if b.key.startswith('obligation:'))
        self.assertIsNotNone(cmd_block.reference)
        self.assertEqual(len(cmd_block.reference), 75)
        self.assertEqual(cmd_block.reference, ob_block.key)
        self.assertIn(f'Obligation: {ob_block.key[:23]}', cmd_block.text)
        self.assertNotIn('Required operation identity:', cmd_block.text)

    def test_direction2_workflow_guidance_is_l3_and_folds_under_pressure(self):
        session = TerminalSession(self.root, 'Fix app', verifier_spec=self.spec, max_turns=20)
        snap = capture_prompt_snapshot(session, include_fault_hints=False)
        full_prompt = render_prompt_snapshot(snap, 15500, True, 'full').serialize()
        compact_prompt = render_prompt_snapshot(snap, 15500, False, 'no_aux').serialize()

        self.assertIn('Working-Set Guidance:', full_prompt)
        self.assertIn('15.5K', full_prompt)
        self.assertIn('<=250 lines', full_prompt)
        self.assertIn('batch at most 4', full_prompt)
        self.assertIn('STRICTLY <=4', full_prompt)
        self.assertIn('when pinning is enabled', full_prompt)
        self.assertIn('finish', full_prompt)
        self.assertNotIn('"end_line":100', full_prompt)

        pinned_session = TerminalSession(self.root, 'Fix app', verifier_spec=self.spec, max_turns=20)
        pinned_session.context_pin_policy = PinPolicy(4096)
        pinned_prompt = render_prompt_snapshot(
            capture_prompt_snapshot(pinned_session, include_fault_hints=False), 15500, True, 'full'
        ).serialize()
        self.assertIn('"end_line":32', pinned_prompt)
        self.assertIn('prefer <=32 lines/file', pinned_prompt)
        self.assertIn('<=32', pinned_prompt)

        self.assertNotIn('Working-Set Guidance:', compact_prompt)
        for required in ('Anti-tamper', 'strictly immutable', 'action_type', 'finish'):
            self.assertIn(required, compact_prompt)
        cmd_str = ' '.join(self.command)
        self.assertEqual(compact_prompt.count(cmd_str), 1)
        self.assertEqual(compact_prompt.count(json.dumps(list(self.command))), 1)

        ro_session = TerminalSession(
            self.root, 'Inspect app', execution_scope=ExecutionScope.READ_ONLY, max_turns=10
        )
        ro_snap = capture_prompt_snapshot(ro_session, include_fault_hints=False)
        ro_full = render_prompt_snapshot(ro_snap, 15500, True, 'full').serialize()
        ro_compact = render_prompt_snapshot(ro_snap, 15500, False, 'no_aux').serialize()
        self.assertIn('Working-Set Guidance:', ro_full)
        self.assertNotIn('Working-Set Guidance:', ro_compact)
        self.assertIn('All workspace files are read-only', ro_compact)
        self.assertNotIn('3. Write File:', ro_compact)
        self.assertNotIn('3. write_file:', ro_compact)

    def test_i09_fixed_width_and_monotonic_body_bytes_across_all_capacities(self):
        for cap in (0, 4096):
            with self.subTest(pin_cap=cap):
                session = TerminalSession(self.root, 'Fix app', verifier_spec=self.spec, max_turns=20)
                session.context_pin_policy = PinPolicy(cap)
                contract_text = 'HEAD = 0\n名字 = "值"\nMID = 2\nTAIL = 3\n'
                (self.root / 'contract.py').write_text(contract_text, encoding='utf-8')
                (self.root / 'app.py').write_text('A = 1\nB = 2\nC = 3\n', encoding='utf-8')
                session.execute_action(TerminalAction('read_file', path='contract.py', start_line=2, end_line=2))
                commit_prompt_delivery(session, session.render_turn_prompt(include_fault_hints=False))
                tb = 'Traceback (most recent call last):\n  File "app.py", line 2, in run\nAssertionError: bad\n'
                run = run_record(
                    self.command, passed=False, ids=('test_app.T.test_value',),
                    source_hashes={'app.py': _sha256_bytes((self.root / 'app.py').read_bytes()),
                                   'contract.py': _sha256_bytes(contract_text.encode('utf-8'))},
                    test_hashes={'tests/test_app.py': _sha256_bytes((self.root / 'tests/test_app.py').read_bytes())},
                    stderr=tb, environment_id='host-p5a',
                )
                session.steps.append(command_step(run, 2))
                session.execute_action(TerminalAction('read_file', path='app.py'))

                snap = capture_prompt_snapshot(session, include_fault_hints=False)
                dep_sizes, rh_sizes, vc_sizes = set(), set(), set()
                prev_wire, prev_rows = 0, set()
                for capacity in range(snap.source.full_cost + 2):
                    alloc = allocate_source_view(snap.source, capacity)
                    dep_text = render_dependency_residency(snap.dependencies, alloc)
                    dep_sizes.add(len(json.dumps(dep_text, ensure_ascii=False).encode('utf-8')))
                    view = render_prompt_snapshot(snap, capacity, False, 'shrink_l2')
                    rh = next(b for b in view.blocks if b.key == 'read_history')
                    vc = next(b for b in view.blocks if b.key == 'view_capacity')
                    rh_sizes.add(len(json.dumps(rh.text, ensure_ascii=False).encode('utf-8')))
                    vc_sizes.add(len(json.dumps(vc.text, ensure_ascii=False).encode('utf-8')))
                    wire_size = len(json.dumps(
                        {'messages': [{'role': 'user', 'content': view.serialize()}]},
                        ensure_ascii=False,
                    ).encode('utf-8'))
                    rows = {(p, v, n) for p, v, lines in view.visible for n in lines}
                    self.assertGreaterEqual(wire_size, prev_wire)
                    self.assertLessEqual(prev_rows, rows)
                    prev_wire, prev_rows = wire_size, rows
                self.assertEqual(len(dep_sizes), 1)
                self.assertEqual(len(rh_sizes), 1)
                self.assertEqual(len(vc_sizes), 1)

    def test_manifest_inlines_sizes_without_duplicate_paths(self):
        text = _workspace_file_manifest(self.root, modified_files={'app.py'})
        self.assertTrue(text.startswith('Workspace Files:'))
        self.assertIn('app.py(1L/', text)
        self.assertIn('tests/test_app.py(4L/', text)
        self.assertNotIn('sizes=[', text)
        self.assertIn('modified=[app.py]', text)

    def test_realistic_turn13_non_source_floor_is_substantially_below_legacy_13k(self):
        for i in range(5):
            (self.root / f'mod_{i}.py').write_text('\n'.join(f'LINE_{j} = {j}' for j in range(1, 25)) + '\n')
        baseline = run_verified_unittest(self.root, self.command, evidence_path=self.base / 'baseline.json')
        session = TerminalSession(
            self.root, 'Repair the multi-module service', verifier_spec=self.spec,
            baseline_verification=baseline, max_turns=15,
        )
        session.context_pin_policy = PinPolicy(4096)
        for i in range(5):
            session.execute_action(TerminalAction('read_file', path=f'mod_{i}.py'))
            commit_prompt_delivery(session, session.render_turn_prompt(include_fault_hints=False))
        session.execute_action(TerminalAction('read_file', path='tests/test_app.py'))
        commit_prompt_delivery(session, session.render_turn_prompt(include_fault_hints=False))
        session.execute_action(TerminalAction('patch', path='app.py', search_block='VALUE = 1', replace_block='VALUE = 3'))

        frames = '\n'.join(
            f'FAIL: test_case_{k} (tests.test_app.T)\n  File "tests/test_app.py", line {k + 1}, in test_case_{k}\nAssertionError: 3 != 2'
            for k in range(7)
        )
        src_hashes = {f'mod_{i}.py': _sha256_bytes((self.root / f'mod_{i}.py').read_bytes()) for i in range(5)}
        src_hashes['app.py'] = _sha256_bytes((self.root / 'app.py').read_bytes())
        test_hashes = {'tests/test_app.py': _sha256_bytes((self.root / 'tests/test_app.py').read_bytes())}
        run = run_record(
            self.command, passed=False, ids=tuple(f'test_app.T.test_case_{k}' for k in range(7)),
            source_hashes=src_hashes, test_hashes=test_hashes,
            stderr=frames + '\n' + 'detail line ' * 150, environment_id='host-p5a',
        )
        step = command_step(run, len(session.steps) + 1)
        session.steps.append(
            TerminalStep(
                step.turn_index, step.action,
                TerminalObservation('command', 'error', exit_code=1, stderr=run.stderr,
                                    changed_paths=(), logical_command=run.command,
                                    executed_command=run.command, command_attempted=True,
                                    environment_id='host-p5a'),
                evidence=step.evidence,
            )
        )
        while len(session.steps) < 12:
            session.execute_action(TerminalAction('read_file', path='mod_0.py', start_line=1, end_line=10))
            commit_prompt_delivery(session, session.render_turn_prompt(include_fault_hints=False))

        snap = capture_prompt_snapshot(session, include_fault_hints=False)
        zero_view = render_prompt_snapshot(snap, 0, False, 'shrink_l1')
        zero_bytes = len(zero_view.serialize().encode('utf-8'))
        self.assertLess(zero_bytes, 9500)

        provider = OpenAIChatCompletionsProvider('offline')
        with patch.dict('os.environ', {'ONECODE_MODEL_MAX_TOKENS': '4096'}, clear=True), \
                model_budget_scope(ModelRuntimeBudget(max_total_tokens=10300)):
            planned = plan_terminal_view(
                provider,
                lambda cap, aux, stg: render_prompt_snapshot(snap, cap, aux, stg),
                focus_capacity=snap.source.focus_cost,
                minimum_focus_capacity=snap.source.minimum_focus_cost,
            )
        self.assertGreaterEqual(planned.budget_plan.output_token_bound, 256)
        self.assertLessEqual(len(planned.prepared_turn.admission_body_bytes), 10300)


if __name__ == '__main__':
    unittest.main()

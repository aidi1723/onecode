"""Independent composition probes for applied sources, pin cost and identity."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_prompt_projection import commit_prompt_delivery, confirmed_prompt_delivery
from onecode.kernel.terminal_prompt_snapshot import capture_prompt_snapshot, render_prompt_snapshot
from tests.test_p3_dependencies import capture, failure
from tests.test_read_modification_provenance import read


class P3ReviewBoundariesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'app.py').write_text('HEAD = 0\nVALUE = 1\nTAIL = 3\n')
        self.session = TerminalSession(self.root, 'edit', auto_approved_for_eval=True)

    def apply(self):
        return self.session.execute_action(TerminalAction('patch', path='app.py',
            search_block='VALUE = 1', replace_block='VALUE = 2'))

    def test_confirmed_applied_rows_then_real_read_does_not_grant_second_epoch(self):
        observation = self.apply()
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        epoch = self.session._read_effort.progress_epoch
        self.assertTrue(commit_prompt_delivery(self.session, prompt))
        self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=2, end_line=2))
        self.assertTrue(commit_prompt_delivery(self.session, self.session.render_turn_prompt(include_fault_hints=False)))
        self.assertEqual(self.session._read_effort.progress_epoch, epoch)
        self.assertEqual(self.session._read_effort.coverage[('app.py', observation.applied_sources[0].after_sha256)], {2})

    def test_removed_path_between_plan_and_confirm_keeps_only_historical_coverage(self):
        observation = self.apply()
        prompt = self.session.render_turn_prompt(include_fault_hints=False)
        (self.root / 'app.py').unlink()
        self.assertTrue(commit_prompt_delivery(self.session, prompt))
        self.assertEqual(self.session.file_read_history['app.py']['version'], 'unavailable')
        self.assertFalse(self.session.file_read_history['app.py']['lines'])
        identity = 'app.py', observation.applied_sources[0].after_sha256
        self.assertEqual(self.session._versioned_file_read_history[identity]['lines'], {2})
        self.assertEqual(confirmed_prompt_delivery(self.session)['source_views'][0]['origin'], 'applied_patch')

    def test_source_origin_bound_in_view_digest_and_exact_selected_rows(self):
        self.apply()
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        view = render_prompt_snapshot(snapshot, 15500, False, 'no_auxiliary')
        self.assertNotEqual(view.plan_sha256, replace(view, source_origins=()).plan_sha256)
        visible = {(path, version, line) for path, version, lines in view.visible for line in lines}
        origins = {(path, version, line) for path, version, _, lines in view.source_origins for line in lines}
        self.assertEqual(visible, origins)
        self.assertFalse(render_prompt_snapshot(snapshot, 0, False, 'shrink_l1').source_origins)

    def test_actual_snapshot_body_bytes_are_monotone_with_unicode_pin_and_applied_rows(self):
        from onecode.kernel.terminal_dependencies import PinPolicy
        self.session.context_pin_policy = PinPolicy(4096)
        (self.root / 'contract.py').write_text('HEAD = 0\n名字 = "quoted\\\\text"\nTAIL = 3\n')
        self.session.execute_action(TerminalAction('read_file', path='contract.py', start_line=2, end_line=2))
        self.apply()
        self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=1))
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        previous_size, previous_rows = 0, set()
        for capacity in range(snapshot.source.full_cost + 2):
            view = render_prompt_snapshot(snapshot, capacity, False, 'shrink_l2')
            size = len(json.dumps({'messages': [{'role': 'user', 'content': view.serialize()}]},
                                  ensure_ascii=False).encode())
            rows = {(p, v, n) for p, v, lines in view.visible for n in lines}
            self.assertGreaterEqual(size, previous_size)
            self.assertLessEqual(previous_rows, rows)
            previous_size, previous_rows = size, rows

    def test_failure_dependency_identity_includes_environment_and_test_inputs(self):
        text = 'A = 1\nB = 2\nC = 3\n'
        first = failure(text, index=2, environment_id='host-A')
        variants = [{'environment_id': 'sandbox-B'}, {'cwd': 'nested'},
                    {'test_hashes': {'tests/test_app.py': 'other-tests'}},
                    {'selection': ('tests.test_app', '-k', 'value')},
                    {'command': ('python3', '-m', 'unittest', 'discover')},
                    {'source_hashes': {'app.py': first.evidence['verification_run']['source_hashes']['app.py'],
                                       'other.py': 'a' * 64}}]
        for variant in variants:
            with self.subTest(variant=variant):
                other = failure(text, index=3, **{'environment_id': 'host-A', **variant})
                dependencies, _ = capture([read(1, text), first, other])
                self.assertEqual(len(dependencies.dependencies), 2,
                                 'same legacy run_id/frame must not merge distinct verification contexts')

    def test_cached_declared_pass_is_not_reissued_as_later_execution(self):
        import sys
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.terminal_loop import _run_explicit_finish_verifiers
        from onecode.kernel.verifier import VerifierSpec
        from tests.sandbox_test_harness import install_sandbox_docker_stub
        install_sandbox_docker_stub(self)
        (self.root / 'tests.py').write_text('import unittest\nclass T(unittest.TestCase):\n'
                                           ' def test_ok(self): self.assertTrue(True)\n')
        command = [sys.executable, '-m', 'unittest', 'tests.T']
        session = TerminalSession(self.root, 'Verify', require_modification=False,
            verifier_specs=(VerifierSpec('target', command, '.', 10000),), sandbox_config=SandboxConfig(self.root))
        self.assertIsNone(_run_explicit_finish_verifiers(session))
        first = session.__dict__.pop('_pending_declared_verification_runs')
        self.assertEqual(len(first), 1)
        generation = session._explicit_verifiers.execution_generation
        with patch('onecode.kernel.terminal_acceptance.run_verifier', side_effect=AssertionError('cached pass redispatch')):
            self.assertIsNone(_run_explicit_finish_verifiers(session))
        self.assertEqual(session.__dict__.get('_pending_declared_verification_runs'), [],
                         'a cached pass retains its original execution index and cannot release a later failure')
        self.assertEqual(session._explicit_verifiers.execution_generation, generation)
        (self.root / 'app.py').write_text('NEW_REVISION = 2\n')
        self.assertIsNone(_run_explicit_finish_verifiers(session))
        self.assertEqual(session._explicit_verifiers.execution_generation, generation + 1)
        self.assertEqual(len(session.__dict__.get('_pending_declared_verification_runs')), 1)

    def test_legacy_fallback_metadata_and_confirmation_bind_only_final_zero_view(self):
        from onecode.kernel.model_provider import ModelProviderError, ModelRequestAdmissionError
        from onecode.kernel.terminal_loop import _complete_planned_turn
        for final_success in (True, False):
            with self.subTest(final_success=final_success):
                (self.root / 'app.py').write_text('HEAD = 0\nVALUE = 1\nTAIL = 3\n')
                with patch.dict('os.environ', {'ONECODE_CONTEXT_PIN_BYTES': '4096'}):
                    self.session = TerminalSession(self.root, 'edit', auto_approved_for_eval=True)
                self.apply()
                self.session.execute_action(TerminalAction('read_file', path='app.py', start_line=1, end_line=1))
                calls = []
                session = self.session
                class LegacyProvider:
                    manages_model_budget = True
                    def complete(inner, prompt, calls=calls, session=session,
                                 final_success=final_success):
                        calls.append((prompt, session._last_view_plan,
                                      json.loads(json.dumps(session._request_planning))))
                        self.assertIsNone(session._last_prompt_delivery_receipt)
                        self.assertFalse(session.file_read_history['app.py']['lines'])
                        if len(calls) < 3:
                            raise ModelRequestAdmissionError('controlled reduced-view admission', planning_facts={})
                        if not final_success:
                            raise ModelProviderError('controlled no-send final', retryable=False)
                        return '{"action_type":"finish"}'
                prompt, text, error = _complete_planned_turn(LegacyProvider(), session)
                self.assertEqual([view.read_capacity for _, view, _ in calls], [15500, 7750, 0])
                for candidate_prompt, view, facts in calls:
                    self.assertEqual(candidate_prompt, view.serialize())
                    self.assertEqual(facts['context_evidence'], json.loads(view.context_evidence_json))
                    self.assertEqual(facts['view_plan_sha256'], view.plan_sha256)
                    self.assertEqual(facts['context_evidence_status'], 'admitted_candidate')
                self.assertEqual(prompt, calls[-1][0])
                self.assertFalse(session._last_view_plan.visible)
                self.assertFalse(session.file_read_history['app.py']['lines'])
                final = session._request_planning['context_evidence']['dependencies']['dependencies']
                self.assertEqual(final[0]['visible_ranges'], [])
                self.assertEqual(final[0]['missing_ranges'], [[1, 1]])
                receipt = confirmed_prompt_delivery(session)
                self.assertEqual(bool(receipt), final_success)
                if final_success:
                    self.assertIsNone(error)
                    self.assertIsNotNone(text)
                    self.assertEqual(receipt['prompt_sha256'], session._last_view_plan.prompt_sha256)
                    self.assertEqual(receipt['read_views'], [])
                    self.assertFalse(receipt.get('source_views'))
                else:
                    self.assertIsInstance(error, ModelProviderError)
                    self.assertIsNone(text)

    def test_confirmed_workingset_history_metadata_roundtrips_without_candidate_facts(self):
        from onecode.kernel.terminal_dependencies import PinPolicy
        self.session.context_pin_policy = PinPolicy(0)
        (self.root / 'other.py').write_text('TOP = 0\nOTHER = 2\nEND = 3\n')
        previous_receipt = None
        for path in ('app.py', 'other.py', 'app.py'):
            observation = self.session.execute_action(TerminalAction('read_file', path=path, start_line=2, end_line=2))
            self.assertEqual(observation.status, 'ok', observation)
            if previous_receipt is not None:
                self.session.steps[-1].evidence['prompt_delivery'] = previous_receipt
            snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
            prompt = self.session.render_turn_prompt(include_fault_hints=False,
                                                     global_read_budget_chars=snapshot.source.focus_cost)
            self.assertTrue(commit_prompt_delivery(self.session, prompt))
            previous_receipt = confirmed_prompt_delivery(self.session)
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        # The last confirmed receipt has been consumed for logging; use its
        # exact append-only form at the next action boundary, as the loop does.
        from onecode.kernel.terminal_loop import TerminalObservation, TerminalStep
        self.session.steps.append(TerminalStep(4, TerminalAction('locate_symbol', path='unused'),
            TerminalObservation('locate_symbol', 'ok'), evidence={'prompt_delivery': previous_receipt}))
        snapshot = capture_prompt_snapshot(self.session, include_fault_hints=False)
        full = render_prompt_snapshot(snapshot, 15500, True, 'full')
        zero = render_prompt_snapshot(snapshot, 0, False, 'shrink_l1')
        history = json.loads(full.context_evidence_json)['working_set']
        self.assertEqual(history, json.loads(zero.context_evidence_json)['working_set'])
        self.assertEqual(history['view_count'], 3)
        self.assertEqual(len(history['recoveries']), 1)
        self.assertEqual(history['recoveries'][0]['lines'], [2])
        self.assertEqual(history['aba_cycles'][0]['source_steps'], [1, 2, 3])
        self.assertEqual(json.loads(json.dumps(history)), history)
        self.assertEqual(full.context_evidence_json,
                         render_prompt_snapshot(snapshot, 15500, True, 'full').context_evidence_json)
        self.assertNotIn('VALUE = 1', full.context_evidence_json)

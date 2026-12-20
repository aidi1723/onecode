"""Dependency truth is independent of source residency and capacity."""
from dataclasses import replace
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from onecode.kernel.terminal_source_view import capture_source_view, allocate_source_view
from tests.test_read_modification_provenance import read, mutation, digest
from tests.test_batch1_failure_identity import run_record, command_step
from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep


def session(steps, cap=4096):
    from onecode.kernel.terminal_dependencies import PinPolicy
    return SimpleNamespace(steps=steps, workspace=Path('/workspace'), context_pin_policy=PinPolicy(cap))


def failure(text, *, path='app.py', line=2, index=1, **updates):
    detail = f'Traceback (most recent call last):\n  File "{path}", line {line}, in check\nAssertionError: bad\n'
    record = run_record(**{'source_hashes': {path: digest(text)}, 'stderr': detail, **updates})
    step = command_step(record, index)
    return replace(step, observation=replace(step.observation, stderr=detail))


def capture(steps, cap=4096, current=None):
    from onecode.kernel.terminal_dependencies import capture_dependencies
    from onecode.kernel.terminal_source_view import apply_dependency_pins
    source = capture_source_view(steps, current)
    deps = capture_dependencies(session(steps, cap), source)
    return deps, apply_dependency_pins(source, deps)


class DependenciesTests(unittest.TestCase):
    def test_policy_is_explicit_bounded_and_disabled_by_default(self):
        from onecode.kernel.terminal_dependencies import PinPolicy
        self.assertEqual(PinPolicy().pin_cap_bytes, 0)
        for invalid in (None, '', 'wrong', '-1', True, 3.5):
            self.assertEqual(PinPolicy.from_value(invalid).pin_cap_bytes, 0)
        self.assertEqual(PinPolicy.from_value('4096').pin_cap_bytes, 4096)
        self.assertEqual(PinPolicy.from_value('999999').pin_cap_bytes, 65536)

    def test_large_whole_file_and_default_read_never_become_pin(self):
        text = ('value = "' + 'x' * 70 + '"\n') * 320
        steps = [read(1, text)]
        deps, _ = capture(steps)
        self.assertEqual(deps.dependencies, ())
        steps[0] = replace(steps[0], action=replace(steps[0].action, start_line=None, end_line=None))
        self.assertFalse(capture(steps)[0].pin_lines)

    def test_broad_requested_range_clipped_by_eof_is_not_local_intent(self):
        text = 'A\nB\nC\n'
        step = read(1, text, start=2, end=3)
        step = replace(step, action=replace(step.action, end_line=1000))
        self.assertFalse(capture([step])[0].dependencies)

    def test_local_contract_and_new_focus_coexist_without_focus_loss(self):
        text = ''.join(f'VALUE_{n} = {n}\n' for n in range(1, 12))
        local = read(1, text, path='tests/test_x.py', start=4, end=5)
        focus = read(2, text, path='app.py')
        deps, source = capture([local, focus])
        self.assertEqual(len(deps.dependencies), 1)
        self.assertEqual(deps.pin_lines, (('tests/test_x.py', digest(text), frozenset({4, 5})),))
        full = allocate_source_view(source, source.full_cost)
        self.assertTrue(full.focus_complete)
        self.assertEqual({p for p, _, _ in full.visible}, {'app.py', 'tests/test_x.py'})
        first = allocate_source_view(source, source.focus_cost)
        self.assertEqual({p for p, _, _ in first.visible}, {'app.py'})
        self.assertEqual(source.focus_cost, capture_source_view([local, focus]).focus_cost)

    def test_pins_precede_ordinary_context_with_fixed_capacity_monotonicity(self):
        text = ''.join(f'VALUE_{n} = {n}\n' for n in range(1, 12))
        steps = [read(1, text, path='contract.py', start=6, end=7),
                 read(2, text, path='ordinary.py'), read(3, text, path='focus.py')]
        deps, source = capture(steps)
        prior = set()
        for capacity in range(source.full_cost + 2):
            allocation = allocate_source_view(source, capacity)
            visible = {(p, v, n) for p, v, rows in allocation.visible for n in rows}
            self.assertLessEqual(prior, visible)
            self.assertLessEqual(allocation.charged_chars, capacity)
            prior = visible
        ordered = [(source.files[i].path, n) for i, n in source.atoms]
        self.assertLess(ordered.index(('contract.py', 7)), ordered.index(('ordinary.py', 1)))
        self.assertEqual(deps, capture(steps)[0])

    def test_pin_cap_includes_escaped_unicode_wrappers_and_deduplicates(self):
        text = 'A = 1\n名字 = "\\quoted"\nC = 3\n'
        steps = [read(1, text, path='目录/contract.py', start=2, end=2),
                 read(2, text, path='目录/contract.py', start=2, end=2),
                 read(3, 'FOCUS = 1\n', path='focus.py')]
        roomy, source = capture(steps)
        self.assertGreater(roomy.pin_cost_bytes, len('名字 = "\\quoted"'))
        at, _ = capture(steps, roomy.pin_cost_bytes)
        below, _ = capture(steps, roomy.pin_cost_bytes - 1)
        self.assertTrue(at.pin_lines)
        self.assertFalse(below.pin_lines)
        self.assertEqual(at.pin_cost_bytes, roomy.pin_cost_bytes)
        self.assertEqual(len(at.pin_lines), 1)
        self.assertGreater(at.pin_cost_bytes, len(json.dumps(source.files[-1].header, ensure_ascii=False).encode()))

    def test_pin_order_follows_dependency_creation_even_when_file_reappears(self):
        text = 'A = 1\nB = 2\nC = 3\nD = 4\n'
        steps = [read(1, text, path='a.py', start=2, end=2),
                 read(2, text, path='b.py', start=2, end=2),
                 read(3, text, path='a.py', start=3, end=3),
                 read(4, 'FOCUS = 1\n', path='focus.py')]
        _, source = capture(steps)
        ordered = [(source.files[index].path, number) for index, number in source.atoms]
        self.assertEqual(ordered, [('focus.py', 1), ('a.py', 2), ('b.py', 2), ('a.py', 3)])

    def test_pin_byte_cost_exactly_counts_fixed_wrappers_and_escaped_rows(self):
        text = 'A\n名字 = "\\x"\nC\n'
        deps, source = capture([read(1, text, path='目录/contract.py', start=2, end=2),
                                read(2, 'FOCUS\n', path='focus.py')])
        pinned = next(file for file in source.files if file.path == '目录/contract.py')
        wrapper = pinned.header + '\n[... omitted]\n\n'
        row = '\n' + dict(pinned.lines)[2]
        expected = len(json.dumps(wrapper + row, ensure_ascii=False).encode()) - 2
        self.assertEqual(deps.pin_cost_bytes, expected)

    def test_residency_prose_cost_is_constant_across_capacity(self):
        from onecode.kernel.terminal_dependencies import render_dependency_residency
        text = 'A\nB\nC\n'
        deps, source = capture([read(1, text, start=2, end=2), read(2, 'FOCUS\n', path='other.py')])
        sizes = {len(json.dumps(render_dependency_residency(deps, allocate_source_view(source, capacity)),
                               ensure_ascii=False).encode()) for capacity in range(source.full_cost + 2)}
        self.assertEqual(len(sizes), 1)

    def test_dependency_plan_evidence_is_pure_json_and_reports_actual_view_ranges(self):
        from onecode.kernel.terminal_dependencies import dependency_plan_evidence
        text = 'HEADER\nSECRET_SOURCE_MARKER\nTHIRD\nTAIL\n'
        deps, source = capture([read(1, text, path='contract.py', start=2, end=3),
                                read(2, 'FOCUS\n', path='focus.py')])
        before = deepcopy(deps)
        empty = dependency_plan_evidence(deps, ())
        full = dependency_plan_evidence(deps, allocate_source_view(source, source.full_cost).visible)
        encoded = json.dumps(full, sort_keys=True)
        self.assertNotIn('SECRET_SOURCE_MARKER', encoded)
        self.assertEqual(json.loads(encoded), full)
        self.assertEqual(deps, before)
        self.assertEqual(full['schema_version'], 1)
        self.assertEqual(full['policy']['pin_cap_bytes'], 4096)
        self.assertEqual(full['dependency_snapshot_sha256'], deps.digest)
        self.assertEqual(full['pin_cost_bytes'], deps.pin_cost_bytes)
        row = full['dependencies'][0]
        self.assertEqual(row['dependency_id'], deps.dependencies[0].dependency_id)
        self.assertEqual(row['required_ranges'], [[2, 3]])
        self.assertEqual(row['visible_ranges'], [[2, 3]])
        self.assertEqual(row['missing_ranges'], [])
        self.assertEqual(row['selection_reason'], 'selected')
        self.assertTrue(row['selected_for_pin'])
        self.assertEqual(row['residency'], 'visible')
        self.assertEqual(row['evidence_refs'], list(deps.dependencies[0].evidence_refs))
        self.assertEqual(empty['dependencies'][0]['missing_ranges'], [[2, 3]])
        self.assertEqual(empty['dependencies'][0]['residency'], 'missing')
        self.assertNotIn('confirmed', encoded)

    def test_dependency_plan_evidence_keeps_disabled_policy_and_truthful_quota_status(self):
        from onecode.kernel.terminal_dependencies import dependency_plan_evidence
        text = 'A\nB\nC\n'
        steps = [read(1, text, start=2, end=2), read(2, 'FOCUS\n', path='other.py')]
        for cap, reason in ((0, 'disabled'), (1, 'quota_exceeded')):
            deps, source = capture(steps, cap)
            full = dependency_plan_evidence(deps, allocate_source_view(source, 15500).visible)
            self.assertEqual(full['policy']['pin_cap_bytes'], cap)
            row = full['dependencies'][0]
            self.assertEqual(row['selection_reason'], reason)
            self.assertFalse(row['selected_for_pin'])
            self.assertEqual(row['visible_ranges'], [[2, 2]])
            self.assertEqual(row['residency'], 'visible')
            self.assertEqual(row['missing_ranges'], [])

    def test_dependency_plan_evidence_keeps_released_identity_without_mutating_receipts(self):
        from onecode.kernel.terminal_dependencies import dependency_plan_evidence
        text = 'A\nB\nC\n'
        passed = command_step(run_record(passed=True, source_hashes={'app.py': digest(text)}, run_id='pass'), 3)
        deps, _ = capture([read(1, text), failure(text, index=2), passed])
        evidence = dependency_plan_evidence(deps, ())
        row = evidence['dependencies'][0]
        self.assertEqual(row['released_by'], 'pass')
        self.assertEqual(row['selection_reason'], 'released')
        self.assertEqual(row['release_predicate'], 'covering_verified_pass')
        self.assertFalse(row['selected_for_pin'])

    def test_multifocus_minimum_union_and_long_line_have_priority_over_pins(self):
        from tests.test_focus_read_backfill import batch
        text = 'A\nB\nC\n'
        focus = batch([read(2, 'X' * 2000 + '\n', path='a.py'),
                       read(2, 'SHORT\n', path='b.py')], 2)
        deps, source = capture([read(1, text, path='contract.py', start=2, end=2), focus])
        self.assertTrue(deps.pin_lines)
        self.assertFalse(allocate_source_view(source, 500).visible)
        at = allocate_source_view(source, source.minimum_focus_cost)
        self.assertEqual({path for path, _, _ in at.visible}, {'a.py', 'b.py'})

    def test_minimum_focus_plus_pin_is_not_claimed_as_full_focus_coexistence(self):
        from onecode.kernel.terminal_dependencies import render_dependency_residency
        text = 'A\nB\nC\n'
        steps = [read(1, text, path='contract.py', start=2, end=2),
                 read(2, 'SHORT\n' + 'X' * 3000 + '\n', path='focus.py')]
        deps, source = capture(steps)
        self.assertLess(source.minimum_focus_cost + deps.pin_cost_bytes, 500)
        allocation = allocate_source_view(source, 500)
        self.assertFalse(allocation.focus_complete)
        self.assertEqual(allocation.visible, (('focus.py', digest('SHORT\n' + 'X' * 3000 + '\n'), frozenset({1})),))
        self.assertIn('missing', render_dependency_residency(deps, allocation))

    def test_overlapping_focus_deduplicates_pin_rows_and_wrapper_cost(self):
        text = 'A\nB\nC\n'
        deps, source = capture([read(1, text, start=2, end=2), read(2, text)])
        self.assertEqual(deps.pin_cost_bytes, 0)
        self.assertEqual(len(source.atoms), 3)

    def test_untrusted_or_unbound_traceback_never_creates_dependency(self):
        text = 'A = 1\nB = 2\nC = 3\n'
        bad = failure(text, trusted_runner=False)
        self.assertFalse(capture([read(1, text), bad])[0].dependencies)
        missing = replace(bad, evidence={})
        self.assertFalse(capture([missing])[0].dependencies)
        unbound = failure(text, path='outside.py')
        record = run_record(source_hashes={'app.py': digest(text)}, stderr=unbound.observation.stderr)
        unbound = replace(unbound, evidence={'verification_run': record.to_dict()})
        self.assertFalse(capture([unbound])[0].dependencies)
        unknown_hash = failure(text, source_hashes={'app.py': 'legacy-unknown'})
        self.assertFalse(capture([unknown_hash])[0].dependencies)

    def test_verified_frame_without_fetched_source_remains_pending(self):
        from onecode.kernel.terminal_dependencies import render_dependency_residency
        text = 'A = 1\nB = 2\nC = 3\n'
        deps, source = capture([failure(text)])
        self.assertEqual(len(deps.dependencies), 1)
        self.assertFalse(deps.pin_lines)
        self.assertIn('pending', render_dependency_residency(deps, allocate_source_view(source, 15500)))

    def test_verified_frame_uses_bound_run_stream_not_observation_lookalike(self):
        text = 'A\nB\nC\n'
        step = failure(text)
        step = replace(step, observation=replace(step.observation, stderr='File "other.py", line 1, in fake'))
        deps, _ = capture([read(1, text), step])
        self.assertEqual([(dep.path, dep.lines) for dep in deps.dependencies], [('app.py', frozenset({2}))])

    def test_absolute_frame_requires_exact_workspace_manifest_membership(self):
        text = 'A\nB\nC\n'
        for path, expected in (('/workspace/app.py', True), ('/outside/app.py', False)):
            step = failure(text)
            record = run_record(source_hashes={'app.py': digest(text)}, stderr=f'  File "{path}", line 2, in check')
            step = replace(step, evidence={'verification_run': record.to_dict()})
            self.assertEqual(bool(capture([read(1, text), step])[0].pin_lines), expected)

    def test_failure_dependency_survives_edit_and_unrelated_or_cross_environment_pass(self):
        old, new = 'A = 1\nB = 2\nC = 3\n', 'A = 1\nB = 4\nC = 3\n'
        first = failure(old, index=2)
        for changes in ({'ids': ('other.ok',)}, {'environment_id': 'sandbox'},
                        {'test_hashes': {'tests/test_app.py': 'other'}}, {'trusted_runner': False}):
            passed = command_step(run_record(passed=True, source_hashes={'app.py': digest(new)}, **changes), 4)
            deps, source = capture([read(1, old), first, mutation(3, old, new), passed], current={'app.py': digest(new)})
            self.assertTrue(any(not dep.released_by for dep in deps.dependencies))
            self.assertFalse(deps.pin_lines)
            from onecode.kernel.terminal_dependencies import render_dependency_residency
            self.assertIn('stale', render_dependency_residency(deps, allocate_source_view(source, 15500)))

    def test_covering_pass_releases_failure_even_after_source_edit(self):
        old, new = 'A = 1\nB = 2\nC = 3\n', 'A = 1\nB = 4\nC = 3\n'
        passed = command_step(run_record(('python3', '-m', 'unittest', 'discover'), passed=True,
            ids=('test_app.value', 'other.ok'), source_hashes={'app.py': digest(new)}, run_id='cover'), 4)
        deps, _ = capture([read(1, old), failure(old, index=2), mutation(3, old, new), passed])
        self.assertEqual(deps.dependencies[0].released_by, 'cover')
        self.assertFalse(deps.pin_lines)

    def test_declared_verifier_failures_and_covering_pass_use_append_only_step_evidence(self):
        old, new = 'A\nB\nC\n', 'A\nREPAIRED\nC\n'
        failed = run_record(source_hashes={'app.py': digest(old)},
                            stderr='  File "app.py", line 2, in work\nAssertionError: bad')
        failed_step = TerminalStep(2, TerminalAction('finish'), TerminalObservation('finish', 'error'),
            evidence={'declared_verification_runs': [{'verifier_id': 'target', 'status': 'failed',
                'revision_current': True, 'verification_run': failed.to_dict()}]})
        deps, _ = capture([read(1, old), failed_step])
        self.assertEqual(len(deps.dependencies), 1)
        passed = run_record(passed=True, source_hashes={'app.py': digest(new)}, run_id='declared-pass')
        for current in (False, True):
            passed_step = TerminalStep(4, TerminalAction('finish'), TerminalObservation('finish', 'ok'),
                evidence={'declared_verification_runs': [{'verifier_id': 'target', 'status': 'passed',
                    'revision_current': current, 'verification_run': passed.to_dict()}]})
            deps, _ = capture([read(1, old), failed_step, mutation(3, old, new), passed_step])
            self.assertEqual(deps.dependencies[0].released_by, 'declared-pass' if current else '')

    def test_declared_failed_rows_cannot_claim_a_pass_from_mismatched_status(self):
        text = 'A\nB\nC\n'
        step = failure(text)
        passing = run_record(passed=True, source_hashes={'app.py': digest(text)}, run_id='invalid')
        bad = TerminalStep(3, TerminalAction('finish'), TerminalObservation('finish', 'error'),
            evidence={'declared_verification_runs': [{'verifier_id': 'target', 'status': 'failed',
                'revision_current': True, 'verification_run': passing.to_dict()}]})
        deps, _ = capture([read(1, text), step, bad])
        self.assertFalse(deps.dependencies[0].released_by)

    def test_explicit_range_persists_eviction_and_version_change(self):
        from onecode.kernel.terminal_dependencies import render_dependency_residency
        old, new = 'A = 1\nB = 2\nC = 3\n', 'A = 1\nB = 4\nC = 3\n'
        steps = [read(1, old, start=2, end=2), read(2, 'OTHER = 1\n', path='other.py')]
        deps, source = capture(steps)
        self.assertIn('missing', render_dependency_residency(deps, allocate_source_view(source, 0)))
        steps.append(mutation(3, old, new))
        changed, source = capture(steps, current={'app.py': digest(new)})
        self.assertEqual(changed.dependencies[0].dependency_id, deps.dependencies[0].dependency_id)
        self.assertFalse(changed.dependencies[0].released_by)
        self.assertIn('stale', render_dependency_residency(changed, allocate_source_view(source, 15500)))

    def test_quota_failure_is_not_resolution_and_never_skips_to_smaller_pin(self):
        from onecode.kernel.terminal_dependencies import render_dependency_residency
        large = 'HEAD\n' + 'X' * 2000 + '\nTAIL\n'
        steps = [read(1, large, path='a.py', start=2, end=2),
                 read(2, 'A\nB\nC\n', path='b.py', start=2, end=2),
                 read(3, 'FOCUS\n', path='focus.py')]
        deps, source = capture(steps, 500)
        self.assertFalse(deps.pin_lines)
        self.assertTrue(all(not dep.released_by for dep in deps.dependencies))
        self.assertIn('quota_exceeded', render_dependency_residency(deps, allocate_source_view(source, 0)))

    def test_applied_source_is_l2_and_keeps_origin_without_fake_read(self):
        from onecode.kernel.terminal_applied_source import AppliedPatchSource
        before, after = 'OLD = 1\nKEEP = 2\n', 'NEW = 3\nKEEP = 2\n'
        step = mutation(1, before, after)
        applied = AppliedPatchSource('app.py', digest(before), digest(after), 2, ((1, 'NEW = 3'),))
        step = replace(step, observation=replace(step.observation, applied_sources=(applied,)))
        source = capture_source_view([step], {'app.py': digest(after)})
        view = allocate_source_view(source, 15500)
        self.assertEqual(view.visible, (('app.py', digest(after), frozenset({1})),))
        self.assertEqual(view.origins, (('app.py', digest(after), 'applied_patch', frozenset({1})),))
        self.assertFalse(view.requested_focus)
        self.assertEqual(step.observation.read_events, ())
        self.assertNotIn('KEEP = 2', str(view.slots))
        self.assertFalse(allocate_source_view(capture_source_view([step], {'app.py': 'different'}), 15500).visible)
        rolled_back = replace(step, evidence={'hard_gate_rollback': {'triggered': True, 'restored_files': ['app.py']}})
        self.assertFalse(allocate_source_view(capture_source_view([rolled_back]), 15500).visible)

    def test_applied_source_failed_or_hash_mismatch_is_not_eligible(self):
        from onecode.kernel.terminal_applied_source import AppliedPatchSource
        before, after = 'OLD\nKEEP\n', 'NEW\nKEEP\n'
        base = mutation(1, before, after)
        fragment = AppliedPatchSource('app.py', digest(before), digest(after), 2, ((1, 'NEW'),))
        for obs in (replace(base.observation, status='error', applied_sources=(fragment,)),
                    replace(base.observation, content_changes={}, applied_sources=(fragment,))):
            self.assertFalse(allocate_source_view(capture_source_view([replace(base, observation=obs)]), 15500).visible)


if __name__ == '__main__':
    unittest.main()

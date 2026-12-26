"""Single I/O capture boundary followed by immutable, side-effect-free turn views."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import re
from typing import Any

from onecode.kernel.terminal_source_view import (
    SourceViewSnapshot, capture_source_view, allocate_source_view, render_source_notes, partition_source_slot,
    apply_dependency_pins,
)
from onecode.kernel.terminal_dependencies import (
    DependencySnapshot, capture_dependencies, render_dependency_residency, dependency_plan_evidence,
)
from onecode.kernel.terminal_workingset import WorkingSetObservation, capture_working_set, format_working_set
from onecode.kernel.terminal_view_plan import ContextBlock, ViewPlan
from onecode.kernel.terminal_semantic_view import SemanticViewSnapshot, capture_semantic_view, render_semantic_view
from onecode.kernel.verification_failure import step_verification_run
from onecode.kernel.terminal_restoration_view import build_restoration_view, RestorationView


def _capture_restoration_view(session: Any) -> RestorationView:
    from onecode.kernel.verifier_inputs import snapshot_verifier_inputs

    revision = None
    alerts = session._evidence_state.get('regression_alerts', {})
    if any(isinstance(row, dict) and row.get('restoration') for row in alerts.values()):
        try:
            inputs = snapshot_verifier_inputs(session.workspace)
            revision = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        except (OSError, ValueError, RuntimeError):
            pass  # Unknown current revision must never claim a successful equality check.
    gate = getattr(session, '_explicit_verifiers', None)
    gate_revision = getattr(gate, '_revision', None)
    declared_revision = (hashlib.sha256(json.dumps(gate_revision, sort_keys=True).encode()).hexdigest()
                         if gate is not None and isinstance(gate_revision, dict) and not gate.integrity_error else None)
    return build_restoration_view(session.steps, session._evidence_state, revision,
        declared_results=getattr(gate, 'results', ()), declared_revision=declared_revision)


@dataclass(frozen=True)
class SourceSlot:
    index: int


@dataclass(frozen=True)
class ConfirmedRead:
    path: str
    version: str
    lines: frozenset[int]


@dataclass(frozen=True)
class TerminalPromptSnapshot:
    state_revision: str
    items: tuple[ContextBlock | SourceSlot, ...]
    source: SourceViewSnapshot
    confirmed: tuple[ConfirmedRead, ...]
    rule_keys: tuple[str, ...]
    compact_rule_keys: tuple[str, ...]
    step_count: int
    resource_text: str
    recovery_text: str
    semantic: SemanticViewSnapshot
    dependencies: DependencySnapshot
    working_set: WorkingSetObservation


def _identity(step: Any) -> str:
    run = step_verification_run(step)
    if run is None:
        data = [step.turn_index, step.action.to_dict(), step.observation.environment_id]
    else:
        data = [run.run_id, run.command, run.cwd, run.environment_id, run.selection,
                dict(run.source_hashes), dict(run.test_hashes)]
    return 'obligation:' + hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _revision_digest(run: Any) -> str:
    payload = {'source_hashes': dict(run.source_hashes), 'test_hashes': dict(run.test_hashes)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]


_UNITTEST_TIMING_RE = re.compile(r'^(Ran \d+ tests? in )\d+(?:\.\d+)?s\b', re.MULTILINE)
_PYTEST_TIMING_RE = re.compile(r'^(={3,}.*\bin )\d+(?:\.\d+)?s(\s*={3,})$', re.MULTILINE)


def _normalize_obligation_diagnostic(diagnostic: str) -> str:
    text = _UNITTEST_TIMING_RE.sub(r'\1<time>', diagnostic)
    return _PYTEST_TIMING_RE.sub(r'\1<time>\2', text)


def _obligation_blocks(session: Any) -> tuple[tuple[ContextBlock, ...], dict[int, str]]:
    from onecode.kernel import terminal_loop as loop
    from onecode.kernel.terminal_prompt_projection import _post_edit_operation_failures
    from onecode.kernel.terminal_verification import format_failure_output

    blocks_by_key: dict[str, ContextBlock] = {}
    references: dict[int, str] = {}
    failures = _post_edit_operation_failures([
        step for step in session.steps if not loop._explicit_verifiers_resolve_failure(session, step)])
    for step in failures:
        key = _identity(step)
        references[step.turn_index] = key
        run = step_verification_run(step)
        if run is not None:
            facts: dict[str, Any] = {
                'run_id': run.run_id, 'command': list(run.command), 'cwd': run.cwd,
                'environment': run.environment_id, 'selection': list(run.selection),
                'revision': _revision_digest(run),
                'not_passed': [row.test_id for row in run.outcomes if row.status != 'passed'],
                'complete': run.completed,
            }
            if run.errors:
                facts['errors'] = list(run.errors)
        else:
            obs = step.observation
            facts = {'turn': step.turn_index, 'command': list(step.action.command), 'path': step.action.path,
                     'reason': obs.reason, 'exit_code': obs.exit_code, 'environment': obs.environment_id}
        diagnostic = _normalize_obligation_diagnostic(
            format_failure_output(step.observation.stdout or step.observation.output,
                                  step.observation.stderr, max_chars=2400))
        blocks_by_key.setdefault(
            key,
            ContextBlock(key, 0, '- ' + json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                         + ('\n  Diagnostic:\n' + diagnostic if diagnostic else '')),
        )
    return tuple(blocks_by_key.values()), references


def _format_revision_changes(content_changes: dict[str, Any]) -> str:
    parts: list[str] = []
    for path, change in sorted(content_changes.items()):
        if isinstance(change, dict):
            before = str(change.get('before_sha256') or '')[:12]
            after = str(change.get('after_sha256') or '')[:12]
            parts.append(f'{path}:{before}->{after}')
        else:
            parts.append(f'{path}:{change}')
    return ', '.join(parts)


def _action_and_rule_blocks(session: Any, read_only: bool) -> list[ContextBlock]:
    from onecode.kernel import terminal_loop as loop

    command = loop._prompt_command_example(session)
    pin_enabled = session.context_pin_policy.pin_cap_bytes > 0
    read_action_line = (
        '2. Read File: {"action_type":"read_file","path":"...","start_line":1,"end_line":32,"explanation":"..."} (or "paths":["a.py",{"path":"b.py","start_line":1,"end_line":32}] <=4; prefer <=32 lines/file)'
        if pin_enabled
        else '2. Read File: {"action_type":"read_file","path":"...","explanation":"..."} (reads up to 300 lines by default; optional "start_line"/"end_line" for >250L files, or "paths":["a.py","b.py",{"path":"c.py","start_line":1,"end_line":120}] STRICTLY <=4 items — NEVER pass >4 paths; skip __init__.py)'
    )
    action_lines = [
        "\nAvailable Actions (strict JSON with 'action_type'):",
        f'1. Command: {{"action_type":"command","command":{command},"explanation":"..."}}',
        read_action_line,
        *([] if read_only else [
            '3. Write File: {"action_type":"write_file","path":"...","content":"...","explanation":"..."}',
            '4. Patch: {"action_type":"patch","path":"...","search_block":"<exact>","replace_block":"<fixed>","explanation":"..."} (or "patches":[...] <=12)',
        ]),
        '5. Locate Symbol: {"action_type":"locate_symbol","path":"<symbol>","explanation":"..."}',
        '6. Finish: {"action_type":"finish","explanation":"..."}',
    ]
    verification_rule = loop._verification_rule(session)
    unavailable = sorted(getattr(session, "unavailable_runners", ()) or ())
    env_note = "- Env: Use workspace-relative paths (/workspace in Docker); avoid pipes masking exit codes."
    if unavailable:
        env_note += f" Unavailable: {', '.join(unavailable)}."
    rules = [
        '\nRules & Policies:',
        ('- Anti-tamper: All workspace files are read-only, including tests and implementation files.' if read_only else
         '- Anti-tamper: All test files (tests/, *_test.go, *.test.ts, *.spec.js, etc.) are strictly immutable. Only patch non-test implementation source files.'),
        env_note,
        verification_rule,
        ("- Finish: Submit 'finish' once analysis is complete; distinguish inspected code from executed verification."
         if read_only else
         "- Finish: Submit 'finish' once target verification passes (or if blocked); report actual evidence."),
    ]
    result = [
        ContextBlock('action_schema', 0, '\n'.join(action_lines)),
        ContextBlock('rules', 0, '\n'.join(rules)),
    ]
    if session.verifier_spec is not None:
        target_cmd = ' '.join(session.verifier_spec.command)
        if target_cmd not in verification_rule:
            result.append(ContextBlock('target_contract', 0,
                f'- Declared target verification: {target_cmd}. Partial tests are local evidence; completion requires current target verification.'))
    if session._explicit_verifiers is not None and session.verifier_specs:
        result.append(ContextBlock('explicit_contract', 0, session._explicit_verifiers.prompt()))
    if read_only:
        guidance = '\n'.join([
            'Working-Set Guidance:',
            "- Navigation: Use 'locate_symbol' for definitions/imports (Python AST includes callers).",
            (
                "- Window: Source view is stateless (~15.5K chars); prefer narrow 'read_file' ranges (<=32 lines) over repeated full-file reads, then submit 'finish' once findings are clear."
                if pin_enabled
                else "- Window: Source view is stateless (~15.5K chars); batch related files <=250 lines in one 'paths' call, use targeted line ranges for large files (>250 lines), and submit 'finish' once findings are clear."
            ),
        ])
    elif pin_enabled:
        guidance = '\n'.join([
            'Working-Set Guidance:',
            "- Navigation & Editing: Use 'locate_symbol' for definitions/imports (Python AST includes callers). Use 'write_file' only for new files; use targeted 'patch' on existing files.",
            "- Stateless Window (~15.5K chars): Broad multi-file or full-file re-reads evict earlier files. Run the declared verification command early to get exact failing test names and line anchors.",
            "- Narrow Reads & Finish: Read <=32-line slices on one target file at a time (<=32 lines qualifies for cross-turn retention when pinning is enabled); patch and verify incrementally rather than re-reading all files at once, then submit 'finish' promptly.",
        ])
    else:
        guidance = '\n'.join([
            'Working-Set Guidance:',
            "- Navigation & Editing: Use 'locate_symbol' for definitions/imports (Python AST includes callers). Use 'write_file' only for new files; use targeted 'patch' on existing files.",
            "- Stateless Window (~15.5K chars) & Batch Reads: For files <=250 lines, omit start_line/end_line and batch at most 4 files (STRICTLY <=4 items per 'paths' call; skip trivial __init__.py) instead of paginating in small chunks. If a file is clipped or evicted, read ONLY a narrow <=32-line slice of the missing lines instead of re-reading full files (<=32 lines also qualifies when pinning is enabled). Run the declared verification command early to get exact failing test names and line anchors.",
            "- Atomic Multi-File Patch & Finish: Once root causes are clear across relevant files, apply all independent fixes in one atomic 'patches' call (<=12 hunks) rather than patching one file at a time, verify with the declared command, and submit 'finish' promptly.",
        ])
    result.append(ContextBlock('workflow_guidance', 3, guidance))
    return result


def _historical_baseline_block(session: Any, has_local_verification: bool) -> ContextBlock | None:
    if session.baseline_handoff.get('status') != 'validated_historical':
        return None
    handoff = session.baseline_handoff
    run = session.baseline_verification
    prefix = 'Historical baseline (external environment; not current acceptance): '
    if has_local_verification:
        summary = {
            'current_acceptance': False,
            'superseded_by_local_run': True,
            'environment': handoff.get('environment_id') or (run.environment_id if run else ''),
            'run_id': handoff.get('run_id') or (run.run_id if run else ''),
            'status': handoff.get('status', ''),
            'passed': handoff.get('passed'),
            'total': handoff.get('total'),
        }
        return ContextBlock('historical_baseline', 0,
            prefix + json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(',', ':')))
    if run is not None:
        baseline: dict[str, Any] = {
            key: handoff[key]
            for key in ('status', 'passed', 'total', 'failed_ids', 'current_acceptance')
            if key in handoff
        }
        baseline['identity'] = {
            'run_id': run.run_id, 'command': list(run.command), 'cwd': run.cwd,
            'environment': run.environment_id, 'selection': list(run.selection),
            'source_hashes': dict(run.source_hashes), 'test_hashes': dict(run.test_hashes),
        }
    else:
        baseline = dict(handoff)
    return ContextBlock('historical_baseline', 0,
        prefix + json.dumps(baseline, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def _history_items(session: Any, start: int, references: dict[int, str], compact_history: bool) -> list[ContextBlock | SourceSlot]:
    from onecode.kernel.terminal_history import compact_verification_history
    from onecode.kernel.terminal_verification import format_failure_output
    from onecode.kernel import terminal_loop as loop

    recent = session.steps[start:]
    compacted = compact_verification_history(recent) if compact_history else {}
    result: list[ContextBlock | SourceSlot] = [ContextBlock('history_header', 0, '\nExecution History:')]
    for offset, step in enumerate(recent):
        index = start + offset
        action, obs = step.action, step.observation
        key = f'history:{index}'
        rows = [f'Turn {step.turn_index}: Action={action.action_type} Status={obs.status}']
        if obs.reason:
            rows.append('  Reason: ' + obs.reason)
        reference = references.get(step.turn_index)
        if action.action_type == 'command':
            if reference:
                rows.append(f'  Obligation: {reference[:23]}')
            else:
                rows.append(f"  Command: {' '.join(action.command)} (exit_code={obs.exit_code})")
            if not obs.read_events and not reference:
                feedback = compacted.get(offset) or format_failure_output(obs.stdout, obs.stderr, max_chars=2400)
                if feedback:
                    rows.append('  Command output:\n' + feedback)
        elif action.action_type == 'read_file':
            rows.append(f'  Read {action.path}')
            if diagnostic := loop._compact_read_failure_summary(obs):
                rows.append('  Partial read results: ' + diagnostic)
            elif obs.status != 'ok' and obs.stderr:
                rows.append('  Read diagnostics: ' + obs.stderr)
            # Successful context recovery is a coverage fact, not repeated stderr.
        elif action.action_type in {'patch', 'write_file'}:
            rows.append(f'  {action.action_type.capitalize()} path={action.path} status={obs.status}')
            if obs.changed_paths is not None:
                rows.append('  Observed file changes: ' + (', '.join(obs.changed_paths) or 'none'))
            if obs.content_changes:
                rows.append('  Revision changes: ' + _format_revision_changes(obs.content_changes))
            if obs.status != 'ok':
                rows.append('  Failure: ' + format_failure_output(obs.stdout or obs.output, obs.stderr, max_chars=2400))
            elif 'Cross-Module Coupling Alert' in (obs.output or ''):
                result.append(ContextBlock(key + ':advice', 3, '[Historical conditional suggestion]\n' + obs.output))
        elif action.action_type == 'locate_symbol':
            rows.append(f'  LocateSymbol {action.path}')
            rows.append(format_failure_output(obs.stdout or obs.output, obs.stderr,
                                             max_chars=4000 if index == len(session.steps) - 1 else 600))
        else:
            if feedback := format_failure_output(obs.stdout or obs.output, obs.stderr, max_chars=2400):
                rows.append('  Feedback:\n' + feedback)
        result.append(ContextBlock(key, 0, '\n'.join(rows), reference=reference))
        if action.action_type == 'read_file' or obs.read_events or getattr(obs, 'applied_sources', ()):
            result.append(SourceSlot(index))
    return result


def capture_prompt_snapshot(session: Any, *, include_fault_hints: bool = True,
                            compact_history: bool = True) -> TerminalPromptSnapshot:
    """Perform I/O and fact checks once before any candidate view is planned.

    This is the explicit measurement boundary. It may refresh version/verification
    caches; the immutable result, not the live session, is used by all candidates.
    """
    from onecode.kernel import terminal_loop as loop
    from onecode.kernel import terminal_prompt_projection as projection
    from onecode.kernel.execution_scope import ExecutionScope
    from onecode.kernel.model_budget import current_model_budget

    current_versions = projection.refresh_read_versions(session)
    semantic = capture_semantic_view(session)
    read_only = session.execution_scope == ExecutionScope.READ_ONLY
    start = max(0, len(session.steps) - projection._RECENT_HISTORY_WINDOW)
    source = capture_source_view(session.steps, current_versions, history_window_start=start)
    dependencies = capture_dependencies(session, source)
    source = apply_dependency_pins(source, dependencies)
    items: list[ContextBlock | SourceSlot] = []
    def add(key: str, level: int, text: str) -> None:
        if text:
            items.append(ContextBlock(key, level, text))
    working_set = capture_working_set(session.steps, getattr(session, '_last_prompt_delivery_receipt', None))
    add('workingset_facts', 3, format_working_set(working_set))
    add('task', 0, '\n'.join(['You are the OneCode Autonomous Terminal Agent in an active exploration loop.',
                             f'User Task: {session.task}', f'Current Turn: {len(session.steps) + 1} of {session.max_turns}']))
    protected_files = getattr(session, 'protected_files', ())
    if protected_files:
        add('protected_files', 0,
            'Protected Files Policy (enforced): Do NOT modify these task-protected file(s): '
            + ', '.join(sorted(protected_files))
            + '. Preset test files are also strictly immutable. If task constraints conflict and no valid unblocked change exists, submit finish to halt for human clarification.')
    modified = set(session._evidence_state.get('modified', set()))
    add('manifest', 0, loop._workspace_file_manifest(session.workspace, modified))
    add('contracts_advice', 3, loop._build_code_contract_checklist(session))
    if session.unavailable_runners:
        add('environment', 0, 'Environment Facts (persisted across turns): unavailable runner(s): ' + ', '.join(sorted(session.unavailable_runners))
            + '. Do not retry unavailable runners; use an available validation command.')
    if loop.is_governance_enabled() and session._evidence_state.get('workload_envelope') is None:
        session._evidence_state['workload_envelope'] = loop.compute_terminal_workload_envelope(session.workspace)
    envelope = session._evidence_state.get('workload_envelope') or {}
    if loop.is_governance_enabled() and not read_only and len(session.steps) <= 1 and session.max_turns < int(envelope.get('recommended_min_turns', 0)):
        label = 'Turn Budget Advisory'
        add('turn_advice', 3, f"{label}: {envelope['file_count']} files; recommended_min_turns={envelope['recommended_min_turns']}; configured={session.max_turns}.")
    if loop.is_governance_enabled() and not read_only and not session.steps and (int(envelope.get('complexity_tier', 2)) >= 3 or int(envelope.get('test_contract_count', 0)) > 0):
        add('pre_action_guard', 0, "Pre-Action Stage 1 Guard: Before mutating code ('patch'/'write_file'), inspect target implementation and test contract or run baseline verification first.")
    items.extend(_action_and_rule_blocks(session, read_only))
    has_local_verification = any(step_verification_run(step) is not None for step in session.steps)
    if baseline_block := _historical_baseline_block(session, has_local_verification):
        # Historical external environment remains distinct even after local pass.
        items.append(baseline_block)
        if not has_local_verification:
            add('baseline_advice', 3, 'Inspect baseline failures before selecting relevant reads; verify the edited revision with the declared target.')
    if include_fault_hints:
        hints: list[str] = []
        loop._append_fault_localization_hints(session, hints)
        add('fault_hint', 3, '\n'.join(hints))
    pending = loop._extract_pending_contract_targets(session, limit=4)
    restoration_view = _capture_restoration_view(session)
    broad_read_eviction_risk = (
        session.context_pin_policy.pin_cap_bytes > 0
        or source.full_cost > projection._GLOBAL_READ_PROMPT_BUDGET
    )
    directive = loop._status_directive(session.steps, session.workspace, max_turns=session.max_turns,
        command_modified_files=session.command_modified_files, last_command_mod_turn=session.last_command_mod_turn,
        initial_git_status=session._initial_git_status, sandbox_denied=session.sandbox_denied,
        pending_targets=pending, unavailable_runners=session.unavailable_runners,
        current_modified_paths=sorted(session._evidence_state['modified']),
        verification_current=projection._status_current_verification(session),
        target_declared=session.verifier_spec is not None or bool(session.verifier_specs),
        finish_runs_verifiers=bool(session.verifier_specs), execution_scope=session.execution_scope.value,
        restoration_view=restoration_view,
        broad_read_eviction_risk=broad_read_eviction_risk,
        milestone_intermediate=bool(getattr(session, 'milestone_intermediate', False)),
        delivered_lines_by_version={(path, history['version']): set(history['lines']) for path, history in session.file_read_history.items()})
    add('status', 0, '\n' + directive if directive else '')
    add('spatial_advice', 3, loop._spatial_dynamics_directive(session))
    advisory: list[str] = []
    if session.steps and loop.is_governance_enabled():
        latest = session.spatial_trajectory[-1] if session.spatial_trajectory else {}
        advisory = loop._collect_execution_advisories(session, latest, session.steps[-1], pending_targets=pending)
        if advisory:
            label = 'Execution Advisories'
            add('governance_advice', 3, f'\n{label}:\n' + '\n'.join('- ' + row for row in advisory))
    obligations, references = _obligation_blocks(session)
    for label, value in [('Observed broken exports (required interface repair)', session.broken_exports),
                         ('Observed public signature changes (review compatibility)', session.signature_drifts)]:
        if value:
            add(label, 0, label + ': ' + json.dumps(value, ensure_ascii=False))
    if obligations:
        add('obligations_header', 0, '\nUnresolved execution obligations (same authority as the finish gate):')
        items.extend(obligations)
    alerts: list[str] = []
    loop._append_regression_alerts(session, alerts, restoration_view=restoration_view)
    add('regressions', 0, '\n'.join(alerts))
    if session.steps:
        carried = [index for index in source.slot_indices if index < start]
        if carried:
            add('carried_header', 0, '\nCarried Read Files:')
            items.extend(SourceSlot(index) for index in carried)
        items.extend(_history_items(session, start, references, compact_history))
    confirmed = tuple(ConfirmedRead(path, entry['version'], frozenset(entry['lines']))
                      for path, entry in list(session.file_read_history.items())[-16:] if entry['delivered'])
    resource = ''
    if budget := current_model_budget():
        facts = budget.snapshot()
        resource = '\nModel resource budget: ' + json.dumps({key: facts[key] for key in (
            'remaining_tokens', 'remaining_cost_usd', 'minimum_output_tokens')}, sort_keys=True, separators=(',', ':'))
    recovery = ('\nOutput recovery: ' + loop._output_recovery_guidance(session.output_recovery_state.last_boundary)
                if session.output_recovery_state.last_boundary is not None else '')
    rule_keys = tuple(loop._classify_advisory_rule_keys(advisory, directive))
    compact_keys = tuple(loop._classify_advisory_rule_keys([], directive))
    payload = [source.digest,
               [(item.key, item.level, item.text, item.reference) if isinstance(item, ContextBlock)
                else ('slot', item.index) for item in items],
               [(row.path, row.version, sorted(row.lines)) for row in confirmed],
               resource, recovery, rule_keys, compact_keys, len(session.steps), repr(semantic), dependencies.digest,
               repr(working_set)]
    revision = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
    return TerminalPromptSnapshot(revision, tuple(items), source, confirmed,
        rule_keys, compact_keys, len(session.steps), resource, recovery, semantic, dependencies, working_set)


def render_prompt_snapshot(snapshot: TerminalPromptSnapshot, capacity: int, include_auxiliary: bool, stage: str) -> ViewPlan:
    """No session, filesystem, environment, provider or mutable receipt access."""
    allocation = allocate_source_view(snapshot.source, capacity)
    slots = dict(allocation.slots)
    blocks: list[ContextBlock] = []
    if residency := render_dependency_residency(snapshot.dependencies, allocation):
        blocks.append(ContextBlock('dependency_residency', 0, residency))
    for item in snapshot.items:
        if isinstance(item, SourceSlot):
            if text := slots.get(item.index):
                for part, (level, chunk) in enumerate(partition_source_slot(snapshot.source, item.index, text)):
                    blocks.append(ContextBlock(f'source:{item.index}:{part}', level, chunk))
        elif item.level != 3 or include_auxiliary:
            blocks.append(item)
    if include_auxiliary:
        for index, (slot, text) in enumerate(render_source_notes(snapshot.source, allocation)):
            blocks.append(ContextBlock(f'source_note:{slot}:{index}', 3, text))
        if summary := render_semantic_view(snapshot.semantic, allocation.slots):
            blocks.append(ContextBlock('semantic_advice', 3, summary))
    visible = {(path, version): lines for path, version, lines in allocation.visible}
    if snapshot.confirmed:
        rows = ['\nRead history (confirmed; current view may omit):']
        for confirmed in snapshot.confirmed:
            shown = len(confirmed.lines & visible.get((confirmed.path, confirmed.version), frozenset()))
            rows.append(f'- {confirmed.path} @{confirmed.version[:8]}: conf={len(confirmed.lines):06d} vis={shown:06d} omit={len(confirmed.lines)-shown:06d}')
        blocks.append(ContextBlock('read_history', 0, '\n'.join(rows)))
        if include_auxiliary:
            blocks.append(ContextBlock('read_recovery_advice', 3, 'Only missing historical lines permit context recovery, not new exploration; a fully visible range is a repeat.'))
    if snapshot.resource_text:
        blocks.append(ContextBlock('resource_budget', 0, snapshot.resource_text))
    if snapshot.recovery_text:
        blocks.append(ContextBlock('output_recovery', 0, snapshot.recovery_text))
    omitted = sum(len(lines) for _, _, lines in allocation.omissions)
    empty_label = 'No source view fits' if not allocation.visible else 'Source view present'
    blocks.append(ContextBlock('view_capacity', 0,
        f'Read view reduced/available: cap={capacity:07d} omit={omitted:06d}; {empty_label} (omitted!=delivered).'))
    blocks.append(ContextBlock('response_contract', 0, '\nRespond with one JSON action object.'))
    # Metadata is bound to this exact candidate, never serialized into the prompt
    # or treated as a delivery receipt. Only the response boundary confirms input.
    evidence = json.dumps({'schema_version': 1,
        'dependencies': dependency_plan_evidence(snapshot.dependencies, allocation.visible),
        'working_set': asdict(snapshot.working_set)}, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), default=sorted)
    return ViewPlan(snapshot.state_revision, 'p5a-compact-view-v1', tuple(blocks), capacity, allocation.visible,
                    allocation.slots, snapshot.rule_keys if include_auxiliary else snapshot.compact_rule_keys,
                    stage, allocation.omissions, getattr(allocation, 'origins', ()), evidence)


def install_prompt_view(session: Any, snapshot: TerminalPromptSnapshot, view: ViewPlan) -> None:
    """Install only a selected plan; confirmation remains a separate transition."""
    from onecode.kernel.terminal_prompt_projection import ReadProjectionReceipt
    session._pending_prompt_receipt = ReadProjectionReceipt(view.visible,
        tuple(text for _, text in view.source_slots if text), snapshot.step_count, view.prompt_sha256,
        view.source_origins)
    session._last_prompt_delivery_receipt = None
    session._last_view_plan = view

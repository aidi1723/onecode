"""Pure prompt compaction; the durable observations and acceptance gates stay intact."""
from collections import Counter
from collections.abc import Sequence
import hashlib
import json
from typing import Any

from onecode.kernel.verification_evidence import compare_verification_runs
from onecode.kernel.verification_failure import step_verification_run, valid_complete_run


def compact_verification_history(steps: Sequence[Any]) -> dict[int, str]:
    """Replace only comparable, superseded structured test bodies with exact facts.

    Another selection, environment, test revision or incomplete run cannot replace
    a traceback. Source revisions may differ; the summary is explicitly historical
    and never grants a receipt or resolves an outstanding failure.
    """
    replacements: dict[int, str] = {}
    for index, step in enumerate(steps[:-1]):
        if step.action.action_type != 'command':
            continue
        previous = step_verification_run(step)
        if previous is None or not valid_complete_run(previous):
            continue
        for later in reversed(steps[index + 1:]):
            if later.action.action_type != 'command' or (later.evidence or {}).get('verification_run_current') is False:
                continue
            current = step_verification_run(later)
            if current is None or not current.environment_id:
                continue
            comparison = compare_verification_runs(previous, current)
            if not comparison.comparable:
                continue
            # Short source identity is display-only; full run IDs point to unchanged
            # evidence. Counts replace redundant pass IDs, never failure obligations.
            source_ref = hashlib.sha256(json.dumps(dict(previous.source_hashes), sort_keys=True).encode()).hexdigest()[:12]
            counts = Counter(outcome.status for outcome in previous.outcomes)
            rows = [
                f'historical turn {step.turn_index}/{previous.run_id} src={source_ref}',
                f'passed={counts["passed"]} failed={counts["failed"]}'
                + ''.join(f' {status}={count}' for status, count in sorted(counts.items())
                          if status not in {'passed', 'failed'}),
                f'comparable turn {later.turn_index}/{current.run_id} new_passed={len(comparison.new_passed)}',
            ]
            obligations = {'failed_ids': sorted(previous.failed_ids),
                           'lost_passed': comparison.lost_passed,
                           'unknown_previous_passes': comparison.unknown_previous_passes}
            for status in ('skipped', 'xfail', 'unknown'):
                obligations[f'{status}_ids'] = sorted(row.test_id for row in previous.outcomes if row.status == status)
            for name, ids in obligations.items():
                if ids:
                    rows.append(f'{name}=' + json.dumps(ids, ensure_ascii=False, separators=(',', ':')))
            # 200 characters is a common-case target, never a reason to clip IDs.
            replacements[index] = '; '.join(rows)
            break
    return replacements


def patch_change_summary(step: Any) -> str:
    """Keep a small applied replacement as history, never as a current read receipt."""
    action, observation = step.action, step.observation
    if action.action_type != 'patch' or observation.status != 'ok':
        return ''
    changes = getattr(observation, 'content_changes', {})
    hunks = action.patches or ({'path': action.path, 'replace_block': action.replace_block},)
    rows = []
    for hunk in hunks:
        identity = changes.get(hunk['path'].removeprefix('./'), {})
        if identity.get('after_sha256'):
            rows.append({'path': hunk['path'], 'after_sha256': identity['after_sha256'],
                         'replacement_fragment': hunk['replace_block'][:500]})
    if not rows:
        return ''
    # The display may clip a fragment; it never enters numbered-line evidence.
    return ('Applied patch (historical revision; replacement fragment, not full current file): '
            + json.dumps(rows, ensure_ascii=False))[:1200]

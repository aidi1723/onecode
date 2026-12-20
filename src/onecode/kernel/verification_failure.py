"""Resolve executed failures using bound observations, not unrelated success."""
from collections.abc import Mapping
from typing import Any

from onecode.kernel.verification_evidence import VerificationRun, compare_verification_runs
from onecode.kernel.verification_identity import normalized_verification_command


def step_verification_run(step: Any) -> VerificationRun | None:
    """Read this operation's evidence without borrowing the session's latest run."""
    evidence = getattr(step, 'evidence', None)
    raw = evidence.get('verification_run') if isinstance(evidence, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    try:
        run = VerificationRun.from_dict(raw)
    except (ValueError, TypeError, KeyError):
        return None
    obs = step.observation
    logical = tuple(getattr(obs, 'logical_command', ()) or step.action.command)
    if (normalized_verification_command(run.command) != normalized_verification_command(logical)
            or run.returncode != obs.exit_code):
        return None
    return run


def valid_complete_run(run: VerificationRun) -> bool:
    return bool(run.environment_id) and compare_verification_runs(run, run).comparable


def passing_run_covers_failure(previous: VerificationRun, current: VerificationRun) -> bool:
    """Coverage requires complete outcomes on the same immutable execution inputs."""
    return bool(valid_complete_run(previous) and valid_complete_run(current)
        and current.returncode == 0 and current.passed_ids == frozenset(current.collected_ids)
        and previous.failed_ids and previous.failed_ids <= current.passed_ids
        and previous.cwd == current.cwd and previous.environment_id == current.environment_id
        and dict(previous.source_hashes) == dict(current.source_hashes)
        and dict(previous.test_hashes) == dict(current.test_hashes))


def success_resolves_failure(failed: Any, successful: Any) -> bool:
    """A structured run cannot be superseded by a weaker text-only observation."""
    before, after = step_verification_run(failed), step_verification_run(successful)
    evidence = getattr(successful, 'evidence', None) or {}
    if evidence.get('verification_run_current') is False:
        return False
    if before is not None:
        return after is not None and passing_run_covers_failure(before, after)
    if isinstance(getattr(failed, 'evidence', None), Mapping) and 'verification_run' in failed.evidence:
        return False
    old_environment = getattr(failed.observation, 'environment_id', None)
    new_environment = getattr(successful.observation, 'environment_id', None)
    if old_environment is not None or new_environment is not None:
        if not old_environment or old_environment != new_environment:
            return False
    old = tuple(getattr(failed.observation, 'logical_command', ()) or failed.action.command)
    new = tuple(getattr(successful.observation, 'logical_command', ()) or successful.action.command)
    return normalized_verification_command(old) == normalized_verification_command(new)


def successful_restoration_boundary(step: Any) -> bool:
    """A measured candidate rollback changes revision but does not certify its tests."""
    evidence = getattr(step, 'evidence', None) or {}
    comparison = evidence.get('verification_comparison') or {}
    restoration = comparison.get('restoration') or {}
    return bool(evidence.get('verification_run_current') is False
        and restoration.get('rolled_back') is True and not restoration.get('errors')
        and restoration.get('requires_reverification') is True
        and restoration.get('observed_command_revision') and restoration.get('current_revision')
        and restoration['observed_command_revision'] != restoration['current_revision'])

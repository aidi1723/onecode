"""Resolve executed failures using bound observations, not unrelated success."""
from collections.abc import Mapping, Sequence
from pathlib import Path
import posixpath
import re
from typing import Any

from onecode.kernel.native_verifiers import native_test_runner
from onecode.kernel.verification_evidence import VerificationRun, compare_verification_runs
from onecode.kernel.verification_identity import comparable_verification_command, normalized_verification_command


_TIMEOUT_PYTHON_RUNNERS = frozenset({"unittest", "pytest", "py.test", "nosetests"})
_TIMEOUT_DIRECT_RUNNERS = frozenset({"pytest", "py.test", "unittest", "nosetests", "jest", "vitest"})


def _is_multiprocessing_runner_crash(step: Any, old_command: Sequence[str]) -> bool:
    fam = _timeout_runner_family(old_command)
    if fam is None or not fam.startswith("script:"):
        return False
    obs = step.observation
    combined = f"{getattr(obs, 'stdout', '')}\n{getattr(obs, 'stderr', '')}"
    return (
        "cannot pickle 'traceback' object" in combined
        or ("multiprocessing" in combined and "TypeError: cannot pickle" in combined)
    )


def _timeout_runner_family(command: Sequence[str]) -> str | None:
    """Identify the runner/script family so narrowed passing runs can clear a timed-out broader run."""
    if not command:
        return None
    native = native_test_runner(command)
    if native is not None:
        return native[0]
    head = Path(command[0]).name.lower()
    if head in _TIMEOUT_DIRECT_RUNNERS:
        return "pytest" if head in {"pytest", "py.test"} else head
    if not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", head):
        return None
    idx = 1
    while idx < len(command):
        tok = command[idx]
        if tok in {"-B", "-I", "-P", "-u"}:
            idx += 1
            continue
        if tok in {"-W", "-X"} and idx + 1 < len(command):
            idx += 2
            continue
        break
    if idx >= len(command):
        return None
    first = command[idx]
    if first == "-m" and idx + 1 < len(command):
        mod = command[idx + 1]
        if mod in _TIMEOUT_PYTHON_RUNNERS:
            return "pytest" if mod in {"pytest", "py.test"} else mod
        return None
    if first in {"-c", "-m"} or first.startswith("-"):
        return None
    return "script:" + posixpath.normpath(first.replace("\\", "/")).lstrip("./")


def _narrowed_timeout_verification_matches(old: Sequence[str], new: Sequence[str]) -> bool:
    old_fam = _timeout_runner_family(old)
    return bool(old_fam is not None and old_fam == _timeout_runner_family(new))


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
    if (
        normalized_verification_command(old) == normalized_verification_command(new)
        or comparable_verification_command(old) == comparable_verification_command(new)
    ):
        return True
    if getattr(failed.observation, 'reason', None) == 'command_timeout':
        return _narrowed_timeout_verification_matches(old, new)
    if _is_multiprocessing_runner_crash(failed, old):
        return _narrowed_timeout_verification_matches(old, new)
    return False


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

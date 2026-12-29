"""Bind an observed declared test command to the exact workspace content it tested.

This module never executes commands or grants tool permissions. Observations must
come from the terminal's ordinary capability and integrity checks.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import shutil
import sys
from typing import Any

from onecode.kernel.terminal_diagnostics import decode_diagnostic_stream, summarize_diagnostic_stream
from onecode.kernel.terminal_prompt_projection import _parse_test_assertion_counts, _test_command_runner
from onecode.kernel.terminal_observations import GUARD_AND_ENV_DENIAL_REASONS
from onecode.kernel.verification_identity import normalized_verification_command
from onecode.kernel.verifier import (
    VerifierSpec, guarded_unittest_command, resolve_verifier_cwd, unittest_completion_matches,
    verifier_allows_skipped,
)


@dataclass(frozen=True)
class TargetVerificationRecord:
    verifier_id: str
    command: tuple[str, ...]
    cwd: str
    source_hashes: Mapping[str, str]
    test_hashes: Mapping[str, str]
    passed: bool
    counts: tuple[int, int] | None
    executed_command: tuple[str, ...] = ()


def _canonical_command(command: Sequence[str]) -> tuple[str, ...]:
    if not command:
        return ()
    runner = _test_command_runner(tuple(command))
    parts = list(normalized_verification_command(command) if runner == "unittest" else command)
    executable = parts[0]
    found = shutil.which(executable) if not Path(executable).is_absolute() else executable
    known_python = {Path(sys.executable).resolve()}
    for name in ("python", "python3"):
        path = shutil.which(name)
        if path:
            known_python.add(Path(path).resolve())
    if found and Path(found).resolve() in known_python:
        parts[0] = "<python>"
    elif runner in {"node", "cargo", "go", "npm"} and found:
        host_bin = shutil.which(runner)
        if host_bin and Path(found).resolve() == Path(host_bin).resolve():
            parts[0] = runner
    # Verbosity flags do not narrow runner selection. All other flags and argv
    # positions remain exact, including filters such as -k and discover paths.
    if runner in {"pytest", "py.test"}:
        start = 3 if "-m" in parts[:3] else 1
        parts = parts[:start] + [arg for arg in parts[start:] if arg not in {"-v", "-q"}]
    elif runner == "cargo":
        parts = parts[:2] + [arg for arg in parts[2:] if arg not in {"-q", "-v", "--offline"}]
    elif runner == "go":
        parts = parts[:2] + [arg for arg in parts[2:] if arg not in {"-v", "-json"}]
    return tuple(parts)


def target_command_matches(
    spec: VerifierSpec | None,
    command: Sequence[str],
    *,
    workspace: Path,
    cwd: Path | str | None = None,
) -> bool:
    if spec is None:
        return False
    try:
        expected_cwd = resolve_verifier_cwd(workspace, spec.cwd)
        actual_cwd = resolve_verifier_cwd(workspace, str(cwd) if cwd is not None else ".")
    except (ValueError, OSError):
        return False
    return expected_cwd == actual_cwd and _canonical_command(spec.command) == _canonical_command(command)


def record_target_verification(
    spec: VerifierSpec | None,
    command: Sequence[str],
    observation: Any,
    *,
    workspace: Path,
    source_before: Mapping[str, str],
    source_after: Mapping[str, str],
    test_hashes: Mapping[str, str],
    cwd: Path | str | None = None,
    changed_paths: Sequence[str] = (),
    require_guarded_unittest: bool = False,
    pytest_completion_token: str | None = None,
) -> TargetVerificationRecord | None:
    """Record the latest matching target attempt, including failed attempts.

    A non-target command returns None so the caller can keep earlier current
    evidence. Any actual mutation must invalidate that evidence in the caller.
    ``test_hashes`` is the caller's integrity-checked immutable test manifest.
    ``command`` is the logical (possibly runner-adapted) target; actual process
    argv is recorded separately. Production callers require supported unittest
    targets to have been launched through the guard after normal permissions.
    """
    if not target_command_matches(spec, command, workspace=workspace, cwd=cwd):
        return None
    assert spec is not None
    counts = _parse_test_assertion_counts(tuple(command), observation.stdout, observation.stderr, observation.exit_code)
    executed = tuple(getattr(observation, "executed_command", ()) or ())
    runner = _test_command_runner(tuple(command))
    allow_skipped = verifier_allows_skipped(spec.allow_skipped)
    protected_execution = True
    if require_guarded_unittest and runner == "unittest":
        expected = tuple(guarded_unittest_command(list(command)))
        protected_execution = (expected != tuple(command) and executed == expected
                               and unittest_completion_matches(
                                   observation.stdout, observation.stderr, observation.exit_code,
                                   allow_skipped=allow_skipped,
                               ))
    elif require_guarded_unittest and runner in {"pytest", "py.test"}:
        from onecode.kernel.native_pytest import PYTEST_GUARD
        from onecode.kernel.native_verifiers import native_completed_verdict, native_test_runner

        native = native_test_runner(list(command))
        exit_code = observation.exit_code
        protected_execution = bool(
            native is not None
            and native[0] == "pytest"
            and isinstance(pytest_completion_token, str)
            and pytest_completion_token
            and len(executed) >= 5
            and list(executed[1:3]) == ["-I", "-c"]
            and executed[3] == PYTEST_GUARD
            and executed[4] == pytest_completion_token
            and list(executed[5:]) == native[1]
            and isinstance(exit_code, int)
            and not isinstance(exit_code, bool)
            and native_completed_verdict(
                command, exit_code, observation.stdout, observation.stderr,
                completion_token=pytest_completion_token,
                allow_skipped=allow_skipped,
            ) == ("passed", None, None)
        )
    native_ok = True
    if runner in {"cargo", "go", "npm", "node"}:
        from onecode.kernel.native_verifiers import native_completed_verdict

        exit_code = observation.exit_code
        native_ok = (
            isinstance(exit_code, int)
            and not isinstance(exit_code, bool)
            and native_completed_verdict(
                command, exit_code, observation.stdout, observation.stderr,
                allow_skipped=allow_skipped,
            ) == ("passed", None, None)
        )
    counts_ok = (
        counts is not None and counts[1] > 0
        and (counts[0] > 0 if allow_skipped else counts[0] == counts[1])
    )
    passed = bool(
        runner in {"unittest", "pytest", "py.test", "cargo", "go", "npm", "node"}
        and protected_execution
        and native_ok
        and observation.status == "ok"
        and observation.exit_code == 0
        and observation.reason not in GUARD_AND_ENV_DENIAL_REASONS
        and not observation.stderr.strip().startswith("sandbox_required")
        and counts_ok
        and not changed_paths and dict(source_before) == dict(source_after)
    )
    return TargetVerificationRecord(spec.id, _canonical_command(command),
                                    str(resolve_verifier_cwd(workspace, spec.cwd)),
                                    dict(source_after), dict(test_hashes), passed, counts, executed)


def target_verification_is_current(
    record: TargetVerificationRecord | None,
    spec: VerifierSpec | None,
    *,
    workspace: Path,
    source_hashes: Mapping[str, str],
    test_hashes: Mapping[str, str],
    test_integrity_ok: bool = True,
) -> bool:
    if record is None or spec is None or not record.passed or not test_integrity_ok:
        return False
    try:
        cwd = str(resolve_verifier_cwd(workspace, spec.cwd))
    except (ValueError, OSError):
        return False
    return bool(record.verifier_id == spec.id and record.command == _canonical_command(spec.command)
                and record.cwd == cwd and dict(record.source_hashes) == dict(source_hashes)
                and dict(record.test_hashes) == dict(test_hashes))


def format_failure_output(stdout: str, stderr: str, max_chars: int = 2400) -> str:
    """Project typed human diagnostics without changing verification evidence."""
    if max_chars <= 0:
        return ""
    streams = [(name, decoded) for name, raw in (("stdout", stdout), ("stderr", stderr))
               if (decoded := decode_diagnostic_stream(raw)).text]
    if not streams:
        return ""
    overhead = sum(len(name) + 2 for name, _ in streams) + len(streams) - 1
    per_stream = max(0, max_chars - overhead) // len(streams)
    parts = [f"{name}:\n{summarize_diagnostic_stream(stream, per_stream)}" for name, stream in streams]
    return "\n".join(parts)[:max_chars]

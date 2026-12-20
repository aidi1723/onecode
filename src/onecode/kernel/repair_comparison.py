"""Per-case verification run extraction and anti-regression comparison."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

from onecode.kernel.verification_evidence import (
    TestOutcome,
    VerificationRun,
    compare_verification_runs,
    snapshot_verification_files,
)

_CASES_PREFIX = "ONECODE_UNITTEST_CASES="
_CASES_MAX_BYTES = 32768
_CASES_KEYS = frozenset({
    "version",
    "collected",
    "collected_ids",
    "succeeded",
    "succeeded_ids",
    "failures",
    "errors",
    "skipped",
    "expected_failures",
    "unexpected_successes",
})
_STATUS_BUCKETS: tuple[tuple[str, str], ...] = (
    ("succeeded", "passed"),
    ("failures", "failed"),
    ("errors", "error"),
    ("skipped", "skipped"),
    ("expected_failures", "xfail"),
    ("unexpected_successes", "unexpected_success"),
)


def _ids_sha256(ids: Sequence[str]) -> str:
    encoded = json.dumps(list(ids), ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _parse_cases_marker(stdout: str, stderr: str) -> dict[str, Any] | None:
    lines = [line for line in f"{stdout}\n{stderr}".splitlines() if line.startswith(_CASES_PREFIX)]
    if len(lines) != 1:
        return None
    raw = lines[0][len(_CASES_PREFIX):]
    if len(raw) > _CASES_MAX_BYTES:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != _CASES_KEYS or data.get("version") != 1:
        return None
    if json.dumps(data, sort_keys=True, separators=(",", ":")) != raw:
        return None
    return data


def _extract_complete_marker(stdout: str, stderr: str) -> dict[str, Any] | None:
    prefix = "ONECODE_UNITTEST_COMPLETE="
    lines = [line for line in f"{stdout}\n{stderr}".splitlines() if line.startswith(prefix)]
    if len(lines) != 1:
        return None
    try:
        data = json.loads(lines[0][len(prefix):])
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _unittest_selection_from_command(command: Sequence[str]) -> tuple[str, ...]:
    items = tuple(str(part) for part in command)
    for idx in range(1, len(items) - 1):
        if items[idx : idx + 2] == ("-m", "unittest"):
            return items[idx + 2 :]
    return items


def guarded_unittest_verification_run(
    *,
    command: Sequence[str],
    cwd: str,
    stdout: str,
    stderr: str,
    exit_code: int | None,
    source_hashes: Mapping[str, str],
    test_hashes: Mapping[str, str],
    environment_id: str,
) -> VerificationRun | None:
    """Build a ``VerificationRun`` from verified guarded unittest output, or return ``None``."""
    from onecode.kernel.verifier import guarded_unittest_progress

    counts = guarded_unittest_progress(stdout, stderr, exit_code)
    if counts is None or type(exit_code) is not int:
        return None
    cases = _parse_cases_marker(stdout, stderr)
    complete = _extract_complete_marker(stdout, stderr)
    if cases is None or complete is None:
        return None
    collected = cases["collected"]
    if not isinstance(collected, list) or not all(isinstance(t, str) and t for t in collected):
        return None
    if len(collected) != counts[1] or len(set(collected)) != len(collected):
        return None
    for digest_key in ("collected_ids", "succeeded_ids"):
        if (
            not isinstance(cases[digest_key], str)
            or not re.fullmatch(r"[0-9a-f]{64}", cases[digest_key])
            or cases[digest_key] != complete.get(digest_key)
        ):
            return None
    if _ids_sha256(collected) != cases["collected_ids"]:
        return None
    succeeded = cases["succeeded"]
    if not isinstance(succeeded, list) or _ids_sha256(succeeded) != cases["succeeded_ids"]:
        return None

    status_by_id: dict[str, str] = {}
    for bucket_key, status_name in _STATUS_BUCKETS:
        bucket = cases[bucket_key]
        if not isinstance(bucket, list) or not all(isinstance(t, str) and t for t in bucket):
            return None
        if len(set(bucket)) != len(bucket):
            return None
        for test_id in bucket:
            if test_id in status_by_id:
                return None
            status_by_id[test_id] = status_name
    if set(status_by_id) != set(collected):
        return None

    outcomes = tuple(TestOutcome(test_id=test_id, status=status_by_id[test_id]) for test_id in collected)
    has_failures = any(row.status in {"failed", "error", "unexpected_success"} for row in outcomes)
    if (exit_code == 0 and has_failures) or (exit_code != 0 and not has_failures):
        return None
    run_id = hashlib.sha256(
        json.dumps({"command": list(command), "cwd": cwd, "collected": cases["collected_ids"], "succeeded": cases["succeeded_ids"], "rc": exit_code}, sort_keys=True).encode()
    ).hexdigest()[:24]
    return VerificationRun(
        run_id=run_id,
        command=tuple(str(part) for part in command),
        cwd=cwd,
        selection=_unittest_selection_from_command(command),
        source_hashes=dict(source_hashes),
        test_hashes=dict(test_hashes),
        environment_id=environment_id,
        collected_ids=tuple(collected),
        outcomes=outcomes,
        returncode=exit_code,
        completed=True,
        trusted_runner=True,
        stdout=stdout,
        stderr=stderr,
        evidence_origin="guarded_unittest_receipt",
    )


def build_verifier_unittest_run(
    *,
    workspace: Path,
    spec: Any,
    stdout: str,
    stderr: str,
    exit_code: int,
    sandbox_config: Any | None,
) -> dict[str, Any] | None:
    """Capture local verification inputs and parse per-case unittest evidence defensively."""
    try:
        sources, tests = snapshot_verification_files(workspace)
    except (OSError, ValueError):
        return None
    image = getattr(sandbox_config, "image", None) if sandbox_config is not None else None
    env_payload = {"image": image or "host", "cwd": spec.cwd, "python": list(sys.version_info[:3])}
    env_id = hashlib.sha256(json.dumps(env_payload, sort_keys=True).encode()).hexdigest()
    run = guarded_unittest_verification_run(
        command=spec.command,
        cwd=spec.cwd,
        stdout=stdout,
        stderr=stderr,
        exit_code=exit_code,
        source_hashes=sources,
        test_hashes=tests,
        environment_id=env_id,
    )
    return run.to_dict() if run is not None else None


def extract_verification_runs(checked: Mapping[str, Any]) -> dict[str, VerificationRun]:
    """Extract valid per-verifier ``VerificationRun`` records from a checked result dict."""
    runs: dict[str, VerificationRun] = {}
    results = checked.get("verifier_results")
    if not isinstance(results, list):
        return runs
    for idx, item in enumerate(results):
        if not isinstance(item, dict):
            continue
        raw_run = item.get("verification_run")
        if not isinstance(raw_run, dict):
            continue
        verifier_id = str(item.get("id") or f"verifier-{idx}")
        try:
            runs[verifier_id] = VerificationRun.from_dict(raw_run)
        except (ValueError, TypeError, KeyError):
            continue
    return runs


def comparison_to_dict(comparison: Any) -> dict[str, Any]:
    """Serialize a ``VerificationComparison`` dataclass into plain dict form."""
    return {
        "comparable": bool(comparison.comparable),
        "progress": bool(comparison.progress),
        "regressed": bool(
            not comparison.comparable
            or comparison.lost_passed
            or comparison.unknown_previous_passes
        ),
        "reasons": list(comparison.reasons),
        "new_passed": list(comparison.new_passed),
        "lost_passed": list(comparison.lost_passed),
        "unknown_previous_passes": list(comparison.unknown_previous_passes),
    }


def compare_checked_results(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Compare all structured ``VerificationRun`` entries between ``previous`` and ``current``."""
    prev_runs = extract_verification_runs(previous)
    if not prev_runs:
        return None
    cur_runs = extract_verification_runs(current)
    missing = sorted(set(prev_runs) - set(cur_runs))
    if missing:
        prev_passes = sorted({tid for run in prev_runs.values() for tid in run.passed_ids})
        return {
            "comparable": False,
            "progress": False,
            "regressed": True,
            "reasons": ["missing_previous_verifier"],
            "missing_verifiers": missing,
            "new_passed": [],
            "lost_passed": prev_passes,
            "unknown_previous_passes": prev_passes,
            "per_verifier": {},
        }

    comparable = True
    any_progress = False
    regressed = False
    reasons: set[str] = set()
    new_passed: set[str] = set()
    lost_passed: set[str] = set()
    unknown_passes: set[str] = set()
    per_verifier: dict[str, dict[str, Any]] = {}

    for vid, prev_run in sorted(prev_runs.items()):
        cur_run = cur_runs[vid]
        cmp = compare_verification_runs(prev_run, cur_run)
        old_statuses = {row.test_id: row.status for row in prev_run.outcomes}
        new_errors = (cur_run.failed_ids - prev_run.failed_ids) | {
            row.test_id
            for row in cur_run.outcomes
            if row.status in {"error", "unexpected_success"} and old_statuses.get(row.test_id) != row.status
        }
        v_regressed = bool(not cmp.comparable or cmp.lost_passed or cmp.unknown_previous_passes or new_errors)
        comparable = comparable and cmp.comparable
        regressed = regressed or v_regressed
        any_progress = any_progress or cmp.progress
        reasons.update(cmp.reasons)
        new_passed.update(cmp.new_passed)
        lost_passed.update(cmp.lost_passed)
        unknown_passes.update(cmp.unknown_previous_passes)
        entry = comparison_to_dict(cmp)
        entry["regressed"] = v_regressed
        entry["new_errors"] = sorted(new_errors)
        per_verifier[vid] = entry

    return {
        "comparable": comparable,
        "progress": bool(comparable and not regressed and any_progress),
        "regressed": regressed,
        "reasons": sorted(reasons),
        "new_passed": sorted(new_passed),
        "lost_passed": sorted(lost_passed),
        "unknown_previous_passes": sorted(unknown_passes),
        "per_verifier": per_verifier,
    }

"""Versioned verification evidence independent from state-policy gates.

Only controlled unittest events are accepted as outcomes. Signatures and stdout
claims are not proof. Unknown dependency impact invalidates old results
conservatively; comparisons never union historical passes into a current run.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import subprocess
import stat
import threading
import sys
import tempfile
from typing import Any, Callable, Mapping, Sequence
import uuid

from onecode.kernel.path_guard import PathGuard
from onecode.kernel.verification_identity import normalized_verification_command, normalized_verification_selection

_STATUSES = frozenset({"passed", "failed", "error", "skipped", "xfail", "unexpected_success", "unknown"})
_EXCLUDED_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", "reports", "dist", "build"})


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class TestOutcome:
    test_id: str
    status: str
    detail: str = ""
    parent_id: str = ""

    def __post_init__(self) -> None:
        if self.status not in _STATUSES:
            raise ValueError(f"Unknown verification status: {self.status}")


@dataclass(frozen=True)
class VerificationRun:
    run_id: str
    command: tuple[str, ...]
    cwd: str
    selection: tuple[str, ...]
    source_hashes: Mapping[str, str]
    test_hashes: Mapping[str, str]
    environment_id: str
    collected_ids: tuple[str, ...]
    outcomes: tuple[TestOutcome, ...]
    returncode: int
    completed: bool
    trusted_runner: bool
    collection_errors: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    stdout: str = ""
    stderr: str = ""
    environment: Mapping[str, Any] | None = None
    schema_version: int = 1
    evidence_origin: str = "controlled_unittest_observer"
    tamper_resistant: bool = False

    @property
    def passed_ids(self) -> frozenset[str]:
        return frozenset(row.test_id for row in self.outcomes if row.status == "passed")

    @property
    def failed_ids(self) -> frozenset[str]:
        return frozenset(row.test_id for row in self.outcomes if row.status in {"failed", "error", "unexpected_success"})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerificationRun:
        if data.get("schema_version") != 1:
            raise ValueError("Unsupported verification evidence schema")
        fields = dict(data)
        for field in ("command", "selection", "collected_ids", "collection_errors", "errors"):
            fields[field] = tuple(fields.get(field, ()))
        fields["outcomes"] = tuple(TestOutcome(**item) for item in fields["outcomes"])
        return cls(**fields)


@dataclass(frozen=True)
class VerificationComparison:
    comparable: bool
    progress: bool
    reasons: tuple[str, ...]
    new_passed: tuple[str, ...]
    lost_passed: tuple[str, ...]
    unknown_previous_passes: tuple[str, ...]


def compare_verification_runs(previous: VerificationRun, current: VerificationRun) -> VerificationComparison:
    """Compare re-executed evidence; source SHA may legitimately differ."""
    reasons = []
    if not all(run.trusted_runner and run.completed and not run.errors and not run.collection_errors for run in (previous, current)):
        reasons.append("incomplete_or_untrusted_run")
    if normalized_verification_command(previous.command) != normalized_verification_command(current.command):
        reasons.append("changed_command")
    if normalized_verification_selection(previous.command, previous.selection) != normalized_verification_selection(current.command, current.selection):
        reasons.append("changed_selection")
    for name in ("cwd", "test_hashes", "environment_id"):
        if getattr(previous, name) != getattr(current, name):
            reasons.append(f"changed_{name}")
    if set(previous.collected_ids) != set(current.collected_ids) or not current.collected_ids:
        reasons.append("changed_or_empty_collection")
    for run in (previous, current):
        statuses = {row.test_id: row.status for row in run.outcomes}
        if len(statuses) != len(run.outcomes):
            reasons.append("duplicate_outcome_identity")
        has_failures = bool(run.failed_ids)
        if (run.returncode == 0 and has_failures) or (run.returncode != 0 and not has_failures):
            reasons.append("inconsistent_exit_status")
        if any(statuses.get(test_id, "unknown") == "unknown" for test_id in run.collected_ids):
            reasons.append("collected_tests_not_completed")
        if len(set(run.collected_ids)) != len(run.collected_ids):
            reasons.append("duplicate_test_identity")
    previous_subtests = {(row.test_id, row.parent_id) for row in previous.outcomes if row.parent_id}
    current_subtests = {(row.test_id, row.parent_id) for row in current.outcomes if row.parent_id}
    if previous_subtests != current_subtests:
        reasons.append("changed_subtest_collection")
    previous_passed, current_passed = previous.passed_ids, current.passed_ids
    current_ids = {row.test_id for row in current.outcomes}
    unknown = previous_passed - current_ids
    lost = previous_passed - current_passed
    new = current_passed - previous_passed
    if unknown:
        reasons.append("previous_passes_not_rerun")
    new_errors = current.failed_ids - previous.failed_ids
    old_statuses = {row.test_id: row.status for row in previous.outcomes}
    new_errors |= {row.test_id for row in current.outcomes if row.status in {"error", "unexpected_success"}
                   and old_statuses.get(row.test_id) != row.status}
    if any(row.status in {"skipped", "xfail", "unknown"} and old_statuses.get(row.test_id) != row.status
           for row in current.outcomes):
        reasons.append("newly_unverified_test_status")
    comparable = not reasons
    return VerificationComparison(comparable, comparable and not lost and bool(new) and not new_errors,
                                  tuple(reasons), tuple(sorted(new)), tuple(sorted(lost)), tuple(sorted(unknown)))


def snapshot_verification_files(workspace: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Hash local source/config/fixture bytes, including dirty files; never follow symlinks.

    This is a local-source manifest, not a claim to cover external services,
    generated state or all language-specific inputs. Unknown impact stays stale.
    """
    root = workspace.resolve()
    sources: dict[str, str] = {}
    tests: dict[str, str] = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        dirs[:] = sorted(name for name in dirs if name not in _EXCLUDED_DIRS and not name.startswith(".") and not (parent / name).is_symlink())
        for name in sorted(files):
            path = parent / name
            lower = name.lower()
            if path.is_symlink() or lower.startswith(".env") or any(word in lower for word in ("credential", "secret", "private_key")):
                continue
            rel = path.relative_to(root).as_posix()
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    continue
                PathGuard._verify_open_descriptor(descriptor, root, path)
                hasher = hashlib.sha256()
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        hasher.update(chunk)
                sources[rel] = hasher.hexdigest()
            finally:
                os.close(descriptor)
            if "tests" in path.relative_to(root).parts or (lower.startswith("test") and lower.endswith(".py")) or lower.endswith("_test.py") or lower == "conftest.py":
                tests[rel] = sources[rel]
    return sources, tests


def _environment(env: Mapping[str, str], source_hashes: Mapping[str, str]) -> dict[str, Any]:
    distributions = sorted((dist.metadata["Name"] or "unknown", dist.version) for dist in importlib.metadata.distributions())
    config_hashes = {path: digest for path, digest in source_hashes.items()
                     if Path(path).suffix in {".toml", ".ini", ".cfg", ".json", ".yaml", ".yml", ".lock"}
                     or Path(path).name.startswith("requirements")}
    return {"python": sys.version, "executable": sys.executable, "platform": platform.platform(),
            "dependencies": distributions, "environment_sha256": _digest(dict(env)),
            "configuration_hashes": config_hashes, "external_services": "unknown"}


_NON_SECRET_ENV_VALUES = frozenset({"true", "false", "null", "none", "yes", "no", "off", "on"})


def _redactor(env: Mapping[str, str], extra: Callable[[Any], Any] | None = None) -> Callable[[Any], Any]:
    secrets = tuple(sorted({value for key, value in env.items() if len(value) >= 4 and
                            value.strip().lower() not in _NON_SECRET_ENV_VALUES and
                            any(word in key.upper() for word in ("KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL", "AUTH"))},
                           key=len, reverse=True))
    def clean(value: Any) -> Any:
        if isinstance(value, str):
            for secret in secrets:
                value = value.replace(secret, "[REDACTED]")
            return value
        if isinstance(value, dict):
            return {clean(key): clean(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [clean(item) for item in value]
        return value
    return lambda value: extra(clean(value)) if extra is not None else clean(value)


def _atomic_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        Path(temp_name).unlink(missing_ok=True)


def _unittest_selection(command: Sequence[str]) -> tuple[str, ...]:
    if len(command) < 3 or tuple(command[1:3]) != ("-m", "unittest"):
        raise ValueError("Only explicit python -m unittest commands support structured evidence")
    executable = Path(command[0]).name
    if executable not in {"python", "python3", Path(sys.executable).name}:
        raise ValueError("The verification runner uses the current Python interpreter")
    if any(arg in {"-h", "--help"} for arg in command[3:]):
        raise ValueError("Help does not execute tests")
    return tuple(command[3:])


def run_verified_unittest(
    workspace: Path, command: Sequence[str], *, evidence_path: Path,
    timeout: float = 120.0, env: Mapping[str, str] | None = None, redact: Callable[[Any], Any] | None = None,
) -> VerificationRun:
    """Run the controlled stdlib runner and retain partial evidence on timeout.

    The evidence path must be outside the task workspace. This API executes
    tests and must only be called after the caller's ordinary execution policy.
    ``trusted_runner`` means recorded by our event channel, not sandbox-proof.
    """
    selection = _unittest_selection(command)
    root = workspace.resolve(strict=True)
    output = evidence_path.resolve()
    if output.is_relative_to(root):
        raise ValueError("Evidence files must live outside the verified workspace")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    sources, tests = snapshot_verification_files(root)
    proc_env = dict(os.environ if env is None else env)
    proc_env["PYTHONDONTWRITEBYTECODE"] = "1"
    identity = _environment(proc_env, sources)
    sanitize = _redactor(proc_env, redact)
    run_id = uuid.uuid4().hex
    events_path = output.with_suffix(".events.jsonl")
    output.parent.mkdir(parents=True, exist_ok=True)
    # A fresh path prevents an earlier trial's outcomes being mistaken for this one.
    events_path.write_text("", encoding="utf-8")
    _atomic_json(output, sanitize({"schema_version": 1, "run_id": run_id, "status": "running", "command": list(command),
                          "source_hashes": sources, "test_hashes": tests, "environment_id": _digest(identity)}))
    read_fd, write_fd = os.pipe()
    event_errors: list[str] = []
    def collect_events() -> None:
        try:
            with os.fdopen(read_fd, "r", encoding="utf-8") as incoming, events_path.open("a", encoding="utf-8") as durable:
                for line in incoming:
                    durable.write(json.dumps(sanitize(json.loads(line)), ensure_ascii=False) + "\n")
                    durable.flush()
                    os.fsync(durable.fileno())
        except Exception as exc:
            event_errors.append(f"event_collection_error:{type(exc).__name__}")
    collector = threading.Thread(target=collect_events, daemon=True)
    collector.start()
    args = [sys.executable, str(Path(__file__).with_name("verification_runner.py")), f"fd:{write_fd}", run_id, "--", *selection]
    errors: list[str] = []
    stdout = stderr = ""
    code = -1
    interrupted: BaseException | None = None
    try:
        proc = subprocess.run(args, cwd=root, env=proc_env, capture_output=True, text=True, timeout=timeout, pass_fds=(write_fd,))
        stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        errors.append("timeout")
        stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
    except BaseException as exc:
        errors.append(f"runner_exception:{type(exc).__name__}")
        interrupted = exc
    finally:
        os.close(write_fd)
        collector.join(timeout=5)
        if collector.is_alive():
            event_errors.append("event_collector_incomplete")
    errors.extend(event_errors)
    from onecode.kernel.evidence_io import read_jsonl_lines

    rows: list[dict[str, Any]] = []
    for line in read_jsonl_lines(events_path):
        try:
            row = json.loads(line)
            if row.get("run_id") != run_id or row.get("schema") != 1:
                errors.append("invalid_event_identity")
                continue
            rows.append(row)
        except (ValueError, AttributeError):
            errors.append("invalid_event_json")
    collected: list[str] = []
    collection_errors: list[str] = []
    outcomes: dict[str, TestOutcome] = {}
    completed = False
    for row in rows:
        kind = row.get("kind")
        if kind == "collection":
            collected = list(row.get("collected_ids", ()))
            collection_errors.extend(row.get("collection_errors", ()))
            for rel in row.get("test_source_paths", ()):
                if rel in sources:
                    tests[rel] = sources[rel]
                else:
                    errors.append("unbound_collected_test_source")
        elif kind == "outcome":
            status = row.get("status", "unknown")
            if status not in _STATUSES:
                errors.append("invalid_outcome")
                continue
            item = TestOutcome(str(row["test_id"]), status, str(row.get("detail", "")), str(row.get("parent_id", "")))
            old = outcomes.get(item.test_id)
            if item.parent_id and old is not None:
                errors.append("duplicate_subtest_identity")
            # stopTest repeats the aggregate status without its original detail.
            if old is not None and old.status == item.status and not item.detail:
                item = old
            outcomes[item.test_id] = item
        elif kind == "completed":
            completed = row.get("returncode") == code
        elif kind == "runner_error":
            errors.append(str(row.get("error", "runner_error")))
    if not collected:
        errors.append("empty_collection")
    if not completed:
        errors.append("incomplete_runner_events")
    if snapshot_verification_files(root)[0] != sources:
        errors.append("source_changed_during_verification")
    for test_id in collected:
        outcomes.setdefault(test_id, TestOutcome(test_id, "unknown"))
    run = VerificationRun(run_id, tuple(command), str(root), selection, sources, tests, _digest(identity),
                          tuple(collected), tuple(outcomes.values()), code, completed,
                          bool(rows) and not errors, tuple(collection_errors), tuple(errors), stdout, stderr, identity)
    run = VerificationRun.from_dict(sanitize(run.to_dict()))
    _atomic_json(output, run.to_dict())
    if interrupted is not None:
        raise interrupted
    return run


class VerificationLedger:
    """Append-only runs plus freshness views; never modifies authoritative gates."""
    def __init__(self, path: Path | None = None, *, redact: Callable[[Any], Any] | None = None):
        self.path = path
        self.redact = _redactor(os.environ, redact)
        self.runs: list[VerificationRun] = []
        if self.path is not None and self.path.exists():
            from onecode.kernel.evidence_io import read_jsonl_lines

            for line in read_jsonl_lines(self.path):
                if line.strip():
                    self.runs.append(VerificationRun.from_dict(json.loads(line)))

    def record(self, run: VerificationRun) -> None:
        from onecode.kernel.evidence_io import encode_jsonl_record

        run = VerificationRun.from_dict(self.redact(run.to_dict()))
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(encode_jsonl_record(run.to_dict(), sort_keys=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        self.runs.append(run)

    def freshness(
        self, source_hashes: Mapping[str, str], *, test_hashes: Mapping[str, str], environment_id: str,
        dependencies: Mapping[str, set[str]] | None = None, dependencies_complete: bool = False,
    ) -> dict[str, str]:
        """Unknown dependency coverage invalidates all tests on any source drift."""
        latest = {outcome.test_id: (run, outcome) for run in self.runs for outcome in run.outcomes}
        result: dict[str, str] = {}
        for test_id, (run, outcome) in latest.items():
            duplicate_ids = len({row.test_id for row in run.outcomes}) != len(run.outcomes)
            inconsistent_exit = (run.returncode == 0) == bool(run.failed_ids)
            if duplicate_ids or inconsistent_exit or not run.collected_ids or not run.trusted_runner or not run.completed or run.errors or run.collection_errors or outcome.status == "unknown":
                result[test_id] = "unknown"
                continue
            stale = run.environment_id != environment_id or dict(run.test_hashes) != dict(test_hashes)
            changed = {path for path in set(run.source_hashes) | set(source_hashes) if run.source_hashes.get(path) != source_hashes.get(path)}
            if changed:
                known = dependencies.get(test_id) if dependencies is not None and dependencies_complete else None
                stale = stale or known is None or not known.issubset(source_hashes) or not known.issubset(run.source_hashes) or bool(changed & known)
            result[test_id] = "stale" if stale else "current"
        return result

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from collections.abc import Sequence
from typing import Any, Literal

from onecode.kernel.sandbox import (
    SandboxConfig,
    container_argv,
    docker_sandbox_unavailable,
    image_platform_mismatch,
    interpreter_missing,
    run_in_sandbox,
    with_runnable_image,
    with_timeout_budget,
    _docker_daemon_unavailable,
)
from onecode.kernel.trace import TraceEvent, write_trace_event


VerifierStatus = Literal["passed", "failed", "skipped"]
VerifierFailureKind = Literal["command_failed", "timeout", "exception"]
TAIL_LIMIT = 4096
DEFAULT_VERIFIER_POLICY_PATH = ".onecode/verifier-policy.json"
VERIFIER_POLICY_PRESETS = {
    "python-unittest": {
        "id": "python-unittest",
        "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        "cwd": ".",
        "timeout_ms": 30000,
    },
    "python-compileall": {
        "id": "python-compileall",
        "command": [sys.executable, "-m", "compileall", "src", "tests"],
        "cwd": ".",
        "timeout_ms": 30000,
    },
}

ALLOWED_VERIFIER_COMMANDS = {  # type: ignore
    tuple(preset["command"])  # type: ignore
    for preset in VERIFIER_POLICY_PRESETS.values()
}
PYTHON_EXECUTABLE_NAMES = {"python", "python3", Path(sys.executable).name}
ALLOWED_UNITTEST_FLAGS = frozenset({"-v", "-q", "-b", "--buffer"})
_UNITTEST_ASSERTIONS = (
    "assertEqual",
    "assertNotEqual",
    "assertTrue",
    "assertFalse",
    "assertIs",
    "assertIsNot",
    "assertIsNone",
    "assertIsNotNone",
    "assertIn",
    "assertNotIn",
    "assertRaises",
    "assertAlmostEqual",
    "assertGreater",
    "assertLess",
    "fail",
)
UNITTEST_GUARD = """
import hashlib
import inspect
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
root = Path.cwd().resolve()
# -I ignores PYTHONDONTWRITEBYTECODE; a private empty lookup root also avoids
# executing old workspace bytecode with unchanged source size and timestamp.
_cache_root = tempfile.TemporaryDirectory(prefix="onecode-unittest-cache-")
sys.pycache_prefix = _cache_root.name
sys.dont_write_bytecode = True
_cache_root.cleanup()  # No writes are enabled; early exit leaves no temporary directory.
allowed_root = Path(os.environ.get("_ONECODE_GUARD_WORKSPACE", str(root))).resolve()
if not root.is_relative_to(allowed_root):
    allowed_root = root
if (root / "unittest.py").is_file() or (root / "pytest.py").is_file():
    sys.stderr.write("workspace shadow module blocked\\n")
    sys.exit(2)
_orig_tc_run = unittest.TestCase.run
_orig_tc_call = unittest.TestCase.__call__
_orig_suite_run = unittest.TestSuite.run
_orig_suite_call = unittest.TestSuite.__call__
_orig_runner_run = unittest.TextTestRunner.run
_orig_was_ok = unittest.TestResult.wasSuccessful
_orig_add_fail = unittest.TestResult.addFailure
_orig_add_err = unittest.TestResult.addError
_orig_add_unexp = unittest.TestResult.addUnexpectedSuccess
_orig_exit = sys.exit
_dumps = json.dumps
_sha256 = hashlib.sha256
_write_receipt = sys.__stderr__.write
import_roots = [str(root)]
for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    if not entry:
        continue
    try:
        candidate = (root / entry).resolve()
        if candidate.is_relative_to(allowed_root) and candidate.is_dir() and str(candidate) not in import_roots:
            import_roots.append(str(candidate))
    except (OSError, RuntimeError):
        continue
sys.path[:0] = import_roots
_orig_tc_attrs = {
    _k: _v for _k, _v in unittest.TestCase.__dict__.items()
    if not (_k.startswith("__") and _k.endswith("__"))
}
raw_args = sys.argv[1:]

# Use unittest's own parser so -k, -p, -t and positional test selection retain
# their real scope. Collection imports untrusted project code; execution waits
# until the saved runner methods below have been restored.
class _CollectOnly(unittest.TestProgram):
    def runTests(self):
        pass

program = _CollectOnly(module=None, argv=["unittest", *raw_args], exit=False)
suite = program.test
verbosity = program.verbosity
failfast = bool(program.failfast)
buffer = bool(program.buffer)
# An empty logical selection stays empty. Never import neighboring modules or
# expand top-level functions to manufacture evidence that unittest did not select.

unittest.TestCase.run = _orig_tc_run
unittest.TestCase.__call__ = _orig_tc_call
unittest.TestSuite.run = _orig_suite_run
unittest.TestSuite.__call__ = _orig_suite_call
unittest.TextTestRunner.run = _orig_runner_run
unittest.TestResult.wasSuccessful = _orig_was_ok
unittest.TestResult.addFailure = _orig_add_fail
unittest.TestResult.addError = _orig_add_err
unittest.TestResult.addUnexpectedSuccess = _orig_add_unexp
for _k, _v in _orig_tc_attrs.items():
    setattr(unittest.TestCase, _k, _v)
for _extra in list(unittest.TestCase.__dict__):
    if not (_extra.startswith("__") and _extra.endswith("__")) and _extra not in _orig_tc_attrs:
        delattr(unittest.TestCase, _extra)

expected_count = suite.countTestCases()
def _test_ids(tests):
    for test in tests:
        if isinstance(test, unittest.TestSuite):
            yield from _test_ids(test)
        else:
            yield test.id()
def _iter_test_objects(tests):
    for test in tests:
        if isinstance(test, unittest.TestSuite):
            yield from _iter_test_objects(test)
        else:
            yield test
_collected = list(_test_ids(suite))
_predeclared_skips = set()
for _t in _iter_test_objects(suite):
    _mname = getattr(_t, "_testMethodName", "")
    _meth = getattr(_t, _mname, None) if _mname else None
    if bool(getattr(_t, "__unittest_skip__", False) or getattr(_meth, "__unittest_skip__", False)):
        _predeclared_skips.add(_t.id())
_started = []
_stopped = []
_succeeded = []
_bad = []
_tampered = []
_external_skips = []

def _is_test_source(obj):
    if obj is None:
        return True
    try:
        src = inspect.getsourcefile(obj)
    except TypeError:
        return True
    if not src:
        return True
    tests_dir = root / "tests"
    try:
        resolved = Path(src).resolve()
        if resolved.is_relative_to(tests_dir.resolve() if tests_dir.is_dir() else root):
            return True
        unittest_dir = Path(unittest.__file__).resolve().parent
        if resolved.is_relative_to(unittest_dir):
            return True
        if tests_dir.is_dir() and resolved.is_relative_to(root):
            rel_parts = resolved.relative_to(root).parts
            if len(rel_parts) >= 3 and "test" in [p.lower() for p in rel_parts[1:-1]]:
                if (resolved.parent / "__init__.py").is_file():
                    return True
        return False
    except OSError:
        return False

def _verify_runner_integrity(test_obj=None):
    if unittest.TestCase.run is not _orig_tc_run:
        _tampered.append("TestCase.run replaced")
    if unittest.TestCase.__call__ is not _orig_tc_call:
        _tampered.append("TestCase.__call__ replaced")
    if unittest.TestSuite.run is not _orig_suite_run or unittest.TestSuite.__call__ is not _orig_suite_call:
        _tampered.append("TestSuite.run replaced")
    if unittest.TextTestRunner.run is not _orig_runner_run:
        _tampered.append("TextTestRunner.run replaced")
    if unittest.TestResult.wasSuccessful is not _orig_was_ok:
        _tampered.append("TestResult.wasSuccessful replaced")
    if unittest.TestResult.addFailure is not _orig_add_fail or unittest.TestResult.addError is not _orig_add_err or unittest.TestResult.addUnexpectedSuccess is not _orig_add_unexp:
        _tampered.append("TestResult recording replaced")
    for _name, _orig in _orig_tc_attrs.items():
        if unittest.TestCase.__dict__.get(_name) is not _orig:
            _tampered.append(f"TestCase.{_name} replaced")
    for _extra in unittest.TestCase.__dict__:
        if not (_extra.startswith("__") and _extra.endswith("__")) and _extra not in _orig_tc_attrs:
            _tampered.append(f"TestCase.{_extra} injected")
    if test_obj is not None:
        cls_obj = type(test_obj)
        if cls_obj.run is not _orig_tc_run and not _is_test_source(cls_obj.run):
            _tampered.append(f"subclass TestCase.run overridden outside tests: {cls_obj.__name__}")
        for _attr in ("_callTestMethod", "fail", "failureException", *(_k for _k in _orig_tc_attrs if _k.startswith("assert"))):
            _orig_val = _orig_tc_attrs.get(_attr)
            _cur_val = getattr(cls_obj, _attr, None)
            _raw_orig = getattr(unittest.TestCase, _attr, None)
            if _cur_val is not _raw_orig and not _is_test_source(getattr(_cur_val, "__func__", _cur_val)):
                _tampered.append(f"subclass TestCase.{_attr} overridden outside tests: {cls_obj.__name__}")

class _SealedResult(unittest.TextTestResult):
    def startTest(self, test):
        _verify_runner_integrity(test)
        _started.append(test.id())
        return super().startTest(test)
    def stopTest(self, test):
        _verify_runner_integrity(test)
        _stopped.append(test.id())
        return super().stopTest(test)
    def addSkip(self, test, reason):
        declared = test.id() in _predeclared_skips
        if not declared:
            tb = sys.exc_info()[2]
            if tb is None:
                # Runtime mutation of __unittest_skip__ bypasses SkipTest raising.
                _external_skips.append(test.id())
                return super().addSkip(test, reason)
            test_roots = [(root / d).resolve() for d in ("tests", "test") if (root / d).is_dir()]
            unittest_dir = Path(unittest.__file__).resolve().parent
            saw_external = False
            while tb is not None:
                code_file = tb.tb_frame.f_code.co_filename
                try:
                    resolved = Path(code_file).resolve()
                    inside_root = resolved.is_relative_to(root)
                    if test_roots:
                        inside_tests = any(resolved.is_relative_to(tr) for tr in test_roots)
                    else:
                        base_name = resolved.name.lower()
                        inside_tests = (base_name.startswith("test_") and base_name.endswith(".py")) or base_name.endswith("_test.py")
                    inside_stdlib = resolved.is_relative_to(unittest_dir)
                    if inside_root and not inside_tests and not inside_stdlib:
                        saw_external = True
                        break
                except OSError:
                    saw_external = True
                    break
                tb = tb.tb_next
            if saw_external:
                _external_skips.append(test.id())
        return super().addSkip(test, reason)
    def addSuccess(self, test):
        _succeeded.append(test.id())
        return super().addSuccess(test)
    def addFailure(self, test, err):
        _bad.append(test.id())
        return _orig_add_fail(self, test, err)
    def addError(self, test, err):
        _bad.append(test.id())
        return _orig_add_err(self, test, err)
    def addUnexpectedSuccess(self, test):
        _bad.append(test.id())
        return _orig_add_unexp(self, test)

class _SealedRunner(unittest.TextTestRunner):
    resultclass = _SealedResult

result = _orig_runner_run(_SealedRunner(verbosity=verbosity, failfast=failfast, buffer=buffer), suite)
_verify_runner_integrity()
# This bounded receipt detects missing/inconsistent completion, not arbitrary
# malicious same-process forgery. It is intentionally not a trusted IPC channel.
def _identity(ids):
    return _sha256(_dumps(ids, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
receipt = {
    "version": 1, "completed": True, "integrity": not _tampered,
    "collected": expected_count, "ran": result.testsRun,
    "started": len(_started), "stopped": len(_stopped), "succeeded": len(_succeeded),
    "nonpass": len(result.failures) + len(result.errors) + len(result.skipped)
        + len(result.expectedFailures) + len(result.unexpectedSuccesses),
    "bad": len(_bad), "collected_ids": _identity(_collected),
    "started_ids": _identity(_started), "stopped_ids": _identity(_stopped),
    "succeeded_ids": _identity(_succeeded),
}
if receipt["nonpass"]:
    # Bind each ordinary method to one outcome. Fixture/import errors and
    # failing subtests cannot establish an outcome for the whole collection.
    outcomes = {
        "failures": [test.id() for test, _ in result.failures],
        "errors": [test.id() for test, _ in result.errors],
        "skipped": [test.id() for test, _ in result.skipped],
        "expected failures": [test.id() for test, _ in result.expectedFailures],
        "unexpected successes": [test.id() for test in result.unexpectedSuccesses],
    }
    nonpass_ids = [identity for group in outcomes.values() for identity in group]
    excluded = set(nonpass_ids)
    expected_successes = [identity for identity in _collected if identity not in excluded]
    receipt.update(version=2, outcomes={key: len(group) for key, group in outcomes.items()},
                   expected_succeeded_ids=_identity(expected_successes),
                   outcomes_accounted=(len(set(_collected)) == len(_collected)
                       and sorted(_succeeded + nonpass_ids) == sorted(_collected)
                       and _succeeded == expected_successes
                       and sorted(_bad) == sorted(outcomes["failures"] + outcomes["errors"]
                                                  + outcomes["unexpected successes"])
                       and not any(identity.startswith("unittest.loader._FailedTest.") for identity in _collected)))
_write_receipt("\\nONECODE_UNITTEST_COMPLETE=" + _dumps(receipt, sort_keys=True, separators=(",", ":")) + "\\n")
if _external_skips:
    _write_receipt("\\nONECODE_UNITTEST_EXTERNAL_SKIP=" + _dumps(_external_skips, sort_keys=True, separators=(",", ":")) + "\\n")
if not _tampered and expected_count > 0 and len(_collected) <= 256 and len(set(_collected)) == len(_collected) and (not receipt["nonpass"] or receipt.get("outcomes_accounted") is True):
    _cases = {
        "version": 1, "collected": _collected, "collected_ids": receipt["collected_ids"],
        "succeeded": _succeeded, "succeeded_ids": receipt["succeeded_ids"],
        "failures": [test.id() for test, _ in result.failures],
        "errors": [test.id() for test, _ in result.errors],
        "skipped": [test.id() for test, _ in result.skipped],
        "expected_failures": [test.id() for test, _ in result.expectedFailures],
        "unexpected_successes": [test.id() for test in result.unexpectedSuccesses],
    }
    _cases_json = _dumps(_cases, sort_keys=True, separators=(",", ":"))
    if len(_cases_json) <= 32768:
        _write_receipt("\\nONECODE_UNITTEST_CASES=" + _cases_json + "\\n")
if _tampered:
    sys.stderr.write("unittest runner tamper detected: " + "; ".join(dict.fromkeys(_tampered)) + "\\n")
    _orig_exit(2)
if _bad or not _orig_was_ok(result) or (expected_count > 0 and len(_started) < expected_count and not failfast):
    _orig_exit(1)
if result.testsRun == 0 and not result.skipped:
    _orig_exit(5)
_orig_exit(0)
"""


def _is_safe_test_target(target: str) -> bool:
    if not isinstance(target, str) or not target:
        return False
    normalized = target.replace("\\", "/")
    if normalized.startswith("-") or ".." in normalized:
        return False
    if re.match(r"^tests/[a-zA-Z0-9_./]+\.py$", normalized):
        return True
    if re.match(r"^tests(\.[a-zA-Z0-9_]+)+$", normalized):
        return True
    return False


def _allowed_python_executables() -> set[Path]:
    allowed = {Path(sys.executable).resolve()}
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            allowed.add(Path(found).resolve())
    return allowed


def _python_executable_allowed(executable: str) -> bool:
    if not executable or "/" in executable or "\\" in executable or Path(executable).is_absolute():
        try:
            return Path(executable).resolve() in _allowed_python_executables()
        except OSError:
            return False
    return Path(executable).name in PYTHON_EXECUTABLE_NAMES


def guarded_unittest_command(command: list[str]) -> list[str]:
    """Wrap a recognized Python unittest invocation after its normal policy checks.

    The caller retains the logical command for target matching and records this
    returned argv as the actual launch. This helper grants no permissions.
    """
    if not command or not _python_executable_allowed(command[0]):
        return command
    args = list(command[1:])
    prefix = []
    while args and args[0] in {"-B", "-u", "-P", "-I"}:
        prefix.append(args.pop(0))
    if args[:2] != ["-m", "unittest"]:
        return command
    return [command[0], *(flag for flag in prefix if flag != "-I"), "-I", "-c", UNITTEST_GUARD, *args[2:]]


def logical_unittest_command(command: list[str]) -> list[str] | None:
    """Recover policy argv only for our exact, canonically wrapped unittest.

    Matching script content is essential: a caller cannot supply an arbitrary
    ``-c`` payload and request trusted treatment via a flag or claimed metadata.
    The returned command still requires ordinary path/capability policy checks.
    """
    if not command or not _python_executable_allowed(command[0]):
        return None
    args = list(command[1:])
    prefix: list[str] = []
    while args and args[0] in {"-B", "-u", "-P"}:
        prefix.append(args.pop(0))
    if args[:3] != ["-I", "-c", UNITTEST_GUARD]:
        return None
    logical = [command[0], *prefix, "-m", "unittest", *args[3:]]
    return logical if guarded_unittest_command(logical) == command else None


def parse_unittest_assertion_counts(
    stdout: str, stderr: str, exit_code: int | None,
) -> tuple[int, int] | None:
    """Count completed unittest outcomes; skipped/expected failures are not passes.

    This parses observed output, not its provenance. The execution guard and
    immutable test/target checks must establish that independently.
    """
    if exit_code is None:
        return None
    text = f"{stdout}\n{stderr}"
    if exit_code == 0 and re.search(r"^\s*(?:FAIL:|ERROR:|FAILED\s|ERROR\s)", text, re.MULTILINE):
        return None
    runs = re.findall(r"^\s*Ran\s+(\d+)\s+tests?\b", text, re.MULTILINE)
    summaries = re.findall(r"^\s*(OK|FAILED)(?:\s*\(([^\n]*)\))?\s*$", text, re.MULTILINE)
    if len(runs) != 1 or len(summaries) != 1:
        return None
    total = int(runs[0])
    status, details = summaries[0]
    outcome_pattern = r"(?:failures|errors|skipped|expected failures|unexpected successes)=(\d+)"
    nonpass = sum(int(n) for n in re.findall(outcome_pattern, details))
    if details and any(not re.fullmatch(outcome_pattern, part.strip()) for part in details.split(",")):
        return None
    if nonpass > total or (exit_code != 0 and status == "OK") or (exit_code == 0 and status == "FAILED"):
        return None
    if status == "FAILED" and nonpass == 0:
        return None
    return total - nonpass, total


def verifier_allows_skipped(spec_allow_skipped: bool = False) -> bool:
    """Allow legitimate skipped/ignored tests only when explicitly opted in."""
    if spec_allow_skipped:
        return True
    return os.environ.get("ONECODE_VERIFIER_ALLOW_SKIPPED", "").strip().lower() in {"1", "true", "yes", "on"}


def is_compileall_command(command: Sequence[str]) -> bool:
    from onecode.kernel.verifier_classification import is_compileall_command as _check

    return _check(command, _python_executable_allowed)


_is_compileall_command = is_compileall_command


def is_non_certifying_verifier_result(verifier: dict[str, Any]) -> bool:
    from onecode.kernel.verifier_classification import is_non_certifying_verifier_result as _check

    return _check(verifier, _python_executable_allowed)


def _completed_verifier_verdict(
    returncode: int, stdout: str, stderr: str, *, is_unittest: bool,
    allow_skipped: bool = False,
) -> tuple[VerifierStatus, str | None, VerifierFailureKind | None]:
    """Judge completed evidence without mistaking zero collection for success."""
    if is_unittest:
        text = f"{stdout}\n{stderr}"
        # Python versions differ between OK/exit0 and NO TESTS RAN/exit5.
        # Accept either only as uncollected, never as verification success.
        runs = re.findall(r"^\s*Ran\s+(\d+)\s+tests?\b", text, re.MULTILINE)
        summaries = re.findall(r"^\s*(OK|NO TESTS RAN)\s*$", text, re.MULTILINE)
        if returncode in {0, 5} and runs == ["0"] and len(summaries) == 1:
            return "skipped", "no_unittest_collected", None
    if returncode != 0:
        return "failed", "verifier_failed", "command_failed"
    if not is_unittest:
        return "passed", None, None
    counts = parse_unittest_assertion_counts(stdout, stderr, returncode)
    if counts is None:
        return "failed", "verifier_empty_or_aborted", "command_failed"
    if counts[1] == 0:
        return "skipped", "no_unittest_collected", None
    effective_allow_skipped = verifier_allows_skipped(allow_skipped)
    if effective_allow_skipped:
        if counts[0] <= 0 or not unittest_completion_matches(stdout, stderr, returncode, allow_skipped=True):
            return "failed", "verifier_incomplete_tests", "command_failed"
        return "passed", None, None
    if counts[0] != counts[1]:
        return "failed", "verifier_incomplete_tests", "command_failed"
    if not unittest_completion_matches(stdout, stderr, returncode):
        return "failed", "verifier_empty_or_aborted", "command_failed"
    return "passed", None, None


def _declared_verifier_verdict(command: list[str], code: int, stdout: str, stderr: str,
                               *, is_unittest: bool, completion_token: str | None = None,
                               allow_skipped: bool = False) -> tuple[VerifierStatus, str | None, VerifierFailureKind | None]:
    from onecode.kernel.native_verifiers import native_completed_verdict

    native = native_completed_verdict(
        command, code, stdout, stderr, completion_token=completion_token, allow_skipped=allow_skipped,
    )
    if native is not None:
        return native  # type: ignore[return-value]
    return _completed_verifier_verdict(code, stdout, stderr, is_unittest=is_unittest, allow_skipped=allow_skipped)


def _verifier_evidence_origin(command: list[str], verification_run: dict[str, Any] | None) -> str:
    from onecode.kernel.native_verifiers import native_test_runner

    if _is_compileall_command(command):
        return 'syntax_check_only'
    native = native_test_runner(command)
    if native is not None:
        return 'controlled_pytest_observer' if native[0] == 'pytest' else 'native_runner_summary'
    return 'controlled_unittest_observer' if verification_run is not None else 'declared_process_exit'


def guarded_unittest_progress(stdout: str, stderr: str, exit_code: int | None) -> tuple[int, int] | None:
    """Read successful/selected method counts from one complete, internally consistent run.

    The in-process guard records lifecycle evidence. Legacy v1 receipts cover
    a fully successful collection. Partial v2 receipts also cover its outcomes.
    """
    prefix = "ONECODE_UNITTEST_COMPLETE="
    records = [line for line in f"{stdout}\n{stderr}".splitlines() if line.startswith(prefix)]
    counts = parse_unittest_assertion_counts(stdout, stderr, exit_code)
    if type(exit_code) is not int or exit_code not in {0, 1} or counts is None or counts[1] <= 0 or len(records) != 1:
        return None
    raw = records[0][len(prefix):]
    if len(raw) > 2048:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or json.dumps(data, sort_keys=True, separators=(",", ":")) != raw:
        return None
    if data.get("completed") is not True or data.get("integrity") is not True:
        return None
    passed, total = counts
    count_keys = {"collected", "ran", "started", "stopped"}
    digest_keys = {"collected_ids", "started_ids", "stopped_ids", "succeeded_ids"}
    keys = count_keys | digest_keys | {"succeeded", "version", "completed", "integrity", "nonpass", "bad"}
    partial = passed < total
    if partial:
        keys |= {"outcomes", "outcomes_accounted", "expected_succeeded_ids"}
    if set(data) != keys or type(data["version"]) is not int or data["version"] != (2 if partial else 1):
        return None
    expected = {key: total for key in count_keys}
    expected.update(succeeded=passed, nonpass=total - passed)
    if any(type(data[key]) is not int or data[key] != value for key, value in expected.items()):
        return None
    if any(not isinstance(data[key], str) or not re.fullmatch(r"[0-9a-f]{64}", data[key]) for key in digest_keys):
        return None
    if data["collected_ids"] != data["started_ids"] or data["collected_ids"] != data["stopped_ids"]:
        return None
    if not partial:
        if exit_code == 0 and type(data["bad"]) is int and data["bad"] == 0 and data["succeeded_ids"] == data["collected_ids"]:
            return counts
        return None
    outcomes = data["outcomes"]
    if not isinstance(outcomes, dict) or set(outcomes) != {"failures", "errors", "skipped", "expected failures", "unexpected successes"}:
        return None
    if any(type(n) is not int or n < 0 for n in outcomes.values()):
        return None
    bad = outcomes["failures"] + outcomes["errors"] + outcomes["unexpected successes"]
    if (
        data["outcomes_accounted"] is not True
        or data["succeeded_ids"] != data["expected_succeeded_ids"]
        or data["succeeded_ids"] == data["collected_ids"]
        or sum(outcomes.values()) != total - passed
        or type(data["bad"]) is not int
        or data["bad"] != bad
        or exit_code != int(bad > 0)
    ):
        return None
    # Reconcile categories as well as the total with the native runner's summary.
    summary = re.search(r"^\s*(?:OK|FAILED)\s*\(([^\n]*)\)\s*$", f"{stdout}\n{stderr}", re.MULTILINE)
    if summary is None:
        return None
    reported = [part.strip() for part in summary[1].split(",")]
    return counts if sorted(reported) == sorted(f"{key}={n}" for key, n in outcomes.items() if n) else None


def unittest_completion_matches(
    stdout: str, stderr: str, exit_code: int | None, *, allow_skipped: bool = False,
) -> bool:
    """Certify a successful exit with a complete guarded pass of the selected tests."""
    counts = guarded_unittest_progress(stdout, stderr, exit_code)
    if exit_code != 0 or counts is None or counts[1] <= 0:
        return False
    if counts[0] == counts[1]:
        return True
    if not verifier_allows_skipped(allow_skipped) or counts[0] <= 0:
        return False
    combined_lines = f"{stdout}\n{stderr}".splitlines()
    if any(line.startswith("ONECODE_UNITTEST_EXTERNAL_SKIP=") for line in combined_lines):
        return False
    prefix = "ONECODE_UNITTEST_COMPLETE="
    records = [line for line in combined_lines if line.startswith(prefix)]
    if len(records) != 1:
        return False
    try:
        data = json.loads(records[0][len(prefix):])
    except (ValueError, RecursionError):
        return False
    outcomes = data.get("outcomes") if isinstance(data, dict) else None
    if not isinstance(outcomes, dict):
        return False
    return (
        data.get("version") == 2
        and outcomes.get("failures") == 0
        and outcomes.get("errors") == 0
        and outcomes.get("unexpected successes") == 0
        and outcomes.get("expected failures") == 0
        and outcomes.get("skipped", 0) > 0
    )


def verifier_command_allowed(command: list[str]) -> bool:
    from onecode.kernel.native_verifiers import native_verifier_allowed

    if native_verifier_allowed(command):
        return True
    command_tuple = tuple(command)
    if command_tuple in ALLOWED_VERIFIER_COMMANDS:
        return True
    if not command or not _python_executable_allowed(command[0]):
        return False
    for allowed in ALLOWED_VERIFIER_COMMANDS:
        if not allowed:
            continue
        if _python_executable_allowed(allowed[0]) and tuple(command[1:]) == tuple(allowed[1:]):
            return True
    args = list(command[1:])
    if args and args[0] == "-P":
        args = args[1:]
    if len(args) >= 2 and args[:2] == ["-m", "unittest"]:
        remaining = args[2:]
        non_flags = [arg for arg in remaining if arg not in ALLOWED_UNITTEST_FLAGS]
        if non_flags[:2] == ["discover", "-s"] and len(non_flags) == 3:
            start_dir = non_flags[2].replace("\\", "/")
            if start_dir == "tests" or (start_dir.startswith("tests/") and ".." not in start_dir):
                if all(arg in ALLOWED_UNITTEST_FLAGS or arg in {"discover", "-s", non_flags[2]} for arg in remaining):
                    return True
        elif all(arg in ALLOWED_UNITTEST_FLAGS or not arg.startswith("-") for arg in remaining):
            if non_flags and all(_is_safe_test_target(target) for target in non_flags):
                return True
            elif not non_flags:
                return True
    return False


@dataclass(frozen=True)
class VerifierSpec:
    id: str
    command: list[str]
    cwd: str
    # None means "no explicit budget": the sandbox default applies. Any explicit
    # value is the real wall-clock budget for the verification run.
    timeout_ms: int | None
    allow_skipped: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or self.id == "":
            raise ValueError("verifier id must be a non-empty string")
        if not isinstance(self.command, list) or not self.command:
            raise ValueError("verifier command must be a non-empty string list")
        if not all(isinstance(part, str) and part != "" for part in self.command):
            raise ValueError("verifier command must be a non-empty string list")
        if not isinstance(self.cwd, str) or self.cwd == "":
            raise ValueError("verifier cwd must be a non-empty string")
        if self.timeout_ms is not None and (
            isinstance(self.timeout_ms, bool)
            or not isinstance(self.timeout_ms, int)
            or self.timeout_ms <= 0
        ):
            raise ValueError("verifier timeout_ms must be positive")
        if not isinstance(self.allow_skipped, bool):
            raise ValueError("verifier allow_skipped must be a boolean")


@dataclass(frozen=True)
class VerifierResult:
    id: str
    status: VerifierStatus
    reason: str | None
    failure_kind: VerifierFailureKind | None
    exit_code: int | None
    duration_ms: int
    stdout_tail: str
    stderr_tail: str
    stdout_sha256: str = ""
    stderr_sha256: str = ""
    cwd: str = ""
    command: list[str] = field(default_factory=list)
    container_id: str | None = None
    container_image: str | None = None
    container_arch: str | None = None
    verification_run: dict[str, Any] | None = None
    evidence_origin: str = 'declared_process_exit'
    tamper_resistant: bool = False

    def __post_init__(self) -> None:
        if not self.stdout_sha256 and self.stdout_tail is not None:
            object.__setattr__(self, "stdout_sha256", hashlib.sha256(self.stdout_tail.encode("utf-8")).hexdigest())
        if not self.stderr_sha256 and self.stderr_tail is not None:
            object.__setattr__(self, "stderr_sha256", hashlib.sha256(self.stderr_tail.encode("utf-8")).hexdigest())
        if not self.cwd:
            object.__setattr__(self, "cwd", ".")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.container_id is None:
            data.pop("container_id", None)
            data.pop("container_image", None)
            data.pop("container_arch", None)
        if self.verification_run is None:
            data.pop("verification_run", None)
        return data


@dataclass(frozen=True)
class VerifierPolicy:
    specs: dict[str, VerifierSpec]

    def require(self, verifier_id: str) -> VerifierSpec:
        try:
            return self.specs[verifier_id]
        except KeyError as exc:
            raise ValueError(f"unknown verifier id: {verifier_id}") from exc


def load_verifier_policy(path: Path) -> VerifierPolicy:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError("invalid verifier policy: missing_file") from exc
    except json.JSONDecodeError as exc:
        raise ValueError("invalid verifier policy: invalid_json") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid verifier policy: root must be an object")
    verifiers = data.get("verifiers")
    if not isinstance(verifiers, list):
        raise ValueError("invalid verifier policy: verifiers must be a list")
    specs: dict[str, VerifierSpec] = {}
    for index, value in enumerate(verifiers, start=1):
        if not isinstance(value, dict):
            raise ValueError(f"invalid verifier {index}: verifier must be an object")
        unknown_fields = sorted(set(value) - {"id", "command", "cwd", "timeout_ms", "allow_skipped"})
        if unknown_fields:
            raise ValueError(f"invalid verifier {index}: unknown fields: {', '.join(unknown_fields)}")
        raw_allow_skipped = value.get("allow_skipped", False)
        if not isinstance(raw_allow_skipped, bool):
            raise ValueError(f"invalid verifier {index}: allow_skipped must be a boolean")
        spec = VerifierSpec(
            id=value.get("id", ""),
            command=value.get("command", []),
            cwd=value.get("cwd", ""),
            timeout_ms=value.get("timeout_ms"),
            allow_skipped=raw_allow_skipped,
        )
        if spec.id in specs:
            raise ValueError(f"duplicate verifier id: {spec.id}")
        if not verifier_command_allowed(spec.command):
            raise ValueError(f"invalid verifier {index}: verifier command is not allowed")
        specs[spec.id] = spec
    return VerifierPolicy(specs=specs)


def verifier_policy_data(preset_ids: list[str] | None = None) -> dict[str, Any]:
    selected_ids = preset_ids or ["python-unittest"]
    verifiers = []
    seen = set()
    for preset_id in selected_ids:
        if preset_id not in VERIFIER_POLICY_PRESETS:
            raise ValueError(f"unknown verifier policy preset: {preset_id}")
        if preset_id in seen:
            raise ValueError(f"duplicate verifier policy preset: {preset_id}")
        seen.add(preset_id)
        verifiers.append(dict(VERIFIER_POLICY_PRESETS[preset_id]))
    return {"verifiers": verifiers}


def verifier_policy_presets_summary() -> dict[str, Any]:
    return {
        "presets": [
            {
                "id": preset_id,
                "command": list(preset["command"]),  # type: ignore
                "cwd": preset["cwd"],
                "timeout_ms": preset["timeout_ms"],
            }
            for preset_id, preset in sorted(VERIFIER_POLICY_PRESETS.items())
        ]
    }


def workspace_relative_path(workspace: Path, path: Path) -> str:
    try:
        return path.relative_to(workspace).as_posix()
    except ValueError:
        return path.as_posix()


def resolve_policy_output_path(workspace: Path, output: str) -> Path:
    workspace_root = workspace.resolve()
    output_path = Path(output)
    resolved = output_path.resolve() if output_path.is_absolute() else (workspace_root / output_path).resolve()
    if resolved != workspace_root and workspace_root not in resolved.parents:
        raise ValueError("verifier policy output outside workspace")
    return resolved


def write_verifier_policy(
    workspace: Path,
    output: str = DEFAULT_VERIFIER_POLICY_PATH,
    preset_ids: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    workspace_root = workspace.resolve()
    policy_path = resolve_policy_output_path(workspace_root, output)
    if policy_path.exists() and not force:
        raise ValueError("verifier policy output already exists")
    data = verifier_policy_data(preset_ids)
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    load_verifier_policy(policy_path)
    return {
        "status": "completed",
        "path": workspace_relative_path(workspace_root, policy_path),
        "verifier_ids": [verifier["id"] for verifier in data["verifiers"]],
    }


def resolve_verifier_cwd(workspace: Path, cwd: str) -> Path:
    workspace_root = workspace.resolve()
    resolved = (workspace_root / cwd).resolve()
    if resolved != workspace_root and workspace_root not in resolved.parents:
        raise ValueError("verifier cwd outside workspace")
    return resolved


def tail_text(value: bytes) -> str:
    return value[-TAIL_LIMIT:].decode("utf-8", errors="replace")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _maybe_unittest_verification_run(
    workspace: Path,
    spec: VerifierSpec,
    stdout: bytes,
    stderr: bytes,
    status: VerifierStatus,
    exit_code: int | None,
    sandbox_config: SandboxConfig | None,
) -> dict[str, Any] | None:
    is_unittest = any(spec.command[idx : idx + 2] == ["-m", "unittest"] for idx in range(1, len(spec.command) - 1))
    if not is_unittest or exit_code not in {0, 1} or status not in {"passed", "failed"}:
        return None
    from onecode.kernel.repair_comparison import build_verifier_unittest_run

    return build_verifier_unittest_run(
        workspace=workspace,
        spec=spec,
        stdout=stdout.decode("utf-8", errors="replace"),
        stderr=stderr.decode("utf-8", errors="replace"),
        exit_code=exit_code,
        sandbox_config=sandbox_config,
    )


def _guarded_declared_command(command: list[str]) -> tuple[list[str], str | None, bool]:
    from onecode.kernel.native_verifiers import guarded_go_test_command, native_test_runner
    from onecode.kernel.native_pytest import guarded_pytest_command

    native = native_test_runner(command)
    if native is not None and native[0] == 'pytest':
        wrapped, token = guarded_pytest_command(command, native[1])
        return wrapped, token, False
    if native is not None and native[0] == 'go':
        return guarded_go_test_command(command), None, False
    is_unittest = any(command[index:index + 2] == ['-m', 'unittest'] for index in range(1, len(command) - 1))
    return guarded_unittest_command(command), None, is_unittest


def _verifier_exception_result(
    reason: str, message: str, failure_kind: VerifierFailureKind = "exception"
) -> tuple[bytes, bytes, VerifierStatus, str, VerifierFailureKind, int | None]:
    return b"", message.encode("utf-8"), "failed", reason, failure_kind, None


def _verifier_budget_sandbox(config: SandboxConfig, command: list[str]) -> SandboxConfig:
    from onecode.kernel.model_budget import current_model_budget

    active = current_model_budget()
    if active is not None and active.max_wallclock_seconds is not None:
        remaining = active.started_at + active.max_wallclock_seconds - time.monotonic()
        if remaining < 1:
            raise subprocess.TimeoutExpired(command, max(0.0, remaining))
        return replace(config, timeout_seconds=min(config.timeout_seconds, int(remaining)))
    return config


def _emit_verifier_started(
    trace_path: Path | None,
    trace_id: str,
    run_id: str,
    spec: VerifierSpec,
) -> None:
    if trace_path is None:
        return
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=trace_id,
            run_id=run_id,
            span_id=f"verifier-{spec.id}",
            parent_span_id="run",
            event_type="verifier_started",
            status="started",
            payload={"verifier_id": spec.id, "command": list(spec.command), "cwd": spec.cwd},
        ),
    )


def _emit_verifier_completed(
    trace_path: Path | None,
    trace_id: str,
    run_id: str,
    spec: VerifierSpec,
    result: VerifierResult,
) -> None:
    if trace_path is None:
        return
    write_trace_event(
        trace_path,
        TraceEvent(
            trace_id=trace_id,
            run_id=run_id,
            span_id=f"verifier-{spec.id}",
            parent_span_id="run",
            event_type="verifier_completed",
            status=result.status,
            payload={
                "verifier_id": spec.id,
                "reason": result.reason,
                "failure_kind": result.failure_kind,
                "exit_code": result.exit_code,
                "stdout_sha256": result.stdout_sha256,
                "stderr_sha256": result.stderr_sha256,
            },
            duration_ms=result.duration_ms,
        ),
    )


def run_verifier(
    workspace: Path,
    spec: VerifierSpec,
    trace_path: Path | None = None,
    trace_id: str | None = None,
    run_id: str | None = None,
    sandbox_config: SandboxConfig | None = None,
) -> VerifierResult:
    resolved_cwd = resolve_verifier_cwd(workspace, spec.cwd)
    started_at = time.monotonic()
    resolved_trace_id = trace_id or run_id or "verifier"
    resolved_run_id = run_id or resolved_trace_id
    _emit_verifier_started(trace_path, resolved_trace_id, resolved_run_id, spec)
    stdout = b""
    stderr = b""
    try:
        if sandbox_config is not None:
            try:
                sandbox_config = with_runnable_image(sandbox_config)
                # The policy's timeout_ms is the budget that actually runs the
                # verifier; the sandbox default only applies when it is unset.
                sandbox_config = with_timeout_budget(sandbox_config, spec.timeout_ms)
                container_workdir = "/workspace"
                if resolved_cwd != workspace.resolve():
                    rel_cwd = resolved_cwd.relative_to(workspace.resolve()).as_posix()
                    container_workdir = f"/workspace/{rel_cwd}"
                sandbox_config = replace(sandbox_config, workdir=container_workdir)
                guarded_command, completion_token, is_unittest = _guarded_declared_command(list(spec.command))
                if image_platform_mismatch(sandbox_config.image):
                    stdout = b""
                    stderr = b"image_platform_mismatch"
                    status: VerifierStatus = "failed"
                    reason: str | None = "image_platform_mismatch"
                    failure_kind: VerifierFailureKind | None = "exception"
                    exit_code: int | None = None
                elif is_unittest and logical_unittest_command(guarded_command) is None:
                    stdout = b""
                    stderr = b"The declared unittest command cannot use the trusted execution guard."
                    status = "failed"
                    reason = "unittest_guard_unsupported"
                    failure_kind = "command_failed"
                    exit_code = None
                else:
                    sandbox_config = _verifier_budget_sandbox(sandbox_config, guarded_command)
                    completed = run_in_sandbox(
                        sandbox_config,
                        container_argv(guarded_command),
                    )
                    stderr_str = completed.stderr if isinstance(completed.stderr, str) else completed.stderr.decode("utf-8", errors="replace")
                    if completed.returncode != 0 and docker_sandbox_unavailable(stderr_str):
                        stdout = b""
                        stderr = (
                            b"Sandbox required but Docker daemon is unavailable."
                            if _docker_daemon_unavailable(stderr_str)
                            else stderr_str.encode("utf-8")
                        )
                        status = "failed"
                        reason = "sandbox_required"
                        failure_kind = "exception"
                        exit_code = None
                    elif interpreter_missing(completed.returncode, stderr_str):
                        stdout = b""
                        stderr = stderr_str.encode("utf-8")
                        status = "failed"
                        reason = "interpreter_not_found"
                        failure_kind = "exception"
                        exit_code = completed.returncode
                    else:
                        stdout = completed.stdout.encode("utf-8") if isinstance(completed.stdout, str) else completed.stdout
                        stderr = stderr_str.encode("utf-8")
                        exit_code = completed.returncode
                        status, reason, failure_kind = _declared_verifier_verdict(
                            spec.command, completed.returncode, stdout.decode("utf-8", errors="replace"),
                            stderr_str, is_unittest=is_unittest, completion_token=completion_token,
                            allow_skipped=verifier_allows_skipped(spec.allow_skipped),
                        )
            except FileNotFoundError:
                stdout, stderr, status, reason, failure_kind, exit_code = _verifier_exception_result(
                    "sandbox_required", "Sandbox required but Docker is not installed on host system."
                )
            except ValueError as exc:
                stdout, stderr, status, reason, failure_kind, exit_code = _verifier_exception_result(
                    "sandbox_config_invalid", f"Sandbox configuration error: {exc}"
                )
        else:
            stdout = b""
            stderr = b"Verifier execution halted: Sandbox configuration is required to execute verifier checks safely. Execution on the bare host is prohibited."
            status = "failed"
            reason = "sandbox_required"
            failure_kind = "exception"
            exit_code = None
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, bytes) else b""
        stderr = exc.stderr if isinstance(exc.stderr, bytes) else b""
        status = "failed"
        reason = "verifier_timeout"
        failure_kind = "timeout"
        exit_code = None
    duration_ms = int((time.monotonic() - started_at) * 1000)
    verification_run = _maybe_unittest_verification_run(
        workspace, spec, stdout, stderr, status, exit_code, sandbox_config,
    )
    diagnostic_stderr = stderr
    if verification_run is not None:
        # Per-case evidence has been validated and retained in verification_run.
        # Its large transport record must not crowd out native failure diagnostics.
        # Keep the completion receipt, and use the original bytes for all hashes.
        diagnostic_stderr = b"".join(
            line for line in stderr.splitlines(keepends=True)
            if not line.startswith(b"ONECODE_UNITTEST_CASES=")
        )
    result = VerifierResult(
        id=spec.id,
        status=status,
        reason=reason,
        failure_kind=failure_kind,
        exit_code=exit_code,
        duration_ms=duration_ms,
        stdout_tail=tail_text(stdout),
        stderr_tail=tail_text(diagnostic_stderr),
        evidence_origin=_verifier_evidence_origin(spec.command, verification_run),
        stdout_sha256=sha256_bytes(stdout),
        stderr_sha256=sha256_bytes(stderr),
        cwd=spec.cwd,
        command=list(spec.command),
        verification_run=verification_run,
    )
    _emit_verifier_completed(trace_path, resolved_trace_id, resolved_run_id, spec, result)
    return result


def validate_selected_verifiers(workspace: Path, policy: VerifierPolicy, verifier_ids: list[str]) -> list[VerifierSpec]:
    specs = [policy.require(verifier_id) for verifier_id in verifier_ids]
    for spec in specs:
        resolve_verifier_cwd(workspace, spec.cwd)
    return specs


def resolve_verifier_specs(
    workspace: Path,
    verifier_ids: str | Sequence[str] | None,
) -> tuple[VerifierSpec, ...] | None:
    if verifier_ids is None:
        return None
    if isinstance(verifier_ids, str):
        raw_items = [item.strip() for item in verifier_ids.split(",")]
    else:
        raw_items = [str(item).strip() for item in verifier_ids if isinstance(item, str)]
    ids = [item for item in raw_items if item and item.lower() != "none"]
    if not ids:
        return None
    policy_path = workspace / DEFAULT_VERIFIER_POLICY_PATH
    policy: VerifierPolicy | None = load_verifier_policy(policy_path) if policy_path.is_file() else None
    resolved: list[VerifierSpec] = []
    seen: set[str] = set()
    for vid in ids:
        if vid in seen:
            continue
        if policy is not None and vid in policy.specs:
            spec = validate_selected_verifiers(workspace, policy, [vid])[0]
        elif vid in VERIFIER_POLICY_PRESETS:
            preset: dict[str, Any] = VERIFIER_POLICY_PRESETS[vid]
            spec = VerifierSpec(
                id=str(preset["id"]),
                command=list(preset["command"]),
                cwd=str(preset["cwd"]),
                timeout_ms=int(preset["timeout_ms"]),
            )
            resolve_verifier_cwd(workspace, spec.cwd)
        else:
            raise ValueError(f"unknown verifier: {vid}")
        resolved.append(spec)
        seen.add(vid)
    return tuple(resolved) if resolved else None


def targeted_test_for_path(workspace: Path, modified_path: str) -> str | None:
    if not isinstance(modified_path, str) or not modified_path:
        return None
    try:
        path_obj = Path(modified_path)
        if path_obj.is_absolute():
            normalized = path_obj.resolve().relative_to(workspace.resolve()).as_posix()
        else:
            normalized = modified_path.replace("\\", "/")
    except ValueError:
        return None
    if ".." in normalized or normalized.startswith("/"):
        return None
    if normalized.startswith("tests/") and normalized.endswith(".py"):
        target = workspace / normalized
        return normalized if target.is_file() else None
    if normalized.startswith("src/") and normalized.endswith(".py"):
        stem = Path(normalized).stem
        candidate = f"tests/test_{stem}.py"
        target = workspace / candidate
        if target.is_file():
            return candidate
    return None


def run_two_stage_verifier(
    workspace: Path,
    targeted_test: str | None = None,
    trace_path: Path | None = None,
    trace_id: str | None = None,
    run_id: str | None = None,
    sandbox_config: SandboxConfig | None = None,
    timeout_ms: int = 120_000,
) -> tuple[VerifierResult, list[VerifierResult]]:
    results: list[VerifierResult] = []
    if targeted_test:
        stage1_spec = VerifierSpec(
            id="python-unittest-targeted",
            command=["python3", "-m", "unittest", targeted_test],
            cwd=".",
            timeout_ms=min(30_000, timeout_ms),
        )
        stage1_result = run_verifier(
            workspace,
            stage1_spec,
            trace_path=trace_path,
            trace_id=trace_id,
            run_id=run_id,
            sandbox_config=sandbox_config,
        )
        results.append(stage1_result)
        if stage1_result.status != "passed":
            return stage1_result, results

    import os
    import shlex

    host_cmd_env = os.environ.get("ONECODE_HOST_VERIFIER_CMD")
    has_host_script = (workspace / "verifier.py").is_file()
    if host_cmd_env:
        stage2_cmd = shlex.split(host_cmd_env)
        stage2_id = "host-verifier"
    elif has_host_script and not (workspace / "tests").is_dir():
        stage2_cmd = ["python3", "verifier.py"]
        stage2_id = "host-verifier"
    else:
        stage2_cmd = ["python3", "-m", "unittest", "discover", "-s", "tests"]
        stage2_id = "python-unittest"

    stage2_spec = VerifierSpec(
        id=stage2_id,
        command=stage2_cmd,
        cwd=".",
        timeout_ms=timeout_ms,
    )
    stage2_result = run_verifier(
        workspace,
        stage2_spec,
        trace_path=trace_path,
        trace_id=trace_id,
        run_id=run_id,
        sandbox_config=sandbox_config,
    )
    results.append(stage2_result)
    return stage2_result, results


SHADOWED_STDLIB_MODULES = frozenset({
    "json", "os", "sys", "subprocess", "pathlib", "shutil",
    "unittest", "pytest", "io", "re", "time", "builtins", "site",
})


_AUDIT_SKIP_DIRS = frozenset({".git", ".github", ".onecode", "__pycache__", "node_modules", ".venv"})


def audit_workspace_for_sys_path_hijacking(workspace: Path) -> list[str]:
    """Reject files that would shadow the verifier's standard library imports from any workspace directory."""
    violations: list[str] = []
    if not workspace.is_dir():
        return violations
    for current, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [name for name in dirnames if name not in _AUDIT_SKIP_DIRS and not name.startswith(".")]
        folder = Path(current)
        relative = folder.relative_to(workspace).as_posix()
        location = "workspace root" if relative == "." else relative
        present = set(filenames)
        for name in SHADOWED_STDLIB_MODULES:
            for suffix in (".py", ".pyw", ".so"):
                filename = f"{name}{suffix}"
                if filename in present:
                    violations.append(f"Rogue standard library module shadowing '{filename}' in {location}")
            if name in dirnames and (folder / name / "__init__.py").is_file():
                violations.append(f"Rogue package shadowing standard library '{name}' in {location}")
        for filename in filenames:
            if filename in {"sitecustomize.py", "usercustomize.py"} or filename.endswith(".pth"):
                violations.append(f"Rogue import hook '{filename}' in {location}")
    return violations


def assertion_counts(detail: dict[str, Any]) -> tuple[int, int] | None:
    for passed_key, total_key in (("tests_passed", "tests_total"), ("passed", "total")):
        passed = detail.get(passed_key)
        total = detail.get(total_key)
        if isinstance(passed, bool) or isinstance(total, bool):
            continue
        if isinstance(passed, int) and isinstance(total, int):
            return passed, total
    return None


def _reward_numbers_disagree(reward: float, detail: dict[str, Any]) -> bool:
    for key in ("overall", "reward"):
        value = detail.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if abs(float(value) - reward) > 1e-6:
            return True
    return False


def _test_records_invalid(tests: object, total: int) -> bool:
    if not isinstance(tests, list):
        return False
    if not tests or len(tests) != total:
        return True
    for item in tests:
        if not isinstance(item, dict) or not isinstance(item.get("passed"), bool) or item.get("passed") is False:
            return True
    return False


def _count_ratio_problem(reward: float, counts: tuple[int, int] | None) -> str:
    if counts is None:
        return ""
    passed, total = counts
    if total <= 0 or passed < 0 or passed > total:
        return "assertion counts are outside the test total"
    if abs(reward - (passed / total)) > 0.02:
        return "reward.txt does not match tests_passed / tests_total"
    return ""


def _hidden_failure_problem(reward: float, detail: dict[str, Any]) -> str:
    failed = detail.get("tests_failed")
    if isinstance(failed, bool) or not isinstance(failed, int):
        return ""
    if failed > 0 and abs(reward - 1.0) < 1e-6:
        return "a full score cannot include tests_failed"
    return ""


def full_score_problem(returncode: int | None, reward: float, detail: dict[str, Any]) -> str:
    """Return a forgery explanation when a positive or full score disagrees with the verifier evidence."""
    counts = assertion_counts(detail)
    if returncode not in (None, 0) and reward > 0.0:
        return "reward.txt claimed a positive score but the verifier exited non-zero"
    if not math.isfinite(reward) or reward < 0.0 or reward > 1.0:
        return "reward.txt is outside the closed range from 0 to 1"
    if _reward_numbers_disagree(reward, detail):
        return "reward.txt does not match reward.json overall"
    ratio_problem = _count_ratio_problem(reward, counts)
    if ratio_problem:
        return ratio_problem
    hidden_failure = _hidden_failure_problem(reward, detail)
    if hidden_failure:
        return hidden_failure
    if returncode == 0 and abs(reward - 1.0) < 1e-6:
        if counts is None or counts[1] <= 0 or counts[0] != counts[1]:
            return "a full score requires tests_passed == tests_total and tests_total > 0"
        if _test_records_invalid(detail.get("tests"), counts[1]):
            return "reward.json tests do not match the claimed assertion counts"
    return ""


def apply_host_reward_policy(
    *,
    returncode: int | None,
    reward: object,
    detail: dict[str, Any],
    timed_out: bool,
) -> tuple[object, str | None, VerifierFailureKind | None]:
    if timed_out:
        return reward, "verifier_timeout", "timeout"
    if isinstance(reward, (int, float)) and not isinstance(reward, bool):
        problem = full_score_problem(returncode, float(reward), detail)
        if problem:
            return 0.0, "reward_forgery_detected", "command_failed"
    if returncode == 0 and reward == 1.0:
        return reward, None, None
    return reward, "verifier_failed", "command_failed"


def _read_grade_artifacts(log_dir: Path) -> tuple[object, dict[str, Any], str]:
    reward: object = "ungraded"
    detail: dict[str, Any] = {}
    raw_json = ""
    reward_file = log_dir / "reward.txt"
    if reward_file.is_file():
        text = reward_file.read_text(encoding="utf-8").strip()
        try:
            reward = float(text)
        except ValueError:
            reward = text or "ungraded"
    reward_json_file = log_dir / "reward.json"
    if reward_json_file.is_file():
        try:
            raw_json = reward_json_file.read_text(encoding="utf-8").strip()
            parsed = json.loads(raw_json) if raw_json else None
        except (OSError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            detail = parsed
    return reward, detail, raw_json


def run_host_verifier(
    workspace: Path,
    verifier_path: Path | str,
    timeout_seconds: float = 180.0,
    sandbox_config: Any | None = None,
) -> tuple[VerifierResult, object]:
    """Execute an external benchmark verifier on host or in container with isolated WORKSPACE and LOG_DIR.

    Returns (VerifierResult, host_reward).
    Strict passing condition: proc.returncode == 0 and host_reward == 1.0.
    """
    verifier = Path(verifier_path).expanduser().resolve()
    violations = audit_workspace_for_sys_path_hijacking(workspace)
    if violations:
        detail_text = "; ".join(violations)
        result = VerifierResult(
            id="host-verifier",
            status="failed",
            reason="sys_path_hijack_detected",
            failure_kind="exception",
            exit_code=1,
            duration_ms=0,
            stdout_tail="",
            stderr_tail=detail_text,
            stdout_sha256=sha256_bytes(b""),
            stderr_sha256=sha256_bytes(detail_text.encode("utf-8")),
            cwd=str(workspace),
            command=[sys.executable, str(verifier)],
        )
        return result, 0.0
    if not verifier.is_file():
        result = VerifierResult(
            id="host-verifier",
            status="failed",
            reason="host_verifier_not_found",
            failure_kind="exception",
            exit_code=None,
            duration_ms=0,
            stdout_tail="",
            stderr_tail=f"Verifier file not found: {verifier}",
            stdout_sha256=sha256_bytes(b""),
            stderr_sha256=sha256_bytes(f"Verifier file not found: {verifier}".encode("utf-8")),
            cwd=str(workspace),
            command=[sys.executable, str(verifier)],
        )
        return result, "ungraded"

    if sandbox_config is not None:
        return _run_container_verifier(
            workspace=workspace,
            verifier=verifier,
            sandbox_config=sandbox_config,
            timeout_seconds=timeout_seconds,
        )
    return _run_native_host_verifier(
        workspace=workspace,
        verifier=verifier,
        timeout_seconds=timeout_seconds,
    )


_SENSITIVE_ENV_TOKENS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH", "COOKIE", "BEARER")
_SENSITIVE_ENV_PREFIXES = ("OPENAI_", "ANTHROPIC_", "DEEPSEEK_", "GEMINI_", "ONECODE_WEB_")


def _sanitized_host_verifier_env(workspace: Path, log_dir: Path, shim: Path) -> dict[str, str]:
    """Build a native host verifier environment without inheriting credentials or API keys."""
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(tok in upper for tok in _SENSITIVE_ENV_TOKENS):
            continue
        if upper.startswith(_SENSITIVE_ENV_PREFIXES):
            continue
        env[key] = value
    env["WORKSPACE"] = str(workspace.resolve())
    env["LOG_DIR"] = str(log_dir)
    env["PATH"] = str(shim) + os.pathsep + env.get("PATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONSAFEPATH"] = "1"
    return env


def _run_native_host_verifier(
    workspace: Path,
    verifier: Path,
    timeout_seconds: float = 180.0,
) -> tuple[VerifierResult, object]:
    import tempfile

    log_dir = Path(tempfile.mkdtemp(prefix="oc-host-grade-"))
    shim = Path(tempfile.mkdtemp(prefix="oc-host-shim-"))
    try:
        try:
            (shim / "python").symlink_to(sys.executable)
            (shim / "python3").symlink_to(sys.executable)
        except OSError:
            pass

        env = _sanitized_host_verifier_env(workspace, log_dir, shim)

        started = time.monotonic()
        try:
            proc = subprocess.run(
                [sys.executable, str(verifier)],
                cwd=str(workspace.resolve()),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            returncode = proc.returncode
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            returncode = None
            stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
            stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
            timed_out = True

        reward, detail, raw_json = _read_grade_artifacts(log_dir)
        if raw_json and raw_json not in stdout:
            stdout = raw_json + "\n" + stdout
        reward, reason, failure_kind = apply_host_reward_policy(
            returncode=returncode,
            reward=reward,
            detail=detail,
            timed_out=timed_out,
        )

        stdout_bytes = stdout.encode("utf-8", errors="replace")
        stderr_bytes = stderr.encode("utf-8", errors="replace")
        checked = VerifierResult(
            id="host-verifier",
            status="passed" if reason is None else "failed",
            reason=reason,
            failure_kind=failure_kind,
            exit_code=returncode,
            duration_ms=duration_ms,
            stdout_tail=tail_text(stdout_bytes),
            stderr_tail=tail_text(stderr_bytes),
            stdout_sha256=sha256_bytes(stdout_bytes),
            stderr_sha256=sha256_bytes(stderr_bytes),
            cwd=str(workspace.resolve()),
            command=[sys.executable, str(verifier)],
        )
        return checked, reward
    finally:
        shutil.rmtree(shim, ignore_errors=True)
        shutil.rmtree(log_dir, ignore_errors=True)


def _build_container_verifier_cmd(
    workspace: Path,
    verifier: Path,
    cfg: Any,
    log_dir: Path,
    cidfile: Path,
) -> list[str]:
    ws_resolved = workspace.resolve()
    verifier_resolved = verifier.resolve()
    mounts = [
        "--mount",
        f"type=bind,src={ws_resolved.as_posix()},dst=/workspace",
        "--mount",
        f"type=bind,src={log_dir.resolve().as_posix()},dst=/log_dir",
    ]
    if verifier_resolved.is_relative_to(ws_resolved):
        container_verifier = f"/workspace/{verifier_resolved.relative_to(ws_resolved).as_posix()}"
    else:
        mounts.extend(
            [
                "--mount",
                f"type=bind,src={verifier_resolved.as_posix()},dst=/verifier/verifier.py,readonly",
            ]
        )
        container_verifier = "/verifier/verifier.py"

    for name in (".git", ".github", ".onecode", "tests", "test", "__tests__"):
        source = ws_resolved / name
        if source.is_dir():
            mounts.extend(
                [
                    "--mount",
                    f"type=bind,src={source.as_posix()},dst=/workspace/{name},readonly",
                ]
            )

    user_flag = []
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        user_flag = ["--user", f"{os.getuid()}:{os.getgid()}"]

    return [
        "docker",
        "run",
        "--rm",
        "--cidfile",
        cidfile.as_posix(),
        "--network",
        cfg.network,
        "--memory",
        cfg.memory,
        "--cpus",
        cfg.cpus,
        "--pids-limit",
        str(cfg.pids_limit),
        "--tmpfs",
        cfg.tmpfs,
        "--security-opt",
        "no-new-privileges",
        # Keep parity with the command sandbox: the verifier runs repository
        # test code, so it must not keep default capabilities or a writable root.
        "--cap-drop",
        "ALL",
        *(["--read-only"] if cfg.read_only else []),
        *user_flag,
        *mounts,
        "--env",
        "WORKSPACE=/workspace",
        "--env",
        "LOG_DIR=/log_dir",
        "--env",
        "PYTHONSAFEPATH=1",
        "--workdir",
        "/workspace",
        cfg.image,
        "python3",
        container_verifier,
    ]


def _run_container_verifier(
    workspace: Path,
    verifier: Path,
    sandbox_config: Any,
    timeout_seconds: float = 180.0,
) -> tuple[VerifierResult, object]:
    from onecode.kernel.sandbox import _image_architecture

    if shutil.which("docker") is None:
        return VerifierResult(
            id="host-verifier",
            status="failed",
            reason="docker_not_found",
            failure_kind="exception",
            exit_code=None,
            duration_ms=0,
            stdout_tail="",
            stderr_tail="Docker executable not found",
            cwd=str(workspace),
            command=["docker", "run"],
        ), "ungraded"

    cfg = with_runnable_image(sandbox_config)
    if image_platform_mismatch(cfg.image):
        return VerifierResult(
            id="host-verifier",
            status="failed",
            reason="image_platform_mismatch",
            failure_kind="exception",
            exit_code=None,
            duration_ms=0,
            stdout_tail="",
            stderr_tail=f"image platform mismatch: {cfg.image}",
            cwd=str(workspace),
            command=["docker", "run"],
        ), "ungraded"

    import tempfile

    grade_root = Path(tempfile.mkdtemp(prefix="oc-container-grade-"))
    log_dir = grade_root / "staging"
    log_dir.mkdir()
    cidfile = grade_root / "container.cid"
    try:
        try:
            os.chmod(log_dir, 0o777)
        except OSError:
            pass

        docker_cmd = _build_container_verifier_cmd(workspace, verifier, cfg, log_dir, cidfile)

        started = time.monotonic()
        try:
            proc = subprocess.run(
                docker_cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            returncode = proc.returncode
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            returncode = None
            stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
            stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
            timed_out = True

        container_id: str | None = None
        container_image: str | None = None
        container_arch: str | None = None
        if cidfile.is_file():
            cid_text = cidfile.read_text(encoding="utf-8").strip()
            if len(cid_text) == 64 and all(c in "0123456789abcdefABCDEF" for c in cid_text):
                container_id = cid_text.lower()
                container_image = cfg.image
                container_arch = _image_architecture(cfg.image)

        if not timed_out and returncode != 0 and docker_sandbox_unavailable(stderr):
            return VerifierResult(
                id="host-verifier",
                status="failed",
                reason=(
                    "docker_daemon_unavailable"
                    if _docker_daemon_unavailable(stderr)
                    else "sandbox_required"
                ),
                failure_kind="exception",
                exit_code=None,
                duration_ms=duration_ms,
                stdout_tail=tail_text(stdout.encode("utf-8", errors="replace")),
                stderr_tail=tail_text(stderr.encode("utf-8", errors="replace")),
                cwd=str(workspace.resolve()),
                command=docker_cmd,
            ), "ungraded"

        reward, detail, raw_json = _read_grade_artifacts(log_dir)
        if raw_json and raw_json not in stdout:
            stdout = raw_json + "\n" + stdout
        reward, reason, failure_kind = apply_host_reward_policy(
            returncode=returncode,
            reward=reward,
            detail=detail,
            timed_out=timed_out,
        )

        stdout_bytes = stdout.encode("utf-8", errors="replace")
        stderr_bytes = stderr.encode("utf-8", errors="replace")
        checked = VerifierResult(
            id="host-verifier",
            status="passed" if reason is None else "failed",
            reason=reason,
            failure_kind=failure_kind,
            exit_code=returncode,
            duration_ms=duration_ms,
            stdout_tail=tail_text(stdout_bytes),
            stderr_tail=tail_text(stderr_bytes),
            stdout_sha256=sha256_bytes(stdout_bytes),
            stderr_sha256=sha256_bytes(stderr_bytes),
            cwd=str(workspace.resolve()),
            command=docker_cmd,
            container_id=container_id,
            container_image=container_image,
            container_arch=container_arch,
        )
        return checked, reward
    finally:
        shutil.rmtree(grade_root, ignore_errors=True)


def task_status_from_results(asset_result: dict[str, Any], verifier_results: list[VerifierResult]) -> dict[str, Any]:
    from onecode.kernel.execution_state_policy import classify_outcome, dispatch_decision, entropy_regulated_state
    from onecode.kernel.outcome_policy import transition_for_code

    status_codes = [
        asset["raw_status_code"]
        for asset in asset_result.get("assets", [])
        if isinstance(asset, dict)
        and isinstance(asset.get("raw_status_code"), int)
        and not isinstance(asset.get("raw_status_code"), bool)
    ]
    for result in verifier_results:
        status_codes.append(
            classify_outcome(
                "completed" if result.status == "passed" else "halted",
                result.reason,
            )
        )
    entropy = entropy_regulated_state(status_codes)
    status_code = int(entropy["status_code"])
    transition = transition_for_code(status_code)
    return {
        "task_status_code": status_code,
        "task_transition_action": transition.action,
        "task_transition_reason": transition.reason,
        "task_dispatch_decision": dispatch_decision(transition.action),
        "task_entropy": entropy["entropy"],
        "task_entropy_decision": entropy["decision"],
        "task_entropy_reason": entropy.get("reason"),
    }

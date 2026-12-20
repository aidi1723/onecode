"""Controlled unittest event producer; invoked by verification_evidence, not a safety boundary.

The event file is separate from test stdout. A hostile test runs with the same
process authority and can tamper with instrumentation; existing execution and
protected-test gates remain responsible for enforcing that boundary.
"""
from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import sys
import traceback
from typing import Any
import unittest


class _EventWriter:
    def __init__(self, path: Path, run_id: str):
        self.path = path
        self.run_id = run_id
        self.secrets = tuple(sorted({value for key, value in os.environ.items()
                                    if len(value) >= 4 and any(word in key.upper() for word in
                                                              ("KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL", "AUTH"))}, key=len, reverse=True))

    def redact(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTED]")
            return value
        if isinstance(value, dict):
            return {self.redact(key): self.redact(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [self.redact(item) for item in value]
        return value

    def emit(self, kind: str, **fields: Any) -> None:
        descriptor = str(self.path)
        stream_target = (os.fdopen(os.dup(int(descriptor[3:])), "w", encoding="utf-8")
                         if descriptor.startswith("fd:") else self.path.open("a", encoding="utf-8"))
        with stream_target as stream:
            stream.write(json.dumps(self.redact({"schema": 1, "run_id": self.run_id, "kind": kind, **fields})) + "\n")
            stream.flush()
            if not descriptor.startswith("fd:"):
                os.fsync(stream.fileno())


def _ids(suite: Any) -> list[str]:
    if isinstance(suite, unittest.TestSuite):
        return [test_id for child in suite for test_id in _ids(child)]
    return [suite.id()]


def _test_source_paths(suite: Any) -> set[str]:
    if isinstance(suite, unittest.TestSuite):
        return {path for child in suite for path in _test_source_paths(child)}
    paths = set()
    try:
        for target in (type(suite), getattr(suite, getattr(suite, "_testMethodName", ""), None),
                       getattr(suite, "_testFunc", None)):
            if target is not None:
                source = inspect.getsourcefile(target)
                if source:
                    path = Path(source).resolve()
                    if path.is_relative_to(Path.cwd()):
                        paths.add(path.relative_to(Path.cwd()).as_posix())
    except (TypeError, OSError):
        pass
    return paths or {"<unbound-test-source>"}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3 or args[2] != "--":
        raise ValueError("Expected EVENTS_PATH RUN_ID -- unittest arguments")
    writer = _EventWriter(Path(args[0]), args[1])
    # Script execution otherwise puts the kernel directory before the task root.
    sys.path.insert(0, str(Path.cwd()))
    writer.emit("started")

    class Result(unittest.TextTestResult):
        def __init__(self, *a: Any, **kw: Any):
            super().__init__(*a, **kw)
            self.parent_status: dict[str, str] = {}

        def startTest(self, test: Any) -> None:
            super().startTest(test)
            writer.emit("test_started", test_id=test.id())

        def record(self, test: Any, status: str, detail: str = "", *, parent_id: str = "") -> None:
            writer.emit("outcome", test_id=test.id(), status=status, detail=detail, parent_id=parent_id)
            if not parent_id:
                self.parent_status[test.id()] = status

        def addSuccess(self, test: Any) -> None:
            super().addSuccess(test)
            self.record(test, "passed")

        def addFailure(self, test: Any, err: Any) -> None:
            super().addFailure(test, err)
            self.record(test, "failed", "".join(traceback.format_exception(*err)))

        def addError(self, test: Any, err: Any) -> None:
            super().addError(test, err)
            self.record(test, "error", "".join(traceback.format_exception(*err)))

        def addSkip(self, test: Any, reason: str) -> None:
            super().addSkip(test, reason)
            self.record(test, "skipped", reason)

        def addExpectedFailure(self, test: Any, err: Any) -> None:
            super().addExpectedFailure(test, err)
            self.record(test, "xfail", "".join(traceback.format_exception(*err)))

        def addUnexpectedSuccess(self, test: Any) -> None:
            super().addUnexpectedSuccess(test)
            self.record(test, "unexpected_success")

        def addSubTest(self, test: Any, subtest: Any, err: Any) -> None:
            super().addSubTest(test, subtest, err)
            status = "passed" if err is None else ("failed" if issubclass(err[0], test.failureException) else "error")
            self.record(subtest, status, "" if err is None else "".join(traceback.format_exception(*err)), parent_id=test.id())
            if err is not None:
                current = self.parent_status.get(test.id())
                self.parent_status[test.id()] = "error" if status == "error" or current == "error" else "failed"

        def stopTest(self, test: Any) -> None:
            # unittest reports subtest failures without an addFailure(parent).
            status = self.parent_status.get(test.id(), "unknown")
            writer.emit("outcome", test_id=test.id(), status=status, detail="", parent_id="")
            super().stopTest(test)

    class Program(unittest.TestProgram):
        def runTests(self) -> None:
            writer.emit("collection", collected_ids=_ids(getattr(self, "test")), collection_errors=list(getattr(self, "testLoader").errors), test_source_paths=sorted(_test_source_paths(getattr(self, "test"))))
            super().runTests()

    class Runner(unittest.TextTestRunner):
        resultclass = Result

    try:
        program = Program(module=None, argv=["unittest", *args[3:]], exit=False,
                          testRunner=Runner)
        result = program.result
        code = 0 if result.wasSuccessful() else 1
        writer.emit("completed", returncode=code, tests_run=result.testsRun)
        return code
    except BaseException as exc:
        writer.emit("runner_error", error=f"{type(exc).__name__}: {exc}")
        raise


if __name__ == "__main__":
    raise SystemExit(main())

"""Pure diagnostic projection of raw process streams.

Recognizing a machine record's emitted shape only separates presentation. It
does not authenticate a runner, validate a receipt, or grant verification. The
original observation remains the sole input to those independent checks.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Literal


_FAILURE_LINE_RE = re.compile(
    r"^\s*(?:FAIL:|ERROR:|FAILED\s|ERROR\s|E\s+|assert\s|[\w.]+(?:Error|Exception):|"
    r"Ran\s+\d+\s+tests?\b|FAILED\s*\(|=+.*(?:failed|error))"
)
_FRAME_RE = re.compile(r'^\s*File "(?P<path>.+)", line (?P<line>\d{1,18})(?:, in (?P<function>.+))?$')
_TRUNCATED = "[... output truncated ...]"


@dataclass(frozen=True)
class ProtocolRecord:
    """Location of a recognized wire shape, deliberately without trust fields."""
    kind: Literal["unittest_complete", "unittest_cases"]
    version: int
    raw_line_number: int
    raw_sha256: str


@dataclass(frozen=True)
class DiagnosticFrame:
    path: str
    line_number: int
    function: str | None
    text: str
    diagnostic_line_index: int


@dataclass(frozen=True)
class DiagnosticStream:
    raw_sha256: str
    text: str
    protocol_records: tuple[ProtocolRecord, ...]
    frames: tuple[DiagnosticFrame, ...]
    failure_line_indices: tuple[int, ...]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def _protocol_record(line: str, line_number: int) -> ProtocolRecord | None:
    prefix, separator, raw = line.partition("=")
    if not separator or prefix not in {"ONECODE_UNITTEST_COMPLETE", "ONECODE_UNITTEST_CASES"}:
        return None
    limit = 2048 if prefix == "ONECODE_UNITTEST_COMPLETE" else 32768
    if len(raw) > limit:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or json.dumps(data, sort_keys=True, separators=(",", ":")) != raw:
        return None
    version = data.get("version")
    if type(version) is not int:
        return None
    digests = {"collected_ids", "succeeded_ids"}
    kind: Literal["unittest_complete", "unittest_cases"]
    if prefix == "ONECODE_UNITTEST_COMPLETE":
        kind = "unittest_complete"
        if version not in {1, 2}:
            return None
        counts = {"bad", "collected", "nonpass", "ran", "started", "stopped", "succeeded"}
        booleans = {"completed", "integrity"}
        digests |= {"started_ids", "stopped_ids"}
        keys = counts | booleans | digests | {"version"}
        if version == 2:
            digests.add("expected_succeeded_ids")
            booleans.add("outcomes_accounted")
            keys |= {"outcomes", "outcomes_accounted", "expected_succeeded_ids"}
            outcomes = data.get("outcomes")
            if (not isinstance(outcomes, dict)
                    or set(outcomes) != {"failures", "errors", "skipped", "expected failures", "unexpected successes"}
                    or any(type(value) is not int or value < 0 for value in outcomes.values())):
                return None
        if (any(type(data.get(key)) is not int or data[key] < 0 for key in counts)
                or any(type(data.get(key)) is not bool for key in booleans)):
            return None
    else:
        kind = "unittest_cases"
        if version != 1:
            return None
        groups = {"collected", "succeeded", "failures", "errors", "skipped", "expected_failures", "unexpected_successes"}
        keys = groups | digests | {"version"}
        if any(not isinstance(data.get(key), list)
               or any(not isinstance(identity, str) or not identity for identity in data[key]) for key in groups):
            return None
    if set(data) != keys or not all(
        isinstance(data.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", data[key]) for key in digests
    ):
        return None
    return ProtocolRecord(kind, version, line_number, _digest(line))


def decode_diagnostic_stream(raw: str) -> DiagnosticStream:
    """Separate exact canonical internal records; preserve every other line."""
    records: list[ProtocolRecord] = []
    diagnostic_lines: list[str] = []
    # The emitter uses LF (possibly translated to CRLF). Unicode paragraph
    # separators and arbitrary control characters are payload, not delimiters.
    physical_lines = raw.split("\n")
    for line_number, fragment in enumerate(physical_lines, 1):
        has_newline = line_number < len(physical_lines)
        line = fragment + ("\n" if has_newline else "")
        candidate = fragment[:-1] if has_newline and fragment.endswith("\r") else fragment
        record = _protocol_record(candidate, line_number)
        if record is None:
            diagnostic_lines.append(line)
        else:
            records.append(record)
    text = "".join(diagnostic_lines).strip()
    frames: list[DiagnosticFrame] = []
    failures: list[int] = []
    for index, line in enumerate(text.splitlines()):
        if match := _FRAME_RE.fullmatch(line):
            frames.append(DiagnosticFrame(match["path"], int(match["line"]), match["function"], line, index))
        if _FAILURE_LINE_RE.match(line):
            failures.append(index)
    return DiagnosticStream(_digest(raw), text, tuple(records), tuple(frames), tuple(failures))


def summarize_diagnostic_stream(stream: DiagnosticStream, budget: int) -> str:
    """Bound display while preferring failure identities, summaries and frames."""
    text = stream.text
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    if budget <= len(_TRUNCATED):
        return _TRUNCATED[:budget]
    lines = text.splitlines()
    failures = stream.failure_line_indices
    frames = tuple(frame.diagnostic_line_index for frame in stream.frames)
    frame_indices = set(frames)
    # Keep the latest error/count summary and innermost frame ahead of a long
    # list of failure labels. Selections are rendered in original source order.
    room = budget - len(_TRUNCATED) - 2
    selected: dict[int, str] = {}
    used = 0
    for index in [*failures[-3:], *frames[-1:], *failures, *reversed(frames)]:
        if index in selected:
            continue
        line = lines[index]
        if len(line) > 300:
            line = (line[:100] + " [... path truncated ...] " + line[-170:] if index in frame_indices
                    else line[:275] + " [line truncated]")
        cost = len(line) + int(bool(selected))
        if used + cost <= room:
            selected[index] = line
            used += cost
    summary = "\n".join(selected[index] for index in sorted(selected))
    remaining = room - len(summary)
    tail = text[-remaining:] if remaining > 0 else ""
    return (summary + "\n" + _TRUNCATED + "\n" + tail)[:budget]

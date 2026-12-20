"""Writer-published source facts, independent from read actions and delivery.

Full byte buffers live only in an action-local capture. Persisted sources carry
final changed lines, never requested replacement text or intermediate hunks.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from difflib import SequenceMatcher
import hashlib
from pathlib import Path


@dataclass(frozen=True)
class CommittedWrite:
    path: str
    content_sha256: str
    raw_bytes: bytes


@dataclass(frozen=True)
class AppliedPatchSource:
    path: str
    before_sha256: str | None
    after_sha256: str
    total_lines: int
    rows: tuple[tuple[int, str], ...]
    origin: str = 'applied_patch'

    def to_dict(self) -> dict[str, object]:
        return {'path': self.path, 'before_sha256': self.before_sha256, 'after_sha256': self.after_sha256,
                'total_lines': self.total_lines, 'rows': [[number, text] for number, text in self.rows],
                'origin': self.origin}


_captures: ContextVar[tuple[tuple[str, dict[str, CommittedWrite]], ...]] = ContextVar('committed_write_captures', default=())


@contextmanager
def capture_committed_writes(workspace: Path) -> Iterator[dict[str, CommittedWrite]]:
    """Nested captures receive their own final writes and notify outer captures."""
    captured: dict[str, CommittedWrite] = {}
    token = _captures.set((*_captures.get(), (str(workspace.resolve()), captured)))
    try:
        yield captured
    finally:
        _captures.reset(token)


def record_committed_write(workspace: Path, path: str, raw_bytes: bytes, content_sha256: str) -> None:
    """Called only after PathGuard publishes its staged bytes; no I/O or evidence writes."""
    for root, captured in _captures.get():
        if root == str(workspace):
            captured[path] = CommittedWrite(path, content_sha256, raw_bytes)


def build_applied_sources(
    before_bytes: Mapping[str, bytes | None], writes: Mapping[str, CommittedWrite],
    changes: Mapping[str, Mapping[str, str | None]], *, succeeded: bool,
) -> tuple[AppliedPatchSource, ...]:
    """Require measured final identity and compute original-to-final complete rows."""
    if not succeeded:
        return ()
    sources: list[AppliedPatchSource] = []
    for path, change in sorted(changes.items()):
        written = writes.get(path)
        if written is None or path not in before_bytes or written.path != path:
            continue
        before = before_bytes[path]
        before_hash = hashlib.sha256(before).hexdigest() if before is not None else None
        after_hash = hashlib.sha256(written.raw_bytes).hexdigest()
        if (before_hash != change.get('before_sha256') or after_hash != change.get('after_sha256')
                or after_hash != written.content_sha256 or before_hash == after_hash):
            continue
        try:
            original = (before or b'').decode('utf-8').splitlines(keepends=True)
            final = written.raw_bytes.decode('utf-8').splitlines(keepends=True)
            final_lines = written.raw_bytes.decode('utf-8').splitlines()
        except UnicodeDecodeError:
            continue  # Never invent textual coverage for undecodable original bytes.
        changed: set[int] = set()
        for operation, _, _, start, end in SequenceMatcher(None, original, final, autojunk=False).get_opcodes():
            if operation in {'replace', 'insert'}:
                changed.update(range(start, end))
        rows = tuple((index + 1, final_lines[index]) for index in sorted(changed))
        sources.append(AppliedPatchSource(path, before_hash, after_hash, len(final_lines), rows))
    return tuple(sources)

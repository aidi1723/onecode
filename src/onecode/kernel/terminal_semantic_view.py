"""Capture optional syntax hints once; render them without reading live state.

These L3 hints carry no source-delivery authority. They include only definitions
whose complete original spans and containing declarations were confirmed read.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
import io
import os
import tokenize
from typing import Any

from onecode.kernel.semantic_summary import SignatureEntry, SourceSummary, format_summaries, summarize_source
from onecode.kernel.terminal_source_view import _sections


@dataclass(frozen=True)
class SemanticViewSnapshot:
    max_chars: int
    summaries: tuple[SourceSummary, ...] = ()


def capture_semantic_view(session: Any) -> SemanticViewSnapshot:
    """Read guarded source snapshots at the explicit turn-capture boundary only."""
    if os.environ.get('ONECODE_SEMANTIC_SUMMARY') != '1':
        return SemanticViewSnapshot(0)
    try:
        budget = max(0, min(3000, int(os.environ.get('ONECODE_SEMANTIC_SUMMARY_MAX_CHARS', '3000'))))
    except ValueError:
        budget = 3000
    if not budget or not getattr(session, 'workspace', None):
        return SemanticViewSnapshot(budget)
    summaries: list[SourceSummary] = []
    for path, entry in list(session.file_read_history.items())[-16:]:
        confirmed = frozenset(entry['lines'])
        if not entry['delivered'] or not confirmed:
            continue
        summary = summarize_source(session.workspace, path)
        if not summary.content_sha256 or summary.content_sha256 != entry['version']:
            continue
        if summary.status != 'ok':
            # Unknown parse coverage cannot reveal an unseen location. Preserve
            # the former fallback only for a completely confirmed source file.
            if summary.line_count is not None and all(line in confirmed for line in range(1, summary.line_count + 1)):
                summaries.append(summary)
            continue
        eligible: list[SignatureEntry] = []
        eligible_names: set[str] = set()
        for definition in summary.signatures:
            parent, _, _ = definition.qualified_name.rpartition('.')
            if parent and parent not in eligible_names:
                continue
            if all(line in confirmed for line in range(definition.start_line, definition.end_line + 1)):
                eligible_names.add(definition.qualified_name)
                eligible.append(definition)
        if eligible:
            summaries.append(replace(summary, signatures=tuple(eligible), coverage='read_definition_spans_only'))
    return SemanticViewSnapshot(budget, tuple(summaries))


def _signature_is_visible(lines: dict[int, str], definition: SignatureEntry) -> bool:
    snippet: list[str] = []
    for number in range(definition.start_line, definition.end_line + 1):
        if number not in lines:
            break
        snippet.append(lines[number])
    depth = 0
    try:
        for token in tokenize.generate_tokens(io.StringIO('\n'.join(snippet)).readline):
            if token.type != tokenize.OP:
                continue
            if token.string in {'(', '[', '{'}:
                depth += 1
            elif token.string in {')', ']', '}'}:
                depth -= 1
            elif token.string == ':' and depth == 0:
                return True
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return False


def render_semantic_view(snapshot: SemanticViewSnapshot, source_slots: Sequence[tuple[int, str]]) -> str:
    """Filter frozen declarations against canonical source rows; never infer facts."""
    if not snapshot.summaries or not snapshot.max_chars:
        return ''
    visible: dict[str, dict[int, str]] = {}
    for _, text in source_slots:
        for path, _, rows in _sections(text):
            visible.setdefault(path, {}).update(
                (number, line.partition('|')[2].removeprefix(' ')) for number, line in rows)
    summaries: list[SourceSummary] = []
    for summary in snapshot.summaries:
        if summary.status != 'ok':
            summaries.append(summary)
            continue
        omitted = tuple(definition for definition in summary.signatures
                        if not _signature_is_visible(visible.get(summary.path, {}), definition))
        if omitted:
            summaries.append(replace(summary, signatures=omitted))
    return format_summaries(summaries, max_chars=snapshot.max_chars)

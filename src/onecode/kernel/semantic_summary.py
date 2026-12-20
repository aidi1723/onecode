"""Version-bound syntax summaries for prompt projection, never execution evidence.

Only Python declarations are currently covered. The summary does not reproduce
function bodies, prove behavioral contracts, or authorize a read/patch. Consumers
must keep the normal read and permission gates when retrieving original text.
"""
from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys

from onecode.kernel.path_guard import PathGuard, PathGuardError

SUMMARY_VERSION = 1
PARSER_VERSION = f"python-ast/{sys.version_info.major}.{sys.version_info.minor};summary/{SUMMARY_VERSION}"
DEFAULT_MAX_SOURCE_BYTES = 1_048_576


@dataclass(frozen=True)
class SignatureEntry:
    qualified_name: str
    kind: str
    start_line: int
    end_line: int
    declaration_line: int
    signature: str
    decorators: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceSummary:
    path: str
    content_sha256: str | None
    language: str
    parser_version: str
    status: str
    coverage: str
    line_count: int | None
    signatures: tuple[SignatureEntry, ...] = ()
    diagnostic: str = ""

    @property
    def retrieval_hint(self) -> str:
        """A location hint, not permission to bypass an exhausted recovery quota."""
        end = self.line_count if self.line_count else 1
        return f"read_file path={json.dumps(self.path, ensure_ascii=False)} lines=1-{end}; normal read gates apply"


def _type_parameters(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    params = getattr(node, "type_params", ())
    return "[" + ", ".join(ast.unparse(param) for param in params) + "]" if params else ""


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    name = node.name + _type_parameters(node)
    if isinstance(node, ast.ClassDef):
        bases = [ast.unparse(base) for base in node.bases]
        bases.extend(ast.unparse(keyword) for keyword in node.keywords)
        return f"class {name}" + (f"({', '.join(bases)})" if bases else "") + ":"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    result = f"{prefix} {name}({ast.unparse(node.args)})"
    if node.returns is not None:
        result += " -> " + ast.unparse(node.returns)
    return result + ":"


class _Declarations(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list[str] = []
        self.entries: list[SignatureEntry] = []

    def _declaration(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        name = ".".join([*self.scope, node.name])
        start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
        self.entries.append(SignatureEntry(
            qualified_name=name,
            kind="class" if isinstance(node, ast.ClassDef) else "async_function"
            if isinstance(node, ast.AsyncFunctionDef) else "function",
            start_line=start,
            end_line=node.end_lineno or node.lineno,
            declaration_line=node.lineno,
            signature=_signature(node),
            decorators=tuple(ast.unparse(item) for item in node.decorator_list),
        ))
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._declaration(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._declaration(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._declaration(node)


def summarize_source(
    workspace: Path,
    relative_path: str,
    *,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
) -> SourceSummary:
    """Hash and parse one guarded byte snapshot, without executing any expression.

    The byte limit bounds input work. A too-large file has no claimed full-file
    hash or declarations. No mtime cache is used: equal mtimes do not imply equal
    source. Only ordinary in-workspace, non-sensitive files may be opened.
    """
    if max_source_bytes < 1:
        raise ValueError("max_source_bytes must be positive")
    suffix = Path(relative_path).suffix.lower()
    language = "python" if suffix in {".py", ".pyw", ".pyi"} else suffix.lstrip(".") or "unknown"
    path = relative_path
    try:
        # PathGuard's interactive leading-slash recovery is inappropriate for a
        # versioned evidence API: these paths must be explicitly relative.
        if Path(relative_path).is_absolute():
            raise PathGuardError("summary paths must be relative")
        root = workspace.resolve()
        target = PathGuard.resolve_read_target(root, relative_path)
        path = target.relative_to(root).as_posix()
        with PathGuard.open_contained(target, root) as handle:
            snapshot = handle.read(max_source_bytes + 1)
    except (OSError, ValueError, RuntimeError):
        return SourceSummary(path, None, language, PARSER_VERSION, "unreadable", "unknown", None,
                             diagnostic="Source unavailable or denied by the workspace read boundary.")
    if len(snapshot) > max_source_bytes:
        return SourceSummary(path, None, language, PARSER_VERSION, "too_large", "unknown", None,
                             diagnostic=f"Source exceeds {max_source_bytes} bytes; no partial-file hash is claimed.")
    digest = hashlib.sha256(snapshot).hexdigest()
    line_count = len(snapshot.splitlines())
    if language != "python":
        return SourceSummary(path, digest, language, PARSER_VERSION, "unsupported_language", "unknown", line_count,
                             diagnostic="No signature parser for this language; retrieve original text when permitted.")
    try:
        tree = ast.parse(snapshot, filename=path)
        visitor = _Declarations()
        visitor.visit(tree)
    except (SyntaxError, UnicodeError, ValueError, RecursionError) as exc:
        location = getattr(exc, "lineno", None)
        diagnostic = f"Python syntax could not be summarized ({type(exc).__name__}"
        diagnostic += f" at line {location})." if location else ")."
        return SourceSummary(path, digest, language, PARSER_VERSION, "syntax_error", "unknown", line_count,
                             diagnostic=diagnostic)
    return SourceSummary(path, digest, language, PARSER_VERSION, "ok", "python_syntax_signatures", line_count,
                         tuple(visitor.entries))


def _file_header(summary: SourceSummary) -> str:
    return (
        f"- {json.dumps(summary.path, ensure_ascii=False)} sha256={summary.content_sha256 or 'unknown'} "
        f"status={summary.status} coverage={summary.coverage} "
        f"parser={summary.parser_version}; {len(summary.signatures)} signatures\n"
        f"  Source: {summary.retrieval_hint}\n"
        + (f"  {summary.diagnostic}\n" if summary.diagnostic else "")
    )


def format_summaries(summaries: Sequence[SourceSummary], *, max_chars: int) -> str:
    """Render under one global character budget, dropping whole signature units.

    A truncation marker means the displayed coverage is incomplete. Full source
    ranges and hashes identify the original snapshot, not a promise the current
    file still has that version. Even a complete summary only covers declarations.
    """
    if max_chars < 0:
        raise ValueError("max_chars must not be negative")
    if not summaries or not max_chars:
        return ""
    header = "Versioned syntax summaries (not patch text or behavioral contracts).\n"
    marker = "[truncated: summary budget; retrieve exact source through normal read gates]\n"
    # Reserve the marker before emitting any file. Never clip a declaration into
    # a plausible but inaccurate interface when the remaining budget is small.
    if max_chars < len(header) + len(marker):
        return "[truncated]" if max_chars >= len("[truncated]") else ""
    chunks = [header]
    remaining = max_chars - len(header) - len(marker)
    truncated = False
    for summary in summaries:
        file_header = _file_header(summary)
        if len(file_header) > remaining:
            truncated = True
            break
        chunks.append(file_header)
        remaining -= len(file_header)
        for entry in summary.signatures:
            block = "".join(f"    @{decorator}\n" for decorator in entry.decorators)
            block += f"  L{entry.start_line}-{entry.end_line} {entry.qualified_name}: {entry.signature}\n"
            if len(block) > remaining:
                truncated = True
                break
            chunks.append(block)
            remaining -= len(block)
        if truncated:
            break
    if truncated:
        chunks.append(marker)
    return "".join(chunks)

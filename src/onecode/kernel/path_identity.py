"""Lexical file identities for evidence bookkeeping, never path authorization."""
from __future__ import annotations


def strip_relative_prefix(path: str) -> str:
    """Remove explicit leading ``./`` segments without erasing path evidence.

    Preserve hidden names, parent segments, absolute paths, interior segments,
    whitespace, and backslashes. Consumers supporting Windows separators must
    convert them explicitly. Repeated slashes remain untouched so removing a
    prefix cannot turn a relative path into an absolute one. PathGuard must still
    authorize filesystem access using the original requested path.
    """
    while path.startswith("./") and not path.startswith(".//"):
        path = path[2:]
        if not path:
            return "."
    return path

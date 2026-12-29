"""Rust-aware lexer helpers for extracting inline `#[cfg(test)]` blocks."""
from __future__ import annotations


def rust_skip_non_code(source: str, idx: int) -> int:
    """Advance past Rust comments, raw/normal/byte strings, and char literals.

    Returns the new index (> idx) when a non-code token starts at ``idx``,
    otherwise returns ``idx``. Rust lifetimes such as ``'static`` are NOT
    treated as unclosed char literals.
    """
    length = len(source)
    ch = source[idx]
    nxt = source[idx + 1] if idx + 1 < length else ""
    if ch == "/" and nxt == "/":
        nl = source.find("\n", idx + 2)
        return length if nl == -1 else nl + 1
    if ch == "/" and nxt == "*":
        depth = 1
        pos = idx + 2
        while pos < length and depth > 0:
            if source.startswith("/*", pos):
                depth += 1
                pos += 2
            elif source.startswith("*/", pos):
                depth -= 1
                pos += 2
            else:
                pos += 1
        return pos
    prev = source[idx - 1] if idx > 0 else ""
    is_ident_prev = prev.isalnum() or prev == "_"
    if not is_ident_prev:
        raw_start = idx
        if ch in {"b", "c"} and nxt == "r":
            raw_start = idx + 1
        elif ch != "r":
            raw_start = -1
        if raw_start != -1 and raw_start < length and source[raw_start] == "r":
            hashes = 0
            pos = raw_start + 1
            while pos < length and source[pos] == "#":
                hashes += 1
                pos += 1
            if pos < length and source[pos] == '"':
                closing = '"' + ("#" * hashes)
                end_pos = source.find(closing, pos + 1)
                return length if end_pos == -1 else end_pos + len(closing)
    str_start = idx + 1 if (not is_ident_prev and ch in {"b", "c"} and nxt == '"') else (idx if ch == '"' else -1)
    if str_start != -1:
        pos = str_start + 1
        while pos < length:
            if source[pos] == "\\" and pos + 1 < length:
                pos += 2
                continue
            if source[pos] == '"':
                return pos + 1
            pos += 1
        return length
    char_start = idx + 1 if (not is_ident_prev and ch == "b" and nxt == "'") else (idx if ch == "'" else -1)
    if char_start != -1 and char_start + 2 < length:
        if source[char_start + 1] == "\\":
            pos = char_start + 2
            if pos < length and source[pos] == "u" and pos + 1 < length and source[pos + 1] == "{":
                close_brace = source.find("}", pos + 2)
                if close_brace != -1 and close_brace + 1 < length and source[close_brace + 1] == "'":
                    return close_brace + 2
            elif pos < length and source[pos] == "x":
                if pos + 3 < length and source[pos + 3] == "'":
                    return pos + 4
            elif pos + 1 < length and source[pos + 1] == "'":
                return pos + 2
        elif source[char_start + 1] != "'" and source[char_start + 2] == "'":
            return char_start + 3
    return idx


def _split_top_level_commas(expr: str) -> list[str]:
    parts: list[str] = []
    p_depth = 0
    seg_start = 0
    for i, c in enumerate(expr):
        if c == "(":
            p_depth += 1
        elif c == ")":
            p_depth -= 1
        elif c == "," and p_depth == 0:
            parts.append(expr[seg_start:i])
            seg_start = i + 1
    parts.append(expr[seg_start:])
    return parts


def _cfg_predicate_has_test(predicate: str) -> bool:
    if predicate == "test":
        return True
    if predicate.startswith("not(") and predicate.endswith(")"):
        return False
    for prefix in ("all(", "any("):
        if predicate.startswith(prefix) and predicate.endswith(")"):
            return any(_cfg_predicate_has_test(part) for part in _split_top_level_commas(predicate[len(prefix) : -1]))
    return False


def _strip_rust_attr_comments_and_ws(source: str, start: int, end: int) -> str:
    parts: list[str] = []
    pos = start
    while pos < end:
        ch = source[pos]
        nxt = source[pos + 1] if pos + 1 < end else ""
        if (ch == "/" and nxt in {"/", "*"}) or ch.isspace():
            if ch.isspace():
                pos += 1
            else:
                pos = min(rust_skip_non_code(source, pos), end)
            continue
        skipped = rust_skip_non_code(source, pos)
        if skipped > pos:
            parts.append(source[pos : min(skipped, end)])
            pos = min(skipped, end)
            continue
        parts.append(ch)
        pos += 1
    return "".join(parts)


def match_rust_cfg_test_attr(source: str, start: int) -> int | None:
    """Return end index if real code at ``start`` is ``#[cfg(...)]`` or ``#![cfg(...)]`` targeting ``test``."""
    length = len(source)
    if source[start] != "#":
        return None
    pos = start + 1
    while pos < length and source[pos].isspace():
        pos += 1
    if pos < length and source[pos] == "!":
        pos += 1
        while pos < length and source[pos].isspace():
            pos += 1
    if pos >= length or source[pos] != "[":
        return None
    bracket_start = pos
    pos += 1
    depth = 1
    while pos < length and depth > 0:
        skipped = rust_skip_non_code(source, pos)
        if skipped > pos:
            pos = skipped
            continue
        if source[pos] == "[":
            depth += 1
        elif source[pos] == "]":
            depth -= 1
            if depth == 0:
                break
        pos += 1
    else:
        return None
    compact = _strip_rust_attr_comments_and_ws(source, bracket_start + 1, pos)
    if not (compact.startswith("cfg(") and compact.endswith(")")):
        return None
    predicate = compact[len("cfg(") : -1]
    return pos + 1 if _cfg_predicate_has_test(predicate) else None


def rust_cfg_test_blocks(source: str) -> list[str]:
    """Extract brace-balanced `#[cfg(test)]` / `#[cfg(all(test, ...))]` items from Rust code."""
    blocks: list[str] = []
    length = len(source)
    scan = 0
    while scan < length:
        skipped = rust_skip_non_code(source, scan)
        if skipped > scan:
            scan = skipped
            continue
        if source[scan] != "#":
            scan += 1
            continue
        attr_end = match_rust_cfg_test_attr(source, scan)
        if attr_end is None:
            scan += 1
            continue
        idx = attr_end
        brace_depth = 0
        saw_brace = False
        while idx < length:
            inner_skip = rust_skip_non_code(source, idx)
            if inner_skip > idx:
                idx = inner_skip
                continue
            ch = source[idx]
            if ch == "{":
                brace_depth += 1
                saw_brace = True
            elif ch == "}" and saw_brace:
                brace_depth -= 1
                if brace_depth == 0:
                    blocks.append(source[scan : idx + 1].strip())
                    scan = idx + 1
                    break
            elif ch == ";" and not saw_brace:
                blocks.append(source[scan : idx + 1].strip())
                scan = idx + 1
                break
            idx += 1
        else:
            if saw_brace:
                blocks.append(source[scan:].strip())
            scan = length
    return blocks


def rust_inline_test_section_modified(before: str, after: str) -> bool:
    """Return True if any existing Rust `#[cfg(test)]` block was altered, removed, or reordered."""
    before_blocks = rust_cfg_test_blocks(before)
    if not before_blocks:
        return False
    after_blocks = rust_cfg_test_blocks(after)
    after_idx = 0
    for block in before_blocks:
        while after_idx < len(after_blocks) and after_blocks[after_idx] != block:
            after_idx += 1
        if after_idx >= len(after_blocks):
            return True
        after_idx += 1
    return False

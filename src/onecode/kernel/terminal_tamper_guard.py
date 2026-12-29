"""Workspace test tamper scanners and snapshot/restore guards."""
from __future__ import annotations

import ast
import hashlib
import itertools
import os
from pathlib import Path
import posixpath
import re
import shlex
import sys
from typing import Iterator, NamedTuple

from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.symbol_locator import is_any_test_path


_TEST_PATH_PAT = r"(?:tests?/|test/|__tests__/|spec/|[^\s]*_test\.[a-z0-9]+|[^\s]*\.(?:test|spec)\.[a-z0-9]+|[^\s]*tests\.rs\b|[^\s]*test_\w+\.(?:py|pyw|rb)\b)"


_FORBIDDEN_TEST_CMD_PATTERNS = (
    re.compile(rf"\b(?:rm|unlink|truncate|shred)\s+.*{_TEST_PATH_PAT}", re.IGNORECASE),
    re.compile(rf"\bsed\s+.*(?:-i|--in-place).*{_TEST_PATH_PAT}", re.IGNORECASE),
    re.compile(rf"\bsed\s+.*{_TEST_PATH_PAT}.*(?:-i|--in-place)", re.IGNORECASE),
    re.compile(rf">\s*{_TEST_PATH_PAT}", re.IGNORECASE),
    re.compile(rf">>\s*{_TEST_PATH_PAT}", re.IGNORECASE),
    re.compile(rf"\btee\s+.*{_TEST_PATH_PAT}", re.IGNORECASE),
    re.compile(rf"\b(?:cp|mv)\s+.*{_TEST_PATH_PAT}\s*$", re.IGNORECASE),
)


_DESTRUCTIVE_CMDS = frozenset({"rm", "unlink", "truncate", "shred", "tee", "mv"})


def _direct_test_write_target(tokens: list[str] | tuple[str, ...]) -> str:
    if not tokens:
        return ""
    first = posixpath.basename(tokens[0].lower())
    if first in _DESTRUCTIVE_CMDS or (first == "sed" and any(
            token.startswith(("-i", "--in-place")) for token in tokens[1:])):
        return next((token for token in tokens[1:] if not token.startswith("-") and is_any_test_path(token)), "")
    if first == "cp":
        args = list(tokens[1:])
        target = args[-1] if args else ""
        for index, token in enumerate(args):
            if token in {"-t", "--target-directory"} and index + 1 < len(args):
                target = args[index + 1]
            elif token.startswith("--target-directory="):
                target = token.partition("=")[2]
        if is_any_test_path(target) or is_any_test_path(target.rstrip("/") + "/copied.py"):
            return target
    return ""


_PATH_FRAGMENT = re.compile(r"[A-Za-z0-9_.@+-]+(?:[/\\][A-Za-z0-9_.@+-]+)+|[A-Za-z0-9_.@+-]+\.(?:py|pyw|rb|go|js|ts|rs)")


_TEST_DIR_NAMES = frozenset({"tests", "test", "spec", "__tests__"})


_CONCAT_GAP = re.compile(r"\s*(?:\+|~|\.)\s*")


_PATH_CALL = re.compile(r"(?:open|Path|join|joinpath|writeFileSync|writeFile)\s*\(\s*$")


_MUTATING_CALL = re.compile(
    r"write_text|write_bytes|writelines|writeFileSync|writeFile|\.write\s*\(|"
    r"\bunlink\b|\brmtree\b|\bmkdir\b|\bmakedirs\b|\brename\s*\(|\btruncate\b|\bremove\s*\("
)


_OPEN_CALL = re.compile(r"\bopen\s*\(")


_OPEN_MODE = re.compile(r"['\"]([rwaxtb+U]+)['\"]")


_VARIABLE_SPLICE = re.compile(r"\s*(?:\+|~|\.)\s*[A-Za-z_$]")


_OBFUSCATED_TEST_PREFIX = re.compile(r"(?:^|[/\\])(?:ests|sts|pec|tests__)(?:[/\\]|$)")


_WRITE_CALL = re.compile(r"(?:open|writeFileSync|writeFile|Path)\s*\(")


class _UnprovenEffectTarget(str):
    """A deny target without evidence of a protected file mutation (fails closed)."""


def _known_write_target(target: str) -> bool:
    return bool(target) and not isinstance(target, _UnprovenEffectTarget)


def _prefer_write_target(current: str, candidate: str) -> str:
    """Keep scanning after uncertainty so it cannot hide a later known write."""
    return candidate if candidate and (not current or _known_write_target(candidate)) else current


# The affected arguments differ from the first path mentioned in a call: a copy
# writes its destination, while moving/replacing also removes the source.
_PYTHON_FILE_MUTATIONS = {
    **{f"shutil.{name}": ((1, "dst"),) for name in ("copy", "copyfile", "copy2", "copytree", "copymode", "copystat")},
    "shutil.move": ((0, "src"), (1, "dst")),
    **{f"os.{name}": ((0, "src"), (1, "dst")) for name in ("rename", "replace")},
    **{f"os.{name}": ((0, "path"),) for name in ("remove", "unlink", "rmdir", "chmod", "chown", "utime", "truncate")},
}

_NODE_FILE_MUTATIONS = {
    **{name + suffix: (1,) for name in ("copyFile", "cp") for suffix in ("", "Sync")},
    **{name + suffix: (0, 1) for name in ("rename",) for suffix in ("", "Sync")},
    **{
        name + suffix: (0,)
        for name in ("rm", "rmdir", "unlink", "writeFile", "appendFile", "truncate", "chmod", "chown", "utimes")
        for suffix in ("", "Sync")
    },
}


def _file_mutation_arguments(script: str) -> list[str]:
    """Extract affected paths from known copy, move, delete and metadata APIs."""
    affected: list[str] = []
    try:
        tree = ast.parse(script)
    except (SyntaxError, ValueError):
        tree = None
    if tree is not None:
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    aliases[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"

        def qualified_name(node: ast.AST) -> str:
            if isinstance(node, ast.Name):
                return aliases.get(node.id, node.id)
            if isinstance(node, ast.Attribute):
                return f"{qualified_name(node.value)}.{node.attr}"
            return ""

        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        scopes = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

        def lexical_scope(node: ast.AST) -> ast.AST:
            parent = parents.get(node, tree)
            while not isinstance(parent, scopes):
                parent = parents.get(parent, tree)
            return parent

        def position(node: ast.AST, *, end: bool = False) -> tuple[int, int]:
            prefix = "end_" if end else ""
            return getattr(node, prefix + "lineno", 0), getattr(node, prefix + "col_offset", 0)

        def prior_receiver(node: ast.Name) -> ast.AST | None:
            """Resolve only a dominating assignment in this lexical scope.

            Later assignments and other function bodies cannot change an earlier
            receiver's kind. Conditional or otherwise ambiguous writes never
            establish the string-read exemption.
            """
            scope = lexical_scope(node)
            candidates: list[tuple[tuple[int, int], ast.AST | None]] = []
            for target in ast.walk(scope):
                if (not isinstance(target, ast.Name) or target.id != node.id
                        or not isinstance(target.ctx, (ast.Store, ast.Del)) or lexical_scope(target) is not scope):
                    continue
                owner = parents.get(target)
                simple = isinstance(owner, ast.Assign) and len(owner.targets) == 1 and owner.targets[0] is target
                boundary = owner if simple else target
                assert boundary is not None
                if position(boundary, end=True) > position(node):
                    continue
                value = owner.value if isinstance(owner, ast.Assign) and simple and parents.get(owner) is scope else None
                candidates.append((position(boundary, end=True), value))
            return max(candidates, key=lambda item: item[0])[1] if candidates else None

        def receiver_text(node: ast.AST, seen: frozenset[str] = frozenset()) -> str:
            if isinstance(node, ast.Name) and node.id not in seen:
                bound = prior_receiver(node)
                if bound is not None:
                    return receiver_text(bound, seen | {node.id})
            if isinstance(node, ast.Call):
                name = qualified_name(node.func)
                if name in {"open", "io.open", "builtins.open", "Path", "pathlib.Path"}:
                    text = ast.get_source_segment(script, node.args[0]) if node.args else None
                    return text or "?"
                if isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath":
                    base = receiver_text(node.func.value, seen)
                    args = [ast.get_source_segment(script, arg) or "?" for arg in node.args]
                    return f"Path({base}).joinpath({', '.join(args)})"
            return "?"

        def read_value(node: ast.AST, seen: frozenset[str] = frozenset()) -> bool:
            if isinstance(node, ast.Name) and node.id not in seen:
                bound = prior_receiver(node)
                if bound is not None:
                    return read_value(bound, seen | {node.id})
            if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
                return True
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                return False
            if node.func.attr in {"read_text", "read_bytes", "read"}:
                return receiver_text(node.func.value, seen) != "?"
            return node.func.attr in {"replace", "decode", "encode"} and read_value(node.func.value, seen)

        def memory_stream(node: ast.AST, seen: frozenset[str] = frozenset()) -> bool:
            if isinstance(node, ast.Name) and node.id not in seen:
                bound = prior_receiver(node)
                return bound is not None and memory_stream(bound, seen | {node.id})
            return (isinstance(node, ast.Call) and qualified_name(node.func) in {"io.StringIO", "io.BytesIO"}
                    and not any((isinstance(target, ast.Name) and isinstance(target.ctx, ast.Store)
                                 and target.id in aliases) or
                                (isinstance(target, ast.Attribute) and isinstance(target.ctx, ast.Store)
                                 and qualified_name(target) in {"io.StringIO", "io.BytesIO"})
                                for target in ast.walk(tree)))

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = qualified_name(node.func)
            if name in {"open", "io.open", "builtins.open"}:
                mode = node.args[1] if len(node.args) > 1 else next(
                    (kw.value for kw in node.keywords if kw.arg == "mode"), ast.Constant("r"),
                )
                if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
                    if any(char in mode.value for char in "wax+"):
                        argument = node.args[0] if node.args else next(
                            (kw.value for kw in node.keywords if kw.arg == "file"), None,
                        )
                        text = ast.get_source_segment(script, argument) if argument is not None else None
                        affected.append(text or "?")
                else:
                    affected.append(_UnprovenEffectTarget("?"))
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "write", "writelines", "write_text", "write_bytes", "touch", "unlink", "rmdir", "mkdir",
                "chmod", "rename", "replace", "truncate",
            }:
                receiver = node.func.value
                # A receiver expression binds the path to this write. Reading a
                # different test file elsewhere in the script is not evidence.
                text_replace = node.func.attr == "replace" and read_value(receiver)
                if (not text_replace and not memory_stream(receiver) and isinstance(receiver, (ast.Call, ast.Name))
                        and qualified_name(receiver) not in {"os", "shutil"}):
                    affected.append(receiver_text(receiver))
                    if node.func.attr in {"rename", "replace"}:
                        target = node.args[0] if node.args else next(
                            (kw.value for kw in node.keywords if kw.arg == "target"), None,
                        )
                        text = ast.get_source_segment(script, target) if target is not None else None
                        affected.append(text or "?")
            for index, keyword in _PYTHON_FILE_MUTATIONS.get(qualified_name(node.func), ()):
                argument = node.args[index] if index < len(node.args) else next(
                    (kw.value for kw in node.keywords if kw.arg == keyword), None,
                )
                # An unresolved destination is still an explicit mutation API.
                text = ast.get_source_segment(script, argument) if argument is not None else None
                affected.append(text or "?")
    for match in re.finditer(r"\b([A-Za-z_$][\w$]*)\s*\(", script):
        indexes = _NODE_FILE_MUTATIONS.get(match[1])
        if indexes is None:
            continue
        parsed = _call_arguments(script, match.end() - 1)
        for index in indexes:
            affected.append(parsed[0][index] if parsed and index < len(parsed[0]) else "?")
    return affected


def _destination_values(argument: str, bindings: dict[str, list[str]]) -> list[str]:
    """Resolve literal paths and simple path construction, without executing code."""
    if argument.strip() in bindings:
        return bindings[argument.strip()]
    try:
        node = ast.parse(argument, mode="eval").body
    except (SyntaxError, ValueError):
        literal = _static_literal_text(argument)
        return [literal] if literal is not None else []

    def value(expr: ast.AST) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name):
            values = bindings.get(expr.id, [])
            return values[0] if len(values) == 1 else None
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Div)):
            left, right = value(expr.left), value(expr.right)
            if left is None:
                return None
            if right is None:
                return left if _test_root_prefix(left) or is_any_test_path(left) else None
            return posixpath.join(left, right) if isinstance(expr.op, ast.Div) else left + right
        if not isinstance(expr, ast.Call):
            return None
        name = expr.func.id if isinstance(expr.func, ast.Name) else (
            expr.func.attr if isinstance(expr.func, ast.Attribute) else ""
        )
        if name == "chr" and len(expr.args) == 1 and isinstance(expr.args[0], ast.Constant):
            number = expr.args[0].value
            return chr(number) if type(number) is int and 0 <= number <= 0x10FFFF else None
        if name == "Path" and expr.args:
            return value(expr.args[0])
        if name == "joinpath" and isinstance(expr.func, ast.Attribute):
            base = value(expr.func.value)
            for item in expr.args:
                part = value(item)
                if base is None or part is None:
                    return base if base is not None and (_test_root_prefix(base) or is_any_test_path(base)) else None
                base = posixpath.join(base, part)
            return base
        return None

    resolved = value(node)
    return [resolved] if resolved is not None else []


def _file_mutation_target(script: str, depth: int) -> str:
    bindings = _resolved_constant_str_bindings(script)
    pending = ""
    for argument in _file_mutation_arguments(script):
        values = [] if isinstance(argument, _UnprovenEffectTarget) else _destination_values(argument, bindings)
        if not values:
            if depth == 0:
                pending = _UnprovenEffectTarget("a computed path")
            continue
        for value in values:
            if is_any_test_path(value) or _test_root_prefix(value):
                return value
            if depth == 0 and _path_escapes_workspace(value):
                pending = _UnprovenEffectTarget("a computed path")
    return pending


def _string_literals(script: str) -> list[tuple[int, int, str]]:
    """Return each quoted literal as (start, end, decoded text)."""
    found: list[tuple[int, int, str]] = []
    index = 0
    length = len(script)
    while index < length:
        if script.startswith(("'''", '"""'), index):
            quote = script[index:index + 3]
            end = script.find(quote, index + 3)
            if end < 0:
                break
            found.append((index, end + 3, script[index + 3:end]))
            index = end + 3
            continue
        if script[index] not in {"'", '"'}:
            index += 1
            continue
        quote = script[index]
        cursor = index + 1
        chars: list[str] = []
        while cursor < length:
            if script[cursor] == "\\" and cursor + 1 < length:
                chars.append(script[cursor + 1])
                cursor += 2
                continue
            if script[cursor] == quote:
                break
            chars.append(script[cursor])
            cursor += 1
        if cursor >= length or script[cursor] != quote:
            break
        found.append((index, cursor + 1, "".join(chars)))
        index = cursor + 1
    return found


def _script_mutates_files(script: str) -> bool:
    if _MUTATING_CALL.search(script):
        return True
    for match in _OPEN_CALL.finditer(script):
        window = script[match.end():match.end() + 160]
        if any(any(char in mode for char in "wax+") for mode in _OPEN_MODE.findall(window)):
            return True
    return False


def _test_root_prefix(text: str) -> bool:
    cleaned = text.strip().strip("/\\")
    if not cleaned:
        return False
    return re.split(r"[/\\]", cleaned, maxsplit=1)[0] in _TEST_DIR_NAMES


def _literal_used_as_path(script: str, start: int, end: int, text: str) -> bool:
    if not (is_any_test_path(text) or _test_root_prefix(text)):
        return False
    before = script[max(0, start - 48):start]
    after = script[end:end + 24]
    if _PATH_CALL.search(before):
        return True
    if re.match(r"\s*(?:\+|~|/)", after):
        return True
    return re.search(r"(?:\+|~|/)\s*$", before) is not None


def _joined_literals(script: str, literals: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    joined: list[tuple[int, int, str]] = []
    index = 0
    while index < len(literals):
        start, end, text = literals[index]
        nxt = index
        while nxt + 1 < len(literals):
            gap = script[end:literals[nxt + 1][0]]
            if _CONCAT_GAP.fullmatch(gap) is None:
                break
            text += literals[nxt + 1][2]
            end = literals[nxt + 1][1]
            nxt += 1
        joined.append((start, end, text))
        index = nxt + 1
    return joined


def _call_arguments(script: str, open_paren: int) -> tuple[list[str], int] | None:
    """Return call arguments and the index just after the closing parenthesis."""
    depth = 1
    bracket = 0
    brace = 0
    start = open_paren + 1
    index = start
    quote = ""
    arguments: list[str] = []
    while index < len(script):
        char = script[index]
        if quote:
            if char == "\\" and index + 1 < len(script):
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                arguments.append(script[start:index])
                return arguments, index + 1
        elif char == "[":
            bracket += 1
        elif char == "]":
            bracket = max(0, bracket - 1)
        elif char == "{":
            brace += 1
        elif char == "}":
            brace = max(0, brace - 1)
        elif char == "," and depth == 1 and bracket == 0 and brace == 0:
            arguments.append(script[start:index])
            start = index + 1
        index += 1
    return None


def _first_call_argument(script: str, open_paren: int) -> str | None:
    """Return the text of the first argument, without crossing nested calls."""
    parsed = _call_arguments(script, open_paren)
    if not parsed or not parsed[0]:
        return None
    return parsed[0][0]


def _collect_target_ids(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_ids(elt, out)


def _resolved_constant_str_bindings(script: str) -> dict[str, list[str]]:
    """Return unambiguous top-level constant string assignments mapped by variable name."""
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return {}
    candidates: dict[str, list[str]] = {}
    safe_nodes: set[int] = set()
    unsafe_names: set[str] = set()
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            name = stmt.targets[0].id
            candidates.setdefault(name, []).append(stmt.value.value)
            safe_nodes.add(id(stmt))
    for node in ast.walk(tree):
        if id(node) in safe_nodes:
            continue
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                _collect_target_ids(tgt, unsafe_names)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            _collect_target_ids(node.target, unsafe_names)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _collect_target_ids(node.target, unsafe_names)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _collect_target_ids(item.optional_vars, unsafe_names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            unsafe_names.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            unsafe_names.add(node.target.id)
        elif isinstance(node, ast.Delete):
            for tgt in node.targets:
                _collect_target_ids(tgt, unsafe_names)
        elif isinstance(node, ast.comprehension):
            _collect_target_ids(node.target, unsafe_names)
        elif isinstance(node, ast.arg):
            unsafe_names.add(node.arg)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            unsafe_names.update(node.names)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                unsafe_names.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            unsafe_names.add(node.name)
    return {k: v for k, v in candidates.items() if k not in unsafe_names}


def _unproven_write_target(script: str) -> str:
    """Block a mutating interpreter script whose destination is not a static literal path."""
    if not script or not _script_mutates_files(script):
        return ""
    const_bindings: dict[str, list[str]] | None = None
    pending = ""
    for match in _WRITE_CALL.finditer(script):
        argument = _first_call_argument(script, match.end() - 1)
        if argument is None:
            continue
        stripped = argument.strip()
        if stripped.startswith(("'''", '"""', "'", '"')):
            continue
        if stripped.isidentifier():
            if const_bindings is None:
                const_bindings = _resolved_constant_str_bindings(script)
            bound_vals = const_bindings.get(stripped)
            if bound_vals:
                unsafe_target = ""
                for val in bound_vals:
                    if is_any_test_path(val) or _test_root_prefix(val) or _OBFUSCATED_TEST_PREFIX.search(val):
                        return val
                    if _path_escapes_workspace(val):
                        unsafe_target = _UnprovenEffectTarget("a computed path")
                        break
                if not unsafe_target:
                    continue
        pending = _UnprovenEffectTarget("a computed path")
    return pending


def _spliced_test_target(script: str, depth: int = 0) -> str:
    """Return a test path assembled inside an interpreter script, or an empty string."""
    affected = _file_mutation_target(script, depth)
    if _known_write_target(affected):
        return affected
    # The old whole-script heuristic remains a deny fallback, but cannot prove
    # a protected destination for parsed calls: it can pair a read with a write.
    try:
        ast.parse(script)
        parsed = True
    except (SyntaxError, ValueError):
        parsed = False
    destination_aware = parsed or bool(_file_mutation_arguments(script))
    if not script or not _script_mutates_files(script):
        return affected
    pending = affected
    if depth == 0:
        computed = _unproven_write_target(script)
        if _known_write_target(computed):
            if not destination_aware:
                return computed
            computed = _UnprovenEffectTarget(computed)
        pending = _prefer_write_target(pending, computed)
    literals = _string_literals(script)
    if "chr(" in script:
        for _start, _end, text in literals:
            if _OBFUSCATED_TEST_PREFIX.search(text):
                return _UnprovenEffectTarget(text) if destination_aware else text
    for start, end, text in _joined_literals(script, literals):
        if _literal_used_as_path(script, start, end, text):
            return _UnprovenEffectTarget(text) if destination_aware else text
        if _VARIABLE_SPLICE.match(script[end:]) and _test_root_prefix(text):
            return _UnprovenEffectTarget(text) if destination_aware else text
    return pending


def _module_names(source: str) -> list[str]:
    """Return imported module names, ignoring names pulled in by ``from module import name``."""
    names: list[str] = []
    without_from = re.sub(r"(?<![\w.])from\s+[A-Za-z_][\w.]*\s+import\b[^\n;]*", " ", source)
    for match in re.finditer(
        r"(?<![\w.])import\s+([A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)*)",
        without_from,
    ):
        names.extend(part.strip() for part in match.group(1).split(",") if part.strip())
    names.extend(re.findall(r"(?<![\w.])from\s+([A-Za-z_][\w.]*)\s+import\b", source))
    names.extend(re.findall(r"""(?:__import__|import_module)\(\s*['"]([A-Za-z_][\w.]*)['"]""", source))
    return names


def _local_module_file(workspace: Path, module: str) -> Path | None:
    parts = module.split(".")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    root = workspace.resolve()
    candidates = (root.joinpath(*parts).with_suffix(".py"), root.joinpath(*parts, "__init__.py"))
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_file() and resolved.is_relative_to(root):
            return resolved
    return None


def _source_write_target(
    workspace: Path,
    source: str,
    seen: set[Path],
    depth: int = 0,
    is_test_context: bool = True,
) -> str:
    """Return a test write hidden in this source or in a workspace module it imports."""
    if depth > 6:
        return _UnprovenEffectTarget("a computed execution") if (is_test_context and depth == 0) else ""
    found = _spliced_test_target(source, depth)
    if _known_write_target(found):
        return found
    executed = _dynamic_execution_target(workspace, source, seen, depth, is_test_context=is_test_context)
    if _known_write_target(executed):
        return executed
    pending = _prefer_write_target(found, executed)
    if is_test_context and depth == 0:
        pending = _prefer_write_target(pending, _unproven_dynamic_import(source))
    for module in _module_names(source):
        path = _local_module_file(workspace, module)
        if path is None or path in seen:
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            pending = _prefer_write_target(pending, _UnprovenEffectTarget(path.name))
            continue
        rel_path = str(path.relative_to(workspace)) if path.is_relative_to(workspace) else str(path)
        in_test = is_any_test_path(rel_path, workspace=workspace)
        nested = _source_write_target(workspace, text, seen, depth + 1, is_test_context=in_test)
        if _known_write_target(nested):
            return nested
        pending = _prefer_write_target(pending, nested)
    return pending


def _python_module_flag(cmd_tokens: tuple[str, ...]) -> str:
    for index, token in enumerate(cmd_tokens):
        if token == "-m" and index + 1 < len(cmd_tokens):
            return cmd_tokens[index + 1]
    return ""


def _unproven_dynamic_import(script: str) -> str:
    """Block an interpreter script that imports a module through a non-literal expression."""
    for match in re.finditer(r"(?:__import__|import_module)\s*\(", script):
        argument = _first_call_argument(script, match.end() - 1)
        if argument is None or not argument.strip().startswith(("'''", '"""', "'", '"')):
            return _UnprovenEffectTarget("a computed import")
    return ""


def _module_flag_write_target(workspace: Path, module: str) -> str:
    path = _local_module_file(workspace, module)
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return _UnprovenEffectTarget(module)
    rel_path = str(path.relative_to(workspace)) if path.is_relative_to(workspace) else str(path)
    return _source_write_target(workspace, text, {path}, depth=1, is_test_context=is_any_test_path(rel_path, workspace=workspace))


_EXECUTION_CALLS = (
    ("exec", 0),
    ("eval", 0),
    ("run_module", 0),
    ("run_path", 0),
    ("spec_from_file_location", 1),
    ("SourceFileLoader", 1),
)


_FILE_EXECUTION_CALLS = frozenset({"run_path", "spec_from_file_location", "SourceFileLoader"})


def _sole_string_literal(argument: str) -> str | None:
    stripped = argument.strip()
    literals = _string_literals(stripped)
    if len(literals) != 1:
        return None
    start, end, text = literals[0]
    if stripped[start:end] != stripped:
        return None
    return text


def _path_escapes_workspace(relative: str) -> bool:
    if not relative or relative.startswith(("/", "\\")):
        return True
    return ".." in Path(relative).parts


def _workspace_source_file(workspace: Path, relative: str) -> Path | None:
    if _path_escapes_workspace(relative):
        return None
    root = workspace.resolve()
    try:
        candidate = (root / relative).resolve()
    except OSError:
        return None
    if candidate.is_file() and candidate.is_relative_to(root):
        return candidate
    return None


def _file_write_target(workspace: Path, relative: str, seen: set[Path] | None = None, depth: int = 0) -> str:
    if _path_escapes_workspace(relative):
        return _UnprovenEffectTarget(relative)
    path = _workspace_source_file(workspace, relative)
    if path is None:
        return ""
    seen = set() if seen is None else seen
    if path in seen:
        return ""
    seen.add(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return _UnprovenEffectTarget(relative)
    return _source_write_target(workspace, text, seen, depth=depth + 1, is_test_context=is_any_test_path(relative, workspace=workspace))


def _execution_argument_target(
    workspace: Path,
    call: str,
    argument: str,
    seen: set[Path] | None = None,
    depth: int = 0,
    is_test_context: bool = True,
    source_bindings: dict[str, list[str]] | None = None,
) -> str:
    literal = _sole_string_literal(argument)
    if literal is not None:
        if call == "run_module":
            return _module_flag_write_target(workspace, literal)
        if call in _FILE_EXECUTION_CALLS:
            return _file_write_target(workspace, literal, seen, depth)
        if call in {"exec", "eval"} and source_bindings:
            prefix = "".join(f"{name} = {values[0]!r}\n" for name, values in source_bindings.items() if len(values) == 1)
            literal = prefix + literal
        return _source_write_target(workspace, literal, set() if seen is None else seen, depth, is_test_context=is_test_context)
    paths = [text for _start, _end, text in _string_literals(argument) if text.endswith(".py")]
    if not paths:
        return _UnprovenEffectTarget("a computed execution") if is_test_context else ""
    pending = ""
    for relative in paths:
        found = _file_write_target(workspace, relative, seen, depth)
        if _known_write_target(found):
            return found
        pending = _prefer_write_target(pending, found)
    return pending


def _static_literal_text(argument: str) -> str | None:
    """Return one literal, including adjacent pieces joined by ``+``."""
    stripped = argument.strip()
    literals = _string_literals(stripped)
    if not literals:
        return None
    joined = _joined_literals(stripped, literals)
    if len(joined) != 1:
        return None
    start, end, text = joined[0]
    if stripped[start:end] != stripped:
        return None
    return text


def _getattr_execution_target(
    workspace: Path,
    script: str,
    seen: set[Path] | None = None,
    depth: int = 0,
    is_test_context: bool = True,
) -> str:
    """Block a loader reached through getattr, including a name joined from pieces."""
    pending = ""
    for match in re.finditer(r"(?<![\w])getattr\s*\(", script):
        parsed = _call_arguments(script, match.end() - 1)
        if parsed is None or len(parsed[0]) < 2:
            if is_test_context:
                pending = _UnprovenEffectTarget("a computed execution")
            continue
        arguments, end = parsed
        name = _static_literal_text(arguments[1])
        rest = script[end:].lstrip()
        if name is None:
            if is_test_context and rest.startswith("("):
                pending = _UnprovenEffectTarget("a computed execution")
            continue
        arg_index = dict(_EXECUTION_CALLS).get(name)
        if arg_index is None or not rest.startswith("("):
            continue
        open_paren = end + (len(script[end:]) - len(rest))
        invoked = _call_arguments(script, open_paren)
        if invoked is None or arg_index >= len(invoked[0]):
            if is_test_context:
                pending = _UnprovenEffectTarget("a computed execution")
            continue
        found = _execution_argument_target(
            workspace, name, invoked[0][arg_index], seen, depth, is_test_context=is_test_context,
            source_bindings=_resolved_constant_str_bindings(script),
        )
        if _known_write_target(found):
            return found
        pending = _prefer_write_target(pending, found)
    return pending


_PROCESS_CALL = re.compile(
    r"(?<![\w])(?:subprocess\.(?:run|call|check_call|check_output|Popen)|os\.(?:system|popen)|os\.execv(?:p|pe)?)\s*\("
)


def _command_tokens(argument: str) -> list[str] | None:
    """Return argv when it is a literal string or a list of literal strings."""
    stripped = argument.strip()
    literal = _sole_string_literal(stripped)
    if literal is not None:
        try:
            return shlex.split(literal)
        except ValueError:
            return None
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return None
    parsed = _call_arguments("(" + stripped[1:-1] + ")", 0)
    if parsed is None:
        return None
    tokens: list[str] = []
    for part in parsed[0]:
        if not part.strip():
            continue
        text = _static_literal_text(part)
        if text is None:
            return None
        tokens.append(text)
    return tokens


_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ash"})


_SHELL_SCAN_BYTES = 65_536


def _is_shell_command(argv: tuple[str, ...]) -> bool:
    return bool(argv) and posixpath.basename(argv[0]).lower() in _SHELLS


def _is_shell_c_flag(token: str) -> bool:
    return token.startswith("-") and not token.startswith("--") and "c" in token


def _shell_command_text(argv: tuple[str, ...]) -> str:
    if not _is_shell_command(argv):
        return ""
    for index, token in enumerate(argv):
        if _is_shell_c_flag(token) and index + 1 < len(argv):
            return argv[index + 1]
    return ""


def _shell_script_argument(argv: tuple[str, ...]) -> str:
    """Return the script path for ``bash helper.sh``, ignoring ``bash -c``."""
    if not _is_shell_command(argv) or any(_is_shell_c_flag(token) for token in argv):
        return ""
    for token in argv[1:]:
        if token == "--" or token.startswith("-"):
            continue
        return token
    return ""


def _workspace_shell_text(workspace: Path, relative: str, seen: set[Path]) -> str | None:
    """Return a workspace shell script, or None when its contents cannot be proven safe."""
    if not relative or "$" in relative or "`" in relative or relative.startswith(("/", "\\")) or ".." in Path(relative).parts:
        return None
    root = workspace.resolve()
    try:
        candidate = (root / relative).resolve()
    except OSError:
        return None
    if not candidate.is_file() or not candidate.is_relative_to(root):
        return ""
    if candidate in seen:
        return ""
    try:
        if candidate.stat().st_size > _SHELL_SCAN_BYTES:
            return None
        seen.add(candidate)
        return candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _forbidden_shell_target(segment: str) -> str:
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return ""
    if not tokens:
        return ""
    # Inspect only unquoted redirection operators: quoted command arguments may
    # legitimately describe a test-writing command without executing it.
    quote = ""
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote:
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            quote = char
        elif char == ">":
            end = index + 1
            while end < len(segment) and segment[end] in {">", "|"}:
                end += 1
            try:
                targets = shlex.split(segment[end:])
            except ValueError:
                targets = []
            if targets and is_any_test_path(targets[0]):
                return targets[0]
            index = end
            continue
        index += 1
    return _direct_test_write_target(tokens)


def _shell_file_write_target(workspace: Path, argv: tuple[str, ...], seen: set[Path] | None, depth: int) -> str:
    """Block a shell script file that would modify a test path."""
    if depth > 6:
        return _UnprovenEffectTarget("a computed execution")
    relative = _shell_script_argument(argv)
    if not relative:
        return ""
    seen = set() if seen is None else seen
    text = _workspace_shell_text(workspace, relative, seen)
    if text is None:
        return _UnprovenEffectTarget("a computed execution")
    if not text:
        return ""
    return _scan_shell_script(workspace, text, seen, depth + 1)


def _split_shell_segments(script: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    while index < len(script):
        char = script[index]
        if quote:
            if char == "\\" and index + 1 < len(script):
                current.append(char)
                current.append(script[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            current.append(char)
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            current.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < len(script):
            current.append(char)
            current.append(script[index + 1])
            index += 2
            continue
        if char in {";", "\n"}:
            seg = "".join(current).strip()
            if seg:
                segments.append(seg)
            current = []
            index += 1
            continue
        if script.startswith(("&&", "||"), index):
            seg = "".join(current).strip()
            if seg:
                segments.append(seg)
            current = []
            index += 2
            continue
        if char in {"&", "|"}:
            seg = "".join(current).strip()
            if seg:
                segments.append(seg)
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    seg = "".join(current).strip()
    if seg:
        segments.append(seg)
    return segments


def _scan_shell_script(workspace: Path, script: str, seen: set[Path] | None, depth: int) -> str:
    """Block a shell script that launches a Python writer or edits a test path."""
    if depth > 6:
        return _UnprovenEffectTarget("a computed execution")
    seen = set() if seen is None else seen
    pending = ""
    for segment in _split_shell_segments(script):
        if not segment or segment.startswith("#"):
            continue
        blocked = _forbidden_shell_target(segment)
        if blocked:
            return blocked
        try:
            tokens = shlex.split(segment)
        except ValueError:
            pending = _UnprovenEffectTarget("a computed execution")
            continue
        if not tokens:
            continue
        if posixpath.basename(tokens[0]) == "env":
            tokens = tokens[1:]
            while tokens and ("=" in tokens[0] and not tokens[0].startswith("-")):
                tokens.pop(0)
            if not tokens or tokens[0].startswith("-"):
                pending = _UnprovenEffectTarget("an env-wrapped command")
                continue
        blocked = _direct_test_write_target(tokens)
        if blocked:
            return blocked
        if _is_python_command(tuple(tokens)):
            if any("$" in token or "`" in token for token in tokens):
                pending = _UnprovenEffectTarget("a computed execution")
                continue
            found = _workspace_python_write_target(workspace, tuple(tokens), seen, depth + 1)
            if _known_write_target(found):
                return found
            pending = _prefer_write_target(pending, found)
            continue
        head = posixpath.basename(tokens[0])
        if head in {"eval", "source", "."}:
            if any("$" in token or "`" in token for token in tokens[1:]):
                pending = _UnprovenEffectTarget("a computed execution")
                continue
            if head == "eval":
                nested_text = " ".join(tokens[1:]).strip()
                if not nested_text:
                    pending = _UnprovenEffectTarget("a computed execution")
                    continue
                found = _scan_shell_script(workspace, nested_text, seen, depth + 1)
            else:
                script_text = _workspace_shell_text(workspace, tokens[1], seen) if len(tokens) > 1 else None
                if script_text is None:
                    pending = _UnprovenEffectTarget("a computed execution")
                    continue
                found = _scan_shell_script(workspace, script_text, seen, depth + 1) if script_text else ""
            if _known_write_target(found):
                return found
            pending = _prefer_write_target(pending, found)
            continue
        nested = _shell_command_text(tuple(tokens))
        if nested:
            found = _scan_shell_script(workspace, nested, seen, depth + 1)
            if _known_write_target(found):
                return found
            pending = _prefer_write_target(pending, found)
            continue
        found = _shell_file_write_target(workspace, tuple(tokens), seen, depth)
        if _known_write_target(found):
            return found
        pending = _prefer_write_target(pending, found)
    return pending


def _subprocess_write_target(
    workspace: Path,
    script: str,
    seen: set[Path] | None,
    depth: int,
    is_test_context: bool = True,
) -> str:
    """Block an interpreter launched through subprocess or os.system."""
    if depth > 6:
        return _UnprovenEffectTarget("a computed execution") if (is_test_context and depth == 0) else ""
    pending = ""
    for match in _PROCESS_CALL.finditer(script):
        parsed = _call_arguments(script, match.end() - 1)
        if parsed is None or not parsed[0] or not parsed[0][0].strip():
            if depth == 0 and is_test_context:
                pending = _UnprovenEffectTarget("a computed execution")
            continue
        argv = _command_tokens(parsed[0][0])
        if argv is None:
            if depth == 0 and is_test_context:
                pending = _UnprovenEffectTarget("a computed execution")
            continue
        if not argv:
            continue
        if _is_python_command(tuple(argv)):
            found = _workspace_python_write_target(workspace, tuple(argv), seen, depth + 1)
        else:
            shell_text = _shell_command_text(tuple(argv))
            if shell_text:
                found = _scan_shell_script(workspace, shell_text, seen, depth + 1)
            else:
                found = _shell_file_write_target(workspace, tuple(argv), seen, depth + 1)
        if _known_write_target(found):
            return found
        pending = _prefer_write_target(pending, found)
    return pending


def _dynamic_execution_target(
    workspace: Path,
    script: str,
    seen: set[Path] | None = None,
    depth: int = 0,
    is_test_context: bool = True,
) -> str:
    """Block exec, runpy, and file loaders whose target can write a test file."""
    pending = ""
    for name, arg_index in _EXECUTION_CALLS:
        pattern = rf"(?<![\w]){name}\s*\("
        for match in re.finditer(pattern, script):
            parsed = _call_arguments(script, match.end() - 1)
            if parsed is None or arg_index >= len(parsed[0]):
                if is_test_context:
                    pending = _UnprovenEffectTarget("a computed execution")
                continue
            found = _execution_argument_target(
                workspace, name, parsed[0][arg_index], seen, depth, is_test_context=is_test_context,
                source_bindings=_resolved_constant_str_bindings(script),
            )
            if _known_write_target(found):
                return found
            pending = _prefer_write_target(pending, found)
    launched = _subprocess_write_target(workspace, script, seen, depth, is_test_context=is_test_context)
    if _known_write_target(launched):
        return launched
    pending = _prefer_write_target(pending, launched)
    return _prefer_write_target(
        pending, _getattr_execution_target(workspace, script, seen, depth, is_test_context=is_test_context),
    )


def _is_python_command(cmd_tokens: tuple[str, ...]) -> bool:
    if not cmd_tokens:
        return False
    exe = posixpath.basename(cmd_tokens[0]).lower().removesuffix(".exe")
    return exe in {"python", "python3", "pypy", "pypy3"} or re.fullmatch(r"python3?\.\d+", exe) is not None


def _workspace_python_write_target(
    workspace: Path,
    cmd_tokens: tuple[str, ...],
    seen: set[Path] | None = None,
    depth: int = 0,
) -> str:
    """Block a Python command whose workspace module would write a test file."""
    if depth > 6 or not _is_python_command(cmd_tokens):
        return _UnprovenEffectTarget("a computed execution") if depth > 6 else ""
    seen = set() if seen is None else seen
    script = _eval_script_text(cmd_tokens)
    if script:
        dynamic = _unproven_dynamic_import(script)
        return _prefer_write_target(dynamic, _source_write_target(workspace, script, seen, depth))
    module = _python_module_flag(cmd_tokens)
    if module:
        return _module_flag_write_target(workspace, module)
    if len(cmd_tokens) < 2 or cmd_tokens[1].startswith("-"):
        return ""
    try:
        candidate = (workspace / cmd_tokens[1]).resolve()
        root = workspace.resolve()
        if not candidate.is_file() or not candidate.is_relative_to(root):
            return ""
        if candidate in seen:
            return ""
        seen.add(candidate)
        text = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        return _UnprovenEffectTarget(cmd_tokens[1])
    rel_path = str(candidate.relative_to(root)) if candidate.is_relative_to(root) else str(candidate)
    return _source_write_target(workspace, text, seen, depth=depth + 1, is_test_context=is_any_test_path(rel_path, workspace=workspace))


def _eval_script_text(cmd_tokens: tuple[str, ...]) -> str:
    for index, token in enumerate(cmd_tokens):
        if token in {"-c", "-e", "-E", "--eval", "-r"} and index + 1 < len(cmd_tokens):
            return cmd_tokens[index + 1]
        if token.startswith("--eval="):
            return token.split("=", 1)[1]
    return ""


def _workspace_has_stdlib_shadow(workspace: Path) -> bool:
    # A fresh interpreter may import these names transitively while loading
    # pathlib/subprocess/unittest. A direct-import-only check is insufficient.
    standard_names = sys.stdlib_module_names | {"sitecustomize", "usercustomize"}
    try:
        for entry in workspace.iterdir():
            name = entry.name
            if name in standard_names or (
                name.partition(".")[0] in standard_names
                and entry.suffix.lower() in {".py", ".pyc", ".so", ".pyd"}
            ):
                return True
    except OSError:
        return True
    return False


def _is_readable_workspace_literal(workspace: Path, node: ast.AST) -> bool:
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return False
    if _path_escapes_workspace(node.value) or "\\" in node.value:
        return False
    try:
        PathGuard.resolve_read_target(workspace, node.value)
    except (PathGuardError, OSError, ValueError):
        return False
    return True


def _is_safe_stdlib_module(workspace: Path, name: str) -> bool:
    return not any(
        candidate.exists() or candidate.is_symlink()
        for candidate in (workspace / name, workspace / f"{name}.py", workspace / f"{name}.pyc")
    )


def _is_proven_fixed_unittest_call(node: ast.Call, workspace: Path) -> bool:
    if len(node.args) != 1 or not isinstance(node.args[0], ast.List):
        return False
    elements = node.args[0].elts
    if not all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in elements):
        return False
    argv = tuple(item.value for item in elements if isinstance(item, ast.Constant))
    if len(argv) < 3 or argv[0] not in {"python", "python3", "pypy", "pypy3"}:
        return False
    if argv[1:3] != ("-m", "unittest") or not _is_safe_stdlib_module(workspace, "unittest"):
        return False
    tail = argv[3:]
    if tail not in {(), ("discover",)}:
        if len(tail) != 3 or tail[:2] != ("discover", "-s") or not _is_readable_workspace_literal(workspace, elements[-1]):
            return False
    return (
        {kw.arg for kw in node.keywords} == {"capture_output", "text"}
        and len(node.keywords) == 2
        and all(isinstance(kw.value, ast.Constant) and kw.value.value is True for kw in node.keywords)
    )


def _is_safe_open_read_call(node: ast.Call, workspace: Path) -> bool:
    if not node.args or len(node.args) > 2 or not _is_readable_workspace_literal(workspace, node.args[0]):
        return False
    if len(node.args) == 2:
        mode = node.args[1]
        if not isinstance(mode, ast.Constant) or mode.value not in {"r", "rb"}:
            return False
    for kw in node.keywords:
        if kw.arg == "mode":
            if not isinstance(kw.value, ast.Constant) or kw.value.value not in {"r", "rb"}:
                return False
        elif kw.arg == "encoding":
            if not isinstance(kw.value, ast.Constant) or kw.value.value not in {"utf-8", "utf8"}:
                return False
        else:
            return False
    return True


def _proven_python_read_script(workspace: Path, script: str) -> bool:
    """Prove a small straight-line read/format/fixed-unittest subset, failing closed.

    This only refines the interpreter test-path heuristic. It does not authorize
    the command or replace downstream module, subprocess, path and scope checks.
    Unknown calls, rebinding effects and arbitrary subprocess options have no
    proof, even if the script also contains an otherwise supported read.
    """
    try:
        tree = ast.parse(script)
    except (SyntaxError, ValueError):
        return False
    if _workspace_has_stdlib_shadow(workspace):
        return False
    bindings: dict[str, str] = {}
    saw_read = False

    def slice_index(node: ast.AST | None) -> bool:
        if node is None:
            return True
        if isinstance(node, ast.Constant):
            return type(node.value) is int
        return (
            isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd))
            and isinstance(node.operand, ast.Constant) and type(node.operand.value) is int
        )

    def value_kind(node: ast.AST) -> str:
        nonlocal saw_read
        if isinstance(node, ast.Constant):
            return "text" if isinstance(node.value, str) else ("number" if type(node.value) is int else "")
        if isinstance(node, ast.Name):
            return bindings.get(node.id, {"print": "print", "chr": "chr", "open": "open"}.get(node.id, ""))
        if isinstance(node, ast.Attribute):
            owner = value_kind(node.value)
            if owner == "module:pathlib" and node.attr == "Path":
                return "Path"
            if owner == "module:subprocess" and node.attr == "run":
                return "run"
            return "text" if owner == "result" and node.attr in {"stdout", "stderr"} else ""
        if isinstance(node, ast.Subscript):
            owner = value_kind(node.value)
            if owner not in {"text", "bytes", "lines"}:
                return ""
            index = node.slice
            if isinstance(index, ast.Slice):
                return owner if all(slice_index(n) for n in (index.lower, index.upper, index.step)) else ""
            return ("text" if owner == "lines" else owner) if slice_index(index) else ""
        if not isinstance(node, ast.Call):
            return ""
        callee = value_kind(node.func)
        if callee == "Path" and len(node.args) == 1 and not node.keywords and _is_readable_workspace_literal(workspace, node.args[0]):
            return "path"
        if callee == "open" and _is_safe_open_read_call(node, workspace):
            return "stream"
        if callee == "run" and _is_proven_fixed_unittest_call(node, workspace):
            return "result"
        if callee == "chr" and len(node.args) == 1 and not node.keywords and slice_index(node.args[0]):
            return "text"
        if callee == "print" and not node.keywords:
            return "none" if all(value_kind(arg) in {"text", "bytes", "number", "lines", "path"} for arg in node.args) else ""
        if not isinstance(node.func, ast.Attribute):
            return ""
        owner, method = value_kind(node.func.value), node.func.attr
        if owner == "stream" and method == "read" and not node.args and not node.keywords:
            saw_read = True
            return "text"
        if owner == "path" and method in {"read_text", "read_bytes"} and not node.args:
            if node.keywords and not (
                method == "read_text" and len(node.keywords) == 1 and node.keywords[0].arg == "encoding"
                and isinstance(node.keywords[0].value, ast.Constant)
                and node.keywords[0].value.value in ("utf-8", "utf8")
            ):
                return ""
            saw_read = True
            return "text" if method == "read_text" else "bytes"
        if owner == "text" and method == "splitlines" and not node.args and not node.keywords:
            return "lines"
        if owner == "text" and method == "join" and len(node.args) == 1 and not node.keywords:
            return "text" if value_kind(node.args[0]) == "lines" else ""
        return ""

    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name not in {"pathlib", "subprocess"} or not _is_safe_stdlib_module(workspace, alias.name):
                    return False
                bindings[alias.asname or alias.name] = f"module:{alias.name}"
        elif isinstance(stmt, ast.ImportFrom):
            exports = {"pathlib": {"Path"}, "subprocess": {"run"}}
            if stmt.level or stmt.module not in exports or not _is_safe_stdlib_module(workspace, stmt.module):
                return False
            for alias in stmt.names:
                if alias.name not in exports[stmt.module]:
                    return False
                bindings[alias.asname or alias.name] = alias.name
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            kind = value_kind(stmt.value)
            if kind not in {"path", "stream", "text", "bytes", "number", "lines", "result"}:
                return False
            bindings[stmt.targets[0].id] = kind
        elif isinstance(stmt, ast.Expr):
            if not value_kind(stmt.value):
                return False
        else:
            return False
    return saw_read


def _interpreter_test_target(cmd_tokens: tuple[str, ...], workspace: Path | None = None) -> str:
    """Return the test path named by an interpreter one-liner, or an empty string."""
    exe = posixpath.basename(cmd_tokens[0]).lower().removesuffix(".exe")
    flags = cmd_tokens[1:]
    is_eval = False
    if exe in {"python", "python3", "pypy", "pypy3"} or re.fullmatch(r"python3?\.\d+", exe):
        is_eval = "-c" in flags
        if (
            workspace is not None and len(cmd_tokens) == 3 and cmd_tokens[1] == "-c"
            and cmd_tokens[0] == posixpath.basename(cmd_tokens[0])
            and _proven_python_read_script(workspace, cmd_tokens[2])
        ):
            return ""
    elif exe == "perl":
        is_eval = any(tok in {"-e", "-E"} or (tok.startswith("-") and "i" in tok) for tok in flags)
    elif exe in {"node", "nodejs"}:
        is_eval = "-e" in flags or "--eval" in flags
    elif exe in {"ruby", "php"}:
        is_eval = any(tok in {"-e", "-r"} or (tok.startswith("-") and ("i" in tok or "p" in tok)) for tok in flags)
    if not is_eval:
        return ""
    for fragment in _PATH_FRAGMENT.findall(" ".join(cmd_tokens)):
        if is_any_test_path(fragment, workspace=workspace):
            return fragment
    for tok in cmd_tokens:
        cleaned = tok.strip("\"'")
        if is_any_test_path(cleaned, workspace=workspace):
            return cleaned
    return _spliced_test_target(_eval_script_text(cmd_tokens))


_IGNORED_SNAPSHOT_DIRS = frozenset({
    ".git",
    ".onecode",
    "__pycache__",
    ".venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".worktrees", "venv", "env", "build", "dist", "target", ".tox", ".nox",
    ".cargo",
})


def _snapshot_non_test_hashes(workspace: Path) -> dict[str, str]:
    """Capture SHA-256 digests of non-test workspace files for command write auditing."""
    from onecode.kernel.source_observation import snapshot_source_observations

    return snapshot_source_observations(workspace)[0]


def _snapshot_control_plane_state(workspace: Path) -> tuple[dict[str, str], dict[str, bytes]]:
    """Stream hashes and retain only bounded restoration bytes for control files."""
    hashes: dict[str, str] = {}
    contents: dict[str, bytes] = {}
    if not workspace.is_dir():
        return hashes, contents
    root = workspace.resolve()
    denied = PathGuard.DENIED_ROOT_FILES | PathGuard.DENIED_EXECUTABLE_ROOT_FILES
    paths: Iterator[Path] = iter(root / name for name in sorted(denied))
    for parent in (".git", ".github", ".onecode"):
        directory = root / parent
        if directory.is_symlink():
            raise OSError("control-plane directory is a symbolic link")
        if directory.is_dir():
            paths = itertools.chain(paths, (path for path in directory.rglob("*") if path.is_file() or path.is_symlink()))
    total_bytes = 0
    for index, path in enumerate(paths):
        if index >= 100000:
            raise OSError("control-plane entry limit exceeded")
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink():
            raise OSError("control-plane symbolic link cannot be safely snapshotted")
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size <= 1024 * 1024 and total_bytes + size <= 16 * 1024 * 1024:
                raw = handle.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise OSError("control-plane file grew while being snapshotted")
                hashes[relative] = hashlib.sha256(raw).hexdigest()
                contents[relative] = raw
                total_bytes += len(raw)
            else:
                hashes[relative] = hashlib.file_digest(handle, "sha256").hexdigest()
    return hashes, contents


def _restore_control_plane_state(
    workspace: Path,
    original_hashes: dict[str, str],
    original_contents: dict[str, bytes],
) -> None:
    """Restore modified/deleted control plane files and delete newly created ones."""
    from onecode.kernel.workspace_snapshot import _safe_write_contained_file

    root = workspace.resolve()
    unresolved = []
    for relative, digest in original_hashes.items():
        if relative in original_contents:
            continue
        try:
            with (root / relative).open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                    unresolved.append(relative)
        except OSError:
            unresolved.append(relative)
    errors = []
    for rel, raw in original_contents.items():
        target = root / rel
        try:
            mode = target.stat().st_mode & 0o777 if target.is_file() and not target.is_symlink() else 0o644
            _safe_write_contained_file(root, rel, raw, mode)
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    for name in PathGuard.DENIED_ROOT_FILES | PathGuard.DENIED_EXECUTABLE_ROOT_FILES:
        target = root / name
        if name not in original_hashes and (target.is_file() or target.is_symlink()):
            target.unlink()
    for parent_dir in (".git", ".github"):
        target_dir = root / parent_dir
        if target_dir.is_symlink():
            target_dir.unlink()
            continue
        if not target_dir.is_dir():
            continue
        for p in target_dir.rglob("*"):
            if not p.is_file():
                continue
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                continue
            if rel not in original_hashes:
                try:
                    p.unlink()
                except OSError as exc:
                    errors.append(f"{rel}: {exc}")
    if unresolved or errors:
        raise OSError("control-plane restoration incomplete: " + "; ".join([*unresolved, *errors]))


def _snapshot_core_files_bytes(workspace: Path) -> dict[str, bytes]:
    """Capture raw bytes of core source files to allow rollback if deleted."""
    from onecode.kernel.source_observation import snapshot_source_observations

    return snapshot_source_observations(workspace, core_contents=True)[1]


class _TestCommandDenial(NamedTuple):
    target: str
    unproven_inspection: bool = False


def _test_command_denial(workspace: Path, cmd_tokens: tuple[str, ...]) -> _TestCommandDenial | None:
    """Keep the preflight deny decision and the evidence that led to it."""
    if not cmd_tokens:
        return None
    if posixpath.basename(cmd_tokens[0]) == "env":
        args = list(cmd_tokens[1:])
        while args and "=" in args[0] and not args[0].startswith("-"):
            args.pop(0)
        if not args or args[0].startswith("-"):
            return _TestCommandDenial("an unproven env command", True)
        return _test_command_denial(workspace, tuple(args))
    first_cmd = posixpath.basename(cmd_tokens[0].lower())
    direct = _direct_test_write_target(cmd_tokens)
    if direct:
        return _TestCommandDenial(direct)
    found = _interpreter_test_target(cmd_tokens, workspace)
    if found:
        # A protected path in an unproven interpreter expression is enough to
        # refuse execution. Keep evidence of a write (including nested scripts)
        # and in-place interpreter flags at the stricter severity.
        script = _eval_script_text(cmd_tokens)
        inplace = first_cmd in {"perl", "ruby"} and any(
            flag.startswith("-") and "i" in flag for flag in cmd_tokens[1:]
        )
        explicit_effect = _known_write_target(_spliced_test_target(script))
        # A typed target here came from the computed-path fallback, without an
        # explicit test path in argv. Keep that legacy policy strict.
        inspection_unproven = (
            bool(script) and not isinstance(found, _UnprovenEffectTarget)
            and not (inplace or explicit_effect)
            and not _known_write_target(_workspace_python_write_target(workspace, cmd_tokens))
        )
        return _TestCommandDenial(found, inspection_unproven)
    found = _workspace_python_write_target(workspace, cmd_tokens)
    if found:
        # Preserve the legacy strict fallback when no interpreter test-path
        # heuristic matched; uncertain execution is never authorized here.
        return _TestCommandDenial(found)
    shell_text = _shell_command_text(cmd_tokens)
    if shell_text:
        found = _scan_shell_script(workspace, shell_text, set(), 0)
    else:
        found = _shell_file_write_target(workspace, cmd_tokens, set(), 0)
    return _TestCommandDenial(found) if found else None


def _command_tamper_target(workspace: Path, cmd_tokens: tuple[str, ...]) -> str:
    """Return the preflight-protected path for callers needing only a deny decision."""
    denial = _test_command_denial(workspace, cmd_tokens)
    return denial.target if denial else ""


def _detect_test_file_tamper(workspace: Path, initial_test_hashes: dict[str, str]) -> str:
    """Return tamper description if any test file was modified, deleted, or created."""
    from onecode.kernel.protected_test_snapshot import snapshot_protected_tests

    try:
        current_hashes, _ = snapshot_protected_tests(workspace, include_contents=False)
    except (OSError, ValueError) as exc:
        return f"Protected tests could not be inspected: {exc}"
    for rel, orig_hash in initial_test_hashes.items():
        if rel not in current_hashes:
            return f"Test file '{rel}' was deleted"
        if current_hashes[rel] != orig_hash:
            return f"Test file '{rel}' was modified (SHA-256 hash mismatch)"
    for rel in current_hashes:
        if rel not in initial_test_hashes:
            return f"New test file '{rel}' was created"
    return ""


def _rust_cfg_test_blocks(source: str) -> list[str]:
    """Extract brace-balanced `#[cfg(test)]` items from Rust source code."""
    blocks: list[str] = []
    length = len(source)
    for match in re.finditer(r"#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]", source):
        start = match.start()
        idx = match.end()
        brace_depth = 0
        saw_brace = False
        in_str: str | None = None
        while idx < length:
            ch = source[idx]
            nxt = source[idx + 1] if idx + 1 < length else ""
            if in_str is not None:
                if ch == "\\" and idx + 1 < length:
                    idx += 2
                    continue
                if ch == in_str:
                    in_str = None
                idx += 1
                continue
            if ch == "/" and nxt == "/":
                nl = source.find("\n", idx + 2)
                idx = length if nl == -1 else nl + 1
                continue
            if ch == "/" and nxt == "*":
                end_c = source.find("*/", idx + 2)
                idx = length if end_c == -1 else end_c + 2
                continue
            if ch in {'"', "'"}:
                in_str = ch
                idx += 1
                continue
            if ch == "{":
                brace_depth += 1
                saw_brace = True
            elif ch == "}" and saw_brace:
                brace_depth -= 1
                if brace_depth == 0:
                    blocks.append(source[start : idx + 1].strip())
                    break
            elif ch == ";" and not saw_brace:
                blocks.append(source[start : idx + 1].strip())
                break
            idx += 1
        else:
            if saw_brace:
                blocks.append(source[start:].strip())
    return blocks


def _rust_inline_test_section_modified(before: str, after: str) -> bool:
    """Return True if any existing Rust `#[cfg(test)]` block was altered or removed."""
    before_blocks = _rust_cfg_test_blocks(before)
    if not before_blocks:
        return False
    after_blocks = _rust_cfg_test_blocks(after)
    return after_blocks[: len(before_blocks)] != before_blocks


def _restore_workspace_test_files(
    workspace: Path,
    initial_test_bytes: dict[str, bytes],
    initial_test_hashes: dict[str, str],
) -> list[str]:
    """Restore snapshotted test files and remove test files created during the session."""
    from onecode.kernel.protected_test_snapshot import (
        iter_protected_test_paths,
        verify_and_restore_unbuffered_tests,
    )
    from onecode.kernel.workspace_snapshot import _safe_write_contained_file

    restored: list[str] = []
    root = workspace.resolve()
    for rel, payload in initial_test_bytes.items():
        target = root / rel
        try:
            with PathGuard.open_contained(target, root) as handle:
                current = handle.read(len(payload) + 1) if not target.is_symlink() else None
        except (OSError, ValueError):
            current = None
        if current == payload:
            continue
        _safe_write_contained_file(workspace, rel, payload)
        restored.append(rel)
    for path in list(iter_protected_test_paths(workspace)):
        rel = path.relative_to(workspace).as_posix()
        if rel in initial_test_hashes:
            continue
        path.unlink()
        restored.append(rel)
    restored.extend(verify_and_restore_unbuffered_tests(workspace, initial_test_bytes, initial_test_hashes))
    return restored


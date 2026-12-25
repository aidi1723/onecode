"""Static contracts: AST/syntax checks, signature drift, test contracts, and scope alignment."""
from __future__ import annotations

import ast
import builtins
from collections import Counter
import json
from pathlib import Path
import re
import textwrap
from typing import Any

from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.symbol_locator import SymbolDef, WorkspaceSymbolIndex, is_any_test_path
from onecode.kernel.terminal_observations import is_governance_enabled
from onecode.kernel.terminal_prompt_projection import (
    _RECOGNIZED_SOURCE_EXTENSIONS,  # noqa: F401
    _collect_workspace_manifest_paths,
    _modified_paths_set,
    _observed_read_paths,
)


_TEST_TOKEN_STOPWORDS: frozenset[str] = frozenset({
    "self", "cls", "True", "False", "None", "assert", "with", "for", "in",
    "range", "len", "int", "str", "float", "bool", "dict", "list", "set", "tuple",
    "sorted", "min", "max", "sum", "any", "all", "round", "isinstance",
})


def _ensure_symbol_index(session: Any) -> WorkspaceSymbolIndex:
    if session._symbol_index is None:
        session._symbol_index = WorkspaceSymbolIndex(session.workspace)
    else:
        session._symbol_index.refresh()
    return session._symbol_index


def _is_non_definition_init(index: WorkspaceSymbolIndex, rel_path: str) -> bool:
    return rel_path.endswith("__init__.py") and not index.symbols_by_file.get(rel_path)


def _is_type_only_module(index: WorkspaceSymbolIndex, rel_path: str) -> bool:
    """True when ``rel_path`` defines symbols (classes/dataclasses/exceptions) with no behavioral functions/methods."""
    syms = index.symbols_by_file.get(rel_path, ())
    if not syms:
        return False
    for sym in syms:
        if sym.kind in {"function", "async_function"}:
            return False
        if sym.kind == "method" and not (sym.name.startswith("__") and sym.name.endswith("__")):
            return False
    return True


def _collect_expr_tokens(expr: ast.AST, out: list[str]) -> None:
    for node in ast.walk(expr):
        if isinstance(node, ast.Attribute):
            out.append(node.attr)
        elif isinstance(node, ast.Name):
            out.append(node.id)


def _is_assert_stmt(stmt: ast.AST) -> bool:
    if isinstance(stmt, ast.Assert):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        func = stmt.value.func
        fname = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
        return "assert" in fname.lower()
    if isinstance(stmt, ast.With):
        for item in stmt.items:
            ctx_e = item.context_expr
            if isinstance(ctx_e, ast.Call):
                func = ctx_e.func
                fname = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
                if "assert" in fname.lower() or "raises" in fname.lower():
                    return True
    return False


def _extract_asserted_test_tokens(body_text: str) -> list[str]:
    """Extract call/attribute tokens reachable from assertions inside a Python test body."""
    if not body_text.strip():
        return []
    try:
        tree = ast.parse(textwrap.dedent(body_text))
    except SyntaxError:
        return []
    assigned_exprs: dict[str, list[ast.AST]] = {}
    assert_nodes: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and node.value is not None:
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    assigned_exprs.setdefault(tgt.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            assigned_exprs.setdefault(node.target.id, []).append(node.value)
        elif _is_assert_stmt(node):
            assert_nodes.append(node)
    if not assert_nodes:
        return []
    tokens: list[str] = []
    seen_vars: set[str] = set()
    for a_node in assert_nodes:
        _collect_expr_tokens(a_node, tokens)
    for tok in list(tokens):
        if tok in assigned_exprs and tok not in seen_vars:
            seen_vars.add(tok)
            for rhs in assigned_exprs[tok]:
                _collect_expr_tokens(rhs, tokens)
    return list(dict.fromkeys(tokens))


def _find_delegated_callees(index: WorkspaceSymbolIndex, sym_def: SymbolDef) -> list[SymbolDef]:
    """Penetrate thin single-file wrapper methods/functions (<= 4 lines) to their target callee."""
    if sym_def.kind not in {"function", "async_function", "method"}:
        return []
    if (sym_def.line_end - sym_def.line_start) > 4:
        return []
    callees = index.callees_by_symbol.get((sym_def.file_path, sym_def.qualified_name), ())
    if not callees:
        callees = index.callees_by_symbol.get((sym_def.file_path, sym_def.name), ())
    ext_targets: list[SymbolDef] = []
    ext_files: set[str] = set()
    for callee_name in callees:
        for target in index.symbols_by_name.get(callee_name, ()):
            tfp = strip_relative_prefix(target.file_path)
            if (
                not tfp
                or tfp == strip_relative_prefix(sym_def.file_path)
                or is_any_test_path(tfp, workspace=index.workspace)
                or _is_non_definition_init(index, tfp)
                or _is_type_only_module(index, tfp)
                or target.kind not in {"function", "async_function", "method"}
            ):
                continue
            ext_files.add(tfp)
            ext_targets.append(target)
    return ext_targets if len(ext_files) == 1 else []


_IMPLICIT_PEER_TRIVIAL_KEYS: frozenset[str] = frozenset({
    "name", "type", "kind", "data", "value", "values", "items", "result",
    "status", "error", "message", "path", "file", "line", "text", "key",
})
_IMPLICIT_PEER_BUILTIN_EXCS: frozenset[str] = frozenset({
    "Exception", "BaseException", "ValueError", "TypeError", "KeyError",
    "RuntimeError", "OSError", "AttributeError", "IndexError", "ImportError",
    "NotImplementedError", "LookupError", "FileNotFoundError", "AssertionError",
})


def _extract_top_level_module_exports(source_text: str) -> tuple[bool, set[str]]:
    """Return ``(parse_ok, top_level_exported_names)`` for a Python module."""
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return False, set()
    exports: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            exports.add(stmt.name)
        elif isinstance(stmt, ast.Import):
            exports.update(alias.asname or alias.name.split('.', 1)[0] for alias in stmt.names)
        elif isinstance(stmt, ast.ImportFrom):
            exports.update(alias.asname or alias.name for alias in stmt.names if alias.name != '*')
        elif isinstance(stmt, getattr(ast, 'TypeAlias', ())):
            alias_name = getattr(stmt, 'name', None)
            if isinstance(alias_name, ast.Name):
                exports.add(alias_name.id)
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    exports.add(tgt.id)
                    if tgt.id == "__all__" and isinstance(stmt.value, (ast.List, ast.Tuple, ast.Set)):
                        for elt in stmt.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                exports.add(elt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            exports.add(stmt.target.id)
    return True, exports


_UPPER_CONST_RE = re.compile(r"[A-Z][A-Z0-9_]{5,}")
_TRIVIAL_UPPER_CONSTS: frozenset[str] = frozenset({
    "TYPE_CHECKING", "UTF_8", "ASCII", "VERSION", "DEFAULT",
})
_PAIR_LABELS: tuple[str, ...] = ("p0", "p1", "p2", "p3", "p4", "p5")


def _scan_broken_module_attr_refs(
    workspace: Path,
    other_file: str,
    alias_set: set[str],
    removed: set[str],
    seen_hits: set[tuple[str, str]],
    broken: list[str],
) -> None:
    if not alias_set:
        return
    try:
        tree = ast.parse((workspace / other_file).read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in alias_set
            and node.attr in removed
        ):
            key = (node.attr, other_file)
            if key not in seen_hits:
                seen_hits.add(key)
                broken.append(f"'{node.attr}' (via {node.value.id}.{node.attr} in {other_file})")


def _detect_broken_exported_symbols(session: Any, relative_path: str) -> str:
    """Detect removed top-level symbols still imported or accessed via module alias."""
    norm_rel = strip_relative_prefix(relative_path)
    broken_map = getattr(session, "broken_exports", None)
    if not isinstance(broken_map, dict):
        broken_map = {}
        setattr(session, "broken_exports", broken_map)
    if not norm_rel or is_any_test_path(norm_rel) or not norm_rel.endswith(".py"):
        broken_map.pop(norm_rel, None)
        return ""
    base_bytes = getattr(session, "_baseline_bytes_by_path", {}).get(norm_rel)
    if not base_bytes:
        broken_map.pop(norm_rel, None)
        return ""
    target = session.workspace / norm_rel
    try:
        curr_text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        broken_map.pop(norm_rel, None)
        return ""
    base_ok, base_exports = _extract_top_level_module_exports(base_bytes.decode("utf-8", errors="replace"))
    curr_ok, curr_exports = _extract_top_level_module_exports(curr_text)
    if not (base_ok and curr_ok):
        broken_map.pop(norm_rel, None)
        return ""
    removed = base_exports - curr_exports
    if not removed:
        broken_map.pop(norm_rel, None)
        return ""

    index = _ensure_symbol_index(session)
    broken: list[str] = []
    seen_hits: set[tuple[str, str]] = set()
    for other_file, imp_map in sorted(index.imports_by_file.items()):
        if strip_relative_prefix(other_file) == norm_rel:
            continue
        alias_set: set[str] = set()
        for local_name, imp_ref in imp_map.items():
            resolved = index.resolve_import_file(imp_ref, importing_file=other_file)
            if resolved != norm_rel:
                continue
            sym = str(imp_ref.symbol or "")
            if sym in removed:
                key = (sym, other_file)
                if key not in seen_hits:
                    seen_hits.add(key)
                    broken.append(f"'{sym}' (imported by {other_file})")
            elif not sym or norm_rel == f"{sym}.py" or norm_rel.endswith(f"/{sym}.py"):
                alias_set.add(local_name)
        _scan_broken_module_attr_refs(session.workspace, other_file, alias_set, removed, seen_hits, broken)
    if not broken:
        broken_map.pop(norm_rel, None)
        return ""
    broken_map[norm_rel] = broken
    return (
        f" Export Contract Alert: Removed symbol(s) in '{norm_rel}' "
        f"break downstream imports: {', '.join(broken[:4])}. Restore or alias before finishing."
    )


def refresh_broken_export_contracts(session: Any) -> None:
    """A consumer edit may resolve an earlier removed-export observation."""
    for relative in list(getattr(session, "broken_exports", {})):
        _detect_broken_exported_symbols(session, relative)


def _is_environ_expr(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Name) and expr.id == "environ":
        return True
    return (
        isinstance(expr, ast.Attribute)
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "os"
        and expr.attr == "environ"
    )


def _extract_domain_dict_keys_and_exceptions(file_path: Path) -> tuple[set[str], set[str]]:
    """Extract domain dict keys, env vars, UPPER_SNAKE constants, and custom Exceptions from AST."""
    if file_path.suffix != ".py" or not file_path.is_file():
        return set(), set()
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return set(), set()
    dict_keys: set[str] = set()
    high_spec_tokens: set[str] = set()

    def _maybe_add_key(raw: Any, *, is_env: bool = False) -> None:
        if isinstance(raw, str) and len(raw) >= 3 and not (raw.startswith("__") and raw.endswith("__")):
            if raw not in _IMPLICIT_PEER_TRIVIAL_KEYS and " " not in raw:
                if is_env:
                    high_spec_tokens.add(f"env:{raw}")
                else:
                    dict_keys.add(raw)

    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            _maybe_add_key(node.slice.value, is_env=_is_environ_expr(node.value))
        elif isinstance(node, ast.Dict):
            for k in node.keys:
                if isinstance(k, ast.Constant):
                    _maybe_add_key(k.value)
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr == "get":
                _maybe_add_key(node.args[0].value, is_env=_is_environ_expr(fn.value))
            elif (isinstance(fn, ast.Attribute) and fn.attr == "getenv") or (
                isinstance(fn, ast.Name) and fn.id == "getenv"
            ):
                _maybe_add_key(node.args[0].value, is_env=True)
        elif isinstance(node, ast.Name) and "_" in node.id and _UPPER_CONST_RE.fullmatch(node.id):
            if node.id not in _TRIVIAL_UPPER_CONSTS:
                high_spec_tokens.add(node.id)
        elif isinstance(node, ast.ClassDef):
            if node.name.endswith(("Error", "Exception")) and node.name not in _IMPLICIT_PEER_BUILTIN_EXCS:
                high_spec_tokens.add(node.name)
        elif isinstance(node, ast.Raise) and node.exc is not None:
            exc_ref = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if isinstance(exc_ref, ast.Name) and exc_ref.id.endswith(("Error", "Exception")) and exc_ref.id not in _IMPLICIT_PEER_BUILTIN_EXCS:
                high_spec_tokens.add(exc_ref.id)
        elif isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Name):
            if node.type.id.endswith(("Error", "Exception")) and node.type.id not in _IMPLICIT_PEER_BUILTIN_EXCS:
                high_spec_tokens.add(node.type.id)
    return dict_keys, high_spec_tokens


def _scan_implicit_coupling_peers(
    session: Any,
    index: WorkspaceSymbolIndex,
    norm_mod: str,
    mod_set: set[str],
    peers: dict[str, list[str]],
) -> None:
    """Detect implicit protocol peers sharing env/constants, dict keys, or custom exceptions."""
    mod_keys, mod_excs = _extract_domain_dict_keys_and_exceptions(session.workspace / norm_mod)
    if not mod_keys and not mod_excs:
        return
    scanned = 0
    for idx_i, other_file in enumerate(sorted(index.symbols_by_file)):
        pf = strip_relative_prefix(other_file)
        if (
            not pf.endswith(".py")
            or pf == norm_mod
            or pf in mod_set
            or pf in peers
            or is_any_test_path(pf, workspace=session.workspace)
            or _is_non_definition_init(index, pf)
        ):
            continue
        scanned += 1
        if scanned > 16:
            break
        o_keys, o_excs = _extract_domain_dict_keys_and_exceptions(session.workspace / pf)
        shared_excs = sorted(mod_excs & o_excs)
        shared_keys = sorted(mod_keys & o_keys)
        if shared_excs or len(shared_keys) >= 2:
            pair_label = _PAIR_LABELS[(len(norm_mod) + idx_i) % 6]
            tokens = [f"{tok}({pair_label})" for tok in (shared_excs[:1] + shared_keys[:2])]
            peers[pf] = tokens


def _compute_cross_module_conduction(session: Any, modified_path: str) -> str:
    """Identify unmodified caller/importer/callee and implicit peer modules linked to ``modified_path``."""
    norm_mod = strip_relative_prefix(modified_path)
    if not norm_mod or is_any_test_path(norm_mod, workspace=session.workspace):
        return ""
    index = _ensure_symbol_index(session)
    mod_set = _modified_paths_set(session) | {norm_mod}
    peers: dict[str, list[str]] = {}
    inbound_files: set[str] = set()

    def _add_peer(peer_file: str, sym_label: str, *, inbound: bool) -> None:
        pf = strip_relative_prefix(peer_file)
        if (
            not pf
            or pf == norm_mod
            or pf in mod_set
            or is_any_test_path(pf, workspace=session.workspace)
            or _is_non_definition_init(index, pf)
            or _is_type_only_module(index, pf)
        ):
            return
        bucket = peers.setdefault(pf, [])
        if sym_label and sym_label not in bucket:
            bucket.append(sym_label)
        if inbound:
            inbound_files.add(pf)

    for sym in index.symbols_by_file.get(norm_mod, ()):
        for caller_file, _ in index.callers_by_name.get(sym.name, ()):
            _add_peer(caller_file, sym.name, inbound=True)
        for sub_file, _ in index.subclasses_by_base.get(sym.name, ()):
            _add_peer(sub_file, sym.name, inbound=True)
        for callee in index.callees_by_symbol.get((norm_mod, sym.qualified_name), ()):
            for target_sym in index.symbols_by_name.get(callee, ()):
                _add_peer(target_sym.file_path, target_sym.name, inbound=False)

    for other_file, imp_map in index.imports_by_file.items():
        if other_file == norm_mod or is_any_test_path(other_file, workspace=session.workspace) or other_file in mod_set:
            continue
        for imp_ref in imp_map.values():
            if index.resolve_import_file(imp_ref, importing_file=other_file) == norm_mod:
                _add_peer(other_file, imp_ref.symbol or Path(norm_mod).stem, inbound=True)

    _scan_implicit_coupling_peers(session, index, norm_mod, mod_set, peers)

    if not peers:
        session._coupling_conduction_peers = {}
        session._coupling_conduction_turn = 0
        return ""

    ranked = sorted(peers.items(), key=lambda kv: (0 if kv[0] in inbound_files else 1, -len(kv[1]), kv[0]))[:4]
    session._coupling_conduction_peers = {pf: syms[:3] for pf, syms in ranked}
    session._coupling_conduction_turn = len(session.steps) + 1
    summary = "; ".join(f"{pf} ({', '.join(syms[:3])})" for pf, syms in ranked)
    return (
        f" Cross-Module Coupling Alert: Symbols in '{norm_mod}' interact with "
        f"unmodified module(s) [{summary}]. Historical conditional advice: inspect and align their "
        "boundary contracts only if affected and consistent with the current Status Directive; "
        "this suggestion grants no additional tool permission."
    )


def _collect_test_contracts(session: Any) -> list[dict[str, Any]]:
    """Map workspace test functions to directly referenced implementation targets and coverage status."""
    index = _ensure_symbol_index(session)
    mod_set = _modified_paths_set(session)
    test_files = sorted(p for p in index.symbols_by_file if is_any_test_path(p, workspace=session.workspace))
    # Alphabetical sampling of test files + bare symbol-name matching only produces
    # reliable contracts in small/medium workspaces; in large multi-package repos
    # it surfaces hundreds of unrelated modules as bogus pending targets.
    if len(test_files) > 12 or len(index.symbols_by_file) > 64:
        return []
    raw_entries: list[tuple[str, str, dict[str, list[str]], set[str]]] = []
    file_freq: Counter[str] = Counter()
    direct_file_freq: Counter[str] = Counter()
    sym_freq: Counter[str] = Counter()

    for tf in test_files[:8]:
        if len(raw_entries) >= 12:
            break
        test_path = session.workspace / tf
        try:
            tf_lines = test_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            tf_lines = []
        test_syms = sorted(
            (s for s in index.symbols_by_file.get(tf, ()) if s.name.startswith("test_") or s.name.startswith("Test")),
            key=lambda s: s.line_start,
        )
        for tsym in test_syms[:8]:
            callees = list(index.callees_by_symbol.get((tf, tsym.qualified_name), ()))
            if not callees:
                callees = list(index.callees_by_symbol.get((tf, tsym.name), ()))
            body_text = "\n".join(tf_lines[max(0, tsym.line_start - 1) : min(len(tf_lines), tsym.line_end)])
            assert_tokens = _extract_asserted_test_tokens(body_text)
            tokens = assert_tokens if assert_tokens else [*callees, *re.findall(r"\b[A-Za-z_]\w+\b", body_text)]
            behavioral_files: dict[str, list[str]] = {}
            all_files: dict[str, list[str]] = {}
            direct_files: set[str] = set()
            for tok in dict.fromkeys(tokens):
                if tok in _TEST_TOKEN_STOPWORDS or tok == tsym.name:
                    continue
                defs = [
                    d for d in index.symbols_by_name.get(tok, ())
                    if not is_any_test_path(d.file_path) and not _is_non_definition_init(index, d.file_path)
                ]
                for d in defs:
                    all_bucket = all_files.setdefault(d.file_path, [])
                    if d.name not in all_bucket:
                        all_bucket.append(d.name)
                    if d.kind in {"function", "method", "async_function"} and not _is_type_only_module(index, d.file_path):
                        beh_bucket = behavioral_files.setdefault(d.file_path, [])
                        if d.name not in beh_bucket:
                            beh_bucket.append(d.name)
                        direct_files.add(d.file_path)
                        for del_def in _find_delegated_callees(index, d):
                            del_bucket = behavioral_files.setdefault(del_def.file_path, [])
                            if del_def.name not in del_bucket:
                                del_bucket.append(del_def.name)
            chosen = behavioral_files or {
                fp: syms for fp, syms in all_files.items() if not _is_type_only_module(index, fp)
            } or all_files
            if chosen:
                raw_entries.append((tf, tsym.name, chosen, direct_files))
                for f in chosen:
                    file_freq[f] += 1
                    if f in direct_files:
                        direct_file_freq[f] += 1
                for syms in chosen.values():
                    for sym_n in set(syms):
                        sym_freq[sym_n] += 1

    total_tests = len(raw_entries)
    contracts: list[dict[str, Any]] = []
    for tf, tname, file_syms, _ in raw_entries:
        touched = [f for f in sorted(file_syms) if f in mod_set]
        pending: list[tuple[str, str]] = []
        for f in sorted(file_syms, key=lambda fn: (direct_file_freq[fn], file_freq[fn], fn)):
            if f in mod_set:
                continue
            if not touched or (total_tests > 1 and direct_file_freq[f] < total_tests):
                rep_sym = min(file_syms[f], key=lambda sn: (sym_freq[sn], sn))
                pending.append((f, rep_sym))
        contracts.append({
            "test_file": tf,
            "test_name": tname,
            "targets": dict(file_syms),
            "pending_targets": pending,
            "covered": len(pending) == 0,
        })
    return contracts


def _build_test_contract_checklist(session: Any) -> str:
    """Format a compact test-contract checklist for prompt visibility."""
    if not is_governance_enabled():
        return _build_code_contract_checklist(session)
    contracts = _collect_test_contracts(session)
    if not contracts:
        return ""
    items: list[str] = []
    for rec in contracts[:6]:
        if rec["pending_targets"]:
            t_file, t_sym = rec["pending_targets"][0]
            items.append(f"{rec['test_name']} -> {t_file}:{t_sym} [pending]")
        else:
            first_mod = next(iter(sorted(rec["targets"])))
            items.append(f"{rec['test_name']} -> {first_mod} [touched]")
    return f"Test Contracts: {'; '.join(items)}"


def _build_code_contract_checklist(session: Any) -> str:
    """Format a domain-neutral checklist of unmodified tested code contracts."""
    contracts = _collect_test_contracts(session)
    if not contracts:
        return ""
    items: list[str] = []
    for record in contracts[:6]:
        if record["pending_targets"]:
            target_file, target_symbol = record["pending_targets"][0]
            items.append(f"{record['test_name']} -> {target_file}:{target_symbol} [pending]")
        else:
            first_modified_file = next(iter(sorted(record["targets"])))
            items.append(f"{record['test_name']} -> {first_modified_file} [touched]")
    return f"Code Contracts: {'; '.join(items)}"


def _extract_pending_contract_targets(session: Any, limit: int = 4) -> list[str]:
    """Return ordered unique test-contract pending targets as 'file:symbol' descriptors."""
    contracts = _collect_test_contracts(session)
    if not contracts:
        return []
    mod_set = _modified_paths_set(session)
    primary: list[str] = []
    secondary: list[str] = []
    seen_entries: set[str] = set()
    seen_files: set[str] = set()
    for rec in contracts:
        for pf, sym in rec.get("pending_targets", ()):
            norm = strip_relative_prefix(str(pf))
            desc = f"{norm}:{sym}" if sym else norm
            if desc in seen_entries:
                continue
            seen_entries.add(desc)
            if norm not in mod_set and norm not in seen_files:
                primary.append(desc)
                seen_files.add(norm)
            else:
                secondary.append(desc)
    ordered = primary + [item for item in secondary if item not in primary]
    return ordered[:limit]


_UNMODIFIED_CONFIRM_RE = re.compile(
    r"\b(?:unaffected|unchanged|intact|consistent|no\s+changes?|already\s+correct|verified\s+contract)\b",
    re.IGNORECASE,
)


def _extract_public_signatures(tree: ast.Module) -> dict[str, tuple[list[str], bool]]:
    """Extract parameter names (excluding self/cls) and **kwargs presence for public callables."""
    sigs: dict[str, tuple[list[str], bool]] = {}

    def _collect(node: ast.FunctionDef | ast.AsyncFunctionDef, qualname: str, *, drop_receiver: bool) -> None:
        args = [a.arg for a in (*node.args.posonlyargs, *node.args.args)]
        if drop_receiver and args and args[0] in {"self", "cls"}:
            args = args[1:]
        args.extend(a.arg for a in node.args.kwonlyargs)
        sigs[qualname] = (args, node.args.kwarg is not None)

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and not stmt.name.startswith("_"):
            _collect(stmt, stmt.name, drop_receiver=False)
        elif isinstance(stmt, ast.ClassDef) and not stmt.name.startswith("_"):
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and not member.name.startswith("_"):
                    _collect(member, f"{stmt.name}.{member.name}", drop_receiver=True)
    return sigs


def _detect_public_signature_drift(before_bytes: bytes | None, after_path: Path) -> list[str]:
    """Detect removed or renamed public function/method parameter names across an edit."""
    if not before_bytes or after_path.suffix != ".py" or not after_path.is_file():
        return []
    try:
        before_tree = ast.parse(before_bytes.decode("utf-8", errors="ignore"))
        after_tree = ast.parse(after_path.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return []
    before_sigs = _extract_public_signatures(before_tree)
    after_sigs = _extract_public_signatures(after_tree)
    drifts: list[str] = []
    for qualname, (old_params, _) in before_sigs.items():
        if qualname not in after_sigs:
            continue
        new_params, accepts_kwargs = after_sigs[qualname]
        if accepts_kwargs:
            continue
        missing = [p for p in old_params if p not in new_params]
        if missing:
            drifts.append(f"{qualname}: param {', '.join(missing)} removed/renamed")
    return drifts


def _refresh_signature_drift(session: Any, relative_path: str) -> None:
    resolved = (session.workspace / relative_path).resolve()
    try:
        rel = resolved.relative_to(session.workspace).as_posix()
    except ValueError:
        return
    orig = session._baseline_bytes_by_path.get(rel)
    if orig is None:
        return
    drifts = _detect_public_signature_drift(orig, resolved)
    if drifts:
        session.signature_drifts[rel] = drifts
    else:
        session.signature_drifts.pop(rel, None)


def _non_test_symbol_candidates(index: WorkspaceSymbolIndex, symbol_name: str, limit: int = 5) -> list[str]:
    """Fuzzy symbol suggestions, excluding symbols that only exist in test files.

    The anti-tamper rule tells the model that test files are immutable, and the
    fault-localization hints already filter ``loc.is_test_file``. This suggestion
    path did not, so asking for an implementation symbol could answer with
    ``test_...`` names the model is forbidden to touch - noise at best, a nudge
    toward a blocked action at worst.

    A symbol that also has a non-test definition is suggested; one that exists
    only in tests is not. When nothing but test symbols match, no suggestion is
    better than a misleading one.
    """
    suggestions: list[str] = []
    for name, definitions in index.symbols_by_name.items():
        if symbol_name.casefold() not in name.casefold():
            continue
        if all(is_any_test_path(definition.file_path) for definition in definitions):
            continue
        suggestions.append(name)
        if len(suggestions) >= limit:
            break
    return suggestions


def _check_balanced_brackets(text: str, *, language: str = "") -> bool:
    """Check balanced delimiters (), [], {} in C-family, Go, Rust, or TS source text."""
    # Remove lexical constructs that a generic quote scanner cannot distinguish.
    if language == ".rs":
        text = re.sub(r"'(?:[A-Za-z_]\w*)(?![\w'])", "LIFETIME", text)
    if language in {".cpp", ".h"}:
        text = re.sub(r"(?<=\d)'(?=[0-9a-fA-F])", "", text)
    if language in {".js", ".ts"}:
        text = re.sub(r"(?<=[=(:,;!&|?])\s*/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\n\\])+/[a-z]*", " REGEX", text)
    stack: list[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    i = 0
    n = len(text)
    in_single_quote = False
    in_double_quote = False
    in_backtick = False

    while i < n:
        ch = text[i]
        if ch == "\\" and (in_single_quote or in_double_quote):
            i += 2
            continue
        if ch == "`" and not in_single_quote and not in_double_quote:
            in_backtick = not in_backtick
            i += 1
            continue
        if in_backtick:
            i += 1
            continue
        if ch == '"' and not in_single_quote:
            in_double_quote = not in_double_quote
            i += 1
            continue
        if in_double_quote:
            i += 1
            continue
        if ch == "'" and not in_double_quote:
            in_single_quote = not in_single_quote
            i += 1
            continue
        if in_single_quote:
            i += 1
            continue

        if ch == "/" and i + 1 < n:
            next_ch = text[i + 1]
            if next_ch == "/":
                eol = text.find("\n", i + 2)
                i = n if eol == -1 else eol + 1
                continue
            elif next_ch == "*":
                end_idx = text.find("*/", i + 2)
                if end_idx == -1:
                    return False
                i = end_idx + 2
                continue

        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
        i += 1

    return len(stack) == 0 and not (in_single_quote or in_double_quote or in_backtick)


_BUILTIN_SYMBOL_NAMES: frozenset[str] = frozenset(dir(builtins)) | frozenset({
    "__name__", "__file__", "__doc__", "__package__", "__spec__",
    "__annotations__", "__builtins__", "__loader__", "__cached__",
    "__class__", "__all__", "__path__",
})


def _extract_ast_target_names(node: ast.AST | None, out: set[str]) -> None:
    if node is None:
        return
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _extract_ast_target_names(elt, out)
    elif isinstance(node, ast.Starred):
        _extract_ast_target_names(node.value, out)


def _extract_pattern_names(pattern: ast.AST | None, out: set[str]) -> None:
    if pattern is None:
        return
    for sub in ast.walk(pattern):
        name = getattr(sub, "name", None)
        if isinstance(name, str):
            out.add(name)
        rest = getattr(sub, "rest", None)
        if isinstance(rest, str):
            out.add(rest)


def _collect_same_scope_bindings(stmts: list[ast.stmt]) -> set[str]:
    """Collect names bound in the current lexical scope without entering nested defs/classes."""
    bound: set[str] = set()
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    bound.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                _extract_ast_target_names(tgt, bound)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            _extract_ast_target_names(node.target, bound)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _extract_ast_target_names(node.target, bound)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                _extract_ast_target_names(item.optional_vars, bound)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
        elif (ta_cls := getattr(ast, "TypeAlias", None)) is not None and isinstance(node, ta_cls):
            _extract_ast_target_names(getattr(node, "name", None), bound)
        else:
            pass
        for attr in ("body", "orelse", "finalbody"):
            sub = getattr(node, attr, None)
            if isinstance(sub, list):
                stack.extend(sub)
        handlers = getattr(node, "handlers", None)
        if isinstance(handlers, list):
            stack.extend(handlers)
        cases = getattr(node, "cases", None)
        if isinstance(cases, list):
            for case in cases:
                _extract_pattern_names(getattr(case, "pattern", None), bound)
                c_body = getattr(case, "body", None)
                if isinstance(c_body, list):
                    stack.extend(c_body)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    for sub in ast.walk(child):
                        if isinstance(sub, ast.NamedExpr):
                            _extract_ast_target_names(sub.target, bound)
    return bound


class _PyUndefinedNameWalker(ast.NodeVisitor):
    """Detect Python Name Load nodes unbound in current or enclosing LEGB scopes."""

    def __init__(self, module_bindings: set[str], *, skip_annotations: bool) -> None:
        self._scopes: list[tuple[set[str], bool]] = [(set(_BUILTIN_SYMBOL_NAMES) | module_bindings, False)]
        self._skip_annotations = skip_annotations
        self.undefined: list[tuple[int, str]] = []

    def _is_bound(self, name: str) -> bool:
        if not self._scopes:
            return False
        if name in self._scopes[-1][0]:
            return True
        return any(name in names for names, is_cls in self._scopes[:-1] if not is_cls)

    def _push(self, names: set[str], *, is_class: bool = False) -> None:
        self._scopes.append((names, is_class))

    def _pop(self) -> None:
        self._scopes.pop()

    def _arg_names(self, args: ast.arguments) -> set[str]:
        names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
        if args.vararg:
            names.add(args.vararg.arg)
        if args.kwarg:
            names.add(args.kwarg.arg)
        return names

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load) and not self._is_bound(node.id):
            self.undefined.append((int(getattr(node, "lineno", 1)), node.id))

    def visit_TypeAlias(self, node: Any) -> None:
        names = {str(parameter.name) for parameter in node.type_params}
        self._push(names)
        self.visit(node.value)
        self._pop()

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if not self._skip_annotations:
            self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        tparams = {str(getattr(tp, "name", "")) for tp in getattr(node, "type_params", ()) if getattr(tp, "name", None)}
        if tparams:
            self._push(tparams)
        for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self.visit(dflt)
        if not self._skip_annotations:
            for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                if a.annotation is not None:
                    self.visit(a.annotation)
            if node.args.vararg and node.args.vararg.annotation is not None:
                self.visit(node.args.vararg.annotation)
            if node.args.kwarg and node.args.kwarg.annotation is not None:
                self.visit(node.args.kwarg.annotation)
            if node.returns is not None:
                self.visit(node.returns)
        local_names = _collect_same_scope_bindings(node.body) | self._arg_names(node.args)
        self._push(local_names)
        for stmt in node.body:
            self.visit(stmt)
        self._pop()
        if tparams:
            self._pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        tparams = {str(getattr(tp, "name", "")) for tp in getattr(node, "type_params", ()) if getattr(tp, "name", None)}
        if tparams:
            self._push(tparams)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        cls_names = _collect_same_scope_bindings(node.body)
        self._push(cls_names, is_class=True)
        for stmt in node.body:
            self.visit(stmt)
        self._pop()
        if tparams:
            self._pop()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self.visit(dflt)
        self._push(self._arg_names(node.args))
        self.visit(node.body)
        self._pop()

    def _visit_comprehension(self, generators: list[ast.comprehension], exprs: list[ast.AST]) -> None:
        if generators:
            self.visit(generators[0].iter)
        comp_names: set[str] = set()
        for gen in generators:
            _extract_ast_target_names(gen.target, comp_names)
        self._push(comp_names)
        for idx, gen in enumerate(generators):
            if idx > 0:
                self.visit(gen.iter)
            for cond in gen.ifs:
                self.visit(cond)
        for expr in exprs:
            self.visit(expr)
        self._pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, [node.key, node.value])


def _find_python_undefined_names(path: Path) -> list[tuple[int, str]]:
    """Find unbound loaded Python symbol names via AST lexical scope analysis."""
    if path.suffix.lower() != ".py":
        return []
    try:
        content = path.read_text(encoding="utf-8")
        tree = ast.parse(content)
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []
    if any(
        isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
        for n in ast.walk(tree)
    ):
        return []
    has_future_annotations = any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and any(a.name == "annotations" for a in stmt.names)
        for stmt in tree.body
    )
    walker = _PyUndefinedNameWalker(
        _collect_same_scope_bindings(tree.body),
        skip_annotations=has_future_annotations,
    )
    walker.visit(tree)
    dedup: list[tuple[int, str]] = []
    seen: set[str] = set()
    for lineno, name in walker.undefined:
        if name not in seen:
            seen.add(name)
            dedup.append((lineno, name))
            if len(dedup) >= 5:
                break
    return dedup


def _format_undefined_names_warning(rel_path: str, items: list[tuple[int, str]]) -> str:
    if not items:
        return ""
    joined = ", ".join(f"line {ln}: '{name}'" for ln, name in items)
    return (
        f" AST Undefined Symbol Alert: Undefined name(s) in '{rel_path}': {joined} "
        "(e.g. missing import). Fix before finishing."
    )


_SYNTAX_CHECKED_SUFFIXES = frozenset({".py", ".json", ".go", ".rs", ".ts", ".js", ".c", ".cpp", ".h"})


def _validate_source_syntax(path: Path) -> bool:
    """Validate source syntax across Python, JSON, and bracketed multi-language files."""
    suffix = path.suffix.lower()
    if suffix not in _SYNTAX_CHECKED_SUFFIXES:
        return True
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False

    if suffix == ".py":
        try:
            ast.parse(content)
            return True
        except SyntaxError:
            return False
    elif suffix == ".json":
        try:
            json.loads(content)
            return True
        except (ValueError, json.JSONDecodeError):
            return False
    return _check_balanced_brackets(content, language=suffix)



def evaluate_finish_nominal_actual_alignment(
    session: Any,
    action: Any,
) -> tuple[str, str] | None:
    """Scope alignment gate: catch premature finish when unmodified modules remain.

    Design Tension 2 guard: active only when remaining_turns >= 2 so the final turn still
    prefers finishing cleanly rather than leaving an unsubmitted partial edit.
    """
    remaining_turns = session.max_turns - (len(session.steps) + 1)
    total_assert = int(session._evidence_state.get("total", 0) or 0)
    passed_assert = int(session._evidence_state.get("passed", 0) or 0)
    verifier_ok = total_assert > 0 and passed_assert == total_assert
    if (
        remaining_turns < 2
        or getattr(session, "_nominal_alignment_warned", False)
        or verifier_ok
        or not session.require_modification
    ):
        return None

    mod_paths = _modified_paths_set(session)
    if not mod_paths:
        return None

    impl_files, _ = _collect_workspace_manifest_paths(session.workspace, impl_limit=48, test_limit=6)
    unmodified_impl = [p for p in impl_files if strip_relative_prefix(p) not in mod_paths]
    basename_counts = Counter(Path(p).name for p in impl_files)
    explanation = action.explanation or ""
    explanation_hits: list[str] = []
    if explanation.strip():
        sentences = [seg.strip() for seg in re.split(r"(?<=[.!?。\n])\s+|\n+", explanation) if seg.strip()]
        for rel in unmodified_impl:
            tokens = [rel]
            bname = Path(rel).name
            if bname != "__init__.py" and basename_counts[bname] == 1:
                tokens.append(bname)
            if any(
                not _UNMODIFIED_CONFIRM_RE.search(sent)
                and any(
                    re.search(rf"(?<![A-Za-z0-9_/.]){re.escape(tok)}(?![A-Za-z0-9_])", sent)
                    for tok in tokens
                )
                for sent in sentences
            ):
                explanation_hits.append(rel)

    contracts = _collect_test_contracts(session)
    pending_contracts = [
        f"{c['test_name']}->{pf}"
        for c in contracts
        for pf, _ in c["pending_targets"]
    ]
    contract_files = [
        pf
        for c in contracts
        for pf, _ in c["pending_targets"]
    ]
    conduction_ok = set(getattr(session, "_coupling_conduction_peers", ())) if (contracts and not contract_files) else set()

    last_mod_idx = max(
        (
            i
            for i, s in enumerate(session.steps)
            if s.action.action_type in {"patch", "write_file"} and s.observation.status == "ok"
        ),
        default=-1,
    )
    post_patch_unmod_reads: list[str] = []
    if last_mod_idx >= 0:
        post_patch_unmod_reads = [
            strip_relative_prefix(path)
            for s in session.steps[last_mod_idx + 1 :]
            if s.action.action_type == "read_file" and s.observation.status == "ok"
            for path in _observed_read_paths(s)
            if not is_any_test_path(path) and strip_relative_prefix(path) not in mod_paths
            and strip_relative_prefix(path) not in conduction_ok
        ]

    suspect_files = sorted(set(explanation_hits) | set(post_patch_unmod_reads) | set(contract_files))
    if not suspect_files:
        return None

    session._nominal_alignment_warned = True
    pending_note = f" Uncovered contracts: [{'; '.join(pending_contracts[:4])}]." if pending_contracts else ""
    return (
        "nominal_actual_alignment_mismatch",
        (
            f"Cannot finish (scope alignment check): modified files so far are [{', '.join(sorted(mod_paths))}], "
            f"while unmodified source file(s) [{', '.join(suspect_files)}] were referenced, newly inspected, "
            f"or remain covered by pending test contracts.{pending_note} Apply any remaining surgical 'patch' before submitting 'finish'."
        ),
    )


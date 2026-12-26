"""Large-repo symbol index and call-chain fault localization for SWE-bench workflows.

Given a failure trace, stack frames, or failing test assertion, this module:
1. Extracts failing symbol names and stack frames from traceback text;
2. Builds an AST-based symbol definition and import index of the workspace;
3. Traces the call chain from the failing test into the implementation codebase;
4. Identifies the true file(s) and line spans defining the target symbols;
5. Distinguishes immutable preset test paths from implementation source files.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import os
from pathlib import Path
import posixpath
import re
import stat
from typing import Any

from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.preset_tests import is_preset_test_path
from onecode.kernel.symbol_parsers import (
    GoSymbolScanner,
    MultiLangFrameParser,
    RustSymbolScanner,
    TypeScriptSymbolScanner,
)

_PY_EXTENSIONS = {".py", ".pyw"}
_GO_EXTENSIONS = {".go"}
_TS_EXTENSIONS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
_RS_EXTENSIONS = {".rs"}
_LANG_EXTENSIONS = _PY_EXTENSIONS | _GO_EXTENSIONS | _TS_EXTENSIONS | _RS_EXTENSIONS

_IGNORE_DIRS = {
    ".git", ".venv", "venv", ".tox", ".nox", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "build", "dist",
    "egg-info", ".eggs", ".onecode", "node_modules", "target", "vendor",
    ".cargo",
}


_TEST_HARNESS_SYMBOLS = {
    "test", "describe", "it", "expect", "suite", "setup", "teardown",
    "before", "after", "beforeeach", "aftereach", "assert",
}


def _is_test_symbol(name: str) -> bool:
    low = name.casefold()
    if low in _TEST_HARNESS_SYMBOLS:
        return True
    if name.startswith("test_") or name.startswith("Test") or name.startswith("Benchmark") or name.startswith("Fuzz"):
        return True
    return False


_FRAMEWORK_TEST_EXCLUDED_SEGMENTS = frozenset({"tests", "spec", "__tests__"})
_FRAMEWORK_TEST_EXCLUDED_FILES = frozenset({"test.py", "tests.py", "conftest.py"})
_MAX_FRAMEWORK_SUPPORT_BYTES = 512 * 1024


_FRAMEWORK_TESTCASE_BASES = frozenset({
    "TestCase",
    "SimpleTestCase",
    "TransactionTestCase",
    "LiveServerTestCase",
    "IsolatedAsyncioTestCase",
    "FunctionTestCase",
})


def _ast_contains_test_entrypoint(tree: ast.AST) -> bool:
    unittest_modules = {"unittest"}
    unittest_main_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "unittest":
                    unittest_modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "unittest":
            for alias in node.names:
                if alias.name == "main":
                    unittest_main_names.add(alias.asname or alias.name)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            return True
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                base_name = base.id if isinstance(base, ast.Name) else (base.attr if isinstance(base, ast.Attribute) else "")
                if base_name in _FRAMEWORK_TESTCASE_BASES:
                    return True
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in unittest_main_names:
                return True
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "main"
                and isinstance(func.value, ast.Name)
                and func.value.id in unittest_modules
            ):
                return True
    return False


def _is_framework_test_support_module(raw_path: str, workspace: Path) -> bool:
    """Return True only when a nested `<pkg>/test/<mod>.py` is proven library code."""
    rel = raw_path.replace("\\", "/").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/"):
        return False
    parts = rel.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        return False
    folded_parts = [part.casefold() for part in parts]
    if any(part in _FRAMEWORK_TEST_EXCLUDED_SEGMENTS for part in folded_parts):
        return False
    test_indices = [idx for idx, part in enumerate(folded_parts[:-1]) if part == "test"]
    if not test_indices or test_indices[0] < 1:
        return False
    base = folded_parts[-1]
    if not base.endswith(".py"):
        return False
    if (
        base in _FRAMEWORK_TEST_EXCLUDED_FILES
        or base.startswith("test_")
        or base.endswith("_test.py")
        or ".test." in base
        or ".spec." in base
    ):
        return False
    pkg_start = 1 if folded_parts[0] == "src" and len(parts) >= 4 and test_indices[0] >= 2 else 0
    try:
        root = workspace.resolve()
        tests_dir = root / "tests"
        if tests_dir.is_symlink() or not tests_dir.is_dir():
            return False
        cur = root
        for idx, part in enumerate(parts[:-1]):
            cur = cur / part
            if cur.is_symlink() or not cur.is_dir():
                return False
            if idx >= pkg_start:
                init_py = cur / "__init__.py"
                if init_py.is_symlink() or not init_py.is_file():
                    return False
                init_stat = init_py.stat(follow_symlinks=False)
                if not stat.S_ISREG(init_stat.st_mode):
                    return False
        target = PathGuard.resolve_target(root, rel)
        if target.is_symlink() or not target.is_file():
            return False
        with PathGuard.open_contained(target, root) as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_FRAMEWORK_SUPPORT_BYTES:
                return False
            raw = handle.read(_MAX_FRAMEWORK_SUPPORT_BYTES + 1)
        if len(raw) > _MAX_FRAMEWORK_SUPPORT_BYTES:
            return False
        tree = ast.parse(raw.decode("utf-8"), filename=rel)
    except (OSError, PathGuardError, UnicodeDecodeError, SyntaxError, ValueError):
        return False
    return not _ast_contains_test_entrypoint(tree)


def is_any_test_path(path: str, *, workspace: Path | None = None) -> bool:
    """Identifies test files across Python, Go, TypeScript/JavaScript, Rust, Ruby, etc."""
    if not isinstance(path, str) or not path.strip():
        return False
    norm = path.replace("\\", "/").casefold()
    if norm.endswith((".pyc", ".pyo", ".pyd")) or "/__pycache__/" in norm or norm.startswith("__pycache__/"):
        return False
    base = posixpath.basename(norm)
    if ".test." in base or ".spec." in base:
        return True
    if base.startswith("test_") and base.endswith((".py", ".pyw", ".rb")):
        return True
    if base.endswith(("_test.go", "_test.rs", "tests.rs", "_test.py", "_test.js", "_test.ts", "_spec.rb", "_test.rb")):
        return True
    if "/tests/" in norm or norm.startswith("tests/") or norm == "tests":
        return True
    if "/spec/" in norm or norm.startswith("spec/") or norm == "spec":
        return True
    if "/__tests__/" in norm or norm.startswith("__tests__/"):
        return True
    if norm.startswith("test/") or norm == "test":
        return True
    if is_preset_test_path(path):
        if workspace is not None and _is_framework_test_support_module(path, workspace):
            return False
        return True
    if "/test/" in norm:
        if workspace is not None and _is_framework_test_support_module(path, workspace):
            return False
        return True
    return False


def _read_go_module(workspace: Path) -> str:
    manifest = workspace / "go.mod"
    if not manifest.is_file():
        return ""
    try:
        lines = manifest.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        if line.startswith("module "):
            return line.split(None, 1)[1].strip().strip('"')
    return ""


def go_import_suffix(module_path: str, go_module: str) -> str:
    """Drop the go.mod module prefix so a full import path becomes a repo-relative package."""
    cleaned = module_path.strip().strip('"').strip("/")
    prefix = go_module.strip().strip('"').strip("/")
    if not cleaned or not prefix:
        return ""
    if cleaned == prefix:
        return ""
    marker = prefix + "/"
    if cleaned.startswith(marker):
        return cleaned[len(marker):]
    return ""


def _go_file_in_package(file_path: str, package: str) -> bool:
    normalized = file_path.removeprefix("src/")
    return normalized == package + ".go" or normalized.startswith(package + "/")


_DIFF_PATH_RE = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)


def files_touched_by_patch(diff: str) -> list[str]:
    paths: list[str] = []
    for match in _DIFF_PATH_RE.finditer(diff):
        path = match.group(1).strip()
        if path and path != "/dev/null":
            paths.append(path)
    return list(dict.fromkeys(paths))


def file_hit_rates(ranked_files: list[str], gold_files: list[str]) -> dict[str, bool]:
    gold = set(gold_files)
    return {
        "top1": bool(ranked_files[:1]) and ranked_files[0] in gold,
        "top5": any(path in gold for path in ranked_files[:5]),
    }


def aggregate_locator_hits(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Score ranked files against gold patch paths. Cases without a patch stay unscored."""
    top1_hits = 0
    top5_hits = 0
    scored = 0
    absent = 0
    for case in cases:
        patch = case.get("patch") or case.get("gold_patch") or ""
        gold = list(case.get("gold_files") or []) or files_touched_by_patch(str(patch))
        ranked = [str(path) for path in case.get("ranked_files") or []]
        if not gold:
            absent += 1
            continue
        scored += 1
        rates = file_hit_rates(ranked, gold)
        top1_hits += int(rates["top1"])
        top5_hits += int(rates["top5"])
    return {
        "case_count": len(cases),
        "scored_count": scored,
        "patches_absent": absent,
        "top1_hit_rate": None if scored == 0 else round(top1_hits / scored, 4),
        "top5_hit_rate": None if scored == 0 else round(top5_hits / scored, 4),
        "claims_mainstream_parity": False,
    }


_FRAME_RE = re.compile(
    r'File\s+["\'](?P<path>[^"\']+)["\'],\s+line\s+(?P<line>\d+)(?:,\s+in\s+(?P<func>[^\n]+))?'
)
_PYTEST_FRAME_RE = re.compile(
    r"^\s*(?P<path>[^:\s\n]+\.py):(?P<line>\d+):(?:\s+(?:in\s+)?(?P<func>[^\n]+))?"
)
_PYTEST_FAIL_RE = re.compile(
    r'(?:FAILED|ERROR)\s+(?P<path>[^:\s]+)(?:::)?(?P<test>[^\s]*)'
)
_ATTR_ERROR_RE = re.compile(
    r"AttributeError:\s+(?:type\s+object\s+)?['\"]?(?P<class>\w+)['\"]?\s+object\s+has\s+no\s+attribute\s+['\"](?P<attr>\w+)['\"]"
)
_TYPE_ERROR_RE = re.compile(
    r"TypeError:\s+(?P<func>\w+)\(\)\s+(?:missing|got|takes|takes\s+from)"
)
_NAME_ERROR_RE = re.compile(
    r"NameError:\s+name\s+['\"](?P<name>\w+)['\"]\s+is\s+not\s+defined"
)
_IMPORT_ERROR_RE = re.compile(
    r"(?:ImportError|ModuleNotFoundError):\s+(?:cannot\s+import\s+name\s+['\"](?P<symbol>\w+)['\"]|No\s+module\s+named\s+['\"](?P<mod>\w+)['\"])"
)


@dataclass(frozen=True)
class SymbolDef:
    """An AST-identified symbol definition in a workspace file."""
    name: str
    kind: str  # "function", "async_function", "class", "method"
    file_path: str  # relative POSIX path
    line_start: int
    line_end: int
    class_name: str | None = None
    docstring: str | None = None
    parameters: tuple[str, ...] = field(default_factory=tuple)
    bases: tuple[str, ...] = field(default_factory=tuple)

    @property
    def qualified_name(self) -> str:
        if self.class_name:
            return f"{self.class_name}.{self.name}"
        return self.name


@dataclass(frozen=True)
class ImportRef:
    """An imported module or symbol reference."""
    module: str
    symbol: str = ""
    alias: str = ""

    @property
    def target(self) -> str:
        if self.symbol:
            return f"{self.module}.{self.symbol}" if self.module else self.symbol
        return self.module

    def __str__(self) -> str:
        return self.target

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return self.target == other or self.module == other
        return super().__eq__(other)


@dataclass(frozen=True)
class StackFrame:
    """A single execution frame parsed from a traceback."""
    file_path: str
    line: int
    function_name: str
    code_snippet: str | None = None


@dataclass(frozen=True)
class FaultLocation:
    """A ranked candidate localization for patching."""
    file_path: str
    symbol_name: str
    symbol_kind: str
    line_start: int
    line_end: int
    confidence: float  # 0.0 to 1.0
    call_chain: tuple[str, ...]
    is_test_file: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "symbol_name": self.symbol_name,
            "symbol_kind": self.symbol_kind,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "confidence": round(self.confidence, 4),
            "call_chain": list(self.call_chain),
            "is_test_file": self.is_test_file,
            "reason": self.reason,
        }


class WorkspaceSymbolIndex:
    """AST-driven index of classes, functions, methods, and import relations."""

    def __init__(
        self,
        workspace: Path,
        *,
        max_files: int = 1_500,
        max_file_bytes: int = 512 * 1024,
    ) -> None:
        self.workspace = workspace.resolve()
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.truncated = False
        self._pinned_files: set[str] = set()
        self.symbols_by_name: dict[str, list[SymbolDef]] = {}
        self.symbols_by_file: dict[str, list[SymbolDef]] = {}
        self.imports_by_file: dict[str, dict[str, ImportRef]] = {}
        self.callers_by_name: dict[str, list[tuple[str, str]]] = {}
        self.callees_by_symbol: dict[tuple[str, str], list[str]] = {}
        self.bases_by_class: dict[tuple[str, str], tuple[str, ...]] = {}
        self.subclasses_by_base: dict[str, list[tuple[str, str]]] = {}
        self.go_module_path = _read_go_module(workspace)
        self.scanned_files_count = 0
        self._mtimes: dict[str, int] = {}
        self._build_index()

    def _should_skip_dir(self, dir_name: str) -> bool:
        return dir_name in _IGNORE_DIRS or dir_name.endswith(".egg-info")

    def _collect_source_files(self) -> list[Path]:
        non_test: list[Path] = []
        tests: list[Path] = []
        pinned: list[Path] = []
        for root, dirs, filenames in os.walk(self.workspace):
            dirs[:] = sorted(d for d in dirs if not self._should_skip_dir(d))
            for fn in sorted(filenames):
                ext = posixpath.splitext(fn)[1].casefold()
                if ext not in _LANG_EXTENSIONS:
                    continue
                candidate = Path(root) / fn
                if candidate.is_symlink():
                    continue
                try:
                    rel = candidate.relative_to(self.workspace).as_posix()
                except ValueError:
                    continue
                if rel in self._pinned_files:
                    pinned.append(candidate)
                elif is_any_test_path(rel, workspace=self.workspace):
                    tests.append(candidate)
                else:
                    non_test.append(candidate)
        ordered = [*pinned, *non_test, *tests]
        if len(ordered) > self.max_files:
            self.truncated = True
            keep = max(self.max_files, len(pinned))
            return ordered[:keep]
        self.truncated = False
        return ordered

    def index_file(self, rel_path: str) -> None:
        """Index a single workspace-relative file on demand (even if initial scan truncated)."""
        norm = rel_path.replace("\\", "/").strip().removeprefix("./")
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            return
        try:
            candidate = PathGuard.resolve_read_target(self.workspace, norm)
        except PathGuardError:
            return
        if candidate.is_symlink() or not candidate.is_file():
            return
        ext = posixpath.splitext(candidate.name)[1].casefold()
        if ext not in _LANG_EXTENSIONS:
            return
        try:
            st = candidate.stat()
            if st.st_size > self.max_file_bytes:
                return
            canonical = candidate.relative_to(self.workspace).as_posix()
        except (OSError, ValueError):
            return
        self._pinned_files.add(canonical)
        if self._mtimes.get(canonical) == st.st_mtime_ns:
            return
        if canonical in self._mtimes or canonical in self.symbols_by_file:
            self._drop_file(canonical)
        self._parse_file(candidate)
        self._mtimes[canonical] = st.st_mtime_ns
        self.scanned_files_count = len(self.symbols_by_file)

    def _parse_file(self, file_path: Path) -> None:
        try:
            rel_path = file_path.relative_to(self.workspace).as_posix()
        except ValueError:
            return
        if PathGuard.is_sensitive_read_path(Path(rel_path)):
            return

        try:
            if file_path.stat().st_size > self.max_file_bytes:
                return
            content = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return

        ext = posixpath.splitext(file_path.name)[1].casefold()
        if ext in _PY_EXTENSIONS:
            self._parse_python_content(content, rel_path)
        elif ext in _GO_EXTENSIONS:
            raw_symbols, raw_imports = GoSymbolScanner.scan(content, rel_path)
            self._register_scanned(raw_symbols, raw_imports, rel_path)
        elif ext in _TS_EXTENSIONS:
            raw_symbols, raw_imports = TypeScriptSymbolScanner.scan(content, rel_path)
            self._register_scanned(raw_symbols, raw_imports, rel_path)
        elif ext in _RS_EXTENSIONS:
            raw_symbols, raw_imports = RustSymbolScanner.scan(content, rel_path)
            self._register_scanned(raw_symbols, raw_imports, rel_path)

    def _parse_python_content(self, content: str, rel_path: str) -> None:
        try:
            tree = ast.parse(content, filename=rel_path)
        except (SyntaxError, ValueError):
            return

        file_symbols: list[SymbolDef] = []
        file_imports: dict[str, ImportRef] = {}

        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self._index_import(node, file_imports, rel_path=rel_path)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sym = self._make_func_symbol(node, rel_path)
                file_symbols.append(sym)
                self.symbols_by_name.setdefault(sym.name, []).append(sym)
                self._record_call_edges(node, rel_path, sym.name)
            elif isinstance(node, ast.ClassDef):
                bases = _extract_class_bases(node)
                cls_sym = SymbolDef(
                    name=node.name,
                    kind="class",
                    file_path=rel_path,
                    line_start=node.lineno,
                    line_end=getattr(node, "end_lineno", node.lineno),
                    docstring=ast.get_docstring(node),
                    bases=bases,
                )
                file_symbols.append(cls_sym)
                self.symbols_by_name.setdefault(cls_sym.name, []).append(cls_sym)
                if bases:
                    self.bases_by_class[(rel_path, node.name)] = bases
                    for base_name in bases:
                        subs = self.subclasses_by_base.setdefault(base_name, [])
                        if (rel_path, node.name) not in subs:
                            subs.append((rel_path, node.name))

                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        method_sym = self._make_func_symbol(item, rel_path, class_name=node.name)
                        file_symbols.append(method_sym)
                        self.symbols_by_name.setdefault(method_sym.name, []).append(method_sym)
                        self.symbols_by_name.setdefault(f"{node.name}.{item.name}", []).append(method_sym)
                        self._record_call_edges(
                            item,
                            rel_path,
                            method_sym.name,
                            qualified_name=method_sym.qualified_name,
                        )

        self.symbols_by_file[rel_path] = file_symbols
        self.imports_by_file[rel_path] = file_imports

    def _register_scanned(
        self,
        raw_symbols: list[dict[str, Any]],
        raw_imports: dict[str, Any],
        rel_path: str,
    ) -> None:
        file_symbols: list[SymbolDef] = []
        file_imports: dict[str, ImportRef] = {}
        for s in raw_symbols:
            sym = SymbolDef(
                name=s["name"],
                kind=s["kind"],
                file_path=s["file_path"],
                line_start=s["line_start"],
                line_end=s["line_end"],
                class_name=s.get("class_name"),
            )
            file_symbols.append(sym)
            self.symbols_by_name.setdefault(sym.name, []).append(sym)
            if sym.class_name:
                self.symbols_by_name.setdefault(f"{sym.class_name}.{sym.name}", []).append(sym)
        for alias, imp in raw_imports.items():
            file_imports[alias] = ImportRef(
                module=imp["module"],
                symbol=imp.get("symbol", ""),
                alias=imp.get("alias", alias),
            )
        self.symbols_by_file[rel_path] = file_symbols
        self.imports_by_file[rel_path] = file_imports

    def _index_import(
        self,
        node: ast.Import | ast.ImportFrom,
        target_dict: dict[str, ImportRef],
        rel_path: str = "",
    ) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name
                target_dict[name] = ImportRef(module=alias.name, alias=name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level and node.level > 0 and rel_path:
                pkg_parts = Path(rel_path).parent.parts
                cut = node.level - 1
                base_parts = pkg_parts[: len(pkg_parts) - cut] if cut < len(pkg_parts) else ()
                prefix = ".".join(base_parts)
                mod = f"{prefix}.{mod}" if (prefix and mod) else (prefix or mod)
            for alias in node.names:
                name = alias.asname or alias.name
                target_dict[name] = ImportRef(module=mod, symbol=alias.name, alias=name)

    def _record_call_edges(
        self,
        node: ast.AST,
        rel_path: str,
        caller_name: str,
        *,
        qualified_name: str | None = None,
    ) -> None:
        callees: list[str] = []
        edge_caller = qualified_name or caller_name
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            func = child.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            if not name or name == caller_name or name == edge_caller or _is_test_symbol(name):
                continue
            callees.append(name)
            callers = self.callers_by_name.setdefault(name, [])
            edge = (rel_path, caller_name)
            if edge not in callers:
                callers.append(edge)
        if callees:
            unique_callees = list(dict.fromkeys(callees))
            existing = self.callees_by_symbol.get((rel_path, caller_name), [])
            self.callees_by_symbol[(rel_path, caller_name)] = list(dict.fromkeys([*existing, *unique_callees]))
            if qualified_name and qualified_name != caller_name:
                self.callees_by_symbol[(rel_path, qualified_name)] = unique_callees

    def _make_func_symbol(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        rel_path: str,
        class_name: str | None = None,
    ) -> SymbolDef:
        kind = "method" if class_name else ("async_function" if isinstance(node, ast.AsyncFunctionDef) else "function")
        params = tuple(arg.arg for arg in node.args.args)
        return SymbolDef(
            name=node.name,
            kind=kind,
            file_path=rel_path,
            line_start=node.lineno,
            line_end=getattr(node, "end_lineno", node.lineno),
            class_name=class_name,
            docstring=ast.get_docstring(node),
            parameters=params,
        )

    def resolve_import_file(
        self,
        imp: ImportRef,
        *,
        importing_file: str = "",
        max_depth: int = 3,
    ) -> str | None:
        """Resolves an ImportRef into a relative file path in the workspace."""
        candidates: list[str] = []
        mod = imp.module
        sym = imp.symbol

        is_relative_import = mod in {".", ".."} or mod.startswith(("./", "../"))
        mod_clean = mod.strip("/").strip('"')
        base_mod = posixpath.basename(mod_clean)
        if is_relative_import:
            # Relative imports have one base: the importing directory.
            # Never turn an escaping or missing relative import into a root guess.
            if not importing_file:
                return None
            rel_target = posixpath.normpath(posixpath.join(posixpath.dirname(importing_file), mod))
            if rel_target == ".." or rel_target.startswith("../") or posixpath.isabs(rel_target):
                return None
            if importing_file.endswith(".go"):
                expanded = [candidate for candidate in self.symbols_by_file
                            if candidate.endswith(".go")
                            and (posixpath.dirname(candidate) or ".") == rel_target]
            else:
                expanded = [posixpath.normpath(rel_target + ext)
                            for ext in (".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js")]
        else:
            # 1. Python candidates
            if sym:
                candidates.append(f"{mod}.{sym}".replace(".", "/") + ".py")
            candidates.append(mod.replace(".", "/") + ".py")
            if sym:
                candidates.append(f"{mod}.{sym}".replace(".", "/") + "/__init__.py")
            candidates.append(mod.replace(".", "/") + "/__init__.py")

            # 2. Go candidates
            candidates.append(f"{mod_clean}.go")
            candidates.append(f"{mod_clean}/main.go")

            # 3. TS / JS candidates
            for ext in (".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js"):
                candidates.append(mod + ext)

            # 4. Rust candidates
            rs_mod = mod.replace("::", "/").lstrip("/")
            candidates.append(f"{rs_mod}.rs")
            candidates.append(f"{rs_mod}/mod.rs")

            # Also consider src/ prefix and stripping leading components
            expanded = []
            for cand in candidates:
                expanded.append(cand)
                if not cand.startswith("src/"):
                    expanded.append(f"src/{cand}")
                elif cand.startswith("src/"):
                    expanded.append(cand[4:])

        found_path: str | None = None
        for cand in expanded:
            if cand in self.symbols_by_file:
                found_path = cand
                break

        # Go module path: strip the go.mod module prefix before any basename guess.
        if not found_path and not is_relative_import:
            suffix = go_import_suffix(mod_clean, self.go_module_path)
            if suffix:
                for candidate in self.symbols_by_file:
                    if candidate.endswith(".go") and _go_file_in_package(candidate, suffix):
                        found_path = candidate
                        break

        # Fallback for Go: package folder match
        if not found_path and base_mod and not is_relative_import:
            for f in self.symbols_by_file:
                if f.endswith(".go") and (f"/{base_mod}/" in f"/{f}" or f.startswith(f"{base_mod}/")):
                    found_path = f
                    break

        if not found_path:
            return None

        # If found file does not define the symbol, check for re-exports
        if imp.symbol and max_depth > 0:
            sym_defs = [s.name for s in self.symbols_by_file.get(found_path, [])]
            if imp.symbol not in sym_defs and found_path in self.imports_by_file:
                reexport = self.imports_by_file[found_path].get(imp.symbol)
                if reexport:
                    deeper = self.resolve_import_file(reexport, importing_file=found_path, max_depth=max_depth - 1)
                    if deeper:
                        return deeper

        return found_path

    def _drop_file(self, rel_path: str) -> None:
        """Remove symbols and call edges produced by one indexed file."""
        for sym in self.symbols_by_file.get(rel_path, []):
            keys = [sym.name]
            if sym.class_name:
                keys.append(f"{sym.class_name}.{sym.name}")
            for key in keys:
                bucket = self.symbols_by_name.get(key)
                if not bucket:
                    continue
                kept = [item for item in bucket if item is not sym]
                if kept:
                    self.symbols_by_name[key] = kept
                else:
                    del self.symbols_by_name[key]
        self.symbols_by_file.pop(rel_path, None)
        self.imports_by_file.pop(rel_path, None)
        self._mtimes.pop(rel_path, None)
        empty_callers: list[str] = []
        for name, edges in self.callers_by_name.items():
            kept_edges = [edge for edge in edges if edge[0] != rel_path]
            if kept_edges:
                self.callers_by_name[name] = kept_edges
            else:
                empty_callers.append(name)
        for name in empty_callers:
            del self.callers_by_name[name]
        stale_callee_keys = [k for k in self.callees_by_symbol if k[0] == rel_path]
        for callee_key in stale_callee_keys:
            del self.callees_by_symbol[callee_key]
        stale_base_keys = [k for k in self.bases_by_class if k[0] == rel_path]
        for base_key in stale_base_keys:
            del self.bases_by_class[base_key]
        empty_subclasses: list[str] = []
        for base_name, subs in self.subclasses_by_base.items():
            kept_subs = [item for item in subs if item[0] != rel_path]
            if kept_subs:
                self.subclasses_by_base[base_name] = kept_subs
            else:
                empty_subclasses.append(base_name)
        for base_name in empty_subclasses:
            del self.subclasses_by_base[base_name]

    def refresh(self) -> None:
        """Reparse files whose mtime changed and drop files that disappeared."""
        current: dict[str, tuple[Path, int]] = {}
        for src_file in self._collect_source_files():
            try:
                rel_path = src_file.relative_to(self.workspace).as_posix()
                mtime = src_file.stat().st_mtime_ns
            except (OSError, ValueError):
                continue
            current[rel_path] = (src_file, mtime)
        for rel_path in [rel_path for rel_path in self._mtimes if rel_path not in current]:
            self._drop_file(rel_path)
        for rel_path, (src_file, mtime) in current.items():
            if self._mtimes.get(rel_path) == mtime:
                continue
            if rel_path in self._mtimes or rel_path in self.symbols_by_file:
                self._drop_file(rel_path)
            self._parse_file(src_file)
            self._mtimes[rel_path] = mtime
        self.scanned_files_count = len(self.symbols_by_file)

    def resolve_mro_bases(self, class_name: str, *, max_depth: int = 6) -> list[SymbolDef]:
        """Traverse inherited base classes in BFS MRO order, cycle-safe."""
        ancestors: list[SymbolDef] = []
        visited_classes: set[str] = {class_name}
        seen_defs: set[tuple[str, str, int]] = set()
        queue: list[tuple[str, int]] = [(class_name, 0)]
        while queue:
            cur_name, depth = queue.pop(0)
            if depth >= max_depth:
                continue
            direct_bases: list[str] = []
            for sym in self.symbols_by_name.get(cur_name, []):
                if sym.kind == "class":
                    direct_bases.extend(sym.bases)
            for (rel_path, cname), bases in self.bases_by_class.items():
                if cname == cur_name:
                    direct_bases.extend(bases)
            for base_name in dict.fromkeys(direct_bases):
                for base_sym in self.symbols_by_name.get(base_name, []):
                    if base_sym.kind != "class":
                        continue
                    key = (base_sym.file_path, base_sym.name, base_sym.line_start)
                    if key not in seen_defs:
                        seen_defs.add(key)
                        ancestors.append(base_sym)
                if base_name not in visited_classes:
                    visited_classes.add(base_name)
                    queue.append((base_name, depth + 1))
        return ancestors

    def query_symbol_graph(self, symbol_name: str, *, max_hops: int = 2) -> dict[str, Any]:
        """Return definitions, MRO inheritance, callers, and 1-2 hop callees for a symbol."""
        return _build_symbol_graph(self, symbol_name, max_hops=max_hops)

    def _build_index(self) -> None:
        self.refresh()


class SymbolLocator:
    """Parses failures, traverses symbols, and localizes fault implementation files."""

    def __init__(self, workspace: Path, index: WorkspaceSymbolIndex | None = None) -> None:
        self.workspace = workspace.resolve()
        self.index = index or WorkspaceSymbolIndex(self.workspace)

    def parse_stack_frames(self, text: str) -> list[StackFrame]:
        frames: list[StackFrame] = []
        seen: set[tuple[str, int]] = set()

        for ml_item in MultiLangFrameParser.parse_frames(text):
            norm = self._normalize_frame_path(ml_item["file_path"])
            key = (norm, ml_item["line"])
            if key not in seen:
                seen.add(key)
                frames.append(StackFrame(file_path=norm, line=ml_item["line"], function_name=ml_item["function_name"]))

        for line in text.splitlines():
            match = _FRAME_RE.search(line)
            if match:
                raw_path = match.group("path")
                line_no = int(match.group("line"))
                func = (match.group("func") or "").strip()
                norm = self._normalize_frame_path(raw_path)
                key = (norm, line_no)
                if key not in seen:
                    seen.add(key)
                    frames.append(StackFrame(file_path=norm, line=line_no, function_name=func))
            else:
                pytest_match = _PYTEST_FRAME_RE.search(line)
                if pytest_match:
                    raw_path = pytest_match.group("path")
                    line_no = int(pytest_match.group("line"))
                    raw_func = (pytest_match.group("func") or "").strip()
                    func = "" if (raw_func.endswith("Error") or raw_func.endswith("Exception")) else raw_func
                    norm = self._normalize_frame_path(raw_path)
                    key = (norm, line_no)
                    if key not in seen:
                        seen.add(key)
                        frames.append(StackFrame(file_path=norm, line=line_no, function_name=func))
        return frames

    def _normalize_frame_path(self, raw_path: str) -> str:
        p = raw_path.replace("\\", "/").strip()
        try:
            resolved = Path(p).resolve()
            return resolved.relative_to(self.workspace).as_posix()
        except (ValueError, OSError):
            pass
        if p.startswith("/workspace/"):
            return posixpath.normpath(p.removeprefix("/workspace/"))
        parts = [seg for seg in p.split("/") if seg]
        for idx, part in enumerate(parts):
            if part in {"src", "lib", "tests", "app"}:
                candidate = posixpath.normpath("/".join(parts[idx:]))
                if candidate and not candidate.startswith("..") and (self.workspace / candidate).exists():
                    return candidate
        return posixpath.normpath(p)

    def extract_failing_symbols(self, text: str) -> list[str]:
        names: list[str] = []
        for match in _ATTR_ERROR_RE.finditer(text):
            names.append(match.group("attr"))
            names.append(f"{match.group('class')}.{match.group('attr')}")
            names.append(match.group("class"))
        for match in _TYPE_ERROR_RE.finditer(text):
            names.append(match.group("func"))
        for match in _NAME_ERROR_RE.finditer(text):
            names.append(match.group("name"))
        for match in _IMPORT_ERROR_RE.finditer(text):
            if match.group("symbol"):
                names.append(match.group("symbol"))
            if match.group("mod"):
                names.append(match.group("mod"))
        for match in _PYTEST_FAIL_RE.finditer(text):
            test_target = match.group("test")
            if test_target:
                for sub in test_target.split("::"):
                    if sub.startswith("test_") and len(sub) > 5:
                        names.append(sub[5:])
                    elif sub:
                        names.append(sub)

        # Frame function names
        for match in _FRAME_RE.finditer(text):
            func = (match.group("func") or "").strip()
            if func and func != "<module>" and not _is_test_symbol(func):
                names.append(func)

        # Quoted tokens
        quoted = re.findall(r"[`'\"]([a-zA-Z_]\w+(?:\.\w+)?)['\"`]", text)
        names.extend(quoted)

        # Any identifier in failure text matching a known workspace symbol
        tokens = set(re.findall(r"\b[a-zA-Z_]\w+\b", text))
        for token in tokens:
            if token in self.index.symbols_by_name and not _is_test_symbol(token):
                names.append(token)

        # Deduplicate preserving order
        seen: set[str] = set()
        result: list[str] = []
        for n in names:
            if n not in seen and len(n) > 1 and not _is_test_symbol(n):
                seen.add(n)
                result.append(n)
        return result

    def _extract_tokens_from_test_scope(self, frames: list[StackFrame]) -> list[str]:
        """Extract code tokens from the test function body containing the failure line."""
        tokens: list[str] = []
        for frame in frames:
            if not is_any_test_path(frame.file_path, workspace=self.workspace):
                continue
            test_file = self.workspace / frame.file_path
            if not test_file.is_file():
                continue
            enclosing = [
                s for s in self.index.symbols_by_file.get(frame.file_path, [])
                if s.line_start <= frame.line <= s.line_end
            ]
            if not enclosing:
                continue
            enclosing.sort(key=lambda s: s.line_end - s.line_start)
            target_sym = enclosing[0]
            try:
                lines = test_file.read_text(encoding="utf-8").splitlines()
                start = max(0, target_sym.line_start - 1)
                end = min(len(lines), target_sym.line_end)
                scope_text = "\n".join(lines[start:end])
                for word in re.findall(r"\b[a-zA-Z_]\w+\b", scope_text):
                    if word in self.index.symbols_by_name and not _is_test_symbol(word):
                        tokens.append(word)
            except OSError:
                pass
        return tokens

    def locate_fault(
        self,
        failure_text: str,
        *,
        max_candidates: int = 5,
        test_file_hint: str | None = None,
    ) -> list[FaultLocation]:
        frames = self.parse_stack_frames(failure_text)
        for frame in frames:
            if (self.workspace / frame.file_path).is_file():
                self.index.index_file(frame.file_path)
        candidate_symbols = self.extract_failing_symbols(failure_text)
        for tok in self._extract_tokens_from_test_scope(frames):
            if tok not in candidate_symbols:
                candidate_symbols.append(tok)

        candidates: list[FaultLocation] = []
        seen_keys: set[tuple[str, str, int]] = set()

        # Step 1: Traverse stack frames from bottom (closest to failure) to top
        for frame_idx, frame in enumerate(reversed(frames)):
            is_test = is_any_test_path(frame.file_path, workspace=self.workspace)
            depth_weight = 1.0 - (frame_idx * 0.15)
            depth_weight = max(depth_weight, 0.4)

            # Look up symbols in frame file, sorted by specificity (narrowest span first)
            file_symbols = self.index.symbols_by_file.get(frame.file_path, [])
            matching = [s for s in file_symbols if s.line_start <= frame.line <= s.line_end]
            matching.sort(key=lambda s: (s.line_end - s.line_start, 0 if s.kind in {"method", "function"} else 1))

            for sym in matching:
                key = (sym.file_path, sym.name, sym.line_start)
                if key not in seen_keys:
                    seen_keys.add(key)
                    kind_bonus = 0.05 if sym.kind in {"method", "function", "async_function"} else 0.0
                    score = min(depth_weight * (0.3 if is_test else 1.0) + kind_bonus, 1.0)
                    candidates.append(
                        FaultLocation(
                            file_path=sym.file_path,
                            symbol_name=sym.qualified_name,
                            symbol_kind=sym.kind,
                            line_start=sym.line_start,
                            line_end=sym.line_end,
                            confidence=score,
                            call_chain=(frame.file_path, frame.function_name, sym.name),
                            is_test_file=is_test,
                            reason=f"Stack frame match at line {frame.line}",
                        )
                    )

        # Step 2: Call-chain import resolution from test file hint
        test_path = test_file_hint
        if not test_path and frames:
            for f in frames:
                if is_any_test_path(f.file_path, workspace=self.workspace):
                    test_path = f.file_path
                    break

        if not test_path:
            for match in _PYTEST_FAIL_RE.finditer(failure_text):
                p = match.group("path")
                if p and is_any_test_path(p, workspace=self.workspace):
                    test_path = p
                    break

        if test_path and test_path in self.index.imports_by_file:
            test_imports = self.index.imports_by_file[test_path]
            for local_alias, imp_ref in test_imports.items():
                target_file = self.index.resolve_import_file(imp_ref, importing_file=test_path)
                if not target_file:
                    continue

                for sym in self.index.symbols_by_file.get(target_file, []):
                    # Check if symbol matches failing candidates, imported symbol, or alias
                    matches_candidate = sym.name in candidate_symbols or sym.qualified_name in candidate_symbols
                    matches_import = sym.name == imp_ref.symbol or sym.name == local_alias
                    if matches_candidate or matches_import:
                        key = (sym.file_path, sym.name, sym.line_start)
                        if key not in seen_keys:
                            seen_keys.add(key)
                            conf = 0.92 if matches_candidate else 0.40
                            candidates.append(
                                FaultLocation(
                                    file_path=sym.file_path,
                                    symbol_name=sym.qualified_name,
                                    symbol_kind=sym.kind,
                                    line_start=sym.line_start,
                                    line_end=sym.line_end,
                                    confidence=conf,
                                    call_chain=(test_path, local_alias, target_file, sym.name),
                                    is_test_file=False,
                                    reason=f"Direct import reference from test '{test_path}'" + (" (symbol in failure context)" if matches_candidate else ""),
                                )
                            )

        # Step 3: AST lookup for explicitly failed symbols across workspace
        for sym_name in candidate_symbols:
            defs = self.index.symbols_by_name.get(sym_name, [])
            for sym in defs:
                is_test = is_any_test_path(sym.file_path, workspace=self.workspace)
                key = (sym.file_path, sym.name, sym.line_start)
                if key not in seen_keys:
                    seen_keys.add(key)
                    base_score = 0.25 if is_test else 0.85
                    candidates.append(
                        FaultLocation(
                            file_path=sym.file_path,
                            symbol_name=sym.qualified_name,
                            symbol_kind=sym.kind,
                            line_start=sym.line_start,
                            line_end=sym.line_end,
                            confidence=base_score,
                            call_chain=(sym_name, sym.qualified_name),
                            is_test_file=is_test,
                            reason=f"Explicit symbol definition match for '{sym_name}'",
                        )
                    )

        self._add_python_call_edges(candidates, seen_keys, candidate_symbols=candidate_symbols)

        # Sort: Non-test files first, then by confidence descending
        candidates.sort(key=lambda loc: (loc.is_test_file, -loc.confidence))
        return candidates[:max_candidates]

    def _add_python_call_edges(
        self,
        candidates: list[FaultLocation],
        seen_keys: set[tuple[str, str, int]],
        *,
        candidate_symbols: list[str] | None = None,
    ) -> None:
        """Follow 1-2 hop call edges and MRO inheritance chains into implementation symbols."""
        _expand_call_and_inheritance_edges(
            self.index,
            candidates,
            seen_keys,
            candidate_symbols=candidate_symbols,
        )


def _extract_class_bases(node: ast.ClassDef) -> tuple[str, ...]:
    bases: list[str] = []
    for base in node.bases:
        target: ast.AST = base.value if isinstance(base, ast.Subscript) else base
        name = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else ""
        if name and name != "object" and name not in bases:
            bases.append(name)
    return tuple(bases)


def _callees_for_symbol(index: WorkspaceSymbolIndex, sym: SymbolDef) -> list[str]:
    qualified = index.callees_by_symbol.get((sym.file_path, sym.qualified_name))
    if qualified:
        return list(qualified)
    if sym.kind == "class":
        class_callees: list[str] = []
        for member in index.symbols_by_file.get(sym.file_path, []):
            if member.class_name == sym.name:
                class_callees.extend(index.callees_by_symbol.get((sym.file_path, member.qualified_name), []))
        if class_callees:
            return list(dict.fromkeys(class_callees))
    return list(index.callees_by_symbol.get((sym.file_path, sym.name), []))


def _build_symbol_graph(
    index: WorkspaceSymbolIndex,
    symbol_name: str,
    *,
    max_hops: int = 2,
) -> dict[str, Any]:
    raw_defs = list(index.symbols_by_name.get(symbol_name, []))
    if not raw_defs:
        for key, defs in index.symbols_by_name.items():
            if key.endswith(f".{symbol_name}") or key.casefold() == symbol_name.casefold():
                raw_defs.extend(defs)
    definitions: list[SymbolDef] = []
    seen_def_keys: set[tuple[str, str, int]] = set()
    for sym in raw_defs:
        dkey = (sym.file_path, sym.qualified_name, sym.line_start)
        if dkey not in seen_def_keys:
            seen_def_keys.add(dkey)
            definitions.append(sym)

    inherited_definitions: list[SymbolDef] = []
    class_targets: list[str] = [d.name for d in definitions if d.kind == "class"]
    for d in definitions:
        if d.class_name and d.class_name not in class_targets:
            class_targets.append(d.class_name)
    if "." in symbol_name:
        cls_part, method_part = symbol_name.rsplit(".", 1)
        if cls_part not in class_targets:
            class_targets.append(cls_part)
        for base_sym in index.resolve_mro_bases(cls_part):
            for inh_sym in index.symbols_by_name.get(f"{base_sym.name}.{method_part}", []):
                dkey = (inh_sym.file_path, inh_sym.qualified_name, inh_sym.line_start)
                if dkey not in seen_def_keys:
                    seen_def_keys.add(dkey)
                    inherited_definitions.append(inh_sym)

    bases: list[SymbolDef] = []
    seen_base_keys: set[tuple[str, str, int]] = set()
    for cname in class_targets:
        for base_sym in index.resolve_mro_bases(cname):
            bkey = (base_sym.file_path, base_sym.name, base_sym.line_start)
            if bkey not in seen_base_keys:
                seen_base_keys.add(bkey)
                bases.append(base_sym)

    subclasses: list[tuple[str, str]] = []
    for sub_target in dict.fromkeys([*class_targets, symbol_name]):
        for edge in index.subclasses_by_base.get(sub_target, []):
            if edge not in subclasses:
                subclasses.append(edge)

    short_name = symbol_name.rsplit(".", 1)[-1]
    caller_edges = list(index.callers_by_name.get(symbol_name, []))
    if short_name != symbol_name:
        caller_edges.extend(index.callers_by_name.get(short_name, []))
    callers = list(dict.fromkeys(caller_edges))

    callees: list[str] = []
    for sym in [*definitions, *inherited_definitions]:
        for callee in _callees_for_symbol(index, sym):
            if callee not in callees:
                callees.append(callee)

    callees_2hop: list[tuple[str, str, str]] = []
    if max_hops >= 2:
        for hop1 in callees:
            for sym1 in index.symbols_by_name.get(hop1, []):
                if is_any_test_path(sym1.file_path, workspace=index.workspace):
                    continue
                for hop2 in _callees_for_symbol(index, sym1):
                    for sym2 in index.symbols_by_name.get(hop2, []):
                        if is_any_test_path(sym2.file_path, workspace=index.workspace):
                            continue
                        edge2 = (hop1, sym2.file_path, hop2)
                        if edge2 not in callees_2hop:
                            callees_2hop.append(edge2)

    return {
        "symbol": symbol_name,
        "definitions": definitions,
        "inherited_definitions": inherited_definitions,
        "bases": bases,
        "subclasses": subclasses,
        "callers": callers,
        "call_graph_scope": "Python AST only; other languages provide definitions and imports",
        "callees": callees,
        "callees_2hop": callees_2hop,
    }


def _expand_call_and_inheritance_edges(
    index: WorkspaceSymbolIndex,
    candidates: list[FaultLocation],
    seen_keys: set[tuple[str, str, int]],
    *,
    candidate_symbols: list[str] | None = None,
) -> None:
    initial = [loc for loc in candidates if not loc.is_test_file]
    hop1_nodes: list[tuple[str, SymbolDef, str, str]] = []

    for location in initial:
        caller_name = location.symbol_name.rsplit(".", 1)[-1]
        hop1_callees = list(index.callees_by_symbol.get((location.file_path, location.symbol_name), []))
        if not hop1_callees:
            hop1_callees = list(index.callees_by_symbol.get((location.file_path, caller_name), []))
        for callee in hop1_callees:
            for sym in index.symbols_by_name.get(callee, []):
                if is_any_test_path(sym.file_path, workspace=index.workspace):
                    continue
                hop1_nodes.append((callee, sym, location.file_path, caller_name))
                key = (sym.file_path, sym.name, sym.line_start)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                candidates.append(
                    FaultLocation(
                        file_path=sym.file_path,
                        symbol_name=sym.qualified_name,
                        symbol_kind=sym.kind,
                        line_start=sym.line_start,
                        line_end=sym.line_end,
                        confidence=0.62,
                        call_chain=(location.file_path, caller_name, sym.file_path, sym.name),
                        is_test_file=False,
                        reason=f"Python call from {caller_name} to {sym.name}",
                    )
                )

    for hop1_name, hop1_sym, origin_file, origin_caller in hop1_nodes:
        for hop2_name in _callees_for_symbol(index, hop1_sym):
            for sym2 in index.symbols_by_name.get(hop2_name, []):
                if is_any_test_path(sym2.file_path, workspace=index.workspace):
                    continue
                key = (sym2.file_path, sym2.name, sym2.line_start)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                candidates.append(
                    FaultLocation(
                        file_path=sym2.file_path,
                        symbol_name=sym2.qualified_name,
                        symbol_kind=sym2.kind,
                        line_start=sym2.line_start,
                        line_end=sym2.line_end,
                        confidence=0.52,
                        call_chain=(origin_file, origin_caller, hop1_sym.file_path, hop1_name, sym2.file_path, sym2.name),
                        is_test_file=False,
                        reason=f"2-hop Python call via {hop1_name} to {sym2.name}",
                    )
                )

    mro_queries: list[tuple[str, str, str | None]] = []
    for location in initial:
        cls_part = location.symbol_name.split(".", 1)[0]
        if location.symbol_kind == "class" or "." in location.symbol_name:
            mro_queries.append((cls_part, location.file_path, None))
    for item in candidate_symbols or ():
        if "." in item:
            cls_part, attr_part = item.rsplit(".", 1)
            mro_queries.append((cls_part, "", attr_part))
        elif any(s.kind == "class" for s in index.symbols_by_name.get(item, [])):
            mro_queries.append((item, "", None))

    for cls_name, origin_file, wanted_attr in mro_queries:
        for base_sym in index.resolve_mro_bases(cls_name):
            if is_any_test_path(base_sym.file_path, workspace=index.workspace):
                continue
            if wanted_attr:
                for base_method in index.symbols_by_name.get(f"{base_sym.name}.{wanted_attr}", []):
                    if is_any_test_path(base_method.file_path, workspace=index.workspace):
                        continue
                    mkey = (base_method.file_path, base_method.name, base_method.line_start)
                    if mkey not in seen_keys:
                        seen_keys.add(mkey)
                        candidates.append(
                            FaultLocation(
                                file_path=base_method.file_path,
                                symbol_name=base_method.qualified_name,
                                symbol_kind=base_method.kind,
                                line_start=base_method.line_start,
                                line_end=base_method.line_end,
                                confidence=0.82,
                                call_chain=(origin_file or cls_name, cls_name, base_method.file_path, base_method.qualified_name),
                                is_test_file=False,
                                reason=f"Inherited method '{base_method.qualified_name}' via '{cls_name}'",
                            )
                        )
            bkey = (base_sym.file_path, base_sym.name, base_sym.line_start)
            if bkey not in seen_keys:
                seen_keys.add(bkey)
                candidates.append(
                    FaultLocation(
                        file_path=base_sym.file_path,
                        symbol_name=base_sym.qualified_name,
                        symbol_kind=base_sym.kind,
                        line_start=base_sym.line_start,
                        line_end=base_sym.line_end,
                        confidence=0.72,
                        call_chain=(origin_file or cls_name, cls_name, base_sym.file_path, base_sym.name),
                        is_test_file=False,
                        reason=f"Base class '{base_sym.name}' in inheritance chain of '{cls_name}'",
                    )
                )

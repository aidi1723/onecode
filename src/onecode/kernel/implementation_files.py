"""Implementation-file discovery shared by the kernel and the web shell.

These helpers used to live in ``onecode.web.api_shell`` and the kernel imported
them back from there, which made ``kernel`` depend on the HTTP layer. The logic
is pure filesystem scoring, so it lives in the kernel and the web shell imports
it from here.
"""

from __future__ import annotations

import re
from pathlib import Path

from onecode.kernel.preset_tests import is_preset_test_path


_TASK_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_CN_CODE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("配置", ("config", "settings", "conf")),
    ("加载", ("load", "loader")),
    ("环境", ("env", "environment")),
    ("前缀", ("prefix",)),
    ("清理", ("cleanup", "clean")),
    ("回收", ("collect", "gc")),
    ("异常", ("exception", "crash")),
    ("校验", ("validate", "validation", "validator")),
    ("认证", ("auth", "authenticate")),
    ("解析", ("parse", "parser")),
    ("路由", ("route", "router")),
    ("中间件", ("middleware",)),
    ("数据库", ("db", "database", "model")),
    ("异步", ("async", "await")),
    ("线程", ("thread", "threading")),
    ("套接字", ("socket",)),
    ("序列化", ("serialize", "serializer")),
)


_TOKEN_STOP = frozenset(
    {
        "this",
        "that",
        "with",
        "from",
        "into",
        "your",
        "file",
        "files",
        "code",
        "task",
        "test",
        "tests",
        "only",
        "return",
        "json",
        "asset",
        "python",
        "existing",
        "modify",
        "change",
        "write",
        "patch",
        "please",
        "class",
        "function",
        "the",
        "and",
        "for",
        "not",
        "but",
        "all",
        "any",
        "can",
        "use",
        "has",
        "had",
        "out",
        "was",
        "are",
        "via",
        "its",
        "per",
        "how",
    }
)


def _task_tokens(task: str) -> list[str]:
    found: list[str] = []
    for cn_key, en_terms in _CN_CODE_KEYWORDS:
        if cn_key in task:
            for term in en_terms:
                if term not in found and term.casefold() not in _TOKEN_STOP:
                    found.append(term)
                    if len(found) >= 12:
                        return found
    for token in _TASK_TOKEN.findall(task):
        if token.casefold() in _TOKEN_STOP or token in found:
            continue
        found.append(token)
        if len(found) == 12:
            break
    return found


def _ranked_implementation_files(task: str, workspace: Path) -> list[str]:
    tokens = _task_tokens(task)
    if not tokens:
        return []
    denied = {"unittest.py", "pytest.py", "conftest.py", "sitecustomize.py", "usercustomize.py"}
    scored: list[tuple[int, str]] = []
    scanned = 0
    for path in sorted(workspace.rglob("*.py")):
        if scanned >= 400:
            break
        if "__pycache__" in path.parts or not path.is_file():
            continue
        relative = path.relative_to(workspace).as_posix()
        if is_preset_test_path(relative) or Path(relative).name in denied:
            continue
        scanned += 1
        try:
            text = path.read_text(encoding="utf-8")[:80_000]
        except (OSError, UnicodeError):
            continue
        score = 0
        for token in tokens:
            if token in path.name or token in relative:
                score += 5
            score += min(text.count(token), 20)
        if score:
            scored.append((score, relative))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [relative for _, relative in scored[:4]]


def _existing_implementation_files(workspace: Path) -> list[str]:
    denied = {"unittest.py", "pytest.py", "conftest.py", "sitecustomize.py", "usercustomize.py"}
    found: list[str] = []
    for path in sorted(workspace.rglob("*.py")):
        if "__pycache__" in path.parts or not path.is_file():
            continue
        relative = path.relative_to(workspace).as_posix()
        if is_preset_test_path(relative) or Path(relative).name in denied:
            continue
        found.append(relative)
        if len(found) == 8:
            break
    return found

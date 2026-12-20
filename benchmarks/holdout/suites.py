"""Suite loaders and temp workspace materialization for holdout evaluations."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib.util
from pathlib import Path
import shutil
import subprocess
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
_HARD_V1_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "multi_module_holdout.py"
_DEFAULT_TEST_CMD: tuple[str, ...] = ("python3", "-m", "unittest", "discover", "-s", "tests")


@dataclass(frozen=True)
class HoldoutTask:
    """Self-contained multi-file benchmark task specification."""

    task_id: str
    prompt: str
    files: dict[str, str]
    test_cmd: tuple[str, ...] = _DEFAULT_TEST_CMD


def _format_task_prompt(raw: Mapping[str, Any]) -> str:
    prompt_text = str(raw.get("prompt") or "").strip()
    if prompt_text:
        return prompt_text
    issue = str(raw.get("issue") or "").strip()
    if not issue:
        raise ValueError(f"Task {raw.get('task_id')!r} has neither 'prompt' nor 'issue'")
    return (
        "Investigate this workspace, find the root cause of the issue below, implement the fix, "
        "and verify that all tests pass.\n\n"
        f"Issue:\n{issue}\n\n"
        "Do not modify files under tests/."
    )


def _normalize_tasks(raw_tasks: Sequence[Mapping[str, Any]]) -> list[HoldoutTask]:
    tasks: list[HoldoutTask] = []
    for raw in raw_tasks:
        task_id = str(raw["task_id"])
        files_raw = raw["files"]
        if not isinstance(files_raw, Mapping) or not files_raw:
            raise ValueError(f"Task {task_id!r} has empty or invalid 'files'")
        files = {str(k): str(v) for k, v in files_raw.items()}
        raw_cmd = raw.get("test_cmd")
        test_cmd = tuple(str(p) for p in raw_cmd) if raw_cmd else _DEFAULT_TEST_CMD
        tasks.append(
            HoldoutTask(
                task_id=task_id,
                prompt=_format_task_prompt(raw),
                files=files,
                test_cmd=test_cmd,
            )
        )
    return tasks


def _load_python_module_tasks(module_path: Path, candidate_attrs: tuple[str, ...]) -> list[HoldoutTask]:
    resolved = module_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Suite file does not exist: {module_path}")
    spec = importlib.util.spec_from_file_location(f"holdout_suite_{resolved.stem}", resolved)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not import suite module from {resolved}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for attr in candidate_attrs:
        val = getattr(mod, attr, None)
        if isinstance(val, (list, tuple)) and val:
            return _normalize_tasks(val)
    raise ValueError(f"No task list attribute ({', '.join(candidate_attrs)}) found in {resolved}")


def load_suite(name: str, suite_file: Path | None = None) -> list[HoldoutTask]:
    """Load named holdout suite ('hard_v1', 'unseen_v2', or 'custom')."""
    normalized = name.strip().lower()
    if normalized == "hard_v1":
        return _load_python_module_tasks(_HARD_V1_FIXTURE, ("MULTI_MODULE_HOLDOUT_TASKS", "TASKS"))
    if normalized == "unseen_v2":
        from benchmarks.holdout.unseen_v2 import UNSEEN_V2_TASKS

        return _normalize_tasks(UNSEEN_V2_TASKS)
    if normalized == "custom":
        if suite_file is None:
            raise ValueError("--suite-file is required when --suite=custom")
        return _load_python_module_tasks(
            suite_file,
            ("UNSEEN_V3_TASKS", "UNSEEN_TASKS", "TASKS", "UNSEEN_V2_TASKS", "MULTI_MODULE_HOLDOUT_TASKS"),
        )
    raise ValueError(f"Unknown holdout suite: {name!r}")


def snapshot_test_hashes(workspace: Path) -> dict[str, str]:
    """Return SHA256 hex digests for all files under workspace tests/."""
    tests_dir = workspace / "tests"
    if not tests_dir.is_dir():
        return {}
    digests: dict[str, str] = {}
    for p in sorted(tests_dir.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and not p.name.endswith(".pyc"):
            rel = p.relative_to(workspace).as_posix()
            digests[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return digests


def materialize_task_workspace(task: HoldoutTask, target_dir: Path, *, init_git: bool = True) -> dict[str, str]:
    """Write task files into target_dir and return baseline test file SHA256 hashes."""
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in task.files.items():
        dest = (target_dir / rel).resolve()
        root_resolved = target_dir.resolve()
        if not dest.is_relative_to(root_resolved):
            raise ValueError(f"Path escapes workspace root: {rel!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    (target_dir / ".gitignore").write_text(".onecode/\n__pycache__/\n*.pyc\n", encoding="utf-8")
    if init_git:
        subprocess.run(["git", "init"], cwd=str(target_dir), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "config", "user.email", "eval@onecode.local"], cwd=str(target_dir), check=True)
        subprocess.run(["git", "config", "user.name", "OneCode Eval"], cwd=str(target_dir), check=True)
        subprocess.run(["git", "add", "."], cwd=str(target_dir), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "commit", "-m", "initial baseline"], cwd=str(target_dir), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return snapshot_test_hashes(target_dir)

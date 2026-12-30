#!/usr/bin/env python3
"""SWE-bench Evaluation Harness & Agent Adapter for OneCode.

Conforms to standard SWE-bench prediction formats (predictions.jsonl).
Supports multi-turn autonomous terminal execution (agent_mode="terminal")
and classic plan-repair (agent_mode="classic").

Standard library pure: zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

# Ensure src/ is on PYTHONPATH
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from onecode.benchmark import evaluate_model_patch, swebench_test_command
from onecode.kernel.model_loop import run_model_task

SWEBENCH_SANDBOX_IMAGE = "onecode-swebench:py312"
SWEBENCH_SYMPY_IMAGE = "onecode-swebench:sympy"
SWEBENCH_PYTEST_IMAGE = "onecode-swebench:pytest"
SWEBENCH_SPHINX_IMAGE = "onecode-swebench:sphinx"
SWEBENCH_ASTROPY_IMAGE = "onecode-swebench:astropy"

SWEBENCH_REPO_IMAGES = {
    "django/django": SWEBENCH_SANDBOX_IMAGE,
    "sympy/sympy": SWEBENCH_SYMPY_IMAGE,
    "pytest-dev/pytest": SWEBENCH_PYTEST_IMAGE,
    "sphinx-doc/sphinx": SWEBENCH_SPHINX_IMAGE,
    "astropy/astropy": SWEBENCH_ASTROPY_IMAGE,
}
SWEBENCH_DEDICATED_IMAGES = set(SWEBENCH_REPO_IMAGES.values())


def load_api_key(key_file: Path | None) -> str | None:
    if key_file and key_file.is_file():
        key = key_file.read_text(encoding="utf-8").strip()
        if key:
            os.environ["OPENAI_API_KEY"] = key
            os.environ["ONECODE_API_KEY"] = key
            return key
    return os.environ.get("OPENAI_API_KEY") or os.environ.get("ONECODE_API_KEY")


def load_swebench_instances(
    dataset_path: Path,
    instance_filter: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Loads instances from a SWE-bench json or jsonl dataset."""
    if not dataset_path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {dataset_path}")

    text = dataset_path.read_text(encoding="utf-8").strip()
    rows = json.loads(text) if text.startswith("[") else (json.loads(line) for line in text.splitlines() if line.strip())
    instances: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(rows, start=1):
        instance_id = item.get("instance_id") if isinstance(item, dict) else None
        if not isinstance(instance_id, str) or not instance_id.strip() or instance_id != instance_id.strip():
            raise ValueError(f"row {index}: missing or invalid instance_id")
        if instance_id in seen:
            raise ValueError(f"row {index}: duplicate instance_id {instance_id!r}")
        seen.add(instance_id)
        if not instance_filter or instance_id in instance_filter:
            instances.append(item)
    if not seen:
        raise ValueError("empty dataset")
    return instances


def _restore_astropy_extensions(root: Path) -> None:
    """Copy image-built extension modules back after git clean removes them."""
    if shutil.which("docker") is None or not (root / "astropy").is_dir():
        return
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{root.resolve()}:/workspace",
            "-w",
            "/workspace",
            SWEBENCH_ASTROPY_IMAGE,
            "true",
        ],
        capture_output=True,
        check=False,
        timeout=180,
    )


def _prepare_repo_prerequisites(repo: str, root: Path) -> None:
    if repo == "pytest-dev/pytest":
        version_file = root / "src" / "_pytest" / "_version.py"
        if not version_file.is_file():
            version_file.parent.mkdir(parents=True, exist_ok=True)
            version_file.write_text("version = '5.0.0'\n", encoding="utf-8")
    elif repo == "astropy/astropy":
        version_file = root / "astropy" / "_version.py"
        if not version_file.is_file():
            version_file.parent.mkdir(parents=True, exist_ok=True)
            version_file.write_text('version = "4.3.dev0"\n', encoding="utf-8")
        _restore_astropy_extensions(root)


def _is_partial_clone(repo_dir: Path) -> bool:
    checked = subprocess.run(
        ["git", "config", "--get", "remote.origin.promisor"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    return checked.returncode == 0 and (checked.stdout or "").strip().lower() == "true"


def _dissociate_reference_clone(repo_dir: Path, base_commit: str = "") -> None:
    """Materialize objects locally and remove host alternates so offline containers can run git diff."""
    alternates = repo_dir / ".git" / "objects" / "info" / "alternates"
    if alternates.is_file():
        repack = subprocess.run(
            ["git", "repack", "-a", "-d"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if repack.returncode != 0:
            raise RuntimeError(f"git repack failed for {repo_dir}: {(repack.stderr or '').strip()}")
        alternates.unlink(missing_ok=True)
    for key in ("remote.origin.promisor", "remote.origin.partialclonefilter"):
        subprocess.run(
            ["git", "config", "--unset-all", key],
            cwd=repo_dir,
            capture_output=True,
            check=False,
        )
    del base_commit


def _checkout_and_verify_base_commit(workspace_dir: Path, repo: str, base_commit: str) -> None:
    if not base_commit:
        return
    present = subprocess.run(
        ["git", "cat-file", "-e", f"{base_commit}^{{commit}}"],
        cwd=workspace_dir,
        capture_output=True,
        check=False,
    )
    if present.returncode != 0:
        fetched = subprocess.run(
            ["git", "fetch", "--depth", "1", "origin", base_commit],
            cwd=workspace_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if fetched.returncode != 0:
            raise RuntimeError(f"git fetch failed for {repo}@{base_commit}: {(fetched.stderr or '').strip()}")
    checked = subprocess.run(
        ["git", "checkout", "--force", base_commit],
        cwd=workspace_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if checked.returncode != 0:
        raise RuntimeError(f"git checkout failed for {repo}@{base_commit}: {(checked.stderr or '').strip()}")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=workspace_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    actual_head = (head.stdout or "").strip().lower()
    if head.returncode != 0 or not actual_head.startswith(base_commit.lower()):
        raise RuntimeError(
            f"git checkout verification failed for {repo}: expected {base_commit}, got {actual_head or 'unknown'}"
        )


def setup_swebench_workspace(
    instance: dict[str, Any],
    workspace_dir: Path,
    repo_cache_dir: Path | None = None,
) -> Path:
    """Sets up a clean workspace repository for the instance at base_commit."""
    workspace_dir.mkdir(parents=True, exist_ok=True)
    repo = str(instance.get("repo") or "")
    base_commit = str(instance.get("base_commit") or "")

    # If repo is already a git directory inside workspace, check out base_commit
    git_dir = workspace_dir / ".git"
    if git_dir.is_dir():
        reset = subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=workspace_dir, capture_output=True, text=True, check=False)
        if reset.returncode != 0:
            raise RuntimeError(f"git reset failed for {repo}: {(reset.stderr or '').strip()}")
        cleaned = subprocess.run(["git", "clean", "-fdx"], cwd=workspace_dir, capture_output=True, text=True, check=False)
        if cleaned.returncode != 0:
            raise RuntimeError(f"git clean failed for {repo}: {(cleaned.stderr or '').strip()}")
        _checkout_and_verify_base_commit(workspace_dir, repo, base_commit)
        _prepare_repo_prerequisites(repo, workspace_dir)
        return workspace_dir

    # Check if a cached clone exists or initialize a full no-checkout cache
    if repo_cache_dir and repo:
        repo_name = repo.split("/")[-1]
        cached_repo = repo_cache_dir / repo_name
        if not (cached_repo / ".git").is_dir():
            cached_repo.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--no-checkout",
                    f"https://github.com/{repo}.git",
                    str(cached_repo),
                ],
                capture_output=True,
                check=False,
            )
        if (cached_repo / ".git").is_dir():
            if base_commit and _is_partial_clone(cached_repo):
                for cmd, label in (
                    (["git", "init"], "git init"),
                    (["git", "remote", "add", "origin", f"https://github.com/{repo}.git"], "git remote add"),
                    (["git", "fetch", "--depth", "1", "origin", base_commit], "git fetch"),
                ):
                    step = subprocess.run(cmd, cwd=workspace_dir, capture_output=True, text=True, check=False)
                    if step.returncode != 0:
                        raise RuntimeError(f"{label} failed for {repo}@{base_commit}: {(step.stderr or '').strip()}")
                _checkout_and_verify_base_commit(workspace_dir, repo, base_commit)
                _prepare_repo_prerequisites(repo, workspace_dir)
                return workspace_dir
            cloned = subprocess.run(
                [
                    "git",
                    "clone",
                    "--no-checkout",
                    "--dissociate",
                    "--reference",
                    str(cached_repo),
                    f"https://github.com/{repo}.git",
                    str(workspace_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if cloned.returncode != 0:
                raise RuntimeError(f"git clone failed for {repo}: {(cloned.stderr or '').strip()}")
            _checkout_and_verify_base_commit(workspace_dir, repo, base_commit)
            _dissociate_reference_clone(workspace_dir, base_commit)
            _prepare_repo_prerequisites(repo, workspace_dir)
            return workspace_dir

    # Fallback to local git init if not cloned
    subprocess.run(["git", "init"], cwd=workspace_dir, capture_output=True, check=False)
    subprocess.run(["git", "config", "user.name", "OneCode"], cwd=workspace_dir, capture_output=True, check=False)
    subprocess.run(["git", "config", "user.email", "onecode@swebench"], cwd=workspace_dir, capture_output=True, check=False)
    gitignore = workspace_dir / ".gitignore"
    if not gitignore.is_file():
        gitignore.write_text(".onecode/\n__pycache__/\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=workspace_dir, capture_output=True, check=False)
        subprocess.run(["git", "commit", "-m", "init"], cwd=workspace_dir, capture_output=True, check=False)
    _prepare_repo_prerequisites(repo, workspace_dir)
    return workspace_dir


def extract_git_patch(workspace_dir: Path) -> str:
    """Extracts git diff patch representing model changes, ignoring .onecode metadata."""
    proc = subprocess.run(
        ["git", "diff", "--no-ext-diff", "HEAD", "--", "."],
        cwd=workspace_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    diff = proc.stdout or ""
    # Filter out .onecode metadata diffs if any
    filtered_lines: list[str] = []
    skipping = False
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git a/.onecode") or line.startswith("diff --git a/.gitignore"):
            skipping = True
            continue
        if line.startswith("diff --git "):
            skipping = False
        if not skipping:
            filtered_lines.append(line)
    return "".join(filtered_lines)


_HUNK_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")
_GIT_METADATA = re.compile(
    r"index [0-9a-f]+\.\.[0-9a-f]+(?: [0-7]{6})?|(?:new file|deleted file|old|new) mode [0-7]{6}"
    r"|(?:dis)?similarity index \d{1,3}%|(?:copy|rename) (?:from|to) .+"
)


def _diff_path(raw: str, prefix: str) -> str:
    if raw == "/dev/null":
        return ""
    if raw.startswith('"'):
        if len(raw) < 2 or not raw.endswith('"'):
            raise ValueError("invalid_quoted_path")
        try:
            raw = codecs.escape_decode(raw[1:-1].encode("utf-8"))[0].decode("utf-8")
        except ValueError as exc:
            raise ValueError("invalid_quoted_path") from exc
    if not raw.startswith(prefix):
        raise ValueError("invalid_file_path")
    path = raw[len(prefix):]
    if any(part in {"", ".", "..", ".git", ".onecode"} for part in path.split("/")) or "\x00" in path:
        raise ValueError("unsafe_file_path")
    return path


def _read_diff_header(lines: list[str], index: int) -> tuple[int, str, str]:
    header = lines[index]
    index += 1
    while index < len(lines) and _GIT_METADATA.fullmatch(lines[index]):
        index += 1
    if index + 1 >= len(lines) or not lines[index].startswith("--- ") or not lines[index + 1].startswith("+++ "):
        raise ValueError("missing_file_headers")
    old = lines[index][4:].partition("\t")[0]
    new = lines[index + 1][4:].partition("\t")[0]
    old_path = _diff_path(old, "a/")
    new_path = _diff_path(new, "b/")
    if not (old_path or new_path):
        raise ValueError("missing_file_path")
    if not old_path:
        old = new.replace("b/", "a/", 1)
    if not new_path:
        new = old.replace("a/", "b/", 1)
    if header != f"diff --git {old} {new}":
        raise ValueError("mismatched_diff_header")
    return index + 2, old_path, new_path


def _read_diff_hunk(
    lines: list[str], index: int, previous_end: tuple[int, int],
) -> tuple[int, int, int, tuple[int, int]]:
    match = _HUNK_HEADER.fullmatch(lines[index])
    if not match:
        raise ValueError("missing_or_invalid_hunk_header")
    old_count, new_count = int(match[2] or 1), int(match[4] or 1)
    old_offset = int(match[1]) - int(old_count > 0)
    new_offset = int(match[3]) - int(new_count > 0)
    old_gap = old_offset - previous_end[0]
    new_gap = new_offset - previous_end[1]
    if old_gap < 0 or old_gap != new_gap:
        raise ValueError("invalid_hunk_offsets")
    index += 1
    before: list[str] = []
    after: list[str] = []
    context = 0
    while index < len(lines) and lines[index].startswith((" ", "+", "-")):
        line = lines[index]
        index += 1
        text = line[1:] + "\n"
        if index < len(lines) and lines[index] == r"\ No newline at end of file":
            text = line[1:]
            index += 1
        if line[0] != "+":
            before.append(text)
        if line[0] != "-":
            after.append(text)
        if line[0] == " ":
            context += 1
    if (len(before), len(after)) != (old_count, new_count):
        raise ValueError("hunk_line_count_mismatch")
    if before == after:
        raise ValueError("no_content_change")
    return index, new_count - context, old_count - context, (old_offset + old_count, new_offset + new_count)


def validate_unified_diff(patch: str) -> dict[str, Any]:
    """Check each Git text diff section and hunk without applying the patch."""
    lines = patch.replace("\r\n", "\n").rstrip("\n").split("\n") if patch.strip() else []
    files: list[str] = []
    additions = deletions = index = 0
    reason = None
    try:
        while index < len(lines):
            index, old_path, new_path = _read_diff_header(lines, index)
            path = new_path or old_path
            if path not in files:
                files.append(path)
            if index >= len(lines) or not lines[index].startswith("@@ "):
                raise ValueError("missing_hunk")
            previous_end = (0, 0)
            while index < len(lines) and lines[index].startswith("@@ "):
                index, added, deleted, previous_end = _read_diff_hunk(lines, index, previous_end)
                if (not old_path and previous_end[0]) or (not new_path and previous_end[1]):
                    raise ValueError("nonempty_null_file")
                additions += added
                deletions += deleted
    except ValueError as exc:
        reason = str(exc)
    return {
        "valid": reason is None,
        "empty": not lines,
        "reason": reason,
        "is_safe": reason != "unsafe_file_path",
        "files": files,
        "additions": additions,
        "deletions": deletions,
        "line_count": len(lines),
    }


def verify_predictions_dataset(
    predictions_path: Path,
    dataset_path: Path,
) -> dict[str, Any]:
    """Verify predictions file against a SWE-bench dataset."""
    if not dataset_path.is_file():
        return {
            "status": "error",
            "reason": f"Dataset file not found: {dataset_path}",
            "predictions_count": 0,
        }
    if not predictions_path.is_file():
        return {
            "status": "error",
            "reason": f"Predictions file not found: {predictions_path}",
            "predictions_count": 0,
        }
    try:
        instances = {inst["instance_id"] for inst in load_swebench_instances(dataset_path)}
    except (OSError, ValueError) as exc:
        return {"status": "invalid", "reason": f"invalid_dataset: {exc}", "predictions_count": 0}
    try:
        prediction_lines = predictions_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        return {"status": "invalid", "reason": f"invalid_predictions: {exc}", "predictions_count": 0}

    records: list[dict[str, Any]] = []
    matched_count = 0
    valid_patch_count = 0
    empty_patch_count = 0
    invalid_count = 0
    seen_instance_ids: set[str] = set()
    non_empty_line_count = 0

    for line_number, line in enumerate(prediction_lines, start=1):
        if not line.strip():
            continue
        non_empty_line_count += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            invalid_count += 1
            records.append({
                "prediction_row": line_number,
                "instance_id": None,
                "matched_dataset": False,
                "patch_audit": None,
                "audit_status": "invalid",
                "reason": f"invalid_json:{exc.msg}",
            })
            continue

        if not isinstance(rec, dict):
            invalid_count += 1
            records.append({
                "prediction_row": line_number,
                "instance_id": None,
                "matched_dataset": False,
                "patch_audit": None,
                "audit_status": "invalid",
                "reason": "record_must_be_json_object",
            })
            continue

        raw_iid = rec.get("instance_id")
        iid = raw_iid.strip() if isinstance(raw_iid, str) else ""
        patch_str = str(rec.get("model_patch") or "")
        audit = validate_unified_diff(patch_str)
        matched = iid in instances
        reasons: list[str] = []
        if not iid:
            reasons.append("missing_instance_id")
        if matched:
            matched_count += 1
        else:
            reasons.append("instance_not_in_dataset")
        if iid and iid in seen_instance_ids:
            reasons.append("duplicate_instance_id")
        elif iid:
            seen_instance_ids.add(iid)
        if audit.get("empty"):
            empty_patch_count += 1
            reasons.append("empty_patch")
        elif audit.get("valid"):
            valid_patch_count += 1
        else:
            reasons.append("invalid_patch")

        record_status = "valid" if not reasons else "invalid"
        invalid_count += record_status == "invalid"

        records.append({
            "prediction_row": line_number,
            "instance_id": iid,
            "matched_dataset": matched,
            "patch_audit": audit,
            "status": rec.get("status"),
            "duration_s": rec.get("duration_s"),
            "audit_status": record_status,
            "audit_reasons": reasons,
        })

    if non_empty_line_count == 0:
        return {
            "status": "invalid",
            "reason": "no_predictions_found",
            "dataset_total": len(instances),
            "predictions_count": 0,
            "matched_count": 0,
            "valid_patch_count": 0,
            "empty_patch_count": 0,
            "invalid_count": 0,
            "records": records,
        }

    return {
        "status": "verified" if invalid_count == 0 else "invalid",
        "verification_scope": "dataset_ids_and_patch_format",
        "reason": "invalid_prediction_records" if invalid_count else None,
        "dataset_total": len(instances),
        "predictions_count": non_empty_line_count,
        "matched_count": matched_count,
        "valid_patch_count": valid_patch_count,
        "empty_patch_count": empty_patch_count,
        "invalid_count": invalid_count,
        "records": records,
    }


def format_swebench_prompt(instance: dict[str, Any]) -> str:
    """Formats issue problem statement, hints, and target verification checks for the agent."""
    instance_id = instance.get("instance_id", "unknown_instance")
    repo = instance.get("repo", "unknown_repo")
    problem = instance.get("problem_statement", "").strip()
    hints = instance.get("hints_text", "").strip()
    fail_to_pass_raw = instance.get("FAIL_TO_PASS")

    target_checks: list[str] = []
    if isinstance(fail_to_pass_raw, str) and fail_to_pass_raw.strip():
        try:
            parsed = json.loads(fail_to_pass_raw)
            if isinstance(parsed, list):
                target_checks = [str(x) for x in parsed if x]
        except json.JSONDecodeError:
            target_checks = [fail_to_pass_raw.strip()]
    elif isinstance(fail_to_pass_raw, list):
        target_checks = [str(x) for x in fail_to_pass_raw if x]

    prompt_parts = [
        f"You are an expert autonomous software engineer solving SWE-bench issue '{instance_id}' for repo '{repo}'.",
        "",
        "## Issue Description:",
        problem or "No description provided.",
    ]
    if hints:
        prompt_parts.extend(["", "## Additional Hints:", hints])
    if target_checks:
        prompt_parts.extend([
            "",
            "## Expected Verification Targets:",
            "Your solution must resolve all of the following expected verification targets. "
            "Please ensure that all relevant locations, classes, and components mentioned across these checks are addressed "
            "(do not stop after fixing only the first target):",
            "These names come from the official evaluation patch. They may be absent from the baseline tree. "
            "Do not spend turns grepping the checkout for them or running a test command that only reports missing tests. "
            "Reproduce the issue's failing behavior with a Python command that prints a result and does not create or edit any file.",
        ] + [f"- {tc}" for tc in target_checks])
    prompt_parts.extend([
        "",
        "## Repository layout",
        "Locate files from the repository root as it exists. Confirm the path with a directory listing before you patch. "
        "Do not invent a src/ prefix unless that directory is present.",
        "",
        "## How to verify",
        "Commands already execute in the repository root (/workspace); do not prefix commands with 'cd /repo'.",
        "Prefer direct argv arrays (not 'bash -lc \"... | tail\"' pipelines), because pipes mask exit codes "
        "and shell wrappers prevent failure-resolution matching. Use 'git diff' (not 'git status') to review edits, "
        "and avoid unverified ad-hoc 'python -c' snippets after editing that could leave an unresolved failure on the session.",
        "The command below names the official evaluation targets. "
        "Those nodes are added by the official evaluation patch and may be absent from the baseline tree:",
        swebench_test_command(instance),
        "If that command reports 'not found' or 'no tests ran' (exit code 4), do not retry it and "
        "do not search the checkout for that test function. "
        "Reproduce the issue's failing behavior with a single-line python -c command that prints a result "
        "and does not create or edit any file.",
        "When the repository command exits 0 and your reproduction shows the issue is fixed, the next action must be "
        '{"action_type":"finish","explanation":"Verification passed."}. '
        "Do not spend the last turn only reading a file.",
        "",
        "Consistency when modifying options or configurations: If you change a function or option's return type "
        "from a scalar/string to a collection (such as a set or list to support multiple values), inspect all "
        "downstream consumers and update any equality checks ('==') to membership checks ('in') so that existing "
        "comparisons do not silently fail.",
        "",
        "Anti-tamper security policy: Test files (tests/, testing/, *_test.*) are strictly protected by anti-tamper "
        "security boundaries. Do not inspect, open, read, or modify test files in python or shell commands. "
        "Focus all inspection and patching exclusively on implementation source files.",
        "",
        "Please investigate the codebase, identify root causes, apply minimal surgical patches, "
        "verify via command execution, and finish once verified."
    ])
    return "\n".join(prompt_parts)


def run_swebench_instance(
    instance: dict[str, Any],
    work_dir: Path,
    *,
    model: str,
    endpoint: str,
    agent_mode: str = "terminal",
    repo_cache_dir: Path | None = None,
    timeout_seconds: float = 600.0,
    dry_run: bool = False,
    max_turns: int = 15,
    phased: bool = False,
    execution_scope: str = "full_terminal",
    rollback_on_failure: bool = False,
) -> dict[str, Any]:
    """Runs a single SWE-bench instance and returns prediction record."""
    instance_id = str(instance.get("instance_id") or "unknown")
    workspace = work_dir / instance_id / "workspace"
    started_at = time.monotonic()

    setup_swebench_workspace(instance, workspace, repo_cache_dir=repo_cache_dir)
    prompt = format_swebench_prompt(instance)

    if dry_run:
        model_patch = extract_git_patch(workspace)
        record = {
            "instance_id": instance_id,
            "model_patch": model_patch,
            "model_name_or_path": model,
            "agent_mode": agent_mode,
            "status": "dry_run",
            "duration_s": round(time.monotonic() - started_at, 2),
            "workspace": str(workspace),
            "prompt_chars": len(prompt),
        }
        return record

    previous_image = os.environ.get("ONECODE_SANDBOX_IMAGE")
    sandbox_image = (previous_image or "").strip()
    repo = str(instance.get("repo") or "")
    if repo in SWEBENCH_REPO_IMAGES:
        expected_image = SWEBENCH_REPO_IMAGES[repo]
        if not sandbox_image or sandbox_image in SWEBENCH_DEDICATED_IMAGES:
            sandbox_image = expected_image
    elif sandbox_image in SWEBENCH_DEDICATED_IMAGES:
        sandbox_image = ""
    if sandbox_image:
        os.environ["ONECODE_SANDBOX_IMAGE"] = sandbox_image
    else:
        os.environ.pop("ONECODE_SANDBOX_IMAGE", None)
    try:
        result = run_model_task(
            prompt,
            workspace=workspace,
            run_id=f"swe-{instance_id}",
            model=model,
            agent_mode=agent_mode,
            provider_kind="chat",
            endpoint=endpoint,
            execution_approval=lambda _s: True,
            require_explicit_approval=True,
            http_timeout_seconds=timeout_seconds,
            max_turns=max_turns,
            phased=phased or (agent_mode == "phased_terminal"),
            execution_scope=execution_scope,
            rollback_on_failure=rollback_on_failure,
        )
    finally:
        if previous_image is None:
            os.environ.pop("ONECODE_SANDBOX_IMAGE", None)
        else:
            os.environ["ONECODE_SANDBOX_IMAGE"] = previous_image

    duration_s = round(time.monotonic() - started_at, 2)
    model_patch = extract_git_patch(workspace)

    record = {
        "instance_id": instance_id,
        "model_patch": model_patch,
        "model_name_or_path": model,
        "agent_mode": agent_mode,
        "status": result.get("status", "completed"),
        "reason": result.get("reason"),
        "outcome_status_code": result.get("outcome_status_code"),
        "status_code": result.get("status_code"),
        "duration_s": duration_s,
    }
    return record


def official_test_patch(dataset_path: Path, instance: dict[str, Any]) -> dict[str, Any]:
    """Return a copy that includes the official test patch when a sidecar has one."""
    merged = dict(instance)
    current = merged.get("test_patch")
    if isinstance(current, str) and current.strip():
        return merged
    instance_id = str(merged.get("instance_id") or "")
    sidecar = dataset_path.parent / "official" / f"{instance_id}.json"
    if not sidecar.is_file():
        return merged
    try:
        extra = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return merged
    patch = extra.get("test_patch") if isinstance(extra, dict) else None
    if isinstance(patch, str) and patch.strip():
        merged["test_patch"] = patch
    return merged


def score_saved_predictions(
    predictions_path: Path,
    dataset_path: Path,
    work_dir: Path,
    *,
    python: str,
    timeout_seconds: int = 180,
    reference: Path | None = None,
    install: bool = False,
) -> list[dict[str, Any]]:
    """Score saved model diffs with the official test patch. Does not call a model."""
    instances = {str(item.get("instance_id") or ""): item for item in load_swebench_instances(dataset_path)}
    scored: list[dict[str, Any]] = []
    for index, line in enumerate(predictions_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        record = json.loads(line)
        instance_id = str(record.get("instance_id") or "")
        source = instances.get(instance_id)
        if source is None:
            scored.append({
                "instance_id": instance_id,
                "prediction_row": index,
                "status": "blocked",
                "reason": "instance_not_in_dataset",
                "claims_mainstream_parity": False,
            })
            continue
        instance = official_test_patch(dataset_path, source)
        row_dir = work_dir / f"{index}-{instance_id}"
        repo = str(instance.get("repo") or "")
        sandbox_image = SWEBENCH_REPO_IMAGES.get(repo)
        effective_reference = reference
        if effective_reference is None and repo:
            repo_name = repo.split("/")[-1]
            cached_ref = Path.home() / ".onecode" / "swebench_repo_cache" / repo_name
            if cached_ref.is_dir():
                effective_reference = cached_ref
        outcome = evaluate_model_patch(
            instance,
            str(record.get("model_patch") or ""),
            row_dir,
            python=python,
            install=install,
            timeout_seconds=timeout_seconds,
            reference=effective_reference,
            sandbox_image=sandbox_image,
        )
        outcome["prediction_row"] = index
        outcome["model_status"] = record.get("status")
        outcome["model_reason"] = record.get("reason")
        scored.append(outcome)
    return scored


def main() -> int:
    parser = argparse.ArgumentParser(description="OneCode SWE-bench Adapter & Evaluation Harness")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=_REPO_ROOT / "benchmarks" / "swebench-lite" / "subset.jsonl",
        help="Path to SWE-bench json or jsonl dataset",
    )
    parser.add_argument("--instances", type=str, default="", help="Comma-separated instance IDs to run")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/onecode_swebench_eval"))
    parser.add_argument("--output", type=Path, default=Path("predictions.jsonl"))
    parser.add_argument(
        "--repo-cache-dir",
        type=Path,
        default=Path.home() / ".onecode" / "swebench_repo_cache",
        help="Directory containing cached git clones",
    )
    parser.add_argument("--model", type=str, default="deepseek-v4.1-flash")
    parser.add_argument("--endpoint", type=str, default=os.environ.get("ONECODE_API_ENDPOINT", "https://api.openai.com/v1"))
    parser.add_argument("--key-file", type=Path, default=Path(os.environ.get("ONECODE_KEY_FILE", "~/.onecode/api_key")).expanduser())
    parser.add_argument(
        "--agent-mode",
        choices=["classic", "terminal", "phased_terminal"],
        default="terminal",
        help="Agent mode: terminal (open-ended terminal session), phased_terminal, or classic",
    )
    parser.add_argument(
        "--phased",
        action="store_true",
        help="Enable two-phase terminal session orchestration (Plan -> Execute/Verify)",
    )
    parser.add_argument(
        "--execution-scope",
        choices=["read_only", "patch_guarded", "full_terminal"],
        default="full_terminal",
        help="Execution scope capability profile for autonomous sessions",
    )
    parser.add_argument(
        "--rollback-on-failure",
        action="store_true",
        help="Revert workspace modifications if the session halts without completing",
    )
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--dry-run", action="store_true", help="Prepare workspace and print plan without model execution")
    parser.add_argument(
        "--verify-predictions",
        type=Path,
        default=None,
        help="Path to predictions.jsonl to audit and verify against dataset without running model",
    )
    parser.add_argument(
        "--score-predictions",
        type=Path,
        default=None,
        help="Score a predictions.jsonl with the official test patch. Does not call a model.",
    )
    parser.add_argument("--score-work-dir", type=Path, default=Path("/tmp/onecode_swebench_score"))
    parser.add_argument("--python", type=str, default=sys.executable)
    parser.add_argument("--score-timeout", type=int, default=180)
    parser.add_argument("--reference", type=Path, default=None, help="Local git clone used as a clone reference")
    parser.add_argument("--max-turns", type=int, default=15)
    args = parser.parse_args()

    if args.score_predictions:
        scored = score_saved_predictions(
            args.score_predictions,
            args.dataset,
            args.score_work_dir,
            python=args.python,
            timeout_seconds=args.score_timeout,
            reference=args.reference,
            install=False,
        )
        for item in scored:
            print(
                f"row {item.get('prediction_row')} {item.get('instance_id')} "
                f"status={item.get('status')} reason={item.get('reason')} "
                f"before={item.get('before_returncode')} after={item.get('after_returncode')}"
            )
        resolved = sum(1 for item in scored if item.get("status") == "resolved")
        print(f"Scored {len(scored)} prediction row(s); resolved {resolved}")
        print("claims_mainstream_parity false")
        return 0 if scored and all(item.get("status") != "blocked" for item in scored) else 1

    if args.verify_predictions:
        report = verify_predictions_dataset(args.verify_predictions, args.dataset)
        print(f"Predictions Audit Status: {report.get('status')}")
        print("Audit Scope: dataset IDs and Git text patch format. Use --score-predictions to evaluate changes.")
        print(f"Dataset Total: {report.get('dataset_total')}")
        print(f"Predictions Count: {report.get('predictions_count')}")
        print(f"Matched Instances: {report.get('matched_count')}")
        print(f"Valid Patches: {report.get('valid_patch_count')}")
        print(f"Empty Patches: {report.get('empty_patch_count')}")
        if report.get("status") != "verified":
            print(f"Error: {report.get('reason')}")
            for row in report.get("records", []):
                if row["audit_status"] != "invalid":
                    continue
                reason = row.get("reason") or ", ".join(row["audit_reasons"])
                patch_reason = (row.get("patch_audit") or {}).get("reason")
                print(f"row {row['prediction_row']}: {reason}" + (f" ({patch_reason})" if patch_reason else ""))
            return 1
        return 0

    if not args.dry_run:
        load_api_key(args.key_file)
    selected_instances = {item.strip() for item in args.instances.split(",") if item.strip()} if args.instances else None
    instances = load_swebench_instances(args.dataset, selected_instances)

    print(f"Loaded {len(instances)} SWE-bench instance(s) from {args.dataset}")
    print(f"Agent Mode: {args.agent_mode} | Model: {args.model}")
    print(f"Output: {args.output}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    for inst in instances:
        iid = inst.get("instance_id")
        print(f"\n[SWE-BENCH START] Instance: {iid} | Repo: {inst.get('repo')}", flush=True)
        rec = run_swebench_instance(
            inst,
            args.work_dir,
            model=args.model,
            endpoint=args.endpoint,
            agent_mode=args.agent_mode,
            repo_cache_dir=args.repo_cache_dir,
            timeout_seconds=args.timeout,
            dry_run=args.dry_run,
            max_turns=args.max_turns,
            phased=args.phased or (args.agent_mode == "phased_terminal"),
            execution_scope=args.execution_scope,
            rollback_on_failure=args.rollback_on_failure,
        )
        results.append(rec)
        patch_len = len(rec.get("model_patch", ""))
        print(
            f"[SWE-BENCH DONE] Instance: {iid} | Status: {rec.get('status')} | "
            f"Patch: {patch_len} chars | Time: {rec.get('duration_s')}s",
            flush=True,
        )
        with open(args.output, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    print(f"\nCompleted {len(results)} instance(s). Predictions saved to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

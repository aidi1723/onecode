"""Verifier repair loop, snapshots, and reward-guided retries."""
from __future__ import annotations

import base64
import os  # noqa: F401
import re
import stat
import time
from onecode.kernel.model_planning import (  # noqa: F401
    _plan_has_existing_file_rewrite,
    _resolve_governance_mode,
)
from onecode.kernel.model_shared import (  # noqa: F401
    _detail_mentions_tests,
    _execution_rule_fields,
    _is_test_path,
    _repair_source_block,
    _same_step_retry,
    _with_sandbox_tests,
    ledger_fields_for_state,
)

from collections.abc import (
    Iterator,
    Mapping,
)
from contextlib import contextmanager
from onecode.kernel.model_provider import ModelPlan
from onecode.kernel.model_repair_grading import (
    _apply_external_host_grade,
    _contract_has_reason_enum,
    _extract_emitted_reasons,
    _select_target_slugs_to_replace,
    _verifier_progress_score,
)
from onecode.kernel.model_repair_helpers import (
    _TURN_LABELS,
    _append_repair_turn,
    _apply_repair_state_interventions,
    _build_repair_metadata,
    _compare_required_results,
    _compute_repair_cooldown,
    _enrich_failed_model_with_repair_state,
    _extract_failing_checks,
    _finalize_classic_result,
    _generate_missing_artifacts,
    _micro_line_limit,
    _modified_paths_from_result,
    _numeric_reward,
    _resolve_host_verifier_path,
    _resolve_repair_posture,
    _seed_turn_history,
    _src_files_for_repair,
    _task_repair_posture,
    merge_repair_result,
    repair_budget_after_score,
    repair_rejected_result,
    resolve_effective_repair_attempts,
    synthesize_single_asset_repair,
)
from onecode.kernel.model_runtime_context import (
    ModelTaskRuntimeContext,
    _record_kernel_fault,
)
from onecode.kernel.path_guard import (
    PathGuard,
    PathGuardError,
)
from onecode.kernel.verifier import VerifierSpec
from onecode.kernel.workspace_observation import IGNORED_OBSERVATION_DIRS
from pathlib import Path
from typing import Any

from onecode.kernel.model_repair_helpers import (  # noqa: F401
    _TEST_ASSET_SHADOWS,
    _classic_execution_assets,
    _classic_receipts_match_workspace,
    _close_narrow_sequence,
    _drop_protected_changes,
    _enrich_workload_metadata,
    _is_new_test_asset_plan,
    _merge_narrow_results,
    _merge_repair_assets,
    _micro_patch_too_wide,
    _patch_line_count,
    _plan_user_rejected_result,
    _repair_diff_blocks,
    _repair_posture,
    _repair_roots,
    _repair_touches_tests,
    _run_workspace_script,
    _testing_only_task,
    _write_following_narrow_files,
    compute_repair_cooldown_seconds,
    is_patch_only_repair_plan,
)
from onecode.kernel.model_repair_grading import (  # noqa: F401
    _build_repair_prompt_context as _build_repair_prompt_context_impl,
    _host_detail_from_stdout,
    _validate_repair_plan_safety as _validate_repair_plan_safety_impl,
    apply_sanitized_host_grade,
)


def _build_repair_prompt_context(*args: Any, **kwargs: Any) -> Any:
    """Delegate with live module globals so tests can patch _verifier_progress_score."""
    kwargs.setdefault("progress_score", _verifier_progress_score)
    return _build_repair_prompt_context_impl(*args, **kwargs)


def _validate_repair_plan_safety(*args: Any, **kwargs: Any) -> Any:
    """Delegate with live module globals so tests can patch is_patch_only_repair_plan."""
    kwargs.setdefault("is_patch_only", is_patch_only_repair_plan)
    return _validate_repair_plan_safety_impl(*args, **kwargs)


_SnapshotEntry = str | dict[str, str | int | None]

_WorkspaceSnapshot = Mapping[str, _SnapshotEntry]

_SNAPSHOT_SKIP = IGNORED_OBSERVATION_DIRS

_SNAPSHOT_MAX_FILE_BYTES = 2 * 1024 * 1024

_SNAPSHOT_MAX_TOTAL_BYTES = 32 * 1024 * 1024

_SNAPSHOT_MAX_ENTRIES = 100000

def _workspace_snapshot_paths(workspace: Path, opaque_directories: set[str] | None = None) -> Iterator[Path]:
    """Use the same scope for capture and cleanup, without traversing symlinks."""
    def record_unenumerable(error: OSError) -> None:
        if opaque_directories is not None:
            try:
                relative = Path(error.filename or workspace).relative_to(workspace).as_posix()
            except ValueError:
                relative = "."
            opaque_directories.add(relative)

    entries = 0
    for directory, dirs, files in os.walk(workspace, followlinks=False, onerror=record_unenumerable):
        dirs[:] = sorted(name for name in dirs if name not in _SNAPSHOT_SKIP)
        entries += len(dirs) + len(files)
        if entries > _SNAPSHOT_MAX_ENTRIES or len(Path(directory).relative_to(workspace).parts) > 64:
            if opaque_directories is not None:
                # Preserve all unobserved membership rather than deleting unknown inputs.
                opaque_directories.add('.')
            return
        for name in dirs:
            path = Path(directory) / name
            yield path
        for name in files:
            if name not in _SNAPSHOT_SKIP:
                yield Path(directory) / name

@contextmanager
def _snapshot_parent_fd(root: Path, relative: Path, *, create: bool = False) -> Iterator[int]:
    """Anchor each directory lookup so parent symlink swaps cannot redirect I/O."""
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ValueError("snapshot paths must stay relative to the workspace")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for name in relative.parts[:-1]:
            try:
                next_descriptor = os.open(name, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(name, dir_fd=descriptor)
                next_descriptor = os.open(name, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        PathGuard._verify_open_descriptor(descriptor, root, root / relative.parent)
        yield descriptor
    finally:
        os.close(descriptor)

def _capture_snapshot_file(target: Path, root: Path, *, max_bytes: int | None = None) -> _SnapshotEntry:
    """Record membership even when a file cannot safely be read or restored."""
    uncaptured: _SnapshotEntry = {"content_base64": None}
    try:
        relative = target.relative_to(root)
        with _snapshot_parent_fd(root, relative) as parent_fd:
            existing = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISDIR(existing.st_mode):
                return {'directory': 1, 'mode': stat.S_IMODE(existing.st_mode) & 0o777}
            if not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1:
                return uncaptured
            descriptor = os.open(
                relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd,
            )
            with os.fdopen(descriptor, "rb") as handle:
                opened = os.fstat(handle.fileno())
                if not stat.S_ISREG(opened.st_mode) or opened.st_nlink > 1:
                    return uncaptured
                PathGuard._verify_open_descriptor(handle.fileno(), root, target)
                limit = _SNAPSHOT_MAX_FILE_BYTES if max_bytes is None else min(_SNAPSHOT_MAX_FILE_BYTES, max_bytes)
                if opened.st_size > limit:
                    return uncaptured
                content = handle.read(limit + 1)
                after = os.fstat(handle.fileno())
                if len(content) > limit or (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns):
                    return uncaptured
    except (OSError, ValueError):
        return uncaptured
    mode = stat.S_IMODE(opened.st_mode) & 0o777
    if mode == 0o644:
        try:
            # Keep ordinary text entries compatible with existing consumers,
            # but decode bytes directly so universal-newline conversion is avoided.
            return content.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return {"content_base64": base64.b64encode(content).decode("ascii"), "mode": mode}

def _restore_workspace_snapshot(workspace: Path, snapshot: _WorkspaceSnapshot) -> list[str]:
    """Restore files captured in ``snapshot`` without leaving the workspace.

    Membership includes files which could not safely be captured, so they are
    never mistaken for newly created files. Byte records are JSON-safe for
    persisted repair approvals; legacy text-only snapshots remain supported.
    Every target is re-checked here: parents must resolve
    inside the workspace, the target must be a plain file (or absent), and
    hardlinks are refused because they alias an inode owned outside the tree.
    Operational failures are returned and recorded as task warnings: restoring
    multiple files remains best-effort rather than an all-or-nothing transaction.
    """
    root = workspace.resolve()
    errors: list[str] = []

    def record_restore_error(relative: str, exc: BaseException) -> None:
        scope = f"workspace_snapshot_restore:{relative}"
        errors.append(f"{scope}: {type(exc).__name__}: {exc}")
        _record_kernel_fault(scope, exc)

    opaque_directories = {
        Path(relative) for relative, entry in snapshot.items()
        if isinstance(entry, dict) and entry.get("opaque_directory") == 1
    }
    current_files: set[str] = set()
    current_directories: set[str] = set()
    incomplete_scan: set[str] = set()
    for p in _workspace_snapshot_paths(root, incomplete_scan):
        if p.is_dir() and not p.is_symlink():
            current_directories.add(p.relative_to(root).as_posix())
        if p.is_symlink() or not p.is_file():
            continue
        try:
            current_files.add(p.relative_to(root).as_posix())
        except ValueError:
            pass
    for directory in incomplete_scan | {str(path) for path in opaque_directories}:
        record_restore_error(directory, OSError('snapshot membership was not completely observed'))
    for rel_path in current_files - snapshot.keys():
        relative = Path(rel_path)
        if any(relative.is_relative_to(directory) for directory in opaque_directories):
            continue
        try:
            with _snapshot_parent_fd(root, relative) as parent_fd:
                current = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                if stat.S_ISREG(current.st_mode):
                    os.unlink(relative.name, dir_fd=parent_fd)
        except (OSError, ValueError) as exc:
            record_restore_error(rel_path, exc)
    for rel_path, entry in snapshot.items():
        relative = Path(rel_path)
        if relative.is_absolute() or ".." in relative.parts or any(part in _SNAPSHOT_SKIP for part in relative.parts):
            continue
        if isinstance(entry, str):
            content = entry.encode("utf-8")
            mode = 0o644
        elif isinstance(entry, dict):
            if entry.get('directory') == 1:
                try:
                    with _snapshot_parent_fd(root, relative, create=True) as parent_fd:
                        try:
                            os.mkdir(relative.name, int(entry.get('mode') or 0o755), dir_fd=parent_fd)
                        except FileExistsError:
                            current = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                            if not stat.S_ISDIR(current.st_mode):
                                raise OSError('original directory replaced by non-directory')
                except (OSError, ValueError) as exc:
                    record_restore_error(rel_path, exc)
                continue
            encoded = entry.get("content_base64")
            saved_mode = entry.get("mode")
            if not isinstance(encoded, str) or not isinstance(saved_mode, int):
                if entry.get('opaque_directory') != 1:
                    record_restore_error(rel_path, OSError('original bytes were not captured'))
                continue
            try:
                content = base64.b64decode(encoded, validate=True)
            except ValueError:
                continue
            mode = saved_mode & 0o777
        else:
            continue
        try:
            with _snapshot_parent_fd(root, relative, create=True) as parent_fd:
                try:
                    existing = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1):
                    raise OSError('restore target is not a private regular file')
                temporary = f".onecode-restore-{os.urandom(16).hex()}"
                descriptor = os.open(
                    temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                    dir_fd=parent_fd,
                )
                try:
                    with os.fdopen(descriptor, "w+b") as handle:
                        opened = os.fstat(handle.fileno())
                        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                            raise OSError("snapshot staging target is not a private regular file")
                        PathGuard._verify_open_descriptor(handle.fileno(), root, root / relative.parent / temporary)
                        handle.write(content)
                        handle.flush()
                        os.fchmod(handle.fileno(), mode)
                        os.fsync(handle.fileno())
                        handle.seek(0)
                        if handle.read(len(content) + 1) != content:
                            raise OSError("snapshot staging contents changed before publication")
                        PathGuard._verify_open_descriptor(parent_fd, root, root / relative.parent)
                        staged = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
                        if ((staged.st_dev, staged.st_ino) != (opened.st_dev, opened.st_ino)
                                or not stat.S_ISREG(staged.st_mode) or staged.st_nlink != 1):
                            raise OSError("snapshot staging target changed before publication")
                        current_target: os.stat_result | None
                        try:
                            current_target = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            current_target = None
                        if current_target is not None and (
                            not stat.S_ISREG(current_target.st_mode) or current_target.st_nlink > 1
                        ):
                            raise OSError('restore target changed to an unsafe file')
                        os.replace(temporary, relative.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                        temporary = ""
                finally:
                    if temporary:
                        try:
                            os.unlink(temporary, dir_fd=parent_fd)
                        except FileNotFoundError:
                            pass
        except (OSError, ValueError) as exc:
            record_restore_error(rel_path, exc)
    for relative_text in sorted(current_directories - snapshot.keys(), key=lambda name: (name.count('/'), name), reverse=True):
        relative = Path(relative_text)
        if any(relative.is_relative_to(directory) for directory in opaque_directories):
            continue
        try:
            with _snapshot_parent_fd(root, relative) as parent_fd:
                os.rmdir(relative.name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            record_restore_error(relative_text, exc)
    return errors

def _snapshot_workspace_files(workspace: Path) -> dict[str, _SnapshotEntry]:
    """Capture original membership and safe regular-file bytes, regardless of encoding."""
    snapshot: dict[str, _SnapshotEntry] = {}
    root = workspace.resolve()
    opaque_directories: set[str] = set()
    remaining = _SNAPSHOT_MAX_TOTAL_BYTES
    for target in _workspace_snapshot_paths(root, opaque_directories):
        entry = _capture_snapshot_file(target, root, max_bytes=remaining)
        snapshot[target.relative_to(root).as_posix()] = entry
        if isinstance(entry, str):
            remaining -= len(entry.encode('utf-8'))
        elif isinstance(entry.get('content_base64'), str):
            remaining -= len(base64.b64decode(str(entry['content_base64'])))
    for relative in opaque_directories:
        snapshot[relative] = {"opaque_directory": 1}
    return snapshot

def _update_workspace_snapshot(
    workspace: Path,
    base_snapshot: _WorkspaceSnapshot,
    modified_paths: list[str] | None = None,
) -> dict[str, _SnapshotEntry]:
    """Incrementally update snapshot for modified paths, falling back to full scan when empty."""
    if not modified_paths:
        return _snapshot_workspace_files(workspace)
    updated = dict(base_snapshot)
    root = workspace.resolve()
    for rel in modified_paths:
        if not isinstance(rel, str) or not rel:
            continue
        if any(part in _SNAPSHOT_SKIP for part in Path(rel).parts):
            continue
        try:
            target = PathGuard.resolve_target(workspace, rel)
            rel_key = target.relative_to(root).as_posix()
        except (PathGuardError, OSError, ValueError):
            continue
        if not target.exists() and not target.is_symlink():
            updated.pop(rel_key, None)
            continue
        if target.is_dir() and not target.is_symlink():
            # A path-only update cannot establish the contents of a directory
            # omitted by the baseline scan. Retain its conservative boundary.
            entry = updated.get(rel_key)
            if not (isinstance(entry, dict) and entry.get("opaque_directory") == 1):
                updated[rel_key] = _capture_snapshot_file(target, root)
            continue
        occupied = sum(len(value.encode('utf-8')) if isinstance(value, str)
                       else len(base64.b64decode(str(value['content_base64'])))
                       if isinstance(value.get('content_base64'), str) else 0
                       for key, value in updated.items() if key != rel_key)
        updated[rel_key] = _capture_snapshot_file(target, root, max_bytes=max(0, _SNAPSHOT_MAX_TOTAL_BYTES - occupied))
    return updated

def _restore_best_candidate(
    workspace: Path,
    current: dict[str, Any],
    best_checked: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
    comparison: dict[str, Any] | None = None,
) -> dict[str, Any]:
    errors = _restore_workspace_snapshot(workspace, best_snapshot)
    restored = dict(best_checked)
    if current.get("turn_history") is not None:
        restored["turn_history"] = current.get("turn_history")
    if current.get("repair_attempt_count") is not None:
        restored["repair_attempt_count"] = current.get("repair_attempt_count")
    if comparison is not None:
        restored["verification_comparison"] = comparison
    if errors:
        return _snapshot_restore_failed(restored, errors)
    return restored

def _snapshot_restore_failed(result: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    return {**result, 'status': 'halted', 'reason': 'read_error', 'partial': True,
            'verifier_integrity_error': 'read_error', 'verifier_passed': False,
            'delivery_status': 'blocked', 'rollback': {'rolled_back': False, 'errors': errors,
                                                      'restored_files': [], 'removed_files': []}}

def _apply_scored_repair(
    workspace: Path,
    tested: dict[str, Any],
    best_checked: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
    prev_reward: float | None,
    flat_rounds: int,
    effective_attempts: int,
    *,
    max_budget: int = 5,
) -> tuple[dict[str, Any], dict[str, Any], _WorkspaceSnapshot, float | None, int, int, bool]:
    """Keep the highest-scoring files without losing previously passing cases."""
    cur_rew = _verifier_progress_score(tested)
    comparison = _compare_required_results(best_checked, tested)
    if comparison is not None:
        tested["verification_comparison"] = comparison
        if comparison["regressed"] or not comparison["comparable"]:
            flat_rounds += 1
            stop = flat_rounds >= 2
            best_rew = _verifier_progress_score(best_checked)
            restored = _restore_best_candidate(workspace, tested, best_checked, best_snapshot, comparison)
            stop = stop or bool(restored.get('verifier_integrity_error'))
            return restored, best_checked, best_snapshot, best_rew, flat_rounds, effective_attempts, stop
        if comparison["progress"]:
            effective_attempts, flat_rounds, stop = repair_budget_after_score(
                effective_attempts, prev_reward, cur_rew, flat_rounds, max_budget=max_budget,
            )
            new_snapshot = _update_workspace_snapshot(
                workspace, best_snapshot, _modified_paths_from_result(tested),
            )
            return tested, dict(tested), new_snapshot, cur_rew, flat_rounds, effective_attempts, stop

    if cur_rew is None:
        return tested, best_checked, best_snapshot, prev_reward, flat_rounds, effective_attempts, False
    effective_attempts, flat_rounds, stop = repair_budget_after_score(
        effective_attempts, prev_reward, cur_rew, flat_rounds, max_budget=max_budget,
    )
    best_rew = _verifier_progress_score(best_checked)
    if best_rew is None or cur_rew > best_rew:
        new_snapshot = _update_workspace_snapshot(
            workspace, best_snapshot, _modified_paths_from_result(tested),
        )
        return tested, dict(tested), new_snapshot, cur_rew, flat_rounds, effective_attempts, stop
    has_host_reward = _numeric_reward(tested.get("host_reward")) is not None
    cur_snapshot = _snapshot_workspace_files(workspace)
    should_rollback = (cur_rew < best_rew) or has_host_reward or (cur_snapshot != best_snapshot)
    if should_rollback:
        restored = _restore_best_candidate(workspace, tested, best_checked, best_snapshot, comparison)
        stop = stop or bool(restored.get('verifier_integrity_error'))
        return restored, best_checked, best_snapshot, best_rew, flat_rounds, effective_attempts, stop
    return tested, best_checked, best_snapshot, best_rew, flat_rounds, effective_attempts, stop

def _deliver_best_repair(
    workspace: Path,
    current: dict[str, Any],
    best_checked: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
) -> dict[str, Any]:
    """Return the higher score without accepting per-case regression, and restore that snapshot."""
    if current.get('verifier_integrity_error'):
        return current
    delivered = dict(current)
    comparison = _compare_required_results(best_checked, current)
    if comparison is not None and (comparison["regressed"] or not comparison["comparable"]):
        delivered = _restore_best_candidate(workspace, current, best_checked, best_snapshot, comparison)
    else:
        best_reward = best_checked.get("host_reward")
        current_reward = current.get("host_reward")
        if isinstance(best_reward, (int, float)) and not isinstance(best_reward, bool):
            worse = (
                not isinstance(current_reward, (int, float))
                or isinstance(current_reward, bool)
                or float(best_reward) > float(current_reward)
            )
            if worse:
                delivered = _restore_best_candidate(workspace, current, best_checked, best_snapshot)
                delivered["host_reward"] = float(best_reward)
        else:
            best_eff = _verifier_progress_score(best_checked)
            cur_eff = _verifier_progress_score(current)
            if best_eff is not None and cur_eff is not None:
                if best_eff > cur_eff or (best_eff == cur_eff and _snapshot_workspace_files(workspace) != best_snapshot):
                    delivered = _restore_best_candidate(workspace, current, best_checked, best_snapshot)
    if delivered.get('verifier_integrity_error') or any(
        isinstance(row, dict) and row.get('required') is True and row.get('status') != 'passed'
        for row in delivered.get('verifier_results', [])
    ):
        return delivered
    reward = delivered.get("host_reward")
    if isinstance(reward, (int, float)) and not isinstance(reward, bool) and float(reward) >= 1.0 - 1e-9:
        delivered["status"] = "completed"
        delivered["reason"] = None
        delivered["partial"] = False
        return delivered
    if isinstance(reward, (int, float)) and not isinstance(reward, bool):
        delivered["status"] = "completed"
        delivered["partial"] = True
        delivered["verifier_status"] = "partial"
        if not delivered.get("reason"):
            delivered["reason"] = "verifier_failed"
        return delivered
    return delivered

def _maybe_open_reason_clarification_approval(
    workspace: Path,
    task: str,
    tested: dict[str, Any],
    current_checked: dict[str, Any],
    best_checked: dict[str, Any],
    attempt: int = 1,
    best_snapshot: _WorkspaceSnapshot | None = None,
    run_metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """When visible contract lacks reason enum and repair stagnates, open a pending approval."""
    if _contract_has_reason_enum(workspace):
        return None

    failing_checks = _extract_failing_checks(tested) or _extract_failing_checks(current_checked)
    emitted_reasons = _extract_emitted_reasons(workspace, tested)

    lowered_task = task.lower()
    policy_keywords = ("reason", "policy", "eligibility", "eligible", "refund", "coupon", "deny", "decision")
    is_policy_context = (
        any(k in lowered_task for k in policy_keywords)
        or any(any(k in check.lower() for k in policy_keywords) for check in failing_checks)
        or bool(emitted_reasons)
        or (workspace / "decisions.json").is_file()
    )
    if not is_policy_context:
        return None

    from onecode.kernel.cycle_approvals import persist_pending_approval

    best_rew = _numeric_reward(best_checked.get("host_reward"))
    tool_name = "clarify_decision_reason"
    params = {
        "task": task,
        "failing_checks": failing_checks or ["policy_decision_check"],
        "emitted_reasons": emitted_reasons,
        "stalled_reward": best_rew,
        "best_snapshot": best_snapshot or _snapshot_workspace_files(workspace),
        "run_metadata": run_metadata or {},
        "question": "Specification does not enumerate allowed reason codes. Select or specify the expected short code before continuing.",
    }
    return persist_pending_approval(workspace, tool_name, params)

def _handle_repair_budget_stop(
    workspace: Path,
    task: str,
    tested: dict[str, Any],
    current_checked: dict[str, Any],
    best_checked: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
    attempt: int,
    run_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    delivered = _deliver_best_repair(workspace, current_checked, best_checked, best_snapshot)
    delivered["repair_attempt_count"] = attempt
    approval = _maybe_open_reason_clarification_approval(
        workspace=workspace,
        task=task,
        tested=tested,
        current_checked=current_checked,
        best_checked=best_checked,
        attempt=attempt,
        best_snapshot=best_snapshot,
        run_metadata=run_metadata,
    )
    if approval is not None:
        delivered["status"] = "halted"
        delivered["reason"] = "approval_required"
        delivered["pending_approval_id"] = approval.get("id")
        delivered["pending"] = {"tool_name": approval.get("tool_name"), "params": approval.get("params")}
        delivered["approval_status"] = approval.get("status", "PENDING_APPROVAL")
        _append_repair_turn(delivered, delivered, "approval_required")
    return delivered

def apply_approved_slug_repair(
    workspace: Path,
    approval_params: dict[str, Any],
    selected_slug: str,
) -> dict[str, Any]:
    """Resume from highest-scoring snapshot, apply engineer-provided reason short code, and re-grade."""
    if not selected_slug:
        return {"status": "unchanged", "reason": "no_slug_provided"}

    best_snapshot = approval_params.get("best_snapshot")
    if isinstance(best_snapshot, dict) and best_snapshot:
        errors = _restore_workspace_snapshot(workspace, best_snapshot)
        if errors:
            return _snapshot_restore_failed({}, errors)

    emitted_reasons = approval_params.get("emitted_reasons") or _extract_emitted_reasons(workspace)
    explicit_target = approval_params.get("target_slug") or approval_params.get("replace_slug")
    failing_checks = approval_params.get("failing_checks") or []
    targets_to_replace = _select_target_slugs_to_replace(
        emitted_reasons,
        selected_slug,
        failing_checks=failing_checks,
        explicit_target=explicit_target,
    )
    skip_dirs = {".git", ".onecode", "__pycache__", ".venv", "tests"}
    modified_paths: list[str] = []

    for py_file in sorted(workspace.rglob("*.py")):
        if any(part in skip_dirs for part in py_file.relative_to(workspace).parts):
            continue
        try:
            content = py_file.read_text(encoding="utf-8")
            orig = content
            for old_reason in targets_to_replace:
                if old_reason and old_reason in content:
                    content = re.sub(
                        r"([\'\"])" + re.escape(old_reason) + r"\1",
                        r"\g<1>" + selected_slug + r"\g<1>",
                        content,
                    )
            if content != orig:
                py_file.write_text(content, encoding="utf-8")
                modified_paths.append(py_file.relative_to(workspace).as_posix())
        except (OSError, UnicodeDecodeError):
            pass

    for json_file in sorted(workspace.glob("**/decisions.json")):
        try:
            content = json_file.read_text(encoding="utf-8")
            orig = content
            for old_reason in targets_to_replace:
                if old_reason and old_reason in content:
                    content = re.sub(
                        r"([\'\"])" + re.escape(old_reason) + r"\1",
                        r"\g<1>" + selected_slug + r"\g<1>",
                        content,
                    )
            if content != orig:
                json_file.write_text(content, encoding="utf-8")
                modified_paths.append(json_file.relative_to(workspace).as_posix())
        except (OSError, UnicodeDecodeError):
            pass

    run_metadata = dict(approval_params.get("run_metadata") or {})
    if not run_metadata.get("host_verifier_path"):
        raw_verifier = run_metadata.get("host_verifier") or _resolve_host_verifier_path(workspace)
        if raw_verifier:
            run_metadata["host_verifier_path"] = str(raw_verifier)

    base_result: dict[str, Any] = {
        "status": "completed",
        "reason": None,
        "host_reward": approval_params.get("stalled_reward", 0.0),
        "modified_paths": modified_paths,
    }
    regraded = _with_sandbox_tests(base_result, workspace, run_metadata.get("sandbox_config"))
    regraded = _apply_external_host_grade(
        regraded, workspace, run_metadata, sandbox_config=run_metadata.get("sandbox_config")
    )
    new_reward = _numeric_reward(regraded.get("host_reward"))
    if new_reward is not None and new_reward >= 1.0 - 1e-9:
        regraded["status"] = "completed"
        regraded["reason"] = None
        regraded["partial"] = False
    elif new_reward is not None:
        regraded["status"] = "completed"
        regraded["partial"] = True
        regraded["reason"] = "verifier_failed" if new_reward < 1.0 else None

    return regraded

def _reset_macro_posture_if_needed(
    task: str,
    workspace: Path,
    current_checked: dict[str, Any],
    initial_snapshot: _WorkspaceSnapshot,
    run_metadata: dict[str, Any],
) -> tuple[dict[str, Any], str, bool]:
    if _snapshot_workspace_files(workspace) != initial_snapshot:
        errors = _restore_workspace_snapshot(workspace, initial_snapshot)
        if errors:
            return _snapshot_restore_failed(current_checked, errors), '', True
        regraded = _apply_external_host_grade(
            dict(current_checked),
            workspace,
            run_metadata,
            sandbox_config=run_metadata.get("sandbox_config"),
        )
        regraded["turn_history"] = current_checked.get("turn_history")
        if regraded.get("reason") != "verifier_failed":
            return regraded, "", True
        posture = _task_repair_posture(task, _numeric_reward(regraded.get("host_reward")))
        return regraded, posture, False
    return current_checked, "macro", False

def _guard_vacuous_repair_result(
    workspace: Path,
    tested: dict[str, Any],
    best_snapshot: _WorkspaceSnapshot,
) -> dict[str, Any]:
    verifiers = tested.get("verifier_results") or []
    if any(isinstance(v, dict) and v.get("reason") == "no_unittest_collected" for v in verifiers):
        errors = _restore_workspace_snapshot(workspace, best_snapshot)
        if errors:
            return _snapshot_restore_failed(tested, errors)
        guarded = dict(tested)
        guarded["status"] = "halted"
        guarded["reason"] = "verifier_failed"
        guarded["delivery_status"] = "unverified"
        return guarded
    return tested

def _obtain_validated_repair_plan(
    prompt: str,
    span_id: str,
    posture: str,
    score: float | None,
    runtime_ctx: ModelTaskRuntimeContext | None = None,
    **legacy_kwargs: Any,
) -> tuple[ModelPlan | None, dict[str, Any] | None, str | None, str | None]:
    from onecode.kernel.model_planning import traced_provider_plan_retrying

    ctx = ModelTaskRuntimeContext.coerce_keyword_call(runtime_ctx, legacy_kwargs)
    plan, failure = traced_provider_plan_retrying(
        provider=ctx.active_provider,
        task=prompt,
        model_context=ctx.model_context,
        trace_path=ctx.trace_path,
        provider_config=ctx.provider_config,
        resolved_model=ctx.resolved_model,
        http_timeout_seconds=ctx.http_timeout_seconds,
        planning_context=ctx.planning_context,
        span_id=span_id,
    )
    if failure is not None:
        failure_kind = failure.get("failure_kind")
        if failure_kind in {"invalid_model_plan", "no_actionable_plan"}:
            fmt = f"Previous turn failed with format error ({failure_kind}): {failure.get('detail') or 'Output was not a valid patch plan'}."
            return None, None, fmt, str(failure_kind)
        return None, failure, None, None
    if plan is None:
        return None, {"failure_kind": "no_actionable_plan"}, None, None

    plan = synthesize_single_asset_repair(plan, ctx.workspace)
    if plan.patches and plan.execution_steps:
        plan = ModelPlan(task=plan.task, patches=plan.patches, no_action_reason=plan.no_action_reason)
    limit = _micro_line_limit(score)
    safety_err, guidance = _validate_repair_plan_safety(plan, ctx.task, micro_patch=posture == "micro", micro_line_limit=limit)
    if safety_err is not None:
        return None, None, guidance, safety_err
    return plan, None, None, None

def _evaluate_turn_repair_governance(
    task: str,
    current_checked: dict[str, Any],
    posture: str,
    flat_rounds: int,
    is_clash: bool,
    score: float | None = None,
) -> tuple[str, bool, bool, str]:
    from onecode.kernel.terminal_runtime_policy import edit_progress

    current_score = score if score is not None else _verifier_progress_score(current_checked)
    norm_history = list(current_checked.get("turn_history") or [])
    progress = edit_progress(norm_history)
    gate_clash = is_clash and progress != "repeated_edit"
    gate_stagnant = progress == "stalled" or (flat_rounds >= 1 and not gate_clash)
    new_posture = _resolve_repair_posture(
        task,
        current_score,
        prev_posture=posture,
        flat_rounds=flat_rounds,
        is_clash=gate_clash,
        is_stagnant=gate_stagnant,
        stability_state=progress,
    )
    return new_posture, gate_clash, gate_stagnant, progress

def _init_repair_loop_state(
    result: dict[str, Any],
    task: str,
    workspace: Path,
    sandbox_config: Any | None,
    run_metadata: dict[str, Any],
    max_repair_attempts: int,
    verifier_specs: tuple[VerifierSpec, ...] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any], dict[str, Any], _WorkspaceSnapshot, _WorkspaceSnapshot, int, float | None]:
    modified = _modified_paths_from_result(result)
    _generate_missing_artifacts(task, workspace, modified)
    checked = _with_sandbox_tests(result, workspace, sandbox_config, verifier_specs=verifier_specs)
    checked = _apply_external_host_grade(checked, workspace, run_metadata, sandbox_config=sandbox_config)
    has_testable_verifier = sandbox_config is not None or bool(str(run_metadata.get("host_verifier_path") or "").strip())
    if checked.get("reason") != "verifier_failed" or max_repair_attempts <= 0 or not has_testable_verifier:
        return checked, {}, {}, {}, {}, 0, None
    current_checked = dict(checked)
    current_result = dict(result)
    best_snapshot = _snapshot_workspace_files(workspace)
    initial_snapshot = dict(best_snapshot)
    initial_history = _seed_turn_history(checked, modified)
    current_checked["turn_history"] = initial_history
    current_result["turn_history"] = initial_history
    effective_attempts = resolve_effective_repair_attempts(workspace, max_repair_attempts, run_metadata)
    prev_reward = _verifier_progress_score(checked)
    return None, current_checked, current_result, best_snapshot, initial_snapshot, effective_attempts, prev_reward

def _finish_verified_task(
    result: dict[str, Any],
    runtime_ctx: Any = None,
    *legacy_args: Any,
    **legacy_kwargs: Any,
) -> dict[str, Any]:
    ctx = ModelTaskRuntimeContext.coerce_finish_call(runtime_ctx, legacy_args, legacy_kwargs)
    finished = _finish_verified_task_impl(result, ctx)
    return _finalize_classic_result(finished, result, ctx.workspace)

def _finish_verified_task_impl(
    result: dict[str, Any], ctx: ModelTaskRuntimeContext,
) -> dict[str, Any]:
    from onecode.kernel.model_planning import execute_model_plan, failed_model_result
    from onecode.kernel.terminal_runtime_policy import edit_progress

    early, current_checked, current_result, best_snapshot, initial_snapshot, effective_attempts, prev_reward = (
        _init_repair_loop_state(
            result, ctx.task, ctx.workspace, ctx.sandbox_config, ctx.run_metadata, ctx.max_repair_attempts, ctx.verifier_specs
        )
    )
    if early is not None:
        return early
    best_checked = dict(current_checked)
    format_error_guidance: str | None = None
    flat_rounds = 0
    macro_done = False
    is_clash = False
    posture = _resolve_repair_posture(ctx.task, prev_reward)

    attempt = 1
    while attempt <= effective_attempts:
        current_score = _verifier_progress_score(current_checked)
        posture, gate_clash, gate_stagnant, _ = _evaluate_turn_repair_governance(
            task=ctx.task,
            current_checked=current_checked,
            posture=posture,
            flat_rounds=flat_rounds,
            is_clash=is_clash,
            score=current_score,
        )
        if posture == "macro" and not macro_done:
            current_checked, posture, early_exit = _reset_macro_posture_if_needed(
                ctx.task, ctx.workspace, current_checked, initial_snapshot, ctx.run_metadata
            )
            if early_exit:
                return current_checked
            current_result = dict(current_checked)
            macro_done = True
        prompt, span_id, cooldown_ms, failed_code = _build_repair_prompt_context(
            task=ctx.task,
            workspace=ctx.workspace,
            current_checked=current_checked,
            attempt=attempt,
            run_metadata=ctx.run_metadata,
            format_error_guidance=format_error_guidance,
            stalled_progress=flat_rounds >= 1,
            posture=posture,
            is_clash=gate_clash,
            is_stagnant=gate_stagnant,
        )
        plan, failure, plan_guidance, plan_err = _obtain_validated_repair_plan(
            prompt,
            span_id,
            posture,
            current_score,
            ctx,
        )
        if plan_err is not None:
            if attempt < effective_attempts:
                format_error_guidance = plan_guidance
                _append_repair_turn(current_checked, current_result, plan_err)
                attempt += 1
                continue
            final_err = "repair_plan_must_use_patches_only" if plan_err == "repair_plan_cannot_modify_tests" else plan_err
            rejected = repair_rejected_result(current_checked, ctx.run_id, final_err, repair_attempt_count=attempt)
            return _deliver_best_repair(ctx.workspace, rejected, best_checked, best_snapshot)
        if failure is not None:
            failed_model = _enrich_failed_model_with_repair_state(
                failed_model_result(ctx.model_context, failure),
                current_checked,
                attempt,
            )
            best_reward = _verifier_progress_score(best_checked)
            failed_reward = _verifier_progress_score(failed_model)
            if best_reward is not None and (failed_reward is None or best_reward > failed_reward):
                return _deliver_best_repair(ctx.workspace, failed_model, best_checked, best_snapshot)
            return failed_model
        assert plan is not None
        repair_metadata = _build_repair_metadata(ctx.run_metadata, failed_code, attempt, cooldown_ms)
        repaired = execute_model_plan(plan, **ctx.execute_plan_kwargs(run_metadata=repair_metadata))
        merged = merge_repair_result(current_result, repaired, repair_attempt_count=attempt, workspace=ctx.workspace)
        if repaired.get("status") != "completed":
            errors = _restore_workspace_snapshot(ctx.workspace, best_snapshot)
            if errors:
                return _snapshot_restore_failed(merged, errors)
            _append_repair_turn(current_checked, current_result, str(repaired.get("reason") or "repair_execution_failed"))
            attempt += 1
            continue
        tested = _with_sandbox_tests(merged, ctx.workspace, ctx.sandbox_config, verifier_specs=ctx.verifier_specs)
        tested = _apply_external_host_grade(
            tested, ctx.workspace, ctx.run_metadata, sandbox_config=ctx.sandbox_config
        )
        tested = _guard_vacuous_repair_result(ctx.workspace, tested, best_snapshot)
        if tested.get("reason") != "verifier_failed":
            return tested
        (
            current_checked,
            best_checked,
            best_snapshot,
            prev_reward,
            flat_rounds,
            effective_attempts,
            stop,
        ) = _apply_scored_repair(
            ctx.workspace,
            tested,
            best_checked,
            best_snapshot,
            prev_reward,
            flat_rounds,
            effective_attempts,
            max_budget=ctx.max_repair_attempts,
        )
        cur_history = list(current_checked.get("turn_history") or [])
        new_state = edit_progress(cur_history)
        tested_rew = _verifier_progress_score(tested)
        best_rew = _verifier_progress_score(best_checked)
        regressed_cmp = isinstance(tested.get("verification_comparison"), dict) and bool(tested["verification_comparison"].get("regressed"))
        is_clash = bool(tested_rew is not None and best_rew is not None and tested_rew < best_rew) or (new_state == "repeated_edit") or regressed_cmp
        current_result = dict(current_checked)
        if stop:
            return _handle_repair_budget_stop(
                ctx.workspace, ctx.task, tested, current_checked, best_checked, best_snapshot, attempt, ctx.run_metadata
            )
        attempt += 1
    delivered = _deliver_best_repair(ctx.workspace, current_checked, best_checked, best_snapshot)
    delivered["repair_attempt_count"] = max(int(delivered.get("repair_attempt_count") or 0), attempt - 1)
    return delivered

def _run_model_task_repair_loop(
    result: dict[str, Any],
    runtime_ctx: Any = None,
    *legacy_args: Any,
    **legacy_kwargs: Any,
) -> dict[str, Any]:
    ctx = ModelTaskRuntimeContext.coerce_repair_loop_call(runtime_ctx, legacy_args, legacy_kwargs)
    finished = _run_model_task_repair_loop_impl(result, ctx)
    return _finalize_classic_result(finished, result, ctx.workspace)

def _run_model_task_repair_loop_impl(
    result: dict[str, Any], ctx: ModelTaskRuntimeContext,
) -> dict[str, Any]:
    from onecode.kernel.model_guidance import repair_prompt
    from onecode.kernel.model_planning import execute_model_plan, failed_model_result, traced_provider_plan

    failed_result = dict(result)
    failed_result["turn_history"] = _seed_turn_history(failed_result)
    effective_attempts = resolve_effective_repair_attempts(
        ctx.workspace, ctx.max_repair_attempts, ctx.run_metadata
    )
    format_error_guidance: str | None = None
    for attempt in range(1, effective_attempts + 1):
        failed_status = failed_result.get("status_code") or failed_result.get("task_status_code")
        failed_code = int(failed_status) if failed_status is not None else 32
        if attempt >= 2:
            failed_code = 47
        scenario = "verifier_failure" if failed_result.get("status") == "verifier_failed" else "provider_failure"
        cooldown_ms = _compute_repair_cooldown(ctx.run_metadata, attempt, failed_code, scenario)
        if cooldown_ms > 0:
            time.sleep(cooldown_ms / 1000.0)
        repair_task_prompt = repair_prompt(
            ctx.task,
            {**failed_result, "workspace_files": _src_files_for_repair(ctx.workspace)},
            workspace=ctx.workspace,
        )
        if format_error_guidance:
            repair_task_prompt += f"\n\nCRITICAL FIX FROM PREVIOUS TURN FORMAT ERROR:\n{format_error_guidance}\nYou must output valid JSON with a 'patches' list only."
        repair_plan, failure = traced_provider_plan(
            provider=ctx.active_provider,
            task=repair_task_prompt,
            model_context=ctx.model_context,
            trace_path=ctx.trace_path,
            provider_config=ctx.provider_config,
            resolved_model=ctx.resolved_model,
            http_timeout_seconds=ctx.http_timeout_seconds,
            planning_context=ctx.planning_context,
            span_id=f"model-repair-{attempt}",
        )
        if failure is not None:
            failure_kind = failure.get("failure_kind")
            if attempt < effective_attempts and failure_kind in {"invalid_model_plan", "no_actionable_plan"}:
                format_error_guidance = f"Previous turn failed with format error ({failure_kind}): {failure.get('detail') or 'Output was not a valid patch plan'}."
                hist = list(failed_result.get("turn_history") or [])
                hist.append({
                    "turn_id": len(hist) + 1,
                    "branch_name": _TURN_LABELS[len(hist) % len(_TURN_LABELS)],
                    "status": "halted",
                    "reason": failure_kind,
                    "modified_files": [],
                })
                failed_result = dict(failed_result)
                failed_result["turn_history"] = hist
                continue
            failed_model = failed_model_result(ctx.model_context, failure)
            return _enrich_failed_model_with_repair_state(failed_model, failed_result, attempt)
        assert repair_plan is not None
        repair_plan = synthesize_single_asset_repair(repair_plan, ctx.workspace)
        safety_err, guidance = _validate_repair_plan_safety(repair_plan, ctx.task)
        if safety_err is not None:
            if attempt < effective_attempts:
                format_error_guidance = guidance
                hist = list(failed_result.get("turn_history") or [])
                hist.append({
                    "turn_id": len(hist) + 1,
                    "branch_name": _TURN_LABELS[len(hist) % len(_TURN_LABELS)],
                    "status": "halted",
                    "reason": safety_err,
                    "modified_files": [],
                })
                failed_result = dict(failed_result)
                failed_result["turn_history"] = hist
                continue
            return repair_rejected_result(
                failed_result,
                ctx.run_id,
                safety_err,
                repair_attempt_count=attempt,
            )
        repair_metadata = _apply_repair_state_interventions(
            ctx.run_metadata,
            failed_code,
            attempt,
            cooldown_ms,
            extra={
                "model_plan_task": repair_plan.task,
                "model_plan_asset_count": len(repair_plan.assets),
                "model_plan_patch_count": len(repair_plan.patches),
                "model_plan_execution_step_count": len(repair_plan.execution_steps),
                "repair_of_run_id": ctx.run_id,
            },
        )
        repair_result = execute_model_plan(
            repair_plan,
            **ctx.execute_plan_kwargs(run_metadata=repair_metadata),
        )
        merged = merge_repair_result(failed_result, repair_result, repair_attempt_count=attempt, workspace=ctx.workspace)
        if repair_result.get("status") == "completed":
            return _with_sandbox_tests(merged, ctx.workspace, ctx.sandbox_config, verifier_specs=ctx.verifier_specs)
        has_testable_verifier = ctx.sandbox_config is not None
        if has_testable_verifier and (repair_result.get("completed_count", 0) > 0 or _modified_paths_from_result(repair_result)):
            provisional = dict(merged)
            provisional["status"] = "completed"
            provisional["reason"] = None
            verified = _with_sandbox_tests(provisional, ctx.workspace, ctx.sandbox_config, verifier_specs=ctx.verifier_specs)
            if verified.get("status") == "completed" and verified.get("reason") is None:
                verified["repaired"] = True
                return verified
        failed_result = merged
    has_testable_verifier = ctx.sandbox_config is not None
    if has_testable_verifier and failed_result.get("status") != "completed":
        provisional = dict(failed_result)
        provisional["status"] = "completed"
        provisional["reason"] = None
        verified = _with_sandbox_tests(provisional, ctx.workspace, ctx.sandbox_config, verifier_specs=ctx.verifier_specs)
        if verified.get("status") == "completed" and verified.get("reason") is None:
            verified["repaired"] = True
            return verified
        for key in ("host_reward", "container_id", "container_image", "container_arch"):
            if key in verified and key not in failed_result:
                failed_result[key] = verified[key]
    return failed_result

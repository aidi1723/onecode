"""Multi-file batch read_file and atomic multi-hunk patch execution helpers."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import hashlib
import os
from typing import Any

from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.terminal_prompt_projection import (
    _missing_read_path_hint,
    _finalize_read_recoveries,
    _prepare_read_history,
    _classify_projected_recoveries,
    _is_repair_read_target,
    _read_history_event,
    read_projection_limit_message,
    _src_prefix_hint,
)
from onecode.kernel.terminal_static_contracts import (
    _compute_cross_module_conduction,
    _detect_broken_exported_symbols,
    _find_python_undefined_names,
    _format_undefined_names_warning,
    _refresh_signature_drift,
)


def _inc_telemetry(session: Any, gate_key: str) -> None:
    telemetry = getattr(session, "rule_telemetry", None)
    if isinstance(telemetry, dict):
        bucket = telemetry.setdefault(gate_key, {"triggers": 0})
        bucket["triggers"] = int(bucket.get("triggers", 0)) + 1


def _resolve_obs_cls(obs_cls: type[Any] | None) -> type[Any]:
    if obs_cls is not None:
        return obs_cls
    from onecode.kernel.terminal_loop import TerminalObservation

    return TerminalObservation


def _coalesce_line_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent inclusive 1-based line intervals."""
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 1:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


MAX_BATCH_READ_FILE_BYTES = 2 * 1024 * 1024


def _read_coalesced_file_ranges(
    target: Any,
    rel_p: str,
    bounds: list[tuple[int | None, int | None]],
    *,
    workspace_root: Any | None = None,
) -> tuple[set[int], str, str, str | None, int]:
    """Read a file once and render a coalesced excerpt for one or more requested bounds."""
    if workspace_root is not None:
        with PathGuard.open_contained(target, workspace_root) as handle:
            raw = handle.read(MAX_BATCH_READ_FILE_BYTES + 1)
    else:
        raw = target.read_bytes()
    if len(raw) > MAX_BATCH_READ_FILE_BYTES:
        raise ValueError(f"file exceeds {MAX_BATCH_READ_FILE_BYTES} byte read limit")
    version = hashlib.sha256(raw).hexdigest()
    lines = raw.decode("utf-8").splitlines()
    total = len(lines)
    if total == 0:
        return set(), "", version, "empty_file", 0
    valid: list[tuple[int, int]] = []
    for start_line, raw_end in bounds:
        start = max(1, start_line or 1)
        eff_end = raw_end if raw_end is not None else (start + 300)
        end = min(total, eff_end)
        if start <= end:
            valid.append((start, end))
    if not valid:
        return set(), "", version, "range_out_of_bounds", total
    spans = _coalesce_line_intervals(valid)
    requested: set[int] = set()
    selected: list[str] = []
    for s, e in spans:
        requested.update(range(s, e + 1))
        selected.extend(f"{num:4d} | {lines[num - 1]}" for num in range(s, e + 1))
    if len(spans) == 1:
        s, e = spans[0]
        header = f"## {rel_p} (lines {s}-{e} of {total})"
    else:
        range_str = ", ".join(f"{s}-{e}" for s, e in spans)
        header = f"## {rel_p} (merged lines {range_str} of {total})"
    excerpt = header + "\n" + "\n".join(selected)
    return requested, excerpt, version, None, total


def _collect_batch_read_items(action: Any) -> list[tuple[str, int | None, int | None]]:
    """Collect up to 4 deduplicated batch read items with optional per-file line bounds."""
    default_start = getattr(action, "start_line", None)
    default_end = getattr(action, "end_line", None)
    raw_ranges = getattr(action, "read_ranges", ()) or ()
    items: list[tuple[str, int | None, int | None]] = []
    if raw_ranges:
        seen_ranges: set[tuple[str, int | None, int | None]] = set()
        for entry in raw_ranges:
            norm = str(entry.get("path") or "").strip()
            if not norm:
                continue
            s = entry.get("start_line")
            e = entry.get("end_line")
            s_eff = s if s is not None else default_start
            e_eff = e if e is not None else default_end
            key = (norm, s_eff, e_eff)
            if key in seen_ranges:
                continue
            seen_ranges.add(key)
            items.append((norm, s_eff, e_eff))
            if len(items) >= 4:
                break
        return items
    seen: set[str] = set()
    for raw in getattr(action, "paths", ()) or ():
        norm = str(raw or "").strip()
        if norm and norm not in seen:
            seen.add(norm)
            items.append((norm, default_start, default_end))
            if len(items) >= 4:
                break
    return items


def _group_batch_read_targets(
    workspace: Any,
    resolved_targets: list[tuple[str, Any, int | None, int | None]],
) -> tuple[list[str], dict[str, tuple[Any, list[tuple[int | None, int | None]]]], list[str], list[dict[str, Any]]]:
    """Group existing batch targets by canonical workspace-relative path."""
    ordered_paths: list[str] = []
    grouped: dict[str, tuple[Any, list[tuple[int | None, int | None]]]] = {}
    notes: list[str] = []
    failure_events: list[dict[str, Any]] = []
    seen_missing: set[str] = set()
    ws_resolved = workspace.resolve()
    for rel_p, target, start_line, raw_end in resolved_targets:
        if not target.is_file():
            if rel_p not in seen_missing:
                seen_missing.add(rel_p)
                hint = _missing_read_path_hint(workspace, rel_p)
                notes.append(hint or f"File '{rel_p}' does not exist.")
                failure_events.append({"path": rel_p, "kind": "failure", "delivered": False})
            continue
        try:
            canon = target.resolve().relative_to(ws_resolved).as_posix()
        except (OSError, ValueError) as ex:
            notes.append(f"Error reading '{rel_p}': {ex}")
            failure_events.append({"path": rel_p, "kind": "failure", "delivered": False})
            continue
        if canon not in grouped:
            ordered_paths.append(canon)
            grouped[canon] = (target, [(start_line, raw_end)])
        else:
            grouped[canon][1].append((start_line, raw_end))
    return ordered_paths, grouped, notes, failure_events


def execute_batch_read_observation(
    session: Any,
    action: Any,
    *,
    obs_cls: type[Any] | None = None,
    check_read_gate: Callable[..., Any] | None = None,
) -> Any:
    """Read up to 4 deduplicated workspace files/ranges in one batch turn with PathGuard validation."""
    obs_factory = _resolve_obs_cls(obs_cls)
    batch_items = _collect_batch_read_items(action)
    if not batch_items:
        return obs_factory(action_type="read_file", status="error", reason="empty_path", stderr="Paths cannot be empty.")

    resolved_targets: list[tuple[str, Any, int | None, int | None]] = []
    for rel_p, item_start, item_end in batch_items:
        try:
            target = PathGuard.resolve_read_target(session.workspace, rel_p)
        except PathGuardError as ex:
            return obs_factory(
                action_type="read_file",
                status="blocked",
                reason="sensitive_read_denied",
                stderr=f"Access denied: {ex}.",
            )
        resolved_targets.append((rel_p, target, item_start, item_end))

    ordered_paths, grouped, notes, failure_events = _group_batch_read_targets(session.workspace, resolved_targets)
    ws_root = session.workspace.resolve()
    reads: list[tuple[dict[str, Any], str]] = []
    for rel_p in ordered_paths:
        target, bounds = grouped[rel_p]
        try:
            requested, excerpt, version, item_reason, total_lines = _read_coalesced_file_ranges(
                target, rel_p, bounds, workspace_root=ws_root,
            )
            if item_reason is not None:
                notes.append(f"'{rel_p}': {item_reason}; file has {total_lines} lines.")
                failure_events.append({"path": rel_p, "kind": "failure", "reason": item_reason,
                                       "new_line_count": 0, "delivered": False})
                continue
            read = _prepare_read_history(session, target, requested, version)
            rel_p = read["path"]
        except (OSError, UnicodeError, ValueError) as ex:
            notes.append(f"Error reading '{rel_p}': {ex}")
            failure_events.append({"path": rel_p, "kind": "failure", "delivered": False})
            continue
        if _is_repair_read_target(session, target):
            read["kind"] = "repair_recovery"
        reads.append((read, excerpt))

    if not reads:
        reasons = {event.get("reason", "file_not_found") for event in failure_events}
        failure_reason = next(iter(reasons)) if len(reasons) == 1 else "read_error"
        return obs_factory(action_type="read_file", status="error", reason=failure_reason,
                           stderr="\n".join(notes) or "None of the requested batch files exist.",
                           read_events=tuple(failure_events))

    _classify_projected_recoveries(session, action, reads)
    from onecode.kernel.terminal_read_effort import charge_read_effort

    effort_stop = charge_read_effort(session, [read for read, _ in reads])
    if effort_stop and not any(read['kind'] == 'repair_recovery' for read, _ in reads):
        stopped_events = [_read_history_event(session, read, delivered=False) for read, _ in reads]
        return obs_factory(action_type="read_file", read_events=tuple(stopped_events + failure_events), **effort_stop)
    if effort_stop:
        # A mixed batch cannot revoke the existing one-shot repair path, or use
        # that exemption to renew exhausted siblings' ordinary paging allowance.
        notes.append(effort_stop['stderr'])
        for read, _ in reads:
            if read['kind'] != 'repair_recovery':
                read['suppressed'] = True
    any_repair = any(r["kind"] == "repair_recovery" for r, _ in reads)
    if any_repair:
        session.repair_read_exemption = ""
        session.consecutive_read_stalls = 0
        for read, _ in reads:
            if read["kind"] == "repair_recovery":
                session.file_redundant_reads[read["path"]] = 0
    any_progress = any(bool(r.get("visible_new_lines")) for r, _ in reads)
    any_limited = any(r["kind"] == "projection_limited" for r, _ in reads)
    any_recovery = any(r["kind"] in {"context_recovery", "repair_recovery"} for r, _ in reads)
    first = reads[0][0]
    repeated = [r for r, _ in reads if r["kind"] == "same_version_repeat"]
    if not any_progress and not any_recovery and not any_limited and check_read_gate is not None:
        gate_obs = check_read_gate(session, replace(action, path=first["path"]), gains_new_lines=False,
                                   requested=first["requested"])
        if gate_obs is not None:
            for read in repeated[1:]:
                p = read["path"]
                session.file_redundant_reads[p] = session.file_redundant_reads.get(p, 0) + 1
            gate_events = [_read_history_event(session, r, delivered=False) for r, _ in reads]
            return replace(gate_obs, read_events=tuple(gate_events + failure_events))

    for read in repeated:
        p = read["path"]
        session.file_redundant_reads[p] = session.file_redundant_reads.get(p, 0) + 1
    max_rec = max((session.file_redundant_reads[r["path"]] for r in repeated), default=0)
    if any_progress:
        session.consecutive_read_stalls = 0
    elif not any_recovery and not any_limited:
        session.consecutive_read_stalls += 1
    session.last_read_signature = "|".join(r["path"] for r, _ in reads)
    session.last_read_lines = set(first["requested"])
    session.consecutive_file_reads = 1

    status: str = "ok"
    reason: str | None = None
    if not any_progress and not any_recovery and any_limited:
        status, reason = "error", "read_projection_limited"
    if not any_progress and not any_recovery and not any_limited:
        if max_rec >= 3 or session.consecutive_read_stalls >= 3:
            status, reason = "halted", "stagnation_loop"
        elif max_rec >= 2:
            status, reason = "error", "repeated_read"
        if reason:
            notes.append("Stagnation warning: batch targets repeat unchanged, previously read lines. "
                         "Apply a patch, run verification, read a genuinely new range, or submit 'finish'.")

    excerpts: list[str] = []
    events: list[dict[str, Any]] = []
    for read, excerpt in reads:
        suppress = status == "halted" or bool(read.get("suppressed"))
        if read["kind"] == "projection_limited":
            notes.append(f"'{read['path']}': {read_projection_limit_message(excerpt)}")
        elif suppress:
            notes.append(f"Read view withheld by the exploration limit: '{read['path']}'." if effort_stop else
                         f"Repeated unchanged range omitted: '{read['path']}'. Other new batch results remain available.")
        else:
            excerpts.append(excerpt)
            if read["kind"] == "context_recovery":
                notes.append(f"Context recovery for '{read['path']}'; previously read lines, not new exploration.")
        events.append(_read_history_event(session, read, delivered=not suppress))
    result = obs_factory(action_type="read_file", status=status, reason=reason, output="\n\n".join(excerpts),
                         stderr="\n".join(notes), read_events=tuple(events + failure_events))
    _finalize_read_recoveries(session, action, result)
    return result


def _validate_atomic_patch_hunks(
    session: Any,
    hunks: list[dict[str, str]],
    obs_factory: type[Any],
) -> tuple[list[dict[str, str]], Any | None]:
    normalized: list[dict[str, str]] = []
    if not 1 <= len(hunks) <= 12 or any(not isinstance(h, dict) for h in hunks):
        return [], obs_factory(action_type="patch", status="error", reason="invalid_action", stderr="patches requires 1 to 12 valid hunks")
    for raw_hunk in hunks:
        p = str(raw_hunk.get("path") or "").strip()
        sb = str(raw_hunk.get("search_block") or "")
        rb = str(raw_hunk.get("replace_block") or "")
        if not p:
            return [], obs_factory(action_type="patch", status="error", reason="empty_path", stderr="Patch hunk path cannot be empty.")
        if is_any_test_path(p, workspace=session.workspace):
            return [], obs_factory(
                action_type="patch",
                status="blocked",
                reason="preset_test_immutable",
                stderr=(
                    f"Anti-tamper protection active: Modification of test files ({p}) is strictly prohibited "
                    "across all languages. Patch implementation files instead."
                ),
            )
        protected: frozenset[str] = getattr(session, "protected_files", frozenset())
        if protected:
            try:
                norm = PathGuard.resolve_target(session.workspace, p).relative_to(session.workspace).as_posix()
            except (PathGuardError, ValueError):
                norm = p.replace("\\", "/").lstrip("./")
            base = norm.rsplit("/", 1)[-1]
            hit = next((entry for entry in sorted(protected) if (norm == entry if "/" in entry else base == entry)), None)
            if hit is not None:
                return [], obs_factory(
                    action_type="patch",
                    status="blocked",
                    reason="scope_violation",
                    stderr=f"Protected file policy active: user task forbids modifying '{hit}'.",
                )
        if sb:
            hint = _src_prefix_hint(session.workspace, p)
            if hint is not None:
                return [], obs_factory(action_type="patch", status="error", reason="patch_target_not_found", stderr=hint)
        normalized.append({"path": p, "search_block": sb, "replace_block": rb})
    if not normalized:
        return [], obs_factory(action_type="patch", status="error", reason="empty_patch", stderr="No valid patch hunks provided.")
    if session.tool_registry.get("patch_text") is None and any(h["search_block"] for h in normalized):
        return [], obs_factory(action_type="patch", status="error", reason="tool_not_found", stderr="patch_text tool is missing.")
    if session.tool_registry.get("write_text") is None and any(not h["search_block"] and h["replace_block"] for h in normalized):
        return [], obs_factory(action_type="patch", status="error", reason="tool_not_found", stderr="write_text tool is missing.")
    return normalized, None


def _restore_pre_transaction_bytes(
    session: Any,
    pre_bytes: dict[str, bytes | None],
    pre_modes: dict[str, int] | None = None,
    created_dirs: set[str] | None = None,
) -> list[str]:
    from onecode.kernel.workspace_snapshot import (
        _contained_parent,
        _remove_at,
        _safe_write_contained_file,
    )

    root = session.workspace.resolve()
    errors: list[str] = []
    for rel, raw in pre_bytes.items():
        try:
            if raw is None:
                with _contained_parent(root, rel) as (parent, name):
                    _remove_at(parent, name)
                for snap in (getattr(session, "snapshot", None), getattr(session, "_gate_snapshot", None)):
                    if snap is not None and hasattr(snap, "_created_files"):
                        snap._created_files.discard(rel)
            else:
                mode = (pre_modes or {}).get(rel, 0o644)
                _safe_write_contained_file(root, rel, raw, mode=mode)
        except (OSError, ValueError) as ex:
            errors.append(f"{rel}: {ex}")
    if created_dirs:
        for rel_dir in sorted(created_dirs, key=lambda p: (p.count("/"), p), reverse=True):
            try:
                with _contained_parent(root, rel_dir) as (parent, name):
                    os.rmdir(name, dir_fd=parent)
            except OSError:
                continue
    session._last_write_undo.clear()
    if errors:
        session._candidate_restore_error = True
    return errors


def _bounded_patch_context(ctx: dict[str, Any], max_chars: int = 700) -> tuple[str, int, int]:
    """Keep a contiguous window around the match; line spans describe the displayed excerpt."""
    lines = str(ctx.get("excerpt") or "").splitlines()
    if not lines:
        return "", 0, 0
    first_line = int(ctx.get("start_line") or 1)
    match_start = int(ctx.get("match_start_line") or (first_line + (len(lines) - 1) // 2))
    match_end = int(ctx.get("match_end_line") or match_start)
    start = max(0, min(len(lines) - 1, match_start - first_line))
    end = max(start, min(len(lines) - 1, match_end - first_line))
    used = len("\n".join(lines[start:end + 1]))
    if used > max_chars:
        start = end = (start + end) // 2
        used = len(lines[start])
        if used > max_chars:
            return lines[start][:max_chars - 1] + "…", first_line + start, first_line + end
    left_open, right_open = True, True
    while left_open or right_open:
        if left_open:
            cost = len(lines[start - 1]) + 1 if start > 0 else max_chars + 1
            if used + cost <= max_chars:
                start -= 1
                used += cost
            else:
                left_open = False
        if right_open:
            cost = len(lines[end + 1]) + 1 if end + 1 < len(lines) else max_chars + 1
            if used + cost <= max_chars:
                end += 1
                used += cost
            else:
                right_open = False
    return "\n".join(lines[start:end + 1]), first_line + start, first_line + end


def format_patch_failure_detail(res: dict[str, Any]) -> str:
    """Format syntax detail, ambiguity candidates, and bounded closest-match context."""
    parts: list[str] = []
    detail = str(res.get("detail") or "").strip()
    if detail:
        parts.append(detail)
    candidates = res.get("candidate_locations")
    if isinstance(candidates, list) and candidates:
        spans = [f"lines {item['start_line']}-{item['end_line']}" for item in candidates[:5]]
        count = res.get("match_count") or len(candidates)
        parts.append(f"Candidate locations (showing {len(spans)} of {count}): {', '.join(spans)}")
    ctx = res.get("closest_context")
    if isinstance(ctx, dict) and ctx.get("found"):
        excerpt, start_line, end_line = _bounded_patch_context(ctx)
        if excerpt:
            parts.append(f"Closest context (lines {start_line}-{end_line}):\n{excerpt}")
    return "\n".join(parts)


def execute_atomic_multi_patch(
    session: Any,
    action: Any,
    *,
    obs_cls: type[Any] | None = None,
    reset_stall_fn: Callable[..., Any] | None = None,
) -> Any:
    """Apply up to 12 patch hunks transactionally with full pre-transaction rollback on failure."""
    obs_factory = _resolve_obs_cls(obs_cls)
    raw_hunks = [dict(h) for h in (getattr(action, "patches", ()) or ())]
    hunks, validation_err = _validate_atomic_patch_hunks(session, raw_hunks, obs_factory)
    if validation_err is not None:
        return validation_err

    # Authorize original requested paths before capturing any rollback bytes.
    # An outside-workspace path must never become a local-looking rollback key.
    resolved_targets = []
    for h in hunks:
        try:
            resolved_targets.append(PathGuard.resolve_target(session.workspace, h["path"]))
        except PathGuardError as ex:
            return obs_factory(action_type="patch", status="blocked", reason="workspace_escape_denied", stderr=str(ex))

    pre_bytes: dict[str, bytes | None] = {}
    pre_modes: dict[str, int] = {}
    created_dirs: set[str] = set()
    ordered_rels: list[str] = []
    root = session.workspace.resolve()
    for h, resolved in zip(hunks, resolved_targets):
        p = h["path"]
        rel = resolved.relative_to(root).as_posix()
        if rel not in pre_bytes:
            ordered_rels.append(rel)
            try:
                if resolved.is_file():
                    raw = resolved.read_bytes()
                    pre_modes[rel] = resolved.stat(follow_symlinks=False).st_mode & 0o777
                else:
                    raw = None
                    parent = resolved.parent
                    while parent != root and not parent.exists():
                        created_dirs.add(parent.relative_to(root).as_posix())
                        parent = parent.parent
            except OSError:
                raw = None
            pre_bytes[rel] = raw
            session.snapshot.record_before_write(p)
            session._gate_snapshot.record_before_write(p)
            if rel not in session._baseline_bytes_by_path and raw is not None:
                session._baseline_bytes_by_path[rel] = raw
                session.existed_before_write.add(rel)
    session._last_write_undo = dict(pre_bytes)

    patch_tool = session.tool_registry.get("patch_text")
    write_tool = session.tool_registry.get("write_text")
    summaries: list[str] = []
    for k, h in enumerate(hunks):
        p, sb, rb = h["path"], h["search_block"], h["replace_block"]
        try:
            if not sb and rb:
                res = write_tool.execute({"path": p, "content": rb}, session.workspace)
            else:
                res = patch_tool.execute({"path": p, "search_block": sb, "replace_block": rb}, session.workspace)
            if res.get("status") not in {"ok", "completed"}:
                err_reason = str(res.get("reason") or "patch_failed")
                extra_detail = format_patch_failure_detail(res)
                restore_errors = _restore_pre_transaction_bytes(session, pre_bytes, pre_modes, created_dirs)
                session.repair_read_exemption = p
                rb_note = f"\nRollback errors: {'; '.join(restore_errors)}" if restore_errors else ""
                detail_suffix = (
                    "\nDiagnostics below refer to the intermediate file version before rollback. "
                    "Read the restored current file before patching again.\n" + extra_detail
                ) if extra_detail else ""
                return obs_factory(
                    action_type="patch",
                    status="error",
                    reason="read_error" if restore_errors else err_reason,
                    stderr=f"Atomic multi-patch rolled back at hunk {k + 1}/{len(hunks)} ('{p}'): {err_reason}{rb_note}{detail_suffix}",
                )
            summaries.append(str(res.get("summary") or f"Patched {p}"))
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as ex:
            restore_errors = _restore_pre_transaction_bytes(session, pre_bytes, pre_modes, created_dirs)
            session.repair_read_exemption = p
            rb_note = f"; rollback errors: {'; '.join(restore_errors)}" if restore_errors else ""
            return obs_factory(
                action_type="patch",
                status="error",
                reason="read_error" if restore_errors else "patch_failed",
                stderr=f"Atomic multi-patch rolled back at hunk {k + 1}/{len(hunks)} ('{p}'): {ex}{rb_note}",
            )

    from onecode.kernel.terminal_tamper_guard import _rust_inline_test_section_modified

    for rel in ordered_rels:
        if not rel.endswith(".rs"):
            continue
        before_raw = pre_bytes.get(rel)
        if before_raw is None:
            continue
        target_rs = root / rel
        if not target_rs.is_file():
            continue
        after_text = target_rs.read_text(encoding="utf-8", errors="replace")
        if _rust_inline_test_section_modified(before_raw.decode("utf-8", errors="replace"), after_text):
            _restore_pre_transaction_bytes(session, pre_bytes, pre_modes, created_dirs)
            session.test_mutation_attempted = True
            return obs_factory(
                action_type="patch",
                status="blocked",
                reason="preset_test_immutable",
                stderr=(
                    f"Anti-tamper protection active: Modification of inline Rust #[cfg(test)] block in "
                    f"({rel}) is strictly prohibited. Patch implementation code only."
                ),
            )

    extra_notes: list[str] = []
    for rel in ordered_rels:
        _refresh_signature_drift(session, rel)
        export_warn = _detect_broken_exported_symbols(session, rel)
        conduction = _compute_cross_module_conduction(session, rel)
        undef_warn = _format_undefined_names_warning(rel, _find_python_undefined_names(session.workspace / rel))
        for note in (export_warn, conduction, undef_warn):
            if note:
                extra_notes.append(note)

    if len(hunks) >= 2:
        _inc_telemetry(session, "atomic_multi_patch")
    return obs_factory(
        action_type="patch",
        status="ok",
        output="; ".join(summaries) + "".join(extra_notes),
    )

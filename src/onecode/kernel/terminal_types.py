"""Core data models, constants, and action parsing for terminal sessions."""
from __future__ import annotations

import json
import re
import shlex

from dataclasses import (
    dataclass,
    field,
)
from onecode.kernel.terminal_applied_source import AppliedPatchSource
from typing import (
    Any,
    Mapping,
)


@dataclass(frozen=True)
class TerminalAction:
    """An action emitted by the agent model during a terminal turn."""
    action_type: str  # "command", "patch", "read_file", "write_file", "finish"
    command: tuple[str, ...] = field(default_factory=tuple)
    path: str = ""
    search_block: str = ""
    replace_block: str = ""
    content: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    explanation: str = ""
    paths: tuple[str, ...] = field(default_factory=tuple)
    patches: tuple[dict[str, str], ...] = field(default_factory=tuple)
    validation_error: str = ""
    read_ranges: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"action_type": self.action_type}
        if self.command:
            data["command"] = list(self.command)
        if self.path:
            data["path"] = self.path
        if len(self.paths) > 1:
            data["paths"] = list(self.paths)
        if self.read_ranges:
            data["read_ranges"] = [dict(r) for r in self.read_ranges]
        if self.patches:
            data["patches"] = [dict(p) for p in self.patches]
        if self.search_block:
            data["search_block"] = self.search_block
        if self.replace_block or (self.action_type == "patch" and self.search_block):
            data["replace_block"] = self.replace_block
        if self.content is not None:
            data["content"] = self.content
        if self.start_line is not None:
            data["start_line"] = self.start_line
        if self.end_line is not None:
            data["end_line"] = self.end_line
        if self.explanation:
            data["explanation"] = self.explanation
        if self.validation_error:
            data["validation_error"] = self.validation_error
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TerminalAction:
        action_type = str(data.get("action_type") or data.get("action") or "finish").strip().lower()
        if action_type in {"write_file", "write_text", "create_file"}:
            action_type = "write_file"
        elif action_type in {"locate_symbol", "find_symbol", "symbol", "find_definition"}:
            action_type = "locate_symbol"
        raw_cmd = data.get("command", data.get("cmd", data.get("argv", [])))
        if raw_cmd is None and action_type != 'command':
            raw_cmd = []
        if not isinstance(raw_cmd, (str, list, tuple)):
            return cls("invalid_action", validation_error="command must be an argument list or command string")
        cmd = raw_cmd
        if isinstance(cmd, str):
            try:
                cmd = shlex.split(cmd)
            except ValueError as exc:
                return cls("invalid_action", validation_error=f"invalid command quoting: {exc}")
        elif not isinstance(cmd, (list, tuple)):
            cmd = []

        content = data["content"] if "content" in data else data.get("text")
        target_path = str(data.get("path") or data.get("symbol") or data.get("name") or "").strip()

        def reject(message: str) -> TerminalAction:
            return cls("invalid_action", validation_error=message)

        if action_type == "write_file" and "content" not in data and "text" not in data:
            return reject("write_file requires explicit content or text (empty string is allowed)")
        for key in ("path", "search_block", "replace_block", "content", "text"):
            used_fields = {"command": set(), "finish": set(), "read_file": {"path"},
                           "locate_symbol": {"path"}, "write_file": {"path", "content", "text"},
                           "patch": {"path", "search_block", "replace_block"}}.get(action_type, set())
            if data.get(key) is None and key not in used_fields:
                continue
            if key in data and not isinstance(data[key], str):
                return reject(f"{key} must be a string")
        if any(not isinstance(token, str) for token in cmd) or (cmd and not cmd[0]):
            return reject("command requires a nonempty executable and string arguments")
        ranges, range_err = _parse_line_bounds(data)
        if range_err:
            return reject(range_err)

        raw_paths = data.get("paths")
        raw_read_ranges = data.get("read_ranges")
        parsed_paths, parsed_read_ranges, paths_err = _parse_read_paths(
            raw_paths, raw_read_ranges, ranges, target_path,
        )
        if paths_err:
            return reject(paths_err)
        if not target_path and parsed_paths:
            target_path = parsed_paths[0]
        if len(parsed_paths) == 1 and len(parsed_read_ranges) == 1:
            if ranges["start_line"] is None:
                ranges["start_line"] = parsed_read_ranges[0].get("start_line")
            if ranges["end_line"] is None:
                ranges["end_line"] = parsed_read_ranges[0].get("end_line")

        raw_patches = data.get("patches", data.get("edits"))
        if action_type == "patch" and raw_patches is None and data.get("search_block") and "replace_block" not in data:
            return reject("patch requires explicit replace_block (empty string is allowed)")
        parsed_patches: list[dict[str, str]] = []
        if raw_patches is not None:
            if not isinstance(raw_patches, (list, tuple)) or not 1 <= len(raw_patches) <= 12:
                return reject("patches must contain 1 to 12 complete hunks")
            for index, item in enumerate(raw_patches):
                if not isinstance(item, dict):
                    return reject(f"patches[{index}] must be an object")
                if "replace_block" not in item:
                    return reject(f"patches[{index}] requires explicit replace_block (empty string is allowed)")
                hp = item.get("path", target_path)
                sb = item.get("search_block", "")
                rb = item.get("replace_block", "")
                if not all(isinstance(v, str) for v in (hp, sb, rb)) or not hp.strip() or not (sb or rb):
                    return reject(f"patches[{index}] needs a path and nonempty search_block or replace_block")
                parsed_patches.append({"path": hp.strip(), "search_block": sb, "replace_block": rb})
        if not target_path and parsed_patches:
            target_path = parsed_patches[0]["path"]

        return cls(
            action_type=action_type,
            command=tuple(str(x) for x in cmd),
            path=target_path,
            search_block=str(data.get("search_block") or ""),
            replace_block=str(data.get("replace_block") or ""),
            content=content,
            start_line=ranges["start_line"],
            end_line=ranges["end_line"],
            explanation=str(data.get("explanation") or data.get("reason") or "").strip(),
            paths=tuple(parsed_paths),
            patches=tuple(parsed_patches),
            read_ranges=tuple(parsed_read_ranges),
        )

def _parse_line_bounds(source: Mapping[str, Any]) -> tuple[dict[str, int | None], str | None]:
    ranges: dict[str, int | None] = {}
    for key in ("start_line", "end_line"):
        value = source.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            return {}, f"{key} must be a positive integer"
        ranges[key] = value
    if ranges["start_line"] is not None and ranges["end_line"] is not None and ranges["start_line"] > ranges["end_line"]:
        return {}, "start_line must not exceed end_line"
    return ranges, None

def _parse_read_paths(
    raw_paths: Any,
    raw_read_ranges: Any,
    default_ranges: dict[str, int | None],
    target_path: str,
) -> tuple[list[str], list[dict[str, Any]], str | None]:
    parsed_paths: list[str] = []
    parsed_read_ranges: list[dict[str, Any]] = []
    if raw_paths is not None:
        if not isinstance(raw_paths, (list, tuple)) or len(raw_paths) == 0:
            return [], [], "paths must contain 1 to 4 paths"
        if len(raw_paths) > 4:
            return [], [], (
                f"paths must contain 1 to 4 paths (received {len(raw_paths)}; "
                "pass at most 4 items per read_file call and skip __init__.py)"
            )
        has_dict = any(isinstance(v, dict) for v in raw_paths)
        for item in raw_paths:
            if isinstance(item, str):
                name = item.strip()
                if not name:
                    return [], [], "every paths item must be a nonempty string or {path, start_line?, end_line?} object"
                parsed_paths.append(name)
                if has_dict:
                    entry: dict[str, Any] = {"path": name}
                    if default_ranges["start_line"] is not None:
                        entry["start_line"] = default_ranges["start_line"]
                    if default_ranges["end_line"] is not None:
                        entry["end_line"] = default_ranges["end_line"]
                    parsed_read_ranges.append(entry)
            elif isinstance(item, dict):
                raw_name = item.get("path")
                if not isinstance(raw_name, str) or not raw_name.strip():
                    return [], [], "every paths object must contain a nonempty path string"
                item_bounds, err = _parse_line_bounds(item)
                if err:
                    return [], [], err
                name = raw_name.strip()
                parsed_paths.append(name)
                entry = {"path": name}
                s_val = item_bounds["start_line"] if item_bounds["start_line"] is not None else default_ranges["start_line"]
                e_val = item_bounds["end_line"] if item_bounds["end_line"] is not None else default_ranges["end_line"]
                if s_val is not None:
                    entry["start_line"] = s_val
                if e_val is not None:
                    entry["end_line"] = e_val
                if "start_line" in entry and "end_line" in entry and entry["start_line"] > entry["end_line"]:
                    return [], [], "start_line must not exceed end_line"
                parsed_read_ranges.append(entry)
            else:
                return [], [], "every paths item must be a nonempty string or {path, start_line?, end_line?} object"
        if target_path and target_path != parsed_paths[0]:
            return [], [], "path must match the first paths item when both are supplied"
    if raw_read_ranges is not None and not parsed_read_ranges:
        if not isinstance(raw_read_ranges, (list, tuple)) or not 1 <= len(raw_read_ranges) <= 4:
            return [], [], "read_ranges must contain 1 to 4 entries"
        rr_paths: list[str] = []
        for item in raw_read_ranges:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
                return [], [], "every read_ranges item must be an object with a nonempty path"
            item_bounds, err = _parse_line_bounds(item)
            if err:
                return [], [], err
            name = item["path"].strip()
            rr_paths.append(name)
            entry = {"path": name}
            if item_bounds["start_line"] is not None:
                entry["start_line"] = item_bounds["start_line"]
            if item_bounds["end_line"] is not None:
                entry["end_line"] = item_bounds["end_line"]
            parsed_read_ranges.append(entry)
        if not parsed_paths:
            parsed_paths = rr_paths
        elif parsed_paths != rr_paths:
            return [], [], "read_ranges paths must match paths when both are supplied"
    return parsed_paths, parsed_read_ranges, None

def _build_observation_truncation(
    stdout: str,
    stderr: str,
    output: str,
    *,
    limit: int = 4000,
    explicit: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build structured truncation metadata for serialized TerminalObservation fields."""
    fields: dict[str, dict[str, int]] = {}
    for field_name, value in (("stdout", stdout), ("stderr", stderr), ("output", output)):
        if len(value) > limit:
            fields[field_name] = {"original_length": len(value), "truncated_at_offset": limit}
    explicit_dict = dict(explicit) if isinstance(explicit, Mapping) else {}
    explicit_truncated = bool(explicit_dict.get("truncated"))
    max_len = max(len(stdout), len(stderr), len(output), int(explicit_dict.get("original_length") or 0))
    return {
        "truncated": bool(fields) or explicit_truncated,
        "original_length": max_len,
        "truncated_at_offset": limit if fields else explicit_dict.get("truncated_at_offset"),
        "last_line": explicit_dict.get("last_line"),
        "total_lines": explicit_dict.get("total_lines"),
        "reason": "serialization_field_limit" if fields else str(explicit_dict.get("reason") or "none"),
        "fields": fields,
    }

@dataclass(frozen=True)
class TerminalObservation:
    """The result of executing an action in the environment."""
    action_type: str
    status: str  # "ok", "error", "blocked", "halted"
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    output: str = ""
    reason: str | None = None
    read_events: tuple[dict[str, Any], ...] = ()
    changed_paths: tuple[str, ...] | None = None
    content_changes: dict[str, dict[str, str | None]] = field(default_factory=dict)
    executed_command: tuple[str, ...] = ()
    logical_command: tuple[str, ...] = ()
    truncation: dict[str, Any] | None = None
    # Dispatch was attempted; this is not a claim that an OS process started.
    # Unlike returned argv/exit status, this fact survives tool exceptions.
    command_attempted: bool = False
    environment_id: str | None = None
    applied_sources: tuple[AppliedPatchSource, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        trunc_meta = _build_observation_truncation(
            self.stdout, self.stderr, self.output, explicit=self.truncation,
        )
        return {
            "action_type": self.action_type,
            "status": self.status,
            "exit_code": self.exit_code,
            "stdout": self.stdout[:4000],
            "stderr": self.stderr[:4000],
            "output": self.output[:4000],
            "reason": self.reason,
            **({"read_events": [dict(event) for event in self.read_events]} if self.read_events else {}),
            **({"applied_sources": [source.to_dict() for source in self.applied_sources]} if self.applied_sources else {}),
            **({"changed_paths": list(self.changed_paths), "content_changes": self.content_changes} if self.changed_paths is not None else {}),
            **({"executed_command": list(self.executed_command)} if self.executed_command else {}),
            **({"logical_command": list(self.logical_command)} if self.logical_command else {}),
            **({"truncation": trunc_meta} if trunc_meta["truncated"] or self.truncation is not None else {}),
            **({"command_attempted": True} if self.command_attempted else {}),
            **({"environment_id": self.environment_id} if self.environment_id is not None else {}),
        }

@dataclass(frozen=True)
class TerminalStep:
    """A full step recording action, observation, and state-code assessment."""
    turn_index: int
    action: TerminalAction
    observation: TerminalObservation
    state_code: int = 63  # L0 gate outcome code: 63=pass, 39=repair_needed, 40=blocked
    timestamp_ns: int = 0
    evidence: dict[str, Any] | None = None

    @property
    def discrete_status_code(self) -> int:
        if isinstance(self.evidence, dict) and "discrete_status_code" in self.evidence:
            return int(self.evidence["discrete_status_code"])
        return self.state_code

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "turn_index": self.turn_index,
            "action": self.action.to_dict(),
            "observation": self.observation.to_dict(),
            "state_code": self.state_code,
            "outcome_state_code": self.state_code,
            "discrete_status_code": self.discrete_status_code,
            "timestamp_ns": self.timestamp_ns,
        }
        if self.evidence is not None:
            payload["evidence"] = dict(self.evidence)
        return payload

APPROVAL_GATED_ACTIONS = frozenset({"patch", "write_file", "command"})

@dataclass
class TestCommandPolicyState:
    """Task-scoped refusal continuity, shared by terminal phases."""
    unproven_pending: bool = False
    repeated_unproven: bool = False

@dataclass
class OutputRecoveryState:
    """Task-scoped output failure budget, retained across terminal phases."""

    consecutive_errors: int = 0
    last_boundary: str | None = None
    invalid_actions: int = 0

_SANDBOX_INFRA_FAILURE_REASONS = frozenset({
    "sandbox_required",
    "docker_daemon_unavailable",
    "docker_not_found",
    "image_platform_mismatch",
})

def _parse_model_action(text: str) -> TerminalAction:
    """Extract an explicit action; reasoning blocks outside JSON cannot supply one."""
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(text):
        opening = re.search(r"<think>", text[pos:], flags=re.IGNORECASE)
        idx = text.find("{", pos)
        think_at = pos + opening.start() if opening else -1
        if think_at >= 0 and (idx == -1 or think_at < idx):
            closing = re.search(r"</think>", text[think_at + 7:], flags=re.IGNORECASE)
            if closing is None:
                break
            pos = think_at + 7 + closing.end()
            continue
        if idx == -1:
            break
        try:
            # Decode the whole object first, preserving literal tags in JSON strings.
            parsed, end_offset = decoder.raw_decode(text[idx:])
            if isinstance(parsed, dict):
                kind = parsed.get("action_type") or parsed.get("action")
                if isinstance(kind, str) and kind.strip():
                    return TerminalAction.from_dict(parsed)
            pos = idx + max(1, end_offset)
        except json.JSONDecodeError:
            pos = idx + 1
    return TerminalAction("parse_failure", explanation="Model output did not contain a valid explicit action.")

"""Durable benchmark evidence without changing provider inputs or outputs.

Snapshots capture working-tree bytes, including uncommitted and untracked files.
The allowlist is deliberately separate from environment/configuration discovery.
A redacted snapshot is labelled nonrecoverable rather than claimed reproducible.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import threading
from typing import Any, Iterable, Iterator, Mapping
from urllib.parse import unquote_plus, urlsplit, urlunsplit

SOURCE_SNAPSHOT_PATHS = (
    "src", "packages", "benchmarks", "tests", "scripts", "pyproject.toml",
    "uv.lock", "requirements.txt", "requirements-dev.txt", "README.md", "LICENSE",
)
_EXCLUDED_DIRS = frozenset({
    ".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".coverage", "htmlcov", "node_modules", "dist", "build",
    ".aws", ".ssh", ".codex", ".agents", ".onecode", "reports", "artifacts",
})
_SECRET_FIELD = re.compile(
    r"^(?:api[_-]?key|authorization|proxy[_-]?authorization|password|passwd|"
    r"secret|client[_-]?secret|access[_-]?token|refresh[_-]?token|cookie|set[_-]?cookie|credential|credentials)$",
    re.IGNORECASE,
)
_URL = re.compile(r"https?://[^\s\"'<>]+")
_REDACTED = "[REDACTED]"


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _relative(value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or not path.parts or any(p in {"..", "."} for p in path.parts):
        raise ValueError(f"Expected a safe relative artifact path: {value!r}")
    return path


def _excluded(path: Path) -> bool:
    lower = path.name.lower()
    return (
        any(part in _EXCLUDED_DIRS or part.endswith(".egg-info") for part in path.parts)
        or lower == ".env" or lower.startswith(".env.")
        or lower in {"credentials", "credentials.json", "secrets.json", "secrets.toml", ".netrc"}
        or lower.endswith((".pyc", ".pyo", ".pem", ".key", ".p12", ".pfx"))
    )


def _selected_files(
    source: Path, selected: tuple[Path, ...] | None, *, skip_directory: Path | None = None,
) -> tuple[list[Path], list[str]]:
    """One shared selection rule for snapshot capture and subsequent drift checks."""
    candidates: list[Path] = []
    excluded: list[str] = []
    starts = [source / rel for rel in selected] if selected is not None else [source]
    for start in starts:
        if not start.exists() and not start.is_symlink():
            continue
        rel_start = start.relative_to(source)
        has_link_parent = any(
            parent.is_symlink() for parent in start.parents
            if parent != source and source in parent.parents
        )
        if start.is_symlink() or has_link_parent or _excluded(rel_start) or start == skip_directory:
            excluded.append(rel_start.as_posix())
            continue
        if start.is_file():
            candidates.append(start)
            continue
        for current, dirs, names in os.walk(start, followlinks=False):
            folder = Path(current)
            for dirname in list(dirs):
                directory = folder / dirname
                rel = directory.relative_to(source)
                if directory.is_symlink() or _excluded(rel) or directory == skip_directory:
                    dirs.remove(dirname)
                    excluded.append(rel.as_posix())
            candidates.extend(folder / filename for filename in names)
    files: list[Path] = []
    for candidate in sorted(set(candidates)):
        rel = candidate.relative_to(source)
        if candidate.is_symlink() or _excluded(rel) or not candidate.is_file():
            excluded.append(rel.as_posix())
        else:
            files.append(candidate)
    return files, sorted(set(excluded))


def verify_snapshot(root: Path | str, manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Check selected source bytes/modes against an earlier snapshot without copying.

    This detects drift; callers must still execute from their frozen copy. A
    point-in-time check is not an OS lock or a promise against concurrent writes.
    """
    source = Path(root).resolve()
    selection = manifest.get("selection")
    selected = tuple(_relative(item) for item in selection) if selection is not None else None
    files, excluded = _selected_files(source, selected)
    actual: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    for file in files:
        rel = file.relative_to(source).as_posix()
        try:
            actual[rel] = {"sha256": _hash(file.read_bytes()), "mode": file.stat().st_mode & 0o777}
        except OSError as exc:
            errors[rel] = type(exc).__name__
    expected = manifest["files"]
    missing = sorted(set(expected) - set(actual))
    new = sorted(set(actual) - set(expected))
    changed = sorted(
        rel for rel in set(actual) & set(expected)
        if actual[rel]["sha256"] != expected[rel]["sha256"]
        or actual[rel]["mode"] != expected[rel].get("mode", actual[rel]["mode"])
    )
    return {
        "matches": not (missing or new or changed or errors),
        "missing": missing, "new": new, "changed": changed, "errors": errors,
        "files": actual, "excluded": excluded,
        "observed_tree_sha256": _hash(json.dumps(actual, sort_keys=True, separators=(",", ":")).encode()),
        "expected_snapshot_sha256": manifest.get("tree_sha256"),
    }


class TrialArchive:
    """One fresh archive directory; events are flushed before returning."""

    def __init__(self, directory: Path | str, *, secrets: Iterable[str] = ()) -> None:
        self.directory = Path(directory).absolute()
        if self.directory.is_symlink():
            raise ValueError("Archive directory must not be a symlink")
        if self.directory.exists() and any(self.directory.iterdir()):
            raise FileExistsError(f"Refusing to overwrite existing archive: {self.directory}")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.events_path = self.directory / "events.jsonl"
        self._secrets = tuple(sorted({s for s in secrets if s}, key=len, reverse=True))
        self._sequence = 0

    def _text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, _REDACTED)

        def clean_url(match: re.Match[str]) -> str:
            try:
                url = urlsplit(match.group())
                # Keep the route, never the userinfo or credential query values.
                netloc = url.netloc.rsplit("@", 1)[-1]
                query_parts = []
                for part in url.query.split("&"):
                    key, separator, val = part.partition("=")
                    if _SECRET_FIELD.match(unquote_plus(key)):
                        query_parts.append(key + "=" + _REDACTED)
                    else:
                        query_parts.append(part)
                query = "&".join(query_parts)
                if netloc == url.netloc and query == url.query:
                    return match.group()
                return urlunsplit((url.scheme, netloc, url.path, query, url.fragment))
            except ValueError:
                return "[REDACTED_URL]"

        return _URL.sub(clean_url, value)

    def redact(self, value: Any) -> Any:
        if is_dataclass(value) and not isinstance(value, type):
            value = asdict(value)
        if isinstance(value, Enum):
            return self.redact(value.value)
        if isinstance(value, Mapping):
            return {
                self._text(str(key)): _REDACTED if _SECRET_FIELD.match(str(key)) else self.redact(item)
                for key, item in value.items()
            }
        if isinstance(value, (tuple, list, set, frozenset)):
            items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
            return [self.redact(item) for item in items]
        if isinstance(value, str):
            return self._text(value)
        if isinstance(value, Path):
            return self._text(str(value))
        if isinstance(value, bytes):
            return {"bytes_sha256": _hash(value), "bytes_length": len(value)}
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self._text(repr(value))

    def _target(self, relative: str) -> Path:
        target = self.directory / _relative(relative)
        for ancestor in (target, *target.parents):
            if ancestor == self.directory:
                break
            if ancestor.is_symlink():
                raise ValueError("Artifact paths must not traverse symlinks")
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def event(self, kind: str, payload: Any) -> None:
        self._sequence += 1
        record = self.redact({
            "sequence": self._sequence, "time_unix_ns": time.time_ns(),
            "kind": kind, "payload": payload,
        })
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        with self.events_path.open("a", encoding="utf-8") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())

    def write_json(self, relative: str, value: Any) -> None:
        target = self._target(relative)
        data = (json.dumps(self.redact(value), indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()
        self._atomic_write(target, data)

    @staticmethod
    def _atomic_write(target: Path, data: bytes) -> None:
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".pending-", delete=False) as stream:
                temporary = stream.name
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            temporary = None
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

    def snapshot_tree(
        self, name: str, root: Path | str, *, include: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Copy each selected regular file once; manifest hashes those exact bytes.

        Symlinks, secret/config paths and generated outputs are explicitly excluded.
        Relative file permissions are retained so the snapshot can be executed.
        """
        name_path = _relative(name)
        source = Path(root).resolve()
        selected = tuple(_relative(item) for item in include) if include is not None else None
        destination = self.directory / "snapshots" / name_path
        if destination.exists():
            raise FileExistsError(f"Snapshot already exists: {name}")
        destination.mkdir(parents=True)
        files: dict[str, Any] = {}
        candidates, excluded = _selected_files(source, selected, skip_directory=self.directory)
        for candidate in candidates:
            rel = candidate.relative_to(source)
            original = candidate.read_bytes()
            stored = original
            for secret in self._secrets:
                stored = stored.replace(secret.encode(), _REDACTED.encode())
            target = destination / "files" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(target, stored)
            mode = candidate.stat().st_mode & 0o777
            target.chmod(mode)
            files[rel.as_posix()] = {
                "sha256": _hash(original), "stored_sha256": _hash(stored),
                "size_bytes": len(original), "mode": mode, "redacted": stored != original,
            }
        tree_payload = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
        manifest = {
            "schema_version": 1, "files": files, "tree_sha256": _hash(tree_payload),
            "selection": [path.as_posix() for path in selected] if selected is not None else None,
            "excluded": sorted(set(excluded)),
            "recoverable": not any(item["redacted"] for item in files.values()),
            "coverage": "selected regular files; excluded paths are not represented",
        }
        self.write_json((Path("snapshots") / name_path / "manifest.json").as_posix(), manifest)
        return manifest

    def capture_workspace(self, name: str, root: Path | str) -> dict[str, Any]:
        manifest = self.snapshot_tree(name, root)
        for label, args in (
            ("diff", ["git", "diff", "--binary", "HEAD", "--", "."]),
            ("status", ["git", "status", "--porcelain=v1", "--untracked-files=all"]),
        ):
            if label == "diff":
                changed = subprocess.run(
                    ["git", "diff", "--name-only", "-z", "HEAD", "--", "."], cwd=root,
                    capture_output=True, check=False,
                )
                safe_paths = [
                    os.fsdecode(path) for path in changed.stdout.split(b"\0")
                    if path and not _excluded(Path(os.fsdecode(path)))
                ]
                if not safe_paths:
                    self.write_json(f"snapshots/{name}/git-{label}.json", {
                        "returncode": changed.returncode, "stdout": "", "stderr": "",
                        "coverage": "no changed eligible tracked files",
                    })
                    continue
                args = ["git", "diff", "--binary", "HEAD", "--", *safe_paths]
            result = subprocess.run(args, cwd=root, capture_output=True, text=True, check=False)
            self.write_json(f"snapshots/{name}/git-{label}.json", {
                "command": args, "returncode": result.returncode,
                "stdout": result.stdout, "stderr": result.stderr,
            })
        return manifest


class RecordingProvider:
    """Transparent adapter: forwards mutable sampling attributes and exact results."""

    def __init__(self, inner: Any, archive: TrialArchive) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_archive", archive)
        object.__setattr__(self, "_call_count", 0)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)

    def complete(self, prompt: str, *args: Any, **kwargs: Any) -> Any:
        return self._record_complete(prompt, lambda: self._inner.complete(prompt, *args, **kwargs), args, kwargs)

    def complete_prepared(self, request: Any) -> Any:
        return self._record_complete(request.prompt, lambda: self._inner.complete_prepared(request), (),
                                     {"prepared_request": True})

    def _record_complete(self, prompt: str, invoke: Any, args: Any, kwargs: Any) -> Any:
        self._call_count += 1
        call_id = self._call_count
        self._archive.event("provider_request", {
            "call_id": call_id, "prompt": prompt, "args": args, "kwargs": kwargs,
            "recommended_temperature": getattr(self._inner, "recommended_temperature", None),
            "requested_model": getattr(self._inner, "model", None),
            "http_timeout_seconds": getattr(self._inner, "timeout", None),
            "actual_route": None,
        })
        started = time.monotonic()
        try:
            response = invoke()
        except BaseException as error:
            # Recording failure must not replace the original provider interruption.
            try:
                self._archive.event("provider_error", {
                    "call_id": call_id, "error_type": type(error).__name__,
                    "message": str(error), "elapsed_seconds": time.monotonic() - started,
                })
            except BaseException:
                # An already-active provider exception keeps precedence even if
                # diagnostics themselves fail or are interrupted.
                pass
            raise
        self._archive.event("provider_response", {
            "call_id": call_id, "response": response,
            "elapsed_seconds": time.monotonic() - started,
        })
        return response

    def __call__(self, prompt: str) -> Any:
        return self.complete(prompt)


_TRANSPORT_LOCK = threading.Lock()


@contextmanager
def record_transport(
    archive: TrialArchive,
    *,
    intervention_arm: str | None = None,
    intervention_marker: str | None = None,
    fail_fast_turn1: bool = False,
) -> Iterator[None]:
    """Observe one sequential benchmark's parsed envelopes and wire requests.

    The wrapper never reads response headers (which may contain credentials).
    Streaming chunks are recorded only when the original parser consumes them;
    no additional reads are issued. Other threads forward directly without observation.
    A second concurrent/nested recorder is rejected rather than misattributed.
    """
    from onecode.kernel import model_provider

    if not _TRANSPORT_LOCK.acquire(blocking=False):
        raise RuntimeError("Transport recording supports one sequential benchmark per process")
    original_post = model_provider._post_model_json
    original_direct = model_provider._post_model_json_direct
    original_opener = model_provider._SAFE_OPENER
    original_stream_parser = model_provider._read_streaming_chat_response
    owner = threading.get_ident()
    call_sequence = 0
    direct_sequence = 0
    intervention_active = bool(intervention_arm and intervention_marker)
    if intervention_active:
        from onecode.kernel.experiment_validity import (
            check_turn1_fail_fast,
            check_turn_intervention_delivery,
        )

    def _check_wire_intervention(data: Any) -> None:
        if not intervention_active or not isinstance(data, bytes):
            return
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
            return
        assert intervention_arm is not None and intervention_marker is not None
        if call_sequence <= 1 and fail_fast_turn1:
            decision = check_turn1_fail_fast(
                arm=intervention_arm,
                wire_messages=payload["messages"],
                marker=intervention_marker,
            )
            archive.event("intervention_delivery", {
                "call_id": call_sequence,
                "action": decision.action,
                **asdict(decision.report),
            })
            if decision.action == "abort_run":
                raise RuntimeError(
                    "turn1_intervention_delivery_failed: " + ",".join(decision.failure_reasons)
                )
            return
        report = check_turn_intervention_delivery(
            arm=intervention_arm,
            wire_messages=payload["messages"],
            marker=intervention_marker,
        )
        archive.event("intervention_delivery", {
            "call_id": call_sequence,
            "action": "continue" if report.valid else "invalid",
            **asdict(report),
        })

    def remember_key(api_key: str) -> None:
        # Keys may differ in fallback channels. Keep them in memory only so even
        # a provider exception echoing a credential is redacted at persistence.
        if api_key and api_key not in archive._secrets:
            archive._secrets = tuple(sorted((*archive._secrets, api_key), key=len, reverse=True))

    def record_error(kind: str, call_id: int, error: BaseException, started: float) -> None:
        try:
            archive.event(kind, {
                "call_id": call_id, "error_type": type(error).__name__,
                "message": str(error), "status_code": getattr(error, "status_code", None),
                "response_text": getattr(error, "response_text", None),
                "elapsed_seconds": time.monotonic() - started,
            })
        except BaseException:
            pass

    def post(endpoint: str, api_key: str, body: dict[str, Any], timeout_seconds: float,
             **post_options: Any) -> dict[str, Any]:
        nonlocal call_sequence
        if threading.get_ident() != owner:
            return original_post(endpoint, api_key, body, timeout_seconds, **post_options)
        remember_key(api_key)
        call_sequence += 1
        call_id = call_sequence
        archive.event("http_request", {
            "call_id": call_id, "endpoint": endpoint, "body": body,
            "timeout_seconds": timeout_seconds,
        })
        started = time.monotonic()
        try:
            response = original_post(endpoint, api_key, body, timeout_seconds, **post_options)
        except BaseException as error:
            record_error("http_error", call_id, error, started)
            raise
        archive.event("http_response", {
            "call_id": call_id, "response": response,
            "elapsed_seconds": time.monotonic() - started,
        })
        return response

    def direct(endpoint: str, api_key: str, body: dict[str, Any], timeout_seconds: float,
               **transport_options: Any) -> dict[str, Any]:
        nonlocal direct_sequence
        if threading.get_ident() != owner:
            return original_direct(endpoint, api_key, body, timeout_seconds, **transport_options)
        remember_key(api_key)
        direct_sequence += 1
        direct_id = direct_sequence
        archive.event("http_route_request", {
            "call_id": call_sequence, "route_id": direct_id, "endpoint": endpoint,
            "body": body, "timeout_seconds": timeout_seconds, "transport_options": transport_options,
        })
        started = time.monotonic()
        try:
            response = original_direct(endpoint, api_key, body, timeout_seconds, **transport_options)
        except BaseException as error:
            record_error("http_route_error", direct_id, error, started)
            raise
        archive.event("http_route_response", {
            "call_id": call_sequence, "route_id": direct_id, "endpoint": endpoint,
            "response": response, "elapsed_seconds": time.monotonic() - started,
        })
        return response

    def stream_parser(response: Any, **parser_options: Any) -> dict[str, Any]:
        if threading.get_ident() != owner:
            return original_stream_parser(response, **parser_options)

        def record_line(line: Any) -> Any:
            if line:
                archive.event("http_stream_chunk", {
                    "call_id": call_sequence, "route_id": direct_sequence,
                    "line_utf8": line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line),
                    "bytes_sha256": _hash(line) if isinstance(line, bytes) else None,
                })
            return line

        class ObservedStream:
            def __iter__(self) -> Iterator[Any]:
                for line in response:
                    yield record_line(line)

            def __getattr__(self, name: str) -> Any:
                value = getattr(response, name)
                if name == 'readline' and callable(value):
                    return lambda *args, **kwargs: record_line(value(*args, **kwargs))
                return value

        return original_stream_parser(ObservedStream(), **parser_options)

    class RecordingOpener:
        def __getattr__(self, name: str) -> Any:
            return getattr(original_opener, name)

        def open(self, request: Any, *args: Any, **kwargs: Any) -> Any:
            if threading.get_ident() == owner:
                data = getattr(request, "data", None)
                archive.event("http_wire_request", {
                    "call_id": call_sequence, "route_id": direct_sequence,
                    "endpoint": getattr(request, "full_url", str(request)),
                    "method": request.get_method() if hasattr(request, "get_method") else None,
                    "body_utf8": data.decode("utf-8") if isinstance(data, bytes) else None,
                    "body_sha256": _hash(data) if isinstance(data, bytes) else None,
                    "timeout_seconds": kwargs.get("timeout", args[1] if len(args) > 1 else None),
                })
                _check_wire_intervention(data)
            return original_opener.open(request, *args, **kwargs)

    try:
        model_provider._post_model_json = post
        model_provider._post_model_json_direct = direct
        model_provider._SAFE_OPENER = RecordingOpener()
        model_provider._read_streaming_chat_response = stream_parser
        yield
    finally:
        model_provider._post_model_json = original_post
        model_provider._post_model_json_direct = original_direct
        model_provider._SAFE_OPENER = original_opener
        model_provider._read_streaming_chat_response = original_stream_parser
        _TRANSPORT_LOCK.release()

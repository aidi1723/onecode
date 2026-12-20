import os
from pathlib import Path
import re


RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


class RunIdConflict(ValueError):
    def __init__(self) -> None:
        super().__init__("run_id_already_exists")


def reserve_run_id(workspace: Path, run_id: str) -> None:
    """Atomically reserve an external task ID, including IDs from pre-index WALs."""
    from onecode.kernel.evidence_io import file_lock
    from onecode.kernel.path_guard import _write_parent_fd
    from onecode.kernel.wal import read_validated_global_wal_entries

    validate_run_id(run_id)
    workspace = workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    control = workspace / ".onecode"
    relative = Path(".onecode", "run-ids", run_id)
    with _write_parent_fd(workspace, relative, create=True) as directory:
        ready = control / "run-ids" / ".initialized"
        if not ready.is_file():
            with file_lock(control / "global-ledger.lock"):
                if not ready.is_file():
                    for entry in read_validated_global_wal_entries(workspace):
                        previous = entry.get("rid")
                        if isinstance(previous, str) and RUN_ID_PATTERN.fullmatch(previous):
                            _claim_id(directory, previous, existing_ok=True)
                    _claim_id(directory, ready.name, existing_ok=True)
        if (control / "runs" / run_id).exists():
            raise RunIdConflict()
        _claim_id(directory, run_id)


def _claim_id(directory: int, name: str, *, existing_ok: bool = False) -> None:
    try:
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    except FileExistsError as exc:
        if not existing_ok:
            raise RunIdConflict() from exc
    else:
        os.close(descriptor)


def validate_run_id(value: str, *, field_name: str = "run_id") -> str:
    if not isinstance(value, str) or RUN_ID_PATTERN.fullmatch(value) is None:
        raise ValueError(f"invalid {field_name}")
    return value


def validate_optional_run_id(value: str | None, *, field_name: str = "run_id") -> str | None:
    if value is None:
        return None
    return validate_run_id(value, field_name=field_name)

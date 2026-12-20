from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from onecode.kernel.path_guard import (
    configured_allowed_workspace_roots as configured_allowed_workspace_roots,
    path_inside_root as path_inside_root,
    require_allowed_workspace as require_allowed_workspace,
    workspace_allowed as workspace_allowed,
)


def workspace_from_value(value: str | None) -> Path:
    workspace = Path(
        value if isinstance(value, str) and value.strip() else os.getenv("ONECODE_WORKSPACE_ROOT", os.getcwd())
    ).expanduser().resolve()
    if not workspace.exists() or not workspace.is_dir():
        raise ValueError(f"workspace does not exist or is not a directory: {workspace}")
    return require_allowed_workspace(workspace)


def workspace_from_request(body: dict[str, Any]) -> Path:
    metadata = body.get("metadata")
    workspace_value = metadata.get("workspace") if isinstance(metadata, dict) else None
    return workspace_from_value(workspace_value if isinstance(workspace_value, str) else None)

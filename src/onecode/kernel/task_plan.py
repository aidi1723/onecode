import hashlib
import json
from pathlib import Path


PLAN_ASSET_FIELDS = {"path", "content"}


def read_plan_json(path: Path) -> tuple[dict | None, str | None]:
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None, "invalid_json"
    if not isinstance(data, dict):
        return None, "non_object_json"
    return data, None


def sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_task_plan(path: Path) -> tuple[str, list[str], dict]:
    task, actions, evidence = load_task_plan_actions(path, workspace=path.parent)
    if any("=" in action["path"] for action in actions):
        raise ValueError("plan paths containing '=' require load_task_plan_actions")
    return task, [f"{action['path']}={action['content']}" for action in actions], evidence


def load_task_plan_actions(path: Path, *, workspace: Path) -> tuple[str, list[dict[str, str]], dict]:
    resolved_path = path.resolve()
    data, corrupt_reason = read_plan_json(path)
    if corrupt_reason is not None:
        raise ValueError(f"invalid plan: {corrupt_reason}")
    if data is None:
        raise ValueError("invalid plan: missing_file")
    task = data.get("task", "plan")
    if not isinstance(task, str) or not task:
        raise ValueError("invalid plan: task must be a non-empty string")
    assets = data.get("assets")
    if not isinstance(assets, list) or not assets:
        raise ValueError("invalid plan: assets must be a non-empty list")

    actions: list[dict[str, str]] = []
    seen_paths: set[Path] = set()
    for index, asset in enumerate(assets, start=1):
        if not isinstance(asset, dict):
            raise ValueError(f"invalid plan asset {index}: asset must be an object")
        unknown_fields = sorted(set(asset) - PLAN_ASSET_FIELDS)
        if unknown_fields:
            raise ValueError(f"invalid plan asset {index}: unknown fields {', '.join(unknown_fields)}")
        asset_path = asset.get("path")
        content = asset.get("content")
        if not isinstance(asset_path, str) or not asset_path:
            raise ValueError(f"invalid plan asset {index}: path must be a non-empty string")
        if not isinstance(content, str):
            raise ValueError(f"invalid plan asset {index}: content must be a string")
        target = workspace / asset_path
        if target in seen_paths:
            raise ValueError(f"invalid plan asset {index}: duplicate path {asset_path}")
        seen_paths.add(target)
        actions.append({"action_type": "write_text", "path": Path(asset_path).as_posix(), "content": content})
    plan_evidence = {
        "plan_path": str(resolved_path),
        "plan_sha256": sha256_bytes(resolved_path),
        "plan_asset_count": len(actions),
    }
    return task, actions, plan_evidence

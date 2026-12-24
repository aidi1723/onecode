#!/usr/bin/env python3
"""Idempotently merge the OneCode Simplified Chinese overlay into LibreChat v0.8.9."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

DEFAULT_OVERLAY_PATH = Path(__file__).with_name("librechat_zh_hans_overlay.json")
_VAR_RE = re.compile(r"\{\{[^}]+\}\}")
_TAG_RE = re.compile(r"<\/?\d+>")


def _validate_placeholders(en: dict[str, str], overlay: dict[str, str]) -> list[str]:
    errors: list[str] = []
    for key, zh_value in overlay.items():
        if key not in en:
            continue
        en_value = en[key]
        if not isinstance(zh_value, str) or not zh_value.strip():
            errors.append(f"{key}: empty translation")
            continue
        if sorted(_VAR_RE.findall(en_value)) != sorted(_VAR_RE.findall(zh_value)):
            errors.append(f"{key}: placeholder mismatch")
        if sorted(_TAG_RE.findall(en_value)) != sorted(_TAG_RE.findall(zh_value)):
            errors.append(f"{key}: tag mismatch")
    return errors


def apply_overlay(
    librechat_dir: Path,
    overlay_path: Path = DEFAULT_OVERLAY_PATH,
    *,
    check_only: bool = False,
) -> dict[str, object]:
    locales_root = librechat_dir / "client" / "src" / "locales"
    en_path = locales_root / "en" / "translation.json"
    zh_path = locales_root / "zh-Hans" / "translation.json"
    en = json.loads(en_path.read_text(encoding="utf-8"))
    zh = json.loads(zh_path.read_text(encoding="utf-8"))
    overlay = json.loads(overlay_path.read_text(encoding="utf-8"))
    errors = _validate_placeholders(en, overlay)
    if errors:
        raise ValueError("Overlay validation failed:\n" + "\n".join(errors[:20]))
    merged = {**zh, **overlay}
    missing = sorted(set(en) - set(merged))
    changed = merged != zh
    if not check_only and changed:
        ordered = {k: merged[k] for k in sorted(merged)}
        zh_path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "en_keys": len(en),
        "zh_before": len(zh),
        "overlay_keys": len(overlay),
        "zh_after": len(merged),
        "missing_after": len(missing),
        "changed": changed,
        "check_only": check_only,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply OneCode zh-Hans overlay to LibreChat.")
    parser.add_argument("--librechat-dir", required=True, type=Path, help="Path to LibreChat checkout.")
    parser.add_argument("--overlay", default=DEFAULT_OVERLAY_PATH, type=Path, help="Overlay JSON path.")
    parser.add_argument("--check", action="store_true", help="Validate without modifying files.")
    args = parser.parse_args(argv)
    result = apply_overlay(args.librechat_dir, args.overlay, check_only=args.check)
    print(json.dumps(result, ensure_ascii=False))
    if result["missing_after"]:
        return 1
    if args.check and result["changed"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

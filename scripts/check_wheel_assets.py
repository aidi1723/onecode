#!/usr/bin/env python3
from __future__ import annotations

import configparser
from pathlib import Path
import sys
import zipfile


REQUIRED_ASSETS = {
    "onecode/tui/styles.tcss",
    "onecode/cli.py",
    "onecode/contracts/shell_projection_v4_schema.json",
    "onecode/contracts/shell_projection_v4_cases.json",
}
FORBIDDEN_PREFIXES = (
    "onecode/cli_" + "training",
    "onecode/cli_commands/experimental",
    "onecode/experimental/",
    "onecode/kernel/training/",
    "onecode/kernel/gateway_",
    "onecode/kernel/hexa" + "gram",
    "onecode/kernel/ic" + "hing",
    "onecode/kernel/zi" + "wei",
    "onecode/kernel/terminal_zi" + "wei",
    "onecode/kernel/ten_" + "gods",
    "onecode/kernel/wu" + "xing",
    "onecode/kernel/model_terminal_" + "telemetry",
    "onecode/web/gateway_",
)


def _package_files(directory: Path, distribution: str, scripts: dict[str, str]) -> set[str]:
    wheels = list(directory.glob(f"{distribution}-*.whl"))
    if len(wheels) != 1:
        raise ValueError(f"expected one {distribution} wheel in {directory}, found {len(wheels)}")
    with zipfile.ZipFile(wheels[0]) as archive:
        names = set(archive.namelist())
        entries = [name for name in names if name.endswith(".dist-info/entry_points.txt")]
        if len(entries) != 1:
            raise ValueError(f"expected one console script manifest in {wheels[0].name}")
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(archive.read(entries[0]).decode("utf-8"))
        actual = dict(config["console_scripts"]) if "console_scripts" in config else {}
        if actual != scripts:
            raise ValueError(f"unexpected console scripts in {wheels[0].name}: {actual}")
    return {name for name in names if name.startswith("onecode/") and not name.endswith("/")}


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print("usage: check_wheel_assets.py WHEEL_DIR", file=sys.stderr)
        return 2

    wheel_dir = Path(args[0])
    try:
        core = _package_files(wheel_dir, "onecode_kernel", {"onecode": "onecode.cli:main"})
        missing = sorted(REQUIRED_ASSETS - core)
        if missing:
            raise ValueError(f"missing wheel assets: {missing}")
        leaked = sorted(name for name in core if any(name.startswith(prefix) for prefix in FORBIDDEN_PREFIXES))
        if leaked:
            raise ValueError(f"unexpected assets in core wheel: {leaked}")
    except (OSError, ValueError, configparser.Error, zipfile.BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"wheel assets ok: {wheel_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

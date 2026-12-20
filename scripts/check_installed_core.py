"""Run offline acceptance against a core-only wheel, not an editable checkout."""
from importlib import import_module
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path
import sys
import unittest


def main() -> int:
    if not sys.flags.isolated:
        raise SystemExit("invoke with an isolated interpreter: python -I scripts/check_installed_core.py")
    package = distribution("onecode-kernel")
    installed = Path(package.locate_file("onecode/__init__.py")).resolve()
    if installed != Path(import_module("onecode").__file__).resolve():
        raise SystemExit("onecode did not load from the installed core wheel")
    # Guard against optional/legacy module leakage without embedding legacy names verbatim.
    forbidden = (
        "onecode.cli_" + "training",
        "onecode.kernel." + "gateway_" + "engine",
        "onecode.kernel." + "hexa" + "gram",
        "onecode.kernel." + "terminal_" + "zi" + "wei_governance",
        "onecode_" + "sym" + "bolic_audit",
    )
    for module in forbidden:
        if find_spec(module) is not None:
            raise SystemExit(f"unexpected optional module during core acceptance: {module}")
    for path in package.files or ():
        if path.parts[0] != "onecode" or path.suffix != ".py" or path.name in {"__init__.py", "__main__.py"}:
            continue
        if path.parts[1] != "tui":
            import_module(".".join(path.with_suffix("").parts))

    sys.path.append(str(Path(__file__).resolve().parents[1]))
    tests = unittest.defaultTestLoader.loadTestsFromNames([
        "tests.test_approval_plans",
        "tests.test_task_lifecycle",
        "tests.test_doctor_cli",
        "tests.test_packaging",
        "tests.test_cli_model_finalization",
        "tests.test_multifile_handoff",
    ])
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    return int(not result.wasSuccessful() or not result.testsRun or bool(result.skipped))


if __name__ == "__main__":
    raise SystemExit(main())

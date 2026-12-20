import tomllib
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.check_wheel_assets import main as check_wheel_assets

REPO_ROOT = Path(__file__).resolve().parents[1]


class PackagingTests(unittest.TestCase):
    def test_pyproject_declares_onecode_console_script(self) -> None:
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        self.assertEqual(data["build-system"]["build-backend"], "setuptools.build_meta")
        self.assertEqual(data["project"]["name"], "onecode-kernel")
        self.assertEqual(data["project"]["requires-python"], ">=3.11")
        self.assertEqual(data["project"]["scripts"], {"onecode": "onecode.cli:main"})

    def test_tui_dependency_is_optional_and_version_aligned(self) -> None:
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        requirements = (REPO_ROOT / "requirements-tui.txt").read_text(encoding="utf-8")

        self.assertEqual(data["project"].get("dependencies", []), [])
        self.assertEqual(data["project"]["optional-dependencies"]["tui"], ["textual==8.2.7"])
        self.assertIn("textual==8.2.7", requirements)

    def test_tui_styles_are_declared_as_package_data(self) -> None:
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        self.assertTrue((REPO_ROOT / "src/onecode/tui/styles.tcss").exists())
        self.assertEqual(
            data["tool"]["setuptools"]["package-data"]["onecode.tui"],
            ["styles.tcss"],
        )
        self.assertNotIn("onecode.web", data["tool"]["setuptools"]["package-data"])

    def test_ci_verifies_the_installed_core_wheel(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/verify.yml").read_text(encoding="utf-8")
        self.assertIn("scripts/check_wheel_assets.py /tmp/onecode-wheelhouse", workflow)
        self.assertIn("install --no-index --no-deps /tmp/onecode-wheelhouse/onecode_kernel-*.whl", workflow)
        self.assertIn("-B -I scripts/check_installed_core.py", workflow)

    def _write_test_wheel(self, directory: str, extra_file: str | None = None, scripts: str = "onecode = onecode.cli:main") -> None:
        wheel = Path(directory) / "onecode_kernel-0.1.0-py3-none-any.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("onecode/tui/styles.tcss", "Screen {}\n")
            archive.writestr("onecode/cli.py", "")
            archive.writestr("onecode/contracts/shell_projection_v4_schema.json", "{}")
            archive.writestr("onecode/contracts/shell_projection_v4_cases.json", "[]")
            archive.writestr("onecode_kernel-0.1.0.dist-info/entry_points.txt", f"[console_scripts]\n{scripts}\n")
            if extra_file:
                archive.writestr(extra_file, "")

    def test_wheel_asset_checker_requires_tui_styles(self) -> None:
        with TemporaryDirectory() as tmp:
            self._write_test_wheel(tmp)
            with redirect_stdout(StringIO()):
                self.assertEqual(check_wheel_assets([tmp]), 0)

    def test_core_wheel_rejects_gateway_training_and_legacy_modules(self) -> None:
        forbidden_paths = (
            "web/gateway_console.html",
            "kernel/gateway_engine.py",
            "kernel/training/core.py",
            "cli_" + "training.py",
            "cli_commands/experimental_training.py",
            "experimental/legacy_ledger.py",
            "kernel/" + "hexa" + "gram.py",
            "kernel/" + "hexa" + "gram_profile.py",
            "kernel/" + "ic" + "hing_encoding.py",
            "kernel/" + "zi" + "wei_shared_tables.py",
            "kernel/terminal_" + "zi" + "wei_governance.py",
            "kernel/ten_" + "gods.py",
            "kernel/" + "wu" + "xing_gan" + "zhi_foundations.py",
            "kernel/model_terminal_telemetry.py",
        )
        for path in forbidden_paths:
            with self.subTest(path=path), TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as errors:
                self._write_test_wheel(tmp, f"onecode/{path}")
                self.assertEqual(check_wheel_assets([tmp]), 1)
                self.assertIn(path, errors.getvalue())

    def test_core_wheel_rejects_training_entry_point(self) -> None:
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as errors:
            self._write_test_wheel(tmp, scripts="onecode = onecode.cli:main\nonecode-training = onecode.cli_training:main")
            self.assertEqual(check_wheel_assets([tmp]), 1)
            self.assertIn("onecode-training", errors.getvalue())

    def test_wheel_asset_checker_rejects_missing_tui_styles(self) -> None:
        with TemporaryDirectory() as tmp:
            wheel = Path(tmp) / "onecode_kernel-0.1.0-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("onecode/tui/app.py", "")

            with redirect_stderr(StringIO()):
                self.assertEqual(check_wheel_assets([tmp]), 1)

    def test_bin_onecode_script_exists_and_loads_src_entrypoint(self) -> None:
        script = REPO_ROOT / "bin/onecode"

        self.assertTrue(script.exists())
        self.assertTrue(script.stat().st_mode & 0o111)
        text = script.read_text(encoding="utf-8")
        self.assertIn("src", text)
        self.assertIn("onecode.cli", text)


if __name__ == "__main__":
    unittest.main()

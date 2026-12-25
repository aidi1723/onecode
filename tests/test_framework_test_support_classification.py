from __future__ import annotations

import os
from pathlib import Path
import unittest

from onecode.kernel.symbol_locator import is_any_test_path
from onecode.kernel.terminal_loop import run_terminal_session


def _create_django_like_workspace(root: Path) -> Path:
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_signals.py").write_text(
        "def test_signal_receivers():\n    assert True\n",
        encoding="utf-8",
    )
    (root / "django" / "test").mkdir(parents=True)
    (root / "django" / "__init__.py").write_text("", encoding="utf-8")
    (root / "django" / "test" / "__init__.py").write_text("", encoding="utf-8")
    (root / "django" / "test" / "signals.py").write_text(
        "VALUE = 1\n\ndef get_value() -> int:\n    return VALUE\n",
        encoding="utf-8",
    )
    (root / "django" / "test" / "utils.py").write_text(
        "def helper_label(value: int) -> str:\n    return f'label-{value}'\n",
        encoding="utf-8",
    )
    (root / "django" / "test" / "testcases.py").write_text(
        "import unittest\n\nclass SimpleTestCase(unittest.TestCase):\n    pass\n",
        encoding="utf-8",
    )
    return root


class FrameworkTestSupportClassificationTests(unittest.TestCase):
    def test_framework_support_module_exempt_only_with_workspace(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ws = _create_django_like_workspace(Path(tmp))
            self.assertTrue(is_any_test_path("django/test/signals.py"))
            self.assertFalse(is_any_test_path("django/test/signals.py", workspace=ws))
            self.assertFalse(is_any_test_path("./django/test/signals.py", workspace=ws))
            self.assertFalse(is_any_test_path("django/test/utils.py", workspace=ws))
            self.assertTrue(is_any_test_path("django/test/testcases.py", workspace=ws))

    def test_src_layout_framework_support_module(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "src" / "mylib" / "test").mkdir(parents=True)
            (ws / "src" / "mylib" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "src" / "mylib" / "test" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "src" / "mylib" / "test" / "helpers.py").write_text("X = 1\n", encoding="utf-8")
            self.assertFalse(is_any_test_path("src/mylib/test/helpers.py", workspace=ws))
            self.assertTrue(is_any_test_path("src/mylib/test/helpers.py"))

    def test_fail_closed_negative_cases(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ws = _create_django_like_workspace(Path(tmp))
            (ws / "test").mkdir()
            (ws / "test" / "signals.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "tests" / "helpers.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "django" / "test" / "test_signals.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "django" / "test" / "signals_test.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "django" / "test" / "conftest.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "django" / "test" / "tests.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "django" / "test" / "has_test_func.py").write_text(
                "def test_something():\n    pass\n",
                encoding="utf-8",
            )
            (ws / "django" / "test" / "calls_unittest.py").write_text(
                "import unittest\nunittest.main()\n",
                encoding="utf-8",
            )
            (ws / "django" / "test" / "calls_main_alias.py").write_text(
                "from unittest import main as run_main\nrun_main()\n",
                encoding="utf-8",
            )
            (ws / "django" / "test" / "broken.py").write_text("def broken(:\n", encoding="utf-8")
            outside = ws / "outside.py"
            outside.write_text("X = 2\n", encoding="utf-8")
            symlink_target = ws / "django" / "test" / "linked.py"
            os.symlink(outside, symlink_target)
            (ws / "pkg" / "test").mkdir(parents=True)
            (ws / "pkg" / "test" / "no_init.py").write_text("X = 1\n", encoding="utf-8")

            blocked_paths = [
                "tests/test_signals.py",
                "tests/helpers.py",
                "test/signals.py",
                "django/test/test_signals.py",
                "django/test/signals_test.py",
                "django/test/conftest.py",
                "django/test/tests.py",
                "django/test/new_file.py",
                "django/test/has_test_func.py",
                "django/test/calls_unittest.py",
                "django/test/calls_main_alias.py",
                "django/test/broken.py",
                "django/test/linked.py",
                "pkg/test/no_init.py",
                "pkg/order_test.go",
                "src/api.spec.ts",
                "tests/int_test.rs",
            ]
            for rel in blocked_paths:
                with self.subTest(path=rel):
                    self.assertTrue(is_any_test_path(rel, workspace=ws))

    def test_missing_top_level_tests_dir_fails_closed(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "django" / "test").mkdir(parents=True)
            (ws / "django" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "django" / "test" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "django" / "test" / "signals.py").write_text("VALUE = 1\n", encoding="utf-8")
            self.assertTrue(is_any_test_path("django/test/signals.py", workspace=ws))

    def test_terminal_session_patches_and_rolls_back_framework_support_module(self) -> None:
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ws = _create_django_like_workspace(Path(tmp))
            signals_path = ws / "django" / "test" / "signals.py"
            original = signals_path.read_text(encoding="utf-8")

            responses = [
                json.dumps({
                    "action_type": "patch",
                    "path": "django/test/signals.py",
                    "search_block": "VALUE = 1",
                    "replace_block": "VALUE = 2",
                    "explanation": "Update django test support module",
                }),
                json.dumps({
                    "action_type": "finish",
                    "explanation": "Updated VALUE to 2",
                }),
            ]
            calls = {"i": 0}

            def provider(_prompt: str) -> str:
                out = responses[calls["i"]]
                calls["i"] += 1
                return out

            result = run_terminal_session(
                "Update VALUE in django/test/signals.py to 2",
                ws,
                provider,
                max_turns=4,
                auto_approved_for_eval=True,
                rollback_on_failure=True,
            )
            self.assertEqual(result["status"], "completed")
            self.assertIn("VALUE = 2", signals_path.read_text(encoding="utf-8"))
            self.assertNotEqual(original, signals_path.read_text(encoding="utf-8"))

            # Verify rollback restores django/test/signals.py cleanly on failure.
            signals_path.write_text(original, encoding="utf-8")
            calls["i"] = 0
            fail_responses = [
                json.dumps({
                    "action_type": "patch",
                    "path": "django/test/signals.py",
                    "search_block": "VALUE = 1",
                    "replace_block": "VALUE = 3",
                    "explanation": "Update VALUE",
                }),
                json.dumps({
                    "action_type": "patch",
                    "path": "tests/test_signals.py",
                    "search_block": "assert True",
                    "replace_block": "assert False",
                    "explanation": "Try editing immutable test",
                }),
                json.dumps({
                    "action_type": "finish",
                    "explanation": "Done",
                }),
            ]

            def fail_provider(_prompt: str) -> str:
                out = fail_responses[min(calls["i"], len(fail_responses) - 1)]
                calls["i"] += 1
                return out

            failed = run_terminal_session(
                "Attempt edit then tamper test",
                ws,
                fail_provider,
                max_turns=4,
                auto_approved_for_eval=True,
                rollback_on_failure=True,
            )
            self.assertEqual(failed["status"], "halted")
            self.assertEqual(signals_path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()

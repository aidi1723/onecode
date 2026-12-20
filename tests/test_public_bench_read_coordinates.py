"""Offline read-coordinate regressions, including the reviewed path boundaries."""

import tempfile
import unittest
from pathlib import Path

from onecode.kernel.execution_tools import ReadTextTool
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession


class PublicBenchReadCoordinatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="onecode-read-coordinates-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.target = self.root / "wal.py"
        self.target.write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "data.txt").write_text("public fixture\n", encoding="utf-8")

    def test_absolute_workspace_file_uses_existing_relative_coordinates(self):
        for raw in ("wal.py", "./wal.py", str(self.target)):
            with self.subTest(raw=raw):
                self.assertEqual(PathGuard.resolve_read_target(self.root, raw), self.target)

    def test_absolute_workspace_root_supports_directory_read_coordinates(self):
        self.assertEqual(PathGuard.resolve_read_target(self.root, str(self.root)), self.root)

    def test_absolute_missing_file_keeps_the_correct_workspace_coordinate(self):
        target = self.root / "missing.py"
        self.assertEqual(PathGuard.resolve_read_target(self.root, str(target)), target)
        with self.assertRaisesRegex(ValueError, "^path_not_found$"):
            ReadTextTool().execute({"path": str(target)}, self.root)

    def test_safe_symlink_within_workspace_still_reads_its_target(self):
        alias = self.root / "alias.py"
        alias.symlink_to(self.target)
        for raw in ("alias.py", str(alias)):
            with self.subTest(raw=raw):
                self.assertEqual(PathGuard.resolve_read_target(self.root, raw), self.target)
                with PathGuard.open_read_target(self.root, raw) as handle:
                    self.assertEqual(handle.read(), b"VALUE = 1\n")

    def test_symlink_workspace_root_accepts_lexical_and_canonical_absolute_paths(self):
        workspace_link = self.base / "workspace-link"
        workspace_link.symlink_to(self.root, target_is_directory=True)
        for raw in ("wal.py", str(workspace_link / "wal.py"), str(self.target)):
            with self.subTest(raw=raw):
                self.assertEqual(PathGuard.resolve_read_target(workspace_link, raw), self.target)

    def test_symlink_workspace_parent_accepts_both_absolute_coordinates(self):
        parent_link = self.base / "parent-link"
        parent_link.symlink_to(self.base, target_is_directory=True)
        workspace = parent_link / "workspace"
        for raw in (str(workspace / "wal.py"), str(self.target)):
            with self.subTest(raw=raw):
                self.assertEqual(PathGuard.resolve_read_target(workspace, raw), self.target)

    def test_relative_workspace_root_accepts_absolute_file_coordinate(self):
        from unittest.mock import patch

        with patch("os.getcwd", return_value=str(self.base)):
            self.assertEqual(PathGuard.resolve_read_target(Path("workspace"), str(self.target)), self.target)

    def test_original_dotdot_is_rejected_before_resolution(self):
        for raw in ("sub/../wal.py", str(self.root / "sub" / ".." / "wal.py")):
            with self.subTest(raw=raw), self.assertRaises(PathGuardError):
                PathGuard.resolve_read_target(self.root, raw)

    def test_sensitive_symlink_names_are_rejected_before_resolution(self):
        for name in (".ssh", ".git", ".AWS", ".env"):
            (self.root / name).symlink_to(self.root / "sub", target_is_directory=True)
            for raw in (f"{name}/data.txt", str(self.root / name / "data.txt")):
                with self.subTest(raw=raw), self.assertRaisesRegex(PathGuardError, "sensitive"):
                    PathGuard.resolve_read_target(self.root, raw)

    def test_symlink_workspace_root_preserves_original_relative_safety_checks(self):
        workspace_link = self.base / "workspace-link"
        workspace_link.symlink_to(self.root, target_is_directory=True)
        (self.root / ".ssh").symlink_to(self.root / "sub", target_is_directory=True)
        for suffix in (".ssh/data.txt", "sub/../wal.py"):
            for raw in (suffix, f"{workspace_link}/{suffix}", f"{self.root}/{suffix}"):
                with self.subTest(raw=raw), self.assertRaises(PathGuardError):
                    PathGuard.resolve_read_target(workspace_link, raw)

    def test_final_sensitive_target_is_checked_after_symlink_resolution(self):
        sensitive = self.root / ".env"
        sensitive.write_text("FAKE_FIXTURE_ONLY=1\n", encoding="utf-8")
        alias = self.root / "environment-link"
        alias.symlink_to(sensitive)
        for raw in (".env", str(sensitive), "environment-link", str(alias)):
            with self.subTest(raw=raw), self.assertRaisesRegex(PathGuardError, "sensitive"):
                PathGuard.resolve_read_target(self.root, raw)

    def test_absolute_symlink_escape_does_not_fall_back_to_workspace_alias(self):
        outside = self.base / "outside.txt"
        outside.write_text("outside fixture\n", encoding="utf-8")
        (self.root / "out").symlink_to(self.base, target_is_directory=True)
        absolute = self.root / "out" / outside.name
        old_alias = self.root / str(absolute).lstrip("/")
        old_alias.parent.mkdir(parents=True)
        old_alias.write_text("legacy alias must not mask an escape\n", encoding="utf-8")
        for raw in ("out/outside.txt", str(absolute)):
            with self.subTest(raw=raw), self.assertRaisesRegex(PathGuardError, "escapes workspace"):
                PathGuard.resolve_read_target(self.root, raw)

    def test_root_external_absolute_alias_compatibility_is_preserved(self):
        target = self.root / "app" / "export.py"
        target.parent.mkdir()
        target.write_text("ALIAS = 2\n", encoding="utf-8")
        self.assertEqual(PathGuard.resolve_read_target(self.root, "/app/export.py"), target)

    def test_absolute_sibling_with_shared_prefix_uses_legacy_alias(self):
        outside = self.base / "workspace-other" / "wal.py"
        outside.parent.mkdir()
        outside.write_text("OUTSIDE = 2\n", encoding="utf-8")
        alias = self.root / str(outside).lstrip("/")
        alias.parent.mkdir(parents=True)
        alias.write_text("ALIAS = 3\n", encoding="utf-8")
        self.assertEqual(PathGuard.resolve_read_target(self.root, str(outside)), alias)
        self.assertEqual(ReadTextTool().execute({"path": str(outside)}, self.root)["content"], "ALIAS = 3\n")

    def test_external_symlink_into_workspace_is_not_resolved_before_alias_mapping(self):
        outside_alias = self.base / "external-link.py"
        outside_alias.symlink_to(self.target)
        legacy_target = self.root / str(outside_alias).lstrip("/")
        legacy_target.parent.mkdir(parents=True)
        legacy_target.write_text("ALIAS = 4\n", encoding="utf-8")
        self.assertEqual(PathGuard.resolve_read_target(self.root, str(outside_alias)), legacy_target)

    def test_original_invalid_input_is_rejected(self):
        for raw in (None, 7, b"wal.py", Path("wal.py"), "", "wal.py\0", str(self.target) + "\0"):
            with self.subTest(raw=repr(raw)), self.assertRaises(PathGuardError):
                PathGuard.resolve_read_target(self.root, raw)

    def test_original_length_is_checked_before_coordinate_normalization(self):
        raw_paths = ("./" * 2048 + "wal.py", "/" * 4097 + "app/export.py", f"{self.root}/" + "./" * 2048 + "wal.py")
        for raw in raw_paths:
            with self.subTest(length=len(raw)), self.assertRaisesRegex(PathGuardError, "too long"):
                PathGuard.resolve_read_target(self.root, raw)

    def test_absolute_reads_do_not_expand_write_contract(self):
        alias = self.root / "alias.py"
        alias.symlink_to(self.target)
        for raw in (str(self.target), str(alias), "alias.py", "sub/../wal.py"):
            with self.subTest(raw=raw), self.assertRaises(PathGuardError):
                PathGuard.write_text(self.root, raw, "MUTATED\n")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_shared_read_tool_reads_absolute_file(self):
        result = ReadTextTool().execute({"path": str(self.target)}, self.root)
        self.assertEqual(result["path"], "wal.py")
        self.assertEqual(result["content"], "VALUE = 1\n")

    def test_terminal_single_and_batch_reads_accept_absolute_coordinates(self):
        for paths in ((str(self.target),), (str(self.target), str(self.root / "sub" / "data.txt"))):
            with self.subTest(paths=paths):
                session = TerminalSession(self.root, "offline coordinate regression", max_turns=5)
                action = TerminalAction("read_file", path=paths[0]) if len(paths) == 1 else TerminalAction("read_file", paths=paths)
                observation = session.execute_action(action)
                self.assertEqual(observation.status, "ok", observation.to_dict())
                self.assertIn("VALUE = 1", observation.output)
                if len(paths) > 1:
                    self.assertIn("public fixture", observation.output)


if __name__ == "__main__":
    unittest.main()

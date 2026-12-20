import os
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from onecode.kernel.logos_gate import LogosGate
from onecode.kernel.path_guard import PathGuard


class PathGuardRaceTests(unittest.TestCase):
    def test_write_creates_missing_workspace_at_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve() / "new/workspace"
            result = PathGuard.write_text(workspace, "src/asset.txt", "managed")
            self.assertEqual((workspace / "src/asset.txt").read_text(encoding="utf-8"), "managed")
            self.assertEqual(result["path"], str(workspace / "src/asset.txt"))
            self.assertEqual(list(Path(tmp).rglob(".onecode-tmp-*")), [])

    def test_failed_write_does_not_leave_missing_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / "new/workspace"
            with patch("onecode.kernel.path_guard.os.replace", side_effect=OSError("disk failed")):
                with self.assertRaisesRegex(OSError, "disk failed"):
                    PathGuard.write_text(workspace, "src/asset.txt", "managed")
            self.assertEqual(list(root.iterdir()), [])

    def test_modified_staged_inode_is_not_published_with_original_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            target = workspace / "asset.txt"
            target.write_text("original", encoding="utf-8")
            real_fsync = os.fsync

            def modify_staged_file(fd):
                temporary = next(workspace.glob(".onecode-tmp-*"))
                temporary.write_text("substituted", encoding="utf-8")
                return real_fsync(fd)

            with patch("onecode.kernel.path_guard.os.fsync", side_effect=modify_staged_file):
                with self.assertRaisesRegex(ValueError, "staged write"):
                    PathGuard.write_text(workspace, "asset.txt", "managed")
            self.assertEqual(target.read_text(encoding="utf-8"), "original")
            self.assertEqual(list(workspace.glob(".onecode-tmp-*")), [])

    def test_replaced_staged_file_is_not_published_with_original_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            target = workspace / "asset.txt"
            target.write_text("original", encoding="utf-8")
            real_fsync = os.fsync

            def replace_staged_file(fd):
                temporary = next(workspace.glob(".onecode-tmp-*"))
                temporary.unlink()
                temporary.write_text("substituted", encoding="utf-8")
                return real_fsync(fd)

            with patch("onecode.kernel.path_guard.os.fsync", side_effect=replace_staged_file):
                with self.assertRaisesRegex(ValueError, "staged write"):
                    PathGuard.write_text(workspace, "asset.txt", "managed")
            self.assertEqual(target.read_text(encoding="utf-8"), "original")
            self.assertEqual(list(workspace.glob(".onecode-tmp-*")), [])

    def test_parent_swap_before_mkdir_does_not_create_outside_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / "workspace"
            parent = workspace / "nested"
            parent.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()
            real_mkdir = os.mkdir
            swapped = False

            def swap_before_mkdir(path, *args, **kwargs):
                nonlocal swapped
                if Path(path).name == "new" and not swapped:
                    swapped = True
                    parent.rename(workspace / "saved")
                    parent.symlink_to(outside, target_is_directory=True)
                return real_mkdir(path, *args, **kwargs)

            with patch("onecode.kernel.path_guard.os.mkdir", side_effect=swap_before_mkdir):
                PathGuard.write_text(workspace, "nested/new/asset.txt", "managed")
            self.assertTrue(swapped)
            self.assertEqual(list(outside.iterdir()), [])
            self.assertEqual((workspace / "saved/new/asset.txt").read_text(encoding="utf-8"), "managed")

    def test_interrupted_cleanup_does_not_unlink_through_swapped_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / "workspace"
            parent = workspace / "nested"
            parent.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()
            name = ".onecode-tmp-1234abcd-leftover"
            (parent / name).write_text("interrupted", encoding="utf-8")
            (outside / name).write_text("external", encoding="utf-8")
            real_unlink = os.unlink

            def swap_before_unlink(path, *args, **kwargs):
                if Path(path).name == name:
                    parent.rename(workspace / "saved")
                    parent.symlink_to(outside, target_is_directory=True)
                return real_unlink(path, *args, **kwargs)

            with patch("onecode.kernel.path_guard.os.unlink", side_effect=swap_before_unlink):
                removed = PathGuard.discard_interrupted_writes(workspace, [f"nested/{name}"])
            self.assertEqual(removed, [f"nested/{name}"])
            self.assertEqual((outside / name).read_text(encoding="utf-8"), "external")
            self.assertEqual(list((workspace / "saved").iterdir()), [])

    def test_parent_swap_before_replace_cannot_publish_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / "workspace"
            parent = workspace / "nested"
            parent.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()
            target = outside / "asset.txt"
            target.write_text("external", encoding="utf-8")
            real_replace = os.replace

            def swap_before_replace(source, destination, *args, **kwargs):
                parent.rename(workspace / "saved")
                parent.symlink_to(outside, target_is_directory=True)
                # With string coordinates, both the source and destination are
                # redirected. A same-name outside file makes the effect visible.
                (outside / Path(source).name).write_text("outside temporary", encoding="utf-8")
                return real_replace(source, destination, *args, **kwargs)

            with patch("onecode.kernel.path_guard.os.replace", side_effect=swap_before_replace):
                PathGuard.write_text(workspace, "nested/asset.txt", "managed")

            self.assertEqual(target.read_text(encoding="utf-8"), "external")
            self.assertEqual((workspace / "saved/asset.txt").read_text(encoding="utf-8"), "managed")
            self.assertEqual(list((workspace / "saved").glob(".onecode-tmp-*")), [])

    def test_timeout_cleanup_does_not_follow_replaced_staging_parent(self):
        with tempfile.TemporaryDirectory() as tmp, LogosGate(http_timeout_seconds=0.05) as gate:
            root = Path(tmp).resolve()
            workspace = root / "workspace"
            parent = workspace / "nested"
            parent.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()
            release, finished = Event(), Event()
            external_temporary = []
            real_fsync = os.fsync

            def swap_during_fsync(fd):
                temporary = next(parent.glob(".onecode-tmp-*"))
                parent.rename(workspace / "saved")
                parent.symlink_to(outside, target_is_directory=True)
                external = outside / temporary.name
                external.write_text("external", encoding="utf-8")
                external_temporary.append(external)
                if not release.wait(3):
                    raise RuntimeError("test did not release staging worker")
                return real_fsync(fd)

            def action():
                try:
                    return PathGuard.write_text(workspace, "nested/asset.txt", "managed")
                finally:
                    finished.set()

            try:
                with patch("onecode.kernel.path_guard.os.fsync", side_effect=swap_during_fsync):
                    result = gate.run_bounded_action(action)
                self.assertEqual(result["reason"], "http_timeout")
                self.assertEqual(len(external_temporary), 1)
                self.assertTrue(external_temporary[0].exists(), "revocation must not unlink through a swapped parent")
                self.assertEqual(list((workspace / "saved").glob(".onecode-tmp-*")), [])
            finally:
                release.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(external_temporary[0].read_text(encoding="utf-8"), "external")

    def test_staging_does_not_create_a_temporary_through_a_swapped_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / "workspace"
            parent = workspace / "nested"
            parent.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()
            real_open = os.open
            real_fsync = os.fsync
            swapped = False
            staged_outside = []

            def swap_before_temporary(path, flags, *args, **kwargs):
                nonlocal swapped
                if Path(path).name.startswith(".onecode-tmp-") and not swapped:
                    swapped = True
                    parent.rename(workspace / "saved")
                    parent.symlink_to(outside, target_is_directory=True)
                return real_open(path, flags, *args, **kwargs)

            def inspect_staging(fd):
                staged_outside.extend(outside.iterdir())
                return real_fsync(fd)

            with patch("onecode.kernel.path_guard.os.open", side_effect=swap_before_temporary), patch(
                "onecode.kernel.path_guard.os.fsync", side_effect=inspect_staging,
            ):
                try:
                    PathGuard.write_text(workspace, "nested/asset.txt", "managed")
                except (OSError, ValueError):
                    pass
            self.assertTrue(swapped)
            self.assertEqual(staged_outside, [])
            self.assertEqual(list(outside.iterdir()), [])
            self.assertEqual(list((workspace / "saved").iterdir()), [])


if __name__ == "__main__":
    unittest.main()

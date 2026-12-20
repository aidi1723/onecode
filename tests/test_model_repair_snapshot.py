"""Repair rollback preserves user files independently of their text encoding."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.model_repair import (
    _apply_scored_repair,
    _restore_workspace_snapshot,
    _snapshot_workspace_files,
    _update_workspace_snapshot,
)


class ModelRepairSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()

    def test_equal_score_rollback_preserves_binary_attachment_and_cleans_new_files(self) -> None:
        source = self.workspace / "app.py"
        source.write_bytes(b"VALUE = 1\n")
        attachment = self.workspace / "sample.bin"
        original = bytes([0, 255, 128, 17])
        attachment.write_bytes(original)
        snapshot = _snapshot_workspace_files(self.workspace)
        source.write_bytes(b"VALUE = 3\n")
        (self.workspace / "new.py").write_bytes(b"BAD = True\n")
        (self.workspace / "new.bin").write_bytes(b"\xff\x00")
        best = {"status": "halted", "verifier_results": [{"stdout_tail": "1 passed, 1 failed"}]}

        _apply_scored_repair(self.workspace, dict(best), best, snapshot, 0.5, 0, 2)

        self.assertTrue(attachment.exists(), "rollback must not delete an original binary file")
        self.assertEqual(attachment.read_bytes(), original)
        self.assertEqual(source.read_bytes(), b"VALUE = 1\n")
        self.assertFalse((self.workspace / "new.py").exists())
        self.assertFalse((self.workspace / "new.bin").exists())

    def test_snapshot_json_roundtrip_restores_modified_and_deleted_binary_files(self) -> None:
        originals = {"modified.bin": b"\xff\x00before", "deleted.bin": b"\x80\x01before"}
        for relative, content in originals.items():
            (self.workspace / relative).write_bytes(content)
        snapshot = json.loads(json.dumps(dict(_snapshot_workspace_files(self.workspace))))
        (self.workspace / "modified.bin").write_bytes(b"changed")
        (self.workspace / "deleted.bin").unlink()

        _restore_workspace_snapshot(self.workspace, snapshot)

        for relative, content in originals.items():
            with self.subTest(relative=relative):
                target = self.workspace / relative
                self.assertTrue(target.exists())
                self.assertEqual(target.read_bytes(), content)

    def test_equal_score_detects_binary_only_mutation(self) -> None:
        target = self.workspace / "sample.bin"
        target.write_bytes(b"\xfforiginal")
        snapshot = _snapshot_workspace_files(self.workspace)
        target.write_bytes(b"\xffchanged")
        best = {"status": "halted", "verifier_results": [{"stdout_tail": "1 passed, 1 failed"}]}

        _apply_scored_repair(self.workspace, dict(best), best, snapshot, 0.5, 0, 2)

        self.assertEqual(target.read_bytes(), b"\xfforiginal")

    def test_text_roundtrip_preserves_original_line_endings(self) -> None:
        target = self.workspace / "script.py"
        original = b"VALUE = 1\r\n# keep carriage returns\r\n"
        target.write_bytes(original)
        snapshot = _snapshot_workspace_files(self.workspace)
        target.write_bytes(b"VALUE = 3\n")

        _restore_workspace_snapshot(self.workspace, snapshot)

        self.assertEqual(target.read_bytes(), original)

    def test_restore_preserves_safe_mode_without_reinstating_special_bits(self) -> None:
        for mode in (0o600, 0o755, 0o4755):
            with self.subTest(mode=oct(mode)):
                target = self.workspace / "asset.bin"
                target.write_bytes(b"\xfforiginal")
                target.chmod(mode)
                snapshot = json.loads(json.dumps(_snapshot_workspace_files(self.workspace)))
                target.unlink()
                _restore_workspace_snapshot(self.workspace, snapshot)
                self.assertTrue(target.exists())
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), mode & 0o777)

    def test_readonly_snapshot_restores_bytes_and_mode_after_guarded_replacement(self) -> None:
        from onecode.kernel.path_guard import PathGuard

        for content, mode in ((b"VALUE = 1\r\n", 0o444), (b"\xff\x00original", 0o444), (b"#!/bin/sh\nexit 0\n", 0o555)):
            with self.subTest(mode=oct(mode), content=content):
                target = self.workspace / "asset.bin"
                target.unlink(missing_ok=True)
                target.write_bytes(content)
                target.chmod(mode)
                snapshot = json.loads(json.dumps(_snapshot_workspace_files(self.workspace)))
                PathGuard.write_text(self.workspace, "asset.bin", "corrupt value\n")
                self.assertEqual(target.read_bytes(), b"corrupt value\n")
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), mode)

                _restore_workspace_snapshot(self.workspace, snapshot)

                self.assertEqual(target.read_bytes(), content)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), mode)

    def test_failed_atomic_restore_preserves_current_file_and_reports_error(self) -> None:
        from onecode.kernel.model_runtime_context import _KERNEL_WARNINGS

        target = self.workspace / "asset.bin"
        target.write_bytes(b"\xfforiginal")
        target.chmod(0o444)
        snapshot = _snapshot_workspace_files(self.workspace)
        target.unlink()
        target.write_bytes(b"\xffcurrent")
        target.chmod(0o444)
        warnings: list[str] = []
        token = _KERNEL_WARNINGS.set(warnings)
        try:
            with patch("onecode.kernel.model_repair.os.replace", side_effect=OSError("fixture publish failure")):
                errors = _restore_workspace_snapshot(self.workspace, snapshot)
        finally:
            _KERNEL_WARNINGS.reset(token)

        self.assertEqual(target.read_bytes(), b"\xffcurrent")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o444)
        self.assertTrue(errors)
        self.assertTrue(any("asset.bin" in warning and "fixture publish failure" in warning for warning in warnings))
        self.assertEqual(list(self.workspace.iterdir()), [target], "failed restores must clean staging files")

    def test_restore_publishes_complete_bytes_with_original_mode_atomically(self) -> None:
        target = self.workspace / "asset.bin"
        target.write_bytes(b"\xfforiginal")
        target.chmod(0o444)
        snapshot = _snapshot_workspace_files(self.workspace)
        target.unlink()
        target.write_bytes(b"\xffcurrent")
        target.chmod(0o444)
        original_replace = os.replace
        published: list[bool] = []

        def inspect_publish(source, destination, **kwargs):
            self.assertEqual(target.read_bytes(), b"\xffcurrent")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o444)
            staged = os.stat(source, dir_fd=kwargs["src_dir_fd"], follow_symlinks=False)
            self.assertEqual(stat.S_IMODE(staged.st_mode), 0o444)
            descriptor = os.open(source, os.O_RDONLY, dir_fd=kwargs["src_dir_fd"])
            with os.fdopen(descriptor, "rb") as handle:
                self.assertEqual(handle.read(), b"\xfforiginal")
            original_replace(source, destination, **kwargs)
            published.append(True)

        with patch("onecode.kernel.model_repair.os.replace", side_effect=inspect_publish):
            _restore_workspace_snapshot(self.workspace, snapshot)

        self.assertEqual(published, [True])
        self.assertEqual(target.read_bytes(), b"\xfforiginal")
        self.assertEqual(list(self.workspace.iterdir()), [target])

    def test_modified_restore_staging_inode_is_not_published(self) -> None:
        target = self.workspace / "asset.bin"
        target.write_bytes(b"\xfforiginal")
        snapshot = _snapshot_workspace_files(self.workspace)
        target.write_bytes(b"\xffcurrent")
        original_fsync = os.fsync

        def corrupt_staging(descriptor):
            temporary = next(self.workspace.glob(".onecode-restore-*"))
            temporary.write_bytes(b"\xffsubstituted")
            return original_fsync(descriptor)

        with patch("onecode.kernel.model_repair.os.fsync", side_effect=corrupt_staging):
            errors = _restore_workspace_snapshot(self.workspace, snapshot)

        self.assertTrue(errors)
        self.assertEqual(target.read_bytes(), b"\xffcurrent")
        self.assertEqual(list(self.workspace.iterdir()), [target])

    def test_incremental_snapshot_keeps_binary_membership_and_new_binary_bytes(self) -> None:
        attachment = self.workspace / "sample.bin"
        attachment.write_bytes(b"\xfforiginal")
        source = self.workspace / "app.py"
        source.write_text("VALUE = 1\n", encoding="utf-8")
        snapshot = _snapshot_workspace_files(self.workspace)
        source.write_text("VALUE = 2\n", encoding="utf-8")
        binary_source = self.workspace / "converted.txt"
        binary_source.write_bytes(b"\xffconverted")
        updated = _update_workspace_snapshot(self.workspace, snapshot, ["app.py", "converted.txt"])
        source.write_text("VALUE = 9\n", encoding="utf-8")
        attachment.write_bytes(b"\xffchanged")
        binary_source.unlink()

        _restore_workspace_snapshot(self.workspace, updated)

        self.assertTrue(attachment.exists())
        self.assertEqual(attachment.read_bytes(), b"\xfforiginal")
        self.assertEqual(source.read_text(encoding="utf-8"), "VALUE = 2\n")
        self.assertTrue(binary_source.exists())
        self.assertEqual(binary_source.read_bytes(), b"\xffconverted")

    def test_original_hardlink_is_preserved_without_reading_or_writing_its_target(self) -> None:
        outside = self.root / "outside.bin"
        outside.write_bytes(b"\xffexternal")
        link = self.workspace / "linked.bin"
        os.link(outside, link)
        snapshot = _snapshot_workspace_files(self.workspace)
        outside.write_bytes(b"\xffnew external content")

        _restore_workspace_snapshot(self.workspace, snapshot)

        self.assertTrue(link.exists(), "uncaptured original hardlinks are not new files")
        self.assertEqual(outside.read_bytes(), b"\xffnew external content")
        self.assertEqual(link.stat().st_ino, outside.stat().st_ino)

    def test_unreadable_original_file_is_not_deleted_or_overwritten(self) -> None:
        target = self.workspace / "private.bin"
        target.write_bytes(b"\xfforiginal")
        with patch("onecode.kernel.model_repair.os.open", side_effect=PermissionError("unreadable fixture")):
            snapshot = json.loads(json.dumps(_snapshot_workspace_files(self.workspace)))
        target.write_bytes(b"\xffcurrent")

        _restore_workspace_snapshot(self.workspace, snapshot)

        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), b"\xffcurrent")

    def test_unenumerable_original_directory_preserves_uncaptured_descendants(self) -> None:
        private = self.workspace / "private"
        private.mkdir()
        target = private / "original.bin"
        target.write_bytes(b"\xfforiginal")
        original_scandir = os.scandir

        def denied_scandir(path):
            if Path(path) == private:
                raise PermissionError(13, "unreadable directory", str(path))
            return original_scandir(path)

        with patch("onecode.kernel.model_repair.os.scandir", side_effect=denied_scandir):
            snapshot = json.loads(json.dumps(_snapshot_workspace_files(self.workspace)))
        snapshot = _update_workspace_snapshot(self.workspace, snapshot, ["private"])
        (self.workspace / "new.bin").write_bytes(b"\xffnew")
        _restore_workspace_snapshot(self.workspace, snapshot)

        self.assertTrue(target.exists(), "unobserved original descendants must not be treated as new files")
        self.assertEqual(target.read_bytes(), b"\xfforiginal")
        self.assertFalse((self.workspace / "new.bin").exists())

    def test_parent_symlink_swap_cannot_redirect_snapshot_or_restore(self) -> None:
        for operation in ("capture", "restore"):
            with self.subTest(operation=operation):
                workspace = self.workspace / f"scenario-{operation}"
                parent = workspace / operation
                parent.mkdir(parents=True)
                target = parent / "asset.bin"
                target.write_bytes(b"\xfforiginal")
                outside = self.root / f"outside-{operation}"
                outside.mkdir()
                external = outside / "asset.bin"
                external.write_bytes(b"\xffexternal")
                snapshot = _snapshot_workspace_files(workspace)
                original_open = os.open
                swapped = False

                def swap_before_open(path, flags, *args, parent=parent, workspace=workspace,
                                     operation=operation, outside=outside, original_open=original_open, **kwargs):
                    nonlocal swapped
                    opens_file = Path(path).name == "asset.bin" or Path(path).name.startswith(".onecode-restore-")
                    if opens_file and not swapped:
                        swapped = True
                        parent.rename(workspace / f"saved-{operation}")
                        parent.symlink_to(outside, target_is_directory=True)
                    return original_open(path, flags, *args, **kwargs)

                with patch("onecode.kernel.model_repair.os.open", side_effect=swap_before_open):
                    if operation == "capture":
                        snapshot = _snapshot_workspace_files(workspace)
                    else:
                        _restore_workspace_snapshot(workspace, snapshot)
                self.assertTrue(swapped)
                self.assertEqual(external.read_bytes(), b"\xffexternal")
                if operation == "capture":
                    # Replay elsewhere to ensure no external bytes entered the snapshot.
                    replay = self.root / "replay"
                    replay.mkdir()
                    _restore_workspace_snapshot(replay, snapshot)
                    restored = replay / "capture/asset.bin"
                    if restored.exists():
                        self.assertEqual(restored.read_bytes(), b"\xfforiginal")

    def test_runtime_and_repository_metadata_stays_outside_snapshot_scope(self) -> None:
        for name in (".git", ".venv", "__pycache__", ".onecode"):
            folder = self.workspace / name
            folder.mkdir()
            (folder / "original.bin").write_bytes(b"\xfforiginal")
        snapshot = _snapshot_workspace_files(self.workspace)
        self.assertEqual(snapshot, {})
        for name in (".git", ".venv", "__pycache__", ".onecode"):
            folder = self.workspace / name
            (folder / "original.bin").write_bytes(b"\xffchanged")
            (folder / "new.bin").write_bytes(b"\xffnew")

        _restore_workspace_snapshot(self.workspace, snapshot)

        for name in (".git", ".venv", "__pycache__", ".onecode"):
            folder = self.workspace / name
            self.assertEqual((folder / "original.bin").read_bytes(), b"\xffchanged")
            self.assertEqual((folder / "new.bin").read_bytes(), b"\xffnew")

    def test_persisted_approval_snapshot_restores_binary_before_slug_repair(self) -> None:
        from onecode.kernel.cycle_approvals import load_pending_approvals, persist_pending_approval
        from onecode.kernel.model_repair import apply_approved_slug_repair

        target = self.workspace / "sample.bin"
        target.write_bytes(b"\xfforiginal")
        policy = self.workspace / "policy.py"
        policy.write_text('REASON = "old_reason"\n', encoding="utf-8")
        params = {"best_snapshot": _snapshot_workspace_files(self.workspace), "emitted_reasons": ["old_reason"]}
        with patch.dict(os.environ, {"ONECODE_HOME": str(self.root / "settings"), "ONECODE_HOST_VERIFIER": ""}):
            persist_pending_approval(self.workspace, "clarify_decision_reason", params)
            loaded = load_pending_approvals(self.workspace)
            self.assertEqual(len(loaded), 1)
            target.write_bytes(b"\xffchanged")
            policy.write_text('REASON = "broken_reason"\n', encoding="utf-8")

            apply_approved_slug_repair(self.workspace, loaded[0]["params"], "approved_reason")

        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), b"\xfforiginal")
        self.assertEqual(policy.read_text(encoding="utf-8"), 'REASON = "approved_reason"\n')

    def test_restore_refuses_symlink_hardlink_and_parent_symlink_targets(self) -> None:
        outside = self.root / "outside.bin"
        outside.write_bytes(b"\xffexternal")
        for name in ("symlink.bin", "hardlink.bin", "nested/asset.bin"):
            target = self.workspace / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"\xfforiginal")
        snapshot = _snapshot_workspace_files(self.workspace)
        (self.workspace / "symlink.bin").unlink()
        (self.workspace / "symlink.bin").symlink_to(outside)
        (self.workspace / "hardlink.bin").unlink()
        os.link(outside, self.workspace / "hardlink.bin")
        (self.workspace / "nested/asset.bin").unlink()
        (self.workspace / "nested").rmdir()
        (self.workspace / "nested").symlink_to(self.root, target_is_directory=True)

        _restore_workspace_snapshot(self.workspace, snapshot)

        self.assertEqual(outside.read_bytes(), b"\xffexternal")
        self.assertFalse((self.root / "asset.bin").exists())
        self.assertTrue((self.workspace / "symlink.bin").is_symlink())
        self.assertTrue((self.workspace / "hardlink.bin").exists())
        self.assertEqual((self.workspace / "hardlink.bin").stat().st_ino, outside.stat().st_ino)

    def test_legacy_text_snapshot_remains_supported(self) -> None:
        (self.workspace / "app.py").write_text("bad\n", encoding="utf-8")
        (self.workspace / "new.py").write_text("bad\n", encoding="utf-8")

        _restore_workspace_snapshot(self.workspace, {"app.py": "original\n"})

        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "original\n")
        self.assertFalse((self.workspace / "new.py").exists())


class ClassicRepairBinaryRollbackTests(unittest.TestCase):
    def test_classic_equal_score_repair_preserves_attachment(self) -> None:
        from onecode.kernel.model_loop import run_model_task
        from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset, ModelPlanPatch
        from onecode.kernel.sandbox import SandboxConfig
        from tests.sandbox_test_harness import install_sandbox_docker_stub

        install_sandbox_docker_stub(self)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            (workspace / "tests").mkdir(parents=True)
            (workspace / "tests/test_value.py").write_text(
                "import unittest\nfrom src.calc import VALUE\n"
                "class ValueTests(unittest.TestCase):\n"
                "    def test_expected(self): self.assertEqual(VALUE, 2)\n"
                "    def test_positive(self): self.assertGreater(VALUE, 0)\n",
                encoding="utf-8",
            )
            original = bytes([0, 255, 128, 17])
            attachment = workspace / "sample.bin"
            attachment.write_bytes(original)
            plans = iter([
                ModelPlan("write value", assets=[ModelPlanAsset("src/calc.py", "VALUE = 1\n")]),
                ModelPlan("repair value", patches=[ModelPlanPatch("src/calc.py", "VALUE = 1\n", "VALUE = 3\n")]),
            ])

            class Provider:
                calls = 0

                def create_plan(self, task, **kwargs):
                    self.calls += 1
                    return next(plans)

            provider = Provider()
            with patch.dict(os.environ, {"ONECODE_HOME": str(root / "settings"), "PYTHONDONTWRITEBYTECODE": "1"}):
                result = run_model_task(
                    "Update the module", workspace, run_id="binary-rollback", agent_mode="classic",
                    provider=provider, api_key="offline-fixture", model="offline", max_repair_attempts=1,
                    execution_approval=lambda step: True, sandbox_config=SandboxConfig(workspace=workspace),
                )

            self.assertEqual(provider.calls, 2)
            self.assertEqual(result["reason"], "verifier_failed")
            self.assertEqual((workspace / "src/calc.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertTrue(attachment.exists(), "classic equal-score rollback deleted an original binary attachment")
            self.assertEqual(attachment.read_bytes(), original)

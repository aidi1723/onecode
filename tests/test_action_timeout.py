import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from threading import Event
from unittest.mock import patch

from onecode.kernel.checkpoint import sha256_file
from onecode.kernel.action_mutation import ActionMutationRevoked
from onecode.kernel.logos_gate import LogosGate
from onecode.kernel.patching import PatchIntent, commit_patch
from onecode.kernel.path_guard import PathGuard
from onecode.kernel.runner import run_task


class ActionTimeoutTests(unittest.TestCase):
    def test_timed_out_run_cannot_overwrite_the_next_successful_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "label.txt"
            target.write_text("initial", encoding="utf-8")
            entered, release, finished = Event(), Event(), Event()
            real_write = PathGuard.write_text

            def delayed_write(*args, **kwargs):
                entered.set()
                try:
                    if not release.wait(3):
                        raise RuntimeError("test did not release old worker")
                    return real_write(*args, **kwargs)
                finally:
                    finished.set()

            try:
                with patch.object(PathGuard, "write_text", side_effect=delayed_write):
                    first = run_task(
                        "Update the local label.", workspace, run_id="first",
                        write_path="label.txt", write_content="first", http_timeout_seconds=0.05,
                    )
                self.assertTrue(entered.is_set())
                self.assertEqual(first["reason"], "http_timeout")
                second = run_task(
                    "Update the local label.", workspace, run_id="second",
                    write_path="label.txt", write_content="second",
                )
                self.assertEqual(second["status"], "completed")
            finally:
                release.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(target.read_text(encoding="utf-8"), "second")

    def test_timeout_during_staging_discards_temporary_and_does_not_create_directories(self):
        with tempfile.TemporaryDirectory() as tmp, LogosGate(http_timeout_seconds=0.05) as gate:
            workspace = Path(tmp)
            entered, release, finished = Event(), Event(), Event()
            real_fsync = os.fsync

            def stalled_fsync(fd):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test did not release staged write")
                return real_fsync(fd)

            def action():
                try:
                    return PathGuard.write_text(workspace, "new/nested/file.txt", "expired")
                finally:
                    finished.set()

            try:
                with patch("onecode.kernel.path_guard.os.fsync", side_effect=stalled_fsync):
                    result = gate.run_bounded_action(action)
                    self.assertTrue(entered.is_set())
                    self.assertEqual(result["reason"], "http_timeout")
                    self.assertEqual(list(workspace.iterdir()), [])
            finally:
                release.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(list(workspace.iterdir()), [])

    def test_timed_out_staged_patch_cannot_commit_over_a_new_write(self):
        with tempfile.TemporaryDirectory() as tmp, LogosGate(http_timeout_seconds=0.05) as gate:
            workspace = Path(tmp)
            target = workspace / "value.py"
            target.write_text("value = 0\n", encoding="utf-8")
            entered, release, finished = Event(), Event(), Event()
            real_fsync = os.fsync

            def stalled_fsync(fd):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test did not release staged patch")
                return real_fsync(fd)

            def action():
                try:
                    return commit_patch(workspace, PatchIntent("value.py", "value = 0", "value = 1"))
                finally:
                    finished.set()

            try:
                with patch("onecode.kernel.path_guard.os.fsync", side_effect=stalled_fsync):
                    result = gate.run_bounded_action(action)
                self.assertTrue(entered.is_set())
                self.assertEqual(result["reason"], "http_timeout")
                next_result = gate.run_bounded_action(lambda: PathGuard.write_text(workspace, "value.py", "value = 2\n"))
                self.assertEqual(next_result["status"], "completed")
            finally:
                release.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(target.read_text(encoding="utf-8"), "value = 2\n")
            self.assertEqual(list(workspace.glob(".onecode-tmp-*")), [])

    def test_timeout_does_not_revoke_another_concurrent_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            entered, release, finished = Event(), Event(), Event()

            def expired_action():
                entered.set()
                try:
                    if not release.wait(3):
                        raise RuntimeError("test did not release concurrent action")
                    return PathGuard.write_text(workspace, "old.txt", "expired")
                finally:
                    finished.set()

            with LogosGate(http_timeout_seconds=0.05) as first, LogosGate(http_timeout_seconds=1) as second:
                try:
                    with ThreadPoolExecutor(max_workers=1) as callers:
                        pending = callers.submit(first.run_bounded_action, expired_action)
                        self.assertTrue(entered.wait(3))
                        fresh = second.run_bounded_action(lambda: PathGuard.write_text(workspace, "fresh.txt", "fresh"))
                        expired = pending.result(timeout=3)
                    self.assertEqual(fresh["status"], "completed")
                    self.assertEqual(expired["reason"], "http_timeout")
                finally:
                    release.set()
                    self.assertTrue(finished.wait(3))
            self.assertFalse((workspace / "old.txt").exists())
            self.assertEqual((workspace / "fresh.txt").read_text(encoding="utf-8"), "fresh")

    def test_normal_managed_write_and_patch_preserve_evidence_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp, LogosGate(http_timeout_seconds=1) as gate:
            workspace = Path(tmp)
            written = gate.run_bounded_action(lambda: PathGuard.write_text(workspace, "src/value.py", "value = 0\n"))
            target = workspace / "src/value.py"
            self.assertEqual(written["status"], "completed")
            self.assertEqual(written["payload"]["sha256"], sha256_file(target))
            target.chmod(0o755)
            patched = gate.run_bounded_action(lambda: commit_patch(workspace, PatchIntent("src/value.py", "value = 0", "value = 1")))
            self.assertEqual(patched["status"], "completed")
            self.assertEqual(patched["payload"]["status"], "completed")
            self.assertEqual(patched["payload"]["pre_sha256"], written["payload"]["sha256"])
            self.assertEqual(patched["payload"]["post_sha256"], sha256_file(target))
            self.assertEqual(target.stat().st_mode & 0o777, 0o755)
            self.assertEqual(list(workspace.rglob(".onecode-tmp-*")), [])

    def test_timeout_waits_for_an_already_entered_atomic_commit(self):
        with tempfile.TemporaryDirectory() as tmp, LogosGate(http_timeout_seconds=0.05) as gate:
            workspace = Path(tmp)
            entered, release, returned = Event(), Event(), Event()
            real_replace = os.replace

            def stalled_replace(source, target, **kwargs):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test did not release atomic commit")
                return real_replace(source, target, **kwargs)

            def run():
                try:
                    return gate.run_bounded_action(lambda: PathGuard.write_text(workspace, "label.txt", "first"))
                finally:
                    returned.set()

            with ThreadPoolExecutor(max_workers=1) as callers:
                try:
                    with patch("onecode.kernel.path_guard.os.replace", side_effect=stalled_replace):
                        pending = callers.submit(run)
                        self.assertTrue(entered.wait(3))
                        self.assertFalse(returned.wait(0.15))
                        release.set()
                        result = pending.result(timeout=3)
                finally:
                    release.set()
            self.assertEqual(result["reason"], "http_timeout")
            # Allow headroom on busy CI runners after executor reset + fsync.
            gate.http_timeout_seconds = 1.0
            fresh = gate.run_bounded_action(lambda: PathGuard.write_text(workspace, "label.txt", "second"))
            self.assertEqual(fresh["status"], "completed", msg=fresh)
            self.assertEqual((workspace / "label.txt").read_text(encoding="utf-8"), "second")

    def test_write_failure_cleans_temporary_files_and_new_empty_directories(self):
        for failpoint in ("fsync", "replace"):
            with self.subTest(failpoint=failpoint):
                with tempfile.TemporaryDirectory() as tmp, LogosGate(http_timeout_seconds=1) as gate:
                    workspace = Path(tmp)
                    with patch(f"onecode.kernel.path_guard.os.{failpoint}", side_effect=OSError("disk failed")):
                        failed = gate.run_bounded_action(lambda workspace=workspace: PathGuard.write_text(workspace, "new/nested/file.txt", "data"))
                    self.assertEqual(failed["reason"], "action_exception")
                    self.assertEqual(failed["payload"]["error_type"], "OSError")
                    self.assertEqual(list(workspace.iterdir()), [])
                    fresh = gate.run_bounded_action(lambda workspace=workspace: PathGuard.write_text(workspace, "fresh.txt", "fresh"))
                    self.assertEqual(fresh["status"], "completed")

    def test_finished_action_cannot_reuse_captured_mutation_rights(self):
        for fail in (False, True):
            with self.subTest(action_failed=fail):
                with tempfile.TemporaryDirectory() as tmp, LogosGate(http_timeout_seconds=1) as gate:
                    workspace = Path(tmp)
                    captured = []

                    def action(fail=fail, captured=captured):
                        captured.append(copy_context())
                        if fail:
                            raise OSError("action failed")
                        return {"ok": True}

                    result = gate.run_bounded_action(action)
                    self.assertEqual(result["status"], "halted" if fail else "completed")
                    with self.assertRaises(ActionMutationRevoked):
                        captured[0].run(PathGuard.write_text, workspace, "late/file.txt", "expired")
                    self.assertEqual(list(workspace.iterdir()), [])
                    fresh = gate.run_bounded_action(lambda workspace=workspace: PathGuard.write_text(workspace, "fresh.txt", "fresh"))
                    self.assertEqual(fresh["status"], "completed")


if __name__ == "__main__":
    unittest.main()

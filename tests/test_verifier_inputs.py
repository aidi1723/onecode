"""Acceptance snapshots bind ordinary hidden and sensitive-name source inputs."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.path_guard import PathGuardError


def snapshot(root):
    from onecode.kernel.verifier_inputs import snapshot_verifier_inputs

    return snapshot_verifier_inputs(root)


class VerifierInputSnapshotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def write(self, name, content=b"VALUE = 1\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_secret_and_hidden_sources_are_hashed_without_content_disclosure(self):
        content = b"unpublished-sensitive-value"
        names = ("secrets.py", ".config/runner.py", "tests/test_secret_behavior.py", ".env.local",
                 ".onecode/config.json", ".onecode/verifier-policy.json", "reports/fixture.json")
        for name in names:
            self.write(name, content)
        before = snapshot(self.root)
        self.assertEqual(set(before), set(names))
        self.assertTrue(all(digest == hashlib.sha256(content).hexdigest() for digest in before.values()))
        self.assertNotIn(content.decode(), repr(before))
        for name in names:
            with self.subTest(path=name):
                self.write(name, content + b"changed")
                self.assertNotEqual(snapshot(self.root), before)
                self.write(name, content)

    def test_added_and_deleted_inputs_invalidate_the_snapshot(self):
        self.write("app.py")
        before = snapshot(self.root)
        added = self.write(".hidden/new_secret.py")
        self.assertNotEqual(snapshot(self.root), before)
        added.unlink()
        self.assertEqual(snapshot(self.root), before)
        (self.root / "app.py").unlink()
        self.assertNotEqual(snapshot(self.root), before)

    def test_reserving_run_ids_does_not_change_the_verified_revision(self):
        from onecode.kernel.run_id import reserve_run_id

        self.write("app.py")
        self.write(".onecode/verifier-policy.json", b"{}")
        original = snapshot(self.root)
        for name in ("initial", "recovery"):
            reserve_run_id(self.root, name)
            self.assertEqual(snapshot(self.root), original)
        self.write(".onecode/verifier-policy.json", b'{"version": 2}')
        self.assertNotEqual(snapshot(self.root), original)
        self.write(".onecode/verifier-policy.json", b"{}")
        self.write("app.py", b"VALUE = 2\n")
        self.assertNotEqual(snapshot(self.root), original)

    def test_generated_evidence_caches_and_dependency_trees_are_excluded(self):
        self.write("app.py")
        before = snapshot(self.root)
        for name in (".git/index", ".venv/bin/python", "venv/lib/dep.py", "node_modules/pkg/index.js",
                     "__pycache__/app.pyc", ".pytest_cache/state", ".ruff_cache/state", ".mypy_cache/state",
                     ".onecode/runs/run1/trace.jsonl", ".onecode/subagents/id/evidence.json",
                     ".onecode/global-ledger.jsonl", ".onecode/global_wal.jsonl", ".onecode/memory.jsonl",
                     ".onecode/global-ledger.lock", ".onecode/global-ledger.2.jsonl",
                     ".onecode/profile-registry/hash.json"):
            self.write(name)
        self.assertEqual(snapshot(self.root), before)

    def test_file_directory_and_broken_symlinks_are_rejected(self):
        for target in ("app.py", "nested", "missing"):
            with self.subTest(target=target):
                self.write("app.py")
                (self.root / "nested").mkdir(exist_ok=True)
                link = self.root / "input-link"
                link.symlink_to(target)
                try:
                    with self.assertRaises((PathGuardError, OSError)):
                        snapshot(self.root)
                finally:
                    link.unlink()

    def test_outside_symlink_is_never_read(self):
        outside = self.root.parent / (self.root.name + "-external")
        outside.write_text("outside-content")
        self.addCleanup(outside.unlink)
        (self.root / "outside.py").symlink_to(outside)
        with self.assertRaises((PathGuardError, OSError)):
            snapshot(self.root)

    def test_fifo_fails_without_waiting_for_a_writer(self):
        os.mkfifo(self.root / "input.pipe")
        script = ("from pathlib import Path\nfrom onecode.kernel.verifier_inputs import snapshot_verifier_inputs\n"
                  "try: snapshot_verifier_inputs(Path(__import__('sys').argv[1]))\n"
                  "except (ValueError, OSError): raise SystemExit(0)\nraise SystemExit(9)\n")
        result = subprocess.run([sys.executable, "-c", script, str(self.root)], capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_hardlinked_files_are_rejected(self):
        source = self.write("app.py")
        os.link(source, self.root / "copy.py")
        with self.assertRaises((PathGuardError, OSError)):
            snapshot(self.root)

    def test_entry_and_byte_caps_fail_closed(self):
        self.write("app.py", b"12345")
        self.write("other.py")
        with patch("onecode.kernel.verifier_inputs.MAX_SNAPSHOT_ENTRIES", 1):
            with self.assertRaisesRegex(PathGuardError, "limit"):
                snapshot(self.root)
        with patch("onecode.kernel.verifier_inputs.MAX_SNAPSHOT_BYTES", 4):
            with self.assertRaisesRegex(PathGuardError, "limit"):
                snapshot(self.root)

    def test_symlink_replacement_between_listing_and_open_is_rejected(self):
        source = self.write("app.py")
        target = self.write("other.py", b"OTHER = 1\n")
        original_open = os.open

        def replacing_open(path, flags, *args, **kwargs):
            if path == "app.py":
                source.unlink()
                source.symlink_to(target)
            return original_open(path, flags, *args, **kwargs)

        with patch("onecode.kernel.verifier_inputs.os.open", side_effect=replacing_open):
            with self.assertRaises((PathGuardError, OSError)):
                snapshot(self.root)

    def test_inflight_content_mutation_and_added_path_are_rejected(self):
        source = self.write("app.py")
        original_read = os.read
        mutated = False

        def changing_read(descriptor, length):
            nonlocal mutated
            block = original_read(descriptor, length)
            if block and not mutated:
                mutated = True
                source.write_bytes(b"VALUE = 9999\n")
            return block

        with patch("onecode.kernel.verifier_inputs.os.read", side_effect=changing_read):
            with self.assertRaises(PathGuardError):
                snapshot(self.root)

        def adding_read(descriptor, length):
            block = original_read(descriptor, length)
            self.write("new.py")
            return block

        with patch("onecode.kernel.verifier_inputs.os.read", side_effect=adding_read):
            with self.assertRaisesRegex(PathGuardError, "changed"):
                snapshot(self.root)

    def test_already_hashed_file_changed_during_later_read_is_rejected(self):
        source = self.write("a.py", b"FIRST\n")
        self.write("z.py", b"SECOND\n")
        original_read = os.read

        def changing_previous(descriptor, length):
            block = original_read(descriptor, length)
            if block == b"SECOND\n":
                source.write_bytes(b"CHANGED\n")
            return block

        with patch("onecode.kernel.verifier_inputs.os.read", side_effect=changing_previous):
            with self.assertRaisesRegex(PathGuardError, "changed"):
                snapshot(self.root)


if __name__ == "__main__":
    unittest.main()

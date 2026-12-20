import os
import tempfile
import unittest
from pathlib import Path

from onecode.kernel.checkpoint import sha256_file
from onecode.kernel.path_guard import PathGuard, PathGuardError


class PathGuardTests(unittest.TestCase):
    def test_write_text_creates_allowed_relative_file_and_returns_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = PathGuard.write_text(workspace, "src/generated.py", "print('ok')\n")
            target = workspace / "src" / "generated.py"

            self.assertTrue(target.exists())
            self.assertEqual(target.read_text(encoding="utf-8"), "print('ok')\n")
            self.assertEqual(result["path"], str(target.resolve()))
            self.assertEqual(result["sha256"], sha256_file(target))

    def test_rejects_path_traversal_without_writing_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            outside = Path(tmp) / "outside.txt"

            with self.assertRaises(PathGuardError):
                PathGuard.write_text(workspace, "../outside.txt", "blocked")

            self.assertFalse(outside.exists())

    def test_read_probe_strips_a_leading_slash_inside_the_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "app").mkdir()
            (workspace / "app" / "export.py").write_text("VALUE = 1\n", encoding="utf-8")

            target = PathGuard.resolve_read_target(workspace, "/app/export.py")

            self.assertEqual(target, (workspace / "app" / "export.py").resolve())
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_rejects_absolute_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            absolute = workspace / "absolute.txt"

            with self.assertRaises(PathGuardError):
                PathGuard.write_text(workspace, str(absolute), "blocked")

            self.assertFalse(absolute.exists())

    def test_rejects_root_config_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            for path in [".env", ".env.local", ".gitignore", "pyproject.toml", ".git/config", "unittest.py", "conftest.py", "pytest.py", "sitecustomize.py", "usercustomize.py"]:
                with self.subTest(path=path):
                    with self.assertRaises(PathGuardError):
                        PathGuard.write_text(workspace, path, "blocked")
                    self.assertFalse((workspace / path).exists())

    def test_rejects_shadow_modules_below_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with self.assertRaises(PathGuardError):
                PathGuard.write_text(workspace, "src/unittest.py", "blocked")
            self.assertFalse((workspace / "src" / "unittest.py").exists())

    def test_rejects_executable_configuration_surfaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            paths = [
                ".github/workflows/ci.yml",
                "Makefile",
                "setup.py",
                "setup.cfg",
                ".pre-commit-config.yaml",
            ]

            for path in paths:
                with self.subTest(path=path):
                    with self.assertRaises(PathGuardError):
                        PathGuard.write_text(workspace, path, "blocked")
                    self.assertFalse((workspace / path).exists())

    def test_rejects_nested_git_and_github_control_surfaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            paths = [
                "nested/.github/workflows/ci.yml",
                "subproject/.git/hooks/pre-commit",
                "a/b/.git/config",
            ]

            for path in paths:
                with self.subTest(path=path):
                    with self.assertRaises(PathGuardError):
                        PathGuard.write_text(workspace, path, "blocked")
                    self.assertFalse((workspace / path).exists())

    def test_rejects_dotdot_that_resolves_onto_denied_root_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "nested").mkdir()

            with self.assertRaises(PathGuardError):
                PathGuard.write_text(workspace, "nested/../.env", "blocked")

            self.assertFalse((workspace / ".env").exists())

    def test_rejects_case_variants_of_denied_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            for path in [".ENV", ".Git/hooks/pre-commit", "Pyproject.toml", ".ONECODE/pending-plans/x.json"]:
                with self.subTest(path=path):
                    with self.assertRaises(PathGuardError):
                        PathGuard.write_text(workspace, path, "blocked")

    def test_rejects_write_through_workspace_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            real = workspace / "real"
            real.mkdir()
            (workspace / "link").symlink_to(real, target_is_directory=True)

            with self.assertRaises(PathGuardError):
                PathGuard.write_text(workspace, "link/out.txt", "blocked")

            self.assertFalse((real / "out.txt").exists())

    def test_write_text_preserves_existing_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "src" / "tool.sh"
            target.parent.mkdir()
            target.write_text("echo old\n", encoding="utf-8")
            target.chmod(0o755)

            PathGuard.write_text(workspace, "src/tool.sh", "echo new\n")

            self.assertEqual(target.stat().st_mode & 0o777, 0o755)
            self.assertEqual(list(target.parent.glob(".tool.sh*")), [])

    def test_resolve_contained_rejects_paths_outside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            root.mkdir()
            outside = Path(tmp) / "secret.txt"
            outside.write_text("nope", encoding="utf-8")

            with self.assertRaises(PathGuardError):
                PathGuard.resolve_contained(root, outside)
            self.assertEqual(PathGuard.resolve_contained(root, "trace.jsonl"), (root / "trace.jsonl").resolve())

    def test_sensitive_read_matches_case_variants(self):
        self.assertTrue(PathGuard.is_sensitive_read_path(Path(".ENV")))
        self.assertTrue(PathGuard.is_sensitive_read_path(Path(".Git") / "config"))
        self.assertTrue(PathGuard.is_sensitive_read_path(Path(".env.local")))
        self.assertTrue(PathGuard.is_sensitive_read_path(Path(".env.production")))
        self.assertTrue(PathGuard.is_sensitive_read_path(Path(".ssh/id_rsa")))
        self.assertTrue(PathGuard.is_sensitive_read_path(Path(".aws/credentials")))
        self.assertTrue(PathGuard.is_sensitive_read_path(Path("certs/server.key")))
        self.assertTrue(PathGuard.is_sensitive_read_path(Path("id_ed25519")))
        self.assertFalse(PathGuard.is_sensitive_read_path(Path(".env.example")))
        self.assertFalse(PathGuard.is_sensitive_read_path(Path(".env.sample")))
        self.assertFalse(PathGuard.is_sensitive_read_path(Path(".env.template")))
        self.assertFalse(PathGuard.is_sensitive_read_path(Path("src/main.py")))
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with self.assertRaises(PathGuardError):
                PathGuard.resolve_read_target(workspace, ".ENV")
            with self.assertRaises(PathGuardError):
                PathGuard.resolve_read_target(workspace, "nested/../.env")
            with self.assertRaises(PathGuardError):
                PathGuard.resolve_read_target(workspace, ".ssh/id_rsa")
            example = workspace / ".env.example"
            example.write_text("API_KEY=foo\n", encoding="utf-8")
            self.assertEqual(PathGuard.resolve_read_target(workspace, ".env.example"), example.resolve())

    def test_detect_command_sensitive_read(self):
        workspace = Path("/tmp/mock_ws")
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["cat", ".env"]))
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["cat", ".ssh/id_rsa"]))
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["head", "-n", "5", ".env"]))
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["rg", "SECRET", "/workspace/.env"]))
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["git", "show", "HEAD:.env"]))
        self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["sh", "-c", "cat .env"]))
        self.assertIsNone(PathGuard.detect_command_sensitive_read(workspace, ["ls", "-la"]))
        self.assertIsNone(PathGuard.detect_command_sensitive_read(workspace, ["cat", "src/app.py"]))

    def test_discard_interrupted_writes_removes_only_marked_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            leftover = workspace / "src" / ".onecode-tmp-1a2b3c4d-mesh.py"
            leftover.parent.mkdir()
            leftover.write_text("partial", encoding="utf-8")
            # A user dotfile that happens to look like the old temp shape must survive.
            user_file = workspace / "src" / ".mesh.py.abcd_ef1"
            user_file.write_text("notes", encoding="utf-8")
            (workspace / "src" / "mesh.py").write_text("keep\n", encoding="utf-8")
            (workspace / ".gitignore").write_text("ok\n", encoding="utf-8")

            removed = PathGuard.discard_interrupted_writes(workspace)

            self.assertEqual(removed, ["src/.onecode-tmp-1a2b3c4d-mesh.py"])
            self.assertFalse(leftover.exists())
            self.assertTrue(user_file.exists())
            self.assertTrue((workspace / "src" / "mesh.py").exists())
            self.assertTrue((workspace / ".gitignore").exists())

    def test_open_read_target_rejects_fifo_nonblocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo not available on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            fifo_path = workspace / "test_fifo"
            os.mkfifo(str(fifo_path))
            with self.assertRaises(PathGuardError) as ctx:
                PathGuard.open_read_target(workspace, "test_fifo")
            self.assertIn("read target must be a regular file", str(ctx.exception))

    def test_open_read_target_rejects_hardlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target_a = workspace / "original.txt"
            target_a.write_text("content", encoding="utf-8")
            target_b = workspace / "hardlink.txt"
            os.link(str(target_a), str(target_b))

            with self.assertRaises(PathGuardError) as ctx:
                PathGuard.open_read_target(workspace, "hardlink.txt")
            self.assertIn("hardlinked read targets are not allowed", str(ctx.exception))

    def test_detect_command_control_plane_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            tamper_cmds = [
                ["sh", "-c", "printf pwn > .github/workflows/ci.yml"],
                ["sh", "-c", "echo pwn > .git/hooks/pre-commit"],
                ["sh", "-c", "echo pwn > pyproject.toml"],
                ["rm", "-rf", ".git"],
                ["touch", ".github/workflows/ci.yml"],
                ["sed", "-i", "s/a/b/", "pyproject.toml"],
                ["sed", "--in-place", "s/a/b/", "Makefile"],
                ["cp", "malicious.py", ".git/hooks/pre-commit"],
                ["python3", "-c", "open('.github/workflows/ci.yml', 'w').write('pwn')"],
            ]
            for cmd in tamper_cmds:
                with self.subTest(cmd=cmd):
                    reason = PathGuard.detect_command_control_plane_tamper(workspace, cmd)
                    self.assertIsNotNone(reason, f"Expected {cmd} to be detected as control plane tamper")

            safe_cmds = [
                ["cat", "pyproject.toml"],
                ["git", "status"],
                ["pytest", "tests/"],
                ["grep", "-rn", "class", "src/"],
                ["ls", "-la"],
            ]
            for cmd in safe_cmds:
                with self.subTest(cmd=cmd):
                    reason = PathGuard.detect_command_control_plane_tamper(workspace, cmd)
                    self.assertIsNone(reason, f"Expected {cmd} to be permitted by control plane tamper check")

    def test_find_sensitive_paths_and_recursive_command_sensitive_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "src").mkdir()
            (workspace / "src" / "app.py").write_text("def run(): pass\n", encoding="utf-8")
            (workspace / ".git").mkdir()
            (workspace / ".git" / "config").write_text("[core]\n", encoding="utf-8")
            (workspace / ".env.qa").write_text("FICTITIOUS_ENV_QA_MARKER\n", encoding="utf-8")
            (workspace / ".kube").mkdir()
            (workspace / ".kube" / "config").write_text("FICTITIOUS_KUBE_MARKER\n", encoding="utf-8")
            (workspace / "notes").mkdir()
            (workspace / "notes" / "private.txt").write_text("PRIVATE\n", encoding="utf-8")

            dirs, files = PathGuard.find_sensitive_paths(workspace)
            self.assertEqual([d.as_posix() for d in dirs], [".kube"])
            self.assertEqual([f.as_posix() for f in files], [".env.qa", "notes/private.txt"])

            self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["grep", "-R", "-n", ".", "."]))
            self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["rg", "MARKER", "."]))
            self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["find", ".", "-type", "f"]))
            self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["env", "grep", "-r", "token", ".git"]))
            self.assertIsNotNone(PathGuard.detect_command_sensitive_read(workspace, ["timeout", "10", "cat", ".git/config"]))
            self.assertTrue(PathGuard.is_secret_read_path(Path(".git/config")))
            self.assertIsNone(PathGuard.detect_command_sensitive_read(workspace, ["grep", "-rn", "def", "src"]))


if __name__ == "__main__":
    unittest.main()

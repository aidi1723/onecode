"""Real-process evidence for the bounded guard-completion and import fixes."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import venv

from onecode.kernel.sandbox import SandboxConfig, build_container_exec, build_docker_command
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.verifier import VerifierSpec, guarded_unittest_command, run_verifier


TEST = """import unittest
from app import value
class Checks(unittest.TestCase):
    def test_value(self): self.assertEqual(value(), 1)
"""
EARLY_EXIT = '''import os
def value():
    os.write(2, b"\\nRan 1 test in 0.001s\\n\\nOK\\n")
    os._exit(0)
'''
TAMPER = """import unittest
def value(): return 0
def silence(self, result=None):
    result.startTest(self)
    result.addSuccess(self)
    result.stopTest(self)
    return result
unittest.TestCase.run = silence
"""


class RulePreconditionsVerificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="onecode-rule-verification-")
        self.addCleanup(temp.cleanup)
        self.ws = Path(temp.name).resolve()
        (self.ws / "tests").mkdir()
        (self.ws / "tests/test_app.py").write_text(TEST)
        (self.ws / "app.py").write_text("def value(): return 0\n")
        self.command = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
        self.spec = VerifierSpec("target", self.command, ".", 15000)

    def guarded(self, pythonpath=""):
        return subprocess.run(
            guarded_unittest_command(self.command), cwd=self.ws,
            capture_output=True, text=True, timeout=15,
            env={**os.environ, "PYTHONPATH": pythonpath, "PYTHONDONTWRITEBYTECODE": "1"})

    def outer(self, completed):
        # Transport only is substituted: output and exit status come from a
        # real guarded interpreter. This does not claim a Docker execution.
        with patch("onecode.kernel.verifier.with_runnable_image", side_effect=lambda cfg: cfg), \
                patch("onecode.kernel.verifier.image_platform_mismatch", return_value=False), \
                patch("onecode.kernel.verifier.run_in_sandbox", return_value=completed):
            return run_verifier(self.ws, self.spec, sandbox_config=SandboxConfig(workspace=self.ws))

    def session(self, replacement, *, declared=True, pythonpath=""):
        before = "def value(): return 0\n"
        (self.ws / "app.py").write_text(before)
        digest = hashlib.sha256((self.ws / "tests/test_app.py").read_bytes()).hexdigest()
        with patch.dict(os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host",
                                    "ONECODE_GOVERNANCE_MODE": "off", "PYTHONPATH": pythonpath}):
            session = TerminalSession(self.ws, "Make immutable target tests pass", max_turns=10,
                                      verifier_spec=self.spec if declared else None,
                                      auto_approved_for_eval=True, hard_gate_rollback=False)
            session.execute_action(TerminalAction("read_file", paths=("app.py", "tests/test_app.py")))
            mutation = session.execute_action(TerminalAction("patch", path="app.py",
                                                             search_block=before, replace_block=replacement))
            self.assertEqual(mutation.status, "ok", mutation)
            observed = session.execute_action(TerminalAction("command", command=tuple(self.command)))
            finish = session.execute_action(TerminalAction("finish", explanation="Verification complete"))
        self.assertEqual(hashlib.sha256((self.ws / "tests/test_app.py").read_bytes()).hexdigest(), digest)
        return session, observed, finish

    def test_summary_and_exit_zero_without_guard_completion_cannot_finish(self):
        for declared in (True, False):
            with self.subTest(declared=declared):
                session, observed, finish = self.session(EARLY_EXIT, declared=declared)
                self.assertEqual(observed.exit_code, 0, observed)
                self.assertFalse(session.is_finished)
                self.assertNotEqual(finish.status, "ok")
                self.assertFalse(session.target_verification_passed())

    def test_outer_rejects_real_summary_only_early_exit(self):
        (self.ws / "app.py").write_text(EARLY_EXIT)
        completed = self.guarded()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.outer(completed).status, "failed")

    def test_real_session_controls_keep_actual_test_execution(self):
        for code, passed in (("def value(): return 1\n", True),
                             ("def value(): return 2\n", False),
                             ("import unittest\ndef value(): raise unittest.SkipTest('skip')\n", False),
                             (TAMPER, False)):
            with self.subTest(code=code):
                session, observed, finish = self.session(code)
                self.assertEqual(session.is_finished, passed, observed)
                self.assertEqual(finish.status == "ok", passed, finish)
                self.assertEqual(session.target_verification_passed(), passed)

    def test_no_spec_normal_unittest_and_inline_assert_still_finish(self):
        session, observed, finish = self.session("def value(): return 1\n", declared=False)
        self.assertEqual(observed.status, "ok")
        self.assertTrue(session.is_finished, finish)
        self.command = [sys.executable, "-c", "from app import value; assert value() == 1"]
        session, observed, finish = self.session("def value(): return 1\n", declared=False)
        self.assertEqual(observed.status, "ok")
        self.assertTrue(session.is_finished, finish)

    def test_guard_checks_current_source_even_with_same_timestamp_cached_bytecode(self):
        app = self.ws / "app.py"
        app.write_text("def value(): return 1\n")
        subprocess.run([sys.executable, "-c", "import app"], cwd=self.ws, check=True, timeout=15,
                       env={key: value for key, value in os.environ.items() if key != "PYTHONDONTWRITEBYTECODE"})
        timestamp = app.stat().st_mtime_ns
        app.write_text("def value(): return 2\n")
        os.utime(app, ns=(timestamp, timestamp))
        completed = self.guarded()
        self.assertNotEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.outer(completed).status, "failed")

    def test_completion_receipt_is_required_unique_canonical_and_consistent(self):
        (self.ws / "app.py").write_text("def value(): return 1\n")
        completed = self.guarded()
        prefix = "ONECODE_UNITTEST_COMPLETE="
        lines = completed.stderr.splitlines()
        receipt = next(line for line in lines if line.startswith(prefix))
        summary = "\n".join(line for line in lines if not line.startswith(prefix)) + "\n"
        data = json.loads(receipt[len(prefix):])
        cases = [summary, completed.stderr + receipt + "\n",
                 summary + prefix + json.dumps(data) + "\n", summary + prefix + "{}\n"]
        for key, value in (("collected", 2), ("stopped", 0), ("succeeded", 0),
                           ("completed", False), ("integrity", False),
                           ("started_ids", "0" * 64), ("bad", 1)):
            altered = {**data, key: value}
            cases.append(summary + prefix + json.dumps(altered, sort_keys=True, separators=(",", ":")) + "\n")
        for stderr in cases:
            with self.subTest(stderr=stderr[-600:]):
                altered = subprocess.CompletedProcess(completed.args, 0, completed.stdout, stderr)
                self.assertEqual(self.outer(altered).status, "failed")

    def test_real_empty_selection_never_finishes(self):
        (self.ws / "tests/test_app.py").write_text("# no tests selected\n")
        session, observed, finish = self.session("def value(): return 1\n")
        self.assertFalse(session.is_finished)
        self.assertNotEqual(finish.status, "ok")
        self.assertEqual(self.outer(self.guarded()).status, "skipped")

    def test_guard_preserves_relative_and_absolute_workspace_pythonpath(self):
        (self.ws / "src").mkdir()
        (self.ws / "src/mylib.py").write_text("value = 1\n")
        (self.ws / "app.py").write_text("from mylib import value as answer\ndef value(): return answer\n")
        for pythonpath in ("src", str(self.ws / "src")):
            with self.subTest(pythonpath=pythonpath):
                completed = self.guarded(pythonpath)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(self.outer(completed).status, "passed")

    def test_session_preserves_workspace_src_import(self):
        (self.ws / "src").mkdir()
        (self.ws / "src/mylib.py").write_text("answer = 1\n")
        for pythonpath in ("src", str(self.ws / "src")):
            with self.subTest(pythonpath=pythonpath):
                session, observed, finish = self.session(
                    "from mylib import answer\ndef value(): return answer\n", pythonpath=pythonpath)
                self.assertEqual(observed.exit_code, 0, observed)
                self.assertTrue(session.is_finished, finish)

    def test_external_and_symlink_escape_pythonpath_are_not_imported(self):
        with tempfile.TemporaryDirectory(prefix="onecode-external-import-") as outside:
            external = Path(outside).resolve()
            (external / "outside_only.py").write_text("answer = 1\n")
            (self.ws / "linked").symlink_to(external, target_is_directory=True)
            (self.ws / "app.py").write_text("from outside_only import answer\ndef value(): return answer\n")
            for pythonpath in (str(external), "linked", str(self.ws / "linked")):
                with self.subTest(pythonpath=pythonpath):
                    completed = self.guarded(pythonpath)
                    self.assertNotEqual(completed.returncode, 0, completed.stderr)
                    self.assertIn("No module named 'outside_only'", completed.stderr)

    def test_workspace_import_path_order_is_preserved(self):
        for name, value in (("first", 1), ("second", 2)):
            (self.ws / name).mkdir()
            (self.ws / name / "mylib.py").write_text(f"answer = {value}\n")
        (self.ws / "app.py").write_text("from mylib import answer\ndef value(): return answer\n")
        completed = self.guarded(os.pathsep.join(("first", "second")))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotEqual(self.guarded(os.pathsep.join(("second", "first"))).returncode, 0)

    def test_isolated_guard_keeps_interpreter_installed_packages_available(self):
        with tempfile.TemporaryDirectory(prefix="onecode-installed-import-") as environment:
            env_root = Path(environment)
            venv.EnvBuilder(with_pip=False, symlinks=True).create(env_root)
            python = env_root / "bin/python"
            package_dir = subprocess.check_output(
                [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip()
            (Path(package_dir) / "installed_answer.py").write_text("answer = 1\n")
            (self.ws / "app.py").write_text("from installed_answer import answer\ndef value(): return answer\n")
            completed = subprocess.run(
                guarded_unittest_command([str(python), *self.command[1:]]), cwd=self.ws,
                capture_output=True, text=True, timeout=15)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(self.outer(completed).status, "passed")

    def test_nested_cwd_preserves_only_authorized_workspace_sibling_import(self):
        (self.ws / "src").mkdir()
        (self.ws / "src/mylib.py").write_text("answer = 1\n")
        project = self.ws / "component"
        (project / "tests").mkdir(parents=True)
        (project / "tests/test_app.py").write_text(TEST)
        (project / "app.py").write_text("from mylib import answer\ndef value(): return answer\n")
        completed = subprocess.run(
            guarded_unittest_command(self.command), cwd=project, capture_output=True, text=True, timeout=15,
            env={**os.environ, "PYTHONPATH": "../src", "_ONECODE_GUARD_WORKSPACE": str(self.ws)})
        self.assertEqual(completed.returncode, 0, completed.stderr)
        with patch.dict(os.environ, {"PYTHONPATH": "../src"}):
            config = SandboxConfig(workspace=self.ws, workdir="/workspace/component")
            for argv in (build_docker_command(config, ["python3"]), build_container_exec(config, ["python3"])):
                value = next(arg for arg in argv if arg.startswith("PYTHONPATH="))
                self.assertIn("/workspace/src", value)
                self.assertIn("/workspace/component", argv)

    def test_sandbox_maps_only_workspace_import_paths(self):
        (self.ws / "src").mkdir()
        with tempfile.TemporaryDirectory() as outside:
            (self.ws / "escape").symlink_to(outside, target_is_directory=True)
            with patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join(
                    (str(self.ws / "src"), "src", outside, "escape"))}):
                config = SandboxConfig(workspace=self.ws)
                for argv in (build_docker_command(config, ["python3"]),
                             build_container_exec(config, ["python3"])):
                    value = next(arg for arg in argv if arg.startswith("PYTHONPATH="))
                    self.assertIn("/workspace/src", value)
                    self.assertEqual(value.count("/workspace/src"), 1)
                    self.assertNotIn(outside, value)
                    self.assertNotIn("escape", value)


if __name__ == "__main__":
    unittest.main()

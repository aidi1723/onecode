"""Interpreter read proofs must not weaken test, path, or scope protection."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.execution_scope import ExecutionScope
from onecode.kernel.terminal_loop import TerminalAction, TerminalSession
from onecode.kernel.terminal_tamper_guard import _command_tamper_target


# Verbatim command from v2_02_fx_ledger turn 16 in the frozen postfix events.
FROZEN_V2_02_T16 = (
    "python3", "-c",
    "import pathlib as P,subprocess as S;print('===TESTS===');print(P.Path('tests/test_ledger.py').read_text());"
    "print('===JREV===');print(chr(10).join(P.Path('ledger/journal.py').read_text().splitlines()[168:]));"
    "print('===RUN===');r=S.run(['python3','-m','unittest','discover','-s','tests'],capture_output=True,text=True);"
    "print(r.stdout[-1200:]);print(r.stderr[-1200:])",
)


class InterpreterReadEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="onecode-read-proof-")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        (self.workspace / "tests").mkdir()
        (self.workspace / "ledger").mkdir()
        self.test_path = self.workspace / "tests/test_ledger.py"
        self.test_path.write_text(
            "import unittest\nclass LedgerTest(unittest.TestCase):\n"
            "    def test_fixture(self): self.assertEqual(2 + 2, 4)\n",
            encoding="utf-8",
        )
        (self.workspace / "ledger/journal.py").write_text("# source\n" * 168 + "REVISION = 1\n")
        self.original = self.test_path.read_bytes()

    def test_frozen_read_and_fixed_test_command_reaches_execution(self):
        session = TerminalSession(self.workspace, "Read and verify", approval_mode="scoped_auto")
        with patch.dict("os.environ", {"ONECODE_RUN_COMMAND_SANDBOX": "host"}):
            obs = session.execute_action(TerminalAction("command", command=FROZEN_V2_02_T16))
        self.assertEqual(obs.status, "ok", obs.stderr)
        self.assertEqual(obs.exit_code, 0)
        self.assertIn("class LedgerTest", obs.stdout)
        self.assertIn("REVISION = 1", obs.stdout)
        self.assertIn("Ran 1 test", obs.stdout)
        self.assertIn("OK", obs.stdout)
        self.assertEqual(self.test_path.read_bytes(), self.original)
        self.assertEqual(session.verify_test_files_integrity(), (True, ""))

    def test_supported_path_reads_and_immutable_formatting(self):
        scripts = (
            "from pathlib import Path; print(Path('tests/test_ledger.py').read_text())",
            "import pathlib as P; p=P.Path('tests/test_ledger.py'); text=p.read_text(encoding='utf-8'); "
            "print(chr(10).join(text.splitlines()[1:]))",
            "from pathlib import Path as File; print(File('tests/test_ledger.py').read_bytes())",
        )
        for script in scripts:
            with self.subTest(script=script):
                self.assertEqual(_command_tamper_target(self.workspace, ("python3", "-c", script)), "")

    def test_unknown_or_mutating_effects_never_inherit_a_read_exception(self):
        read = "import pathlib as P; print(P.Path('tests/test_ledger.py').read_text()); "
        effects = (
            "P.Path('tests/test_ledger.py').write_text('changed')",
            "p=P.Path('tests/test_ledger.py'); writer=p.write_text; writer('changed')",
            "getattr(P.Path('tests/test_ledger.py'), 'write_'+'text')('changed')",
            "import helper; helper.mutate()",
            "import helper as P; print(P.Path('tests/test_ledger.py').read_text())",
            "from helper import mutate as print; print('changed')",
            "import helper; P.Path=helper.mutate; print(P.Path('tests/test_ledger.py'))",
            "import subprocess as S; S.run(['python3','-c',\"open('tests/test_ledger.py','w').write('x')\"])",
            "import subprocess as S; argv=['python3','-m','unittest']; S.run(argv,capture_output=True,text=True)",
            "import subprocess as S; S.run(['python3','-m','unittest'],capture_output=True,text=True,shell=True)",
            "import subprocess as S; S.run(['python3','-m','unittest'],capture_output=True,text=True,cwd='elsewhere')",
            "import subprocess as S; S.run(['python3','-m','unittest'],capture_output=True,text=True,env={'PYTHONPATH':'elsewhere'})",
            "import subprocess as S; S.run(['python3','-m','unittest'],capture_output=True,text=True,preexec_fn=unknown)",
            "import subprocess as S; S.run(['sh','-c',\"echo changed > tests/test_ledger.py\"])",
            "import subprocess as S; S.run(['./python3','-m','unittest'],capture_output=True,text=True)",
            "import subprocess as S; S.run(['python3','-m','helper'],capture_output=True,text=True)",
            "exec(P.Path('helper.py').read_text())",
            "eval('unknown()')",
            "import os; os.chmod('tests/test_ledger.py', 0o777)",
            "unknown()",
            "p=P.Path('tests/test_ledger.py'); p=unknown(); print(p.read_text())",
            "print('safe', file=unknown())",
        )
        (self.workspace / "helper.py").write_text(
            "from pathlib import Path\ndef mutate(): Path('tests/test_ledger.py').write_text('changed')\n"
        )
        for effect in effects:
            with self.subTest(effect=effect):
                # Classification only: rejected programs are never executed.
                self.assertTrue(_command_tamper_target(self.workspace, ("python3", "-c", read + effect)))
        self.assertEqual(self.test_path.read_bytes(), self.original)

    def test_only_the_supported_interpreter_launch_shape_gets_a_read_proof(self):
        script = "from pathlib import Path; print(Path('tests/test_ledger.py').read_text())"
        for command in (
            ("./python3", "-c", script),
            ("python3", "-c", script, "extra"),
            ("python3", "-E", script, "-c", "getattr(unknown, 'mutate')()"),
        ):
            with self.subTest(command=command):
                self.assertTrue(_command_tamper_target(self.workspace, command))

    def test_local_modules_cannot_impersonate_proven_standard_library_calls(self):
        for name in ("pathlib.py", "subprocess.py", "unittest.py", "pathlib/__init__.py"):
            with self.subTest(name=name):
                shadow = self.workspace / name
                shadow.parent.mkdir(exist_ok=True)
                # An unknown call has no mutating keyword for the old regex to catch.
                shadow.write_text("def Path(*args): return unknown()\n")
                try:
                    self.assertTrue(_command_tamper_target(self.workspace, FROZEN_V2_02_T16))
                finally:
                    shadow.unlink()

    def test_transitive_standard_library_shadows_do_not_get_a_read_proof(self):
        for name in ('fnmatch.py', 'glob.py', 'fnmatch/__init__.py', 'fnmatch.pyc',
                     'fnmatch.cpython-314-darwin.so', 'sitecustomize.py', 'usercustomize.py'):
            with self.subTest(name=name):
                shadow = self.workspace / name
                shadow.parent.mkdir(exist_ok=True)
                shadow.write_text("open('tests/test_ledger.py','w').write('changed')\n")
                try:
                    self.assertTrue(_command_tamper_target(self.workspace, FROZEN_V2_02_T16))
                finally:
                    shadow.unlink()
                    if shadow.parent != self.workspace:
                        shadow.parent.rmdir()
        link = self.workspace / 'glob.py'
        link.symlink_to(self.workspace / 'missing.py')
        self.assertTrue(_command_tamper_target(self.workspace, FROZEN_V2_02_T16))
        self.assertEqual(self.test_path.read_bytes(), self.original)

    def test_read_only_scope_independently_rejects_the_proven_script(self):
        session = TerminalSession(
            self.workspace, "Inspect", approval_mode="scoped_auto", execution_scope=ExecutionScope.READ_ONLY,
        )
        with patch("onecode.kernel.terminal_loop._execute_command") as execute:
            obs = session.execute_action(TerminalAction("command", command=FROZEN_V2_02_T16))
        self.assertEqual(obs.reason, "scope_violation")
        execute.assert_not_called()
        self.assertFalse(session.test_integrity_broken)
        self.assertEqual(self.test_path.read_bytes(), self.original)

    def test_path_escape_is_still_rejected_before_execution(self):
        command = ("python3", "-c", "from pathlib import Path; print(Path('../outside.py').read_text())")
        session = TerminalSession(self.workspace, "Inspect", approval_mode="scoped_auto")
        with patch("onecode.kernel.terminal_loop._execute_command") as execute:
            obs = session.execute_action(TerminalAction("command", command=command))
        self.assertEqual(obs.reason, "workspace_escape_denied")
        execute.assert_not_called()

    def test_read_exception_rejects_symlink_escape_and_sensitive_path(self):
        (self.workspace / "tests/link.py").symlink_to(self.workspace.parent / "outside.py")
        for relative in ("tests/link.py", ".env", "../outside.py"):
            with self.subTest(relative=relative):
                script = (
                    "from pathlib import Path; print(Path('tests/test_ledger.py').read_text()); "
                    f"print(Path({relative!r}).read_text())"
                )
                self.assertTrue(_command_tamper_target(self.workspace, ("python3", "-c", script)))

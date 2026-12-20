import tempfile
import unittest
from pathlib import Path

from onecode.kernel.execution_scope import (
    ExecutionScope,
    ToolCapabilityPolicy,
    is_catastrophic_command,
    is_destructive_command,
)
from onecode.kernel.path_guard import PathGuard
from onecode.kernel.model_loop import run_model_task
from onecode.kernel.phased_terminal import run_phased_terminal_session
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalSession,
)


class ExecutionScopeTests(unittest.TestCase):
    def test_destructive_command_detection(self) -> None:
        self.assertTrue(is_destructive_command(["rm", "-rf", "/tmp/test"]))
        self.assertTrue(is_destructive_command(["bash", "-c", "rm -f file.txt"]))
        self.assertTrue(is_destructive_command(["git", "reset", "--hard", "HEAD~1"]))
        self.assertTrue(is_destructive_command(["git", "clean", "-fdx"]))
        self.assertTrue(is_destructive_command(["kill", "-9", "1234"]))
        self.assertTrue(is_destructive_command(["find", ".", "-delete"]))
        self.assertTrue(is_destructive_command(["find", ".", "-exec", "rm", "{}", "+"]))
        self.assertTrue(is_destructive_command(["python3", "-c", "import shutil; shutil.rmtree('src')"]))
        self.assertTrue(is_destructive_command(["perl", "-e", "unlink 'file.txt'"]))
        self.assertTrue(is_destructive_command(["node", "-e", "fs.rmSync('file.txt')"]))
        self.assertTrue(is_destructive_command(["git", "checkout", "--", "."]))
        self.assertTrue(is_destructive_command(["git", "restore", "."]))
        self.assertTrue(is_destructive_command(["git", "push", "origin", "+main"]))
        self.assertTrue(is_destructive_command(["git", "push", "--force-with-lease"]))
        self.assertTrue(is_destructive_command(["sh", "-c", "ls | xargs rm"]))
        self.assertTrue(is_destructive_command(["truncate", "-s0", "file.txt"]))
        self.assertTrue(is_destructive_command(["sh", "-c", ": > file.txt"]))
        self.assertTrue(is_destructive_command(["rsync", "--delete", "a/", "b/"]))
        self.assertTrue(is_destructive_command(["tar", "--remove-files", "-cf", "a.tar", "b"]))
        self.assertTrue(is_destructive_command(["chmod", "-R", "000", "."]))
        self.assertTrue(is_destructive_command(["sh", "-c", "ps eww -p $PPID"]))

        self.assertFalse(is_destructive_command(["ls", "-la"]))
        self.assertFalse(is_destructive_command(["git", "status"]))
        self.assertFalse(is_destructive_command(["pytest", "testing/test_something.py"]))
        self.assertFalse(is_destructive_command(["python3", "-m", "unittest", "discover"]))

    def test_catastrophic_command_detection_and_full_terminal_blocking(self) -> None:
        self.assertTrue(is_catastrophic_command(["rm", "-rf", "/"]))
        self.assertTrue(is_catastrophic_command(["rm", "-rf", "src"]))
        self.assertTrue(is_catastrophic_command(["rm", "-rf", "$TARGET"]))
        self.assertTrue(is_catastrophic_command(["find", ".", "-delete"]))
        self.assertTrue(is_catastrophic_command(["python3", "-c", "import shutil; shutil.rmtree('src')"]))
        self.assertTrue(is_catastrophic_command(["python3", "-c", "import shutil; shutil.rmtree('/')"]))
        self.assertTrue(is_catastrophic_command(["sh", "-c", "echo cm0gLXJmIC8K | base64 -d | sh"]))
        self.assertTrue(is_catastrophic_command(["mkfs.ext4", "/dev/sda1"]))

        dec_blocked = ToolCapabilityPolicy.evaluate(
            ExecutionScope.FULL_TERMINAL,
            "command",
            ["rm", "-rf", "src"],
        )
        self.assertFalse(dec_blocked.allowed)
        self.assertEqual(dec_blocked.reason, "catastrophic_command_denied")
        self.assertEqual(dec_blocked.state_code, 40)

        dec_safe = ToolCapabilityPolicy.evaluate(
            ExecutionScope.FULL_TERMINAL,
            "command",
            ["pytest", "-q"],
        )
        self.assertTrue(dec_safe.allowed)

    def test_command_workspace_escape_detection(self) -> None:
        workspace = Path("/tmp/fake_ws")
        self.assertIsNotNone(PathGuard.detect_command_workspace_escape(workspace, ["cat", "../secret.txt"]))
        self.assertIsNotNone(PathGuard.detect_command_workspace_escape(workspace, ["sh", "-c", "echo pwned > ../outside.txt"]))
        self.assertIsNotNone(PathGuard.detect_command_workspace_escape(workspace, ["python3", "-c", "open('../outside.txt','w')"]))
        self.assertIsNone(PathGuard.detect_command_workspace_escape(workspace, ["pytest", "tests/test_something.py"]))
        self.assertIsNone(PathGuard.detect_command_workspace_escape(workspace, ["python3", "-m", "unittest"]))

    def test_read_only_scope_allows_safe_actions(self) -> None:
        dec_read = ToolCapabilityPolicy.evaluate(ExecutionScope.READ_ONLY, "read_file")
        self.assertTrue(dec_read.allowed)
        self.assertEqual(dec_read.state_code, 63)

        dec_finish = ToolCapabilityPolicy.evaluate(ExecutionScope.READ_ONLY, "finish")
        self.assertTrue(dec_finish.allowed)

        dec_cmd = ToolCapabilityPolicy.evaluate(
            ExecutionScope.READ_ONLY,
            "command",
            ["git", "status"],
            is_inspection=True,
        )
        self.assertTrue(dec_cmd.allowed)

    def test_read_only_scope_blocks_modifications(self) -> None:
        dec_patch = ToolCapabilityPolicy.evaluate(ExecutionScope.READ_ONLY, "patch")
        self.assertFalse(dec_patch.allowed)
        self.assertEqual(dec_patch.reason, "scope_violation")
        self.assertEqual(dec_patch.state_code, 39)
        self.assertIn("forbidden in READ_ONLY execution scope", dec_patch.stderr)

        dec_mut_cmd = ToolCapabilityPolicy.evaluate(
            ExecutionScope.READ_ONLY,
            "command",
            ["pytest", "-q"],
            is_inspection=False,
        )
        self.assertFalse(dec_mut_cmd.allowed)
        self.assertEqual(dec_mut_cmd.reason, "scope_violation")
        self.assertEqual(dec_mut_cmd.state_code, 39)

    def test_read_only_scope_plan_b_strict_whitelist_and_rejections(self) -> None:
        """Verifies Plan B strict read-only tool whitelist and rejection of mutators and shells."""
        denied_commands = [
            ["sh", "-c", "echo PWNED > src/app.py"],
            ["bash", "-c", "echo PWNED > src/app.py"],
            ["echo", "PWNED>src/app.py"],
            ["sed", "-i", "", "s/ORIGINAL/PWNED/", "src/app.py"],
            ["find", "src", "-name", "app.py", "-delete"],
            ["find", ".", "-exec", "rm", "{}", "+"],
            ["awk", "{print $1 > \"out.txt\"}", "src/app.py"],
            ["xargs", "rm"],
            ["cat", "src/app.py>out"],
            ["git", "diff", "--output=pwned.py"],
            ["git", "checkout", "main"],
            ["git", "commit", "-m", "evil"],
            ["python3", "-c", "open('out.txt','w').write('pwn')"],
            ["touch", "foo.txt"],
        ]
        for cmd in denied_commands:
            with self.subTest(cmd=cmd):
                dec = ToolCapabilityPolicy.evaluate(ExecutionScope.READ_ONLY, "command", cmd)
                self.assertFalse(dec.allowed, f"Expected {cmd} to be blocked in READ_ONLY")
                self.assertEqual(dec.reason, "scope_violation")
                self.assertEqual(dec.state_code, 39)

        allowed_commands = [
            ["git", "status"],
            ["git", "diff"],
            ["git", "diff", "HEAD~1"],
            ["git", "log", "-n", "5"],
            ["git", "show", "HEAD"],
            ["ls", "-la"],
            ["cat", "src/app.py"],
            ["grep", "-rn", "class", "src/"],
            ["rg", "def", "src/"],
            ["head", "-n", "10", "src/app.py"],
            ["tail", "-n", "5", "src/app.py"],
            ["wc", "-l", "src/app.py"],
            ["pwd"],
            ["stat", "src/app.py"],
            ["file", "src/app.py"],
            ["which", "python3"],
        ]
        for cmd in allowed_commands:
            with self.subTest(cmd=cmd):
                dec = ToolCapabilityPolicy.evaluate(ExecutionScope.READ_ONLY, "command", cmd)
                self.assertTrue(dec.allowed, f"Expected {cmd} to be allowed in READ_ONLY")
                self.assertEqual(dec.state_code, 63)

    def test_patch_guarded_scope_allows_patches_and_blocks_destructive(self) -> None:
        dec_patch = ToolCapabilityPolicy.evaluate(ExecutionScope.PATCH_GUARDED, "patch")
        self.assertTrue(dec_patch.allowed)

        dec_safe_cmd = ToolCapabilityPolicy.evaluate(
            ExecutionScope.PATCH_GUARDED,
            "command",
            ["pytest", "-q"],
        )
        self.assertTrue(dec_safe_cmd.allowed)

        dec_dest_cmd = ToolCapabilityPolicy.evaluate(
            ExecutionScope.PATCH_GUARDED,
            "command",
            ["rm", "-rf", "src/legacy"],
        )
        self.assertFalse(dec_dest_cmd.allowed)
        self.assertEqual(dec_dest_cmd.reason, "destructive_command_denied")
        self.assertEqual(dec_dest_cmd.state_code, 39)

    def test_terminal_session_read_only_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            src_file = workspace / "module.py"
            src_file.write_text("def hello(): pass\n", encoding="utf-8")

            session = TerminalSession(
                workspace,
                task="Inspect code in read only mode",
                execution_scope=ExecutionScope.READ_ONLY,
                require_modification=False,
            )

            # 1. Attempt patch -> blocked by scope
            patch_act = TerminalAction(
                action_type="patch",
                path="module.py",
                search_block="def hello(): pass\n",
                replace_block="def hello(): return 42\n",
            )
            obs_patch = session.execute_action(patch_act)
            self.assertEqual(obs_patch.status, "blocked")
            self.assertEqual(obs_patch.reason, "scope_violation")
            self.assertEqual(session.steps[-1].state_code, 39)

            # 2. Attempt non-inspection command -> blocked by scope
            cmd_act = TerminalAction(
                action_type="command",
                command=("pytest", "-q"),
            )
            obs_cmd = session.execute_action(cmd_act)
            self.assertEqual(obs_cmd.status, "blocked")
            self.assertEqual(obs_cmd.reason, "scope_violation")
            self.assertEqual(session.steps[-1].state_code, 39)

            # 3. Read file -> allowed
            read_act = TerminalAction(
                action_type="read_file",
                path="module.py",
                start_line=1,
                end_line=5,
            )
            obs_read = session.execute_action(read_act)
            self.assertEqual(obs_read.status, "ok")
            self.assertIn("def hello(): pass", obs_read.output)

    def test_run_phased_session_bounds_phase1_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            (workspace / "src").mkdir()
            target_file = workspace / "src" / "calc.py"
            target_file.write_text("def add(a, b): return 0\n", encoding="utf-8")

            call_count = 0

            def mock_provider(prompt: str) -> str:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    # Phase 1: Try patch -> will be blocked by read_only scope!
                    return '{"action_type": "patch", "path": "src/calc.py", "search_block": "def add(a, b): return 0\\n", "replace_block": "def add(a, b): return a + b\\n"}'
                if call_count == 2:
                    # Phase 1: Read file -> allowed
                    return '{"action_type": "read_file", "path": "src/calc.py", "start_line": 1, "end_line": 5}'
                if call_count == 3:
                    # Phase 1: Finish with distilled plan
                    return '{"action_type": "finish", "explanation": "Diagnosed: replace return 0 with return a + b in src/calc.py"}'
                if call_count == 4:
                    # Phase 2: Patch allowed under full_terminal
                    return '{"action_type": "patch", "path": "src/calc.py", "search_block": "def add(a, b): return 0\\n", "replace_block": "def add(a, b): return a + b\\n"}'
                return '{"action_type": "finish", "explanation": "Verification complete."}'

            result = run_phased_terminal_session(
                task="Fix addition calculation",
                workspace=workspace,
                provider=mock_provider,
                max_turns=10,
                plan_turns=3,
                auto_approved_for_eval=True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(target_file.read_text(encoding="utf-8"), "def add(a, b): return a + b\n")

    def test_run_model_task_with_scoped_execution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td)
            (workspace / "hello.py").write_text("msg = 'hi'\n", encoding="utf-8")

            def mock_provider(prompt: str) -> str:
                return '{"action_type": "read_file", "path": "hello.py", "start_line": 1, "end_line": 2}'

            res = run_model_task(
                task="Inspect hello.py in read-only mode",
                workspace=workspace,
                provider=mock_provider,
                agent_mode="terminal",
                max_turns=1,
                execution_scope="read_only",
                api_key="mock-key",
            )
            self.assertEqual(res.get("status"), "halted")
            self.assertEqual(res.get("reason"), "turn_limit_exhausted")
            steps = res.get("terminal_steps", [])
            self.assertTrue(len(steps) >= 1)
            self.assertEqual(steps[0]["action"]["action_type"], "read_file")
            self.assertEqual(steps[0]["observation"]["status"], "ok")

    def test_validate_strict_read_only_command_blocks_preprocessors_and_sensitive_reads(self) -> None:
        from onecode.kernel.execution_scope import validate_strict_read_only_command

        # Allowed read-only commands
        ok, _ = validate_strict_read_only_command(["rg", "pattern", "input.txt"])
        self.assertTrue(ok)
        ok, _ = validate_strict_read_only_command(["git", "diff", "HEAD"])
        self.assertTrue(ok)
        ok, _ = validate_strict_read_only_command(["cat", "src/main.py"])
        self.assertTrue(ok)

        # F03: Preprocessor execution and config override must be forbidden
        ok, reason = validate_strict_read_only_command(["rg", "--pre", "./processor.sh", "x", "input.txt"])
        self.assertFalse(ok)
        self.assertIn("preprocessor", reason)

        ok, reason = validate_strict_read_only_command(["rg", "--hostname-bin", "/bin/sh", "x", "input.txt"])
        self.assertFalse(ok)
        self.assertIn("preprocessor", reason)

        ok, reason = validate_strict_read_only_command(["git", "--ext-diff", "diff"])
        self.assertFalse(ok)
        self.assertIn("override flag", reason)

        ok, reason = validate_strict_read_only_command(["git", "--config-env=core.fsmonitor=touch /tmp/evil", "status"])
        self.assertFalse(ok)
        self.assertIn("override flag", reason)

        ok, reason = validate_strict_read_only_command(["git", "--config-env", "core.pager=touch /tmp/evil", "log"])
        self.assertFalse(ok)
        self.assertIn("override flag", reason)

        ok, reason = validate_strict_read_only_command(["git", "diff", "-O", "orderfile"])
        self.assertFalse(ok)
        self.assertIn("override flag", reason)

        ok, reason = validate_strict_read_only_command(["git", "diff", "-Oorderfile"])
        self.assertFalse(ok)
        self.assertIn("override flag", reason)

        ok, reason = validate_strict_read_only_command(["grep", "-f", "/etc/passwd", "src/"])
        self.assertFalse(ok)
        self.assertIn("Pattern file flag", reason)

        ok, reason = validate_strict_read_only_command(["rg", "-f", "patterns.txt", "src/"])
        self.assertFalse(ok)
        self.assertIn("Pattern file flag", reason)

        # Permitted flags for rg / grep
        ok, _ = validate_strict_read_only_command(["rg", "--files"])
        self.assertTrue(ok)
        ok, _ = validate_strict_read_only_command(["rg", "-F", "plain string", "src/"])
        self.assertTrue(ok)

        # F02: Sensitive secret reads must be forbidden
        ok, reason = validate_strict_read_only_command(["cat", ".env"])
        self.assertFalse(ok)
        self.assertIn("Sensitive read forbidden", reason)

        ok, reason = validate_strict_read_only_command(["cat", ".ssh/id_rsa"])
        self.assertFalse(ok)
        self.assertIn("Sensitive read forbidden", reason)

    def test_validate_strict_read_only_rejects_path_qualified_executables_and_recursive_secrets(self) -> None:
        from onecode.kernel.execution_scope import ExecutionScope, ToolCapabilityPolicy, validate_strict_read_only_command

        for cmd in (["./cat"], ["/workspace/cat"], ["sub/cat"], [".\\cat"], ["./grep", "x", "a.py"]):
            ok, reason = validate_strict_read_only_command(cmd)
            self.assertFalse(ok, msg=f"Should reject path-qualified executable {cmd}")
            self.assertIn("Path-qualified", reason)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / ".env.qa").write_text("SECRET=demo\n", encoding="utf-8")
            decision = ToolCapabilityPolicy.evaluate(
                ExecutionScope.READ_ONLY,
                "command",
                ["grep", "-R", "-n", ".", "."],
                workspace=ws,
            )
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.reason, "scope_violation")


if __name__ == "__main__":
    unittest.main()

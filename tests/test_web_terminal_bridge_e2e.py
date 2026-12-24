import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.kernel.verifier import VerifierResult
from onecode.web.api_handlers import stream_chat_completion


class _ScriptedTerminalProvider:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self._idx = 0

    def complete(self, prompt: str, **kwargs):
        if self._idx >= len(self._responses):
            raise RuntimeError("script exhausted")
        text = self._responses[self._idx]
        self._idx += 1
        return text


class WebTerminalBridgeE2ETests(unittest.TestCase):
    def test_scoped_auto_patch_guarded_streams_real_terminal_edit_and_verifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "src").mkdir()
            (workspace / "tests").mkdir()
            (workspace / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (workspace / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import add\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n",
                encoding="utf-8",
            )
            script = _ScriptedTerminalProvider([
                json.dumps({"action_type": "read_file", "path": "src/app.py"}),
                json.dumps({
                    "action_type": "patch",
                    "path": "src/app.py",
                    "search_block": "return a - b",
                    "replace_block": "return a + b",
                }),
                json.dumps({"action_type": "command", "command": ["python3", "-m", "unittest", "discover", "-s", "tests"]}),
                json.dumps({"action_type": "finish", "explanation": "Fixed add() to sum its arguments."}),
            ])
            passed_verifier = VerifierResult(
                id="python-unittest",
                status="passed",
                reason=None,
                failure_kind=None,
                exit_code=0,
                duration_ms=10,
                stdout_tail="OK",
                stderr_tail="",
                stdout_sha256="0" * 64,
                stderr_sha256="0" * 64,
                cwd=".",
                command=["python3", "-m", "unittest"],
            )
            chunks: list[bytes] = []
            env = {
                "ONECODE_HOME": str(workspace / ".home"),
                "ONECODE_WORKSPACE_ROOT": str(workspace),
                "ONECODE_ALLOWED_WORKSPACE_ROOTS": str(workspace),
                "ONECODE_AGENT_MODE": "terminal",
                "ONECODE_APPROVAL_MODE": "scoped_auto",
                "ONECODE_EXECUTION_SCOPE": "patch_guarded",
                "ONECODE_ROLLBACK_ON_FAILURE": "1",
                "ONECODE_RUN_COMMAND_SANDBOX": "host",
                "ONECODE_MODEL_PROVIDER": "chat",
                "ONECODE_MODEL": "offline-test",
                "OPENAI_API_KEY": "offline-key",
            }
            with patch.dict(os.environ, env, clear=True), patch(
                "onecode.kernel.model_loop.build_provider",
                return_value=script,
            ), patch(
                "onecode.kernel.verifier.run_verifier",
                return_value=passed_verifier,
            ):
                payload, status = stream_chat_completion(
                    {
                        "model": "onecode-agent",
                        "stream": True,
                        "messages": [{"role": "user", "content": "修改 src/app.py 修复 add 函数并验证"}],
                    },
                    chunks.append,
                )

            self.assertEqual(status, 200)
            self.assertEqual(payload["onecode"]["result"]["status"], "completed")
            self.assertEqual(payload["onecode"]["result"]["delivery_status"], "deliverable")
            self.assertIn("return a + b", (workspace / "src" / "app.py").read_text(encoding="utf-8"))
            self.assertTrue(all(chunk.startswith(b"data: ") for chunk in chunks))
            self.assertFalse(any(b"event: " in chunk for chunk in chunks))
            self.assertEqual(chunks[-1], b"data: [DONE]\n\n")
            joined = b"".join(chunks).decode("utf-8")
            self.assertIn("Turn 1: read_file", joined)
            self.assertIn("Turn 2: patch", joined)
            self.assertIn("Fixed add() to sum its arguments.", joined)

    def test_patch_guarded_blocks_destructive_command_and_test_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "src").mkdir()
            (workspace / "tests").mkdir()
            (workspace / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (workspace / "tests" / "test_app.py").write_text("ORIGINAL = True\n", encoding="utf-8")
            script = _ScriptedTerminalProvider([
                json.dumps({"action_type": "command", "command": ["rm", "-rf", "src"]}),
                json.dumps({"action_type": "write_file", "path": "tests/test_app.py", "content": "TAMPERED = True\n"}),
                json.dumps({"action_type": "finish", "explanation": "done"}),
            ])
            chunks: list[bytes] = []
            env = {
                "ONECODE_HOME": str(workspace / ".home"),
                "ONECODE_WORKSPACE_ROOT": str(workspace),
                "ONECODE_ALLOWED_WORKSPACE_ROOTS": str(workspace),
                "ONECODE_AGENT_MODE": "terminal",
                "ONECODE_APPROVAL_MODE": "scoped_auto",
                "ONECODE_EXECUTION_SCOPE": "patch_guarded",
                "ONECODE_ROLLBACK_ON_FAILURE": "1",
                "ONECODE_RUN_COMMAND_SANDBOX": "host",
                "ONECODE_MODEL_PROVIDER": "chat",
                "ONECODE_MODEL": "offline-test",
                "OPENAI_API_KEY": "offline-key",
            }
            with patch.dict(os.environ, env, clear=True), patch(
                "onecode.kernel.model_loop.build_provider",
                return_value=script,
            ):
                payload, status = stream_chat_completion(
                    {
                        "model": "onecode-agent",
                        "stream": True,
                        "messages": [{"role": "user", "content": "修改 src/app.py"}],
                        "metadata": {"max_turns": 3},
                    },
                    chunks.append,
                )

            self.assertEqual(status, 200)
            self.assertNotEqual(payload["onecode"]["result"]["status"], "completed")
            self.assertEqual((workspace / "src" / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertEqual((workspace / "tests" / "test_app.py").read_text(encoding="utf-8"), "ORIGINAL = True\n")
            joined = b"".join(chunks).decode("utf-8")
            self.assertIn("destructive_command_denied", joined)
            self.assertIn("preset_test_immutable", joined)

    def test_bare_strict_mode_blocks_mutation_without_corrupt_plan_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "src").mkdir()
            (workspace / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            script = _ScriptedTerminalProvider([
                json.dumps({"action_type": "write_file", "path": "src/app.py", "content": "VALUE = 2\n"}),
            ])
            chunks: list[bytes] = []
            env = {
                "ONECODE_HOME": str(workspace / ".home"),
                "ONECODE_WORKSPACE_ROOT": str(workspace),
                "ONECODE_ALLOWED_WORKSPACE_ROOTS": str(workspace),
                "ONECODE_MODEL_PROVIDER": "chat",
                "ONECODE_MODEL": "offline-test",
                "OPENAI_API_KEY": "offline-key",
            }
            with patch.dict(os.environ, env, clear=True), patch(
                "onecode.kernel.model_loop.build_provider",
                return_value=script,
            ):
                payload, status = stream_chat_completion(
                    {
                        "model": "onecode-agent",
                        "stream": True,
                        "messages": [{"role": "user", "content": "修改 src/app.py"}],
                        "metadata": {"max_turns": 1},
                    },
                    chunks.append,
                )

            self.assertEqual(status, 200)
            self.assertEqual((workspace / "src" / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            content = payload["choices"][0]["message"]["content"]
            self.assertNotIn("`None`", content)
            self.assertIn("scoped_auto", content)


if __name__ == "__main__":
    unittest.main()

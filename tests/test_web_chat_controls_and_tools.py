from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from onecode.kernel.verifier import VerifierResult
from onecode.web.api_handlers import handle_chat_completion, stream_chat_completion


class _FakeHttpResponse:
    def __init__(self, body: dict) -> None:
        self._raw = json.dumps(body).encode("utf-8")

    def read(self, n: int = -1) -> bytes:
        data = self._raw
        self._raw = b""
        return data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class WebChatControlsAndToolsTests(unittest.TestCase):
    def test_use_overrides_are_stateless_per_conversation_and_enforce_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2, tempfile.TemporaryDirectory() as outside:
            ws1 = str(Path(tmp1).resolve())
            ws2 = str(Path(tmp2).resolve())
            allowed = f"{ws1}{os.pathsep}{ws2}"
            with patch.dict("os.environ", {
                "ONECODE_WORKSPACE_ROOT": ws1,
                "ONECODE_ALLOWED_WORKSPACE_ROOTS": allowed,
                "ONECODE_MODEL_PROVIDER": "chat",
                "OPENAI_API_KEY": "offline-key",
            }, clear=True), patch(
                "onecode.web.api.run_model_task",
                return_value={"status": "completed", "reason": "agent_finished", "agent_mode": "phased_terminal"},
            ) as run_model:
                # /use confirmation works offline and validates workspace
                ok_use, code = handle_chat_completion({
                    "messages": [{"role": "user", "content": f"/use ws={ws2} mode=phased_terminal verifier=python-unittest turns=9"}],
                })
                self.assertEqual(code, 200)
                self.assertEqual(ok_use["onecode"]["mode"], "command")
                self.assertIn(ws2, ok_use["choices"][0]["message"]["content"])
                run_model.assert_not_called()

                # Follow-up in same conversation inherits ws2, phased_terminal, verifier, turns
                _, code = handle_chat_completion({
                    "messages": [
                        {"role": "user", "content": f"/use ws={ws2} mode=phased_terminal verifier=python-unittest turns=9"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "修改 src/a.py"},
                    ],
                })
                self.assertEqual(code, 200)
                self.assertEqual(run_model.call_args.kwargs["workspace"], Path(ws2))
                self.assertEqual(run_model.call_args.kwargs["agent_mode"], "phased_terminal")
                self.assertEqual(run_model.call_args.kwargs["max_turns"], 9)
                self.assertEqual(run_model.call_args.kwargs["verifier_specs"][0].id, "python-unittest")
                self.assertNotIn("/use", run_model.call_args.args[0])

                # Separate conversation without /use stays on default ws1/terminal
                _, code = handle_chat_completion({
                    "messages": [{"role": "user", "content": "修改 src/b.py"}],
                })
                self.assertEqual(code, 200)
                self.assertEqual(run_model.call_args.kwargs["workspace"], Path(ws1))
                self.assertEqual(run_model.call_args.kwargs["agent_mode"], "terminal")

                # /use reset clears prior overrides
                _, code = handle_chat_completion({
                    "messages": [
                        {"role": "user", "content": f"/use ws={ws2} mode=phased_terminal"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "/use reset"},
                        {"role": "assistant", "content": "reset"},
                        {"role": "user", "content": "修改 src/c.py"},
                    ],
                })
                self.assertEqual(code, 200)
                self.assertEqual(run_model.call_args.kwargs["workspace"], Path(ws1))
                self.assertEqual(run_model.call_args.kwargs["agent_mode"], "terminal")

                # Workspace outside ONECODE_ALLOWED_WORKSPACE_ROOTS is rejected
                _, denied_code = handle_chat_completion({
                    "messages": [
                        {"role": "user", "content": f"/use ws={outside}"},
                        {"role": "assistant", "content": "denied"},
                        {"role": "user", "content": "修改 src/c.py"},
                    ],
                })
                self.assertEqual(denied_code, 400)

    def test_verifiers_verify_phased_readonly_run_and_resume_commands(self) -> None:
        passed = VerifierResult(
            id="python-unittest", status="passed", reason=None, failure_kind=None,
            exit_code=0, duration_ms=12, stdout_tail="OK", stderr_tail="",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "ONECODE_WORKSPACE_ROOT": tmp,
            "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp,
            "ONECODE_MODEL_PROVIDER": "chat",
            "OPENAI_API_KEY": "offline-key",
        }, clear=True), patch("onecode.kernel.verifier.run_verifier", return_value=passed), patch(
            "onecode.web.api.run_model_task",
            return_value={"status": "completed", "reason": "agent_finished", "agent_mode": "terminal", "run_id": "res-1"},
        ) as run_model:
            p_list, code = handle_chat_completion({"messages": [{"role": "user", "content": "/verifiers"}]})
            self.assertEqual(code, 200)
            self.assertIn("python-unittest", p_list["choices"][0]["message"]["content"])

            p_ver, code = handle_chat_completion({"messages": [{"role": "user", "content": "/verify python-unittest"}]})
            self.assertEqual(code, 200)
            self.assertIn("passed", p_ver["choices"][0]["message"]["content"])

            _, code = handle_chat_completion({"messages": [{"role": "user", "content": "/phased refactor src/a.py"}]})
            self.assertEqual(code, 200)
            self.assertEqual(run_model.call_args.kwargs["agent_mode"], "phased_terminal")
            self.assertTrue(run_model.call_args.kwargs["phased"])

            _, code = handle_chat_completion({"messages": [{"role": "user", "content": "/readonly inspect src/a.py"}]})
            self.assertEqual(code, 200)
            self.assertEqual(run_model.call_args.kwargs["execution_scope"], "read_only")

            _, code = handle_chat_completion({
                "messages": [{"role": "user", "content": "/run mode=phased_terminal verifier=python-unittest turns=7 -- fix src/a.py"}]
            })
            self.assertEqual(code, 200)
            self.assertEqual(run_model.call_args.kwargs["agent_mode"], "phased_terminal")
            self.assertEqual(run_model.call_args.kwargs["verifier_specs"][0].id, "python-unittest")
            self.assertEqual(run_model.call_args.kwargs["max_turns"], 7)

            chunks: list[bytes] = []

            def fake_resume(*args, on_turn=None, **kwargs):
                if on_turn:
                    on_turn({"turn": 1, "action": {"action_type": "read_file", "path": "src/a.py"}, "observation": {"status": "ok"}, "state_code": 63})
                return {"status": "completed", "reason": "agent_finished", "agent_mode": "terminal", "run_id": "res-2"}

            run_model.side_effect = fake_resume
            _, code = stream_chat_completion({"messages": [{"role": "user", "content": "/resume r-old continue work"}]}, chunks.append)
            self.assertEqual(code, 200)
            self.assertEqual(run_model.call_args.kwargs["resume_from_run_id"], "r-old")
            self.assertTrue(any(b"Turn 1: read_file" in c for c in chunks))
            self.assertEqual(chunks[-1], b"data: [DONE]\n\n")

    def test_openai_tools_and_tool_calls_passthrough_non_stream_and_stream(self) -> None:
        tool_def = [{
            "type": "function",
            "function": {
                "name": "onecode_run_task",
                "parameters": {"type": "object", "properties": {"workspace": {"type": "string"}, "task": {"type": "string"}}},
            },
        }]
        upstream_tool_reply = {
            "id": "chatcmpl-tool-1",
            "created": 1700000000,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "onecode_run_task", "arguments": '{"workspace":"/w","task":"fix bug"}'},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22},
        }
        upstream_final_reply = {
            "id": "chatcmpl-tool-2",
            "created": 1700000001,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "Task completed and verified."},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        }
        captured_bodies: list[dict] = []

        def fake_open(req, timeout=None):
            captured_bodies.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse(upstream_tool_reply if len(captured_bodies) == 1 else upstream_final_reply)

        fake_opener = MagicMock()
        fake_opener.open.side_effect = fake_open

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "ONECODE_WORKSPACE_ROOT": tmp,
            "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp,
            "ONECODE_MODEL_PROVIDER": "chat",
            "OPENAI_API_KEY": "offline-key",
        }, clear=True), patch("onecode.kernel.http_safety.safe_opener", return_value=fake_opener), patch(
            "onecode.web.api.run_model_task"
        ) as run_model:
            # Non-streaming turn 1 returning tool_calls with content=None
            payload1, code1 = handle_chat_completion({
                "model": "onecode-agent",
                "tools": tool_def,
                "messages": [{"role": "user", "content": "修改 src/a.py"}],
            })
            self.assertEqual(code1, 200)
            self.assertEqual(payload1["onecode"]["mode"], "tool_passthrough")
            self.assertEqual(payload1["choices"][0]["finish_reason"], "tool_calls")
            self.assertEqual(payload1["choices"][0]["message"]["tool_calls"][0]["id"], "call_1")
            self.assertEqual(captured_bodies[0]["tools"], tool_def)

            # Streaming turn 2 with role=tool result
            chunks: list[bytes] = []
            payload2, code2 = stream_chat_completion({
                "model": "onecode-agent",
                "stream": True,
                "tools": tool_def,
                "messages": [
                    {"role": "user", "content": "修改 src/a.py"},
                    {"role": "assistant", "content": None, "tool_calls": upstream_tool_reply["choices"][0]["message"]["tool_calls"]},
                    {"role": "tool", "tool_call_id": "call_1", "content": '{"status":"completed"}'},
                ],
            }, chunks.append)
            self.assertEqual(code2, 200)
            self.assertEqual(captured_bodies[1]["messages"][2]["role"], "tool")
            self.assertEqual(captured_bodies[1]["messages"][2]["tool_call_id"], "call_1")
            self.assertIn("Task completed and verified.", b"".join(chunks).decode("utf-8"))
            self.assertEqual(chunks[-1], b"data: [DONE]\n\n")
            run_model.assert_not_called()

            # Streaming tool_calls chunks emit delta.tool_calls + finish_reason="tool_calls"
            fake_open_tc = MagicMock()
            fake_open_tc.open.return_value = _FakeHttpResponse(upstream_tool_reply)
            tc_chunks: list[bytes] = []
            with patch("onecode.kernel.http_safety.safe_opener", return_value=fake_open_tc):
                _, tc_code = stream_chat_completion({
                    "model": "onecode-agent",
                    "stream": True,
                    "tools": tool_def,
                    "messages": [{"role": "user", "content": "修改 src/a.py"}],
                }, tc_chunks.append)
            self.assertEqual(tc_code, 200)
            joined = b"".join(tc_chunks).decode("utf-8")
            self.assertIn('"tool_calls"', joined)
            self.assertIn('"finish_reason": "tool_calls"', joined)
            self.assertEqual(tc_chunks[-1], b"data: [DONE]\n\n")


if __name__ == "__main__":
    unittest.main()

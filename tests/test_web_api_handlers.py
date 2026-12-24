import tempfile
import unittest
from unittest.mock import patch, MagicMock
from pathlib import Path

from onecode.web.api import (
    handle_onecode_project_status,
    handle_onecode_project_init,
    handle_onecode_runs_list,
    handle_onecode_metrics,
    handle_onecode_run_inspect,
    handle_onecode_run_resume,
    handle_onecode_plan_approval,
    handle_onecode_verifier_presets,
    handle_onecode_verifier_policy_get,
    handle_onecode_verifier_policy_write,
    handle_onecode_model_config_get,
    handle_onecode_model_config_write,
    handle_onecode_models_discover,
    handle_onecode_gateway_adjudicate,
    handle_onecode_doctor,
    handle_onecode_audit_self,
    handle_onecode_run_evidence,
    read_json_document,
    model_timeout_seconds_from_env,
    parse_limit,
    parse_window_seconds,
    direct_chat_completion,
    run_light_task
)

class TestWebApiHandlers(unittest.TestCase):
    def test_duplicate_run_ids_return_conflict_during_survey_and_execution(self):
        from onecode.kernel.run_id import RunIdConflict, reserve_run_id
        from onecode.web.api_handlers import handle_chat_completion

        body = {"messages": [{"role": "user", "content": "修复 src/app.py"}], "metadata": {"run_id": "duplicate", "agent_mode": "classic"}}
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=True), patch(
            "onecode.web.api_handlers.workspace_from_request", return_value=Path(tmp),
        ), patch("onecode.web.api.read_model_config", return_value={}):
            reserve_run_id(Path(tmp), "duplicate")
            with patch("onecode.web.api.shell_read_survey", return_value={"reason": "model_provider_timeout"}):
                payload, code = handle_chat_completion(body)
            self.assertEqual(code, 409)
            self.assertEqual(payload["error"]["type"], "run_id_already_exists")
            self.assertFalse((Path(tmp) / ".onecode" / "runs" / "duplicate").exists())
            with patch(
                "onecode.web.api_handlers.prepare_shell_model_call", return_value={"task": "repair", "extras": {}},
            ), patch("onecode.web.api.run_model_task", side_effect=RunIdConflict()):
                payload, code = handle_chat_completion(body)
            self.assertEqual(code, 409)
            self.assertEqual(payload["error"]["type"], "run_id_already_exists")

    def test_task_provider_timeout_maps_to_gateway_timeout(self):
        from onecode.kernel.model_provider import ModelProviderTimeout
        from onecode.web.api_handlers import handle_chat_completion

        body = {"messages": [{"role": "user", "content": "修复 src/app.py"}], "metadata": {"agent_mode": "classic"}}
        with patch.dict("os.environ", {}, clear=True), patch("onecode.web.api.read_model_config", return_value={}), patch(
            "onecode.web.api_handlers.prepare_shell_model_call", return_value={"task": "repair", "extras": {}},
        ), patch("onecode.web.api.run_model_task", side_effect=ModelProviderTimeout("timeout")):
            payload, code = handle_chat_completion(body)
        self.assertEqual(code, 504)
        self.assertEqual(payload["error"]["type"], "model_provider_timeout")

    def test_chat_completion_defaults_to_terminal_mode_without_classic_rewrite(self):
        from onecode.web.api_handlers import handle_chat_completion

        body = {
            "messages": [{"role": "user", "content": "Fix src/fares.py and run tests"}],
            "metadata": {"rollback_on_failure": True, "max_turns": 12},
        }
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=True), patch(
            "onecode.web.api_handlers.workspace_from_request", return_value=Path(tmp),
        ), patch("onecode.web.api.read_model_config", return_value={}), patch(
            "onecode.web.api_handlers.prepare_shell_model_call",
        ) as classic_prep, patch(
            "onecode.web.api.run_model_task",
            return_value={"status": "completed", "reason": "agent_finished", "agent_mode": "terminal"},
        ) as run_model:
            payload, code = handle_chat_completion(body)
        self.assertEqual(code, 200)
        self.assertEqual(payload["onecode"]["result"]["agent_mode"], "terminal")
        classic_prep.assert_not_called()
        self.assertEqual(run_model.call_args.args[0], "Fix src/fares.py and run tests")
        kwargs = run_model.call_args.kwargs
        self.assertEqual(kwargs["agent_mode"], "terminal")
        self.assertFalse(kwargs["phased"])
        self.assertEqual(kwargs["execution_scope"], "full_terminal")
        self.assertTrue(kwargs["rollback_on_failure"])
        self.assertEqual(kwargs["max_turns"], 12)
        self.assertTrue(kwargs["require_explicit_approval"])

    def test_chat_completion_maps_terminal_provider_error_and_timeout(self):
        from onecode.web.api_handlers import handle_chat_completion

        cases = (
            (
                {"status": "halted", "reason": "provider_error", "detail": "model request timed out"},
                504,
                "model_provider_timeout",
            ),
            (
                {"status": "halted", "reason": "provider_error", "detail": "HTTP 502 bad gateway"},
                502,
                "model_provider_error",
            ),
        )
        for result, expected_code, expected_type in cases:
            with self.subTest(expected_type=expected_type), tempfile.TemporaryDirectory() as tmp, patch.dict(
                "os.environ", {}, clear=True,
            ), patch(
                "onecode.web.api_handlers.workspace_from_request", return_value=Path(tmp),
            ), patch("onecode.web.api.read_model_config", return_value={}), patch(
                "onecode.web.api.run_model_task", return_value=result,
            ):
                payload, code = handle_chat_completion(
                    {
                        "messages": [{"role": "user", "content": "Fix src/fares.py"}],
                        "metadata": {"onecode_mode": "change_task"},
                    }
                )
            self.assertEqual(code, expected_code)
            self.assertEqual(payload["error"]["type"], expected_type)

    def test_chat_completion_rejects_invalid_agent_mode_and_execution_scope(self):
        from onecode.web.api_handlers import handle_chat_completion

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=True), patch(
            "onecode.web.api_handlers.workspace_from_request", return_value=Path(tmp),
        ), patch("onecode.web.api.read_model_config", return_value={}):
            payload, code = handle_chat_completion(
                {"messages": [{"role": "user", "content": "Fix src/a.py"}], "metadata": {"agent_mode": "bogus"}}
            )
            self.assertEqual(code, 400)
            self.assertEqual(payload["error"]["type"], "invalid_agent_mode")
            payload, code = handle_chat_completion(
                {"messages": [{"role": "user", "content": "Fix src/a.py"}], "metadata": {"execution_scope": "root"}}
            )
            self.assertEqual(code, 400)
            self.assertEqual(payload["error"]["type"], "invalid_execution_scope")

    def test_resume_defaults_to_terminal_mode(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=True), patch(
            "onecode.web.api.workspace_from_value", return_value=Path(tmp),
        ), patch("onecode.web.api.read_model_config", return_value={}), patch(
            "onecode.web.api_handlers.prepare_shell_model_call",
        ) as classic_prep, patch(
            "onecode.web.api.run_model_task",
            return_value={"status": "completed", "reason": "agent_finished", "agent_mode": "terminal"},
        ) as run_model:
            _, code = handle_onecode_run_resume("run-1", {"workspace": tmp, "execution_scope": "read_only"})
        self.assertEqual(code, 200)
        classic_prep.assert_not_called()
        self.assertEqual(run_model.call_args.kwargs["agent_mode"], "terminal")
        self.assertEqual(run_model.call_args.kwargs["execution_scope"], "read_only")
        self.assertTrue(run_model.call_args.kwargs["sandbox_config"].workspace_read_only)
        self.assertTrue(run_model.call_args.kwargs["require_explicit_approval"])

    def test_stream_timeout_raised_by_task_after_first_turn(self):
        from onecode.web.api_handlers import stream_chat_completion

        def fail_after_turn(task, *, on_turn, **kwargs):
            on_turn({"turn_index": 1, "action": {"action_type": "read_file"}})
            raise TimeoutError("timeout")

        body = {"messages": [{"role": "user", "content": "修复 src/app.py"}], "metadata": {"agent_mode": "classic"}}
        chunks = []
        with patch.dict("os.environ", {}, clear=True), patch("onecode.web.api.read_model_config", return_value={}), patch(
            "onecode.web.api_handlers.prepare_shell_model_call", return_value={"task": "repair", "extras": {}},
        ), patch("onecode.web.api.run_model_task", side_effect=fail_after_turn):
            payload, code = stream_chat_completion(body, chunks.append)
        self.assertEqual(code, 504)
        self.assertEqual(payload["error"]["type"], "model_provider_timeout")
        self.assertEqual(len(chunks), 3)
        self.assertTrue(chunks[0].startswith(b"data: "))
        self.assertNotIn(b"event: ", chunks[0])
        self.assertTrue(chunks[1].startswith(b"data: "))
        self.assertNotIn(b"event: ", chunks[1])
        self.assertIn(b'"error"', chunks[1])
        self.assertIn(b'"status": 504', chunks[1])
        self.assertEqual(chunks[-1], b"data: [DONE]\n\n")

    def test_chat_timeout_before_streaming_returns_structured_error(self):
        from onecode.web.api_handlers import handle_chat_completion, stream_chat_completion

        body = {"messages": [{"role": "user", "content": "Hello"}], "metadata": {"onecode_mode": "chat"}}
        chunks = []
        with patch.dict("os.environ", {"ONECODE_MODEL_TIMEOUT_SECONDS": "13"}, clear=True), patch(
            "onecode.web.api.read_model_config", return_value={},
        ), patch("onecode.web.api.direct_chat_completion", side_effect=TimeoutError("timeout")) as chat:
            for streaming in (False, True):
                with self.subTest(streaming=streaming):
                    payload, code = stream_chat_completion(body, chunks.append) if streaming else handle_chat_completion(body)
                    self.assertEqual(code, 504)
                    self.assertEqual(payload["error"]["type"], "model_provider_timeout")
                    self.assertEqual(chat.call_args.kwargs["timeout_seconds"], 13)
                    self.assertEqual(chunks, [])

    def test_stream_emits_a_single_terminal_error_after_tool_event(self):
        from onecode.web.api_handlers import stream_chat_completion

        def fail_after_turn(body, on_turn):
            on_turn({"turn_index": 1, "action": {"action_type": "read_file"}})
            return {"error": {"type": "model_provider_timeout", "message": "offline timeout"}}, 504

        chunks = []
        with patch("onecode.web.api_handlers.handle_chat_completion", side_effect=fail_after_turn):
            payload, code = stream_chat_completion({}, chunks.append)
        self.assertEqual(code, 504)
        self.assertEqual(payload["error"]["type"], "model_provider_timeout")
        self.assertEqual(len(chunks), 3)
        self.assertTrue(chunks[0].startswith(b"data: "))
        self.assertNotIn(b"event: ", chunks[0])
        self.assertIn(b'"terminal_step"', chunks[0])
        self.assertIn(b"Turn 1: read_file", chunks[0])
        self.assertTrue(chunks[1].startswith(b"data: "))
        self.assertNotIn(b"event: ", chunks[1])
        self.assertIn(b'"error"', chunks[1])
        self.assertIn(b'"status": 504', chunks[1])
        self.assertIn(b"offline timeout", chunks[1])
        self.assertEqual(chunks[-1], b"data: [DONE]\n\n")

    def test_approval_mode_resolution_and_rollback_env_defaults(self):
        from onecode.web.api_handlers import handle_chat_completion

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {
                "ONECODE_APPROVAL_MODE": "scoped_auto",
                "ONECODE_EXECUTION_SCOPE": "patch_guarded",
                "ONECODE_ROLLBACK_ON_FAILURE": "1",
            },
            clear=True,
        ), patch(
            "onecode.web.api_handlers.workspace_from_request", return_value=Path(tmp),
        ), patch("onecode.web.api.read_model_config", return_value={}), patch(
            "onecode.web.api.run_model_task",
            return_value={"status": "completed", "reason": "agent_finished", "agent_mode": "terminal"},
        ) as run_model:
            _, code = handle_chat_completion(
                {"messages": [{"role": "user", "content": "修改 src/app.py"}]}
            )
            self.assertEqual(code, 200)
            self.assertEqual(run_model.call_args.kwargs["approval_mode"], "scoped_auto")
            self.assertEqual(run_model.call_args.kwargs["execution_scope"], "patch_guarded")
            self.assertTrue(run_model.call_args.kwargs["rollback_on_failure"])

            _, code = handle_chat_completion(
                {
                    "messages": [{"role": "user", "content": "修改 src/app.py"}],
                    "metadata": {"approval_mode": "strict", "rollback_on_failure": False},
                }
            )
            self.assertEqual(code, 200)
            self.assertEqual(run_model.call_args.kwargs["approval_mode"], "strict")
            self.assertFalse(run_model.call_args.kwargs["rollback_on_failure"])

            payload, code = handle_chat_completion(
                {
                    "messages": [{"role": "user", "content": "修改 src/app.py"}],
                    "metadata": {"approval_mode": "yolo"},
                }
            )
            self.assertEqual(code, 400)
            self.assertEqual(payload["error"]["type"], "invalid_approval_mode")

    def test_read_task_forces_read_only_execution_scope(self):
        from onecode.web.api_handlers import handle_chat_completion

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"ONECODE_EXECUTION_SCOPE": "patch_guarded", "ONECODE_APPROVAL_MODE": "scoped_auto"},
            clear=True,
        ), patch(
            "onecode.web.api_handlers.workspace_from_request", return_value=Path(tmp),
        ), patch("onecode.web.api.read_model_config", return_value={}), patch(
            "onecode.web.api.run_model_task",
            return_value={"status": "completed", "reason": "agent_finished", "agent_mode": "terminal"},
        ) as run_model:
            _, code = handle_chat_completion(
                {"messages": [{"role": "user", "content": "检查 src/app.py 的结构"}]}
            )
        self.assertEqual(code, 200)
        self.assertEqual(run_model.call_args.kwargs["execution_scope"], "read_only")
        self.assertTrue(run_model.call_args.kwargs["sandbox_config"].workspace_read_only)

    def test_title_generation_request_routes_to_direct_chat(self):
        from onecode.web.api_handlers import handle_chat_completion

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ", {}, clear=True,
        ), patch(
            "onecode.web.api_handlers.workspace_from_request", return_value=Path(tmp),
        ), patch("onecode.web.api.read_model_config", return_value={}), patch(
            "onecode.web.api.direct_chat_completion", return_value="Fix App Bug",
        ) as direct_chat, patch("onecode.web.api.run_model_task") as run_model:
            payload, code = handle_chat_completion(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Provide a concise, 5-word-or-less title for the conversation: 修复 src/app.py 里的 Bug",
                        }
                    ]
                }
            )
        self.assertEqual(code, 200)
        self.assertEqual(payload["onecode"]["mode"], "chat")
        self.assertEqual(payload["choices"][0]["message"]["content"], "Fix App Bug")
        direct_chat.assert_called_once()
        run_model.assert_not_called()

    def test_multiturn_conversation_context_injected_only_when_prior_turns_exist(self):
        from onecode.web.api_handlers import handle_chat_completion

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ", {}, clear=True,
        ), patch(
            "onecode.web.api_handlers.workspace_from_request", return_value=Path(tmp),
        ), patch("onecode.web.api.read_model_config", return_value={}), patch(
            "onecode.web.api.run_model_task",
            return_value={"status": "completed", "reason": "agent_finished", "agent_mode": "terminal"},
        ) as run_model:
            handle_chat_completion(
                {"messages": [{"role": "user", "content": "修改 src/app.py"}]}
            )
            self.assertEqual(run_model.call_args.args[0], "修改 src/app.py")

            handle_chat_completion(
                {
                    "messages": [
                        {"role": "user", "content": "We want parse_int to return 0 on empty input."},
                        {"role": "assistant", "content": "Got it, I can update src/app.py accordingly."},
                        {"role": "user", "content": "修改 src/app.py 按上面方案实现"},
                    ]
                }
            )
            prompt = run_model.call_args.args[0]
            self.assertIn("Conversation context", prompt)
            self.assertIn("parse_int to return 0", prompt)
            self.assertIn("Got it, I can update src/app.py", prompt)
            self.assertIn("Current request:\n修改 src/app.py 按上面方案实现", prompt)

    def test_read_only_chat_slash_commands_work_offline_without_leaking_keys(self):
        from onecode.web.api_handlers import handle_chat_completion

        secret_key = "sk-slash-secret-do-not-leak"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"ONECODE_WORKSPACE_ROOT": tmp, "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp, "OPENAI_API_KEY": secret_key},
            clear=True,
        ), patch(
            "onecode.web.api.project_status_payload",
            return_value={
                "workspace": tmp,
                "git": {"present": True},
                "verifier_policy": {"present": False},
                "effective_model_config": {"provider": "chat", "model": "m", "configured": True},
                "latest_run": {"run_id": "r1", "status": "completed", "delivery_status": "deliverable", "reason": None},
            },
        ), patch(
            "onecode.web.api.list_runs",
            return_value={"runs": [{"run_id": "r1", "status": "completed", "delivery_status": "deliverable"}]},
        ), patch(
            "onecode.web.api.inspect_run",
            return_value=(0, {"run_id": "r1", "status": "completed", "delivery_status": "deliverable", "reason": None}),
        ), patch(
            "onecode.web.api_handlers.handle_onecode_doctor",
            return_value=(
                {
                    "status": "ok",
                    "checks": [
                        {"name": "deployment_boundary", "passed": True, "detail": {"production_ready": False, "docker_ready": False, "command_sandbox": "auto"}},
                    ],
                },
                200,
            ),
        ), patch("onecode.web.api.direct_chat_completion") as direct_chat, patch(
            "onecode.web.api.run_model_task"
        ) as run_model:
            for cmd, expected in (
                ("/help", "/status"),
                ("/status", "r1"),
                ("/runs", "deliverable"),
                ("/inspect r1", "运行详情"),
                ("/doctor", "deployment_boundary"),
            ):
                with self.subTest(cmd=cmd):
                    payload, code = handle_chat_completion({"messages": [{"role": "user", "content": cmd}]})
                    self.assertEqual(code, 200)
                    self.assertEqual(payload["onecode"]["mode"], "command")
                    text = payload["choices"][0]["message"]["content"]
                    self.assertIn(expected, text)
                    self.assertNotIn(secret_key, text)
            direct_chat.assert_not_called()
            run_model.assert_not_called()

    def test_format_run_result_renders_rich_terminal_summary_and_strict_hint(self):
        from onecode.web.api_handlers import format_run_result

        rendered = format_run_result(
            {
                "run_id": "term-1",
                "agent_mode": "terminal",
                "status": "halted",
                "delivery_status": "blocked",
                "reason": "verifier_failed",
                "detail": "unit test failed",
                "turns_completed": 4,
                "blocked_approvals_count": 1,
                "modified_files": ["src/app.py"],
                "verifier_results": [{"id": "python-unittest", "status": "failed", "stderr_tail": "AssertionError: 1 != 2"}],
                "rollback": {"rolled_back": True, "restored_files": ["src/app.py"], "removed_files": []},
                "wal_path": "/tmp/global-ledger.jsonl",
            },
            "model",
        )
        self.assertIn("verifier_failed", rendered)
        self.assertIn("交付: blocked", rendered)
        self.assertIn("src/app.py", rendered)
        self.assertIn("AssertionError: 1 != 2", rendered)
        self.assertIn("rolled_back=True", rendered)
        self.assertIn("ONECODE_APPROVAL_MODE=scoped_auto", rendered)
        self.assertIn("Evidence WAL:", rendered)

        strict_text = format_run_result(
            {"status": "halted", "reason": "approval_required", "agent_mode": "terminal"},
            "approval_required",
        )
        self.assertNotIn("`None`", strict_text)
        self.assertIn("strict", strict_text)
        self.assertIn("scoped_auto", strict_text)

    def test_plan_approval_uses_configured_http_timeout_for_execution_and_repair(self):
        from onecode.kernel.approval_plans import persist_approval_plan
        from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset
        from onecode.kernel.verifier import VerifierResult

        for env, expected_timeout in (
            ({"ONECODE_MODEL_TIMEOUT_SECONDS": "13"}, 13.0),
            ({}, 60.0),
        ):
            with self.subTest(phase="execute", env=env), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                home = workspace / ".onecode-home"
                with patch.dict(
                    "os.environ",
                    {
                        "ONECODE_HOME": str(home),
                        "ONECODE_WORKSPACE_ROOT": tmp,
                        "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp,
                        **env,
                    },
                    clear=True,
                ), patch(
                    "onecode.web.api.execute_model_plan",
                    return_value={"status": "completed", "assets": []},
                ) as execute_plan:
                    stored = persist_approval_plan(
                        workspace,
                        ModelPlan(task="write", assets=[ModelPlanAsset(path="src/app.py", content="VALUE = 1\n")]),
                        model_metadata={"model": "m"},
                    )
                    payload, status = handle_onecode_plan_approval(
                        stored.plan_id,
                        {"workspace": tmp, "approved": True},
                    )
                self.assertEqual(status, 200)
                self.assertEqual(payload["status"], "completed")
                self.assertEqual(execute_plan.call_args.kwargs["http_timeout_seconds"], expected_timeout)

        failed = VerifierResult(
            id="python-unittest",
            status="failed",
            reason="verifier_failed",
            failure_kind="command_failed",
            exit_code=1,
            duration_ms=1,
            stdout_tail="",
            stderr_tail="AssertionError",
            stdout_sha256="0" * 64,
            stderr_sha256="0" * 64,
            cwd=".",
            command=["python3", "-m", "unittest"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            home = workspace / ".onecode-home"
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_app.py").write_text("import unittest\n", encoding="utf-8")
            with patch.dict(
                "os.environ",
                {
                    "ONECODE_HOME": str(home),
                    "ONECODE_WORKSPACE_ROOT": tmp,
                    "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp,
                    "ONECODE_MODEL_TIMEOUT_SECONDS": "13",
                },
                clear=True,
            ), patch(
                "onecode.kernel.verifier.run_verifier",
                return_value=failed,
            ), patch(
                "onecode.web.api.run_model_task",
                return_value={"status": "halted", "reason": "approval_required"},
            ) as run_model:
                stored = persist_approval_plan(
                    workspace,
                    ModelPlan(task="fix src/app.py", assets=[ModelPlanAsset(path="src/app.py", content="VALUE = 1\n")]),
                    model_metadata={"model": "m"},
                )
                payload, status = handle_onecode_plan_approval(
                    stored.plan_id,
                    {"workspace": tmp, "approved": True},
                )
            self.assertEqual(status, 200)
            self.assertEqual(payload["reason"], "approval_required")
            self.assertEqual(run_model.call_args.kwargs["http_timeout_seconds"], 13.0)

    def test_plan_approval_invalid_timeout_returns_503_without_claiming_plan_and_allows_rejection(self):
        from onecode.kernel.approval_plans import persist_approval_plan
        from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            home = workspace / ".onecode-home"
            base_env = {
                "ONECODE_HOME": str(home),
                "ONECODE_WORKSPACE_ROOT": tmp,
                "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp,
            }
            with patch.dict("os.environ", base_env, clear=True):
                stored = persist_approval_plan(
                    workspace,
                    ModelPlan(task="write", assets=[ModelPlanAsset(path="src/app.py", content="VALUE = 1\n")]),
                    model_metadata={"model": "m"},
                )
            executing_dir = workspace / ".onecode" / "executing-plans"
            for bad_timeout in ("0", "601", "abc"):
                with self.subTest(bad_timeout=bad_timeout), patch.dict(
                    "os.environ",
                    {**base_env, "ONECODE_MODEL_TIMEOUT_SECONDS": bad_timeout},
                    clear=True,
                ):
                    payload, status = handle_onecode_plan_approval(
                        stored.plan_id,
                        {"workspace": tmp, "approved": True},
                    )
                self.assertEqual(status, 503)
                self.assertEqual(payload["error"]["type"], "invalid_model_timeout")
                self.assertTrue(stored.path.exists())
                self.assertFalse(executing_dir.exists() and any(executing_dir.iterdir()))

            with patch.dict(
                "os.environ",
                {**base_env, "ONECODE_MODEL_TIMEOUT_SECONDS": "0"},
                clear=True,
            ):
                payload, status = handle_onecode_plan_approval(
                    stored.plan_id,
                    {"workspace": tmp, "approved": False},
                )
            self.assertEqual(status, 200)
            self.assertEqual(payload["status"], "cancelled")
            self.assertEqual(payload["reason"], "approval_rejected")

    @patch('onecode.web.api.workspace_from_value')
    def test_handle_project_status_error(self, mock_wf):
        mock_wf.side_effect = ValueError("bad")
        res, code = handle_onecode_project_status({})
        self.assertEqual(code, 400)
        self.assertEqual(res["error"]["message"], "bad")

    @patch('onecode.web.api.workspace_from_value')
    @patch('onecode.web.api.project_status_payload')
    @patch('subprocess.run')
    def test_handle_project_init(self, mock_run, mock_payload, mock_wf):
        mock_wf.return_value = Path("/tmp/mock")
        mock_payload.return_value = {"ok": True}
        res, code = handle_onecode_project_init({"git": True, "verifierPolicy": True})
        self.assertEqual(code, 200)

    @patch('onecode.web.api.workspace_from_value')
    def test_handle_runs_list_error(self, mock_wf):
        mock_wf.side_effect = ValueError("bad")
        res, code = handle_onecode_runs_list({})
        self.assertEqual(code, 400)

    @patch('onecode.web.api.workspace_from_value')
    @patch('onecode.web.api.list_runs')
    @patch('onecode.web.api.attach_shell_projection_to_runs_payload')
    def test_handle_runs_list_success(self, mock_attach, mock_list, mock_wf):
        mock_wf.return_value = Path("/tmp/mock")
        mock_list.return_value = {"runs": [{"id": 1}, {"id": 2}]}
        mock_attach.return_value = {"runs": [{"id": 2}]}
        res, code = handle_onecode_runs_list({"limit": 1})
        self.assertEqual(code, 200)

    @patch('onecode.web.api.workspace_from_value')
    def test_handle_metrics_error(self, mock_wf):
        mock_wf.side_effect = ValueError("bad")
        res, code = handle_onecode_metrics({})
        self.assertEqual(code, 400)

    @patch('onecode.web.api.workspace_from_value')
    @patch('onecode.web.api.global_wal_metrics_summary')
    def test_handle_metrics_success(self, mock_wal, mock_wf):
        mock_wf.return_value = Path("/tmp/mock")
        mock_wal.return_value = {"data": 1}
        res, code = handle_onecode_metrics({"window_seconds": 3600})
        self.assertEqual(code, 200)

    @patch('onecode.web.api.validate_run_id')
    def test_handle_run_inspect_error(self, mock_val):
        mock_val.side_effect = ValueError("bad run id")
        res, code = handle_onecode_run_inspect("123", {})
        self.assertEqual(code, 400)

    @patch('onecode.web.api.validate_run_id')
    @patch('onecode.web.api.workspace_from_value')
    @patch('onecode.web.api.inspect_run')
    @patch('onecode.web.api.attach_shell_projection')
    def test_handle_run_inspect_success(self, mock_attach, mock_inspect, mock_wf, mock_val):
        mock_val.return_value = "123"
        mock_wf.return_value = Path("/tmp")
        mock_inspect.return_value = (0, {"run": 1})
        mock_attach.return_value = {"run": 1, "attached": True}
        res, code = handle_onecode_run_inspect("123", {})
        self.assertEqual(code, 200)

    @patch('onecode.web.api.validate_run_id')
    def test_handle_run_resume_error(self, mock_val):
        mock_val.side_effect = ValueError("bad")
        res, code = handle_onecode_run_resume("123", {})
        self.assertEqual(code, 400)

    @patch('onecode.web.api.workspace_from_value')
    def test_handle_plan_approval_error(self, mock_wf):
        res, code = handle_onecode_plan_approval("abc", {"approved": "not_bool"})
        self.assertEqual(code, 400)

    @patch('onecode.web.api.verifier_policy_presets_summary')
    def test_verifier_presets(self, mock_pre):
        mock_pre.return_value = {"presets": []}
        res, code = handle_onecode_verifier_presets()
        self.assertEqual(code, 200)

    @patch('onecode.web.api.workspace_from_value')
    def test_handle_verifier_policy_get_error(self, mock_wf):
        mock_wf.side_effect = ValueError("bad")
        res, code = handle_onecode_verifier_policy_get({})
        self.assertEqual(code, 400)

    @patch('onecode.web.api.workspace_from_value')
    def test_handle_verifier_policy_write_error(self, mock_wf):
        mock_wf.side_effect = ValueError("bad")
        res, code = handle_onecode_verifier_policy_write({})
        self.assertEqual(code, 400)

    @patch('onecode.web.api.read_model_config')
    def test_model_config_get(self, mock_read):
        mock_read.return_value = {"config": 1}
        res, code = handle_onecode_model_config_get()
        self.assertEqual(code, 200)

    @patch('onecode.web.api.write_model_config')
    def test_model_config_write(self, mock_write):
        mock_write.return_value = {"config": 2}
        res, code = handle_onecode_model_config_write({})
        self.assertEqual(code, 200)

    def test_models_discover_error(self):
        res, code = handle_onecode_models_discover({})
        self.assertEqual(code, 400)

    def test_gateway_adjudicate_error(self):
        res, code = handle_onecode_gateway_adjudicate({})
        self.assertEqual(code, 503)

    @patch('onecode.web.api.run_doctor')
    def test_doctor(self, mock_doctor):
        mock_doctor.return_value = {"ok": True}
        res, code = handle_onecode_doctor()
        self.assertEqual(code, 200)

    @patch('onecode.web.api.audit_self')
    def test_audit_self(self, mock_audit):
        mock_audit.return_value = {"audit": True}
        res, code = handle_onecode_audit_self()
        self.assertEqual(code, 200)

    @patch('onecode.web.api.validate_run_id')
    @patch('onecode.web.api.workspace_from_value')
    @patch('onecode.web.api.inspect_run')
    @patch('onecode.web.api.attach_shell_projection')
    def test_run_evidence_wal_only(self, mock_attach, mock_inspect, mock_wf, mock_val):
        mock_val.return_value = "123"
        mock_wf.return_value = Path("/tmp")
        mock_inspect.return_value = (0, {"run": 1})
        mock_attach.return_value = {"evidence_mode": "wal", "wal_path": "/wal"}
        res, code = handle_onecode_run_evidence("123", {})
        self.assertEqual(code, 200)
        self.assertEqual(res["ledger_error"], "wal_only")

    @patch('onecode.web.api.validate_run_id')
    @patch('onecode.web.api.workspace_from_value')
    @patch('onecode.web.api.inspect_run')
    @patch('onecode.web.api.attach_shell_projection')
    @patch('onecode.web.api.PathGuard.resolve_contained')
    @patch('onecode.web.api.read_json_document')
    def test_run_evidence_success(self, mock_read, mock_guard, mock_attach, mock_inspect, mock_wf, mock_val):
        mock_val.return_value = "123"
        mock_wf.return_value = Path("/tmp")
        mock_inspect.return_value = (0, {"run": 1})
        mock_attach.return_value = {"ledger_path": "l", "manifest_path": "m"}
        mock_guard.return_value = Path("/tmp/mock")
        mock_read.side_effect = [
            ({"l": 1}, None),
            ({"checkpoints": [{"path": "c"}]}, None),
            ({"c": 1}, None)
        ]
        res, code = handle_onecode_run_evidence("123", {})
        self.assertEqual(code, 200)
        self.assertEqual(res["ledger"], {"l": 1})


    def test_read_json_document(self):
        # mock missing
        val, err = read_json_document(Path("/does_not_exist"))
        self.assertEqual(err, "missing_file")

        # mock invalid
        with patch.object(Path, 'read_text', return_value="not json"):
            val, err = read_json_document(Path("/mock"))
            self.assertEqual(err, "invalid_json")

        # mock not dict
        with patch.object(Path, 'read_text', return_value="[]"):
            val, err = read_json_document(Path("/mock"))
            self.assertEqual(err, "not_object")

    @patch('os.environ.get')
    def test_model_timeout_seconds(self, mock_get):
        mock_get.return_value = "abc"
        with self.assertRaises(ValueError):
            model_timeout_seconds_from_env()

    def test_parse_limit(self):
        self.assertEqual(parse_limit(False), 20)
        self.assertEqual(parse_limit("abc"), 20)
        self.assertEqual(parse_limit(150), 100)

    def test_parse_window(self):
        self.assertEqual(parse_window_seconds(False), 60)
        self.assertEqual(parse_window_seconds("abc"), 60)

    @patch('onecode.web.api.run_task')
    def test_run_light_task(self, mock_run):
        mock_run.return_value = {"res": 1}
        res = run_light_task("task", workspace=Path("/tmp"))
        self.assertEqual(res, {"res": 1})

    @patch("onecode.kernel.http_safety.urllib.request.OpenerDirector.open")
    @patch('onecode.web.api.api_key_from_env')
    @patch('onecode.web.api.build_provider_config')
    def test_direct_chat_completion(self, mock_build, mock_key, mock_url):
        mock_config = MagicMock()
        mock_config.model = "m"
        mock_config.endpoint = "http://e"
        mock_build.return_value = mock_config
        mock_key.return_value = "key"

        mock_response = MagicMock()
        mock_response.read.return_value = b'{"choices": [{"message": {"content": "hello"}}]}'
        mock_url.return_value.__enter__.return_value = mock_response

        res = direct_chat_completion([{"role": "user", "content": "hi"}], model="m", provider_kind="pk", endpoint="http://e")
        self.assertEqual(res, "hello")

    @patch("onecode.kernel.http_safety.urllib.request.OpenerDirector.open")
    @patch('onecode.web.api.api_key_from_env')
    @patch('onecode.web.api.build_provider_config')
    def test_direct_chat_completion_timeout(self, mock_build, mock_key, mock_url):
        mock_config = MagicMock()
        mock_config.model = "m"
        mock_config.endpoint = "http://e"
        mock_build.return_value = mock_config
        mock_key.return_value = "key"
        
        mock_url.side_effect = TimeoutError("timeout")
        with self.assertRaises(TimeoutError):
            direct_chat_completion([{"role": "user", "content": "hi"}], model="m", provider_kind="pk", endpoint="http://e")

    @patch.dict("os.environ", {"ONECODE_EXTENDED_TELEMETRY": "0"})
    def test_terminal_chunk_projects_neutral_and_legacy_turns(self):
        from onecode.web.api_handlers import tool_turn_chunk

        common = {
            "turn": 3,
            "action": {"action_type": "read_file", "path": "test.py"},
            "observation": {"status": "ok"},
            "discrete_status_code": 17,
        }
        for fields in (
            {"event_schema_version": 2, "outcome_status_code": 63},
            {"state_code": 63, "outcome_state_code": 63, "spatial_vector": {"coords": []}},
        ):
            with self.subTest(fields=fields):
                chunk = tool_turn_chunk({**common, **fields})
                self.assertNotIn("\u5366\u8c61", chunk["choices"][0]["delta"]["content"])
                self.assertEqual(chunk["onecode"], {
                    **common, "event": "terminal_step", "event_schema_version": 2,
                    "status": "ok", "reason": None, "outcome_status_code": 63,
                })

    @patch.dict("os.environ", {"ONECODE_EXTENDED_TELEMETRY": "1"})
    def test_tool_turn_chunk_with_spatial_vector(self):
        from onecode.web.api_handlers import tool_turn_chunk, _sse_bytes
        turn = {
            "turn": 3,
            "action": {"action_type": "command", "command": ["pytest"]},
            "observation": {"status": "ok", "exit_code": 0},
            "state_code": 63,
            "spatial_vector": {
                "coords": [1.0, 1.0, 1.0, 1.0, 1.0, 1.0],
                "task_energy": 0.0,
                "angular_momentum_15d": [0.0] * 15,
                "project_3d": [0.5, 0.5, 0.5],
            },
        }
        chunk = tool_turn_chunk(turn)
        self.assertIn("onecode", chunk)
        self.assertEqual(chunk["onecode"]["turn"], 3)
        self.assertNotIn("spatial_vector", chunk["onecode"])

        raw_bytes = _sse_bytes(chunk, event="terminal_step")
        decoded = raw_bytes.decode("utf-8")
        self.assertTrue(decoded.startswith("event: terminal_step\ndata: "))
        self.assertNotIn('"spatial_vector"', decoded)

    def test_slash_status_uses_api_key_configured_field(self):
        from onecode.web.api_handlers import _format_slash_status

        with tempfile.TemporaryDirectory() as tmp, patch(
            "onecode.web.api.project_status_payload",
            return_value={
                "workspace": tmp,
                "git": {"present": True},
                "verifier_policy": {"present": False},
                "effective_model_config": {
                    "provider": "openai-compatible",
                    "model": "demo-model",
                    "api_key_configured": True,
                },
                "latest_run": None,
            },
        ):
            rendered = _format_slash_status(Path(tmp))
        self.assertIn("configured=`True`", rendered)
        self.assertNotIn("configured=`None`", rendered)

    def test_provider_error_surfaces_top_level_detail_redacted(self):
        from onecode.web.api_handlers import handle_chat_completion

        fake_secret = "sk" + "-" + "1234567890abcdef"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {
                "ONECODE_HOME": str(Path(tmp) / ".home"),
                "ONECODE_WORKSPACE_ROOT": tmp,
                "ONECODE_ALLOWED_WORKSPACE_ROOTS": tmp,
                "ONECODE_AGENT_MODE": "terminal",
            },
            clear=True,
        ), patch(
            "onecode.web.api.run_model_task",
            return_value={
                "status": "halted",
                "reason": "provider_error",
                "detail": f"HTTP 401 with api_key={fake_secret}",
            },
        ):
            payload, code = handle_chat_completion(
                {
                    "messages": [{"role": "user", "content": "fix src/a.py"}],
                    "metadata": {"onecode_mode": "change_task"},
                }
            )
        self.assertEqual(code, 502)
        self.assertIn("HTTP 401", payload["error"]["message"])
        self.assertNotIn(fake_secret, payload["error"]["message"])
        self.assertIn("[REDACTED]", payload["error"]["message"])

    def test_model_loop_respects_explicit_read_only_over_env_scope(self):
        from onecode.kernel.model_loop import run_model_task

        class _NoopProvider:
            pass

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"ONECODE_AGENT_MODE": "terminal", "ONECODE_EXECUTION_SCOPE": "patch_guarded"},
            clear=False,
        ), patch(
            "onecode.kernel.model_loop._run_terminal_model_task",
            return_value={"status": "completed", "reason": "agent_finished"},
        ) as run_terminal:
            run_model_task(
                "explain src/calc.py",
                workspace=Path(tmp),
                provider=_NoopProvider(),
                agent_mode="phased_terminal",
                execution_scope="read_only",
            )
        ctx = run_terminal.call_args.args[0]
        self.assertEqual(ctx.execution_scope, "read_only")
        self.assertTrue(ctx.phased)

if __name__ == '__main__':
    unittest.main()

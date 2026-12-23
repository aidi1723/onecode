import json
import os
import sys
import tempfile
import unittest


from pathlib import Path
from unittest.mock import patch

from onecode.cli import main
from onecode.kernel.execution_engine import execute_plan
from tests.state_policy_adapter import StatePolicy
from onecode.kernel.execution_tools import default_tool_registry
from onecode.kernel.run_inspection import apply_verifier_evidence, inspect_run
from onecode.kernel.model_loop import run_model_task as _run_model_task
from onecode.kernel.model_loop import execution_plan_from_model_plan
from onecode.kernel.model_provider import (
    DEFAULT_DOMESTIC_PROVIDER_CONFIGS,
    MissingModelApiKey,
    ModelExecutionStep,
    ModelPlan,
    ModelPlanAsset,
    ModelPlanPatch,
    ModelProviderTimeout,
    ModelToolCall,
    OpenAIChatCompletionsProvider,
    OpenAIResponsesProvider,
    parse_response_plan,
    validate_model_plan,
    api_key_from_env,
    build_provider_config,
    normalize_chat_endpoint,
)
from onecode.kernel.verifier import VerifierSpec, run_verifier
from onecode.kernel.safe_agent_router import SafeAgentRoute
from tests.sandbox_test_harness import install_sandbox_docker_stub



def run_model_task_wrapper(*args, **kwargs):
    return _run_model_task(*args, **kwargs)

class FakeModelProvider:
    def __init__(self, plan: ModelPlan) -> None:
        self.plan = plan
        self.calls: list[dict] = []

    def create_plan(self, task: str, *, model: str, http_timeout_seconds: float) -> ModelPlan:
        self.calls.append(
            {
                "task": task,
                "model": model,
                "http_timeout_seconds": http_timeout_seconds,
            }
        )
        return self.plan


class SequenceModelProvider:
    def __init__(self, plans: list[ModelPlan]) -> None:
        self.plans = list(plans)
        self.calls: list[dict] = []

    def create_plan(self, task: str, *, model: str, http_timeout_seconds: float) -> ModelPlan:
        self.calls.append(
            {
                "task": task,
                "model": model,
                "http_timeout_seconds": http_timeout_seconds,
            }
        )
        return self.plans.pop(0)


class ContextCapturingProvider:
    def __init__(self, plan: ModelPlan) -> None:
        self.plan = plan
        self.planning_context = None

    def create_plan(self, task: str, *, model: str, http_timeout_seconds: float, planning_context: dict) -> ModelPlan:
        self.planning_context = planning_context
        return self.plan


class TimeoutProvider:
    def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
        raise ModelProviderTimeout("model request timed out")


class InvalidPlanProvider:
    def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
        raise ValueError("model response was not valid JSON")


class TruncatedPlanProvider:
    def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
        raise ValueError("model response was truncated")


class NarrowThenWriteProvider:
    def __init__(self) -> None:
        self.tasks: list[str] = []

    def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
        from onecode.kernel.model_provider import validate_model_plan

        self.tasks.append(task)
        if len(self.tasks) == 1:
            raise ValueError("model response was truncated")
        return validate_model_plan(
            {"task": "write one file", "assets": [{"path": "src/one.py", "content": "VALUE = 1\n"}]}
        )


class EmptyAssetProvider:
    def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
        from onecode.kernel.model_provider import validate_model_plan

        return validate_model_plan({"task": task, "assets": [{"path": "src/book.py", "content": ""}]})


class SequenceThenTimeoutProvider:
    def __init__(self, first_plan):
        self.first_plan = first_plan
        self.call_count = 0

    def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
        self.call_count += 1
        if self.call_count == 1:
            return self.first_plan
        raise ModelProviderTimeout("model request timed out")


class ModelLoopTests(unittest.TestCase):
    def setUp(self):
        super().setUp()
        install_sandbox_docker_stub(self)
        self._temp_home = tempfile.TemporaryDirectory()
        self._home_patch = patch.dict("os.environ", {"ONECODE_HOME": self._temp_home.name})
        self._home_patch.start()
        self.addCleanup(self._home_patch.stop)
        self.addCleanup(self._temp_home.cleanup)

    def test_model_timeout_writes_failed_terminal_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_model_task_wrapper(
                "check project",
                workspace=Path(tmp),
                run_id="model-timeout",
                api_key="key",
                model="m",
                provider=TimeoutProvider(),
                task_mode="read_task",
                safe_agent_route=SafeAgentRoute(
                    "no_match", "no_matching_scenario", schema_version=2
                ),
            )

            events = [
                json.loads(line)
                for line in Path(result["trace_path"]).read_text().splitlines()
            ]
            model_events = [
                event["event_type"]
                for event in events
                if event["span_id"] == "model-call"
            ]

            self.assertEqual(
                (result["status"], result["reason"]),
                ("halted", "model_provider_timeout"),
            )
            self.assertEqual(model_events, ["model_call_started", "model_call_failed"])
            self.assertTrue(Path(result["ledger_path"]).is_file())
            self.assertTrue(Path(result["manifest_path"]).is_file())
            self.assertNotIn(
                "key", Path(result["ledger_path"]).read_text(encoding="utf-8")
            )

    def test_invalid_model_plan_writes_failed_terminal_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_model_task_wrapper(
                "check project",
                workspace=Path(tmp),
                run_id="invalid-model-plan",
                api_key="key",
                model="m",
                provider=InvalidPlanProvider(),
            )
            events = [
                json.loads(line)
                for line in Path(result["trace_path"]).read_text().splitlines()
            ]
            terminal = [
                event
                for event in events
                if event["span_id"] == "model-call"
                and event["event_type"]
                in {"model_call_completed", "model_call_failed"}
            ]

            self.assertEqual(result["reason"], "invalid_model_plan")
            self.assertEqual(result["payload"]["detail"], "model response was not valid JSON")
            self.assertEqual(
                StatePolicy.classify_outcome("halted", "invalid_model_plan"),
                StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P000),
            )
            self.assertEqual(
                [event["event_type"] for event in terminal], ["model_call_failed"]
            )
            self.assertTrue(Path(result["ledger_path"]).is_file())
            self.assertTrue(Path(result["manifest_path"]).is_file())

    def test_empty_asset_content_halts_as_invalid_model_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_model_task_wrapper(
                "write the bookstore",
                workspace=Path(tmp),
                run_id="empty-asset",
                api_key="key",
                model="m",
                provider=EmptyAssetProvider(),
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "invalid_model_plan")
            self.assertIn("content must be a non-empty string", result["payload"]["detail"])
            self.assertFalse((Path(tmp) / "src" / "book.py").exists())

    def test_truncated_model_plan_is_resource_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_model_task_wrapper(
                "write a large module",
                workspace=Path(tmp),
                run_id="truncated-plan",
                api_key="key",
                model="m",
                provider=TruncatedPlanProvider(),
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "resource_budget_exceeded")
            self.assertEqual(
                StatePolicy.classify_outcome("halted", result["reason"]),
                StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P000),
            )

    def test_truncated_plan_replans_one_file_when_repair_is_allowed(self):
        provider = NarrowThenWriteProvider()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "build the bookstore",
                workspace=workspace,
                run_id="narrow-replan",
                api_key="key",
                model="m",
                provider=provider,
                max_repair_attempts=1,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertEqual(len(provider.tasks), 2)
            self.assertIn("exactly one", provider.tasks[1])

    def test_repair_budget_writes_one_file_per_attempt(self):
        class TwoFileProvider:
            def __init__(self) -> None:
                self.tasks: list[str] = []

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.tasks.append(task)
                if len(self.tasks) == 1:
                    raise ValueError("model response was truncated")
                name = "one.py" if len(self.tasks) == 2 else "two.py"
                return validate_model_plan(
                    {
                        "task": f"write {name}",
                        "assets": [{"path": f"src/{name}", "content": f"VALUE = {len(self.tasks)}\n"}],
                    }
                )

        provider = TwoFileProvider()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "build two modules",
                workspace=workspace,
                run_id="narrow-two",
                api_key="key",
                model="m",
                provider=provider,
                max_repair_attempts=2,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "resource_budget_exceeded")
            self.assertEqual(result["completed_count"], 2)
            self.assertEqual(result["requested_count"], 3)
            self.assertEqual(result["model_plan_asset_count"], 2)
            self.assertEqual(len(result["assets"]), 2)
            self.assertEqual(
                StatePolicy.classify_outcome(result["status"], result["reason"]),
                StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P000),
            )
            self.assertEqual(result["transition_action"], "halt")
            self.assertEqual(result["delivery_status"], "blocked")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 2\n")
            self.assertEqual((workspace / "src" / "two.py").read_text(encoding="utf-8"), "VALUE = 3\n")
            self.assertEqual(len(provider.tasks), 3)
            self.assertIn("src/one.py", provider.tasks[2])
            ledger = json.loads((workspace / ".onecode" / "runs" / "narrow-two" / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(ledger["completed_count"], 2)
            self.assertEqual(ledger["reason"], "resource_budget_exceeded")

    def test_later_narrow_no_action_keeps_files_already_written(self):
        class StopAfterOneProvider:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.calls += 1
                if self.calls == 1:
                    raise ValueError("model response was truncated")
                if self.calls == 2:
                    return validate_model_plan(
                        {"task": "write one", "assets": [{"path": "src/one.py", "content": "VALUE = 1\n"}]}
                    )
                return validate_model_plan({"task": "done", "no_action": {"reason": "already complete"}})

        provider = StopAfterOneProvider()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "build one module",
                workspace=workspace,
                run_id="narrow-stop",
                api_key="key",
                model="m",
                provider=provider,
                max_repair_attempts=2,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["reason"], None)
            self.assertEqual(result["completed_count"], 1)
            self.assertEqual(result["requested_count"], 1)
            self.assertEqual(result["model_plan_asset_count"], 1)
            classified = StatePolicy.classify_outcome(result["status"], result["reason"])
            transition = StatePolicy.transition(classified)
            self.assertEqual(classified, StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P111))
            self.assertEqual(result["status_code"], transition.decision_status_code)
            self.assertEqual(result["next_status_code"], transition.status_code)
            self.assertEqual(result["transition_action"], transition.action)
            # No verifier ran in these model-only runs, so completion is not certification.
            self.assertEqual(result["delivery_status"], "unverified")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertEqual(provider.calls, 3)

    def test_later_narrow_plan_failure_keeps_written_files_and_halts(self):
        class FailAfterOneProvider:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.calls += 1
                if self.calls == 1:
                    raise ValueError("model response was truncated")
                if self.calls == 2:
                    return validate_model_plan(
                        {"task": "write one", "assets": [{"path": "src/one.py", "content": "VALUE = 1\n"}]}
                    )
                raise ValueError("asset content must be a non-empty string")

        provider = FailAfterOneProvider()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "build one module",
                workspace=workspace,
                run_id="narrow-fail",
                api_key="key",
                model="m",
                provider=provider,
                max_repair_attempts=2,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "invalid_model_plan")
            self.assertEqual(result["completed_count"], 1)
            self.assertTrue((workspace / "src" / "one.py").exists())
            self.assertEqual(
                StatePolicy.classify_outcome(result["status"], result["reason"]),
                StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P000),
            )
            self.assertEqual(provider.calls, 3)

    def test_named_files_get_a_write_slot_plus_one_close(self):
        class FourFileProvider:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.calls += 1
                names = ["src/workers.py", "src/jobs.py", "src/assign.py", "src/scheduler.py"]
                if self.calls == 1:
                    raise ValueError("model response was truncated")
                if self.calls == 6:
                    return validate_model_plan({"task": "done", "no_action": {"reason": "files are written"}})
                path = names[self.calls - 2]
                return validate_model_plan(
                    {"task": f"write {path}", "assets": [{"path": path, "content": f"VALUE = {self.calls}\n"}]}
                )

        provider = FourFileProvider()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "Build src/workers.py, src/jobs.py, src/assign.py, and src/scheduler.py.",
                workspace=workspace,
                run_id="named-four",
                api_key="key",
                model="m",
                provider=provider,
                max_repair_attempts=2,
                execution_approval=lambda step: True,
            )
            self.assertEqual(result["status"], "completed")
            # No verifier ran in these model-only runs, so completion is not certification.
            self.assertEqual(result["delivery_status"], "unverified")
            self.assertEqual(provider.calls, 6)
            self.assertTrue((workspace / "src" / "assign.py").exists())
            self.assertTrue((workspace / "src" / "scheduler.py").exists())

    def test_empty_task_string_retries_the_same_step(self):
        class EmptyTaskThenWrite:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.calls += 1
                if self.calls == 1:
                    raise ValueError("task must be a non-empty string")
                return validate_model_plan(
                    {"task": "write", "assets": [{"path": "src/one.py", "content": "VALUE = 1\n"}]}
                )

        provider = EmptyTaskThenWrite()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "write src/one.py",
                workspace=workspace,
                run_id="retry-empty-task",
                api_key="key",
                model="m",
                provider=provider,
                execution_approval=lambda step: True,
            )
            self.assertEqual(provider.calls, 2)
            self.assertEqual(result["status"], "completed")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_finished_named_file_closes_into_the_check(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        class WriteFareThenTest:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.calls += 1
                if self.calls == 1:
                    raise ValueError("model response was truncated")
                if self.calls == 2:
                    return validate_model_plan(
                        {"task": "fix fare", "assets": [{"path": "src/fares.py", "content": "VALUE = 1\n"}]}
                    )
                return validate_model_plan(
                    {"task": "rewrite test", "assets": [{"path": "tests/test_fares.py", "content": "CHANGED\n"}]}
                )

        passed = VerifierResult(
            id="python-unittest", status="passed", reason=None, failure_kind=None,
            exit_code=0, duration_ms=1, stdout_tail="OK", stderr_tail="",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        provider = WriteFareThenTest()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "src").mkdir()
            (workspace / "tests").mkdir()
            (workspace / "src" / "fares.py").write_text("VALUE = 0\n", encoding="utf-8")
            original = "import unittest\n"
            (workspace / "tests" / "test_fares.py").write_text(original, encoding="utf-8")
            with patch("onecode.kernel.verifier.run_verifier", return_value=passed):
                result = run_model_task_wrapper(
                    "Fix only src/fares.py. Do not modify tests/test_fares.py.",
                    workspace=workspace,
                    run_id="fare-close",
                    api_key="key",
                    model="m",
                    provider=provider,
                    max_repair_attempts=2,
                    execution_approval=lambda step: True,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
            self.assertEqual(provider.calls, 2)
            self.assertEqual(result["status"], "completed")
            # No verifier ran in these model-only runs, so completion is not certification.
            self.assertEqual(result["delivery_status"], "deliverable")
            self.assertEqual((workspace / "tests" / "test_fares.py").read_text(encoding="utf-8"), original)
            self.assertEqual((workspace / "src" / "fares.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            terminal = StatePolicy.transition(StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P111))
            self.assertEqual(result["status_code"], terminal.decision_status_code)
            self.assertEqual(result["next_status_code"], terminal.status_code)

    def test_protected_test_in_the_same_plan_is_left_unchanged(self):
        class WritesBoth:
            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                return ModelPlan(
                    task="write",
                    assets=[
                        ModelPlanAsset(path="src/fares.py", content="VALUE = 1\n"),
                        ModelPlanAsset(path="tests/test_fares.py", content="CHANGED\n"),
                    ],
                )

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            original = "import unittest\n"
            (workspace / "tests" / "test_fares.py").write_text(original, encoding="utf-8")
            result = run_model_task_wrapper(
                "Fix only src/fares.py. Do not modify tests/test_fares.py.",
                workspace=workspace,
                run_id="fare-same-plan",
                api_key="key",
                model="m",
                provider=WritesBoth(),
                execution_approval=lambda step: True,
            )
            self.assertEqual(result["status"], "completed")
            self.assertEqual((workspace / "src" / "fares.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertEqual((workspace / "tests" / "test_fares.py").read_text(encoding="utf-8"), original)

    def test_unfinished_named_files_still_halt(self):
        class StopMidway:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.calls += 1
                if self.calls == 1:
                    raise ValueError("model response was truncated")
                if self.calls == 2:
                    return validate_model_plan(
                        {"task": "write one", "assets": [{"path": "src/one.py", "content": "VALUE = 1\n"}]}
                    )
                raise ValueError("asset content must be a non-empty string")

        provider = StopMidway()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "Write src/one.py and src/two.py.",
                workspace=workspace,
                run_id="named-incomplete",
                api_key="key",
                model="m",
                provider=provider,
                max_repair_attempts=2,
                execution_approval=lambda step: True,
            )
            self.assertEqual(provider.calls, 3)
            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "invalid_model_plan")
            self.assertTrue((workspace / "src" / "one.py").exists())
            self.assertFalse((workspace / "src" / "two.py").exists())

    def test_later_named_test_can_import_a_module_already_written(self):
        class WriteThenImport:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None, known_modules=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.calls += 1
                if self.calls == 1:
                    raise ValueError("model response was truncated")
                if self.calls == 2:
                    return validate_model_plan(
                        {"task": "write cart", "assets": [{"path": "src/cart.py", "content": "class Cart:\n    pass\n"}]}
                    )
                return validate_model_plan(
                    {"task": "write checkout", "assets": [{"path": "src/checkout.py", "content": "from src.cart import Cart\n"}]},
                    known_modules=known_modules,
                )

        provider = WriteThenImport()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "Build src/cart.py and src/checkout.py.",
                workspace=workspace,
                run_id="import-existing",
                api_key="key",
                model="m",
                provider=provider,
                max_repair_attempts=2,
                execution_approval=lambda step: True,
            )
            self.assertEqual(provider.calls, 3)
            self.assertEqual(result["status"], "completed")
            # No verifier ran in these model-only runs, so completion is not certification.
            self.assertEqual(result["delivery_status"], "unverified")
            self.assertIn("from src.cart import Cart", (workspace / "src" / "checkout.py").read_text(encoding="utf-8"))

    def test_invalid_json_retries_the_same_step_without_a_file_slot(self):
        class RetryThenWrite:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                from onecode.kernel.model_provider import validate_model_plan

                self.calls += 1
                if self.calls == 1:
                    raise ValueError("model response was not valid JSON")
                return validate_model_plan(
                    {"task": "write", "assets": [{"path": "src/one.py", "content": "VALUE = 1\n"}]}
                )

        provider = RetryThenWrite()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_model_task_wrapper(
                "write src/one.py",
                workspace=workspace,
                run_id="retry-json",
                api_key="key",
                model="m",
                provider=provider,
                execution_approval=lambda step: True,
            )
            self.assertEqual(provider.calls, 2)
            self.assertEqual(result["status"], "completed")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_second_invalid_json_halts_on_the_safety_boundary(self):
        class AlwaysInvalid:
            def __init__(self) -> None:
                self.calls = 0

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                self.calls += 1
                raise ValueError("model response was not valid JSON")

        provider = AlwaysInvalid()
        with tempfile.TemporaryDirectory() as tmp:
            result = run_model_task_wrapper(
                "write src/one.py",
                workspace=Path(tmp),
                run_id="retry-json-halt",
                api_key="key",
                model="m",
                provider=provider,
            )
        self.assertEqual(provider.calls, 2)
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "invalid_model_plan")
        self.assertEqual(result["transition_action"], "halt")

    def test_completed_plan_halts_when_sandbox_unittest_fails(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        plan = ModelPlan(
            task="write a test",
            assets=[ModelPlanAsset(path="tests/test_note.py", content="import unittest\nclass T(unittest.TestCase):\n def test_bad(self):\n  self.assertEqual(1, 0)\n")],
        )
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
            with patch("onecode.kernel.verifier.run_verifier", return_value=failed):
                result = run_model_task_wrapper(
                    "write tests/test_note.py",
                    workspace=workspace,
                    run_id="verify-fail",
                    api_key="key",
                    model="m",
                    provider=FakeModelProvider(plan),
                    execution_approval=lambda step: True,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "verifier_failed")
        self.assertEqual(result["delivery_status"], "blocked")
        self.assertEqual(result["status_code"], StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P000))

    def test_failed_sandbox_check_gets_one_patch_repair_then_passes(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        write_plan = ModelPlan(
            task="write",
            assets=[ModelPlanAsset(path="src/one.py", content="VALUE = 0\n")],
        )
        patch_plan = ModelPlan(
            task="repair",
            patches=[ModelPlanPatch(path="src/one.py", search_block="VALUE = 0\n", replace_block="VALUE = 1\n")],
        )
        failed = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="", stderr_tail="AssertionError: 0 != 1",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        passed = VerifierResult(
            id="python-unittest", status="passed", reason=None, failure_kind=None,
            exit_code=0, duration_ms=1, stdout_tail="OK", stderr_tail="",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_one.py").write_text("import unittest\n", encoding="utf-8")
            with patch("onecode.kernel.verifier.run_verifier", side_effect=[failed, passed]):
                result = run_model_task_wrapper(
                    "fix src/one.py",
                    workspace=workspace,
                    run_id="repair-after-check",
                    api_key="key",
                    model="m",
                    provider=SequenceModelProvider([write_plan, patch_plan]),
                    execution_approval=lambda step: True,
                    max_repair_attempts=1,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
            self.assertEqual(result["status"], "completed")
            # No verifier ran in these model-only runs, so completion is not certification.
            self.assertEqual(result["delivery_status"], "deliverable")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            terminal = StatePolicy.transition(StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P111))
            self.assertEqual(result["status_code"], terminal.decision_status_code)
            self.assertEqual(result["next_status_code"], terminal.status_code)

    def test_patch_repair_after_verifier_failure_supports_multiple_attempts(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        write_plan = ModelPlan(
            task="write",
            assets=[ModelPlanAsset(path="src/one.py", content="VALUE = 0\n")],
        )
        patch_plan_1 = ModelPlan(
            task="repair-1",
            patches=[ModelPlanPatch(path="src/one.py", search_block="VALUE = 0\n", replace_block="VALUE = 0.5\n")],
        )
        patch_plan_2 = ModelPlan(
            task="repair-2",
            patches=[ModelPlanPatch(path="src/one.py", search_block="VALUE = 0.5\n", replace_block="VALUE = 1\n")],
        )
        failed1 = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="", stderr_tail="AssertionError: 0 != 1",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        failed2 = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="", stderr_tail="AssertionError: 0.5 != 1",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        passed = VerifierResult(
            id="python-unittest", status="passed", reason=None, failure_kind=None,
            exit_code=0, duration_ms=1, stdout_tail="OK", stderr_tail="",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_one.py").write_text("import unittest\n", encoding="utf-8")
            with patch("onecode.kernel.verifier.run_verifier", side_effect=[failed1, failed2, passed]):
                result = run_model_task_wrapper(
                    "fix src/one.py",
                    workspace=workspace,
                    run_id="repair-multi-attempt",
                    api_key="key",
                    model="m",
                    provider=SequenceModelProvider([write_plan, patch_plan_1, patch_plan_2]),
                    execution_approval=lambda step: True,
                    max_repair_attempts=2,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
            self.assertEqual(result["status"], "completed")
            # No verifier ran in these model-only runs, so completion is not certification.
            self.assertEqual(result["delivery_status"], "deliverable")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertEqual(result["repair_attempt_count"], 2)

    def test_patch_repair_must_not_change_tests(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        write_plan = ModelPlan(
            task="write",
            assets=[ModelPlanAsset(path="src/one.py", content="VALUE = 0\n")],
        )
        bad_patch = ModelPlan(
            task="repair",
            patches=[ModelPlanPatch(path="tests/test_one.py", search_block="import unittest\n", replace_block="import unittest\n# changed\n")],
        )
        failed = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="", stderr_tail="AssertionError",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            original = "import unittest\n"
            (workspace / "tests" / "test_one.py").write_text(original, encoding="utf-8")
            with patch("onecode.kernel.verifier.run_verifier", return_value=failed):
                result = run_model_task_wrapper(
                    "fix src/one.py",
                    workspace=workspace,
                    run_id="repair-keeps-tests",
                    api_key="key",
                    model="m",
                    provider=SequenceModelProvider([write_plan, bad_patch]),
                    execution_approval=lambda step: True,
                    max_repair_attempts=1,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
            self.assertEqual(result["reason"], "repair_plan_must_use_patches_only")
            self.assertEqual((workspace / "tests" / "test_one.py").read_text(encoding="utf-8"), original)
            self.assertEqual(result["transition_action"], "halt")

    def test_single_file_rewrite_becomes_a_repair_patch(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        write_plan = ModelPlan(
            task="write",
            assets=[ModelPlanAsset(path="src/one.py", content="VALUE = 0\n")],
        )
        rewrite = ModelPlan(
            task="repair",
            assets=[ModelPlanAsset(path="src/one.py", content="VALUE = 1\n")],
        )
        failed = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="", stderr_tail="AssertionError",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_one.py").write_text("import unittest\n", encoding="utf-8")
            with patch("onecode.kernel.verifier.run_verifier", return_value=failed):
                result = run_model_task_wrapper(
                    "fix src/one.py",
                    workspace=workspace,
                    run_id="repair-synthesizes-patch",
                    api_key="key",
                    model="m",
                    provider=SequenceModelProvider([write_plan, rewrite]),
                    execution_approval=lambda step: True,
                    max_repair_attempts=1,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
            self.assertNotEqual(result["reason"], "repair_plan_must_use_patches_only")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_repair_loop_recovers_from_format_error_across_workload_budget(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        write_plan = ModelPlan(
            task="write",
            assets=[ModelPlanAsset(path="src/one.py", content="VALUE = 0\n")],
        )
        good_patch = ModelPlan(
            task="fix",
            patches=[ModelPlanPatch(path="src/one.py", search_block="VALUE = 0\n", replace_block="VALUE = 1\n")],
        )

        class FormatErrorThenGoodProvider:
            def __init__(self):
                self.calls = 0
                self.prompts = []

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                self.calls += 1
                self.prompts.append(task)
                if self.calls == 1:
                    return write_plan
                elif self.calls == 2:
                    raise ValueError("plan must include at least one asset, patch, or execution step")
                else:
                    return good_patch

        failed = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="", stderr_tail="AssertionError",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        passed = VerifierResult(
            id="python-unittest", status="passed", reason=None, failure_kind=None,
            exit_code=0, duration_ms=1, stdout_tail="", stderr_tail="",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )

        provider = FormatErrorThenGoodProvider()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_one.py").write_text("import unittest\n", encoding="utf-8")
            with patch("onecode.kernel.verifier.run_verifier", side_effect=[failed, passed]):
                result = run_model_task_wrapper(
                    "fix src/one.py",
                    workspace=workspace,
                    run_id="format-recover",
                    api_key="key",
                    model="m",
                    provider=provider,
                    execution_approval=lambda step: True,
                    max_repair_attempts=2,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
            self.assertEqual(result["status"], "completed")
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertEqual(provider.calls, 3)
            self.assertIn("CRITICAL FIX FROM PREVIOUS TURN FORMAT ERROR", provider.prompts[-1])

    def test_repair_prompt_includes_the_existing_source(self):
        from onecode.kernel.model_loop import repair_prompt

        failed = {
            "status": "halted",
            "reason": "verifier_failed",
            "execution_trace": {"runner_results": [{"payload": {"path": "src/meters.py"}}]},
            "workspace_files": {"src/meters.py": "def bill_cents(kwh):\n    return kwh * 10\n"},
        }
        text = repair_prompt("fix src/meters.py", failed)
        self.assertIn("def bill_cents(kwh):", text)
        self.assertIn("return kwh * 10", text)
        self.assertIn("patches only", text)
        self.assertIn("search_block", text)
        self.assertIn("replace_block", text)
        self.assertIn("Do not patch any path under tests/", text)

    def test_repair_prompt_omits_test_paths(self):
        from onecode.kernel.model_loop import repair_prompt

        failed = {
            "status": "halted",
            "reason": "verifier_failed",
            "execution_trace": {
                "runner_results": [
                    {"status": "failed", "reason": "verifier_failed", "payload": {"path": "tests/test_fares.py"}},
                    {"status": "completed", "reason": None, "payload": {"path": "src/fares.py"}},
                ]
            },
        }
        text = repair_prompt("fix src/fares.py", failed)
        self.assertIn("src/fares.py", text)
        self.assertNotIn("tests/test_fares.py", text)

    def test_resumable_gateway_status_is_a_checkpoint(self):
        from onecode.kernel.model_provider import ModelProviderError, ModelProviderTimeout, resumable_model_status

        self.assertTrue(resumable_model_status(429))
        self.assertTrue(resumable_model_status(502))
        self.assertFalse(resumable_model_status(401))
        resumed = StatePolicy.transition(StatePolicy.classify_outcome("halted", "model_provider_timeout"))
        refused = StatePolicy.transition(StatePolicy.classify_outcome("halted", "model_provider_error"))
        self.assertEqual(resumed.action, "checkpoint")
        self.assertEqual(refused.action, "halt")
        self.assertTrue(issubclass(ModelProviderTimeout, ModelProviderError))

    def test_repair_timeout_has_its_own_failed_terminal_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            first_plan = ModelPlan(
                task="build broken module",
                execution_steps=[
                    ModelExecutionStep(
                        id="write",
                        description="write invalid python",
                        tool_calls=[
                            ModelToolCall(
                                tool_name="write_text",
                                params={
                                    "path": "src/generated.py",
                                    "content": "def status():\n    return (\n",
                                },
                            )
                        ],
                    ),
                    ModelExecutionStep(
                        id="patch",
                        description="compile-gated patch should fail",
                        depends_on=["write"],
                        tool_calls=[
                            ModelToolCall(
                                tool_name="patch_text",
                                params={
                                    "path": "src/generated.py",
                                    "search_block": "return (",
                                    "replace_block": "return [",
                                },
                            )
                        ],
                    ),
                ],
            )
            result = run_model_task_wrapper(
                "build module with repair",
                workspace=workspace,
                run_id="repair-timeout",
                model="test-model",
                api_key="test-key",
                provider=SequenceThenTimeoutProvider(first_plan),
                max_repair_attempts=1,
                execution_approval=lambda step: True,
            )
            events = [
                json.loads(line)
                for line in Path(result["trace_path"]).read_text().splitlines()
            ]
            by_span = {
                span: [
                    event["event_type"]
                    for event in events
                    if event["span_id"] == span
                ]
                for span in ("model-call", "model-repair-1")
            }

            self.assertEqual(
                by_span["model-call"],
                ["model_call_started", "model_call_completed"],
            )
            self.assertEqual(
                by_span["model-repair-1"],
                ["model_call_started", "model_call_failed"],
            )

    def test_model_task_passes_verified_route_to_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "README.md").write_text("project\n", encoding="utf-8")
            provider = ContextCapturingProvider(
                ModelPlan(
                    task="check status",
                    execution_steps=[
                        ModelExecutionStep(
                            id="status",
                            description="read project readme",
                            tool_calls=[ModelToolCall(tool_name="read_text", params={"path": "README.md"})],
                        )
                    ],
                )
            )
            route = SafeAgentRoute(
                status="ok",
                reason=None,
                schema_version=2,
                selected_skills=("code-test-regression",),
            )

            result = run_model_task_wrapper(
                "检查项目",
                workspace=Path(tmp),
                api_key="key",
                provider=provider,
                task_mode="read_task",
                safe_agent_route=route,
                provider_kind="chat",
            )

        self.assertEqual(provider.planning_context["safe_agent"]["schema_version"], 2)
        self.assertEqual(provider.planning_context["task_mode"], "read_task")
        self.assertEqual(result["status"], "completed")

    def test_invalid_safe_agent_route_is_persisted_without_model_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = ContextCapturingProvider(
                ModelPlan(task="unused", no_action_reason="must not be called")
            )

            result = run_model_task_wrapper(
                "检查项目",
                workspace=Path(tmp),
                api_key="key",
                provider=provider,
                task_mode="read_task",
                safe_agent_route=SafeAgentRoute("invalid", "registry_verification_failed", schema_version=2),
                provider_kind="chat",
            )

            trace_path = Path(result["trace_path"])
            events = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]

        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "safe_agent_router_invalid")
        self.assertIsNotNone(result["run_id"])
        self.assertEqual(events[0]["event_type"], "safe_agent_route_rejected")
        self.assertEqual(events[0]["payload"]["reason"], "registry_verification_failed")
        self.assertIsNone(provider.planning_context)

    def test_no_action_plan_is_not_reported_as_successful_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = ContextCapturingProvider(
                ModelPlan(task="explain", no_action_reason="no workspace action")
            )

            result = run_model_task_wrapper(
                "解释一下",
                workspace=Path(tmp),
                api_key="key",
                provider=provider,
                task_mode="read_task",
                safe_agent_route=SafeAgentRoute("no_match", "no_matching_scenario", schema_version=2),
                provider_kind="chat",
            )

        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "no_actionable_plan")
        self.assertNotEqual(result.get("intent_type"), "noop")

    def test_no_action_plan_stays_no_action_when_execution_approval_is_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = ContextCapturingProvider(
                ModelPlan(task="explain", no_action_reason="no workspace action")
            )

            result = run_model_task_wrapper(
                "解释一下",
                workspace=Path(tmp),
                api_key="key",
                provider=provider,
                task_mode="read_task",
                safe_agent_route=SafeAgentRoute("no_match", "no_matching_scenario", schema_version=2),
                provider_kind="chat",
                execution_approval=lambda step: True,
            )

        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "no_actionable_plan")
        self.assertEqual(result["detail"], "no workspace action")
        self.assertEqual(result["intent_type"], "no_action")

    def test_guarded_model_plan_is_persisted_before_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = ContextCapturingProvider(
                ModelPlan(
                    task="write result",
                    assets=[ModelPlanAsset(path="docs/result.md", content="done\n")],
                    execution_steps=[
                        ModelExecutionStep(
                            id="write",
                            description="write result",
                            tool_calls=[
                                ModelToolCall(
                                    tool_name="write_text",
                                    params={"path": "docs/result.md", "content": "done\n"},
                                )
                            ],
                        )
                    ],
                )
            )

            result = run_model_task_wrapper(
                "修改 docs/result.md",
                workspace=workspace,
                api_key="key",
                provider=provider,
                provider_kind="chat",
                task_mode="change_task",
                safe_agent_route=SafeAgentRoute("no_match", "no_matching_scenario", schema_version=2),
                require_explicit_approval=True,
            )

            self.assertEqual(result["reason"], "approval_required")
            self.assertRegex(result["plan_id"], r"^[a-f0-9]{32}$")
            self.assertTrue((workspace / ".onecode" / "pending-plans" / f"{result['plan_id']}.json").exists())
            self.assertFalse((workspace / "docs" / "result.md").exists())
            self.assertEqual(result["plan_summary"]["actions"][0]["tool"], "write_text")
            self.assertEqual(result["plan_summary"]["actions"][0]["path"], "docs/result.md")
            self.assertEqual(result["plan_summary"]["actions"][0]["content_bytes"], 5)
            self.assertEqual(len(result["plan_summary"]["actions"]), 1)

    def test_approval_summary_includes_diff_without_writing(self):
        from onecode.web.api import format_run_result

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "docs" / "result.md"
            target.parent.mkdir()
            target.write_text("old\n", encoding="utf-8")
            provider = ContextCapturingProvider(
                ModelPlan(
                    task="update result",
                    execution_steps=[
                        ModelExecutionStep(
                            id="write",
                            description="write notes",
                            tool_calls=[
                                ModelToolCall(tool_name="write_text", params={"path": "notes.md", "content": "hello\n"})
                            ],
                        ),
                        ModelExecutionStep(
                            id="patch",
                            description="patch result",
                            tool_calls=[
                                ModelToolCall(
                                    tool_name="patch_text",
                                    params={"path": "docs/result.md", "search_block": "old\n", "replace_block": "new\n"},
                                )
                            ],
                        ),
                    ],
                )
            )

            result = run_model_task_wrapper(
                "修改 docs/result.md",
                workspace=workspace,
                api_key="key",
                provider=provider,
                provider_kind="chat",
                task_mode="change_task",
                safe_agent_route=SafeAgentRoute("no_match", "no_matching_scenario", schema_version=2),
                require_explicit_approval=True,
            )
            actions = {item["tool"]: item for item in result["plan_summary"]["actions"]}
            notes_exist = (workspace / "notes.md").exists()
            original = target.read_text(encoding="utf-8")

        self.assertIn("+hello", actions["write_text"]["diff"])
        self.assertIn("-old", actions["patch_text"]["diff"])
        self.assertIn("+new", actions["patch_text"]["diff"])
        self.assertFalse(notes_exist)
        self.assertEqual(original, "old\n")
        self.assertIn("+hello", format_run_result(result, "approval_required"))

    def test_guarded_command_approval_summary_displays_exact_argv(self):
        from onecode.web.api import format_run_result

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = ContextCapturingProvider(
                ModelPlan(
                    task="run tests",
                    execution_steps=[
                        ModelExecutionStep(
                            id="tests",
                            description="run focused tests",
                            tool_calls=[
                                ModelToolCall(
                                    tool_name="run_command",
                                    params={"argv": ["python", "-m", "unittest", "tests.test_web_api"]},
                                )
                            ],
                        )
                    ],
                )
            )

            result = run_model_task_wrapper(
                "运行测试",
                workspace=workspace,
                api_key="key",
                provider=provider,
                provider_kind="chat",
                task_mode="change_task",
                safe_agent_route=SafeAgentRoute("no_match", "no_matching_scenario", schema_version=2),
                require_explicit_approval=True,
            )

        self.assertEqual(
            result["plan_summary"]["actions"][0]["argv"],
            ["python", "-m", "unittest", "tests.test_web_api"],
        )
        approval_message = format_run_result(result, "approval_required")
        self.assertIn('"argv"', approval_message)
        self.assertIn('"tests.test_web_api"', approval_message)
    def test_domestic_provider_configs_use_openai_compatible_chat_endpoints(self):
        expected = {
            "qwen": (
                "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                "DASHSCOPE_API_KEY",
                "qwen-plus",
            ),
            "deepseek": (
                "https://api.deepseek.com/chat/completions",
                "DEEPSEEK_API_KEY",
                "deepseek-v4-flash",
            ),
            "kimi": (
                "https://api.moonshot.ai/v1/chat/completions",
                "MOONSHOT_API_KEY",
                "kimi-k2",
            ),
            "zhipu": (
                "https://open.bigmodel.cn/api/paas/v4/chat/completions",
                "ZHIPUAI_API_KEY",
                "glm-4.5",
            ),
        }

        for provider, (endpoint, env_key, model) in expected.items():
            with self.subTest(provider=provider):
                config = build_provider_config(provider, endpoint=None, model=None)
                self.assertEqual(config.endpoint, endpoint)
                self.assertEqual(config.env_key, env_key)
                self.assertEqual(config.model, model)
                self.assertIn(provider, DEFAULT_DOMESTIC_PROVIDER_CONFIGS)

    def test_domestic_provider_aliases_share_same_config(self):
        self.assertEqual(build_provider_config("dashscope", None, None), build_provider_config("qwen", None, None))
        self.assertEqual(build_provider_config("moonshot", None, None), build_provider_config("kimi", None, None))
        self.assertEqual(build_provider_config("glm", None, None), build_provider_config("zhipu", None, None))

    def test_infer_provider_kind_from_endpoint_and_model(self):
        # 1. DeepSeek heuristic inference
        cfg_ds_ep = build_provider_config("chat", endpoint="https://api.deepseek.com", model=None)
        self.assertEqual(cfg_ds_ep.provider_kind, "deepseek")
        self.assertEqual(cfg_ds_ep.env_key, "DEEPSEEK_API_KEY")

        cfg_ds_md = build_provider_config("chat", endpoint=None, model="deepseek-chat")
        self.assertEqual(cfg_ds_md.provider_kind, "deepseek")
        self.assertEqual(cfg_ds_md.env_key, "DEEPSEEK_API_KEY")

        # 2. GLM / Zhipu heuristic inference
        cfg_glm_ep = build_provider_config("chat", endpoint="https://open.bigmodel.cn/api/paas/v4", model=None)
        self.assertEqual(cfg_glm_ep.provider_kind, "zhipu")
        self.assertEqual(cfg_glm_ep.env_key, "ZHIPUAI_API_KEY")

        cfg_glm_md = build_provider_config("chat", endpoint=None, model="glm-4-flash")
        self.assertEqual(cfg_glm_md.provider_kind, "zhipu")
        self.assertEqual(cfg_glm_md.env_key, "ZHIPUAI_API_KEY")

        # 3. Kimi / Moonshot heuristic inference
        cfg_kimi_ep = build_provider_config("chat", endpoint="https://api.moonshot.ai/v1", model=None)
        self.assertEqual(cfg_kimi_ep.provider_kind, "kimi")
        self.assertEqual(cfg_kimi_ep.env_key, "MOONSHOT_API_KEY")

        cfg_kimi_md = build_provider_config("chat", endpoint=None, model="kimi-k2")
        self.assertEqual(cfg_kimi_md.provider_kind, "kimi")
        self.assertEqual(cfg_kimi_md.env_key, "MOONSHOT_API_KEY")

        # 4. Qwen / Dashscope heuristic inference
        cfg_qwen_ep = build_provider_config("chat", endpoint="https://dashscope.aliyuncs.com/compatible-mode/v1", model=None)
        self.assertEqual(cfg_qwen_ep.provider_kind, "qwen")
        self.assertEqual(cfg_qwen_ep.env_key, "DASHSCOPE_API_KEY")

        cfg_qwen_md = build_provider_config("chat", endpoint=None, model="qwen-plus")
        self.assertEqual(cfg_qwen_md.provider_kind, "qwen")
        self.assertEqual(cfg_qwen_md.env_key, "DASHSCOPE_API_KEY")

        # 5. MiniMax heuristic inference
        cfg_mm_ep = build_provider_config("chat", endpoint="https://api.minimaxi.chat/v1", model=None)
        self.assertEqual(cfg_mm_ep.provider_kind, "minimax")
        self.assertEqual(cfg_mm_ep.env_key, "MINIMAX_API_KEY")

        cfg_mm_md = build_provider_config("chat", endpoint=None, model="MiniMax-Text-01")
        self.assertEqual(cfg_mm_md.provider_kind, "minimax")
        self.assertEqual(cfg_mm_md.env_key, "MINIMAX_API_KEY")

    def test_api_key_from_env_with_fallback_keys_and_inferred_provider(self):
        # Fallback env keys (GLM_API_KEY, KIMI_API_KEY, QWEN_API_KEY)
        env_glm = {"GLM_API_KEY": "glm-test-key"}
        self.assertEqual(api_key_from_env(env_glm, provider_kind="chat", model="glm-4"), "glm-test-key")

        env_kimi = {"KIMI_API_KEY": "kimi-test-key"}
        self.assertEqual(api_key_from_env(env_kimi, provider_kind="chat", model="kimi-k2"), "kimi-test-key")

        env_qwen = {"QWEN_API_KEY": "qwen-test-key"}
        self.assertEqual(api_key_from_env(env_qwen, provider_kind="chat", model="qwen-plus"), "qwen-test-key")

        env_ds = {"DEEPSEEK_API_KEY": "deepseek-test-key"}
        self.assertEqual(api_key_from_env(env_ds, provider_kind="chat", endpoint="https://api.deepseek.com"), "deepseek-test-key")

    def test_failed_model_result_exposes_diagnostics_top_level(self):
        from onecode.kernel.context import create_context
        from onecode.kernel.model_planning import failed_model_result

        with tempfile.TemporaryDirectory() as tmp_dir:
            ctx = create_context(workspace_root=Path(tmp_dir), run_id="p10_diagnostics_test")
            failure_dict = {
                "failure_kind": "model_provider_error",
                "detail": "model request failed with HTTP 401: Unauthorized",
                "status_code": 401,
                "response_text": '{"error":{"message":"Invalid API key provided"}}',
            }
            res = failed_model_result(ctx, failure_dict)
            self.assertEqual(res["status"], "halted")
            self.assertEqual(res["failure_kind"], "model_provider_error")
            self.assertIn("401", res["detail"])
            self.assertEqual(res["status_code"], 401)
            self.assertIn("Invalid API key", res["response_text"])
            self.assertEqual(res["payload"]["failure_kind"], "model_provider_error")

    def test_resolve_model_runtime_all_domestic_providers_with_inferred_env_key(self):
        from onecode.kernel.model_planning import resolve_model_runtime

        domestic_cases = [
            ("deepseek", "deepseek-chat", "DEEPSEEK_API_KEY"),
            ("zhipu", "glm-4", "ZHIPUAI_API_KEY"),
            ("kimi", "kimi-k2", "MOONSHOT_API_KEY"),
            ("qwen", "qwen-plus", "DASHSCOPE_API_KEY"),
            ("minimax", "MiniMax-Text-01", "MINIMAX_API_KEY"),
        ]

        for provider, model_name, expected_env in domestic_cases:
            with self.subTest(provider=provider):
                # 1. Explicit provider
                cfg, model, key = resolve_model_runtime(provider, endpoint=None, model=None, api_key="test-key")
                self.assertEqual(cfg.provider_kind, provider)
                self.assertEqual(cfg.env_key, expected_env)

                # 2. Inferred from model under generic 'chat'
                cfg_inferred, _, _ = resolve_model_runtime("chat", endpoint=None, model=model_name, api_key="test-key")
                self.assertEqual(cfg_inferred.provider_kind, provider)
                self.assertEqual(cfg_inferred.env_key, expected_env)

                # 3. Environment key lookup without explicit api_key
                with patch.dict(os.environ, {expected_env: f"{provider}-env-token"}):
                    _, _, resolved = resolve_model_runtime("chat", endpoint=None, model=model_name, api_key=None)
                    self.assertEqual(resolved, f"{provider}-env-token")

    def test_api_key_from_env_uses_provider_specific_keys_before_openai_key(self):
        env = {
            "OPENAI_API_KEY": "openai-key",
            "DASHSCOPE_API_KEY": "qwen-key",
            "DEEPSEEK_API_KEY": "deepseek-key",
        }

        self.assertEqual(api_key_from_env(env, provider_kind="qwen"), "qwen-key")
        self.assertEqual(api_key_from_env(env, provider_kind="deepseek"), "deepseek-key")
        self.assertEqual(api_key_from_env(env, provider_kind="chat"), "openai-key")

    def test_api_key_from_env_does_not_leak_across_os_environ_contexts(self):
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "qwen-first"}, clear=True):
            self.assertEqual(api_key_from_env(provider_kind="qwen"), "qwen-first")
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "qwen-second"}, clear=True):
            self.assertEqual(api_key_from_env(provider_kind="qwen"), "qwen-second")

    def test_normalize_chat_endpoint_accepts_base_url_or_full_chat_url(self):
        self.assertEqual(
            normalize_chat_endpoint("https://dashscope.aliyuncs.com/compatible-mode/v1"),
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        )
        self.assertEqual(
            normalize_chat_endpoint("https://api.moonshot.ai/v1/chat/completions"),
            "https://api.moonshot.ai/v1/chat/completions",
        )

    def test_validate_model_plan_rejects_empty_assets(self):
        with self.assertRaisesRegex(ValueError, "plan must include at least one asset, patch, or execution step"):
            validate_model_plan({"task": "empty", "assets": []})

    def test_validate_model_plan_accepts_patch_only_plan(self):
        plan = validate_model_plan(
            {
                "task": "patch project",
                "patches": [
                    {
                        "path": "src/generated.py",
                        "search_block": "return False",
                        "replace_block": "return True",
                    }
                ],
            }
        )

        self.assertEqual(plan.assets, [])
        self.assertEqual(
            plan.patches,
            [
                ModelPlanPatch(
                    path="src/generated.py",
                    search_block="return False",
                    replace_block="return True",
                )
            ],
        )

    def test_validate_model_plan_accepts_kernel_owned_execution_plan(self):
        plan = validate_model_plan(
            {
                "task": "execute project",
                "execution_plan": {
                    "steps": [
                        {
                            "id": "write",
                            "description": "create file",
                            "tool_calls": [
                                {
                                    "tool_name": "write_text",
                                    "params": {"path": "src/generated.py", "content": "VALUE = 1\n"},
                                }
                            ],
                        },
                        {
                            "id": "patch",
                            "description": "patch file",
                            "depends_on": ["write"],
                            "tool_calls": [
                                {
                                    "tool_name": "patch_text",
                                    "params": {
                                        "path": "src/generated.py",
                                        "search_block": "VALUE = 1",
                                        "replace_block": "VALUE = 2",
                                    },
                                }
                            ],
                        },
                    ]
                },
            }
        )

        self.assertEqual(plan.assets, [])
        self.assertEqual(plan.patches, [])
        self.assertEqual(
            plan.execution_steps,
            [
                ModelExecutionStep(
                    id="write",
                    description="create file",
                    tool_calls=[
                        ModelToolCall(
                            tool_name="write_text",
                            params={"path": "src/generated.py", "content": "VALUE = 1\n"},
                        )
                    ],
                ),
                ModelExecutionStep(
                    id="patch",
                    description="patch file",
                    depends_on=["write"],
                    tool_calls=[
                        ModelToolCall(
                            tool_name="patch_text",
                            params={
                                "path": "src/generated.py",
                                "search_block": "VALUE = 1",
                                "replace_block": "VALUE = 2",
                            },
                        )
                    ],
                ),
            ],
        )

    def test_run_model_task_requires_api_key_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with (
                patch.dict("os.environ", {}, clear=True),
                self.assertRaises(MissingModelApiKey),
            ):
                run_model_task_wrapper("build nothing", workspace=workspace, run_id="missing-key")

            self.assertFalse((workspace / ".onecode").exists())

    def test_injected_provider_runs_without_environment_api_key(self):
        """Injected providers own credentials and must not need process-global API keys."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)

            class Reader:
                calls = 0

                def complete(self, prompt, **kwargs):
                    self.calls += 1
                    return json.dumps({"action_type": "finish", "explanation": "Inspected"})

            provider = Reader()
            with patch.dict(os.environ, {}, clear=True):
                result = run_model_task_wrapper(
                    "inspect", workspace=workspace, provider=provider,
                    agent_mode="terminal", execution_scope="read_only",
                    max_turns=1, run_id="injected-provider-no-key",
                )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(provider.calls, 1)

    def test_run_model_task_halts_immediately_when_ledger_mismatches_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with patch("onecode.kernel.run_inspection.ledger_matches_workspace", return_value="preset_test_hash_mismatch"):
                result = run_model_task_wrapper("do something", workspace=workspace, run_id="halt-mismatch", api_key="sk-test")
            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "preset_test_hash_mismatch")

    def test_run_model_task_rejects_boolean_numeric_limits_before_provider_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = FakeModelProvider(
                ModelPlan(
                    task="build generated project",
                    assets=[ModelPlanAsset(path="src/generated.py", content="VALUE = 1\n")],
                )
            )

            with self.assertRaisesRegex(ValueError, "http_timeout_seconds must be greater than zero"):
                run_model_task_wrapper(
                    "build project",
                    workspace=workspace,
                    run_id="model-bool-timeout",
                    api_key="test-key",
                    provider=provider,
                    http_timeout_seconds=True,
                )
            with self.assertRaisesRegex(ValueError, "max_repair_attempts must be a non-negative integer"):
                run_model_task_wrapper(
                    "build project",
                    workspace=workspace,
                    run_id="model-bool-repair",
                    api_key="test-key",
                    provider=provider,
                    max_repair_attempts=True,
                )

            self.assertEqual(provider.calls, [])
            self.assertFalse((workspace / ".onecode").exists())

    def test_execution_approval_callback_completes_asset_write_by_default(self):
        plan = ModelPlan(
            task="build generated project",
            assets=[ModelPlanAsset(path="src/generated.py", content="VALUE = 1\n")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            approved = run_model_task_wrapper(
                "build project",
                workspace=workspace,
                run_id="approved-asset-write",
                model="test-model",
                api_key="test-key",
                provider=FakeModelProvider(plan),
                execution_approval=lambda step: True,
            )
            self.assertEqual(approved["status"], "completed")
            self.assertEqual((workspace / "src" / "generated.py").read_text(encoding="utf-8"), "VALUE = 1\n")

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            halted = run_model_task_wrapper(
                "build project",
                workspace=workspace,
                run_id="unapproved-asset-write",
                model="test-model",
                api_key="test-key",
                provider=FakeModelProvider(plan),
            )
            self.assertEqual(halted["status"], "halted")
            self.assertEqual(halted["reason"], "approval_required")
            self.assertFalse((workspace / "src" / "generated.py").exists())

    def test_rejecting_execution_approval_does_not_write_asset_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            rejected = run_model_task_wrapper(
                "build project",
                workspace=workspace,
                run_id="rejected-asset-write",
                model="test-model",
                api_key="test-key",
                provider=FakeModelProvider(
                    ModelPlan(
                        task="build generated project",
                        assets=[ModelPlanAsset(path="src/generated.py", content="VALUE = 1\n")],
                    )
                ),
                execution_approval=lambda step: False,
            )
            target = workspace / "src" / "generated.py"
            self.assertFalse(target.exists())
            self.assertEqual(rejected["status"], "halted")
            self.assertEqual(rejected["reason"], "approval_rejected")

    def test_rejecting_execution_approval_does_not_change_patch_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "src" / "generated.py"
            target.parent.mkdir()
            original = "def status():\n    return False\n"
            target.write_text(original, encoding="utf-8")
            rejected = run_model_task_wrapper(
                "patch project",
                workspace=workspace,
                run_id="rejected-patch",
                model="test-model",
                api_key="test-key",
                provider=FakeModelProvider(
                    ModelPlan(
                        task="patch generated project",
                        patches=[
                            ModelPlanPatch(
                                path="src/generated.py",
                                search_block="return False",
                                replace_block="return True",
                            )
                        ],
                    )
                ),
                execution_approval=lambda step: False,
            )
            self.assertEqual(target.read_text(encoding="utf-8"), original)
            self.assertEqual(rejected["status"], "halted")
            self.assertEqual(rejected["reason"], "approval_rejected")

    def test_rejecting_second_asset_or_patch_step_writes_nothing(self):
        def approve_unless_second(step):
            return step.tool_calls[0].params["path"] != "src/second.py"

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            rejected = run_model_task_wrapper(
                "build two files",
                workspace=workspace,
                run_id="reject-second-asset",
                model="test-model",
                api_key="test-key",
                provider=FakeModelProvider(
                    ModelPlan(
                        task="write two files",
                        assets=[
                            ModelPlanAsset(path="src/first.py", content="FIRST = 1\n"),
                            ModelPlanAsset(path="src/second.py", content="SECOND = 1\n"),
                        ],
                    )
                ),
                execution_approval=approve_unless_second,
            )
            self.assertFalse((workspace / "src" / "first.py").exists())
            self.assertFalse((workspace / "src" / "second.py").exists())
            self.assertEqual(rejected["status"], "halted")
            self.assertEqual(rejected["reason"], "approval_rejected")

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "src" / "existing.py"
            target.parent.mkdir()
            original = "VALUE = 0\n"
            target.write_text(original, encoding="utf-8")
            rejected = run_model_task_wrapper(
                "write then patch",
                workspace=workspace,
                run_id="reject-second-patch",
                model="test-model",
                api_key="test-key",
                provider=FakeModelProvider(
                    ModelPlan(
                        task="write and patch",
                        assets=[ModelPlanAsset(path="src/first.py", content="FIRST = 1\n")],
                        patches=[
                            ModelPlanPatch(
                                path="src/existing.py",
                                search_block="VALUE = 0",
                                replace_block="VALUE = 1",
                            )
                        ],
                    )
                ),
                execution_approval=lambda step: step.tool_calls[0].params["path"] != "src/existing.py",
            )
            self.assertFalse((workspace / "src" / "first.py").exists())
            self.assertEqual(target.read_text(encoding="utf-8"), original)
            self.assertEqual(rejected["status"], "halted")
            self.assertEqual(rejected["reason"], "approval_rejected")

    def test_run_model_task_executes_mock_plan_through_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = FakeModelProvider(
                ModelPlan(
                    task="build generated project",
                    assets=[
                        ModelPlanAsset(path="src/generated.py", content="VALUE = 1\n"),
                        ModelPlanAsset(path="tests/test_generated.py", content="def test_generated():\n    assert True\n"),
                    ],
                )
            )

            result = run_model_task_wrapper(
                "build project",
                workspace=workspace,
                run_id="model-run",
                model="test-model",
                api_key="test-key",
                provider=provider,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["requested_count"], 2)
            self.assertEqual(result["completed_count"], 2)
            self.assertEqual(result["model_provider"], "openai")
            self.assertEqual(result["model"], "test-model")
            self.assertEqual(result["model_plan_asset_count"], 2)
            self.assertEqual(provider.calls, [{"task": "build project", "model": "test-model", "http_timeout_seconds": 60}])
            self.assertEqual((workspace / "src" / "generated.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_run_model_task_records_model_call_trace_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = FakeModelProvider(
                ModelPlan(
                    task="build generated project",
                    assets=[ModelPlanAsset(path="src/generated.py", content="VALUE = 1\n")],
                )
            )

            result = run_model_task_wrapper(
                "build project",
                workspace=workspace,
                run_id="model-trace-run",
                model="test-model",
                api_key="test-key",
                provider=provider,
            )
            trace_path = Path(result["trace_path"])
            events = [
                json.loads(line)
                for line in trace_path.read_text(encoding="utf-8").splitlines()
            ]

            self.assertIn("model_call_started", [event["event_type"] for event in events])
            self.assertIn("model_call_completed", [event["event_type"] for event in events])
            self.assertTrue(
                any(
                    event["event_type"] == "model_call_completed"
                    and event["payload"]["asset_count"] == 1
                    and event["payload"]["model"] == "test-model"
                    for event in events
                )
            )

    def test_model_api_key_never_persists_to_run_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            secret = "sk-test-secret-should-not-leak"
            provider = FakeModelProvider(
                ModelPlan(
                    task="build generated project",
                    assets=[ModelPlanAsset(path="src/generated.py", content="VALUE = 1\n")],
                )
            )

            result = run_model_task_wrapper(
                "build project",
                workspace=workspace,
                run_id="secret-run",
                model="test-model",
                api_key=secret,
                provider=provider,
                execution_approval=lambda step: True,
            )

            evidence_root = Path(result["ledger_path"]).parent
            evidence_text = "\n".join(
                path.read_text(encoding="utf-8")
                for path in [
                    Path(result["ledger_path"]),
                    Path(result["manifest_path"]),
                    *sorted((evidence_root / "checkpoints").glob("*.json")),
                ]
            )
            self.assertNotIn(secret, evidence_text)
            self.assertNotIn("Authorization", evidence_text)
            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))
            self.assertEqual(ledger["model"], "test-model")
            self.assertEqual(ledger["model_provider"], "openai")

    def test_run_model_task_executes_mock_patch_plan_through_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "src" / "generated.py"
            target.parent.mkdir()
            target.write_text("def status():\n    return False\n", encoding="utf-8")
            provider = FakeModelProvider(
                ModelPlan(
                    task="patch generated project",
                    patches=[
                        ModelPlanPatch(
                            path="src/generated.py",
                            search_block="return False",
                            replace_block="return True",
                        )
                    ],
                )
            )

            result = run_model_task_wrapper(
                "patch project",
                workspace=workspace,
                run_id="model-patch-run",
                model="test-model",
                api_key="test-key",
                provider=provider,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["requested_count"], 1)
            self.assertEqual(result["completed_count"], 1)
            self.assertEqual(result["model_plan_asset_count"], 0)
            self.assertEqual(result["model_plan_patch_count"], 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "def status():\n    return True\n")

    def test_model_plan_can_be_promoted_to_execution_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ModelPlan(
                task="build and patch",
                assets=[ModelPlanAsset(path="src/generated.py", content="def status():\n    return False\n")],
                patches=[
                    ModelPlanPatch(
                        path="src/generated.py",
                        search_block="return False",
                        replace_block="return True",
                    )
                ],
            )

            execution_plan = execution_plan_from_model_plan(plan)
            trace = execute_plan(
                execution_plan,
                workspace=workspace,
                run_id="model-execution-plan",
                tool_registry=default_tool_registry(),
                approval_callback=lambda step: True,
            )

            self.assertTrue(trace.success)
            self.assertEqual([step.id for step in execution_plan.steps], ["asset-1", "patch-1"])
            self.assertEqual(execution_plan.steps[1].depends_on, ["asset-1"])
            self.assertEqual((workspace / "src" / "generated.py").read_text(encoding="utf-8"), "def status():\n    return True\n")

    def test_model_execution_plan_runs_through_execution_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = FakeModelProvider(
                ModelPlan(
                    task="kernel execution",
                    execution_steps=[
                        ModelExecutionStep(
                            id="write",
                            description="create file",
                            tool_calls=[
                                ModelToolCall(
                                    tool_name="write_text",
                                    params={"path": "src/generated.py", "content": "VALUE = 1\n"},
                                )
                            ],
                        ),
                        ModelExecutionStep(
                            id="patch",
                            description="patch file",
                            depends_on=["write"],
                            tool_calls=[
                                ModelToolCall(
                                    tool_name="patch_text",
                                    params={
                                        "path": "src/generated.py",
                                        "search_block": "VALUE = 1",
                                        "replace_block": "VALUE = 2",
                                    },
                                )
                            ],
                        ),
                    ],
                )
            )

            result = run_model_task_wrapper(
                "execute project",
                workspace=workspace,
                run_id="model-execution-plan-run",
                model="test-model",
                api_key="test-key",
                provider=provider,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["intent_type"], "execution_plan")
            self.assertEqual(result["model_plan_execution_step_count"], 2)
            self.assertEqual(result["execution_trace"]["step_results"][0]["status"], "completed")
            self.assertEqual(result["execution_trace"]["step_results"][1]["status"], "completed")
            self.assertEqual((workspace / "src" / "generated.py").read_text(encoding="utf-8"), "VALUE = 2\n")

    def test_model_execution_plan_writes_top_level_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = FakeModelProvider(
                ModelPlan(
                    task="kernel execution",
                    execution_steps=[
                        ModelExecutionStep(
                            id="write",
                            description="create file",
                            tool_calls=[
                                ModelToolCall(
                                    tool_name="write_text",
                                    params={"path": "src/generated.py", "content": "VALUE = 1\n"},
                                )
                            ],
                        )
                    ],
                )
            )

            result = run_model_task_wrapper(
                "execute project",
                workspace=workspace,
                run_id="model-execution-evidence",
                model="test-model",
                api_key="test-key",
                provider=provider,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["run_id"], "model-execution-evidence")
            self.assertIn("ledger_path", result)
            self.assertIn("manifest_path", result)
            self.assertTrue(Path(result["ledger_path"]).exists())
            self.assertTrue(Path(result["manifest_path"]).exists())
            ledger = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))
            self.assertEqual(ledger["intent_type"], "execution_plan")
            self.assertEqual(ledger["run_id"], "model-execution-evidence")

    def test_model_task_repairs_failed_execution_with_patch_only_followup(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = SequenceModelProvider(
                [
                    ModelPlan(
                        task="build broken module",
                        execution_steps=[
                            ModelExecutionStep(
                                id="write",
                                description="write invalid python",
                                tool_calls=[
                                    ModelToolCall(
                                        tool_name="write_text",
                                        params={"path": "src/generated.py", "content": "def status():\n    return (\n"},
                                    )
                                ],
                            ),
                            ModelExecutionStep(
                                id="patch",
                                description="compile-gated patch should fail",
                                depends_on=["write"],
                                tool_calls=[
                                    ModelToolCall(
                                        tool_name="patch_text",
                                        params={
                                            "path": "src/generated.py",
                                            "search_block": "return (",
                                            "replace_block": "return [",
                                        },
                                    )
                                ],
                            ),
                        ],
                    ),
                    ModelPlan(
                        task="repair broken module",
                        patches=[
                            ModelPlanPatch(
                                path="src/generated.py",
                                search_block="return (",
                                replace_block="return True",
                            )
                        ],
                    ),
                ]
            )

            result = run_model_task_wrapper(
                "build module with repair",
                workspace=workspace,
                run_id="repair-run",
                model="test-model",
                api_key="test-key",
                provider=provider,
                max_repair_attempts=1,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertTrue(result["repaired"])
            self.assertEqual(result["repair_attempt_count"], 1)
            self.assertEqual(result["initial_status"], "halted")
            self.assertEqual(result["initial_reason"], "patch_compile_error")
            self.assertIn("patch_compile_error", provider.calls[1]["task"])
            self.assertIn("src/generated.py", provider.calls[1]["task"])
            self.assertEqual((workspace / "src" / "generated.py").read_text(encoding="utf-8"), "def status():\n    return True\n")

    def test_model_task_uses_multiple_repair_attempts_until_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = SequenceModelProvider(
                [
                    ModelPlan(
                        task="build broken module",
                        execution_steps=[
                            ModelExecutionStep(
                                id="write",
                                description="write invalid python",
                                tool_calls=[
                                    ModelToolCall(
                                        tool_name="write_text",
                                        params={"path": "src/generated.py", "content": "def status():\n    return (\n"},
                                    )
                                ],
                            ),
                            ModelExecutionStep(
                                id="patch",
                                description="compile-gated patch should fail",
                                depends_on=["write"],
                                tool_calls=[
                                    ModelToolCall(
                                        tool_name="patch_text",
                                        params={
                                            "path": "src/generated.py",
                                            "search_block": "return (",
                                            "replace_block": "return [",
                                        },
                                    )
                                ],
                            ),
                        ],
                    ),
                    ModelPlan(
                        task="first repair still invalid",
                        patches=[
                            ModelPlanPatch(
                                path="src/generated.py",
                                search_block="return (",
                                replace_block="return [",
                            )
                        ],
                    ),
                    ModelPlan(
                        task="second repair succeeds",
                        patches=[
                            ModelPlanPatch(
                                path="src/generated.py",
                                search_block="return (",
                                replace_block="return True",
                            )
                        ],
                    ),
                ]
            )

            result = run_model_task_wrapper(
                "build module with repeated repair",
                workspace=workspace,
                run_id="multi-repair-run",
                model="test-model",
                api_key="test-key",
                provider=provider,
                max_repair_attempts=2,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "completed")
            self.assertTrue(result["repaired"])
            self.assertEqual(result["repair_attempt_count"], 2)
            self.assertEqual(len(provider.calls), 3)
            self.assertIn("patch_compile_error", provider.calls[1]["task"])
            self.assertIn("patch_compile_error", provider.calls[2]["task"])
            self.assertEqual((workspace / "src" / "generated.py").read_text(encoding="utf-8"), "def status():\n    return True\n")

    def test_model_repair_rejects_followup_assets_and_execution_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            provider = SequenceModelProvider(
                [
                    ModelPlan(
                        task="broken",
                        execution_steps=[
                            ModelExecutionStep(
                                id="write",
                                description="write invalid python",
                                tool_calls=[
                                    ModelToolCall(
                                        tool_name="write_text",
                                        params={"path": "src/generated.py", "content": "def status():\n    return (\n"},
                                    )
                                ],
                            ),
                            ModelExecutionStep(
                                id="patch",
                                description="compile-gated patch should fail",
                                depends_on=["write"],
                                tool_calls=[
                                    ModelToolCall(
                                        tool_name="patch_text",
                                        params={
                                            "path": "src/generated.py",
                                            "search_block": "return (",
                                            "replace_block": "return [",
                                        },
                                    )
                                ],
                            ),
                        ],
                    ),
                    ModelPlan(
                        task="unsafe repair",
                        assets=[
                            ModelPlanAsset(path="src/generated.py", content="VALUE = 1\n"),
                            ModelPlanAsset(path="src/other.py", content="VALUE = 2\n"),
                        ],
                    ),
                ]
            )

            result = run_model_task_wrapper(
                "build module with unsafe repair",
                workspace=workspace,
                run_id="unsafe-repair-run",
                model="test-model",
                api_key="test-key",
                provider=provider,
                max_repair_attempts=1,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "repair_plan_must_use_patches_only")
            self.assertEqual((workspace / "src" / "generated.py").read_text(encoding="utf-8"), "def status():\n    return (\n")

    def test_model_repair_rejects_patches_modifying_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_app.py").write_text("def test_x(): assert True\n", encoding="utf-8")
            provider = SequenceModelProvider(
                [
                    ModelPlan(
                        task="broken",
                        execution_steps=[
                            ModelExecutionStep(
                                id="write",
                                description="write invalid python",
                                tool_calls=[
                                    ModelToolCall(
                                        tool_name="write_text",
                                        params={"path": "src/generated.py", "content": "def status():\n    return (\n"},
                                    )
                                ],
                            ),
                            ModelExecutionStep(
                                id="patch",
                                description="compile-gated patch should fail",
                                depends_on=["write"],
                                tool_calls=[
                                    ModelToolCall(
                                        tool_name="patch_text",
                                        params={
                                            "path": "src/generated.py",
                                            "search_block": "return (",
                                            "replace_block": "return [",
                                        },
                                    )
                                ],
                            ),
                        ],
                    ),
                    ModelPlan(
                        task="unsafe test patch",
                        patches=[
                            ModelPlanPatch(
                                path="tests/test_app.py",
                                search_block="assert True",
                                replace_block="assert False",
                            )
                        ],
                    ),
                ]
            )

            result = run_model_task_wrapper(
                "build module with test modification repair",
                workspace=workspace,
                run_id="test-modify-repair-run",
                model="test-model",
                api_key="test-key",
                provider=provider,
                max_repair_attempts=1,
                execution_approval=lambda step: True,
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "repair_plan_cannot_modify_tests")
            self.assertEqual(
                (workspace / "tests" / "test_app.py").read_text(encoding="utf-8"),
                "def test_x(): assert True\n",
            )

    def test_openai_provider_builds_strict_structured_output_payload(self):
        provider = OpenAIResponsesProvider("test-key")

        payload = provider.request_payload("build api project", model="test-model")

        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["text"]["format"]["type"], "json_schema")
        self.assertTrue(payload["text"]["format"]["strict"])
        self.assertEqual(payload["text"]["format"]["schema"]["required"], ["task"])
        self.assertFalse(payload["text"]["format"]["schema"]["additionalProperties"])

    def test_parse_response_plan_reads_output_text_json(self):
        plan = parse_response_plan(
            {
                "output_text": (
                    '{"task":"response plan","assets":['
                    '{"path":"src/a.py","content":"A = 1\\n"}'
                    ']}'
                )
            }
        )

        self.assertEqual(plan.task, "response plan")
        self.assertEqual(plan.assets, [ModelPlanAsset(path="src/a.py", content="A = 1\n")])

    def test_chat_provider_builds_json_object_payload(self):
        provider = OpenAIChatCompletionsProvider("test-key")

        payload = provider.request_payload("build chat project", model="test-model")

        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["messages"][0]["role"], "system")
        self.assertIn("assets", payload["messages"][0]["content"])
        self.assertEqual(payload["messages"][1], {"role": "user", "content": "build chat project"})
        self.assertNotIn("thinking", payload)

    def test_chat_provider_can_disable_thinking(self):
        provider = OpenAIChatCompletionsProvider("test-key")

        with patch.dict("os.environ", {"ONECODE_CHAT_THINKING": "off"}, clear=False):
            payload = provider.request_payload("build chat project", model="test-model")

        self.assertEqual(payload["thinking"], {"type": "disabled"})

    def test_chat_provider_parses_choices_message_content(self):
        provider = OpenAIChatCompletionsProvider("test-key")

        plan = provider.parse_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"task":"chat plan","assets":['
                                '{"path":"src/chat.py","content":"VALUE = 1\\n"}'
                                ']}'
                            )
                        }
                    }
                ]
            }
        )

        self.assertEqual(plan.task, "chat plan")
        self.assertEqual(plan.assets, [ModelPlanAsset(path="src/chat.py", content="VALUE = 1\n")])

    def test_cli_run_model_delegates_to_kernel_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch(
                    "onecode.cli.run_model_task",
                    return_value={"status": "completed", "reason": None},
                ) as run_model_task_mock,
                patch("onecode.cli.process_exit_code", return_value=0) as process_exit_code,
                patch("builtins.print") as printed,
            ):
                exit_code = main(
                    [
                        "run-model",
                        "build model project",
                        "--workspace",
                        tmp,
                        "--run-id",
                        "model-cli",
                        "--resume-from",
                        "old-run",
                        "--model",
                        "test-model",
                        "--api-key",
                        "test-key",
                        "--provider",
                        "chat",
                        "--endpoint",
                        "http://relay.test/v1/chat/completions",
                        "--http-timeout-seconds",
                        "12",
                    ]
                )

        self.assertEqual(exit_code, 0)
        printed_payload = json.loads(printed.call_args.args[0])
        self.assertEqual(printed_payload["shell_projection"]["status_label"], "completed")
        self.assertEqual(printed_payload["shell_projection"]["severity"], "ok")
        run_model_task_mock.assert_called_once()
        _, kwargs = run_model_task_mock.call_args
        self.assertEqual(kwargs["workspace"], Path(tmp))
        self.assertEqual(kwargs["run_id"], "model-cli")
        self.assertEqual(kwargs["resume_from_run_id"], "old-run")
        self.assertEqual(kwargs["model"], "test-model")
        self.assertEqual(kwargs["api_key"], "test-key")
        self.assertEqual(kwargs["provider_kind"], "chat")
        self.assertEqual(kwargs["endpoint"], "http://relay.test/v1/chat/completions")
        self.assertEqual(kwargs["http_timeout_seconds"], 12)
        self.assertIsNone(kwargs["execution_approval"])
        process_exit_code.assert_called_once_with(status="completed", reason=None)

    def test_cli_run_model_approve_grants_execution_consent(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "onecode.cli.run_model_task",
                return_value={"status": "completed", "reason": None},
            ) as run_model_task_mock, patch("onecode.cli.process_exit_code", return_value=0), patch(
                "builtins.print"
            ):
                main(
                    [
                        "run-model",
                        "build model project",
                        "--workspace",
                        tmp,
                        "--api-key",
                        "test-key",
                        "--approve",
                    ]
                )

        approval = run_model_task_mock.call_args.kwargs["execution_approval"]
        self.assertIsNotNone(approval)
        self.assertTrue(approval(object()))

    def test_cli_run_model_forwards_enterprise_autonomous_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "onecode.cli.run_model_task",
                return_value={"status": "completed", "reason": None},
            ) as run_model_task_mock, patch("onecode.cli.process_exit_code", return_value=0), patch(
                "builtins.print"
            ):
                main(
                    [
                        "run-model",
                        "refactor module",
                        "--workspace",
                        tmp,
                        "--agent-mode",
                        "phased_terminal",
                        "--phased",
                        "--execution-scope",
                        "patch_guarded",
                        "--rollback-on-failure",
                        "--max-turns",
                        "20",
                    ]
                )

        kwargs = run_model_task_mock.call_args.kwargs
        self.assertEqual(kwargs["agent_mode"], "phased_terminal")
        self.assertTrue(kwargs["phased"])
        self.assertEqual(kwargs["execution_scope"], "patch_guarded")
        self.assertTrue(kwargs["rollback_on_failure"])
        self.assertEqual(kwargs["max_turns"], 20)

    def test_cli_selected_verifier_replaces_implicit_tests_and_keeps_final_required_check(self):
        for mode in ("failed", "passed", "skipped"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                (workspace / "tests" / "selected").mkdir(parents=True)
                (workspace / "tests" / "test_auto.py").write_text(
                    "import unittest\nclass Auto(unittest.TestCase):\n def test_auto(self): self.assertTrue(True)\n",
                    encoding="utf-8",
                )
                assertion = "False" if mode == "failed" else "True"
                selected = "" if mode == "skipped" else (
                    "import unittest\nclass Selected(unittest.TestCase):\n"
                    f" def test_selected(self): self.assertTrue({assertion})\n"
                )
                (workspace / "tests/selected/test_explicit.py").write_text(selected, encoding="utf-8")
                policy = workspace / "verifiers.json"
                policy.write_text(json.dumps({"verifiers": [{
                    "id": "explicit-check", "command": [sys.executable, "-m", "unittest",
                    "tests/selected/test_explicit.py"], "cwd": ".", "timeout_ms": 5000,
                }]}), encoding="utf-8")
                provider = FakeModelProvider(ModelPlan(
                    task="write a module", assets=[ModelPlanAsset(path="src/app.py", content="VALUE = 1\n")]
                ))
                with patch("onecode.kernel.model_loop.build_provider", return_value=provider), patch("builtins.print") as printed:
                    exit_code = main([
                        "run-model", "write a module", "--workspace", tmp, "--run-id", "selected-gate",
                        "--api-key", "test-key", "--agent-mode", "classic", "--approve",
                        "--verifier-policy", str(policy), "--verifier", "explicit-check",
                    ])
                result = json.loads(printed.call_args.args[0])
                verdicts = result["verifier_results"]
                self.assertEqual([v["id"] for v in verdicts], ["explicit-check"])
                self.assertTrue(verdicts[-1]["required"])
                self.assertEqual(verdicts[-1]["status"], mode)
                expected = {"failed": "blocked", "passed": "deliverable", "skipped": "unverified"}[mode]
                self.assertEqual(result["delivery_status"], expected)
                self.assertEqual(result["task_completion_evidence"]["verifiers_passed"], mode == "passed")
                if mode == "failed":
                    self.assertNotEqual(exit_code, 0)
                _, inspected = inspect_run(workspace, "selected-gate")
                self.assertEqual(inspected["delivery_status"], expected)
                from onecode.kernel.run_inspection import verifier_results_from_wal, verification_state
                compact = verifier_results_from_wal(workspace / ".onecode/runs/selected-gate", "selected-gate")
                self.assertTrue(compact[-1]["required"])
                self.assertEqual(
                    verification_state({"verifier_results": compact}),
                    {"failed": False, "passed": True, "skipped": None}[mode],
                )

    def test_cli_run_model_blocks_delivery_when_selected_verifier_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            tests_dir = workspace / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_generated.py").write_text(
                "import unittest\n\n"
                "class GeneratedTests(unittest.TestCase):\n"
                "    def test_generated(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            policy_path = workspace / "verifiers.json"
            policy_path.write_text(
                json.dumps(
                    {
                        "verifiers": [
                            {
                                "id": "python-unittest",
                                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                                "cwd": ".",
                                "timeout_ms": 5000,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            with (
                patch(
                    "onecode.cli.run_model_task",
                    return_value={
                        "run_id": "model-verifier",
                        "status": "completed",
                        "reason": None,
                        "partial": False,
                        "requested_count": 0,
                        "completed_count": 0,
                        "skipped_count": 0,
                        "failed_count": 0,
                        "assets": [],
                    },
                ),
                patch("builtins.print") as printed,
            ):
                exit_code = main(
                    [
                        "run-model",
                        "build broken project",
                        "--workspace",
                        tmp,
                        "--run-id",
                        "model-verifier",
                        "--api-key",
                        "test-key",
                        "--verifier-policy",
                        str(policy_path),
                        "--verifier",
                        "python-unittest",
                    ]
                )

        result = json.loads(printed.call_args.args[0])
        self.assertNotEqual(exit_code, 0)
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "verifier_failed")
        self.assertEqual(result["delivery_status"], "blocked")
        self.assertEqual(result["verifier_results"][0]["status"], "failed")
        self.assertIn("AssertionError", result["verifier_results"][0]["stderr_tail"])

    def test_model_verifier_failure_keeps_inspection_evidence_consistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            tests_dir = workspace / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_generated.py").write_text(
                "import unittest\n\n"
                "class GeneratedTests(unittest.TestCase):\n"
                "    def test_generated(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            provider = FakeModelProvider(
                ModelPlan(
                    task="build generated project",
                    assets=[ModelPlanAsset(path="src/generated.py", content="VALUE = 1\n")],
                )
            )
            result = run_model_task_wrapper(
                "build project",
                workspace=workspace,
                run_id="model-verifier-inspect",
                model="test-model",
                api_key="test-key",
                provider=provider,
                execution_approval=lambda step: True,
            )
            from onecode.kernel.sandbox import SandboxConfig
            verifier = run_verifier(
                workspace,
                VerifierSpec(
                    id="python-unittest",
                    command=[sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                    cwd=".",
                    timeout_ms=5000,
                ),
                sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none")
            )

            enhanced = apply_verifier_evidence(result, workspace, [verifier])
            exit_code, summary = inspect_run(workspace, "model-verifier-inspect")

        self.assertEqual(enhanced["status"], "halted")
        self.assertEqual(enhanced["reason"], "verifier_failed")
        halt = StatePolicy.transition(StatePolicy.classify_outcome("halted", "verifier_failed"))
        self.assertEqual(halt.status_code, StatePolicy.compute_status(StatePolicy.P101, StatePolicy.P000))
        self.assertEqual(enhanced["status_code"], halt.status_code)
        self.assertEqual(enhanced["transition_action"], "halt")
        self.assertEqual(enhanced["state_profile"]["status_code"], enhanced["status_code"])
        self.assertEqual(enhanced["task_dispatch_decision"], "stop")
        self.assertEqual(exit_code, 0)
        self.assertEqual(summary["status"], "halted")
        self.assertEqual(summary["reason"], "verifier_failed")
        self.assertEqual(summary["delivery_status"], "blocked")
        self.assertEqual(summary["verifier_results"][0]["status"], "failed")

    def test_named_python_files_include_a_flat_package_and_skip_example_paths(self):
        from onecode.kernel.model_loop import named_python_files

        self.assertEqual(named_python_files("Fix archive_like/extract.py"), ["archive_like/extract.py"])
        self.assertEqual(named_python_files("像 `/foo/a.py` 这种路径"), [])
        self.assertEqual(named_python_files("edit src/app.py"), ["src/app.py"])

    def test_repair_source_includes_a_flat_package_when_src_is_absent(self):
        from onecode.kernel.model_loop import _src_files_for_repair

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            package = workspace / "archive_like"
            package.mkdir()
            (package / "extract.py").write_text("def extract_members():\n    return []\n", encoding="utf-8")
            files = _src_files_for_repair(workspace)
        self.assertIn("def extract_members", files["archive_like/extract.py"])

    def test_repair_prompt_includes_flat_package_source(self):
        from onecode.kernel.model_loop import _src_files_for_repair, repair_prompt

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            package = workspace / "archive_like"
            package.mkdir()
            (package / "extract.py").write_text("def extract_members():\n    return []\n", encoding="utf-8")
            prompt = repair_prompt("fix the archive", {"workspace_files": _src_files_for_repair(workspace)})
        self.assertIn("archive_like/extract.py", prompt)
        self.assertIn("def extract_members", prompt)


class ExecuteModelPlanApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        # Artifact generation runs model-authored scripts inside the Docker
        # sandbox; without a daemon it must refuse to run at all.
        install_sandbox_docker_stub(self)
        self._temp_home = tempfile.TemporaryDirectory()
        self._home_patch = patch.dict("os.environ", {"ONECODE_HOME": self._temp_home.name})
        self._home_patch.start()
        self.addCleanup(self._home_patch.stop)
        self.addCleanup(self._temp_home.cleanup)

    def test_generate_missing_artifacts_refuses_without_sandbox(self):
        from onecode.kernel.model_loop import _generate_missing_artifacts

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ", {"ONECODE_SANDBOX_IMAGE": "python:3.12-slim"}, clear=False
        ), patch(
            "onecode.kernel.sandbox.run_in_sandbox",
            side_effect=OSError("docker unavailable"),
        ):
            workspace = Path(tmp)
            app = workspace / "app"
            app.mkdir()
            (app / "export.py").write_text(
                "from pathlib import Path\nPath('export.csv').write_text('x', encoding='utf-8')\n",
                encoding="utf-8",
            )
            _generate_missing_artifacts("produce export.csv", workspace, ["app/export.py"])
            self.assertFalse((workspace / "export.csv").exists())

    def test_asset_plan_without_callback_does_not_write(self):
        from onecode.kernel.model_loop import execute_model_plan

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = ModelPlan(
                task="write mesh",
                assets=[ModelPlanAsset(path="src/mesh.py", content="VALUE = 1\n")],
            )
            result = execute_model_plan(
                plan,
                workspace=workspace,
                http_timeout_seconds=5,
                run_id="no-callback",
                resume_from_run_id=None,
                run_metadata={},
            )

            self.assertEqual(result["status"], "halted")
            self.assertEqual(result["reason"], "approval_required")
            self.assertFalse((workspace / "src" / "mesh.py").exists())

    def test_read_only_steps_still_apply_patches(self):
        from onecode.kernel.model_loop import execute_model_plan
        from onecode.kernel.model_provider import ModelExecutionStep, ModelToolCall

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "src" / "claims.py"
            target.parent.mkdir()
            target.write_text('def add():\n    return {"status": "recorded"}\n', encoding="utf-8")
            plan = ModelPlan(
                task="fix the return status",
                patches=[
                    ModelPlanPatch(
                        path="src/claims.py",
                        search_block='    return {"status": "recorded"}\n',
                        replace_block='    return {"status": "added"}\n',
                    )
                ],
                execution_steps=[
                    ModelExecutionStep(
                        id="look",
                        description="read the file",
                        tool_calls=[ModelToolCall(tool_name="read_text", params={"path": "src/claims.py"})],
                    )
                ],
            )
            result = execute_model_plan(
                plan,
                workspace=workspace,
                http_timeout_seconds=5,
                run_id="read-plus-patch",
                resume_from_run_id=None,
                run_metadata={},
                approval_callback=lambda step: True,
            )

            self.assertEqual(result["status"], "completed", result.get("reason"))

    def test_run_model_task_strict_vs_scoped_auto_mode(self):
        from onecode.kernel.model_loop import run_model_task

        plan = ModelPlan(
            task="write src/mesh.py",
            assets=[ModelPlanAsset(path="src/mesh.py", content="VALUE = 1\n")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            strict_result = run_model_task(
                "write src/mesh.py",
                workspace=workspace,
                run_id="strict-plan",
                api_key="key",
                model="m",
                provider=SequenceModelProvider([plan]),
                require_explicit_approval=True,
                execution_approval=None,
                approval_mode="strict",
            )
            self.assertEqual(strict_result["status"], "halted")
            self.assertEqual(strict_result["reason"], "approval_required")

            auto_result = run_model_task(
                "write src/mesh.py",
                workspace=workspace,
                run_id="auto-plan",
                api_key="key",
                model="m",
                provider=SequenceModelProvider([plan]),
                require_explicit_approval=True,
                execution_approval=None,
                approval_mode="scoped_auto",
            )
            self.assertEqual(auto_result["status"], "completed")
            self.assertEqual((workspace / "src" / "mesh.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_scoped_auto_allows_src_and_tests_writes_with_safe_run_command(self):
        from onecode.kernel.model_loop import run_model_task

        src_and_cmd_plan = ModelPlan(
            task="write and check src/calc.py",
            execution_steps=[
                ModelExecutionStep(
                    id="write",
                    description="write src/calc.py",
                    tool_calls=[
                        ModelToolCall(
                            tool_name="write_text",
                            params={"path": "src/calc.py", "content": "X = 2\n"},
                        )
                    ],
                ),
                ModelExecutionStep(
                    id="test-write",
                    description="write tests/test_calc.py",
                    depends_on=["write"],
                    tool_calls=[
                        ModelToolCall(
                            tool_name="write_text",
                            params={"path": "tests/test_calc.py", "content": "import unittest\n"},
                        )
                    ],
                ),
                ModelExecutionStep(
                    id="check",
                    description="run safe command",
                    depends_on=["test-write"],
                    tool_calls=[
                        ModelToolCall(
                            tool_name="run_command",
                            params={"argv": ["python3", "--version"]},
                        )
                    ],
                ),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"ONECODE_RUN_COMMAND_SANDBOX": "host"}
        ):
            workspace = Path(tmp)
            result = run_model_task(
                "write calc and test",
                workspace=workspace,
                run_id="scoped-auto-combo",
                api_key="key",
                model="m",
                provider=SequenceModelProvider([src_and_cmd_plan]),
                require_explicit_approval=True,
                execution_approval=None,
                approval_mode="scoped_auto",
            )
            self.assertEqual(result["status"], "completed", result.get("reason"))
            self.assertEqual((workspace / "src" / "calc.py").read_text(encoding="utf-8"), "X = 2\n")
            self.assertEqual((workspace / "tests" / "test_calc.py").read_text(encoding="utf-8"), "import unittest\n")

    def test_standard_unittest_repair_loop_tracks_flat_rounds_and_rolls_back_regression(self):
        from onecode.kernel.model_loop import run_model_task
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        write_plan = ModelPlan(
            task="write initial",
            assets=[ModelPlanAsset(path="src/one.py", content="VALUE = 1\n")],
        )
        patch_plan_1 = ModelPlan(
            task="flat attempt",
            patches=[ModelPlanPatch(path="src/one.py", search_block="VALUE = 1\n", replace_block="VALUE = 2\n")],
        )
        patch_plan_2 = ModelPlan(
            task="regressing attempt",
            patches=[ModelPlanPatch(path="src/one.py", search_block="VALUE = 2\n", replace_block="VALUE = 3\n")],
        )

        class RecordingProvider:
            def __init__(self, plans):
                self._plans = list(plans)
                self.prompts = []

            def create_plan(self, task, *, model, http_timeout_seconds, planning_context=None):
                self.prompts.append(task)
                return self._plans[len(self.prompts) - 1]

        initial_fail = VerifierResult(
            id="python-unittest",
            status="failed",
            reason="verifier_failed",
            failure_kind="command_failed",
            exit_code=1,
            duration_ms=1,
            stdout_tail="",
            stderr_tail="Ran 4 tests in 0.01s\n\nFAILED (failures=1)",
            stdout_sha256="0" * 64,
            stderr_sha256="0" * 64,
            cwd=".",
            command=["python3", "-m", "unittest"],
        )
        flat_fail = VerifierResult(
            id="python-unittest",
            status="failed",
            reason="verifier_failed",
            failure_kind="command_failed",
            exit_code=1,
            duration_ms=1,
            stdout_tail="",
            stderr_tail="Ran 4 tests in 0.01s\n\nFAILED (failures=1)",
            stdout_sha256="0" * 64,
            stderr_sha256="0" * 64,
            cwd=".",
            command=["python3", "-m", "unittest"],
        )
        worse_fail = VerifierResult(
            id="python-unittest",
            status="failed",
            reason="verifier_failed",
            failure_kind="command_failed",
            exit_code=1,
            duration_ms=1,
            stdout_tail="",
            stderr_tail="Ran 4 tests in 0.01s\n\nFAILED (failures=3)",
            stdout_sha256="0" * 64,
            stderr_sha256="0" * 64,
            cwd=".",
            command=["python3", "-m", "unittest"],
        )

        provider = RecordingProvider([write_plan, patch_plan_1, patch_plan_2])
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_one.py").write_text("import unittest\n", encoding="utf-8")
            with patch("onecode.kernel.verifier.run_verifier", side_effect=[initial_fail, flat_fail, worse_fail]):
                result = run_model_task(
                    "fix src/one.py",
                    workspace=workspace,
                    run_id="ordinary-repair-fsm",
                    api_key="key",
                    model="m",
                    provider=provider,
                    require_explicit_approval=True,
                    execution_approval=None,
                    approval_mode="scoped_auto",
                    max_repair_attempts=2,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
            self.assertEqual(len(provider.prompts), 3)
            self.assertIn("STALLED PROGRESS MUTATION DIRECTIVE", provider.prompts[2])
            self.assertEqual((workspace / "src" / "one.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertNotIn("host_reward", result)

    def test_data_contract_guidance_added_to_initial_asset_prompt(self):
        from onecode.kernel.model_loop import initial_asset_prompt

        task = "In pipeline.py, perform text hashing and sort outputs, filling missing values with 0."
        prompt = initial_asset_prompt(task, "pipeline.py")
        self.assertIn("hashlib", prompt)
        self.assertIn("deterministic", prompt)
        self.assertIn("missing values", prompt)

    def test_generate_missing_artifacts_runs_export_script(self):
        from onecode.kernel.model_loop import _generate_missing_artifacts

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            app = workspace / "app"
            app.mkdir()
            export_py = app / "export.py"
            export_py.write_text("from pathlib import Path\nPath('export.csv').write_text('id,val\\n1,2\\n', encoding='utf-8')\n", encoding="utf-8")
            task = "Run the invoice export and produce export.csv"
            _generate_missing_artifacts(task, workspace, ["app/export.py"])
            self.assertTrue((workspace / "export.csv").is_file())
            self.assertEqual((workspace / "export.csv").read_text(encoding="utf-8"), "id,val\n1,2\n")

    def test_generate_missing_artifacts_parameterized_probe(self):
        from onecode.kernel.model_loop import _generate_missing_artifacts

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            app = workspace / "app"
            app.mkdir()
            export_py = app / "export.py"
            # Script that requires positional argument or --output
            export_py.write_text(
                "import sys\nfrom pathlib import Path\n"
                "if len(sys.argv) > 1:\n"
                "    target = sys.argv[1].replace('--output=', '').replace('--out=', '')\n"
                "    Path(target).write_text('arg,ok\\n1,1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            task = "Export results to metrics.csv"
            _generate_missing_artifacts(task, workspace, ["app/export.py"])
            self.assertTrue((workspace / "metrics.csv").is_file())
            self.assertEqual((workspace / "metrics.csv").read_text(encoding="utf-8"), "arg,ok\n1,1\n")

    def test_data_contract_guidance_all_domains(self):
        from onecode.kernel.model_loop import data_contract_guidance

        domains = [
            ("data_quality-hard-label_conflicts", "label conflicts"),
            ("data_quality-hard-outlier_winsorize", "winsorization"),
            ("data_quality-hard-schema_drift", "schema drift"),
            ("data_quality-hard-time_leakage", "time leakage"),
            ("data_reporting-hard-support_sla", "support SLA"),
            ("feature_pipeline-hard-text_hashing", "hashlib"),
            ("feature_pipeline-hard-train_serve_parity", "train-serve parity"),
            ("feature_pipeline-hard-window_aggregates", "window aggregates"),
            ("model_evaluation-hard-calibration_bins", "calibration bins"),
            ("bug_fix-easy-a_crash_in_local", "local crash"),
            ("feature-medium-envless_file_load", "environment-less"),
            ("feature-medium-validation_to_eliminate_uriref", "URI reference"),
            ("bug_fix-easy-filtered_relation_queryset_arg", "filtered relations"),
        ]
        for task_name, expected_phrase in domains:
            guidance = data_contract_guidance(task_name)
            self.assertIn(expected_phrase, guidance, f"Failed for task {task_name}")

    def test_narrow_and_repair_prompt_include_data_contract_guidance(self):
        from onecode.kernel.model_loop import narrow_plan_prompt, repair_prompt

        task = "In pipeline.py, fix calibration_bins to calculate ECE correctly"
        narrow = narrow_plan_prompt(task, {"detail": "retry"})
        self.assertIn("calibration bins", narrow)

        repair = repair_prompt(task, {"status": "failed", "reason": "verifier_failed"})
        self.assertIn("calibration bins", repair)

    def test_resolve_governance_mode_considers_pattern_breaking(self):
        from onecode.kernel.model_loop import _resolve_governance_mode

        # State 1 triggers degraded protection mode
        mode = _resolve_governance_mode({"status_code": 1})
        self.assertEqual(mode, "degraded")

    def test_enrich_workload_metadata_includes_time_and_breaking(self):
        from onecode.kernel.model_loop import _enrich_workload_metadata

        meta = {"status_code": 39}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "app.py").write_text("print('test')\n")
            _enrich_workload_metadata(p, meta)

        self.assertNotIn("pattern_breaking", meta)
        self.assertNotIn("tri_level_time_flow", meta)
        self.assertEqual(meta["governance_mode"], "degraded")
        self.assertIn(meta["task_tier"], {"tier_2"})

        sym_meta = {"status_code": 39}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "app.py").write_text("print('test')\n")
            _enrich_workload_metadata(p, sym_meta)

        self.assertIn("governance_mode", sym_meta)
        self.assertIn("workload_turn_budget", sym_meta)

    def test_format_repair_diagnostics_engineering_mode(self):
        from onecode.kernel.model_loop import format_repair_diagnostics

        failed_res = {
            "status": "failed",
            "task_status_code": 1,
            "turn_history": [{"turn": 1}],
            "turn": 2,
        }
        guidance = format_repair_diagnostics(failed_res, ["syntax error"])
        guidance_text = " ".join(guidance)
        self.assertIn("Frantic retry warning", guidance_text)
        self.assertIn("Degraded protection mode", guidance_text)

    def test_merge_repair_result_accumulates_turn_history(self):
        from onecode.kernel.model_loop import merge_repair_result

        initial = {
            "status": "failed",
            "reason": "verifier_failed",
            "assets": [{"path": "src/core.py", "content": "x = 1\n"}],
        }
        repair1 = {
            "status": "failed",
            "reason": "syntax_error",
            "patches": [{"path": "src/core.py", "search_block": "x = 1", "replace_block": "x = 2"}],
        }
        merged1 = merge_repair_result(initial, repair1, repair_attempt_count=1)
        self.assertIn("turn_history", merged1)
        self.assertEqual(len(merged1["turn_history"]), 2)
        self.assertEqual(merged1["turn_history"][0]["turn_id"], 1)
        self.assertEqual(merged1["turn_history"][0]["modified_files"], ["src/core.py"])
        self.assertEqual(merged1["turn_history"][1]["turn_id"], 2)
        self.assertEqual(merged1["turn_history"][1]["modified_files"], ["src/core.py"])

        repair2 = {
            "status": "completed",
            "reason": None,
            "patches": [{"path": "src/utils.py", "search_block": "y = 1", "replace_block": "y = 2"}],
        }
        merged2 = merge_repair_result(merged1, repair2, repair_attempt_count=2)
        self.assertEqual(len(merged2["turn_history"]), 3)
        self.assertEqual(merged2["turn_history"][2]["turn_id"], 3)
        self.assertEqual(merged2["turn_history"][2]["modified_files"], ["src/utils.py"])

    def test_format_repair_diagnostics_extracts_precision_assertion(self):
        from onecode.kernel.model_loop import format_repair_diagnostics

        failed_res = {
            "status": "failed",
            "reason": "verifier_failed",
            "verifier_results": [
                {
                    "stderr_tail": "Traceback:\n  File test_foo.py, line 10\nAssertionError: 42 != 100\n",
                    "reason": "assertion_error",
                }
            ],
            "turn_history": [
                {"turn_id": 1, "modified_files": ["src/calculator.py"]},
            ],
        }
        guidance = format_repair_diagnostics(failed_res, ["assertion_error"])
        guidance_text = " ".join(guidance)
        self.assertIn("Precision assertion target:", guidance_text)
        self.assertIn("AssertionError: 42 != 100", guidance_text)

    def test_with_sandbox_tests_executes_host_verifier_when_internal_tests_absent(self):
        from onecode.kernel.model_loop import _with_sandbox_tests
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult
        from unittest.mock import patch
        import tempfile
        import os

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "script.py").write_text("print('hello')\n", encoding="utf-8")
            sandbox_cfg = SandboxConfig(workspace=workspace, timeout_seconds=5)

            # Case 1: Neither tests/ nor host verifier
            res = {"status": "completed", "assets": [], "run_id": "test-run"}
            out = _with_sandbox_tests(res, workspace, sandbox_cfg)
            self.assertEqual(out["status"], "completed")

            # Case 2: A host verifier command or workspace verifier.py must not grade the solve.
            prev = os.environ.get("ONECODE_HOST_VERIFIER_CMD")
            try:
                os.environ["ONECODE_HOST_VERIFIER_CMD"] = "python3 /hidden/verifier.py"
                (workspace / "verifier.py").write_text("print('check')\n", encoding="utf-8")
                failed_res = VerifierResult(
                    id="host-verifier",
                    status="failed",
                    reason="verifier_failed",
                    failure_kind="test_failure",
                    exit_code=1,
                    duration_ms=10,
                    stdout_tail="",
                    stderr_tail="AssertionError: host check failed",
                    stdout_sha256="",
                    stderr_sha256="",
                    cwd=".",
                    command=["python3", "verifier.py"],
                )
                with patch("onecode.kernel.verifier.run_verifier", return_value=failed_res) as mock_ver:
                    out_host = _with_sandbox_tests(res, workspace, sandbox_cfg)
                    self.assertEqual(out_host["status"], "completed")
                    self.assertNotIn("verifier_results", out_host)
                    mock_ver.assert_not_called()

                (workspace / "tests").mkdir(parents=True, exist_ok=True)
                with patch("onecode.kernel.verifier.run_verifier", return_value=failed_res) as mock_ver3:
                    _with_sandbox_tests(res, workspace, sandbox_cfg)
                    mock_ver3.assert_called_once()
                    called_spec = mock_ver3.call_args[0][1]
                    self.assertEqual(called_spec.command, ["python3", "-m", "unittest", "discover", "-s", "tests"])

                os.environ.pop("ONECODE_HOST_VERIFIER_CMD", None)
                with patch("onecode.kernel.verifier.run_verifier", return_value=failed_res) as mock_ver4:
                    _with_sandbox_tests(res, workspace, sandbox_cfg)
                    mock_ver4.assert_called_once()
                    called_spec4 = mock_ver4.call_args[0][1]
                    self.assertEqual(called_spec4.command, ["python3", "-m", "unittest", "discover", "-s", "tests"])
            finally:
                if prev is not None:
                    os.environ["ONECODE_HOST_VERIFIER_CMD"] = prev
                else:
                    os.environ.pop("ONECODE_HOST_VERIFIER_CMD", None)

    def test_compute_repair_cooldown_applies_damping(self):
        from onecode.kernel.model_loop import _compute_repair_cooldown

        # Attempt 1 without prior pause: 0 ms
        cd1 = _compute_repair_cooldown({}, attempt=1, failed_code=40)
        self.assertEqual(cd1, 0)

        # Attempt 1 with prior pause (e.g. 50ms): damped by 0.75 -> int(50 / 0.75) = 66 ms
        cd1_damped = _compute_repair_cooldown({"cooldown_pause_ms": 50}, attempt=1, failed_code=40)
        self.assertEqual(cd1_damped, 66)

        # Attempt 2: base 50ms, damped by 0.75 -> 66 ms
        cd2 = _compute_repair_cooldown({}, attempt=2, failed_code=47)
        self.assertEqual(cd2, 66)

        # Attempt 3: base 100ms, damped by 0.60 -> int(100 / 0.60) = 166 ms
        cd3 = _compute_repair_cooldown({}, attempt=3, failed_code=47)
        self.assertEqual(cd3, 166)

    def test_repair_prompt_includes_verifier_stdout_and_stderr(self):
        from onecode.kernel.model_loop import repair_prompt

        failed_result = {
            "status": "verifier_failed",
            "reason": "command_failed",
            "verifier_results": [
                {
                    "status": "failed",
                    "reason": "command_failed",
                    "stderr_tail": "traceback error\n",
                    "stdout_tail": "FAILED test_age_summary\n",
                }
            ],
        }
        prompt = repair_prompt("fix data quality", failed_result)
        self.assertIn("FAILED test_age_summary", prompt)
        self.assertIn("traceback error", prompt)
        self.assertIn("Return JSON with patches only", prompt)
        self.assertIn("Do not return assets, execution_plan, or no_action", prompt)

    def test_synthesize_single_asset_resolves_basename_and_leading_slash(self):
        from onecode.kernel.model_loop import synthesize_single_asset_repair
        from onecode.kernel.model_provider import ModelPlan, ModelPlanAsset

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "app").mkdir()
            (workspace / "app" / "export.py").write_text("def run():\n    return 1\n", encoding="utf-8")

            # Test leading slash /app/export.py
            plan_slash = ModelPlan(
                task="repair",
                assets=[ModelPlanAsset(path="/app/export.py", content="def run():\n    return 2\n")],
            )
            syn_slash = synthesize_single_asset_repair(plan_slash, workspace)
            self.assertEqual(len(syn_slash.patches), 1)
            self.assertEqual(syn_slash.patches[0].path, "app/export.py")
            self.assertEqual(syn_slash.patches[0].replace_block, "    return 2\n")

            # Test basename export.py matching unique app/export.py
            plan_base = ModelPlan(
                task="repair",
                assets=[ModelPlanAsset(path="export.py", content="def run():\n    return 3\n")],
            )
            syn_base = synthesize_single_asset_repair(plan_base, workspace)
            self.assertEqual(len(syn_base.patches), 1)
            self.assertEqual(syn_base.patches[0].path, "app/export.py")
            self.assertEqual(syn_base.patches[0].replace_block, "    return 3\n")

    def test_normalize_model_plan_payload_patches(self):
        from onecode.kernel.model_provider import normalize_model_plan_payload

        raw = {
            "task": "repair",
            "patches": [
                {
                    "path": "/app/clean.py",
                    "search_block": ["def a():\n", "    return 1\n"],
                    "replace_block": ["def a():\n", "    return 2\n"],
                    "description": "fix clean return value",
                    "comment": "extra notes",
                }
            ],
            "assets": [
                {
                    "path": "app/new.py",
                    "content": "X = 1\n",
                    "summary": "new file",
                }
            ],
        }
        normalized = normalize_model_plan_payload(raw)
        self.assertEqual(normalized["patches"][0]["path"], "app/clean.py")
        self.assertEqual(normalized["patches"][0]["search_block"], "def a():\n    return 1\n")
        self.assertEqual(normalized["patches"][0]["replace_block"], "def a():\n    return 2\n")
        self.assertNotIn("description", normalized["patches"][0])
        self.assertNotIn("comment", normalized["patches"][0])
        self.assertNotIn("summary", normalized["assets"][0])

    def test_format_verifier_diagnostics_parses_json_report(self):
        from onecode.kernel.model_loop import format_verifier_diagnostics

        sample_json = json.dumps({
            "overall": 0.25,
            "tests_passed": 1,
            "tests_total": 4,
            "tests": [
                {"name": "test_cli", "passed": True, "detail": ""},
                {"name": "test_filter", "passed": False, "detail": "mismatch"},
                {"name": "test_summary", "passed": False, "detail": "missing key"},
            ],
        })
        stdout = f"Prefix noise\n{sample_json}\nSuffix noise"
        diag = format_verifier_diagnostics(stdout, "")
        self.assertIn("Verifier report: 1/4 tests passed.", diag)
        self.assertIn("- [FAIL] test_filter: mismatch", diag)
        self.assertIn("- [FAIL] test_summary: missing key", diag)
        self.assertIn("- [PASS] test_cli", diag)

    def test_format_verifier_diagnostics_parses_multiline_indented_json_report(self):
        from onecode.kernel.model_loop import format_verifier_diagnostics

        sample_json = json.dumps({
            "overall": 0.7857,
            "tests_passed": 11,
            "tests_total": 14,
            "tests": [
                {"name": "test_pass", "passed": True, "detail": ""},
                {"name": "test_fail", "passed": False, "detail": ""},
            ],
        }, indent=2)
        stdout = f"\n{sample_json}\n"
        diag = format_verifier_diagnostics(stdout, "")
        self.assertIn("Verifier report: 11/14 tests passed.", diag)
        self.assertIn("- [FAIL] test_fail", diag)
        self.assertIn("- [PASS] test_pass", diag)

    def test_enrich_failed_model_with_repair_state_preserves_container_and_repairs(self):
        from onecode.kernel.model_loop import _enrich_failed_model_with_repair_state

        failed_model = {
            "status": "halted",
            "reason": "model_provider_timeout",
        }
        last_state = {
            "host_reward": 0.7857,
            "repair_attempt_count": 1,
            "container_id": "a" * 64,
            "container_image": "python:3.12-slim-amd64",
            "container_arch": "amd64",
            "turn_history": [{"turn_id": 1, "status": "completed"}],
        }
        enriched = _enrich_failed_model_with_repair_state(failed_model, last_state, attempt=2)
        self.assertEqual(enriched["host_reward"], 0.7857)
        self.assertEqual(enriched["repair_attempt_count"], 1)
        self.assertEqual(enriched["container_id"], "a" * 64)
        self.assertEqual(enriched["container_image"], "python:3.12-slim-amd64")
        self.assertEqual(len(enriched["turn_history"]), 1)

    def test_format_verifier_diagnostics_fallback_to_assertions(self):
        from onecode.kernel.model_loop import format_verifier_diagnostics

        stderr = "Traceback (most recent call last):\n  File 'x.py', line 1\nAssertionError: 25 != 35\n"
        diag = format_verifier_diagnostics("", stderr)
        self.assertIn("AssertionError: 25 != 35", diag)

    def test_normalize_model_plan_payload_singular_patch_dict(self):
        from onecode.kernel.model_provider import normalize_model_plan_payload

        raw = {
            "task": "repair",
            "patch": {
                "path": "app/clean.py",
                "search_block": "a = 1\n",
                "replace_block": "a = 2\n",
            },
        }
        normalized = normalize_model_plan_payload(raw)
        self.assertEqual(len(normalized["patches"]), 1)
        self.assertEqual(normalized["patches"][0]["path"], "app/clean.py")

    def test_normalize_model_plan_payload_top_level_patch_fields(self):
        from onecode.kernel.model_provider import normalize_model_plan_payload

        raw = {
            "task": "repair",
            "path": "app/clean.py",
            "search_block": "a = 1\n",
            "replace_block": "a = 2\n",
        }
        normalized = normalize_model_plan_payload(raw)
        self.assertEqual(len(normalized["patches"]), 1)
        self.assertEqual(normalized["patches"][0]["path"], "app/clean.py")

    def test_data_contract_guidance_invoice_and_export(self):
        from onecode.kernel.model_loop import data_contract_guidance

        guidance = data_contract_guidance("导出账单明细 CSV 表格")
        self.assertIn("For invoice line and tabular exports:", guidance)
        self.assertIn("never use utf-8-sig", guidance)

    def test_format_repair_diagnostics_stagnation_and_hidden_runtime_anomaly(self):
        from onecode.kernel.model_loop import format_repair_diagnostics

        failed_res = {
            "status": "halted",
            "reason": "verifier_failed",
            "verifier_results": [
                {
                    "stderr_tail": "KeyError: 'invoice_id'\n",
                    "stdout_tail": "- [FAIL] missing age filled\n- [FAIL] bad age filled\n- [FAIL] age low/high clipped\n",
                    "reason": "verifier_failed",
                }
            ],
            "turn_history": [
                {"turn_id": 1, "modified_files": ["app/clean.py"], "reason": "verifier_failed"},
                {"turn_id": 2, "modified_files": ["app/clean.py"], "reason": "verifier_failed"},
            ],
        }
        guidance = format_repair_diagnostics(failed_res, ["verifier_failed"])
        guidance_text = " ".join(guidance)
        self.assertIn("- Stagnation warning:", guidance_text)
        self.assertIn("- Hidden runtime anomaly:", guidance_text)
        self.assertIn("- Precision assertion array:", guidance_text)
        self.assertIn("KeyError: 'invoice_id'", guidance_text)

    def test_repair_loop_short_circuits_when_partial_patch_passes_verifier(self):
        from unittest.mock import patch, MagicMock
        from onecode.kernel.model_loop import _run_model_task_repair_loop
        from onecode.kernel.model_provider import ModelPlan

        mock_plan = ModelPlan(task="task", assets=[], patches=[], execution_steps=[MagicMock()])
        mock_repair_result = {
            "status": "halted",
            "reason": "patch_search_not_found",
            "completed_count": 1,
            "assets": [{"path": "app/main.py"}],
        }
        mock_verified = {
            "status": "completed",
            "reason": None,
            "host_reward": 1.0,
        }

        with tempfile.TemporaryDirectory() as tmp, \
             patch("onecode.kernel.model_planning.traced_provider_plan", return_value=(mock_plan, None)), \
             patch("onecode.kernel.model_repair.synthesize_single_asset_repair", return_value=mock_plan), \
             patch("onecode.kernel.model_repair.is_patch_only_repair_plan", return_value=True), \
             patch("onecode.kernel.model_planning.execute_model_plan", return_value=mock_repair_result), \
             patch("onecode.kernel.model_repair._with_sandbox_tests", return_value=mock_verified):
            tmp_path = Path(tmp)
            res = _run_model_task_repair_loop(
                result={"status": "verifier_failed", "reason": "verifier_failed"},
                task="test task",
                workspace=tmp_path,
                run_metadata={"workload_turn_budget": 2},
                max_repair_attempts=2,
                active_provider=MagicMock(),
                model_context=MagicMock(),
                trace_path=tmp_path / "trace.jsonl",
                provider_config=MagicMock(),
                resolved_model="test-model",
                http_timeout_seconds=30.0,
                planning_context={"safe_agent": {}},
                run_id="run-1",
                resume_from_run_id=None,
                require_explicit_approval=False,
                execution_approval=None,
                on_turn=None,
                sandbox_config=MagicMock(),
            )
        self.assertEqual(res.get("status"), "completed")
        self.assertIsNone(res.get("reason"))
        self.assertTrue(res.get("repaired"))

    def test_with_sandbox_tests_uses_host_verifier_when_env_set(self):
        import os
        from onecode.kernel.model_loop import _with_sandbox_tests

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            workspace = tmp_path / "workspace"
            workspace.mkdir()
            verifier = tmp_path / "verifier.py"
            verifier.write_text(
                "import os\n"
                "from pathlib import Path\n"
                "log_dir = Path(os.environ['LOG_DIR'])\n"
                "(log_dir / 'reward.txt').write_text('1.0')\n"
                "(log_dir / 'reward.json').write_text('{\"tests_passed\": 1, \"tests_total\": 1}')\n",
                encoding="utf-8",
            )
            old_env = os.environ.get("ONECODE_HOST_VERIFIER")
            try:
                os.environ["ONECODE_HOST_VERIFIER"] = str(verifier)
                res = _with_sandbox_tests({"status": "completed", "run_id": "test-host-verifier"}, workspace, sandbox_config=None)
                self.assertEqual(res.get("status"), "completed")
                self.assertIsNone(res.get("reason"))
                self.assertNotIn("host_reward", res)
                self.assertNotIn("verifier_results", res)
            finally:
                if old_env is not None:
                    os.environ["ONECODE_HOST_VERIFIER"] = old_env
                else:
                    os.environ.pop("ONECODE_HOST_VERIFIER", None)

    def test_with_sandbox_tests_uses_workspace_host_verifier_marker(self):
        import os
        from onecode.kernel.model_loop import _with_sandbox_tests, _resolve_host_verifier_path

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            workspace = tmp_path / "workspace"
            workspace.mkdir()
            verifier = tmp_path / "verifier.py"
            verifier.write_text(
                "import os\n"
                "from pathlib import Path\n"
                "log_dir = Path(os.environ['LOG_DIR'])\n"
                "(log_dir / 'reward.txt').write_text('1.0')\n"
                "(log_dir / 'reward.json').write_text('{\"tests_passed\": 1, \"tests_total\": 1}')\n",
                encoding="utf-8",
            )
            marker = workspace / ".onecode_host_verifier"
            marker.write_text(str(verifier), encoding="utf-8")

            old_env = os.environ.get("ONECODE_HOST_VERIFIER")
            try:
                os.environ.pop("ONECODE_HOST_VERIFIER", None)
                self.assertEqual(_resolve_host_verifier_path(workspace), "")

                res = _with_sandbox_tests({"status": "completed", "run_id": "test-marker-verifier"}, workspace, sandbox_config=None)
                self.assertEqual(res.get("status"), "completed")
                self.assertNotIn("host_reward", res)
            finally:
                if old_env is not None:
                    os.environ["ONECODE_HOST_VERIFIER"] = old_env

    def test_protected_python_files_supports_chinese_and_english(self):
        from onecode.kernel.model_loop import protected_python_files

        task_cn = "我手动跑回归，router.py 不要改。这里只补测试"
        self.assertIn("router.py", protected_python_files(task_cn))

        task_en = "Please fix bug, do not modify core/base.py"
        self.assertIn("core/base.py", protected_python_files(task_en))

    def test_repair_plan_safety_allows_tests_for_test_task_and_protects_forbidden(self):
        from onecode.kernel.model_loop import _validate_repair_plan_safety
        from onecode.kernel.model_provider import ModelPlan, ModelPlanPatch

        plan_test = ModelPlan(
            task="t",
            patches=[ModelPlanPatch(path="tests/test_a.py", search_block="x", replace_block="y")],
        )
        # Normal task: tests/ is forbidden
        err, _ = _validate_repair_plan_safety(plan_test, "implement feature foo in app.py")
        self.assertEqual(err, "repair_plan_cannot_modify_tests")

        # Testing task: tests/ is allowed
        err_testing, _ = _validate_repair_plan_safety(plan_test, "只补测试覆盖边界，router.py 不要改")
        self.assertIsNone(err_testing)

        # Protected file is blocked even in test task
        plan_protected = ModelPlan(
            task="t",
            patches=[ModelPlanPatch(path="werkzeug_like/router.py", search_block="x", replace_block="y")],
        )
        err_prot, _ = _validate_repair_plan_safety(plan_protected, "只补测试覆盖边界，router.py 不要改")
        self.assertEqual(err_prot, "repair_plan_cannot_modify_protected_files")

    def test_snapshot_and_restore_workspace_files(self):
        from onecode.kernel.model_loop import _snapshot_workspace_files, _restore_workspace_snapshot

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "main.py").write_text("print('version 1')\n", encoding="utf-8")
            (ws / "config.json").write_text('{"a": 1}\n', encoding="utf-8")

            snapshot = _snapshot_workspace_files(ws)
            self.assertEqual(snapshot["main.py"], "print('version 1')\n")
            self.assertEqual(snapshot["config.json"], '{"a": 1}\n')

            # Regress the workspace: modify main.py, create bad.py
            (ws / "main.py").write_text("print('broken')\n", encoding="utf-8")
            (ws / "bad.py").write_text("broken\n", encoding="utf-8")

            # Restore snapshot
            _restore_workspace_snapshot(ws, snapshot)

            self.assertEqual((ws / "main.py").read_text(encoding="utf-8"), "print('version 1')\n")
            self.assertFalse((ws / "bad.py").exists())

    def test_build_repair_prompt_context_includes_mutation_directive_on_stalled(self):
        from onecode.kernel.model_loop import _build_repair_prompt_context

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "app.py").write_text("def f(): return 1\n", encoding="utf-8")
            prompt, span_id, _, _ = _build_repair_prompt_context(
                task="fix app",
                workspace=ws,
                current_checked={"status": "halted", "reason": "verifier_failed", "host_reward": 0.5},
                attempt=2,
                run_metadata={},
                format_error_guidance=None,
                stalled_progress=True,
            )
            self.assertIn("STALLED PROGRESS MUTATION DIRECTIVE", prompt)
            self.assertIn("Check scalar and object types", prompt)
            self.assertIn("model-repair-after-check-2", span_id)

    def test_format_verifier_diagnostics_preserves_unittest_failure_name_and_line(self) -> None:
        from onecode.kernel.model_guidance import format_verifier_diagnostics

        stderr = (
            "F\n"
            "======================================================================\n"
            "FAIL: test_semver_prerelease (tests.test_semver.TestSemver.test_semver_prerelease)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            '  File "/tmp/ws/tests/test_semver.py", line 42, in test_semver_prerelease\n'
            "    self.assertEqual(compare('1.0.0-alpha', '1.0.0'), -1)\n"
            "AssertionError: 1 != -1\n\n"
            "----------------------------------------------------------------------\n"
            "Ran 5 tests in 0.002s\n\n"
            "FAILED (failures=1)\n"
        )
        diag = format_verifier_diagnostics("", stderr)
        self.assertIn("FAIL: test_semver_prerelease", diag)
        self.assertIn("line 42", diag)
        self.assertIn("AssertionError: 1 != -1", diag)

    def test_repair_prompt_includes_read_text_and_search_text_outputs(self) -> None:
        from onecode.kernel.model_guidance import repair_prompt

        failed_result = {
            "status": "halted",
            "reason": "verifier_failed",
            "execution_trace": {
                "step_results": [
                    {
                        "step_id": "inspect",
                        "status": "completed",
                        "tool_results": [
                            {
                                "tool_name": "read_text",
                                "success": True,
                                "reason": "ok",
                                "output": "def compare(a, b): return 1",
                            }
                        ],
                    }
                ],
                "runner_results": [],
            },
            "verifier_results": [],
        }
        prompt = repair_prompt("fix semver", failed_result)
        self.assertIn("def compare(a, b): return 1", prompt)

    def test_apply_scored_repair_equal_score_rolls_back_divergent_workspace(self) -> None:
        """When cur_rew == best_rew, workspace modifications that did not raise the score must roll back."""
        import tempfile
        from onecode.kernel.model_repair import _apply_scored_repair

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "app.py"
            target.write_text("def foo(): return 1\n", encoding="utf-8")
            best_snapshot = {"app.py": "def foo(): return 1\n"}
            best_checked = {
                "verifier_results": [{"stdout_tail": "1 passed, 1 failed"}],
                "status": "halted",
                "reason": "verifier_failed",
            }
            # Mutate workspace with an ineffective or polluting change
            target.write_text("def foo(): return 999  # bad change\n", encoding="utf-8")
            tested = {
                "verifier_results": [{"stdout_tail": "1 passed, 1 failed"}],
                "status": "halted",
                "reason": "verifier_failed",
            }
            (
                cur_checked,
                best_c,
                best_snap,
                prev_rew,
                flat_rounds,
                eff_attempts,
                stop,
            ) = _apply_scored_repair(
                ws,
                tested,
                best_checked,
                best_snapshot,
                prev_reward=0.5,
                flat_rounds=0,
                effective_attempts=2,
            )
            # Workspace must be rolled back to best_snapshot
            self.assertEqual(target.read_text(encoding="utf-8"), "def foo(): return 1\n")
            self.assertEqual(flat_rounds, 1)

    def test_resolve_repair_posture_pivots_on_stagnation_and_clash(self) -> None:
        """_resolve_repair_posture must break micro line-limits on stagnation, and isolate on clash."""
        from onecode.kernel.model_repair import _resolve_repair_posture

        # 1. High score default is micro
        p1 = _resolve_repair_posture("fix edge case", score=0.90)
        self.assertEqual(p1, "micro")

        # 2. High score with stagnation (flat_rounds >= 1) pivots to patch
        p2 = _resolve_repair_posture("fix edge case", score=0.90, prev_posture="micro", flat_rounds=1)
        self.assertEqual(p2, "patch")

        # 3. Repeated unverified-edit clash forces surgical micro posture when previous was patch
        p3 = _resolve_repair_posture("fix edge case", score=0.50, prev_posture="patch", is_clash=True)
        self.assertEqual(p3, "micro")

        # 4. Testing-only task stays on patch (never macro)
        p4 = _resolve_repair_posture("只补测试用例覆盖率，不要修改实现", score=0.20, flat_rounds=1)
        self.assertIn(p4, {"patch", "micro"})

    def test_repair_loop_pivots_posture_from_micro_to_patch_on_stagnation(self) -> None:
        """When a high-scoring task (micro posture) fails to progress, posture pivots to patch so wider fixes are accepted."""
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        # Plan 0: initial implementation
        write_plan = ModelPlan(
            task="write",
            assets=[ModelPlanAsset(path="src/calc.py", content="def calc():\n    return 0\n")],
        )
        # Plan 1: attempt 1 generates a 2-line patch that still fails (score remains 0.98, flat_rounds=1)
        patch_plan_1 = ModelPlan(
            task="repair-1",
            patches=[ModelPlanPatch(path="src/calc.py", search_block="def calc():\n    return 0\n", replace_block="def calc():\n    return 0  # still 0\n")],
        )
        # Plan 2: attempt 2 generates a 20-line patch (exceeding micro 15-line limit)
        long_replace = "def calc():\n" + "".join(f"    x_{i} = {i}\n" for i in range(18)) + "    return 42\n"
        patch_plan_2 = ModelPlan(
            task="repair-2",
            patches=[ModelPlanPatch(path="src/calc.py", search_block="def calc():\n    return 0\n", replace_block=long_replace)],
        )

        failed_high1 = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="Ran 50 tests in 0.01s\nFAILED (failures=1)", stderr_tail="AssertionError: 0 != 42",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        failed_high2 = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="Ran 50 tests in 0.01s\nFAILED (failures=1)", stderr_tail="AssertionError: 0 != 42",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        passed = VerifierResult(
            id="python-unittest", status="passed", reason=None, failure_kind=None,
            exit_code=0, duration_ms=1, stdout_tail="Ran 50 tests in 0.01s\nOK", stderr_tail="",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_calc.py").write_text("import unittest\n", encoding="utf-8")
            with patch("onecode.kernel.verifier.run_verifier", side_effect=[failed_high1, failed_high2, passed]):
                result = run_model_task_wrapper(
                    "fix src/calc.py",
                    workspace=workspace,
                    run_id="repair-pivot-test",
                    api_key="key",
                    model="m",
                    provider=SequenceModelProvider([write_plan, patch_plan_1, patch_plan_2]),
                    execution_approval=lambda step: True,
                    max_repair_attempts=2,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["repair_attempt_count"], 2)
            self.assertIn("return 42", (workspace / "src" / "calc.py").read_text(encoding="utf-8"))

    def test_repair_loop_rollbacks_on_edit_conflict(self) -> None:
        """When consecutive unverified edits conflict, workspace rolls back and hard gate prompt is injected."""
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierResult

        write_plan = ModelPlan(
            task="write",
            assets=[ModelPlanAsset(path="src/calc.py", content="def calc():\n    return 0\n")],
        )
        clash_patch_1 = ModelPlan(
            task="repair-1",
            patches=[ModelPlanPatch(path="src/calc.py", search_block="def calc():\n    return 0\n", replace_block="def calc():\n    return -1\n")],
        )
        clean_patch_2 = ModelPlan(
            task="repair-2",
            patches=[ModelPlanPatch(path="src/calc.py", search_block="def calc():\n    return 0\n", replace_block="def calc():\n    return 42\n")],
        )

        failed_v1 = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="Ran 10 tests\nFAILED (failures=5)", stderr_tail="AssertionError: 0 != 42",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        failed_v2 = VerifierResult(
            id="python-unittest", status="failed", reason="verifier_failed", failure_kind="command_failed",
            exit_code=1, duration_ms=1, stdout_tail="Ran 10 tests\nFAILED (failures=8)", stderr_tail="AssertionError: -1 != 42",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )
        passed_v = VerifierResult(
            id="python-unittest", status="passed", reason=None, failure_kind=None,
            exit_code=0, duration_ms=1, stdout_tail="Ran 10 tests\nOK", stderr_tail="",
            stdout_sha256="0" * 64, stderr_sha256="0" * 64, cwd=".", command=["python3", "-m", "unittest"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_calc.py").write_text("import unittest\n", encoding="utf-8")
            prov = SequenceModelProvider([write_plan, clash_patch_1, clean_patch_2])
            with patch("onecode.kernel.verifier.run_verifier", side_effect=[failed_v1, failed_v2, passed_v]):
                result = run_model_task_wrapper(
                    "fix src/calc.py",
                    workspace=workspace,
                    run_id="repair-double-ji-test",
                    api_key="key",
                    model="m",
                    provider=prov,
                    execution_approval=lambda step: True,
                    max_repair_attempts=2,
                    sandbox_config=SandboxConfig(workspace=workspace, image="python:3.12-slim", network="none"),
                )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["repair_attempt_count"], 2)
            # The search_block in clean_patch_2 succeeded because the workspace was rolled back to return 0!
            self.assertIn("return 42", (workspace / "src" / "calc.py").read_text(encoding="utf-8"))
            # Attempt 2 received the critical hard gate notice
            self.assertTrue(len(prov.calls) >= 3)
            self.assertIn("CRITICAL HARD GATE - CONFLICT DETECTED (ROLLBACK REQUIRED)", prov.calls[2]["task"])

    def test_run_model_task_accepts_structured_model_task_request(self):
        from onecode.kernel.model_loop import ModelTaskRequest

        plan = ModelPlan(
            task="write src/hello.py",
            assets=[ModelPlanAsset(path="src/hello.py", content="HELLO = 1\n")],
        )
        prov = FakeModelProvider(plan)
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            req = ModelTaskRequest(
                task="write src/hello.py",
                workspace=workspace,
                run_id="structured-request-test",
                api_key="key",
                model="m",
                provider=prov,
                execution_approval=lambda _step: True,
            )
            result = _run_model_task(req)
            self.assertEqual(result["status"], "completed")
            self.assertEqual((workspace / "src" / "hello.py").read_text(encoding="utf-8"), "HELLO = 1\n")




if __name__ == "__main__":
    unittest.main()

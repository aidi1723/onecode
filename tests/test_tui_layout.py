import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import asyncio

try:
    import textual
except ImportError:
    textual = None

if textual is None:
    raise unittest.SkipTest("textual is not installed")

from textual.widgets import Input
from textual.worker import WorkerState

from onecode import __version__
from onecode.tui.app import (
    API_KEY_WARNING,
    DEFAULT_MODEL,
    DEFAULT_WORKSPACE,
    OneCodeApp,
    WelcomePanel,
    classify_input,
    resolve_endpoint,
)


class TuiLayoutTests(unittest.TestCase):
    def test_tui_defaults_support_single_command_startup(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"ONECODE_HOME": str(Path(tmp) / "home")},
            clear=True,
        ):
            app = OneCodeApp()

        self.assertEqual(app.workspace, DEFAULT_WORKSPACE.resolve())
        self.assertNotIn("oneword-tui-live", str(DEFAULT_WORKSPACE))
        self.assertEqual(app.model, DEFAULT_MODEL)
        self.assertEqual(app.endpoint, "https://api.openai.com/v1/chat/completions")

    def test_tui_chat_provider_uses_shared_provider_default(self):
        from onecode.kernel.model_provider import build_provider_config

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"ONECODE_HOME": str(Path(tmp) / "home")},
            clear=True,
        ):
            self.assertEqual(resolve_endpoint("chat"), build_provider_config("chat", None, None).endpoint)

    def test_tui_uses_selected_model_and_shared_timeout_for_chat_and_task(self):
        stored = {"configured": True, "model": "selected", "endpoint": "https://local.invalid/v1",
                  "provider": "openai-compatible"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ", {"ONECODE_MODEL_TIMEOUT_SECONDS": "13", "ONECODE_HOME": tmp}, clear=True,
        ), patch("onecode.tui.app.read_model_config", return_value=stored), patch(
            "onecode.tui.app.chat_completion", return_value="mock",
        ) as chat, patch("onecode.tui.app.run_model_task", return_value={}) as run:
            app = OneCodeApp(workspace=Path(tmp))
            app._chat_worker()
            app._task_worker("test")
            self.assertEqual(chat.call_args.args[1:3], ("selected", "https://local.invalid/v1/chat/completions"))
            self.assertEqual(chat.call_args.kwargs["timeout"], 13)
            self.assertEqual(run.call_args.kwargs["model"], "selected")
            self.assertEqual(run.call_args.kwargs["endpoint"], chat.call_args.args[2])
            self.assertTrue(run.call_args.kwargs["require_explicit_approval"])
            self.assertEqual(run.call_args.kwargs["http_timeout_seconds"], 13)

    def test_tui_classifies_action_words_independently_of_file_paths(self):
        for text, route in (
            ("修复 src/a.py 里的错误", "task"), ("解释一下 tests/a.py", "chat"),
            ("Explain how to fix tests/a.py", "chat"), ("please fix src/a.py", "task"),
            ("测试 tests/a.py", "task"), ("/task 解释 tests/a.py", "command"),
            ("What is tests/update.py?", "chat"), ("请修改 README.md", "task"),
        ):
            with self.subTest(text=text):
                self.assertEqual(classify_input(text), route)

    def test_tui_can_select_domestic_provider_from_environment(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {
                "ONECODE_HOME": str(Path(tmp) / "home"),
                "ONECODE_PROVIDER": "qwen",
                "DASHSCOPE_API_KEY": "dashscope-key",
            },
            clear=True,
        ):
            app = OneCodeApp()

        self.assertEqual(app.provider_kind, "qwen")
        self.assertEqual(app.model, "qwen-plus")
        self.assertEqual(
            app.endpoint,
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        )
        self.assertEqual(app.api_key, "dashscope-key")

    def test_tui_prefers_canonical_model_environment_over_legacy_aliases(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {
                "ONECODE_HOME": str(Path(tmp) / "home"),
                "ONECODE_MODEL_PROVIDER": " qwen ",
                "ONECODE_PROVIDER": "kimi",
                "ONECODE_MODEL_ENDPOINT": " https://canonical.example.test/v1/chat/completions ",
                "ONECODE_ENDPOINT": "https://legacy.example.test/v1/chat/completions",
            },
            clear=True,
        ):
            app = OneCodeApp(workspace=Path(tmp))
            explicit = OneCodeApp(workspace=Path(tmp), provider_kind="deepseek")

        self.assertEqual(app.provider_kind, "qwen")
        self.assertEqual(app.endpoint, "https://canonical.example.test/v1/chat/completions")
        self.assertEqual(explicit.provider_kind, "deepseek")

    def test_tui_uses_legacy_model_environment_when_canonical_values_are_blank(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {
                "ONECODE_HOME": str(Path(tmp) / "home"),
                "ONECODE_MODEL_PROVIDER": "  ",
                "ONECODE_PROVIDER": " kimi ",
                "ONECODE_MODEL_ENDPOINT": "  ",
                "ONECODE_ENDPOINT": " https://legacy.example.test/v1/chat/completions ",
            },
            clear=True,
        ):
            app = OneCodeApp(workspace=Path(tmp))

        self.assertEqual(app.provider_kind, "kimi")
        self.assertEqual(app.endpoint, "https://legacy.example.test/v1/chat/completions")

    def test_welcome_panel_uses_onecode_branding_and_runtime_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict("os.environ", {"ONECODE_HOME": str(Path(tmp) / "home")}, clear=True):
                app = OneCodeApp(workspace=Path(tmp), model="test-model")

            panel = WelcomePanel(app)
            text = str(panel.renderable)

            self.assertEqual(text.splitlines()[0], f"OneCode v{__version__} — Bounded Autonomous Kernel")
            self.assertNotIn("OneWord", text)
            self.assertNotIn("\u4e00\u5b57\u8bc0", text)
            self.assertIn("test-model", text)
            self.assertIn("接入大模型", text)
            self.assertIn("状态: 未配置 API 密钥", text)
            self.assertIn("运行路径", text)
            self.assertIn(str(Path(tmp).resolve()), text)
            self.assertIn("▄████▄", text)
            self.assertIn("○", text)
            self.assertIn("▀████▀", text)
            self.assertIn("快速开始", text)
            self.assertIn("输入 /help 查看 OneCode 指令与接入工具集", text)
            self.assertIn("最近活动", text)
            self.assertIn("暂无最近活动记录", text)
            self.assertNotIn("----", text)
            self.assertNotIn("--------------------------------------------------------------------------------", text)
            self.assertNotIn("Welcome back!", text)
            self.assertNotIn("#", text)
            self.assertNotIn("Claude Code", text)
            self.assertNotIn("Opus", text)
            self.assertNotIn("CLAUDE.md", text)

    def test_startup_copy_omits_prompt_suggestion_block(self):
        text = str(WelcomePanel(OneCodeApp()).renderable)

        self.assertNotIn('尝试输入 "重构 cli.py"', text)
        self.assertNotIn("输入 ? 查看快捷键", text)
        self.assertNotIn("/buddy", text)

    def test_missing_api_key_warning_uses_chinese_product_copy(self):
        self.assertEqual(
            API_KEY_WARNING,
            "提示: 未检测到 OPENAI_API_KEY。AI 对话功能已禁用，但本地接入命令仍可正常执行。",
        )

    def test_tui_records_plain_text_transcript_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = OneCodeApp(workspace=Path(tmp), model="test-model")

            app._record_transcript("assistant", "[green]completed[/green] run:demo")
            app._record_transcript("system", "[yellow]提示[/yellow]: ready")

            transcript = app.transcript_path.read_text(encoding="utf-8")
            last_output = app.last_output_path.read_text(encoding="utf-8")

            self.assertIn("[assistant] completed run:demo", transcript)
            self.assertIn("[system] 提示: ready", transcript)
            self.assertEqual(last_output, "[system] 提示: ready\n")
            self.assertNotIn("[green]", transcript)
            self.assertNotIn("[yellow]", last_output)

    def test_export_commands_report_transcript_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = OneCodeApp(workspace=Path(tmp), model="test-model")

            with patch.object(app, "_system") as system:
                app._handle("/export")
                app._handle("/export-last")

            self.assertIn(str(app.transcript_path), system.call_args_list[0].args[0])
            self.assertIn(str(app.last_output_path), system.call_args_list[1].args[0])

    def test_styles_define_startup_and_message_surfaces(self):
        css = Path("src/onecode/tui/styles.tcss").read_text(encoding="utf-8")

        for selector in [
            "WelcomePanel",
            "UserMessage",
            "AssistantMessage",
            "SystemMessage",
        ]:
            self.assertIn(selector, css)

        self.assertIn("#1f2633", css)
        self.assertIn("#f27954", css)
        self.assertIn("border", css)


class TuiRuntimeLayoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_widgets_mount_in_textual_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = OneCodeApp(workspace=Path(tmp), model="test-model")

            async with app.run_test() as pilot:
                self.assertTrue(app.query(WelcomePanel))
                self.assertFalse(app.query("PromptGuide"))
                self.assertIsNotNone(app.query_one("#input"))
                await pilot.pause()

    async def test_chat_worker_failure_keeps_tui_available_for_next_command(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"ONECODE_HOME": str(Path(tmp) / "home"), "OPENAI_API_KEY": "mock-key"},
            clear=True,
        ), patch("onecode.tui.app.chat_completion", side_effect=RuntimeError("mock provider disconnected")):
            app = OneCodeApp(workspace=Path(tmp), model="test-model")

            async with app.run_test(size=(60, 20)) as pilot:
                app._run_chat("hello")
                worker = next(worker for worker in app.workers if worker.name == "chat")
                for _ in range(100):
                    if worker.state == WorkerState.ERROR:
                        break
                    await asyncio.sleep(0.01)
                    await pilot.pause()

                self.assertEqual(worker.state, WorkerState.ERROR)
                self.assertIsNone(app._exception)
                self.assertIn("[error] mock provider disconnected", app.transcript_path.read_text(encoding="utf-8"))

                app.query_one("#input", Input).value = "/status"
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn("Model: test-model", app.last_output_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

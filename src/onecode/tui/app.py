"""OneCode terminal interface."""

from __future__ import annotations

import os
import json
import re
import urllib.request
import urllib.error
from pathlib import Path

from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Footer, Input, Static
from textual.binding import Binding
from textual.worker import Worker, WorkerState

from onecode import __version__

from onecode.kernel.runner import run_task
from onecode.kernel.model_loop import run_model_task
from onecode.web.api import handle_onecode_plan_approval
from onecode.kernel.effective_model_config import model_timeout_seconds_from_env, resolve_effective_model_config
from onecode.kernel.model_config import DEFAULT_ONECODE_MODEL, read_model_config
from onecode.kernel.shell_projection import project_run_to_shell


# --- Config ---

APP_VERSION = __version__
DEFAULT_MODEL = DEFAULT_ONECODE_MODEL
DEFAULT_WORKSPACE = (
    Path(os.environ["ONECODE_TUI_WORKSPACE"]).expanduser()
    if os.environ.get("ONECODE_TUI_WORKSPACE")
    else Path.cwd()
)
API_KEY_WARNING = "提示: 未检测到 OPENAI_API_KEY。AI 对话功能已禁用，但本地接入命令仍可正常执行。"

TASK_ACTION = re.compile(
    r"(?<![\w./-])(?:create|generate|implement|fix|write|build|test|add|remove|delete|update|refactor|edit|modify)(?![\w./-])"
    r"|新建|创建|生成|实现|修复|修正|修改|编辑|写入|构建|测试|添加|移除|删除|更新|重构"
)
TASK_PATH = re.compile(r"(?:src|tests)/\S+|[\w./-]+\.(?:py|md|json)\b")
EXPLAIN_REQUEST = re.compile(r"^(?:(?:请|帮我|请帮我)\s*)?(?:解释|说明|解读|如何|怎么)|^(?:please )?(?:explain|describe|how to)\b")
RICH_TAG_PATTERN = re.compile(r"\[/?[a-zA-Z][^\]]*\]")


def resolve_api_key(provider_kind: str = "chat") -> str | None:
    return resolve_effective_model_config(os.environ, read_model_config(include_secret=True), provider=provider_kind).api_key


def resolve_endpoint(provider_kind: str = "chat") -> str:
    return resolve_effective_model_config(os.environ, read_model_config(), provider=provider_kind).endpoint


def chat_completion(messages: list[dict], model: str, endpoint: str, api_key: str, timeout: float = 60) -> str:
    body = json.dumps({"model": model, "messages": messages}).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"API {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Connection failed: {exc.reason}") from exc
    choices = payload.get("choices", [])
    if not choices:
        raise RuntimeError("Empty response from model")
    return choices[0].get("message", {}).get("content", "")


def classify_input(text: str) -> str:
    stripped = text.strip().lower()
    if stripped.startswith("/"):
        return "command"
    if EXPLAIN_REQUEST.match(stripped):
        return "chat"
    if TASK_ACTION.search(stripped) and TASK_PATH.search(stripped):
        return "task"
    return "chat"


def plain_text(text: str) -> str:
    return RICH_TAG_PATTERN.sub("", text)


def shell_projection_for(result: dict) -> dict:
    projection = result.get("shell_projection")
    if isinstance(projection, dict):
        return projection
    return project_run_to_shell(result)


def format_tool_turn(turn: dict) -> str:
    action = turn.get("action")
    if isinstance(action, dict):
        turn_num = turn.get("turn", "?")
        act_type = str(action.get("action_type") or action.get("type") or "?")
        raw_cmd = action.get("command")
        cmd_str = (
            " ".join(str(x) for x in raw_cmd)
            if isinstance(raw_cmd, (list, tuple))
            else str(raw_cmd or "")
        )
        raw_target = action.get("path") or cmd_str or ""
        target = str(raw_target)
        if len(target) > 40:
            target = target[:37] + "..."
        obs = turn.get("observation")
        obs_dict = obs if isinstance(obs, dict) else {}
        obs_status = obs_dict.get("status")
        if obs_dict.get("ok") is True or obs_status in ("ok", "completed"):
            obs_state = "ok"
        else:
            obs_state = str(obs_dict.get("reason") or obs_dict.get("error_kind") or obs_status or "err")
        head = f"turn {turn_num} {act_type}({target}): {obs_state}" if target else f"turn {turn_num} {act_type}: {obs_state}"
        return head
    tools = ", ".join(name for name in turn.get("tool_names", []) if isinstance(name, str))
    line = f"tool {tools or turn.get('step_id', '?')}: {turn.get('status', '?')}"
    if turn.get("reason"):
        line += f" | {turn['reason']}"
    return line


def format_spatial_hud_summary(result: dict) -> str:
    """Format a compact step telemetry summary for a task result."""
    if not isinstance(result, dict):
        return ""
    raw_steps = result.get("terminal_steps")
    steps: list = raw_steps if isinstance(raw_steps, list) else []
    if not steps:
        return ""
    return f"HUD steps={len(steps)}"


def format_approval_preview(result: dict) -> str:
    plan_id = str(result.get("plan_id") or "")
    lines = ["计划已生成，尚未执行。", f"审批计划 ID：{plan_id}"]
    if plan_id:
        lines.append(f"批准：/approve {plan_id}")
        lines.append(f"拒绝：/reject {plan_id}")
    summary = result.get("plan_summary")
    actions = summary.get("actions") if isinstance(summary, dict) else None
    if isinstance(actions, list):
        for action in actions:
            if not isinstance(action, dict):
                continue
            lines.append(f"{action.get('tool', 'tool')} {action.get('path', '')}".rstrip())
            diff = action.get("diff")
            if isinstance(diff, str) and diff:
                lines.append(diff)
    return "\n".join(lines)


def format_execution_trace(trace: dict) -> str:
    success = bool(trace.get("success"))
    status = "[green]completed[/green]" if success else "[red]failed[/red]"
    lines = [f"Execution: {status}"]
    if trace.get("reason"):
        lines.append(f"reason: {trace['reason']}")

    for step in trace.get("step_results", []):
        step_line = f"  step {step.get('step_id', '?')}: {step.get('status', '?')}"
        if step.get("reason"):
            step_line += f" | {step['reason']}"
        lines.append(step_line)
        for tool in step.get("tool_results", []):
            tool_status = "ok" if tool.get("success") else "failed"
            tool_line = f"    tool {tool.get('tool_name', '?')}: {tool_status}"
            if tool.get("reason"):
                tool_line += f" | {tool['reason']}"
            lines.append(tool_line)

    runner_results = trace.get("runner_results", [])
    if runner_results:
        last = runner_results[-1]
        lines.append(f"  ledger: {last.get('run_id', '?')} {last.get('status', '?')}")
        completed = int(last.get("completed_count") or 0)
        skipped = int(last.get("skipped_count") or 0)
        failed = int(last.get("failed_count") or 0)
        if completed + skipped + failed > 0:
            lines.append(f"    completed:{completed} skipped:{skipped} failed:{failed}")
        action = last.get("transition_action")
        reason = last.get("transition_reason")
        if action:
            lines.append(f"    action: {action} | reason: {reason}")
    return "\n".join(lines)


def split_exec_plan_argument(argument: str) -> tuple[bool, str]:
    stripped = argument.strip()
    if stripped == "--approve" or stripped.startswith("--approve "):
        return True, stripped.removeprefix("--approve").strip()
    return False, stripped


# --- Widgets ---

class UserMessage(Static):
    """User message - right-aligned with prompt indicator."""
    pass


class AssistantMessage(Static):
    """Assistant response - left-aligned with role label."""
    pass


class SystemMessage(Static):
    """System/status message - dimmed, centered."""
    pass


class Divider(Static):
    """Thin separator between message groups."""
    pass


class WelcomePanel(Static):
    """Startup welcome panel with OneCode runtime context."""

    def __init__(self, app: "OneCodeApp") -> None:
        self.renderable = self._build_renderable(app)
        super().__init__(self.renderable)

    @staticmethod
    def _build_renderable(app: "OneCodeApp") -> str:
        api_status = "已配置 API 密钥" if app.api_key else "未配置 API 密钥"
        return (
            f"OneCode v{APP_VERSION} — Bounded Autonomous Kernel\n\n"
            f"    [red]▄████▄[/]       接入大模型: {app.model}  •  状态: {api_status}\n"
            f"  [yellow]▄█▀[/]    [green]▀█▄[/]     运行路径: {app.workspace}\n"
            "  [magenta]█[/]   [cyan]○[/]    [blue]█[/]\n"
            "  [green]▀█▄[/]    [yellow]▄█▀[/]     ▍ 快速开始\n"
            "    [red]▀████▀[/]         输入 /help 查看 OneCode 指令与接入工具集\n\n"
            "                 ▍ 最近活动\n"
            "                   暂无最近活动记录"
        )


# --- Main App ---

class OneCodeApp(App):
    """OneCode - conversational kernel interface."""

    CSS_PATH = "styles.tcss"

    BINDINGS = [
        Binding("ctrl+c", "quit", "Exit", priority=True),
        Binding("ctrl+l", "clear", "Clear"),
        Binding("escape", "quit", "Exit"),
    ]

    def __init__(
        self,
        workspace: Path | None = None,
        model: str | None = None,
        provider_kind: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.workspace = (workspace or DEFAULT_WORKSPACE).resolve()
        config = resolve_effective_model_config(
            os.environ, read_model_config(include_secret=True), provider=provider_kind, model=model,
        )
        self.provider_kind = config.provider
        self.model = config.model
        self.endpoint = config.endpoint
        self.api_key = config.api_key
        self.transcript_path = self.workspace / ".onecode" / "tui-transcript.txt"
        self.last_output_path = self.workspace / ".onecode" / "tui-last-output.txt"
        self.last_task_result: dict | None = None
        self.messages: list[dict] = [
            {"role": "system", "content": (
                "You are OneCode assistant. Help users with code tasks concisely. "
                "When users describe file operations, suggest /task commands."
            )}
        ]

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="chat-log")
        yield Input(placeholder="> ", id="input")
        yield Footer()

    def on_mount(self) -> None:
        self._startup()
        if not self.api_key:
            self._system(f"[yellow]{API_KEY_WARNING}[/yellow]")
        self.query_one("#input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        event.input.value = ""
        self._user(text)
        self._handle(text)

    def action_clear(self) -> None:
        self.query_one("#chat-log", VerticalScroll).remove_children()
        self.messages = [self.messages[0]]
        self._startup()
        self._system("Cleared.")

    # --- Display helpers ---

    def _startup(self) -> None:
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(WelcomePanel(self))
        log.scroll_end(animate=False)

    def _user(self, text: str) -> None:
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(UserMessage(f"[b]> {text}[/b]"))
        self._record_transcript("user", text, update_last=False)
        log.scroll_end(animate=False)

    def _assistant(self, text: str) -> None:
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(AssistantMessage(text))
        self._record_transcript("assistant", text)
        log.scroll_end(animate=False)

    def _system(self, text: str) -> None:
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(SystemMessage(text))
        self._record_transcript("system", text)
        log.scroll_end(animate=False)

    def _error(self, text: str) -> None:
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(SystemMessage(f"[red]{text}[/red]"))
        self._record_transcript("error", text)
        log.scroll_end(animate=False)

    def _divider(self) -> None:
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(Divider("─" * 60))
        log.scroll_end(animate=False)

    def _record_transcript(self, role: str, text: str, update_last: bool = True) -> None:
        clean = plain_text(text).strip()
        self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        line = f"[{role}] {clean}\n"
        with self.transcript_path.open("a", encoding="utf-8") as handle:
            handle.write(line)
        if update_last:
            self.last_output_path.write_text(line, encoding="utf-8")

    # --- Input routing ---

    def _handle(self, text: str) -> None:
        low = text.strip().lower()

        if low == "/help":
            self._show_help()
        elif low == "/doctor":
            self._run_doctor()
        elif low == "/status":
            self._show_status()
        elif low in ("/hud", "/phase"):
            self._show_hud()
        elif low == "/clear":
            self.action_clear()
        elif low in ("/runs", "/list-runs"):
            self._run_list_runs()
        elif low == "/export":
            self._system(f"Transcript: {self.transcript_path}")
        elif low in ("/export-last", "/last-output"):
            self._system(f"Last output: {self.last_output_path}")
        elif low.startswith("/inspect "):
            self._run_inspect(text.split(maxsplit=1)[1])
        elif low.startswith("/task ") or low.startswith("/run "):
            self._run_kernel_task(text.split(maxsplit=1)[1])
        elif low.startswith("/write "):
            self._run_write(text[7:].strip())
        elif low.startswith("/plan "):
            self._run_plan(text[6:].strip())
        elif low.startswith("/exec-plan "):
            self._run_execution_plan(text[11:].strip())
        elif low.startswith("/approve ") or low.startswith("/reject "):
            self._run_plan_decision(text.split(maxsplit=1)[1].strip(), approved=low.startswith("/approve "))
        elif low.startswith("/model"):
            arg = text[6:].strip()
            if arg:
                self.model = arg
                self._system(f"Model: {self.model}")
            else:
                self._system(f"Current model: {self.model}")
        elif low in ("/exit", "/quit"):
            self.exit()
        elif low.startswith("/"):
            self._error(f"Unknown command: {text.split()[0]}. Try /help")
        else:
            route = classify_input(text)
            if route == "task":
                self._run_kernel_task(text)
            else:
                self._run_chat(text)

    def _show_help(self) -> None:
        self._assistant(
            "[b]Commands[/b]\n"
            "  /task <desc>       Run an agent task. Approve proposed changes before execution.\n"
            "  /write path=content  Authorize a direct file write now.\n"
            "  /plan file.json    Authorize all file writes in this local plan now.\n"
            "  /exec-plan [--approve] file.json Execute multi-step plan\n"
            "  /approve <plan-id> Approve a pending diff\n"
            "  /reject <plan-id>  Reject a pending diff\n"
            "  /inspect <run-id>  Inspect run evidence\n"
            "  /runs              List all runs\n"
            "  /export            Show transcript file path\n"
            "  /export-last       Show last output file path\n"
            "  /doctor            Smoke checks\n"
            "  /model [name]      Show/switch model\n"
            "  /status            Show config\n"
            "  /hud               Show latest runtime telemetry summary\n"
            "  /clear             Clear history\n"
            "  /exit              Quit\n\n"
            "Or just type naturally to chat.\n"
            "Code/file requests auto-route to kernel."
        )

    def _show_status(self) -> None:
        key_s = "[green]set[/green]" if self.api_key else "[red]missing[/red]"
        self._assistant(
            f"Workspace: {self.workspace}\n"
            f"Model: {self.model}\n"
            f"Endpoint: {self.endpoint}\n"
            f"API Key: {key_s}"
        )

    # --- Chat ---

    def _run_chat(self, text: str) -> None:
        if not self.api_key:
            self._error("No API key. Set OPENAI_API_KEY or use /task for kernel ops.")
            return
        self.messages.append({"role": "user", "content": text})
        self.run_worker(self._chat_worker, name="chat", thread=True, exit_on_error=False)

    def _chat_worker(self) -> str:
        return chat_completion(
            self.messages, self.model, self.endpoint, self.api_key, timeout=model_timeout_seconds_from_env()  # type: ignore
        )

    # --- Kernel operations ---

    def _run_kernel_task(self, task: str) -> None:
        if not task:
            self._error("Usage: /task <description>")
            return
        self._system("[dim]Planning and running task...[/dim]")
        self.run_worker(lambda: self._task_worker(task), name="task", thread=True, exit_on_error=False)

    def _task_worker(self, task: str) -> dict:
        return run_model_task(
            task,
            workspace=self.workspace,
            model=self.model,
            api_key=self.api_key,
            provider_kind=self.provider_kind,
            endpoint=self.endpoint,
            http_timeout_seconds=model_timeout_seconds_from_env(),
            require_explicit_approval=True,
            on_turn=lambda turn: self.call_from_thread(self._system, format_tool_turn(turn)),
        )

    def _run_plan_decision(self, plan_id: str, approved: bool) -> None:
        if not plan_id:
            self._error("Usage: /approve <plan-id>")
            return
        self.run_worker(
            lambda: self._approval_worker(plan_id, approved),
            name="task",
            thread=True,
            exit_on_error=False,
        )

    def _approval_worker(self, plan_id: str, approved: bool) -> dict:
        payload, status = handle_onecode_plan_approval(
            plan_id,
            {"workspace": str(self.workspace), "approved": approved},
            on_turn=lambda turn: self.call_from_thread(self._system, format_tool_turn(turn)),
        )
        if status != 200:
            error = payload.get("error")
            message = error.get("message") if isinstance(error, dict) else "approval_failed"
            return {"status": "halted", "reason": message or "approval_failed"}
        return payload

    def _run_write(self, arg: str) -> None:
        if "=" not in arg or not arg.split("=", 1)[0].strip():
            self._error("Usage: /write path=content")
            return
        path, content = arg.split("=", 1)
        self._system(f"[dim]Writing {path.strip()}...[/dim]")
        self.run_worker(
            lambda: self._write_worker(path.strip(), content), name="task", thread=True, exit_on_error=False
        )

    def _write_worker(self, path: str, content: str) -> dict:
        return run_task(
            f"write {path}", workspace=self.workspace,
            write_path=path, write_content=content,
        )

    def _run_plan(self, path: str) -> None:
        if not path:
            self._error("Usage: /plan <file.json>")
            return
        p = Path(path) if Path(path).is_absolute() else self.workspace / path
        if not p.exists():
            self._error(f"Not found: {p}")
            return
        self._system("[dim]Executing plan...[/dim]")
        self.run_worker(lambda: self._plan_worker(p), name="task", thread=True, exit_on_error=False)

    def _plan_worker(self, plan_file: Path) -> dict:
        from onecode.kernel.task_plan import load_task_plan_actions

        task, actions, evidence = load_task_plan_actions(plan_file, workspace=self.workspace)
        return run_task(task, workspace=self.workspace, plan_actions=actions, run_metadata=evidence)

    def _run_execution_plan(self, path: str) -> None:
        approved, plan_path = split_exec_plan_argument(path)
        if not plan_path:
            self._error("Usage: /exec-plan [--approve] <file.json>")
            return
        p = Path(plan_path) if Path(plan_path).is_absolute() else self.workspace / plan_path
        if not p.exists():
            self._error(f"Not found: {p}")
            return
        self._system("[dim]Executing multi-step plan...[/dim]")
        self.run_worker(
            lambda: self._execution_plan_worker(p, approved=approved),
            name="execution-plan",
            thread=True,
            exit_on_error=False,
        )

    def _execution_plan_worker(self, plan_file: Path, *, approved: bool = False) -> dict:
        from onecode.kernel.execution_engine import execute_plan
        from onecode.kernel.execution_plan_loader import execution_trace_to_dict, load_execution_plan

        plan = load_execution_plan(plan_file)
        trace = execute_plan(
            plan,
            workspace=self.workspace,
            approval_callback=(lambda step: True) if approved else None,
        )
        return execution_trace_to_dict(trace)

    def _run_doctor(self) -> None:
        self._system("[dim]Running doctor...[/dim]")
        self.run_worker(self._doctor_worker, name="doctor", thread=True, exit_on_error=False)

    def _doctor_worker(self) -> dict:
        from onecode.kernel.diagnostics import run_doctor
        return run_doctor()

    def _run_inspect(self, run_id: str) -> None:
        self.run_worker(
            lambda: self._inspect_worker(run_id.strip()), name="inspect", thread=True, exit_on_error=False
        )

    def _inspect_worker(self, run_id: str) -> dict:
        from onecode.kernel.run_inspection import inspect_run
        _, result = inspect_run(self.workspace, run_id)
        return result

    def _run_list_runs(self) -> None:
        self.run_worker(self._list_runs_worker, name="list-runs", thread=True, exit_on_error=False)

    def _list_runs_worker(self) -> dict:
        from onecode.kernel.run_inspection import list_runs
        return list_runs(self.workspace)

    # --- Result handlers ---

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.state == WorkerState.SUCCESS:
            result = event.worker.result
            if result is None:
                return
            name = event.worker.name
            if name == "chat":
                self._handle_chat_reply(result)
            elif name == "doctor":
                self._handle_doctor(result)
            elif name == "inspect":
                self._handle_inspect(result)
            elif name == "list-runs":
                self._handle_list_runs(result)
            elif name == "execution-plan":
                self._handle_execution_trace(result)
            else:
                self._handle_task(result)
        elif event.state == WorkerState.ERROR:
            self._error(str(event.worker.error))

    def _handle_chat_reply(self, reply: str) -> None:
        self.messages.append({"role": "assistant", "content": reply})
        self._assistant(reply)

    def _handle_doctor(self, result: dict) -> None:
        status = result.get("status", "?")
        checks = result.get("checks", [])
        lines = []
        for c in checks:
            icon = "[green]pass[/green]" if c["passed"] else "[red]FAIL[/red]"
            lines.append(f"  {icon} {c['name']}")
        color = "green" if status == "ok" else "red"
        self._assistant(f"Doctor: [{color}]{status}[/{color}]\n" + "\n".join(lines))

    def _show_hud(self) -> None:
        summary = format_spatial_hud_summary(self.last_task_result) if isinstance(self.last_task_result, dict) else ""
        self._assistant(summary or "No spatial HUD telemetry recorded yet.")

    def _handle_task(self, result: dict) -> None:
        self.last_task_result = result
        if result.get("reason") == "approval_required":
            self._assistant(format_approval_preview(result))
            return
        if isinstance(result.get("execution_trace"), dict):
            self._handle_execution_trace(result["execution_trace"])
            return
        hud_summary = format_spatial_hud_summary(result)
        projection = shell_projection_for(result)
        if projection.get("compact_message"):
            lines = [str(projection["compact_message"])]
            if result.get("repaired"):
                lines.append(
                    "repair: "
                    f"attempts={result.get('repair_attempt_count', 0)} "
                    f"initial={result.get('initial_status')} | {result.get('initial_reason')}"
                )
            if hud_summary:
                lines.append(hud_summary)
            self._assistant("\n".join(lines))
            return
        st = result.get("status", "?")
        rid = result.get("run_id", "?")
        action = result.get("transition_action")
        reason = result.get("transition_reason")
        c = result.get("completed_count", 0)
        s = result.get("skipped_count", 0)
        f = result.get("failed_count", 0)
        color = "green" if st == "completed" else "red" if st in ("denied", "halted") else "cyan"
        lines = [f"[{color}]{st}[/{color}] run:{rid}"]
        if action:
            lines.append(f"  action: {action} | reason: {reason}")
        if result.get("reason"):
            lines.append(f"  reason: {result['reason']}")
        if c + s + f > 0:
            lines.append(f"  completed:{c} skipped:{s} failed:{f}")
        if result.get("repaired"):
            lines.append(
                "  repair: "
                f"attempts={result.get('repair_attempt_count', 0)} "
                f"initial={result.get('initial_status')} | {result.get('initial_reason')}"
            )
        if hud_summary:
            lines.append(hud_summary)
        self._assistant("\n".join(lines))

    def _handle_execution_trace(self, result: dict) -> None:
        self._assistant(format_execution_trace(result))

    def _handle_inspect(self, result: dict) -> None:
        projection = shell_projection_for(result)
        lines = [str(projection.get("compact_message") or f"[b]{result.get('run_id','?')}[/b] ({result.get('status','?')})")]
        if result.get("reason"):
            lines.append(f"  reason: {result['reason']}")
        assets = result.get("assets", [])
        if assets:
            for a in assets[:6]:
                lines.append(f"  {a.get('status','?')}: {a.get('path','?')}")
            if len(assets) > 6:
                lines.append(f"  ...+{len(assets)-6} more")
        self._assistant("\n".join(lines))

    def _handle_list_runs(self, result: dict) -> None:
        runs = result.get("runs", [])
        if not runs:
            self._assistant("No runs found.")
            return
        lines = [f"[b]{len(runs)} runs:[/b]"]
        for r in runs[-10:]:
            projection = shell_projection_for(r)
            if projection.get("compact_message"):
                lines.append(f"  {projection['compact_message']}")
                continue
            st = r.get("status", "?")
            color = "green" if st == "completed" else "red" if st in ("denied","halted") else "dim"
            lines.append(f"  [{color}]{st:10}[/{color}] {r.get('run_id','?')}")
        self._assistant("\n".join(lines))


def run_tui(
    workspace: Path | None = None,
    model: str | None = None,
    provider_kind: str | None = None,
) -> None:
    """Launch the OneCode TUI."""
    app = OneCodeApp(workspace=workspace, model=model, provider_kind=provider_kind)
    app.run()

# OneCode TUI & Web Gateway Design Contract

Date: 2026-11-15 (supersedes the 2026-05-28 "OneWord" draft)
Scope: `src/onecode/tui`, `src/onecode/web`
Status: Approved visual direction

> **History / 历史说明**：This file previously carried the working title
> "OneWord v0.1.0-alpha". The product name is **OneCode** and the shipped
> version is `1.5.0`. The historical title is recorded here, and nowhere else
> in the active documentation.

## Source

The TUI is inspired by the provided terminal welcome-screen references, and all
product content must read as **OneCode**. The Web Gateway must use the same
product language and the shared dark terminal palette. Do not show Claude Code,
Opus, CLAUDE.md, or `/buddy` copy in the OneCode interface.

## Visual Language

- Dark terminal canvas with warm orange accents and muted gray secondary text.
- Monospace-first typography, compact density, and rectangular terminal framing.
- Thin orange borders for the welcome frame and vertical divider.
- Welcome content should not use long horizontal divider rules inside the panel.
- Text should feel like a practical Chinese terminal tool, not a marketing page.
- The logo is a compact colorful circular ring made from terminal block characters.

## Startup Layout

The first screen should show a welcome panel at the top of the chat log:

- Header: `OneCode v1.5.0 — Bounded Autonomous Kernel`
- Left column: colorful circular ring logo.
- Right column: `接入大模型`, API-key status, `运行路径`, `快速开始`, and `最近活动`.
- Quick-start copy: `输入 /help 查看 OneCode 指令与接入工具集`.
- Empty activity copy: `暂无最近活动记录`.

## Chat Layout

- User messages use a leading prompt marker and bold/high-contrast text.
- Assistant messages use a quiet left border or framed terminal surface, not a heavy card.
- System/status messages remain muted and compact.
- Result summaries keep existing semantic colors for success, warning, and error.
- Chat behavior, command routing, model calls, kernel execution, and workspace semantics must remain unchanged.
- Missing API key warning: `提示: 未检测到 OPENAI_API_KEY。AI 对话功能已禁用，但本地接入命令仍可正常执行。`

## Responsive Behavior

The TUI must remain readable in narrow terminal widths. The welcome content can stack or truncate gracefully, but it must not break command input or hide the footer.

## Implementation Base

Use the existing Python Textual application. Restyle and extend the current widgets instead of replacing the TUI framework or changing kernel logic.

## Web Gateway

The local Web Gateway is a compact operator console, not a marketing page. It should use the shared dark terminal palette, warm orange primary accent, muted secondary text, rectangular surfaces, and monospace typography from the TUI.

- Keep the first viewport focused on the adjudication tool: input, result, actions, and service status.
- Use restrained borders and flat surfaces instead of card stacks, glow effects, or decorative gradients.
- Keep labels concise and operational. Copy should explain state and action, not advertise features.
- Preserve the current API behavior, route shape, authentication boundary, and local preview semantics.
- If HTML remains inline HTML inside `src/onecode/web/api.py`, keep the markup small and covered by tests. If it grows beyond a compact console, move the page to a dedicated template/static asset layer before adding more UI states.

## Kernel Approval & Verification Grade Contract

### Authoritative Approval Vocabulary (`approval_mode`)

- `approval_mode` (`"strict"` or `"scoped_auto"`) is the single authoritative contract across model planning (`approval_plans.py`), execution guardrails (`execution_guardrails.py`), and terminal session execution (`terminal_loop.py`).
- Under `strict`: any workspace mutation (`write_text`, `patch_text`), `run_command`, `git_commit`, `mcp.*` call, or step in `review`/`manual` mode requires explicit approval.
- Under `scoped_auto`:
  - **Auto-approved writes**: relative non-hidden paths inside workspace code/test directories (`src/`, `tests/`, `lib/`, `app/`, `pkg/`, `packages/`, `scripts/`) and root `.py` files, excluding hidden/dot segments, `..`, `docs/`, and control-plane files (`pyproject.toml`, `Makefile`, `Dockerfile`, `setup.py`, `setup.cfg`, `LICENSE`, `README.md`, `CHANGELOG.md`, `SECURITY.md`, `CONTRIBUTING.md`).
  - **Auto-approved commands**: non-destructive workspace commands (including verification commands such as `python3 -m unittest`) permitted by `ToolCapabilityPolicy.evaluate(ExecutionScope.PATCH_GUARDED, "command", ...)`.
  - **Still requires approval**: `git_commit`, `mcp.*`, `docs/` or control-plane writes, `manual` steps, and any destructive command rejected by `PATCH_GUARDED`.

### Unified Verification Progress Score & Repair FSM

- Repair progression (`_finish_verified_task`, `_apply_scored_repair`, `_deliver_best_repair`) consumes a unified progress score `[0.0, 1.0]` from `host_reward` when present, or derived from graded `VerifierResult` pass/total test counts (`unittest` / `pytest`) when `host_reward` is absent.
- Ungraded results (`is_ungraded_verifier_result`, including `sandbox_required` and `no_unittest_collected`) never produce a passing score or trigger `deliverable`, and never count as regressions (`DIAGNOSE` without advancing `flat_rounds`).
- Repair transitions follow four explicit signals: `DIAGNOSE` (ungraded / non-quantitative failure), `GATE` (safety / approval rejection), `PROGRESS` (strict score increase updates incremental `best_snapshot`), and `PIVOT` (regression restores `best_snapshot` while flat rounds advance `flat_rounds` toward `stalled_progress` guidance).

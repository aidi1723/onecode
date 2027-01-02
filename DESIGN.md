# OneCode Web Gateway & LibreChat Shell Design Contract

Date: 2026-12-24 (supersedes the 2026-11-15 TUI & Web draft)
Scope: `src/onecode/web`
Status: Approved visual direction

> **History / 历史说明**：This file previously carried the working title
> "OneWord v0.1.0-alpha" and later covered the removed Textual TUI. The product
> name is **OneCode**, the shipped version is `1.9.12`, and interactive web chat
> is provided externally through **LibreChat v0.8.9** over `onecode serve`.

## Source

The self-built Textual TUI has been retired in `v1.6.0` in favor of CLI
automation (`onecode run-model` / `run` / `inspect`) and the external **LibreChat
v0.8.9** web shell connected via `onecode serve` / `onecode shell`. The Web
Gateway uses a shared dark terminal palette and concise operational product
language. Do not show Claude Code, Opus, CLAUDE.md, or `/buddy` copy in the
OneCode interface.

## Visual Language

- Dark terminal canvas with warm orange accents and muted gray secondary text.
- Monospace-first typography, compact density, and rectangular terminal framing.
- Thin orange borders for primary status framing.
- Text should feel like a practical engineering operator console, not a marketing page.

## Shell Bridge (`LibreChat v0.8.9`)

- `onecode shell` targets upstream `LibreChat v0.8.9` (`librechat.onecode.yaml` `version: 1.3.19`, `titleConvo: true` with Simplified Chinese `titlePrompt` including `{convo}`, `SCHEDULES_SINGLE_PROCESS=true`, `ENDPOINTS=custom,agents`) as a separate checkout (`ONECODE_LIBRECHAT_DIR`) and enables `projects`, `toolCallPreviews`, `mcpServers.onecode` (11-tool stdio MCP server with Chinese descriptions and `notifications/progress` streaming via `_meta.progressToken`), idempotent pre-seeded default Chinese agent `OneCode 内核助手` (synced on workspace change via `PATCH /api/agents/{id}`), and locked-down `endpoints.agents` (`capabilities: ['tools', 'ask_user_question', 'tool_intents']`, NO `execute_code`/`web_search`/`file_search`). Full Simplified Chinese UI localization is reproducibly applied via `scripts/apply_librechat_zh_hans.py` and `scripts/librechat_zh_hans_overlay.json`.
- `endpoints.agents.toolApproval` enables native approval popups (`enabled: true`, `mode: default`, `allowAlways: false`, `checkpointer: mongo`) auto-allowing read-only inspection tools and asking confirmation before `onecode_run_task`, `onecode_resume`, `onecode_verify`, `onecode_sandbox`, and `onecode_recover_workspace`.
- `onecode shell` configures `ONECODE_AGENT_MODE=terminal`, `ONECODE_APPROVAL_MODE=scoped_auto`, `ONECODE_EXECUTION_SCOPE=patch_guarded`, `ONECODE_ROLLBACK_ON_FAILURE=1`, and `ONECODE_STREAM_CHAT=1` by default (standalone `onecode serve` stays fail-closed at `approval_mode="strict"`).
- `/v1/chat/completions` forwards OpenAI `tools`/`tool_calls` (streaming & non-streaming) for LibreChat Agents without exposing upstream API keys, defaults coding chats to `agent_mode="terminal"` (honoring explicit overrides), tightens `read_task` to `read_only`, guards title-generation prompts, carries prior turns, emits standard unnamed OpenAI SSE `data:` chunks, and handles stateless `/help`, `/status`, `/runs`, `/inspect`, `/doctor`, `/verifiers`, `/verify`, `/use`, `/phased`, `/readonly`, `/run`, `/resume`, and `/recover` controls.

## Web Gateway

The local Web Gateway is a compact operator console, not a marketing page. It should use the shared dark terminal palette, warm orange primary accent, muted secondary text, rectangular surfaces, and monospace typography.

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

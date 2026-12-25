# OneCode CLI Reference

This reference documents the supported OneCode command-line entrypoints (`onecode` or `python3 -m onecode`).

## 1. Core Execution Commands

### `onecode run-model`
Run the autonomous coding loop against a workspace using a configured model provider:

```bash
onecode run-model "Implement module foo and pass unit tests" \
  --workspace ./my-project \
  --run-id task-01 \
  --agent-mode terminal \
  --execution-scope full_terminal \
  --max-turns 20 \
  --verifier python-unittest \
  --approve
```

Key options:
- `--agent-mode {classic,terminal,phased_terminal}`: Select deterministic multi-turn terminal execution or two-phase read/patch orchestration (`--phased`).
- `--execution-scope {read_only,patch_guarded,full_terminal}`: Restrict what file writes and commands the runtime permits.
- `--verifier VERIFIER` / `--verifier-policy PATH`: Enforce isolated sandbox test validation before permitting `deliverable` completion.
- `--rollback-on-failure`: Automatically restore modified files to pre-run snapshot state if the session halts without completing.
- `--provider {responses,chat,openai-compatible,compatible,qwen,dashscope,deepseek,kimi,moonshot,zhipu,glm}`, `--model`, `--endpoint`, `--api-key`, `--http-timeout-seconds`.

### `onecode run`
Run bounded single-turn write/patch/command actions with checkpointing and resume support:

```bash
# Write one or multiple assets
onecode run "write asset" \
  --workspace ./my-project \
  --run-id demo-run \
  --write-path src/demo.py \
  --write-content "value = 1\n"

# Resume idempotently from an earlier checkpoint
onecode run "resume asset" \
  --workspace ./my-project \
  --run-id demo-resume \
  --resume-from demo-run \
  --write-path src/demo.py \
  --write-content "value = 1\n"
```

Key options: `--write-text PATH=CONTENT`, `--patch-path`, `--search-block`, `--replace-block`, `--intent-type`, `--command`, `--max-write-bytes`, `--max-actions`, `--completed-evidence-mode {full,wal}`, `--evidence-durability {strict,relaxed}`.

Resume skips a prior write only when the requested content matches the recorded
digest and the current file still matches it. Patch resumption additionally
requires matching search and replacement input digests. A different input is
not skipped merely because it targets the same path.

For bounded kernel actions, `http_timeout` revokes permission to commit managed
`PathGuard` writes and patches before returning. A worker that later resumes
cannot overwrite a subsequent run. File preparation and `fsync` do not block
revocation; an already entered final filesystem commit finishes first, so the
reported timeout can exceed its configured duration while that commit finishes.
Changes committed before revocation are not automatically rolled back. This
mechanism does not stop Python threads, arbitrary direct filesystem writes,
shell commands, subprocesses, or external side effects. Independent threads
created by an action must explicitly propagate its context to retain this
managed-write protection.

### `onecode run-plan` & `onecode run-execution-plan`
Execute declarative JSON asset/patch plans (`run-plan`) or approved command step plans (`run-execution-plan`):

```bash
onecode init-verifier-policy --workspace ./my-project --preset python-unittest
onecode run-plan \
  --workspace ./my-project \
  --run-id plan-01 \
  --plan ./plan.json \
  --verifier python-unittest
```

`run-plan` also supports automated repair retries via `--repair-model`, `--repair-provider`, `--repair-endpoint`, and `--max-repair-attempts`.

`run-execution-plan` generates a run ID when omitted and returns it as `run_id`.
For `--resume-from`, use a new destination run ID and the same plan: the signed
operation journal binds the plan digest, step ID, call index and call-input
digest. Completed effectful calls are reused; reads are performed again. A
started or failed effectful call with no proven completion stops with
`resume_effect_unresolved` for reconciliation instead of automatic replay.
Missing/corrupt source evidence, changed plans and changed final write artifacts
also stop before new business effects. Historical runs without operation
identity cannot be automatically resumed through this execution-plan path.

Repeating the same plan under an existing run ID is refused. A different plan
may append to the same run only when prior effects are resolved; its signed
previous journal is archived and effective artifact receipts are retained.
Archived history is validated on resume (maximum 100 prior revisions).

## 2. Audit, Diagnostics, and Evidence Inspection

Full-evidence runs keep checkpoints and finalization records under
`<workspace>/.onecode/runs/<run-id>/`. Terminal runs finalize normal completed,
halted and exhausted outcomes in the authenticated global WAL; `inspect`
reports their explicit verification and rollback evidence. Execution plans
also keep a signed `execution-operations.json`, with a durable started record
before each dispatched call. This plan journal does not establish a general
transaction across arbitrary subprocess or external-service effects.

Classic finalization separates the current task counts from cumulative
`checkpoint_*` history. Repaired asset digests describe the selected final
revision. Terminal deletions carry an explicit absence receipt; recreated files
and symlink components do not satisfy it.

- `onecode inspect --workspace ./my-project --run-id <id>`: Inspect run status, ledger integrity, and SHA-256 evidence chain continuity.
- `onecode list-runs --workspace ./my-project`: List all recorded runs in a workspace.
- `onecode doctor [--production]`: Run built-in boundary checks (`write_text`, `resume_skip`, `sovereignty_breach`, `http_timeout`, `project_context`, `runtime_config`, `skill_context`, `recovery_policy`, `deployment_boundary`).
- `onecode math-audit`: Inspect the deterministic 64-state transition table (`56` self-loop fixed points, `8` energy-decreasing edges) and Lyapunov invariants.
- `onecode audit-self`: Run end-to-end self-audit across CLI/provider/compile/unit/doctor checks.
- `onecode sandbox-smoke`: Verify isolated Docker container test execution (network disabled).
- `onecode list-verifier-presets`: List built-in verifier presets (`python-unittest`, etc.).

## 3. Configuration, Approvals, and Interactive Interfaces

- `onecode config {show,set-model,discover-models}`: View active configuration hierarchies or configure default and ordered fallback model endpoints (`set-model --fallback-endpoint URL --fallback-api-key KEY [--fallback-model MODEL] [--fallback-provider PROVIDER]`, or `--clear-fallbacks`). Stored fallback credentials are redacted in `config show` and public status views.
- `onecode approvals`: Manage pending human-in-the-loop approval requests.
- `onecode serve [--host 127.0.0.1] [--port 19080]`: Serve the OneCode Agent OpenAI-compatible HTTP API with `ONECODE_API_TOKEN` authentication (`/` API summary, `/health`, `/v1/models`, `/v1/chat/completions`, defaulting to `agent_mode=terminal`, OpenAI `tools`/`tool_calls` passthrough, standard OpenAI `data:` SSE streaming, `read_task -> read_only`, multi-turn context carryover, title-prompt guard, and stateless `/help`, `/status`, `/runs`, `/inspect`, `/doctor`, `/verifiers`, `/verify`, `/use`, `/phased`, `/readonly`, `/run`, `/resume`, `/recover` controls).
- `onecode shell` & `onecode shell-status`: Manage external **LibreChat `v0.8.9`** web shell integration (`librechat.onecode.yaml` `version: 1.3.19`, `ENDPOINTS=custom,agents`, `projects`, `toolCallPreviews`, `mcpServers.onecode` stdio server with Chinese descriptions and `notifications/progress` streaming, native Chinese `toolApproval` popup with `allowAlways: false` and MongoDB `checkpointer`, idempotent pre-seeded `OneCode 内核助手` default agent synced on workspace change via `PATCH /api/agents/{id}`, `titleConvo: true` with Simplified Chinese `titlePrompt`, `SCHEDULES_SINGLE_PROCESS=true`, `ONECODE_AGENT_MODE=terminal`, `ONECODE_APPROVAL_MODE=scoped_auto`, `ONECODE_EXECUTION_SCOPE=patch_guarded`, `ONECODE_ROLLBACK_ON_FAILURE=1`, `ONECODE_STREAM_CHAT=1`) when `ONECODE_LIBRECHAT_DIR` or an adjacent checkout is configured. Apply the reproducible 2,685-key Simplified Chinese UI overlay with `python3 scripts/apply_librechat_zh_hans.py --librechat-dir <path>`.
- `onecode shell-schema`: Print the public structured `shell_projection` contract schema.
- `onecode mcp [--config --target {claude,cursor,goose,librechat}]`: Run the 11-tool stdio MCP server (`onecode_ledger`, `onecode_sandbox`, `onecode_verify`, `onecode_doctor`, `onecode_locate`, `onecode_audit`, `onecode_inspect`, `onecode_verifier_presets`, `onecode_run_task`, `onecode_resume`, `onecode_recover_workspace`) or emit client config snippets.

## 4. Key Environment Variables

| Variable | Purpose |
| :--- | :--- |
| `ONECODE_API_KEY` | Primary API key for `run-model` providers |
| `ONECODE_AGENT_MODE` | Default agent mode for CLI and Web API (`terminal`, `phased_terminal`, `classic`; Web API defaults to `terminal`) |
| `ONECODE_APPROVAL_MODE` | Approval mode for Web/kernel runs (`strict` default on bare `onecode serve`; `scoped_auto` default in `onecode shell`) |
| `ONECODE_EXECUTION_SCOPE` | Execution scope (`read_only`, `patch_guarded`, `full_terminal`; `onecode shell` defaults to `patch_guarded`, and `read_task` always tightens to `read_only`) |
| `ONECODE_ROLLBACK_ON_FAILURE` | Set to `1` to automatically roll back modified workspace files on halted/blocked runs (`1` by default in `onecode shell`) |
| `ONECODE_STREAM_CHAT=1` | Enable native SSE streaming to prevent upstream gateway origin timeouts (e.g. HTTP 524) |
| `ONECODE_FALLBACK_ENDPOINTS` | Optional JSON array of ordered fallback endpoint objects (`[{"endpoint":"...","api_key":"...","model":"...","provider":"..."}]`); takes precedence over legacy `ONECODE_FALLBACK_ENDPOINT` and stored `fallback_endpoints` |
| `ONECODE_ENABLE_MILESTONES` | Set to `1` to force phased `MILESTONES_JSON` orchestration on smaller tasks (or `0` to disable automatic milestone splitting) |
| `ONECODE_SEND_TEMPERATURE` | Set to `1` to forward dynamic kernel `temperature` values on non-reasoning OpenAI-compatible chat/responses models |
| `ONECODE_API_TOKEN` | Bearer token required by `onecode serve` |
| `ONECODE_RUN_COMMAND_SANDBOX` | Sandbox policy for shell commands (`auto`, `docker`, `host`) |
| `ONECODE_LIBRECHAT_DIR` | Path override for the LibreChat web shell directory |
| `ONECODE_DISTILLED_DATASET_PATHS` | Optional colon-separated paths for local offline evaluation datasets |

# Security Policy

## Supported Versions

Security support currently applies to the active public release line (`1.9.x`, current release `1.9.12`).

## Reporting A Vulnerability

Please report security vulnerabilities privately via **GitHub Private Security Advisories** in your repository fork or upstream mirror:
- `https://github.com/<owner>/<repo>/security/advisories/new`

Do not file public issues for vulnerabilities that could expose local files,
credentials, model provider keys, or workspace data.

## Current Security Boundary

OneCode is a local kernel. These controls are enforced in the current tree:

- workspace path checks reject traversal, case-variant sensitive paths, symlinks, and `.onecode/` writes
- model-planned writes and commands on the web resume path require explicit approval; standalone `onecode serve` defaults to `approval_mode="strict"` while local `onecode shell` sets `ONECODE_APPROVAL_MODE=scoped_auto`, `ONECODE_EXECUTION_SCOPE=patch_guarded`, and `ONECODE_ROLLBACK_ON_FAILURE=1` (read queries always tighten to `read_only`)
- `onecode mcp` tools (`onecode_run_task`, `onecode_resume`, `onecode_inspect`, `onecode_verify`, etc.) enforce `ONECODE_ALLOWED_WORKSPACE_ROOTS`, never return API keys, and under LibreChat `v0.8.9` lock `endpoints.agents.capabilities` to `['tools', 'ask_user_question', 'tool_intents']` with `toolApproval.allowAlways: false` requiring explicit popup approval before execution tools run
- approval plans are authenticated with a private HMAC key under `ONECODE_HOME`
- verifier commands cannot impersonate Python by path, and verifier processes do not inherit API keys
- local HTTP requests must target the loopback listener (`127.0.0.1`, `localhost`, `[::1]`) with a matching bound port to block DNS rebinding (`SEC-17`); non-JSON content types are rejected. Cross-host access to `onecode serve` must sit behind an authenticated reverse proxy that forwards a loopback `Host` header
- changing a model endpoint's host does not reuse the stored API key
- shell startup rejects published default passwords (`dev-local-token` and `OneCode123!`)

`onecode doctor` reports this boundary in the `deployment_boundary` check.
`production_ready` is true only when Docker is available for command execution,
`ONECODE_ALLOW_UNAUTHENTICATED` is off, and an API token is set. When
`ONECODE_API_TOKEN` is unset, a mode `0600` file at `$ONECODE_HOME/shell/api-token`
supplies that token. An empty environment value does not, and a file that allows
group or world access does not count.
By default, `run_command` fails closed with `sandbox_required` when Docker is unavailable instead of silently falling back to the host. Setting `ONECODE_RUN_COMMAND_SANDBOX=host` explicitly opts into host execution, which is intended only for a trusted local workspace — never for untrusted repositories or a network-facing deployment.

## Command Firewall & Isolation Boundaries

OneCode enforces defense-in-depth across multiple layers:
1. **OS Sandbox Layer (Primary Container Boundary)**: Complete system and network isolation requires Docker (`--network none`, `--cap-drop ALL`, `--read-only`, `PYTHONSAFEPATH=1`, non-root user, read-only protected mounts). Without Docker (`host` fallback mode), commands execute directly on the host machine.
2. **Filesystem Boundary (`PathGuard`)**: Hard lexical containment, directory symlink jailbreak rejection, and sensitive credential masking.
3. **Command Pattern Firewall (`ToolCapabilityPolicy`)**: A heuristic token and regex-based filter designed to catch common accidental destructive commands (e.g. `rm -rf /`, `mkfs`, forkbombs, recursive sensitive file scans).

> **Important Boundary Note**: Pattern and token firewalls provide heuristic defense-in-depth against scripted mistakes, but **heuristic string filtering is not a complete semantic shell interpreter**. Obfuscated payloads (such as encoded strings piped to a shell interpreter, indirect environment variable expansions, or inline interpreter scripts) cannot be guaranteed to be blocked by regex patterns alone. Therefore, running untrusted model commands requires enabling Docker isolation (`onecode doctor -> production_ready: true`). Host mode is strictly for trusted local developers.

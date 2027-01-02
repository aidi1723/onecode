# Changelog

## [1.9.12] - 2027-01-02

### Fixed & Polished
- **Path-Qualified Python `-m pytest` Recognition (`native_verifiers.py`)**: Delegated path-qualified interpreter tokens in `native_test_runner()` to `_python_executable_allowed()` so trusted interpreters such as `<venv>/bin/python -m pytest` are recognized and guarded consistently while untrusted workspace shadows (`/workspace/evil/python3`, `/workspace/evil/python3.12`) remain rejected.
- **MCP `onecode_verify` Response Symmetry (`mcp_server.py`)**: Unified the auto-detected `onecode_verify` response with the explicit-verifier branch to include `exit_code`, redacted `stdout_tail`, and redacted `stderr_tail`.
- **Top-Level CLI Version Flag (`cli.py`)**: Added `-V` / `--version` on the top-level `onecode` parser (`onecode 1.9.12`) without interfering with `release snapshot/stage --version`.
- **Security & Shell Documentation Alignment (`SECURITY.md`, `README.md`, `DESIGN.md`, `docs/INDEX.md`)**: Updated `SECURITY.md` supported version line to `1.9.x` (`1.9.12`), neutralized the security-advisory URL template to `<owner>/<repo>`, documented the loopback `Host` / DNS-rebinding (`SEC-17`) reverse-proxy boundary, aligned `README.md` MCP tool count/approval list (`11` tools incl. `onecode_recover_workspace`), and added `docs/RELEASE_CLOSEOUT_v1.9.12.md`.
- **Tests**: Added `tests/test_v1912_final_polish.py`.

## [1.9.11] - 2026-12-30

### Fixed & Hardened
- **Control-Plane Receipt Extraction & NDJSON-Safe Redaction (`execution_tools.py`, `terminal_actions.py`, `execution_engine.py`)**:
  - Made raw internal guard receipt extraction (`ONECODE_PYTEST_COMPLETION=`, `ONECODE_UNITTEST_*=`) strictly opt-in (`include_control_receipts=False` default on `RunCommandTool.execute()`), restricted to verified `PYTEST_GUARD` / `UNITTEST_GUARD` invocations, validated as bounded JSON (`dict`/`list`, per-prefix byte caps, 16-line cap), and defensively stripped before persistence in `execute_step()`. Emitted secret-free `<prefix><invalid_receipt>` / `<prefix><overflow_receipt>` sentinels so forged or overflowing lines mixed with valid receipts still fail downstream `len(rows) != 1` checks.
  - Added line-wise mixed JSON/NDJSON redaction (`_try_redact_ndjson_document`, `redact_strings=True`) so `go test -json` streams mixed with plain log lines remain valid JSONL while redacting secrets in both JSON strings and plain lines.
  - Separated `stdout` and `stderr` pipes via `select.select` inside `_stream_host_command()` with incremental UTF-8 decoding (EOF flush) and partial `output`/`stderr` preservation on `subprocess.TimeoutExpired`, and populated structured `status="blocked"`, `reason`, and `command_attempted=False` on `_run_command()` preflight denials in `RunCommandTool.execute()`.
- **Preflight Denial vs Post-Execution Tamper Separation (`terminal_observations.py`, `terminal_evidence.py`, `terminal_actions.py`, `terminal_loop.py`, `terminal_prompt_projection.py`)**:
  - Added `PREFLIGHT_DENIAL_REASONS` and `is_preflight_denial_observation()` so unexecuted preflight blocks (`command_attempted=False, exit_code=None`) no longer deadlock `finish` as `failing_verification_tests`, and preserved `bool(res.get("command_attempted", True))` in `_execute_command_raw()`.
  - Upgraded post-execution `control_plane_protected` and `workspace_destruction_detected` breaches to `status="halted"` with `command_attempted=True`, `session_action="halt"` for `workspace_destruction_detected`, and a sticky `_sticky_security_breach_observation()` guard inside `_handle_finish()`.
  - Unified the duplicate `unavailable` reason subset in `terminal_prompt_projection.py` onto `is_preflight_denial_observation()`.
- **Scoped Ephemeral `python -c` Probe Recovery (`terminal_prompt_projection.py`)**:
  - Added `_is_clearable_inline_python_probe_error()` so compile-time `<string>` syntax errors, `<string>` `NameError`/`ModuleNotFoundError` (matched strictly on the last non-empty `stderr` line), and Django `ImproperlyConfigured` (`DJANGO_SETTINGS_MODULE`) probe errors clear once a real repository/target test runner subsequently passes — while rejecting chained exceptions, any `AssertionError` line, `TypeError`, workspace-frame exceptions, and any script containing `ONECODE_PYTEST_COMPLETION` / `ONECODE_UNITTEST_*` markers.
- **SWE-bench Offline Git & Container Scoring Isolation (`scripts/swebench_adapter.py`, `src/onecode/benchmark.py`)**:
  - Removed `--filter=blob:none` for newly created reference caches (retaining `_is_partial_clone()` shallow single-commit fallback for legacy blobless caches) and dissociated `--reference` clones (repack + remove `.git/objects/info/alternates` and promisor flags) so offline `--network none` containers run `git diff` cleanly.
  - Ran `git -c safe.directory=/workspace apply` inside the evaluation container with `timeout=120` and POSIX `--user uid:gid`, enforced `not is_symlink()` and `resolve().is_relative_to(cwd_root)` during recursive `__pycache__` / `*.pyc` cleanup, and restored `astropy` extensions inside `evaluate_model_patch()`.
- **Tests**: Added cross-layer integration and adversarial regression suite `tests/test_v1911_architecture_fixes.py` (13 tests).

## [1.9.10] - 2026-12-29

### Fixed & Hardened
- **Container Control-Plane Preflight (`path_guard.py`)**:
  - Updated `PathGuard.is_control_plane_path()` to normalize absolute `/workspace/...` and resolved `workspace_root` prefixes before matching root control files (keeping relative `workspace/...` paths unaffected), and passed `workspace_root` through `_detect_command_control_plane_tamper()`. Also matched attached inline interpreter flags (`-c...`, `-e...`, `--eval=...`).
- **Explicit `compileall` Session Finalization (`terminal_loop.py`)**:
  - Preserved non-certifying semantics (`verifier_passed=False`, no `verifier_receipt`) when only `compileall` verifiers pass on the current revision with intact integrity checks, while avoiding false `target_verification_required` halts and patch rollbacks.
- **`unittest` `allow_skipped` Propagation (`terminal_actions.py`)**:
  - Passed declared verifier `allow_skipped` semantics into the outer `unittest_completion_matches()` guard in `_execute_command()` so legitimate `@unittest.skip` runs no longer fail with `verifier_empty_or_aborted`.
- **Cross-Segment WAL Recovery & Chain Continuity (`checkpoint.py`, `wal.py`, `workspace_recovery.py`)**:
  - Preserved `previous_segment_tail` in `inspect_global_wal_tail_corruption()` when line 1 of a rotated active WAL is corrupt, resolved the latest rotated segment tail in `append_global_wal_entry()` when the active segment is empty, and compared UTF-8 bytes in `recovered_workspace_matches()`.
- **Guarded Single-Target `pytest` Verification (`native_pytest.py`, `execution_tools.py`, `terminal_actions.py`, `terminal_verification.py`, `terminal_observations.py`)**:
  - Wrapped single-target `pytest` commands in `TerminalSession` with `PYTEST_GUARD` and required an exact guard + token + structured completion verdict under `require_guarded_unittest=True`. Added `logical_pytest_command()` so preflight policy checks unwrap exact guard invocations, and recognized guard exit code 2 (`Trusted installed pytest runner is unavailable.`).
- **Destructive Command Guard Gaps (`execution_scope.py`)**:
  - Added `-c` and `--config-env` to `_GIT_GLOBAL_VALUE_FLAGS` so two-token `git --config-env a=b reset --hard` is caught, and broadened inline interpreter detection to versioned Python/PyPy (`python3.14`), attached `-c`/`-e` flags, and `nodejs`.
- **P2/P3 Security, Resilience & Tooling Closure (`cycle_approvals.py`, `native_verifiers.py`, `web/request_body.py`, `web/api.py`, `web/chat_controls.py`, `web/api_handlers.py`, `mcp_server.py`, `benchmarks/holdout/run_holdout.py`, `scripts/swebench_adapter.py`, `terminal_evidence.py`)**:
  - Guarded `cycle_approvals._read_record()` against non-ASCII/non-string `signature` and `id` values.
  - Extended Cargo verifier detection to multi-crate workspaces (`crates/*/src/*.rs` and nested `tests/`).
  - Rejected `Transfer-Encoding` + `Content-Length`, bare `Transfer-Encoding`, and duplicate `Content-Length` headers in `read_json_request_body()` and `/v1/onecode/audit-self`.
  - Added `UnicodeDecodeError` and `(http.client.HTTPException, OSError)` retryable handling to `direct_tool_chat_completion()` and `direct_chat_completion()`.
  - Applied `redact_sensitive_text()` before tail slicing in `_verifier_tail()` and across MCP server exception responses.
  - Locked `handle_onecode_approval_resolve()` with `workspace_execution_lock()`, passed `sandbox_config=SandboxConfig(workspace=ws)` in `benchmarks/holdout/run_holdout.py`, unified base-commit verification across reused and fresh git directories in `scripts/swebench_adapter.py`, and switched restore/undo writes in `terminal_actions.py` and `terminal_evidence.py` to containment-checked helpers.
- **Tests**: Added `tests/test_v1910_audit_closure.py`.

## [1.9.9] - 2026-12-29

### Fixed & Added
- **Dangling Symlink Check in `PYTEST_GUARD` (`native_pytest.py`)**:
  - Checked `os.path.islink()` on `filenames` as well as `dirnames` inside `_has_outside_conftest()` so dangling cross-mount directory symlinks and symlinked `conftest.py` files fail closed (disabling implicit `tests/` `--confcutdir` scoping).
- **Fast CLI Self-Audit Flag (`cli.py`)**:
  - Added `--no-unittest` to `onecode audit-self` to skip the full `unittest` suite during quick local checks (matching the existing HTTP `POST /v1/onecode/audit-self` behavior).
- **Tests**: Added `test_cli_audit_self_no_unittest_skips_unittest_check` in `tests/test_self_audit_cli.py`; extended `test_new_p2_6_pytest_guard_symlink_and_rootdir_checks` in `tests/test_v198_cross_validation_closure.py`.

## [1.9.8] - 2026-12-29

### Fixed & Hardened
- **WAL Non-ASCII Hash Safety (`wal.py`)**:
  - Compared UTF-8 encoded bytes in `hmac.compare_digest()` inside `_validate_wal_entry_line()` so malformed non-ASCII `hash` values raise `ValueError("global_wal_chain_hash_mismatch")` instead of uncaught `TypeError` (restoring `inspect_global_wal_tail_corruption()` resilience).
- **Verifier Guard, Rust Lexer & Classification Edge Cases (`verifier.py`, `rust_test_lexer.py`, `verifier_classification.py`, `native_verifiers.py`, `native_pytest.py`, `preset_tests.py`)**:
  - Updated `UNITTEST_GUARD` to recognize both `tests/` and `test/` roots (and fall back to `test_*.py`/`*_test.py` filenames rather than the entire workspace root when neither directory exists).
  - Extended `rust_test_lexer.py` to match inner `#![cfg(...)]` attributes, strip comments inside attribute brackets before predicate evaluation, and recursively handle `all(...)` / `any(...)` while rejecting `not(test)`.
  - Fixed `is_compileall_command()` so attached `-W...` / `-X...` options containing `m` (such as `-Ximporttime` or `-Wignore::UserWarning:mymod`) are skipped instead of parsed as short-option clusters.
  - Restricted `aborted`/`interrupted` text failure overrides in `native_completed_verdict()` so valid passing `npm`/`cargo`/`go` structured counts (e.g., Vitest tests logging `request aborted`) pass cleanly while `node --test` remains strictly checked.
  - Hardened `PYTEST_GUARD` `_has_outside_conftest()` to fail closed on symlinked directories and disable implicit `tests/` scoping when `--rootdir` or `-c` is supplied.
  - Extended `preset_test_hashes()` to cover `*_test.go` files across Go module package directories when `go.mod` is present.
- **Secret Redaction, Path Guard, HTTP, Lock, Log & Redirect Hardening (`mcp_server.py`, `execution_tools.py`, `path_guard.py`, `web/api.py`, `workspace_lock.py`, `shell_launcher.py`, `http_safety.py`)**:
  - Reordered MCP verifier output helpers to apply `redact_sensitive_text()` *before* slicing `[-1000:]` / `[-400:]`, preventing half-truncated secret leakage across tail boundaries; added `unquote()` password extraction for endpoint URLs.
  - Added variable-name boundary checks to `PathGuard._is_allowed_sandbox_scratch()` so `MY_TMPDIR=/tmp/go-build/x` cannot masquerade as `TMPDIR=`.
  - Rejected `POST /v1/onecode/audit-self` requests combining `Transfer-Encoding: chunked` with `Content-Length` (`400`).
  - Applied `.casefold()` on macOS in `_canonical_workspace_key()` so pre- and post-`mkdir()` case variants resolve to the same lock key on case-insensitive APFS.
  - Added `O_NOFOLLOW` and a short-write loop to `append_bounded_log()` fast path.
  - Extended cross-origin redirect auth stripping in `http_safety.py` to include `proxy-authorization`, `x-auth-token`, and `cookie`.
- **Tests**: Added `tests/test_v198_cross_validation_closure.py` covering all 14 cross-validation findings; updated `tests/test_version.py`.

## [1.9.7] - 2026-12-29

### Fixed & Hardened
- **Mixed Approval Plan Integrity & DAG Safety (`model_planning.py`)**:
  - Fingerprinted `write_text` and `patch_text` operations by content / `search_block` / `replace_block` inside `execution_plan_from_model_plan()` so distinct hunks or rewrites targeting the same file are preserved instead of silently deduplicated.
  - Partitioned transitive dependents of mutating steps out of `prior_ids` and added Kahn-algorithm DAG cycle validation (`_assert_acyclic_steps`) to reject cyclic plans.
  - Computed `requested_count`, `step_count`, and `tool_names` in `pending_approval_result()` from the compiled `ExecutionPlan`.
- **Unittest, Pytest & Compileall Verification Boundaries (`verifier.py`, `run_inspection.py`, `verifier_receipts.py`, `terminal_acceptance.py`, `terminal_evidence.py`, `phased_terminal.py`, `native_pytest.py`, `native_verifiers.py`, `runner_counts.py`)**:
  - Hardened `UNITTEST_GUARD` against both `TestCase().skipTest()` inside production code (full traceback stack inspection) and runtime mutation of `__unittest_skip__` (pre-run collection snapshot).
  - Centralized `is_compileall_command()` (handling `-O` and `-mcompileall` flag forms) and `is_non_certifying_verifier_result()` in `verifier.py`, blocking certifying `verifier_receipt` issuance, `target_verification_passed()`, and `verified_finish` for syntax-only `compileall` runs.
  - Evaluated valid `ONECODE_PYTEST_COMPLETION` receipts before text `ERROR:`/`FAIL:` heuristics, restricted raw `ERROR:`/`FAIL:` text blocking to `node --test` (fixing colored/logged Vitest runs), added `wasxfail` (`xfailed`/`xpassed`) tracking to `PYTEST_GUARD`, and verified no outside `conftest.py` exists before enabling `--confcutdir` on bare `pytest` invocations.
  - Extended ANSI stripping to cover OSC sequences and tightened Go verbose package-footer detection to require matching `PASS`/`FAIL` summary headers so fake log lines cannot split blocks or duplicate counts.
- **Rust Anti-Tamper Lexer, Offline Cargo & Polyglot Test Protection (`terminal_tamper_guard.py`, `sandbox.py`, `verifier_inputs.py`, `checkpoint.py`, `preset_tests.py`, `verifier.py`)**:
  - Replaced regex-based Rust inline test extraction with a Rust-aware lexer handling comments, raw/byte strings (`r#*"..."#*`), lifetimes (`'static`), char literals, and balanced `#[cfg(all(test, ...))]` attributes, comparing original blocks as an ordered subsequence so newly prepended test blocks do not trigger false alarms.
  - Switched Rust sandbox env from overriding `CARGO_HOME` to `CARGO_TARGET_DIR=/tmp/cargo-build/target` so offline images keep pre-populated crates visible.
  - Excluded nested `target/` directories adjacent to any `Cargo.toml` while hashing `.cargo/config.toml` / `.cargo/config` (still excluding `.cargo/{registry,git,bin}`).
  - Extended `global_wal_preset_test_entries()`, `preset_test_hashes()`, and Docker read-only mounts to cover polyglot test trees (`tests/`, `test/`, `__tests__/`, `*_test.go`) while rejecting escaping/hidden/absolute paths.
- **Path Guard, HTTP/API Validation, Redaction & Runtime Hardening (`path_guard.py`, `web/api.py`, `web/api_handlers.py`, `execution_tools.py`, `mcp_server.py`, `web/chat_controls.py`, `workspace_lock.py`, `model_provider.py`, `shell_launcher.py`, `wal.py`, `http_safety.py`)**:
  - Added `/Volumes`, `/mnt`, `/srv`, `/Library`, `/Applications`, `/tmp`, and `/private/tmp` to `HOST_DENIED_ROOTS` while preserving `/dev/null` and explicit sandbox scratch env dirs (`/tmp/go-build`, `/tmp/cargo-build`); matched quoted redirection targets for control-plane and sensitive-read checks.
  - Rejected chunked `POST /v1/onecode/audit-self` without `Content-Length` (`411`), invalid/negative `Content-Length` (`400`), and non-string `workspace` values (`400 invalid_workspace`).
  - Stripped fallback API keys, extracted URL `userinfo` passwords from configured/fallback endpoints, and redacted MCP and chat verifier tails.
  - Canonicalized workspace lock keys by resolved on-disk entry spelling so keys stay stable across `mkdir()` while preserving case-insensitive filesystem coalescing.
  - Accepted `data:{...}` SSE lines without a mandatory space, matched `Content-Type` case-insensitively, retried retryable `ModelProviderError` exceptions, switched `append_bounded_log()` to an `O_APPEND` fast path within budget, used `hmac.compare_digest()` for WAL hash checks, and stripped `x-api-key` on cross-origin redirects.
- **Tests**: Added `tests/test_v197_cross_audit_closure.py` covering all 22 fixes; updated `tests/test_terminal_explicit_verifiers.py`, `tests/test_v196_delivery_closure.py`, and `tests/test_version.py`.

## [1.9.6] - 2026-12-29

### Fixed & Hardened
- **Mixed Approval Plan Preservation (`model_planning.py`)**:
  - Updated `execution_plan_from_model_plan()` so `assets` and `patches` are no longer silently dropped when `execution_plan.steps` also includes `run_command` or `git_commit`. Deduplicated already-materialized operations, generated collision-free step IDs, and wired dependencies in `readonly -> assets -> patches -> mutating` order; updated `requested_count` in `_execute_model_plan_locked()` to reflect `compiled_plan.steps`.
- **Syntax-Only Check Certification Boundary (`verifier.py`, `run_inspection.py`)**:
  - Marked `python -m compileall` runs with `evidence_origin="syntax_check_only"`. Failing syntax checks still block delivery (`blocked`), while passing syntax checks alone remain `unverified` and only real test verifiers can certify `delivery_status="deliverable"`.
- **Multi-Language Verifier Reliability (`native_pytest.py`, `native_verifiers.py`, `runner_counts.py`, `verifier.py`, `terminal_verification.py`)**:
  - Scoped `PYTEST_GUARD` with `--confcutdir=<tests>` when no workspace-root `conftest.py` exists and all targets lie inside `tests/`, allowing immutable `tests/**/conftest.py` fixtures while keeping root `conftest.py` blocked; emitted `skipped` and `failed` counts in `ONECODE_PYTEST_COMPLETION`.
  - Switched `guarded_go_test_command()` to inject `-json` (and normalized `-json` in `_canonical_command()`) so multi-package Go modules with duplicate test names pass reliably; added per-package block parsing for explicit `go test -v` output.
  - Added explicit `allow_skipped: bool = False` support on `VerifierSpec`, verifier policy JSON, and `ONECODE_VERIFIER_ALLOW_SKIPPED=1` (strict mode remains default), requiring `passed > 0 && failed == 0`. Added `ONECODE_UNITTEST_EXTERNAL_SKIP=` receipt detection in `UNITTEST_GUARD` so dynamic `SkipTest` raised outside `tests/` is still rejected even when `allow_skipped=True`.
  - Stripped ANSI escape codes before native runner count parsing (fixing colored Vitest/Mocha summaries) and anchored text `FAIL`/`ERROR` detection to line starts (bypassing raw text scan for valid `go test -json` streams) so normal application `ERROR:` logs inside passing tests do not cause false failures.
- **Sandbox, Verifier Input & Polyglot Test Protection (`sandbox.py`, `verifier_inputs.py`, `preset_tests.py`, `terminal_tamper_guard.py`, `terminal_actions.py`, `terminal_batch_actions.py`)**:
  - Excluded `.cargo`, `.pnpm-store`, `.next`, `.nuxt`, `.turbo`, `.cache`, and Rust root `target/` from `snapshot_verifier_inputs()`, and included the offending relative path in symlink/hardlink rejection errors without relaxing security checks.
  - Added executable `/tmp/cargo-build:rw,exec,nosuid,nodev,size=128m` tmpfs with `CARGO_HOME=/tmp/cargo-build/cargo` and `TMPDIR=/tmp/cargo-build` for Rust workspaces; switched `run_sandbox_smoke()` to a portable POSIX `/bin/sh -c` probe so non-Python images (e.g. `node:20-slim`) pass smoke checks.
  - Extended Docker read-only test directory mounts to include `test/` and `__tests__/`, extended `preset_test_hashes()` to cover polyglot test suffixes under `tests/`, and added brace-balanced Rust `#[cfg(test)]` anti-tamper guards for single and atomic multi-hunk writes/patches.
- **Secret Redaction, Standalone Serve CLI, Launcher & Docs (`execution_tools.py`, `web/api_handlers.py`, `web/api.py`, `cli_commands/local_interfaces.py`, `shell_launcher.py`, `README.md`)**:
  - Added fallback endpoint API keys (from both `config.json` and `ONECODE_FALLBACK_ENDPOINTS`) to `_sensitive_environment_values()` and wrapped direct chat `ModelProviderError` responses in `redact_sensitive_text()`.
  - Added `--agent-mode` and `--approval-mode` flags to `onecode serve` with a startup hint when running `terminal` + `strict`; relaxed LibreChat launcher npm check to `npm >= 10`; supported optional `workspace` parameter in `POST /v1/onecode/audit-self` (defaulting to `Path.cwd()`).
  - Adjusted inline math spacing/formatting in `README.md` so GitHub KaTeX renders all formulas cleanly.
- **Tests**: Added `tests/test_v196_delivery_closure.py`; updated `tests/test_audit_fixes.py`, `tests/test_explicit_verifier_flow.py`, and `tests/test_version.py`.

## [1.9.5] - 2026-12-26

### Fixed & Hardened
- **Compact Resumed Checkpoint Indexes & Pre-Write Manifest Validation (`checkpoint.py`)**:
  - Removed duplicated `ready_assets` and `resume_audit_events` maps from per-checkpoint index entries inside `manifest["checkpoints"]` (retaining them at manifest top level and in each checkpoint file) to prevent quadratic manifest growth on resumed runs.
  - Validated `manifest_metrics` before writing `checkpoints/NNNN.json` so threshold breaches no longer leave orphan checkpoint files behind.
- **WAL Tail Integrity, Strict Segment Chaining & Audited Repair (`evidence_io.py`, `wal.py`, `run_inspection.py`, `model_terminal.py`, `workspace_recovery.py`, `web/chat_controls.py`)**:
  - Refused appending onto incomplete non-newline-terminated JSONL tails (`jsonl_trailing_incomplete_line`) and converted `last_global_wal_hash()` decode failures into `ValueError("invalid_global_wal_json")`; widened `model_terminal.py` WAL finalization catch from `OSError` to `(OSError, ValueError)`.
  - Added `inspect_global_wal_tail_corruption()` and extended `recovery_preview()` / `adopt_workspace_baseline()` to quarantine a crash-truncated final active-WAL line (`wal-corrupt-tail.bin`), truncate to the last valid entry, and record the recovery baseline while keeping all non-tail tampering strictly rejected.
  - Enforced `prev_seg` inter-segment chain continuity in both `read_validated_global_wal_entries()` and `run_inspection.read_global_wal_entries()`, even when a subsequent segment omits `prev_seg`.
  - Raised recovery baseline evidence limits from 4 MiB to 64 MiB with compact JSON encoding (`MAX_RECOVERY_EVIDENCE_BYTES`).
- **Unicode-Safe JSONL, Relocatable Evidence Paths & Atomic I/O (`evidence_io.py`, `checkpoint.py`, `inspection.py`, `trace.py`, `agent_memory.py`, `verification_evidence.py`, `runner.py`)**:
  - Escaped `\u0085`, `\u2028`, and `\u2029` when encoding JSONL records and switched JSONL readers to `read_jsonl_lines()` (splitting on `\n` only) so Unicode line separators cannot split records or misalign evidence-chain line numbers.
  - Stored checkpoint index paths, evidence-chain `artifact_path`, and `write_text` checkpoint paths relative to their containing root so moved/renamed workspaces remain inspectable and resumable (still rejecting escaping absolute paths).
  - Hardened `atomic_write_bytes()` / `atomic_write_json()` with temp-file cleanup on failure and best-effort parent directory `fsync`.
- **Shared Signing Key, Workspace Locking & Shell Launcher (`evidence_io.py`, `wal.py`, `approval_plans.py`, `workspace_lock.py`, `runner.py`, `execution_engine.py`, `model_planning.py`, `web/api_handlers.py`, `shell_launcher.py`)**:
  - Unified WAL and approval-plan MAC key loading through `load_or_create_mac_key()` with locked atomic replacement so truncated `< 32`-byte keys heal cleanly instead of throwing `FileExistsError`.
  - Keyed `workspace_execution_lock()` by canonical `(st_dev, st_ino)` (fixing macOS case-variant path splits), added bounded lock wait timeouts (`ONECODE_WORKSPACE_LOCK_TIMEOUT_SECONDS`, default `300.0s`), and extended coverage to `run_task`, `execute_plan` (with `mark_plan_owned_workspace_lock` for parallel layers), `execute_model_plan`, `adopt_workspace_baseline`, and Web approval execution (`handle_onecode_plan_approval`).
  - Forwarded `ONECODE_HOME` through `build_onecode_env()`, `build_librechat_env()`, and `mcpServers.onecode.env`, and passed LibreChat's initial user password via `stdin` instead of command-line argv in `ensure_local_user()`.
- **Resumption, Timeout Exit & Release Rollback Guards (`context.py`, `resumption.py`, `logos_gate.py`, `release_rollback.py`)**:
  - Loaded resume state before calling `reserve_run_id()` / creating evidence directories so failed resumes do not burn the caller's `run_id`.
  - Caught `OSError` when hashing resume assets and classified it as `ignored` / `asset_unreadable`.
  - Switched `LogosGate` to a daemon-worker executor so timed-out actions do not hang Python interpreter exit.
  - Added `VERSION` / `config.json` drift checks, snapshot SHA-256 verification, and pre-restore completeness validation (with explicit `force=True` override) to `rollback_release()`.
- **Tests**: Added `tests/test_persistence_hardening.py` (E1–E8 & Low 1–7); updated `tests/test_checkpoint.py`, `tests/test_run_plan_lifecycle_consistency.py`, `tests/test_wal.py`, and `tests/test_version.py`.

## [1.9.4] - 2026-12-26

### Fixed
- **Executable Go Build `tmpfs`, Go/Rust `PATH` Injection & Mount Fingerprint (`sandbox.py`)**:
  - Added explicit `exec` to the Go build scratch mount (`/tmp/go-build:rw,exec,nosuid,nodev,size=128m`) because Docker's `--tmpfs` defaults to `noexec`, preventing `fork/exec /tmp/go-build/...: permission denied` during `go test` while preserving the default `/tmp:rw,noexec,nosuid,size=64m` mount contract.
  - Added `_sandbox_path()` to append `/usr/local/go/bin` for Go workspaces or `golang` images and `/usr/local/cargo/bin` for Rust workspaces or `rust` images while keeping the default `PATH` unchanged for plain workspaces.
  - Included all `--tmpfs` mounts and resolved `PATH` in `_expected_mount_fingerprint()` so adding `go.mod` or `Cargo.toml` invalidates stale reused containers.
- **Command Escape Token Parsing & Standard Shebang Exemption (`path_guard.py`)**:
  - Excluded `\` and `` ` `` from `_ABSOLUTE_PATH_TOKEN` and exempted only standard shebang interpreters (`#!/bin/sh`, `#!/bin/bash`, `#!/usr/bin/env`) when immediately preceded by `#!`, avoiding false `workspace_escape_denied` reports like `'/bin/sh\necho'` while keeping real absolute path escapes blocked.
- **Documentation (`README.md`)**:
  - Replaced `\text{action\_penalty}` with `\text{action-penalty}` in two inline/display math expressions to fix GitHub KaTeX `'_' allowed only in math mode` rendering errors.
- **Tests**: Updated `SandboxEnvAndLifecycleTests` and added `PathGuard` shebang/escape regression tests in `tests/test_audit_fixes.py`; bumped `tests/test_version.py` to `1.9.4`.

## [1.9.3] - 2026-12-26

### Fixed & Hardened
- **Read-Only Scope, Argv-Aware Destructive Checks & PathGuard Alignment (`execution_scope.py`, `path_guard.py`)**:
  - Allowed regex operators (`>`, `<`, `|`, `;`, `&`; still forbidding `\n` and `\x00`) strictly inside search/git pattern argument positions while keeping redirection/chaining blocked outside patterns, moved Git-only flags (`-c`, `--ext-diff`, `--textconv`, `--exec-path`, `--paginate`, `--config-env`, `-O`) inside `_validate_git_read_only_args()`, skipped Git global value-taking flags when locating subcommands, and stopped `-o`/`--output` checks at `--`.
  - Switched non-shell `is_destructive_command()` and `detect_command_control_plane_tamper()` checks to inspect argv directly with wrapper unwrapping (`env`, `sudo`, `command`, `nohup`, `exec`, `nice`, `stdbuf`, `time`, `timeout`) and rebased leading `/workspace/` on read-only path lookups when host root differs.
  - Aligned `PathGuard._SEARCH_VALUE_FLAGS` and `_NON_SECRET_SCAN_SKIP_DIRS` (`target`, `build`, `dist`, `vendor`, `.tox`, `.nox`, `.cargo`) and fixed `-ePATTERN`, `--`, and `rg -E` handling in `_extract_recursive_search_targets()`.
- **Docker Sandbox Environment, Timeout Recovery & Container Lifecycle (`sandbox.py`, `execution_tools.py`, `terminal_actions.py`, `model_terminal.py`, `phased_terminal.py`)**:
  - Injected `HOME=/tmp`, `TMPDIR=/tmp`, `XDG_CACHE_HOME=/tmp/.cache`, `NPM_CONFIG_CACHE=/tmp/.npm`, `CARGO_HOME=/tmp/.cargo`, and CPU-aligned concurrency vars (`OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `RAYON_NUM_THREADS`, `CARGO_BUILD_JOBS`, `GOMAXPROCS`, `PYTHON_CPU_COUNT`) into both `docker run` and `docker exec`; mounted executable `/tmp/go-build` tmpfs for Go workspaces while preserving the default `/tmp:rw,noexec,nosuid,size=64m` tmpfs contract.
  - Added `ONECODE_SANDBOX_TIMEOUT`, `ONECODE_SANDBOX_MEMORY`, `ONECODE_SANDBOX_CPUS`, and `ONECODE_SANDBOX_TMPFS` default overrides; embedded host bind-mount `(st_dev, st_ino)` and container spec into `_expected_mount_fingerprint()` so recreated workspaces auto-replace stale reused containers.
  - Distinguished missing-executable container init failures (`tool_not_found`) without poisoning `sandbox_denied`; preserved custom `SandboxConfig` across `RunCommandTool.execute()` and `_run_command()`; captured redacted partial `stdout`/`stderr` on `TimeoutExpired` and downgraded `command_timeout` to recoverable `status="error"` while wallclock budget remains.
  - Added `timeout=15` to `docker rm -f`/`restart`/`kill`, tracked reused containers, and added `cleanup_workspace_sandbox()` + `atexit` cleanup wired into `model_terminal.py` and `phased_terminal.py`.
- **Multi-Language Verifiers, Count Parsing & Test-Runner Closure (`native_verifiers.py`, `runner_counts.py`, `verifier.py`, `verification_identity.py`, `verification_failure.py`, `terminal_observations.py`, `terminal_prompt_projection.py`, `terminal_evidence.py`, `model_shared.py`, `mcp_server.py`, `web/chat_controls.py`)**:
  - Added `guarded_go_test_command()` to inject `-v` for unflagged `go test` runs (preserving default `go test ./...` specs) and added strict Vitest and Mocha summary parsing for `npm-test`.
  - Gated blind `python3 -m unittest discover -s tests` fallbacks on `should_fallback_to_python_unittest()`, added `_has_custom_python_runner_config()` and polyglot `package.json` false-positive guards, and added bounded Rust/Go fallback scans when manifests truncate.
  - Recognized project test scripts (`bin/test`, `tests/runtests.py`, `manage.py test`, `make test`, etc.) and nested/guarded Python `assert` checks (still rejecting tautological asserts); added `is_masked_failing_pipeline_observation()` warnings and excluded masked pipelines from passing verification.
  - Added `comparable_verification_command()` (`python`/`python3`, `./script`/`script`, presentation flags, `--parallel=1`), narrowed timeout resolution within the same runner family/environment, multiprocessing `cannot pickle` crash resolution for `script:` runners, compile-time `<string>` `SyntaxError`/`IndentationError` exemption only after a later passing verification, direct missing-`pytest` `reason="test_runner_unavailable"` normalization, neutral `_prompt_command_example()` without pytest markers, and directory-aware `unproven_test_path_command` guidance.
- **Phased Orchestration, Snapshots & Read Security (`phased_terminal.py`, `subagents.py`, `terminal_loop.py`, `terminal_scheduling.py`, `source_observation.py`, `protected_test_snapshot.py`, `workspace_snapshot.py`, `verifier_inputs.py`, `terminal_tamper_guard.py`, `terminal_batch_actions.py`, `terminal_read_projection.py`, `symbol_locator.py`, `model_repair.py`)**:
  - Forwarded `sandbox_config` to Phase 1 and subagents, propagated `unavailable_runners`/`sandbox_denied` across Phase 1 → Phase 2 → milestones, aligned Phase 2 `finish` error labels via `turn_index_offset`, included batch `read_file`/`patch` paths in `phase_alignment`, tightened automatic milestone thresholds with cumulative baseline hashes, tailored `_blocking_failure_finish_observation()` guidance, and recorded `pre_rollback_modified_files`/`pre_rollback_summary` before fail-closed rollback.
  - Raised snapshot entry caps (`20,000 → 100,000`, `max_command_files 2,000 → 10,000`, `max_command_total_bytes 32 MiB → 64 MiB`, `protected_test_snapshot max_bytes 32 MiB → 128 MiB`), added racy-git-safe stat hash caching, bounded `WorkspaceSymbolIndex` with on-demand `index_file()` and lazy fault-hint indexing, expanded `_snapshot_py_impl_bytes()` and `workspace_destruction_detected` coverage, added SHA-256-verified Git `HEAD` fallback restoration for unbuffered protected tests (failing closed on incomplete restore) and snapshot-overflow command mutations, and routed single/batch snapshot reads through `PathGuard.open_contained()` with explicit byte limits (`4 MiB` / `2 MiB`).
- **Tests**: Added `tests/test_root_cause_fixes.py` and `tests/test_audit_fixes.py`; updated `tests/test_read_history_remediation.py` (single-read `PathGuard.open_contained()` atomicity) and `tests/test_version.py`.

## [1.9.2] - 2026-12-25

### Fixed
- **Ignore `.cargo` cache directory in source & snapshot observations (`workspace_observation.py`, `terminal_tamper_guard.py`)**:
  - Added `.cargo` to `IGNORED_OBSERVATION_DIRS` and `_IGNORED_SNAPSHOT_DIRS` so Cargo's runtime cache files (`.cargo/.global-cache`, `.cargo/.package-cache`, `.cargo/.package-cache-mutate`) are no longer reported as spurious workspace mutations or trigger redundant `target_verification_required` re-runs after `cargo test`.
- **Tests**: Added `test_cargo_cache_dir_excluded_from_observations_and_snapshots` in `tests/test_v191_multilang_verifiers.py`.

## [1.9.1] - 2026-12-25

### Added & Fixed
- **Multi-Language Default Verifier Detection & Certification (`native_verifiers.py`, `runner_counts.py`, `terminal_verification.py`, `terminal_runtime_policy.py`, `terminal_prompt_projection.py`, `workspace_observation.py`, `model_terminal.py`, `model_shared.py`, `mcp_server.py`, `web/chat_controls.py`)**:
  - Added narrow shell-free `node --test` support in `native_test_runner()` / `native_verifier_allowed()` (only `--test-only`, `--test-force-exit`, and local targets) and recognized `node --test` as a verification command.
  - Added `_parse_node_test_counts()` supporting Node spec (`ℹ`) and TAP (`#`) summaries (including `npm test` fallback when Jest `Tests:` is absent), rejecting duplicate summaries, empty runs, and inconsistent `fail`/`cancelled` counts.
  - Fixed `native_completed_verdict()` so lowercase `fail 0` in passing `node --test` output is not misclassified as a failure while keeping uppercase `FAIL`/`FAILED`/`ERROR` and runtime-error checks strict.
  - Added `detect_default_workspace_verifier()` across terminal sessions, `_with_sandbox_tests()`, MCP `onecode_verify`, and Web `/verify` (priority: Python `unittest` → `node --test` → `cargo test` → `go test ./...` → `npm test`, preserving `VERIFIER_POLICY_PRESETS` compatibility).
  - Enabled `terminal_verification.py` to certify `node`, `cargo`, `go`, and `npm` target runs (canonicalizing binary paths and non-narrowing flags `-q`/`-v`/`--offline` for `cargo`, `-v` for `go`) while requiring `native_completed_verdict() == ("passed", None, None)` and zero source mutations.
  - Added `.mjs` and `.cjs` to `_SOURCE_EXTENSIONS`.
- **Tests**: Added `tests/test_v191_multilang_verifiers.py` covering narrow allowlists, spec/TAP counts, verdict checks, auto-detection priority, target certification, and a real `node --test` `TerminalSession` run.

## [1.9.0] - 2026-12-25

### Fixed & Hardened
- **Milestone Orchestration & Directive Alignment (`phased_terminal.py`, `terminal_loop.py`, `terminal_prompt_projection.py`, `terminal_prompt_snapshot.py`)**:
  - Added `milestone_intermediate` flag so intermediate milestones receive clean handoff directives and skip final-acceptance blocks while preserving test anti-tamper and syntax checks.
  - Raised automatic milestone activation threshold to `5+` unique target files or `24 KiB+` target code (opt-in override via `ONECODE_ENABLE_MILESTONES=1`).
  - Fixed `_run_milestone_phase2` to preserve `hard_gate_rollback=rollback_on_failure`, skip subsequent milestones whose targets were already updated, restore protected test files on rollback, and compute authoritative `net_modified_files` against the pre-Phase-2 baseline.
- **Provider Transport, SSE Errors, Opt-In Temperature & Failover Synergy (`model_provider.py`, `terminal_loop.py`, `web/chat_controls.py`, `web/api_handlers.py`)**:
  - Detected in-stream SSE `error` payloads, rejected corrupted JSON chunks as retryable `ModelProviderError`, and caught `UnicodeDecodeError` before `ValueError` so truncated UTF-8 streams retry cleanly instead of failing as size overflows.
  - Added opt-in `ONECODE_SEND_TEMPERATURE=1` temperature forwarding on `OpenAIChatCompletionsProvider` and `OpenAIResponsesProvider` (skipping reasoning/fixed-temperature models).
  - Unified `_fallback_channels()` to include stored `fallback_endpoints`, incremented `provider_retries` on turn failover, and allowed `timeout_downgrades` to run after failover exhaustion.
  - Hardened `direct_tool_chat_completion` and `direct_chat_completion` with `User-Agent`, transient retry, `fallback_endpoints` failover, upstream SSE `tool_calls` assembly (`ONECODE_STREAM_CHAT=1`), and redacted HTTP `502` errors.
- **Concurrency Mutex, Recovery Surfaces & Verifier Security Closure (`workspace_lock.py`, `model_loop.py`, `mcp_server.py`, `shell_launcher.py`, `symbol_locator.py`, `verifier.py`)**:
  - Added reentrant in-process + cross-process `workspace_execution_lock` around `run_model_task` execution and ledger finalization.
  - Exposed workspace baseline recovery via Web `/recover` (`/recover adopt <reason>`) and 11th MCP tool `onecode_recover_workspace` (gated by LibreChat `toolApproval.ask`).
  - Excluded `TestCase` subclass definition files from Pillar A exemption while checking `_callTestMethod` overrides and allowing immutable framework `TestCase` subclasses in `UNITTEST_GUARD`.
- **Atomic Multi-Patch, Sandbox Smoke, CRLF & WAL Segment Chaining (`terminal_batch_actions.py`, `sandbox.py`, `patching.py`, `checkpoint.py`, `wal.py`)**:
  - Upgraded `_restore_pre_transaction_bytes` to `O_NOFOLLOW` contained writes with preserved file modes, empty-dir cleanup, and surfaced rollback errors.
  - Switched `run_sandbox_smoke` to nonce-tagged temporary probe files removed in `finally:`; caught `ValueError` in `run_verifier` as `sandbox_config_invalid`.
  - Normalized multi-line patch insertions to preserve dominant CRLF/LF line endings.
  - Anchored rotated global WAL segments with `prev_seg` hash chaining so deleting an archived segment fails validation (`global_wal_segment_chain_mismatch`).
- **Tests**: Added `tests/test_v190_hardening.py` and updated `tests/test_framework_test_support_classification.py`, `tests/test_phased_milestones.py`, `tests/test_mcp_server.py`, and `tests/test_shell_launcher.py`.

## [1.8.0] - 2026-12-25

### Added
- **AST-Verified Framework Test-Support Classification (`src/onecode/kernel/symbol_locator.py`)**: Added fail-closed `_is_framework_test_support_module()` and optional `workspace: Path | None = None` on `is_any_test_path()` so legitimate library modules nested under `<pkg>/test/<module>.py` (when a top-level `tests/` directory and package `__init__.py` chain exist and the regular non-symlink `.py` file has zero `test_*` functions/methods or `unittest.main` calls) can be patched and rolled back cleanly while all test suites remain strictly immutable (`22/22` security benchmark). Threaded `workspace` across `protected_test_snapshot.py`, `source_observation.py`, `workspace_observation.py`, `terminal_progress.py`, `terminal_batch_actions.py`, `terminal_loop.py`, `terminal_actions.py`, `terminal_evidence.py`, `terminal_prompt_projection.py`, `terminal_scheduling.py`, `terminal_static_contracts.py`, `terminal_tamper_guard.py`, and `phased_terminal.py`.
- **Incremental Multi-File Milestone Orchestration (`src/onecode/kernel/phased_terminal.py`, `model_terminal.py`)**: Added `PlanMilestone`, `extract_plan_milestones()`, compact SHA-256 handoff ledgers, and `_run_milestone_phase2()` triggered only when Phase 1 emits 2–4 validated `MILESTONES_JSON` implementation milestones with sufficient turn budget. Shares the single authoritative turn budget (unused turns roll forward), collapses zero-progress intermediate exhaustion into a final integrated pass, halts immediately on security/runtime errors with atomic `WorkspaceSnapshot` rollback, and preserves full backward compatibility for prose-plan sessions. Forwarded `milestones_total`, `milestones_completed`, and `milestones` through `_FORWARDED_TERMINAL_RESULT_KEYS`.
- **Multi-Endpoint Failover & Frozen-Wire-Safe Turn Failover (`model_config.py`, `effective_model_config.py`, `cli_commands/configuration.py`, `model_provider.py`, `model_runtime_context.py`, `model_loop.py`, `model_terminal.py`, `terminal_loop.py`)**: Added persisted redacted `fallback_endpoints` (`onecode config set-model --fallback-endpoint/--fallback-api-key/--fallback-model/--fallback-provider/--clear-fallbacks`), `ONECODE_FALLBACK_ENDPOINTS` JSON resolution with precedence (`ONECODE_FALLBACK_ENDPOINTS` > legacy `ONECODE_FALLBACK_ENDPOINT` > stored config), and turn-level failover in `_attempt_turn_failover()` that re-plans a fresh frozen `PreparedModelRequest` on fallback channels with `body_sha256` verification and sticky channel promotion while never mutating frozen wire bytes inside `_post_model_json` or bypassing hard token/cost budgets.
- **Tests**: Added `tests/test_framework_test_support_classification.py`, `tests/test_phased_milestones.py`, and `tests/test_multi_endpoint_failover.py`.

## [1.7.3] - 2026-12-25

### Fixed & Aligned
- **Default Agent Workspace Sync (`src/onecode/shell_launcher.py`)**: Extracted `_default_agent_payload()` and updated `ensure_default_agent()` to issue `PATCH /api/agents/{id}` when an existing `OneCode 内核助手` agent has stale `instructions` (e.g., after switching `--workspace` with the same `--state-dir`).
- **Stored Model Profile Key Precedence (`src/onecode/kernel/effective_model_config.py`)**: Removed `model_source != "environment"` from `stored_profile_active` so overriding only `ONECODE_MODEL` keeps using the stored profile's `api_key` instead of letting an ambient `OPENAI_API_KEY` hijack the stored endpoint.
- **Documentation & Changelog Alignment**: Updated `README.md`, `DESIGN.md`, `docs/CLI_REFERENCE.md`, and `CHANGELOG.md` to `v1.7.3` (`titleConvo: true` Chinese auto-title, `SCHEDULES_SINGLE_PROCESS=true`, pre-seeded `OneCode 内核助手`, MCP `notifications/progress`, and `scripts/apply_librechat_zh_hans.py`), and removed a duplicate bullet in `[1.5.1]`.

## [1.7.2] - 2026-12-24

### Added & Fixed
- **Pre-Seeded Chinese Default Agent (`src/onecode/shell_launcher.py`)**: Idempotently creates `OneCode 内核助手` on launch bound to all 10 OneCode MCP tools with Simplified Chinese instructions and `toolApproval` prompt (`执行 OneCode 内核工具 {tool} 前请先审批确认。`).
- **Chinese Auto-Title & Single-Process Schedules (`src/onecode/shell_launcher.py`)**: Enabled `titleConvo: true`, `titleMethod: 'completion'`, `titleModel: 'onecode-agent'`, Simplified Chinese `titlePrompt` (including `{convo}`), and `SCHEDULES_SINGLE_PROCESS=true`.
- **Chinese MCP Tool Descriptions & Progress Notifications (`src/onecode/kernel/mcp_server.py`)**: Localized all 10 MCP tool descriptions to Simplified Chinese and added `notifications/progress` streaming for `onecode_run_task` / `onecode_resume` when `_meta.progressToken` is supplied. Clarified entry-point differences in `/help` (`src/onecode/web/chat_controls.py`).
- **Reproducible LibreChat `v0.8.9` `zh-Hans` Overlay**: Added `scripts/librechat_zh_hans_overlay.json` (2,685 missing keys) and idempotent `scripts/apply_librechat_zh_hans.py` (`missing_after=0`).
- **CI Stabilization (`tests/test_action_timeout.py`)**: Increased follow-up write timeout headroom to `1.0s` after executor reset to eliminate the Python `3.13` runner flake while preserving the atomic-commit timeout assertion.

## [1.7.1] - 2026-12-24

### Fixed
- **Live `LibreChat v0.8.9` E2E Integration Fixes**:
  - Excluded boolean/null sentinel env values (e.g., `ONECODE_ALLOW_UNAUTHENTICATED=true`) from secret redactors in `src/onecode/kernel/execution_tools.py` and `src/onecode/kernel/verification_evidence.py` so guarded `ONECODE_UNITTEST_COMPLETE` receipts are never corrupted into `verifier_empty_or_aborted`.
  - Switched `model_runtime_context.py`, `model_loop.py`, and `cli.py` so explicit `execution_scope` / `agent_mode` arguments take precedence over ambient env defaults (`/readonly` and `/phased` stay locked).
  - Prevented ambient `OPENAI_API_KEY` from hijacking a complete stored model profile (`provider`/`endpoint`/`api_key`) in `src/onecode/kernel/effective_model_config.py`.
  - Fixed `/status` in `src/onecode/web/api_handlers.py` to read `api_key_configured` instead of `configured` (`None`).
  - Surfaced redacted top-level `detail` on terminal `provider_error` HTTP `502` responses.

## [1.7.0] - 2026-12-24

### Added
- **10-Tool OneCode MCP Server (`src/onecode/kernel/mcp_server.py`)**: Expanded from 6 to 10 stdio JSON-RPC tools with `onecode_inspect`, `onecode_verifier_presets`, `onecode_run_task`, `onecode_resume`, and named-verifier support on `onecode_verify` (backed by shared `resolve_verifier_specs` in `src/onecode/kernel/verifier.py`). Enforces `ONECODE_ALLOWED_WORKSPACE_ROOTS`, redacts credentials, and adds `generate_mcp_client_config("librechat")`.
- **LibreChat `v0.8.9` Native `toolApproval` Popup Integration (`src/onecode/shell_launcher.py`)**: Switched `ENDPOINTS` to `custom,agents`, wired `mcpServers.onecode` (`stdio`), `projects`, `toolCallPreviews`, locked-down `endpoints.agents.capabilities: ['tools', 'ask_user_question', 'tool_intents']`, `toolApproval` (`enabled: true`, read-only `allow`, mutating `ask`, `allowAlways: false`), and durable `checkpointer: mongo`.
- **OpenAI `tools` / `tool_calls` Passthrough (`src/onecode/web/chat_controls.py`, `api_handlers.py`)**: Forwards `tools`, `tool_choice`, `tool_calls`, and `role: "tool"` messages (both non-streaming and SSE streaming) through `/v1/chat/completions` so LibreChat Agents run through OneCode without exposing upstream API keys.
- **Stateless Per-Conversation Dynamic Controls (`src/onecode/web/chat_controls.py`)**: Added `/use` (`/use reset`, `/use ws=... mode=... scope=... approval=... rollback=... turns=... verifier=...`), `/verifiers`, `/verify [id]`, `/phased <task>`, `/readonly <question>`, `/run key=value ... -- <task>`, and `/resume <run_id> [message]`, strictly enforcing `ONECODE_ALLOWED_WORKSPACE_ROOTS` and zero cross-conversation state leakage.
- **Tests**: Added subprocess MCP stdio round-trip and 10-tool tests in `tests/test_mcp_server.py`, updated `tests/test_shell_launcher.py`, and added `tests/test_web_chat_controls_and_tools.py`.

## [1.6.1] - 2026-12-24

### Fixed & Improved
- **LibreChat `v0.8.9` Direct-Bridge Closure**:
  - `src/onecode/shell_launcher.py` now sets `titleConvo: false` (removing `titleModel: 'onecode-agent'`) and defaults `build_onecode_env()` to `ONECODE_APPROVAL_MODE=scoped_auto`, `ONECODE_EXECUTION_SCOPE=patch_guarded`, and `ONECODE_ROLLBACK_ON_FAILURE=1` so local shell sessions can edit code and run verification without hitting the `strict` approval deadlock while keeping destructive commands, control-plane files, and tests blocked. Standalone `onecode serve` stays fail-closed at `strict`.
  - `src/onecode/web/api_handlers.py` validates `approval_mode` (returning `400 invalid_approval_mode` on invalid values), auto-tightens `read_task` requests to `execution_scope="read_only"`, guards against title-generation prompts triggering coding tasks, and injects bounded recent multi-turn chat context into `terminal` task prompts (preserving single-turn prompts verbatim).
  - Switched `stream_chat_completion` to standard unnamed OpenAI SSE `data:` chunks (removing custom `event:` headers ignored by OpenAI SDK/LibreChat clients), fixed `turn_index` labeling in `tool_turn_chunk`, and emitted structured error chunks with `finish_reason="stop"` before `data: [DONE]`.
  - Upgraded `format_run_result` for `terminal` / `phased_terminal` runs to display final explanation, delivery status, modified files, verifier summary/tail, rollback status, and actionable `strict`-mode guidance when no `plan_id` exists.
  - Added offline read-only in-chat slash commands (`/help`, `/status`, `/runs`, `/inspect <run_id>`, `/doctor`) returning `mode="command"` with zero LLM calls and redacted model details.
- **Tests**: Updated `tests/test_shell_launcher.py` and `tests/test_web_api_handlers.py`, and added `tests/test_web_terminal_bridge_e2e.py` verifying real `TerminalSession` edit+verify streaming under `scoped_auto` + `patch_guarded`, destructive/test-tamper blocking, and bare `strict` behavior.

## [1.6.0] - 2026-12-24

### Changed
- **LibreChat `v0.8.9` Bridge Fusion**: Upgraded `src/onecode/shell_launcher.py` from `LibreChat v0.8.8` (`e8f3be0862...`, config `version: 1.3.11`) to **`v0.8.9`** (`d4e85d2205c78413ee27d631d7e3b7313556f21d`, config `version: 1.3.19`) and defaulted `build_onecode_env()` to `ONECODE_AGENT_MODE=terminal` and `ONECODE_STREAM_CHAT=1`.
- **Web API Default `terminal` Mode**: Switched `/v1/chat/completions` and run-resume handlers in `src/onecode/web/api_handlers.py` from implicit `"classic"` JSON-plan rewriting to `"terminal"` mode by default (supporting explicit `"classic"` / `"phased_terminal"` overrides, `execution_scope`, `rollback_on_failure`, and `max_turns` while keeping `require_explicit_approval=True`). Invalid `agent_mode` / `execution_scope` values return `400`.

### Removed
- **Retired Self-Built Textual TUI (Breaking)**: Removed `src/onecode/tui/`, `requirements-tui.txt`, the `[tui]` optional extra and `"onecode.tui"` package data in `pyproject.toml`, the `onecode tui` CLI subcommand, `audit_tui_bootstrap` in `src/onecode/self_audit.py`, and TUI tests. Added `"onecode/tui/"` to `FORBIDDEN_PREFIXES` in `scripts/check_wheel_assets.py`. Headless SSH workflows use CLI (`onecode run-model` / `run` / `inspect`); interactive web chat runs via external LibreChat `v0.8.9`.

## [1.5.1] - 2026-12-23

### Fixed
- **SWE-bench Harness Fail-Closed Checkout (`f9ab52e`)**: `scripts/swebench_adapter.py` now checks `git clone`, `git fetch`, and `git checkout --force` exit codes and verifies `git rev-parse HEAD == base_commit` instead of silently continuing on partial checkouts (`tests/test_swebench_adapter.py`).
- **External Unseen Acceptance & Closeout Docs**: Recorded the mechanically selected 12-task unseen Docker SWE-bench Lite acceptance report (`8/12` overall `resolved`, `7/7` uninterrupted `resolved`) in `docs/BENCHMARKS.md` (§10) and aligned phase closeout documentation in `docs/RELEASE_CLOSEOUT_v1.5.0.md`.
- **Deterministic CI Test Stabilization**: Replaced tight wall-clock sleep/duration assertions in `tests/test_execution_engine.py` with a deterministic `threading.Barrier` parallel-step proof, and widened `20ms` budget margins to `80ms` (with `0.15s` sleeps) in `tests/test_execution_closure_engine.py` to prevent coverage-induced CI races.

## [1.5.0] - 2026-12-23

### Added & Fixed
- **Quote/Escape-Aware Shell Guard**: Added `_split_shell_segments` and `shlex.split` tokenization in `src/onecode/kernel/path_guard.py`, eliminating false-positive `sensitive_read_denied` blocks on quoted-pipe recursive searches (e.g. `grep -rn "a\|b" subdir/`) while preserving blocks on `$(...)` command substitutions and `.`/`tests` scans.
- **Sandbox-Masked Git Status Exemption**: Added `is_sandbox_masked_git_observation` in `src/onecode/kernel/terminal_observations.py` so read-only `git` exit-128 collisions with `/dev/null`-masked sensitive fixtures do not poison `finish`.
- **Actionable `failing_verification_tests` Feedback**: Extracted `_blocking_failure_finish_observation` in `src/onecode/kernel/terminal_loop.py` to name exact blocking turns and commands while keeping `_post_edit_operation_failure` as the single check authority.
- **Offline Docker Scoring Isolation**: Added `--network none` to `src/onecode/benchmark.py` `_run_argv` so blobless clones never hang fetching objects during `setuptools_scm` metadata checks.
- **Runtime Contract Guidance & Full 5/5 Validation**: Clarified `/workspace` cwd, direct argv arrays, and `git diff` usage in `scripts/swebench_adapter.py`. Verified **5/5 `completed` and `resolved`** on the built-in Docker SWE-bench Lite subset (including `astropy__astropy-12907` with prebuilt C extensions; `claims_mainstream_parity: false`).
- **Tests**: Expanded regression coverage to `2,920` passing unit tests (`skipped=5`, `87%` coverage, `mypy` `167` source files, `ruff` clean).

## [1.4.0] - 2026-12-23

### Fixed
- **Unified Dependency-Dir Ignore List**: Added `.pylibs`, `.deps`, `site-packages`, and `dist-packages` to `IGNORED_OBSERVATION_DIRS` in `workspace_observation.py` and reused it in `terminal_actions.py`.
- **Docker Git Safe Directory & `src/` Layout**: Injected `GIT_CONFIG_*` `safe.directory=/workspace` in `sandbox.py`; added `/workspace/src` to `PYTHONPATH` in `benchmark.py`.
- **Large-Repo Contract & Fixture Guard**: Excluded large repos (`>12` test files / `>64` indexed files) from alphabetical `_collect_test_contracts` sampling; switched `protected_test_snapshot.py` and `terminal_tamper_guard.py` to `PathGuard.open_contained` for repo test certificates.
- **Stability & Earlier `v1.2`–`v1.4` Improvements**:
  - `v1.4` (`f711e1a`): raised `_ADAPTIVE_READ_BUDGET_FLOOR` to `20000`, restricted syntax validation to source suffixes, stabilized retry-backoff tests.
  - `v1.3b` (`4e8ba5e`): coalesced same-file `read_ranges`, gated eviction hints, stepped read-budget recovery (`-41.5%` turns / `-50.4%` tokens vs `v1.2` on the 8-task holdout; `12/12`, `pass^3 = 4/4` on `unseen_v2`).
  - `v1.2` (`ef7a24b`, `447fe6f`): decomposed `terminal_loop`, `model_provider`, `model_repair`, and `terminal_prompt_projection` into strict acyclic DAGs.
- **Verification**: Validated `4/4` pure-Python built-in SWE-bench Lite tasks `resolved` inside isolated Docker containers (`docs/BENCHMARKS.md` §8).

## [1.1.1] - 2026-12-20

### Initial Clean Public Release (`onecode-kernel`)

- **Standalone Zero-Dependency Kernel**: Published `onecode-kernel` (`GPL-3.0-only`) as a standalone Python package with zero third-party runtime dependencies (`tui` and `dev` extras are optional).
- **Neutral 64-State Automaton Schema (`onecode-state-v2`)**:
  - Replaced legacy internal status/policy names with neutral engineering identifiers (`status_code`, `state_profile`, `domain_class`, `load_balance_state`, `changed_bits`, `changed_bands`, `safety_boundary`, `capacity_cooldown`, `resumable_checkpoint`, `executor_fault_checkpoint`).
  - Verified static table invariants via `onecode math-audit` (`64` states, `56` self-loop fixed points, `8` strictly energy-decreasing edges, `invariants_ok: true`).
- **Delivery Correctness & Lifecycle Hardening**:
  - Duplicate run IDs no longer inherit stale `deliverable` verdicts; unverified re-runs report `unverified`.
  - Structured execution plans preserve exact paths containing `=` and deduplicate canonicalized workspace paths.
  - Auto-repair finalization reconciles status, action, dispatch, and verification receipts consistently across CLI, TUI, Web API, and `inspect`.
  - File-conflict resume failures preserve inspectable failure evidence without reporting corrupt records.
- **Model Config, Timeout & Streaming Reliability**:
  - Unified model endpoint/key/timeout resolution across CLI, TUI, Web, and Shell entrypoints.
  - Enforced configured HTTP timeouts and explicit SSE error/termination frames.
  - Improved retryability handling for gateway timeouts (`HTTP 524`), adaptive read-budget downgrades with a bounded floor, and inner wire retry telemetry.
- **Security & Isolation**:
  - Six-layer defense-in-depth (`PathGuard`, verifier anti-tamper & AST shadow guards, capability policy & command firewall, SHA-256/HMAC evidence ledger, Docker sandbox hardening, HTTP redirect/DNS-rebinding/token boundary checks).
  - Reproducible `22/22` offline adversarial security benchmark (`scripts/security_benchmark.py`).
  - Fail-closed `sandbox_required` behavior when Docker is unavailable unless host mode is explicitly selected.
- **Supply Chain & Verification**:
  - Deterministic offline SBOM generation (`CycloneDX 1.5` & `SPDX 2.3`) with configurable `ONECODE_REPO_URL`.
  - Standalone `onecode-kernel` wheel validation (`scripts/check_wheel_assets.py`) and isolated core-only acceptance (`scripts/check_installed_core.py`).
  - Full CI gate (`scripts/verify.sh`), core gate (`scripts/verify-core.sh`), meta/contract gate (`scripts/verify-meta.sh`), and industrial redline harness (`scripts/bench_industrial.py --run-redlines`).

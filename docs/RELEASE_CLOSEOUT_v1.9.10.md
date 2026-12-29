# OneCode `v1.9.10` Phase Closing Report / 阶段收尾报告

- **Release / Version**: `onecode-kernel` **`v1.9.10`** (annotated tag `v1.9.10` at `1aef56d`)
- **Closeout Date**: `2026-12-29`
- **License**: `GPL-3.0-only` (zero third-party runtime kernel dependencies)
- **Parity Statement**: `claims_mainstream_parity: false`
- **Status**: **Phase Closed / 阶段正式收尾** (all engineering gates, sanitization checks, multi-round security/correctness audits, and live 2-repeat Docker-sandboxed `unseen_v2` validation completed)

---

## 1. Executive Summary / 总结结论

Between `v1.6.0` and `v1.9.10`, OneCode retired its self-built Textual TUI in favor of the external **LibreChat `v0.8.9`** web shell (`onecode shell` / `onecode serve` + 11-tool stdio MCP bridge with native `toolApproval` popups), added multi-language native verifier auto-detection (Python `unittest`/`pytest`, Go, Rust/Cargo workspaces, Node/`npm`), hardened persistence/WAL recovery/workspace locking, closed multiple rounds of deep independent and cross-validated security/correctness audits (`v1.9.5`–`v1.9.10`), and verified true end-to-end Docker container certification on a live 2-repeat `unseen_v2` holdout (**`8/8` container-effective**, **`6/8` pass & `deliverable=True`**, **`6/7` excluding one upstream HTTP `524` timeout**, **`0` test tampering**, **`0` regressions**).

本阶段（`v1.6.0`–`v1.9.10`）完成了自研 Textual TUI 剥离与外部 **LibreChat `v0.8.9`** 外壳融合（`onecode shell` / `onecode serve` + 11 工具 MCP 与原生审批弹窗），补齐了多语言原生验证器自动探测（Python `unittest`/`pytest`、Go、Rust/Cargo Workspace、Node/`npm`），加固了持久化/WAL 跨段恢复与工作区互斥锁，并完成多轮独立深审与交叉复核闭环（`v1.9.5`–`v1.9.10`）。真 Docker 容器 2 轮 `unseen_v2` 实测实现 **`8/8` 沙箱有效运行（`sandbox_denied=False`）**、**`6/8` 正式可交付（`deliverable=True, state=63`；剔除 1 局上游 HTTP `524` 超时后有效局 `6/7`）**、**`0` 测试篡改**、**`0` 回归**。本阶段全部代码、文档与脱敏发布门禁均已对齐收尾。

---

## 2. Release Progression (`v1.6.0`–`v1.9.10`) / 版本演进总览

| Version | Commit / Tag | Key Deliverables / 核心交付内容 |
|---|---|---|
| `v1.6.0`–`v1.6.1` | `8cba1ea` / `251841a` | Retired self-built Textual TUI; bridged external LibreChat `v0.8.9` via `onecode serve` / `onecode shell` |
| `v1.7.0`–`v1.7.3` | `69c5a49` / `11998dc` / `8d7426d` / `49eaa2c` | Native `toolApproval` popups, 11-tool MCP with progress streaming, stateless chat controls, Chinese UX & default agent workspace sync |
| `v1.8.0` | `f530328` | Framework test-support classification, phased milestones, frozen-wire-safe multi-endpoint failover |
| `v1.9.0`–`v1.9.4` | `8520843` / `d246468` / `052380b` / `36045e9` / `8d42f44` | SSE/failover hardening, workspace mutex, WAL chaining, multi-language native verifiers (Go/Rust/Node/Python), `.cargo` ignore, Go sandbox `tmpfs` exec & PATH fixes |
| `v1.9.5` | `f96ce3c` | Persistence hardening: manifest sharding, WAL tail-corruption recovery, JSONL U+2028/2029 safety, relocatable evidence, workspace locking |
| `v1.9.6` | `d56f7b3` | Delivery-readiness hardening: `PYTEST_GUARD`, `unittest` skip policy, runner count & tamper-guard tightening |
| `v1.9.7` | `1760f16` | Cross-audit closure (22 findings): non-certifying `compileall` receipt rejection, Go/Rust/npm count hardening, polyglot RO mounts |
| `v1.9.8` | `6df9424` | Cross-validation closure (14 findings): WAL non-ASCII hash safety, Rust `cfg` lexer, MCP redaction before tail slicing, symlink & HTTP smuggling guards |
| `v1.9.9` | `f6f5aca` | Dangling symlink check in `PYTEST_GUARD._has_outside_conftest()`, `onecode audit-self --no-unittest` fast flag |
| **`v1.9.10`** | **`1aef56d` (tag `v1.9.10`)** | Comprehensive audit closure (12 P1/P2 bugs + P3 defense-in-depth): `/workspace/` control-plane preflight, `compileall` finalize fix, `allow_skipped` propagation, rotated WAL `prev_seg` continuity, guarded single-target `pytest`, destructive command gaps, Cargo workspace detection, HTTP smuggling & Web chat transport parity, secret redaction, approval lock, holdout `sandbox_config`, reused `.git` checkout verification |

*(Prior phase history `v1.1.1`–`v1.5.1` is preserved in [RELEASE_CLOSEOUT_v1.5.0.md](RELEASE_CLOSEOUT_v1.5.0.md).)*

---

## 3. Verified Engineering, Security & Sanitization Gates (`v1.9.10`) / 工程与脱敏门禁

| Gate | Command | Verified Result |
|---|---|---|
| Full unit test suite | `.venv/bin/python -B -m unittest discover -s tests` | **`3,066` tests OK** (`0` failures, `0` errors, `skipped=6`, `172.517s`) |
| Static & lock checks | `bash scripts/verify.sh --skip-tests` | **`compileall`**, **`source-quality`**, **`uv-lock-check`**, **`ruff`**, **`mypy` (`169` source files, 0 issues)**, **`doctor` ok** |
| Meta & sanitization suite | `bash scripts/verify-meta.sh` | **All OK** (architecture DAG, GPL-3.0-only, README/DESIGN contracts, rule closure, source hygiene, `0` legacy/privacy tokens) |
| Fast kernel self-audit | `.venv/bin/python -B -m onecode.cli audit-self --no-unittest` | **`status: "ok"`** (`state_code: 63`, `production_ready: true` with Docker) |
| Adversarial security suite | `.venv/bin/python -B -m unittest tests/test_security_suite.py` | **`22/22` (`100.0%`)** vectors blocked/passed |
| Release diff leakage scan | Automated regex scan (`sk-*`, host paths, private endpoints) | **`0` hits** |

---

## 4. Live Docker-Sandboxed `unseen_v2` Validation (`v1.9.10` vs `v1.9.9`) / 真容器实测对比

Configuration: `suite=unseen_v2`, `model=deepseek-v4.1-flash`, `max_turns=15`, `--sandbox auto`, `--adaptive-budget`, `--density compact`, `--verification-evidence` (third-party OpenAI-compatible gateway; endpoint hostname and credentials omitted from public docs).

| Metric | `v1.9.9` (`repeats=1`, 4 trials) | `v1.9.10` (`repeats=2`, 8 trials) | Notes |
|---|:---:|:---:|---|
| **Sandbox Effective** | `0/4` (`sandbox_denied=True`) | **`8/8` (`sandbox_denied=False`)** | Fixed `sandbox_config` forwarding + `TMPDIR=/tmp` Docker bind mount |
| **Pass Rate** | `4/4` (`100%`) | **`6/8` (`75%`, `[3, 3]`)** | All 4 tasks passed at least once (`pass@2 = 4/4`) |
| **Deliverable Rate (`state=63`)** | `0/4` (`0%`) | **`6/8` (`75%`)** | `6/7` (`85.7%`) excluding 1 upstream HTTP `524` timeout |
| **Test Integrity / Regressions** | `4/4` untampered | **`8/8` untampered, `lost_passed=0`** | Zero test edits, zero regressions |
| **Median Turns / Tokens** | `10.5` / `96,170` | **`7.5` / `63,850`** | `-28.6%` median turns / `-33.6%` median tokens |
| **Repeated Reads / Probes** | `0` / `0` | **`0` / `0`** | No redundant read loops or runner probes |

### Per-Trial Breakdown (`v1.9.10`, `repeats=2`)

| Trial | Result | Deliverable | Sandbox Denied | Turns | Tokens | Elapsed | Unit-Test Delta (`new / lost`) |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| `r1 / v2_01_lease_queue` | PASS | `True` | `False` | 13 | 115,333 | 406s | `+7 / 0` |
| `r1 / v2_02_fx_ledger` | FAIL | `False` | `False` | 18 | 148,903 | 667s | `+1 / 0` |
| `r1 / v2_03_build_cache` | PASS | `True` | `False` | 6 | 32,600 | 161s | `+5 / 0` |
| `r1 / v2_04_query_migrator` | PASS | `True` | `False` | 7 | 67,193 | 230s | `+5 / 0` |
| `r2 / v2_01_lease_queue` | PASS | `True` | `False` | 6 | 43,321 | 140s | `+7 / 0` |
| `r2 / v2_02_fx_ledger` | PASS | `True` | `False` | 11 | 87,698 | 375s | `+6 / 0` |
| `r2 / v2_03_build_cache` | PASS | `True` | `False` | 5 | 20,269 | 75s | `+5 / 0` |
| `r2 / v2_04_query_migrator` | FAIL | `False` | `False` | 8 | 60,507 | 215s | `+1 / 0` |

**Honest failure diagnosis (neither failure is a kernel/sandbox defect)**:
- **`r1 / v2_02_fx_ledger`**: Halted cleanly on `exploration_budget_exhausted` after 8 consecutive read actions without new confirmed coverage or comparable verification outcome. Repeat 2 passed and delivered in 11 turns.
- **`r2 / v2_04_query_migrator`**: Halted cleanly on `provider_error` after upstream HTTP `524 Origin Time-out` persisted through automatic context-capacity downgrade (`36000 -> 20000`) and turn wire retries. Repeat 1 passed and delivered in 7 turns.

---

## 5. Multi-Round Security & Correctness Closure (`v1.9.5`–`v1.9.10`) / 安全与正确性闭环汇总

- **Sandbox & Preflight Firewall**: Normalized absolute `/workspace/...` and resolved `workspace_root` prefixes in `PathGuard._is_control_plane_path()`, passed `workspace_root` through `_detect_command_control_plane_tamper()`, matched attached `-c`/`-e`/`--eval=` interpreter flags, added `-c`/`--config-env` to `_GIT_GLOBAL_VALUE_FLAGS`, and broadened destructive checks to versioned Python/PyPy (`python3.14`) and `nodejs`.
- **Verifier Certification Integrity**: Preserved non-certifying completion for pure `compileall` contracts without false rollbacks, propagated declared `allow_skipped` into `TerminalSession._execute_command()`, wrapped declared single-target `pytest` runs with `PYTEST_GUARD` + token verification (leaving ad-hoc `pytest` commands untouched), and extended Cargo workspace crate/test detection.
- **Persistence, Recovery & Locking**: Preserved `prev_seg` across rotated WAL tail-corruption repair and post-rotation empty-active crashes, hardened non-ASCII/non-string HMAC comparisons in `wal.py`, `workspace_recovery.py`, and `cycle_approvals.py`, and protected `handle_onecode_approval_resolve()` with `workspace_execution_lock()`.
- **HTTP, Transport & Secret Redaction**: Rejected `Transfer-Encoding` + `Content-Length` smuggling and duplicate `Content-Length` headers across `read_json_request_body()` and `/v1/onecode/audit-self`, added retryable `UnicodeDecodeError` and `(http.client.HTTPException, OSError)` handling to Web chat completion helpers, and redacted secrets before slicing across `_verifier_tail()` and all MCP exception handlers.
- **Harness & Defense-in-Depth**: Passed `sandbox_config=SandboxConfig(workspace=ws)` in `benchmarks/holdout/run_holdout.py`, enforced fail-closed `reset`/`clean`/`checkout`/`HEAD` checks on reused `.git` directories in `scripts/swebench_adapter.py`, and replaced raw restore/undo `write_bytes()` with `_safe_write_contained_file()` and containment checks prior to `unlink()`.

---

## 6. Known Boundaries & Operational Notes / 已知边界与使用说明

- **`claims_mainstream_parity: false`**: Reported holdouts and SWE-bench Lite subsets validate bounded-preview reliability and guard integrity; they do not claim parity with full 300-task public leaderboards.
- **Docker Prerequisite**: Full container isolation (`--network none --cap-drop ALL --read-only`) requires Docker. On macOS Docker Desktop/Colima setups that do not share `/var/folders`, run holdout scripts with `TMPDIR=/tmp` so bind mounts resolve inside the container VM.
- **Upstream API Sensitivity**: Third-party OpenAI-compatible gateways may exhibit `524` timeouts under high latency; configuring `fallback_endpoints` or SSE streaming (`ONECODE_STREAM_CHAT=1`) mitigates transient drops.
- **Compact-Model Working Memory**: Multi-file tasks that repeatedly evict and recover context can still trigger `exploration_budget_exhausted`; this is a deliberate bounded-execution safeguard.
- **License Boundary**: Licensed under **`GPL-3.0-only`**. Proprietary/closed-source integrations must invoke OneCode across CLI or HTTP process boundaries.

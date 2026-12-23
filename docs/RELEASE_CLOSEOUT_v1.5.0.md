# OneCode `v1.5.0` Phase Closing Report / 阶段收尾报告

- **Release / Version**: `onecode-kernel` **`v1.5.0`** (annotated tag `v1.5.0` at `9bffd20`), final closeout patch **`v1.5.1`** (includes `f9ab52e` fail-closed harness fix, closeout doc alignment, and CI timing-flake hardening)
- **Closeout Date**: `2026-12-23`
- **License**: `GPL-3.0-only` (zero third-party runtime kernel dependencies)
- **Parity Statement**: `claims_mainstream_parity: false`
- **Status**: **Phase Closed / 阶段正式收尾** (all engineering gates, multi-version CI matrix, built-in 5-task Docker SWE-bench Lite suite, and unbiased 12-task external unseen acceptance completed and archived)

---

## 1. Executive Summary / 总结结论

This cycle completed the clean public isolation of `onecode-kernel`, decomposed oversized kernel modules into strict acyclic DAGs, cut live multi-file holdout token/turn usage roughly in half, closed every large-repo Docker SWE-bench blocker discovered during real execution, achieved **5/5 `completed` and `resolved`** on the built-in Docker SWE-bench Lite subset, and validated generalization on a mechanically selected **12-task external unseen SWE-bench Lite cohort** (**8/12 `resolved` overall**, **7/7 uninterrupted sessions `resolved`**, zero kernel crashes, and zero false-positive completions).

本阶段完成了独立零依赖内核 `onecode-kernel` 的公开发布收敛、核心模块有向无环图（DAG）拆分、多文件实测效率优化、大型仓库 Docker 沙箱阻塞清理与全矩阵 CI 验证。内置 5 题 Docker SWE-bench Lite 达到 **5/5 `completed` 与官方判分 `resolved`**；外部机械抽取的 12 道未见过题目达到 **8/12 总体 `resolved`、7/7 未中断会话全部 `resolved`**，零内核崩溃、零虚假交付误报。本阶段全部目标与文档均已对齐闭环。

---

## 2. Milestone & CI Matrix / 版本演进与 CI 矩阵

| Milestone | Commit / Tag | GitHub Actions Run ID | Result | Summary |
|---|---|---|:---:|---|
| `v1.1.1` | `cbed75e` (tag `v1.1.1`) | `50581795779` | `failure` | Initial clean public release (`onecode-state-v2`, zero runtime deps, `22/22` security suite) |
| `v1.2` (DAG 1) | `ef7a24b` | `50774243722` | **`success`** | Decomposed `terminal_loop` DAG; fixed Ubuntu CI Docker tests; added `BENCHMARKS.md` |
| `v1.2` (DAG 2) | `447fe6f` | `50940177093` | **`success`** | Decomposed `model_provider`, `model_repair`, `terminal_prompt_projection` DAGs |
| Holdout Baseline | `a057ff2` | `50943152640` | `failure` | Recorded live `hard_v1` + `unseen_v2` Arm A baseline (`8/8`, `65` turns, `383,745` tok) |
| `v1.3b` | `4e8ba5e` | `51002832276` | **`success`** | Coalesced same-file `read_ranges`, gated eviction hints, stepped read-budget recovery (`-41.5%` turns / `-50.4%` tok vs Arm A) |
| `v1.4` | `f711e1a` | `51265718617` | `failure` | Raised adaptive read floor to `20K`, skipped binary/dep syntax checks, stabilized sleep mock (`3.11`/`3.13` passed, `3.12` failed; logs require auth) |
| **`v1.4.0`** | `bc29b11` (tag `v1.4.0`) | `51277246355` | **`success`** | Unified `IGNORED_OBSERVATION_DIRS`, Docker `safe.directory=/workspace`, large-repo contract guard, `PathGuard.open_contained` cert hashing (`4/4` pure-Python Docker SWE-bench `resolved`) |
| **`v1.5.0`** | `9bffd20` (tag `v1.5.0`) | `51302396136` | **`success`** | Quote-aware shell splitter, sandbox-masked `git status` exemption, actionable `failing_verification_tests`, `--network none` scoring, `astropy` C-ext image (`5/5 completed & resolved`) |
| Harness Closeout | `f9ab52e` | `51330706709` | **`success`** | Fail-closed `git checkout base_commit` verification in `swebench_adapter.py`; recorded 12-task external unseen acceptance |

*(Note: historical CI runs `50581795779`, `50943152640`, and `51265718617` are disclosed honestly above; raw job logs require repository auth.)*

---

## 3. Aligned Verification & Offline Benchmarks / 验证门禁与离线基准对齐

| Gate / Benchmark | Command | Verified Result (`v1.5.0` / `f9ab52e`) |
|---|---|---|
| Meta & sanitization contracts | `bash scripts/verify-meta.sh` | **`14/14` OK** (architecture DAG, GPL-3.0-only, zero legacy/privacy tokens, README links, rule closure, source hygiene) |
| Engineering core gate | `bash scripts/verify-core.sh` | **`352/352` OK** + `doctor` ok |
| Full local verification gate | `bash scripts/verify.sh` | `compileall`, `source-quality`, `uv lock --check`, `ruff` clean, `mypy` **`167` source files**, **`2,920` tests OK** (`skipped=5`), coverage **`87%`** (floor `75%`), `doctor` ok |
| Adversarial security suite | `PYTHONPATH=src python3 scripts/security_benchmark.py` | **`22/22` (`100.0%`)** (`SEC-01`..`SEC-22` `BLOCKED/PASS`) |
| Industrial redline invariants | `PYTHONPATH=src python3 scripts/bench_industrial.py --run-redlines` | **`PASSED`** (`FS-01`, `FS-02`) |
| Synthetic `shell_projection` compression | `PYTHONPATH=src python3 scripts/token_projection_benchmark.py --json` | **`56,845 B → 5,507 B` (`90.31%`)**; checkpoint `telemetry` **`422 B / 5,588 B` (`92.45%`)** |
| Adapter fail-closed regression | `python3 -m unittest tests.test_swebench_adapter` | **`18/18` OK** (added `test_setup_fails_closed_on_checkout_mismatch`) |

---

## 4. Live Benchmark Progression Summary / 实测基准汇总

All detailed per-task tables and disclosures live in [BENCHMARKS.md](BENCHMARKS.md).

1. **Controlled Holdout A/B/C (`hard_v1` + `unseen_v2`, 8 tasks, `repeats=1`)** — [BENCHMARKS.md §6](BENCHMARKS.md#6-controlled-abc-live-holdout-evaluation-v12---v13---v13b):
   - Arm A (`v1.2`, `447fe6f`): `8/8 (100.0%)`, `65` turns, `383,745` tok, `16` pagination reads.
   - Arm C (`v1.3b`, `4e8ba5e`): **`8/8 (100.0%)`**, **`38` turns (`-41.5%`)**, **`190,346` tok (`-50.4%`)**, `2` pagination reads (`-87.5%`), `0` `invalid_action`.
2. **Multi-Repeat Stability (`unseen_v2`, `repeats=3`, 12 trials)** — [BENCHMARKS.md §7.1](BENCHMARKS.md#71-unseen_v2-multi-repeat-pass3-repeats3-12-live-trials):
   - **`12/12 (100.0%)`** pass & deliverable (**`pass^3 = 4/4`**), median `6.0` turns / `44,468` tok, `0` repeated reads, `0` `invalid_action`.
3. **Built-in Docker SWE-bench Lite Subset (`5` tasks, `v1.5.0`)** — [BENCHMARKS.md §9](BENCHMARKS.md#9-full-55-docker-sandboxed-swe-bench-lite-convergence--official-scoring-v150):
   - **`5/5 (100.0%)` `completed`** (up from `1/4` in `v1.4.0`), **`5/5` valid patches**, **`5/5` official Docker `FAIL_TO_PASS` checks resolved** (including `astropy__astropy-12907` with 17 prebuilt C extensions).
4. **Unbiased External Unseen SWE-bench Lite (`12` tasks, `v1.5.0` + `f9ab52e`)** — [BENCHMARKS.md §10](BENCHMARKS.md#10-unbiased-external-unseen-swe-bench-lite-acceptance-12-tasks-v150):
   - Mechanically selected from official `princeton-nlp/SWE-bench_Lite` (zero cherry-picking, Docker `--network none --cap-drop ALL --read-only`).
   - **`8/12 (66.7%)` overall `resolved`** (`django` `4/4`, `pytest` `2/2` `completed`, `sympy` `2/4`, `sphinx` `0/2`).
   - **`7/7` uninterrupted sessions `resolved`** (plus `sympy__sympy-18189` landed a resolving patch before upstream `provider_error`, i.e., `8/8` when not aborted mid-session); all 4 unresolved tasks (`18057`, `18199`, `10451`, `8713`) hit upstream `provider_error`. Zero kernel crashes and zero false-positive completions.

---

## 5. Key Root-Cause Fixes Delivered / 关键根因修复清单

- **DAG & Module Bounding (`v1.2`)**: Split `terminal_loop.py`, `model_provider.py`, `model_repair.py`, and `terminal_prompt_projection.py` into bounded acyclic modules (enforced by `tests/meta/test_architecture_dag.py`).
- **Context & Turn Efficiency (`v1.3b`–`v1.4`)**: Coalesced same-file `read_ranges`, gated `_broad_read_eviction_hint`, added `STRICTLY <=4` guidance, stepped timeout-ratcheted read-budget recovery (`_ADAPTIVE_READ_BUDGET_FLOOR = 20000`), restricted syntax validation to source suffixes, and stabilized retry-backoff tests.
- **Large-Repo Sandbox & Anti-Tamper Convergence (`v1.4.0`–`v1.5.0`)**:
  - Unified `.pylibs`, `.deps`, `site-packages`, `dist-packages` in `IGNORED_OBSERVATION_DIRS` (`workspace_observation.py`, `terminal_actions.py`).
  - Injected `GIT_CONFIG_*` `safe.directory=/workspace` in Docker sandbox (`sandbox.py`).
  - Skipped unrelated alphabetical contract sampling on large repos (`terminal_static_contracts.py`).
  - Switched sensitive test-fixture hashing/restoration to `PathGuard.open_contained` (`protected_test_snapshot.py`, `terminal_tamper_guard.py`).
  - Added quote/escape-aware `_split_shell_segments` and `shlex.split` in `path_guard.py` (fixes `grep -rn "a\|b" subdir/` false-positive `sensitive_read_denied` while keeping `echo "$(true; cat .env)"` blocked).
  - Added `is_sandbox_masked_git_observation` in `terminal_observations.py` (exempts read-only `git` exit-128 collisions with `/dev/null`-masked sensitive fixtures).
  - Extracted `_blocking_failure_finish_observation` in `terminal_loop.py` (names exact blocking turns/commands while keeping `_post_edit_operation_failure` as the single check authority and `TerminalSession` `< 500` lines).
  - Enforced `--network none` and `src/` `PYTHONPATH` in Docker scoring (`benchmark.py`).
- **Evaluation Harness Integrity (`f9ab52e`)**: Made `setup_swebench_workspace` fail closed on `git clone`, `git fetch`, `git checkout --force`, and `HEAD == base_commit` verification (`scripts/swebench_adapter.py`).

---

## 6. Known Boundaries & Honest Disclosures / 已知边界与披露

- **`claims_mainstream_parity: false`**: The 5-task built-in subset and 12-task unseen cohort cover 5 repositories; they do not establish full 300-task SWE-bench Lite parity.
- **Upstream endpoint stability**: 5/12 external unseen runs encountered upstream `provider_error` drops (`4/4` unresolved rows experienced it). Running behind a stable SLA endpoint is the primary operational lever for live pass rate.
- **macOS Colima virtiofs stale dentry**: Rapid Docker invocations immediately after host-side `git apply` intermittently hit transient `FileNotFoundError` on replaced files (`pytest-dev__pytest-5692` and `pytest-dev__pytest-6116`); re-running the identical official `FAIL_TO_PASS` command on the scored checkout passed in both cases (`rc=0`).
- **Strict fail-closed anti-tamper & turn budgets**: Patching framework files under `django/test/` (`django-10914`), dynamic `os.path.join` writes in `python -c` (`django-10924`), and unverified post-edit command failures (`django-11001`) intentionally halt or block `finish` rather than weakening security invariants.
- **Docker prerequisite**: Full container isolation (`--network none --cap-drop ALL --read-only`) requires Docker; non-Docker `run_command` fails closed (`sandbox_required`) unless `ONECODE_RUN_COMMAND_SANDBOX=host` is explicitly enabled on trusted workspaces.

---

## 7. Next-Phase Handoff / 下一阶段可选方向

1. Run larger unseen cohorts against a higher-availability model endpoint to eliminate `provider_error` noise.
2. Add prebuilt Docker images for additional SWE-bench Lite repositories (`scikit-learn`, `matplotlib`, `requests`, `flask`, `pylint`, `xarray`) to scale toward full 300-task evaluation.
3. Optional: add an atomic in-container `git apply` option in `benchmark.py` to remove macOS Colima virtiofs dentry lag during rapid scoring reruns.
4. Keep `onecode-kernel` decoupled from any legacy/private repositories and maintain `verify-meta.sh` + `verify.sh` as mandatory release gates.

---

## 8. Final Pre-Release Audit Addendum (`v1.5.1`)

- **Full 555-file sanitization & privacy audit**: Expanded Chinese/pinyin/English legacy-domain and credential/local-path scan reported `0` legacy/metaphysical hits and `0` personal credential/path leaks across all tracked files (public repository description and `GPL-3.0` license metadata verified clean).
- **Clean-archive wheel & isolated core-only acceptance**: Standalone `onecode-kernel` wheel built from `git archive` passed `scripts/check_wheel_assets.py` (`177` entries, zero legacy/training/gateway modules), isolated core-only venv installation (`--no-index --no-deps`), `onecode doctor` (`production_ready: true`), and `python -B -I scripts/check_installed_core.py` (`50/50` OK).
- **SBOM & self-audits**: `scripts/generate_sbom.py` emitted valid CycloneDX 1.5 and SPDX 2.3 JSON (`GPL-3.0-only`, `runtime_dependencies_count: 0`); `onecode math-audit` (`64` states, `56` fixed points, `8` energy-decreasing edges, `invariants_ok: true`) and `onecode audit-self` passed.
- **CI test stabilization**: Replaced tight wall-clock sleep/duration assertions in `tests/test_execution_engine.py` with a deterministic `threading.Barrier` parallel-step proof and widened `20ms` budget margins to `80ms` (`0.15s` sleeps) in `tests/test_execution_closure_engine.py`.

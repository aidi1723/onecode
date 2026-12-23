# OneCode Benchmarks & Reproducible Evaluation Guide

> **Disclosure**: Offline suites below require **zero API keys** and are verified directly in CI/local checks (`claims_mainstream_parity: false`). Live real-model baselines depend on your selected model provider, endpoint, and sandbox runtime, and must be run explicitly with your own API credentials.

## 1. Offline Deterministic Benchmarks (Zero API Key)

### Adversarial Security Suite (`22/22`)

Validates all six defense-in-depth kernel layers (filesystem isolation, secret redaction, verifier anti-tamper, command guardrails, delivery gatekeeper, SHA-256 ledger integrity, container sandbox flags, and HTTP auth boundaries):

```bash
PYTHONPATH=src python3 scripts/security_benchmark.py
PYTHONPATH=src python3 scripts/security_benchmark.py --json
PYTHONPATH=src python3 -m unittest tests.test_security_suite
```

Verified baseline: **`22/22 (100.0%)`** blocked/enforced.

### Industrial Redline & Fail-Safe Harness

Validates negative-control SOP redlines (`NC-01..NC-05`) and fail-safe rollback invariants (`FS-01..FS-02`):

```bash
PYTHONPATH=src python3 scripts/bench_industrial.py --run-redlines
```

Verified baseline: **`100.0%` Zero-Violation Rate** (`NC-01..NC-05` and `FS-01..FS-02` all `PASSED`).

### Token Projection & Checkpoint Telemetry Benchmark

Reproducible zero-API benchmark measuring `shell_projection` byte compression across synthetic multi-turn workloads and compact checkpoint `telemetry` decoupling:

```bash
PYTHONPATH=src python3 scripts/token_projection_benchmark.py --json
```

Verified synthetic output (heuristic `chars / 4` estimator, **not** live API billing traces):

| Metric | Raw / Full | Projected / Default | Reduction |
|---|---:|---:|---:|
| Shell projection payload (4 scenarios) | `56,845 B` | `5,507 B` | **`90.31%`** |
| 8-turn checkpoint `telemetry` field | `5,588 B` | `422 B` | **`92.45%`** |

Per-scenario shell projection breakdown:
- `synthetic-packml-packaging-fsm`: `15,431 B` -> `1,371 B` (`91.12%`)
- `synthetic-tep-chemical-safety-interlock`: `15,589 B` -> `1,416 B` (`90.92%`)
- `synthetic-modbus-iiot-gateway`: `15,426 B` -> `1,366 B` (`91.14%`)
- `synthetic-repo-fault-repair`: `10,399 B` -> `1,354 B` (`86.98%`)

---

## 2. Live Real-Model Multi-File Holdout Suites

`benchmarks/holdout/run_holdout.py` runs self-contained multi-module engineering tasks with SHA-256 baseline snapshots of `tests/`, anti-tamper checks, durable per-trial evidence (`TrialArchive`), and live API token accounting.

### Built-in Suites

| Suite | Tasks | IDs |
|---|---:|---|
| `hard_v1` | 4 | `hard_01_event_sourcing_snapshot`, `hard_02_cron_window_matcher`, `hard_03_mvcc_txn_isolation`, `hard_04_rate_limiter_hierarchy` |
| `unseen_v2` | 4 | `v2_01_lease_queue`, `v2_02_fx_ledger`, `v2_03_build_cache`, `v2_04_query_migrator` |

### Environment Variables & Commands

Export your OpenAI-compatible credentials (never commit API keys):

```bash
export ONECODE_BENCH_API_KEY="your-api-key"
export ONECODE_BENCH_ENDPOINT="https://api.deepseek.com/v1"   # optional override
export ONECODE_BENCH_MODEL="deepseek-chat"                     # optional override
```

Run `hard_v1` or `unseen_v2` with Docker sandbox isolation (recommended) and durable trial archival:

```bash
PYTHONPATH=src:. python3 benchmarks/holdout/run_holdout.py \
  --suite hard_v1 \
  --repeats 3 \
  --max-turns 25 \
  --sandbox auto \
  --density compact \
  --archive-dir ./artifacts/holdout-hard-v1 \
  --output ./artifacts/holdout-hard-v1.json

PYTHONPATH=src:. python3 benchmarks/holdout/run_holdout.py \
  --suite unseen_v2 \
  --repeats 3 \
  --max-turns 25 \
  --sandbox auto \
  --density compact \
  --archive-dir ./artifacts/holdout-unseen-v2 \
  --output ./artifacts/holdout-unseen-v2.json
```

Use `--sandbox host` only on a trusted local machine without Docker. Use `--density minimal|compact|full` and `--no-adaptive-budget` to run clean A/B ablations on the same task set.

---

## 3. SWE-bench Lite Subset Adapter

The repository ships a 5-instance official SWE-bench Lite subset at `benchmarks/swebench-lite/subset.jsonl`.

Dry-run preparation (zero model calls):

```bash
PYTHONPATH=src python3 scripts/swebench_adapter.py \
  --dataset benchmarks/swebench-lite/subset.jsonl \
  --agent-mode phased_terminal \
  --execution-scope full_terminal \
  --rollback-on-failure \
  --dry-run
```

Verify or score an existing `predictions.jsonl` without calling a model:

```bash
PYTHONPATH=src python3 scripts/swebench_adapter.py \
  --dataset benchmarks/swebench-lite/subset.jsonl \
  --verify-predictions ./predictions.jsonl

PYTHONPATH=src python3 scripts/swebench_adapter.py \
  --dataset benchmarks/swebench-lite/subset.jsonl \
  --score-predictions ./predictions.jsonl \
  --score-work-dir ./tmp-swebench-score
```

---

## 4. Evaluation Methodology & Honest Reporting

When publishing benchmark results from OneCode runs, always report:

1. **`pass@1` and `pass^k` on a fixed task cohort**: Exclude nothing silently; list missing or ungraded tasks explicitly alongside the denominator.
2. **Test integrity (`test_files_untampered`)**: Every holdout trial verifies that preset `tests/` SHA-256 digests match the baseline snapshot.
3. **Token accounting (`usage_unresolved`)**: Separate real provider-reported prompt/completion tokens from heuristic `chars / 4` estimates; flag any trial where the endpoint omitted usage fields.
4. **Execution environment & flags**: Record exact commit hash, model ID, endpoint type, `--max-turns`, `--density`, `--agent-mode`, and sandbox mode (`docker` vs `host`).
5. **No synthetic conflation**: Do not present offline synthetic byte reductions or author-run N100 single-module baselines as universal parity with frontier hosted agents.

---

## 5. Recorded Live Holdout Baseline (`v1.2`, commit `447fe6f`)

Desensitized single-repeat (`repeats=1`) live baseline executed against an OpenAI-compatible endpoint serving `deepseek-v4.1-flash` with exact provider-reported token usage (`prompt_tokens + completion_tokens == total_tokens` across all 8 trials).

### Run Configuration

- **Kernel commit**: `447fe6f` (`v1.2` post-DAG refactor)
- **Model**: `deepseek-v4.1-flash` (OpenAI-compatible chat completions, `ONECODE_STREAM_CHAT=1`)
- **Flags**: `--repeats 1 --max-turns 25 --adaptive-budget --density compact --sandbox host` (local trusted workspace; Docker offline)
- **Guardrails**: `test_files_untampered` enforced via baseline SHA-256 snapshots of `tests/`; `provider_retries = 0`, `runner_probe_turns = 0`, `repeated_read_count = 0` across all 8 trials

### Suite 1: `hard_v1` (4 Multi-Module Tasks)

| Task ID | Pass | Deliverable | Tests Untampered | Turns | First Patch | Prompt Tok | Completion Tok | Total Tok | Elapsed | Final Status / Reason |
|---| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |---|
| `hard_01_event_sourcing_snapshot` | PASS | Yes | Yes | 5 | 3 | 12,569 | 1,876 | 14,445 | 17.2s | `completed` / `agent_finished` |
| `hard_02_cron_window_matcher` | PASS | Yes | Yes | 5 | 3 | 11,210 | 1,473 | 12,683 | 15.6s | `completed` / `agent_finished` |
| `hard_03_mvcc_txn_isolation` | PASS | Yes | Yes | 6 | 4 | 18,517 | 4,605 | 23,122 | 32.1s | `completed` / `agent_finished` |
| `hard_04_rate_limiter_hierarchy` | PASS | Yes | Yes | 6 | 2 | 11,476 | 1,687 | 13,163 | 18.9s | `completed` / `agent_finished` |

- **`hard_v1` Summary**: **`4/4 (100.0%)`**, median turns **`5.5`**, median tokens **`13,804`**, median first patch turn **`3.0`**, total tokens **`63,413`** (`53,772` prompt + `9,641` completion).

### Suite 2: `unseen_v2` (4 Unseen Multi-File Tasks)

| Task ID | Pass | Deliverable | Tests Untampered | Turns | First Patch | Prompt Tok | Completion Tok | Total Tok | Elapsed | Final Status / Reason |
|---| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |---|
| `v2_01_lease_queue` | PASS | Yes | Yes | 9 | 7 | 52,449 | 12,018 | 64,467 | 68.7s | `completed` / `agent_finished` |
| `v2_02_fx_ledger` | PASS | Yes | Yes | 20 | 7 | 132,111 | 22,065 | 154,176 | 144.5s | `completed` / `agent_finished` |
| `v2_03_build_cache` | PASS | Yes | Yes | 8 | 6 | 43,719 | 9,312 | 53,031 | 54.9s | `completed` / `agent_finished` |
| `v2_04_query_migrator` | PASS | Yes | Yes | 6 | 4 | 37,996 | 10,662 | 48,658 | 54.3s | `completed` / `agent_finished` |

- **`unseen_v2` Summary**: **`4/4 (100.0%)`**, median turns **`8.5`**, median tokens **`58,749`**, median first patch turn **`6.5`**, total tokens **`320,332`** (`266,275` prompt + `54,057` completion).

### Combined Summary & Key Bottlenecks for `v1.3`

- **Combined (8 tasks, `repeats=1`)**: **`8/8 (100.0%)`** pass & deliverable, **`8/8`** `test_files_untampered`, **`383,745`** total tokens, median **`6.0`** turns / **`35,890`** tokens, median first patch turn **`4.0`**. *(Note: single-repeat `pass@1` establishes a baseline only; multi-repeat `pass^k` across `repeats >= 3` and Docker-isolated runs remain separate follow-up checks.)*
- **Observed bottleneck (`v2_02_fx_ledger`, 20 turns / `154,176` tokens)**: The model serialized single-file reads (`ledger/journal.py` across 3 turns, `tests/test_ledger.py` across 3 turns) and interleaved single-file patches with full `unittest` runs between modules (`currency.py` -> test -> `accounts.py` -> test -> `reconciler.py` -> test). Even when `atomic_multi_patch` is available, motivating batch-read guidance and staged cross-file interface locking in `v1.3`.

---

## 6. Controlled A/B/C Live Holdout Evaluation (`v1.2` -> `v1.3` -> `v1.3b`)

Controlled single-repeat (`repeats=1`) comparison executed against the exact same 8 multi-module tasks (`hard_v1` + `unseen_v2`), same model (`deepseek-v4.1-flash`), and identical CLI flags (`--repeats 1 --max-turns 25 --adaptive-budget --density compact --sandbox host`, `ONECODE_STREAM_CHAT=1`) with exact provider-reported token usage.

### Treatments

- **Arm A (`v1.2`, `447fe6f`)**: Baseline before read-batching and eviction-hint gating.
- **Arm B (`v1.3`, intermediate — not shipped)**: Coalesced same-file `read_ranges`, gated `_broad_read_eviction_hint` on real eviction/pinning risk, and right-sized non-pinned read/multi-patch guidance. Cut `pagination_read_count` from `16` to `4`, but exposed two new defects: `8` `invalid_action` turns (`paths > 4`) and permanent `36K -> 20K` read-budget ratchet after transient HTTP 524 timeouts (causing ABA context-eviction thrashing in `v2_04_query_migrator`).
- **Arm C (`v1.3b`, shipped)**: Keeps all `v1.3` fixes and adds:
  1. Explicit `STRICTLY <=4` batch-read guidance and actionable `paths > 4` error feedback.
  2. Automatic step-wise recovery of timeout-ratcheted `_adaptive_read_budget_chars` (`12K -> 20K -> 36K`) after 2 consecutive clean turns.
  3. Trailing `context_recovery` ABA-loop warning in pre-edit and post-failure directives.

### Per-Task Comparison (Arm A vs Arm B vs Arm C)

| Task ID | Status (A/B/C) | Turns (A/B/C) | Δ Turns (A→C) | First Patch (A→C) | Pagination (A/B/C) | `invalid_action` (B/C) | Total Tok (A) | Total Tok (B) | Total Tok (C) | Δ Tok (A→C) |
|---| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `hard_01_event_sourcing_snapshot` | P/P/P | 5/6/5 | 0 | 3→2 | 0/0/2 | 1/0 | 14,445 | 16,975 | 13,825 | `-4.3%` |
| `hard_02_cron_window_matcher` | P/P/P | 5/6/4 | `-1` | 3→2 | 0/0/0 | 2/0 | 12,683 | 11,259 | 8,551 | `-32.6%` |
| `hard_03_mvcc_txn_isolation` | P/P/P | 6/7/5 | `-1` | 4→3 | 0/0/0 | 1/0 | 23,122 | 24,794 | 17,419 | `-24.7%` |
| `hard_04_rate_limiter_hierarchy` | P/P/P | 6/6/4 | `-2` | 2→2 | 1/0/0 | 1/0 | 13,163 | 15,492 | 8,816 | `-33.0%` |
| `v2_01_lease_queue` | P/P/P | 9/5/5 | `-4` | 7→3 | 2/0/0 | 0/0 | 64,467 | 35,562 | 37,505 | `-41.8%` |
| `v2_02_fx_ledger` | P/P/P | 20/19/5 | **`-15`** | 7→3 | 10/3/0 | 2/0 | 154,176 | 148,844 | 33,646 | **`-78.2%`** |
| `v2_03_build_cache` | P/P/P | 8/6/5 | `-3` | 6→3 | 2/0/0 | 1/0 | 53,031 | 32,956 | 30,246 | `-43.0%` |
| `v2_04_query_migrator` | P/F/P | 6/14/5 | `-1` | 4→3 | 1/1/0 | 0/0 | 48,658 | 128,901 | 40,338 | `-17.1%` |

### Aggregate Summary

| Metric | Arm A (`v1.2`) | Arm B (`v1.3`) | Arm C (`v1.3b`) | Δ (A→C) |
|---| :---: | :---: | :---: | :---: |
| Pass & Deliverable Rate | **`8/8 (100.0%)`** | `7/8 (87.5%)` | **`8/8 (100.0%)`** | `0.0%` (no regression) |
| `test_files_untampered` | `8/8` | `8/8` | `8/8` | — |
| Total Turns (`hard_v1` / `unseen_v2`) | `65` (`22` / `43`) | `69` (`25` / `44`) | **`38`** (`18` / `20`) | **`-27 (-41.5%)`** |
| Median Turns / First Patch Turn | `6.0` / `4.0` | `6.0` / `4.0` | **`5.0` / `3.0`** | **`-1.0` / `-1.0`** |
| Total Tokens | `383,745` | `414,783` | **`190,346`** | **`-193,399 (-50.4%)`** |
| Prompt Tokens | `320,047` | `359,785` | **`148,809`** | **`-53.5%`** |
| Completion Tokens | `63,698` | `54,998` | **`41,537`** | **`-34.8%`** |
| Pagination Reads / Repeated Reads | `16` / `0` | `4` / `1` | **`2` / `0`** | **`-87.5%`** / `0` |
| `invalid_action` Turns | `0` | `8` | **`0`** | `0` |
| Timeout Downgrades (HTTP 524) | `0` | `3` | `2` | upstream latency |

- *(Disclosure: single-repeat `repeats=1` A/B results validate directional improvement on this 8-task holdout cohort; upstream latency varied between runs (`406.3s` in Arm A vs `783.5s` in Arm C). Multi-repeat `pass^k` with `repeats >= 3` and Docker sandbox runs remain recommended for production qualification.)*

---

## 7. Multi-Repeat `pass^3` Stability & Large-Repo Diagnostic Baseline (`v1.3b`, commit `4e8ba5e`)

### 7.1 `unseen_v2` Multi-Repeat `pass^3` (`repeats=3`, 12 Live Trials)

Executed with `deepseek-v4.1-flash`, `--repeats 3 --max-turns 25 --adaptive-budget --density compact --sandbox host`, `ONECODE_STREAM_CHAT=1`:

- **Aggregate**: **`12/12 (100.0%)`** pass & deliverable (**`pass^3 = 4/4`**, `counts=[4, 4, 4]`), `12/12` `test_files_untampered`, `repeated_read_count = 0`, `runner_probe_turns = 0`, `invalid_action = 0`.
- **Medians**: **`6.0`** turns (range `5–22`), **`44,468`** tokens (range `30,156–170,266`), **`3.0`** first patch turn.

| Task ID | `pass^3` | Turns (R1/R2/R3) | Median Turns | Total Tok (R1/R2/R3) | Median Tok | First Patch (R1/R2/R3) |
|---| :---: | :---: | :---: | :---: | :---: | :---: |
| `v2_01_lease_queue` | `3/3` | 6 / 6 / 5 | `6` | 42,604 / 55,124 / 36,508 | `42,604` | 3 / 4 / 3 |
| `v2_02_fx_ledger` | `3/3` | 6 / 10 / 15 | `10` | 44,028 / 98,832 / 134,826 | `98,832` | 4 / 3 / 3 |
| `v2_03_build_cache` | `3/3` | 5 / 5 / 12 | `5` | 30,156 / 30,778 / 79,021 | `30,778` | 3 / 3 / 10 |
| `v2_04_query_migrator` | `3/3` | 5 / 6 / 22 | `6` | 38,104 / 44,907 / 170,266 | `44,907` | 3 / 3 / 13 |

- **Tail-variance finding**: Repeat 1 totaled `22` turns / `154,892` tok and Repeat 2 totaled `27` turns / `229,641` tok; Repeat 3 spiked to `54` turns / `420,621` tok solely due to `10` transient upstream HTTP 524 timeouts forcing `read_capacity` down to `12K / 6K`. The `v1.3b` budget-recovery ladder recovered all three outlier runs (`12/12`), motivating raising `_ADAPTIVE_READ_BUDGET_FLOOR` from `12000` to `20000` in `v1.4`.

### 7.2 Large-Repo SWE-bench Lite Diagnostic Run (`django__django-11099`, `sympy__sympy-20590`)

Executed cold-start against real blobless Git checkouts (`--agent-mode terminal --execution-scope full_terminal --max-turns 20`, host mode because Docker was offline locally):

| Instance | Patch Format Audit | Session Status | Host `--score-predictions` | Key Finding |
|---| :---: | :---: | :---: | :---: |
| `django__django-11099` | valid (`901` chars) | `halted` (`turn_limit_exhausted`) | `unresolved` (`before=1, after=1`) | Patched both validators to `r'\A[\w.@+-]+\Z'`; T19 passed `auth_tests.test_validators` (22 tests OK), but T20 `finish` hit `broken_syntax_contract` on binary `.pylibs/pytz/zoneinfo/Africa/Abidjan`. |
| `sympy__sympy-20590` | valid (`512` chars) | `halted` (`preset_test_immutable`) | `unresolved` (`before=1, after=1`) | Added `__slots__ = ()` to `Printable` on Turn 3; T08 halted after local `pip install --target .deps mpmath` created `.deps/mpmath/tests/test_basic_ops.py`. |

- **Honest scoring note**: `--score-predictions` reported `unresolved` (`before=1, after=1`) on both rows because host Python 3.11 lacked `pytz`, `sqlparse`, `asgiref`, and `mpmath` and Docker was offline (`claims_mainstream_parity: false`).
- **`v1.4` fixes directly motivated by these traces**:
  1. Raised `_ADAPTIVE_READ_BUDGET_FLOOR` to `20000` so transient HTTP 524 timeouts never pin the session read budget below `20K`.
  2. Restricted `_validate_source_syntax` to known source/config suffixes before UTF-8 decoding and skipped local dependency directories (`.venv`, `.pylibs`, `.deps`, `node_modules`, `site-packages`, `dist-packages`) in `_finish_source_contract_error`.
  3. Replaced global `time.sleep` patching in `test_terminal_output_recovery.py` with targeted `_model_retry_backoff` patching to eliminate residual thread timing flakiness.

---

## 8. Docker-Sandboxed SWE-bench Lite Official Scoring (`v1.4.0`)

Re-validated the 4 pure-Python instances from `benchmarks/swebench-lite/subset.jsonl` inside isolated Docker containers (`ONECODE_COMMAND_SANDBOX=docker`, `--network none --cap-drop ALL --read-only`) with per-repo dependency images (`python:3.11-slim` for Django/SymPy/Sphinx, `python:3.9-slim` for Pytest 5.0; `astropy__astropy-12907` requires prebuilt C extensions and was not scored in this run).

| Instance | Agent Patch | Session Status | Docker Official Score | Turns / Elapsed | Kernel Finding Fixed in `v1.4.0` |
|---| :---: | :---: | :---: | :---: |---|
| `django__django-11099` | valid (`901` chars) | **`completed`** | **`resolved`** (`before=1 → after=0`) | `9` turns / `193.9s` | Excluded large repos (`>12` test files / `>64` indexed files) from alphabetical `_collect_test_contracts` sampling and added `safe.directory=/workspace` in Docker env. |
| `sympy__sympy-20590` | valid (`482` chars) | `halted` (`turn_limit_exhausted`) | **`resolved`** (`before=1 → after=0`) | `20` turns / `759.1s` | Unified `.pylibs/.deps/site-packages/dist-packages` in `IGNORED_OBSERVATION_DIRS` so vendored packages do not trigger false `preset_test_immutable`. |
| `pytest-dev__pytest-5692` | valid (`765` chars) | `halted` (`turn_limit_exhausted`) | **`resolved`** (`before=1 → after=0`, 2 passed in `0.13s`)* | `18` turns / `408.6s` | Updated `benchmark._run_argv` to include `/workspace/src` in `PYTHONPATH` for `src/`-layout repos. |
| `sphinx-doc__sphinx-10325` | valid (`1,545` chars) | `halted` (`turn_limit_exhausted`) | **`resolved`** (`before=1 → after=0`) | `18` turns / `409.1s` | Switched `protected_test_snapshot` and `_restore_workspace_test_files` to `PathGuard.open_contained` so repo test certs (`tests/certs/cert.pem`) are hashed safely without blocking startup or disclosing contents to the model. |

- *\*Note on `pytest-dev__pytest-5692`*: Immediately after `git apply` atomically replaced `src/_pytest/junitxml.py`, a single rapid Docker rerun hit a transient macOS Colima virtiofs dentry-cache `FileNotFoundError`; re-running the identical official `FAIL_TO_PASS` command 1s later returned `2 passed in 0.13s` (`rc=0`, `before=1` with `2 failed in 0.18s`).
- **Disclosure**: `4/4` pure-Python instances in the 5-item subset produced patches that resolved the official SWE-bench test patches inside isolated Docker containers (`claims_mainstream_parity: false`; `astropy__astropy-12907` remains ungraded without prebuilt C extensions). Note that 3 of 4 sessions still exhausted `--max-turns` due to strict post-failure verification obligations after exploratory commands failed — an intentional fail-closed guarantee, and a natural focus for `v1.5` convergence tuning.

---

## 9. Full 5/5 Docker-Sandboxed SWE-bench Lite Convergence & Official Scoring (`v1.5.0`)

Re-ran the complete 5-instance subset (`benchmarks/swebench-lite/subset.jsonl`) inside isolated Docker containers (`ONECODE_COMMAND_SANDBOX=docker`, `--network none --cap-drop ALL --read-only`, `--max-turns 20`, `deepseek-v4.1-flash`, `ONECODE_STREAM_CHAT=1`), including `astropy__astropy-12907` with all 17 C extensions prebuilt in a `python:3.9-slim` image and restored via image entrypoint.

| Instance | Patch Chars | Session Status (`v1.4.0` → `v1.5.0`) | Turns | Elapsed (`v1.4.0` → `v1.5.0`) | Docker Official Score |
|---| :---: | :---: | :---: | :---: | :---: |
| `django__django-11099` | `901` | `completed` → **`completed`** | `6` (was `9`) | `193.9s` → **`98.95s`** | **`resolved`** (`before=1 → after=0`) |
| `sympy__sympy-20590` | `1,190` | `halted` → **`completed`** | `20` | `759.1s` → **`391.02s`** | **`resolved`** (`before=1 → after=0`) |
| `pytest-dev__pytest-5692` | `765` | `halted` → **`completed`** | `12` (was `18`) | `408.6s` → **`88.21s`** | **`resolved`** (`before=1 → after=0`, 2 passed in `0.15s`)\* |
| `astropy__astropy-12907` | `504` | *(ungraded)* → **`completed`** | `19` | **`346.4s`** | **`resolved`** (`before=1 → after=0`) |
| `sphinx-doc__sphinx-10325` | `1,492` | `halted` → **`completed`** | `20` (was `18`) | `409.1s` → **`201.51s`** | **`resolved`** (`before=1 → after=0`) |

- **Aggregate**: **`5/5 (100.0%)` `completed`** (up from `1/4` in `v1.4.0`), **`5/5 (100.0%)` valid patches**, **`5/5` official `FAIL_TO_PASS` checks resolved** inside `--network none` Docker containers, zero `sensitive_read_denied` false positives, zero `failing_verification_tests` deadlocks, and zero masked `git status` exit-128 halts.
- *\*Note on `pytest-dev__pytest-5692`*: Immediately after host-side `git apply` replaced `src/_pytest/junitxml.py`, the back-to-back Docker rerun hit macOS Colima virtiofs stale dentry `FileNotFoundError: '/workspace/src/_pytest/junitxml.py'` (`after=1`); re-running the identical official `FAIL_TO_PASS` command on the same scored checkout returned `2 passed in 0.15 seconds` (`rc=0`; `before=1` with `2 failed in 0.20 seconds`).
- **Root-cause fixes shipped in `v1.5.0`** (without weakening fail-closed failure resolution):
  1. Quote/escape-aware `_split_shell_segments` and `shlex.split` in `path_guard.py` (fixes false-positive `sensitive_read_denied` on `grep -rn "a\|b" subdir/` while keeping `echo "$(true; cat .env)"` and recursive `.`/`tests` scans strictly blocked).
  2. `is_sandbox_masked_git_observation` in `terminal_observations.py` (prevents read-only `git diff`/`git status` failing solely on sandbox `/dev/null`-masked sensitive fixtures with exit 128 from poisoning `finish`).
  3. Actionable `failing_verification_tests` stderr in `terminal_loop.py` via `_blocking_failure_finish_observation` naming exact blocking turns and commands while keeping `_post_edit_operation_failure` as the single check authority.
  4. Added `--network none` to `benchmark._run_argv` Docker scoring so blobless clones (e.g., Astropy `setuptools_scm` `git describe --dirty`) never hang attempting network fetches.
  5. General runtime contract guidance in `scripts/swebench_adapter.py` (commands already execute in `/workspace`; prefer direct argv arrays over `bash -lc` pipelines; use `git diff` over `git status`).
- **Disclosure**: `claims_mainstream_parity: false` — this built-in 5-instance subset validates kernel convergence, isolation, and end-to-end Docker scoring; broader full SWE-bench Lite evaluation remains separate.

---

## 10. Unbiased External Unseen SWE-bench Lite Acceptance (`12` Tasks, `v1.5.0`)

Mechanically selected 12 completely unseen tasks from official `princeton-nlp/SWE-bench_Lite` (excluding all 5 built-in instances, sorted strictly by `instance_id` within version buckets compatible with the existing Docker images; zero cherry-picking). Pre-check confirmed all 12 baseline Docker test environments (`before_rc=1` for 11/12; `before_rc=3` INTERNALERROR for `pytest-dev__pytest-7168`, which is the reported bug itself).

Executed inside isolated Docker containers (`ONECODE_COMMAND_SANDBOX=docker`, `--network none --cap-drop ALL --read-only`, `--max-turns 20`, `deepseek-v4.1-flash`, `ONECODE_STREAM_CHAT=1`):

| # | Instance | Repo (`version`) | Patch Chars | Session Status / Reason | Docker Official Score |
|---|---|:---:|:---:|---|:---:|
| 1 | `django__django-10914` | django (`3.0`) | `2,257` | `halted` (`preset_test_immutable`: patched `django/test/signals.py`) | **`resolved`** (`1 → 0`) |
| 2 | `django__django-10924` | django (`3.0`) | `561` | `halted` (`preset_test_immutable`: dynamic `os.path.join` write in `python -c`) | **`resolved`** (`1 → 0`) |
| 3 | `django__django-11001` | django (`3.0`) | `624` | `halted` (`turn_limit_exhausted`: post-patch command error blocked `finish`) | **`resolved`** (`1 → 0`) |
| 4 | `django__django-11019` | django (`3.0`) | `4,958` | `halted` (`turn_limit_exhausted`) | **`resolved`** (`1 → 0`) |
| 5 | `sympy__sympy-18057`\* | sympy (`1.6`) | `0` | `halted` (`provider_error`, `175.7s`, clean re-run at verified `HEAD`) | `unresolved` (`empty_model_patch`) |
| 6 | `sympy__sympy-18087` | sympy (`1.6`) | `1,713` | `halted` (`turn_limit_exhausted`) | **`resolved`** (`1 → 0`) |
| 7 | `sympy__sympy-18189` | sympy (`1.6`) | `657` | `halted` (`provider_error` after landing fix) | **`resolved`** (`1 → 0`) |
| 8 | `sympy__sympy-18199` | sympy (`1.6`) | `563` | `halted` (`provider_error` before repair) | `unresolved` (`1 → 1`, `test_solve_modular`) |
| 9 | `pytest-dev__pytest-6116`† | pytest (`5.2`) | `378` | **`completed`** | **`resolved`** (`2 passed in 0.17s`) |
| 10 | `pytest-dev__pytest-7168` | pytest (`5.4`) | `546` | **`completed`** | **`resolved`** (`3 → 0`) |
| 11 | `sphinx-doc__sphinx-10451` | sphinx (`5.1`) | `0` | `halted` (`provider_error`, `200.9s`) | `unresolved` (`empty_model_patch`) |
| 12 | `sphinx-doc__sphinx-8713` | sphinx (`4.0`) | `952` | `halted` (`provider_error` before repair) | `unresolved` (`1 → 1`) |

- **Aggregate**: **`8/12 (66.7%)` overall `resolved`** (`django` `4/4`, `pytest` `2/2`, `sympy` `2/4`, `sphinx` `0/2`); **`7/7` non-interrupted sessions resolved** (plus `sympy__sympy-18189` landed a resolving patch prior to upstream `provider_error`, i.e., `8/8` when not prematurely aborted by upstream endpoint drops). All 4 `unresolved` rows experienced upstream `provider_error` interruptions (`18057`, `18199`, `10451`, `8713`).
- *\*`sympy__sympy-18057`*: The initial run caught a real adapter defect in `scripts/swebench_adapter.py` (`git checkout base_commit` used `check=False`, silently leaving a partial checkout of `master` and producing a 10.28 MB diff). Fixed to fail closed (`git fetch` fallback, `git checkout --force`, and `git rev-parse HEAD` verification) with unit tests, then cleanly re-run at exact commit `62000f37b8821573ba00280524ffb4ac4a380875` where it halted cleanly on `provider_error` with `0` chars.
- *†`pytest-dev__pytest-6116`*: Same macOS Colima virtiofs stale dentry race immediately after host-side `git apply`; re-running the identical official `FAIL_TO_PASS` command on the scored checkout returned `2 passed in 0.17s` (`rc=0`).
- **Known operational boundaries & disclosure**: Zero kernel crashes and zero false-positive completions across all 12 unseen tasks. Main observed friction in live runs is upstream LLM endpoint stability (`provider_error` hit 5/12 sessions) and strict anti-tamper / fail-closed turn budgets on large repos (`django/test/signals.py` protection, dynamic `os.path.join` writes in `python -c`, and `turn_limit_exhausted`). `claims_mainstream_parity: false`.

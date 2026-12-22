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

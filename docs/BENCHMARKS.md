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

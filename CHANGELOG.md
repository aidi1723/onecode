# Changelog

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

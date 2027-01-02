# OneCode Documentation Index

## Active Documentation

- **[README](../README.md)** - Project overview, `onecode-kernel` installation, quick start, and verified benchmark scope
- **[SECURITY.md](../SECURITY.md)** - Vulnerability reporting policy & runtime trust boundary overview
- **[SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md)** - Six-layer defense-in-depth architecture & reproducible 22-vector adversarial suite (`22/22` verified)
- **[BENCHMARKS.md](BENCHMARKS.md)** - Offline deterministic suites (`security_benchmark`, `bench_industrial`, `token_projection_benchmark`), live multi-file holdouts (`hard_v1`, `unseen_v2`, `pass^3`), and Docker SWE-bench Lite (`5/5` built-in + `12`-task unseen acceptance)
- **[RELEASE_CLOSEOUT_v1.9.12.md](RELEASE_CLOSEOUT_v1.9.12.md)** - Current final closeout report covering the 7-dimension delivery audit, 4 P3 polish fixes, packaging/SBOM/isolated-install checks, and final verification gates
- **[RELEASE_CLOSEOUT_v1.9.11.md](RELEASE_CLOSEOUT_v1.9.11.md)** - Prior phase closing report covering `v1.9.11` control-receipt/preflight/NDJSON/scoring isolation fixes, two-round Gemini App `ACCEPT` cross-audit, and live Docker re-tests
- **[RELEASE_CLOSEOUT_v1.9.10.md](RELEASE_CLOSEOUT_v1.9.10.md)** - Prior phase closing report aligning `v1.6.0`–`v1.9.10` releases, security/audit closure, verification gates, and live 2-repeat Docker `unseen_v2` results
- **[RELEASE_CLOSEOUT_v1.5.0.md](RELEASE_CLOSEOUT_v1.5.0.md)** - Historical phase closing report aligning `v1.1.1`–`v1.5.1` releases, CI runs, verification gates, benchmark tables, and known boundaries
- **[ARCHITECTURE.md](ARCHITECTURE.md)** - System architecture diagrams, runtime flow, and 64-state transition model
- **[CLI_REFERENCE.md](CLI_REFERENCE.md)** - Complete CLI reference (`run`, `run-plan`, `run-model`, `inspect`, `list-runs`, `doctor`, `math-audit`, `serve`, `shell`)
- **[DESIGN.md](../DESIGN.md)** - Web Gateway and LibreChat `v0.8.9` shell bridge design contract
- **[CONTRIBUTING.md](../CONTRIBUTING.md)** - Developer onboarding, kernel change rules, and testing tiers
- **[CHANGELOG.md](../CHANGELOG.md)** - Public release notes
- **[RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md)** - Pre-release verification checklist

## Architecture Summary: 64-State Boolean Automaton ($Q_6$)

Every run transitions through a bounded 6-bit state space ($0 \le s \le 63$) on the hypercube $Q_6 = \{0, 1\}^6$, partitioned into outer context bits $\phi_{\text{out}} \in \{0, 1\}^3$ and inner execution bits $\phi_{\text{in}} \in \{0, 1\}^3$:

```text
Example: Status Code 40 = 0b101000
- Outer phase: 101 -> safety boundary condition
- Inner phase: 000 -> unverified / blocked execution state
- Action: deterministic halt with reason "safety_boundary"
```

Static automaton scope (`onecode math-audit`):
- **64-state Q6 graph**: **56 self-loop fixed points** (terminal or idempotent checkpoint states on repeated fault inputs) and **8 strictly energy-decreasing edges** ($\Delta V < 0$ for reversible recovery/cooldown paths).
- **Runtime termination**: Multi-turn bounded execution is enforced mechanically by `--max-turns`, `turn_budget`, stagnation/repeat guards, and resource budgets.

## Testing, Verification & Benchmarks

- **Core functional gate**: `bash scripts/verify-core.sh`
- **Meta/contract gate**: `bash scripts/verify-meta.sh` (`tests/meta/`: README links, GPL-3.0-only consistency, DESIGN/hygiene/closure contracts, public sanitization check)
- **Full CI gate**: `bash scripts/verify.sh` (all unit tests, `ruff`, `mypy`, AST line-count limits, `coverage >= 75%`, `onecode doctor`)
- **Adversarial security benchmark**: `PYTHONPATH=src python3 scripts/security_benchmark.py` (`22/22` vectors enforced via `tests/test_security_suite.py`)
- **Token projection benchmark**: **[scripts/token_projection_benchmark.py](../scripts/token_projection_benchmark.py)** (reproducible zero-API benchmark verifying `shell_projection` compression and checkpoint telemetry footprint)
- **Smoke diagnostics**: `onecode doctor` & `onecode math-audit`

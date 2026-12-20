# Contributing to OneCode

Thank you for considering contributing to OneCode! This guide will help you get started.

## Quick Start

1. **Set up development environment** (package dist name: `onecode-kernel`):
   ```bash
   git clone <repository-url>
   cd onecode
   python3 -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   pip install -e ".[tui,dev]"
   ```

2. **Verify your setup**:
   ```bash
   bash scripts/verify.sh
   ```
   This runs compilation, source-quality checks, lockfile validation, `ruff`, `mypy`, the full `unittest` suite, `coverage` (`--fail-under=75`), and `onecode doctor`.

3. **Run smoke checks**:
   ```bash
   onecode doctor
   onecode math-audit
   ```

## Understanding OneCode Architecture

OneCode uses a **deterministic 64-state Boolean automaton ($Q_6$)** for execution governance:

- Every run produces a **6-bit status code** (`0`–`63`).
- Bits `0–2` encode the inner execution state vector (file asset & verifier status).
- Bits `3–5` encode the outer context vector (contracts, sandbox & scheduling context).
- Example: status code `40` (`0b101000`) represents an outer safety boundary condition (`101`) overriding an unverified inner state (`000`), triggering a Priority 1 `halt` with reason `safety_boundary`.

### Transition Priority Hierarchy

1. **Hard safety boundaries** (path breach, tamper detection, timeout) override all other signals.
2. **Load-balance pressure** (saturated / active-high or idle / active-low extremes) triggers `cooldown` or `discover`.
3. **Domain interaction rules** map `(outer, inner)` classes (`safety`, `runtime`, `config`, `context`) to `accelerate`, `continue`, `recover`, `checkpoint`, `throttle`, or `halt`.
4. **Neutral fallback** keeps the system fail-closed when an outcome reason is unmapped.

### Debugging Status Codes

1. Inspect the run ledger and evidence chain:
   ```bash
   onecode inspect --workspace /path --run-id <run-id>
   ```
2. Check `state_profile` and transition fields (`status_code`, `transition_action`, `transition_reason`, `dispatch_decision`).
3. Verify table invariants:
   ```bash
   onecode math-audit
   ```

## Development Guidelines

### Code Changes

1. Write a failing regression test first, then implement the fix.
2. Keep changes focused and preserve strict determinism: same input -> same output.
3. Run `bash scripts/verify.sh` before committing.

### Kernel Changes

Changes under `src/onecode/kernel/` require extra scrutiny:

- **No parallel heuristic overrides** bypassing `core_state_policy` or `rule_schema`.
- **Keep L0 / L1 / L2 boundaries strict**: progress scores or telemetry never relax L0 safety or delivery gates.
- **Add tests for new transitions or reasons** and keep `onecode math-audit` reporting `invariants_ok: true`.

### Testing Requirements

- **Core functional suite**: `bash scripts/verify-core.sh`
- **Repository & hygiene meta suite**: `bash scripts/verify-meta.sh`
- **Full CI gate**: `bash scripts/verify.sh` (`ruff`, `mypy`, AST line bounds, `unittest discover -s tests`, coverage `>= 75%`, `onecode doctor`)
- **Adversarial security regression**: `PYTHONPATH=src python3 scripts/security_benchmark.py` (`22/22` enforced)

### What NOT to Commit

- `.env`, `.env.*` files
- Generated run data under `.onecode/`
- Temporary workspaces (`/tmp/onecode-*`)
- Private keys or provider credentials
- Unsanitized benchmark logs or local paths

## Pull Request Process

1. Verify locally with `bash scripts/verify.sh` and `onecode doctor`.
2. Write clear, focused commit messages explaining what changed and why.
3. Keep `docs/INDEX.md` and `CHANGELOG.md` updated for user-facing changes.

## Design Philosophy

1. **Local-first**: Zero runtime third-party kernel dependencies.
2. **Deterministic**: Same input -> same output, always.
3. **Evidence-based**: Append-only records and tamper-evident SHA-256 chains.
4. **Rule closure**: External facts are evidence, not law.
5. **Formal state model**: Control-theoretic state machine over opaque heuristics.

## License

OneCode is licensed under **GPL-3.0-only**. All contributions must be compatible with this license.

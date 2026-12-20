# Release Checklist

## Pre-Release Verification Gate

- [ ] Working tree is clean except intentional release files.
- [ ] `bash scripts/verify-core.sh` passes.
- [ ] `bash scripts/verify-meta.sh` passes (including `test_public_sanitization.py`).
- [ ] `bash scripts/verify.sh` passes (compile, source quality, lockfile check, ruff, mypy, unit tests, coverage >= 75%, doctor).
- [ ] `PYTHONPATH=src python3 scripts/bench_industrial.py --run-redlines` exits `0`.
- [ ] `PYTHONPATH=src python3 scripts/security_benchmark.py` passes `22/22`.
- [ ] `scripts/generate_sbom.py` emits valid CycloneDX 1.5 and SPDX 2.3 JSON with `GPL-3.0-only` and zero runtime dependencies.
- [ ] Standalone wheel (`onecode-kernel`) builds offline and passes `scripts/check_wheel_assets.py`.
- [ ] Isolated core-only venv installs the wheel and passes `onecode doctor` and `python -B -I scripts/check_installed_core.py`.
- [ ] Zero third-party runtime dependencies are introduced in `pyproject.toml`.
- [ ] All markdown documentation matches `GPL-3.0-only`.
- [ ] No local paths, personal identifiers, credentials, or private logs exist in the repository tree.

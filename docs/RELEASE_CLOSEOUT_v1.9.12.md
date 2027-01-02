# OneCode `v1.9.12` Final Closing Report / 最终收尾与交付报告

- **Release / Version**: `onecode-kernel` **`v1.9.12`** (annotated tag `v1.9.12`)
- **Closeout Date**: `2027-01-02`
- **License**: `GPL-3.0-only` (zero third-party runtime kernel dependencies)
- **Parity Statement**: `claims_mainstream_parity: false`
- **Status**: **Final Closeout / 正式结项交付** (all 7 audit dimensions verified, 4 final P3 polish items resolved, full release checklist passed)

---

## 1. Executive Summary / 总结结论

Following the `v1.9.11` architectural fix release (`5baf327`), a final 7-dimension read-only delivery audit confirmed zero P0, P1, or P2 defects and identified four minor P3 polish items. `v1.9.12` resolves all four items cleanly with focused regression tests (`tests/test_v1912_final_polish.py`), refreshes `SECURITY.md` and `README.md` to match the live codebase, and completes every item in [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md).

在 `v1.9.11`（`5baf327`）完成底层架构根因修复与两轮独立交叉审查验收后，新一轮七维度只读全面复审确认 **零 P0 / P1 / P2 缺陷**，仅检出 4 项轻微 P3 细节。`v1.9.12` 将这 4 项细节全部修复闭环、补齐回归测试（`tests/test_v1912_final_polish.py`），同步刷新 `SECURITY.md` 与 `README.md`，并完整通过发布清单全部门禁，正式封板收尾。

---

## 2. Final P3 Polish Fixes in `v1.9.12` / 四项 P3 收尾修复清单

| # | Area | Files | Fix Applied / 修复内容 |
|---|---|---|---|
| 1 | **Path-qualified Python `-m pytest` recognition** | `src/onecode/kernel/native_verifiers.py` | Delegated path-qualified interpreter tokens (`/` or `\`) in `native_test_runner()` to `_python_executable_allowed()` so trusted interpreters like `<venv>/bin/python -m pytest` are recognized and guarded consistently while untrusted shadows (`/workspace/evil/python3`, `/workspace/evil/python3.12`) stay rejected. |
| 2 | **MCP `onecode_verify` response symmetry** | `src/onecode/kernel/mcp_server.py` | Unified the auto-detected `onecode_verify` return dict with the explicit-verifier path so both include `exit_code`, redacted `stdout_tail`, and redacted `stderr_tail`. |
| 3 | **Top-level CLI version flag** | `src/onecode/cli.py` | Added `-V` / `--version` on the top-level `onecode` parser (`onecode 1.9.12`) without conflicting with `release snapshot/stage --version`. |
| 4 | **Security & shell doc alignment** | `SECURITY.md`, `README.md`, `DESIGN.md`, `docs/INDEX.md` | Updated `SECURITY.md` supported version line to `1.9.x` (`1.9.12`), replaced the placeholder org URL with fork-neutral `<owner>/<repo>`, documented the loopback `Host` / DNS-rebinding (`SEC-17`) reverse-proxy requirement, and aligned `README.md` MCP tool count/approval list (`11` tools including `onecode_recover_workspace`). |

---

## 3. Seven-Dimension Delivery Audit / 七维度交付复审总览

1. **Remote & Multi-Python CI**: Verified prior release `v1.9.11` (`5baf327`) passed GitHub Actions `verify` matrix across Python `3.11`, `3.12`, and `3.13` (`ubuntu-latest`, run `52676178168`).
2. **Offline Packaging & Isolated Install**: Built wheel and sdist cleanly via `uv build`, validated wheel assets (`scripts/check_wheel_assets.py`), generated CycloneDX + SPDX SBOMs (`scripts/generate_sbom.py`), and installed solely the wheel into a fresh isolated venv passing `onecode --version`, `onecode doctor`, and `scripts/check_installed_core.py`.
3. **Kernel Tests, Static Analysis & Automaton**: Full `unittest`, `ruff`, `mypy`, AST line-count checks, `audit-self --no-unittest`, and `math-audit` (`invariants_ok: true`, 64 states: 56 fixed points + 8 strictly energy-decreasing edges).
4. **Six-Layer Security & Industrial Redlines**: `scripts/security_benchmark.py` (`22/22`) and `scripts/bench_industrial.py --run-redlines` (`100.0%` zero-violation rate, `NC-01..05` & `FS-01..02` passed).
5. **Persistence, WAL, Recovery & Locking**: Confirmed manifest size check precedes checkpoint writes, JSONL U+2028/2029/0085 escaping matches line splitting, cross-segment WAL `prev_seg` and corrupt-tail quarantine recovery remain intact, and macOS case-canonical workspace locking functions properly.
6. **Web API, MCP & LibreChat `v0.8.9` Shell**: Verified bearer token + loopback `Host`/`Origin` enforcement across all endpoints and `/metrics`, `stdin` password handoff for local user creation, LibreChat `v0.8.9` provenance check, and `ONECODE_HOME` + workspace root propagation to the 11-tool stdio MCP server.
7. **Sanitization & Live Docker Evidence**: Zero privacy/path/credential leaks (`verify-meta.sh` `14/14` OK). Prior live Docker results remain documented in [RELEASE_CLOSEOUT_v1.9.11.md](RELEASE_CLOSEOUT_v1.9.11.md) (`py_pytest`, `django__django-11099`, `pytest-dev__pytest-5692`) and [RELEASE_CLOSEOUT_v1.9.10.md](RELEASE_CLOSEOUT_v1.9.10.md) (`unseen_v2` 2-repeat: `8/8` sandbox-effective, `6/8` pass & `deliverable=True`, `6/7` ex-HTTP `524`, `0` regressions).

---

## 4. Final Verification Gates (`v1.9.12`) / 最终工程与脱敏门禁

| Gate | Command | Verified Result |
|---|---|---|
| Full unit test suite | `.venv/bin/python -B -m unittest discover -s tests` | **`3,082` tests OK** (`0` failures, `0` errors, `skipped=6`, `171.073s`) |
| Static & lock checks | `bash scripts/verify.sh --skip-tests` | **`compileall`, `source-quality`, `uv-lock-check`, `ruff`, `mypy` (`169` files, 0 issues), `doctor` ok** |
| Meta & sanitization suite | `bash scripts/verify-meta.sh` | **`14/14` OK** (`6.229s`, `0` legacy/privacy tokens) |
| Adversarial security suite | `PYTHONPATH=src .venv/bin/python -B scripts/security_benchmark.py` | **`22/22 (100.0%)` blocked/enforced** (`386.73 ms`) |
| Industrial redline harness | `PYTHONPATH=src .venv/bin/python -B scripts/bench_industrial.py --run-redlines` | **`100.0%` Zero-Violation Rate** (`NC-01..05` & `FS-01..02` PASSED) |
| Fast kernel self-audit | `.venv/bin/python -B -m onecode.cli audit-self --no-unittest` | **`status: "ok"`** (`status_code: 63`, `production_ready: true`) |
| Wheel, SBOM & clean-venv install | `uv build` + `check_wheel_assets.py` + `generate_sbom.py` + `check_installed_core.py` | **All exit `0`** (`onecode 1.9.12`, `doctor` rc `0`, **`50/50` OK** in `4.568s`) |
| Release diff leakage scan | Automated regex scan (host paths, personal handles, keys, private hosts) | **`0` hits** |

---

## 5. Known Boundaries / 已知定位与使用边界

- **`claims_mainstream_parity: false`**: OneCode is positioned as a **self-hosted bounded-preview** autonomous coding agent kernel; it does not claim full leaderboard parity with commercial monoliths.
- **Docker Prerequisite**: Full OS and network isolation (`--network none --cap-drop ALL --read-only`) requires Docker (`onecode doctor` reports `production_ready: true`). Host mode (`ONECODE_RUN_COMMAND_SANDBOX=host`) is strictly for trusted local workspaces.
- **Loopback Web Boundary**: `onecode serve` validates loopback `Host` headers to prevent DNS rebinding; expose across machines only behind an authenticated reverse proxy forwarding a loopback `Host`.
- **License**: **`GPL-3.0-only`**.

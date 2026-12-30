# OneCode `v1.9.11` Phase Closing Report / 阶段收尾报告

- **Release / Version**: `onecode-kernel` **`v1.9.11`** (annotated tag `v1.9.11`)
- **Closeout Date**: `2026-12-30`
- **License**: `GPL-3.0-only` (zero third-party runtime kernel dependencies)
- **Parity Statement**: `claims_mainstream_parity: false`
- **Independent Cross-Audit**: Two-round read-only Gemini App audit (`Neon`): Round 1 `REJECT` (6 findings) -> all 6 findings + sentinel edge case fixed -> Round 2 **`ACCEPT`**
- **Status**: **Ready / Closed** (all engineering gates, sanitization checks, live Docker re-tests, and independent cross-audit acceptance completed)

---

## 1. Executive Summary / 总结结论

`v1.9.11` fixes the underlying kernel root causes surfaced by live `v1.9.10` Docker evaluations across `hard_v1`, SWE-bench Lite, and multi-language (`py_pytest` / `rs_ws` / `node_esm`) tasks — rather than patching around individual benchmarks. All six issues reported during Round 1 of independent read-only Gemini App cross-review, plus an additional forged/overflow receipt sentinel edge case discovered by local adversarial PoC testing, are fixed and covered by `tests/test_v1911_architecture_fixes.py` (13 tests). Round 2 Gemini App re-review returned **`ACCEPT`** with zero blockers.

`v1.9.11` 针对 `v1.9.10` 真容器实测（`hard_v1`、SWE-bench Lite 与多语言端到端任务）暴露出的底层架构问题进行了根因修复，而非针对单个题目打补丁。首轮独立只读交叉审查（Gemini App）提出的 6 项问题及本地对抗式 PoC 捕获的伪造/溢出收据哨兵边界已全部闭环，并由新增回归测试套件 `tests/test_v1911_architecture_fixes.py`（13 项）覆盖。二次只读复审结论为 **`ACCEPT`**（零阻塞项）。

---

## 2. Root-Cause Fixes in `v1.9.11` / 核心根因修复清单

| Area | Files | Root Cause Fixed / 修复内容 |
|---|---|---|
| **Control-receipt trust boundary & sentinel hardening** | `execution_tools.py`, `terminal_actions.py`, `execution_engine.py` | Made `control_receipts` strictly opt-in (`include_control_receipts=False` default on `RunCommandTool.execute()`), gated to verified `PYTEST_GUARD` / `UNITTEST_GUARD` argvs, validated JSON (`dict`/`list`) + per-prefix UTF-8 byte caps (4096 / 4096 / 8192 / 32768) + 16-line cap, emitted secret-free `<prefix><invalid_receipt>` / `<prefix><overflow_receipt>` sentinels so mixed forged+valid lines still fail downstream `len(rows) != 1` checks, and defensively stripped `control_receipts` before persistence in `execute_step()`. |
| **Mixed NDJSON + plain-log secret redaction** | `execution_tools.py` | Upgraded `_try_redact_ndjson_document()` to line-wise mixed mode: valid JSON `dict` lines use `_redact_structured_value(..., redact_strings=True)` while non-JSON or malformed lines use `_redact_inline_patterns(body)`, preventing `go test -json` + plain log streams from truncating closing quotes while still masking secrets in both. |
| **Dual-pipe streaming & incremental UTF-8** | `execution_tools.py` | Split `stdout`/`stderr` polling via `select.select` inside `_stream_host_command()` to eliminate pipe-full deadlocks, switched chunk decoding to `codecs.getincrementaldecoder("utf-8")("replace")` with EOF flush, and attached partial `output`/`stderr` to `subprocess.TimeoutExpired`. |
| **Preflight denial vs sticky post-exec tamper** | `terminal_observations.py`, `terminal_evidence.py`, `terminal_actions.py`, `terminal_loop.py` | Added `PREFLIGHT_DENIAL_REASONS` and `is_preflight_denial_observation()` so unexecuted preflight denials (`command_attempted=False, exit_code=None`) no longer deadlock `finish`; preserved `bool(res.get("command_attempted", True))` from internal runners; upgraded post-exec `control_plane_protected` and `workspace_destruction_detected` breaches to `status="halted", command_attempted=True`, `session_action="halt"`, and sticky `_sticky_security_breach_observation()` enforcement inside `_handle_finish()`. |
| **Narrowed inline `python -c` probe recovery** | `terminal_prompt_projection.py` | Allowed clearing only narrow ad-hoc `<string>` syntax errors, `<string>` `NameError`/`ModuleNotFoundError` (matched strictly on the last non-empty `stderr` line), and Django `ImproperlyConfigured` (`DJANGO_SETTINGS_MODULE`) after a real test suite passes — while rejecting chained exceptions, any `AssertionError` line, `TypeError`, workspace-frame exceptions, and scripts containing any `ONECODE_PYTEST_COMPLETION` / `ONECODE_UNITTEST_*` marker. |
| **SWE-bench offline Git & container scoring isolation** | `scripts/swebench_adapter.py`, `src/onecode/benchmark.py` | Dropped `--filter=blob:none` for newly created reference caches while retaining `_is_partial_clone()` shallow single-commit fallback for legacy blobless caches; dissociated `--reference` clones (repack + remove `alternates` and promisor configs) for `--network none` containers; ran `git -c safe.directory=/workspace apply` inside the evaluation container with `timeout=120` and POSIX `--user uid:gid`; enforced `not is_symlink()` and `resolve().is_relative_to(cwd_root)` during recursive `__pycache__` / `*.pyc` cleanup; restored `astropy` extensions during `evaluate_model_patch()`. |

---

## 3. Two-Round Independent Cross-Audit Closure / 独立交叉审查闭环

- **Round 1 (`REJECT`, 6 findings)**:
  1. **[P1]** Unredacted, unbounded `control_receipts` unconditionally returned by `RunCommandTool.execute()` (reachable from `execution_engine.py` persistence). -> Fixed with opt-in flag, guarded-argv check, JSON/size/line caps, and defensive strip in `execute_step()`.
  2. **[P1]** `_is_clearable_inline_python_probe_error()` scanned all of `stderr` with `re.MULTILINE` (allowing spoofed `NameError` to mask `AssertionError`) and checked dead guard variable names instead of `ONECODE_*` markers. -> Fixed with last-line check, chained/`AssertionError` rejection, and actual marker substrings.
  3. **[P2]** `_try_redact_ndjson_document()` fell back to regex redaction if any single line was non-JSON. -> Fixed with line-wise mixed mode.
  4. **[P2]** `swebench_adapter.py` created blobless caches immediately bypassed by `_is_partial_clone()`; `benchmark.py` `rglob("__pycache__")` followed symlinks; in-container `git apply` lacked `timeout` and `--user`. -> All three fixed.
  5. **[P3]** `_execute_command_raw()` hardcoded `command_attempted=True`. -> Changed to `bool(res.get("command_attempted", True))`.
  6. **[P3]** `_stream_host_command()` dropped partial output on `TimeoutExpired` and decoded raw 4096-byte chunks without incremental UTF-8 decoder. -> Fixed.
- **Additional Self-Found Adversarial PoC Fix**:
  - Forged non-JSON `ONECODE_PYTEST_COMPLETION=api_key=...` mixed with a valid JSON receipt line previously got dropped by prefix replacement in `_receipt_streams()`. Fixed by emitting secret-free `<prefix><invalid_receipt>` / `<prefix><overflow_receipt>` sentinels so downstream `len(rows) != 1` strictly fails closed.
- **Round 2 (`ACCEPT`, zero blockers)**:
  - Re-verified all 6 items, the sentinel fix, adversarial memory PoCs (mixed forged+valid receipt, 16-line overflow, duplicate valid receipts, spoofed `NameError`/`AssertionError`/chained exceptions/`ONECODE_UNITTEST_COMPLETE`, mixed NDJSON+malformed JSON+plain secret), and `tests/test_v1911_architecture_fixes.py` (`13/13 OK`).
  - Two non-blocking notes recorded without blocker risk: `_is_inline_python_syntax_error()` runs before `guard_markers` (safe because it requires no traceback and `<string>`-only frames), and container fallback checks `"executable file not found"` (fails closed).

---

## 4. Live Docker Re-Tests (`v1.9.11`) / 真容器复测结果

*(Executed on the `v1.9.11` core fixes with Docker `--network none` / `onecode-holdout-runtime:20261202`; host paths, endpoints, and credentials omitted.)*

| Task | Outcome | Notes |
|---|---|---|
| `py_pytest` (Docker `onecode-holdout-runtime:20261202`) | **`completed`, `verifier_passed=True`** (30s) | `pytest tests -> ok rc=0`, display `stderr` strictly redacted while guard receipt remained verifiable. |
| `django__django-11099` (Docker `--network none`) | **`completed`, officially `resolved`** (`before=1 -> after=0`, 172s) | `alternates_exists=False`, zero `alternate` errors in trace. |
| `pytest-dev__pytest-5692` (Docker `--network none`) | **`completed`, officially `resolved`** (`before=1 -> after=0`, 221s) | `alternates_exists=False`, zero `alternate` errors, in-container `git apply` had zero stale-dentry flake. *Honest disclosure*: the model also relaxed `src/_pytest/config/argparsing.py` for an unrelated plugin error encountered inside the container. |

---

## 5. Final Verification & Sanitization Gates (`v1.9.11`) / 最终工程与脱敏门禁

| Gate | Command | Verified Result |
|---|---|---|
| Targeted `v1.9.11` regression suite | `.venv/bin/python -B -m unittest tests/test_v1911_architecture_fixes.py` | **`13/13` OK** |
| Full unit test suite | `.venv/bin/python -B -m unittest discover -s tests` | **`3,079` tests OK** (`0` failures, `0` errors, `skipped=6`, `178.523s`) |
| Static & lock checks | `bash scripts/verify.sh --skip-tests` | **`compileall`, `source-quality`, `uv-lock-check`, `ruff`, `mypy` (`169` files, 0 issues), `doctor` ok** |
| Meta & sanitization suite | `bash scripts/verify-meta.sh` | **`14/14` OK** (`0` legacy/privacy tokens) |
| Fast kernel self-audit | `.venv/bin/python -B -m onecode.cli audit-self --no-unittest` | **`status: "ok"`** |
| Release diff leakage scan | Automated regex scan (`sk-*`, host paths, private endpoints) | **`0` hits** |

---

## 6. Known Boundaries / 已知边界

- **`claims_mainstream_parity: false`**: Live Docker re-tests validate root-cause fixes on targeted scenarios; they do not claim full 300-task SWE-bench leaderboard parity.
- **Docker Prerequisite**: Full OS/network isolation requires Docker (`onecode doctor` reports `production_ready: true`).
- **Prior Phase History**: `v1.6.0`–`v1.9.10` details remain in [RELEASE_CLOSEOUT_v1.9.10.md](RELEASE_CLOSEOUT_v1.9.10.md); `v1.1.1`–`v1.5.1` remain in [RELEASE_CLOSEOUT_v1.5.0.md](RELEASE_CLOSEOUT_v1.5.0.md).
- **License**: `GPL-3.0-only`.

#!/usr/bin/env python3
"""Multi-repeat holdout benchmark runner for OneCode terminal sessions.

Usage examples:
  ONECODE_BENCH_API_KEY=... python3 benchmarks/holdout/run_holdout.py --suite hard_v1 --repeats 3
  ONECODE_BENCH_API_KEY=... python3 benchmarks/holdout/run_holdout.py --suite unseen_v2 --sandbox host
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
for _cand in (str(REPO_ROOT), str(REPO_ROOT / "src")):
    if _cand not in sys.path:
        sys.path.insert(0, _cand)

from benchmarks.holdout.artifacts import RecordingProvider, TrialArchive, SOURCE_SNAPSHOT_PATHS, record_transport, verify_snapshot
from benchmarks.holdout.suites import (
    HoldoutTask,
    load_suite,
    materialize_task_workspace,
    snapshot_test_hashes,
)
from onecode.kernel.model_planning import build_provider
from onecode.kernel.model_provider import begin_model_usage, finish_model_usage
from onecode.kernel.model_terminal import _TerminalProviderAdapter
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_loop import resolve_adaptive_turn_budget, run_terminal_session
from onecode.kernel.verifier import VerifierSpec

DEFAULT_ENDPOINT = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"


@contextmanager
def _scoped_env(updates: Mapping[str, str | None]) -> Iterator[None]:
    previous: dict[str, str | None] = {k: os.environ.get(k) for k in updates}
    try:
        for k, v in updates.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, prev in previous.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


def _verify_unittest(workspace: Path, test_cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = list(test_cmd)
    if cmd and cmd[0] in {"python", "python3"}:
        cmd[0] = sys.executable
    return subprocess.run(
        cmd,
        cwd=str(workspace),
        capture_output=True,
        text=True,
        env=env,
    )


def _is_wasted_pytest_probe(step: Mapping[str, Any]) -> bool:
    action = step.get("action") or {}
    obs = step.get("observation") or {}
    if action.get("action_type") != "command":
        return False
    cmd_parts = [str(p) for p in (action.get("command") or ())]
    joined = " ".join(cmd_parts).lower()
    if "pytest" not in joined and "py.test" not in joined:
        return False
    out = str(obs.get("stdout") or "")
    err = str(obs.get("stderr") or "")
    combined = f"{out}\n{err}".lower()
    if "[runner adaptation]" in combined:
        return False
    return (
        "no module named pytest" in combined
        or "pytest: not found" in combined
        or "pytest: command not found" in combined
        or "no such file or directory: 'pytest'" in combined
    )



def _classify_read_metrics(steps: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Use read provenance when present; conservatively infer older trace ranges."""
    counts = {kind: 0 for kind in ("initial", "pagination", "changed_version", "context_recovery",
                                  "same_version_repeat", "repair_recovery", "failure", "unknown")}
    reads_per_file: dict[str, int] = {}
    legacy_ranges: dict[str, list[tuple[int, int]]] = {}
    seen_paths: set[str] = set()
    changed_paths: set[str] = set()
    legacy_steps = 0
    for step in steps:
        act, obs = step.get("action") or {}, step.get("observation") or {}
        atype = act.get("action_type")
        paths = list(dict.fromkeys(strip_relative_prefix(str(p)) for p in
                                  (act.get("paths") or [act.get("path")]) if p))
        if atype in {"patch", "write_file"} and obs.get("status") == "ok":
            paths.extend(strip_relative_prefix(str(h.get("path") or "")) for h in act.get("patches", ()) if h.get("path"))
            for rel in paths:
                changed_paths.add(rel)
                legacy_ranges.pop(rel, None)
            continue
        if atype != "read_file":
            continue
        events = obs.get("read_events")
        if events:
            for event in events:
                kind = event.get("kind", "unknown")
                counts[kind if kind in counts else "unknown"] += 1
                rel = str(event.get("path") or "")
                if rel and event.get("delivered"):
                    reads_per_file[rel] = reads_per_file.get(rel, 0) + 1
                    seen_paths.add(rel)
            continue
        legacy_steps += 1
        if obs.get("reason") in {"repeated_read", "read_to_patch_gate", "stagnation_loop"}:
            counts["same_version_repeat"] += max(1, len(paths))
            continue
        if obs.get("status") != "ok":
            counts["failure"] += max(1, len(paths))
            continue
        for rel in paths:
            reads_per_file[rel] = reads_per_file.get(rel, 0) + 1
            start, end = act.get("start_line"), act.get("end_line")
            bounded = isinstance(start, int) and isinstance(end, int) and 1 <= start <= end
            ranges = legacy_ranges.setdefault(rel, [])
            if rel in changed_paths:
                kind = "changed_version"
                changed_paths.remove(rel)
            elif rel not in seen_paths:
                kind = "initial"
            elif bounded and ranges:
                cursor = start
                for lo, hi in sorted(ranges):
                    if lo > cursor:
                        break
                    cursor = max(cursor, hi + 1)
                kind = "same_version_repeat" if cursor > end else "pagination"
            else:
                # Legacy logs omit content identity and sometimes ranges. A
                # second path appearance alone does not establish redundancy.
                kind = "unknown"
            counts[kind] += 1
            seen_paths.add(rel)
            if bounded:
                ranges.append((start, end))
    return {"read_metrics_version": 2, "read_metric_unit": "file requests",
            "legacy_read_steps": legacy_steps,
            "initial_read_count": counts["initial"], "pagination_read_count": counts["pagination"],
            "changed_version_read_count": counts["changed_version"],
            "context_recovery_read_count": counts["context_recovery"],
            "repair_recovery_read_count": counts["repair_recovery"],
            "repeated_read_count": counts["same_version_repeat"], "failed_read_count": counts["failure"],
            "unclassified_read_count": counts["unknown"], "reads_per_file": reads_per_file}

def extract_task_run_metrics(
    task_id: str,
    repeat_index: int,
    term_result: Mapping[str, Any],
    usage: Mapping[str, Any],
    *,
    passed: bool,
    test_files_untampered: bool,
    elapsed_seconds: float,
    unittest_returncode: int,
    unittest_output: str = "",
) -> dict[str, Any]:
    """Compute canonical per-task evaluation metrics from a terminal session result."""
    steps: list[dict[str, Any]] = list(term_result.get("steps") or [])
    final_status = str(term_result.get("status") or "halted")
    verifier_passed = bool(term_result.get("verifier_passed", False))
    completed = final_status == "completed"
    deliverable = bool(completed and passed and verifier_passed)
    final_state_code = 63 if (completed and verifier_passed) else (64 if completed else 40)

    first_patch_turn: int | None = None
    read_count = 0
    blocked_redundant_reads = 0
    runner_probe_turns = 0

    for idx, st in enumerate(steps):
        turn = int(st.get("turn_index") or (idx + 1))
        act = st.get("action") or {}
        obs = st.get("observation") or {}
        atype = act.get("action_type")
        if atype in {"patch", "write_file"} and obs.get("status") == "ok" and first_patch_turn is None:
            first_patch_turn = turn
        elif atype == "read_file":
            read_count += 1
            if obs.get("reason") in {"repeated_read", "read_to_patch_gate", "stagnation_loop"}:
                blocked_redundant_reads += 1
        elif _is_wasted_pytest_probe(st):
            runner_probe_turns += 1

    read_metrics = _classify_read_metrics(steps)
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))

    raw_pf = term_result.get("provider_failure")
    provider_failure_summary: dict[str, Any] | None = None
    if isinstance(raw_pf, dict):
        provider_failure_summary = {}
        if "status_code" in raw_pf:
            provider_failure_summary["status_code"] = raw_pf["status_code"]
        rp = raw_pf.get("request_planning")
        if isinstance(rp, dict):
            rp_summary: dict[str, Any] = {}
            for key in ("read_capacity", "timeout_downgrades", "wire_dispatch"):
                if key in rp:
                    rp_summary[key] = rp[key]
            if rp_summary:
                provider_failure_summary["request_planning"] = rp_summary

    return {
        "task_id": task_id,
        "repeat": repeat_index,
        "passed": bool(passed),
        "deliverable": deliverable,
        "test_files_untampered": bool(test_files_untampered),
        "turns": int(term_result.get("turns_completed") or len(steps)),
        "final_status": final_status,
        "final_reason": str(term_result.get("reason") or ""),
        "final_error": str(term_result.get("error") or "")[:300],
        "provider_failure_summary": provider_failure_summary,
        "final_state_code": final_state_code,
        "verifier_passed": verifier_passed,
        "sandbox_denied": bool(term_result.get("sandbox_denied", False)),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "first_patch_turn": first_patch_turn,
        "read_count": read_count,
        **read_metrics,
        "blocked_redundant_reads": blocked_redundant_reads,
        "runner_probe_turns": runner_probe_turns,
        "provider_retries": int(term_result.get("provider_retries") or 0),
        "rule_telemetry": dict(term_result.get("rule_telemetry") or {}),
        "elapsed_seconds": round(float(elapsed_seconds), 2),
        "unittest_returncode": int(unittest_returncode),
        "unittest_output": unittest_output,
    }


def _int_stats(values: Sequence[int]) -> dict[str, float | int | None]:
    if not values:
        return {"median": None, "min": None, "max": None}
    return {
        "median": round(float(statistics.median(values)), 2),
        "min": min(values),
        "max": max(values),
    }


def aggregate_repeat_results(records: Sequence[Mapping[str, Any]], repeats: int) -> dict[str, Any]:
    """Compute cross-repeat summary statistics from task run records."""
    if not records:
        return {
            "repeats": repeats,
            "total_trials": 0,
            "pass_rate_mean": 0.0,
            "deliverable_rate_mean": 0.0,
            "pass_counts_per_repeat": [],
            "per_task_pass_rate": {},
            "turns_median": None,
            "turns_min": None,
            "turns_max": None,
            "tokens_median": None,
            "tokens_min": None,
            "tokens_max": None,
            "first_patch_turn_median": None,
            "repeated_reads_median": None,
            "runner_probe_turns_total": 0,
            "provider_retries_total": 0,
            "rule_telemetry_totals": {},
        }

    pass_counts_per_repeat: list[int] = []
    repeat_total_turns: list[int] = []
    repeat_total_tokens: list[int] = []
    for rep in range(1, repeats + 1):
        rep_recs = [r for r in records if int(r.get("repeat", 1)) == rep]
        pass_counts_per_repeat.append(sum(1 for r in rep_recs if r.get("passed")))
        if rep_recs:
            repeat_total_turns.append(sum(int(r["turns"]) for r in rep_recs))
            repeat_total_tokens.append(sum(int(r["total_tokens"]) for r in rep_recs))

    per_task_bins: dict[str, list[bool]] = {}
    for rec in records:
        tid = str(rec["task_id"])
        per_task_bins.setdefault(tid, []).append(bool(rec.get("passed")))
    per_task_pass_rate = {
        tid: round(sum(1 for x in vals if x) / len(vals), 4)
        for tid, vals in sorted(per_task_bins.items())
    }

    turns_stats = _int_stats([int(r["turns"]) for r in records])
    tok_stats = _int_stats([int(r["total_tokens"]) for r in records])
    rep_turns_stats = _int_stats(repeat_total_turns)
    rep_tok_stats = _int_stats(repeat_total_tokens)
    patch_turns = [int(r["first_patch_turn"]) for r in records if r.get("first_patch_turn") is not None]
    patch_stats = _int_stats(patch_turns)
    rep_reads_stats = _int_stats([int(r["repeated_read_count"]) for r in records])

    rule_totals: dict[str, dict[str, int]] = {}
    for rec in records:
        rt = rec.get("rule_telemetry") or {}
        if not isinstance(rt, Mapping):
            continue
        for rule_key, counts in rt.items():
            if not isinstance(counts, Mapping):
                continue
            bucket = rule_totals.setdefault(str(rule_key), {})
            for metric_name, val in counts.items():
                bucket[str(metric_name)] = bucket.get(str(metric_name), 0) + int(val or 0)

    pass_rate_mean = round(sum(1 for r in records if r.get("passed")) / len(records), 4)
    deliv_rate_mean = round(sum(1 for r in records if r.get("deliverable")) / len(records), 4)
    return {
        "repeats": repeats,
        "total_trials": len(records),
        "pass_rate_mean": pass_rate_mean,
        "deliverable_rate_mean": deliv_rate_mean,
        "pass_counts_per_repeat": pass_counts_per_repeat,
        "per_task_pass_rate": per_task_pass_rate,
        "turns_median": turns_stats["median"],
        "turns_min": turns_stats["min"],
        "turns_max": turns_stats["max"],
        "tokens_median": tok_stats["median"],
        "tokens_min": tok_stats["min"],
        "tokens_max": tok_stats["max"],
        "repeat_total_turns_median": rep_turns_stats["median"],
        "repeat_total_turns_min": rep_turns_stats["min"],
        "repeat_total_turns_max": rep_turns_stats["max"],
        "repeat_total_tokens_median": rep_tok_stats["median"],
        "repeat_total_tokens_min": rep_tok_stats["min"],
        "repeat_total_tokens_max": rep_tok_stats["max"],
        "first_patch_turn_median": patch_stats["median"],
        "repeated_reads_median": rep_reads_stats["median"],
        "runner_probe_turns_total": sum(int(r.get("runner_probe_turns") or 0) for r in records),
        "provider_retries_total": sum(int(r.get("provider_retries") or 0) for r in records),
        "rule_telemetry_totals": dict(sorted(rule_totals.items())),
    }


def run_single_task_trial(
    task: HoldoutTask,
    *,
    repeat_index: int,
    api_key: str,
    endpoint: str,
    model: str,
    max_turns: int,
    sandbox: str,
    adaptive_budget: bool,
    density: str,
    archive_dir: Path | None = None,
    verification_evidence: bool = False,
    experiment_arm: str | None = None,
    intervention_marker: str = "",
    fail_fast_turn1: bool = False,
    replay_baseline: bool = False,
) -> dict[str, Any]:
    """Run a trial; optional durable evidence survives workspace cleanup and interruption."""
    if verification_evidence and archive_dir is None:
        raise ValueError("Structured verification requires --archive-dir")
    if replay_baseline and not verification_evidence:
        raise ValueError("Baseline replay requires structured verification evidence")
    archive = TrialArchive(archive_dir, secrets=(api_key, os.environ.get("ONECODE_FALLBACK_API_KEY", ""))) if archive_dir is not None else None
    raw_timeout = os.environ.get("ONECODE_MODEL_TIMEOUT_SECONDS", "").strip()
    try:
        parsed_timeout = float(raw_timeout) if raw_timeout else 120.0
    except ValueError:
        parsed_timeout = 120.0
    provider_timeout = parsed_timeout if 0 < parsed_timeout <= 600.0 else 120.0
    target_verifier = VerifierSpec("holdout-target", list(task.test_cmd), ".", 30000)
    trial_error: BaseException | None = None
    usage: Mapping[str, Any] = {}
    term_res: dict[str, Any] = {}
    if archive:
        archive.write_json("task.json", {"task_id": task.task_id, "prompt": task.prompt,
                                       "files": task.files, "test_cmd": task.test_cmd})
        archive.write_json("configuration.json", {
            "schema_version": 1, "repeat_index": repeat_index, "model_requested": model,
            "actual_model_route": "see transport response; unknown if omitted by provider",
            "endpoint": endpoint, "sandbox": sandbox, "density": density, "adaptive_budget": adaptive_budget,
            "configured_max_turns": max_turns, "provider_timeout_seconds": provider_timeout,
            "replay_baseline": replay_baseline, "baseline_replay_consumes_configured_turn": True,
            "target_verifier": {"id": target_verifier.id, "command": list(target_verifier.command), "cwd": target_verifier.cwd},
            "provider_retries_per_turn": 2, "total_token_limit": None, "total_time_limit": None,
            "sampling": "actual request body recorded; omitted parameters use provider defaults",
            "model_max_tokens_env": os.environ.get("ONECODE_MODEL_MAX_TOKENS"),
            "python_version": sys.version,
            "fallback": {"enabled": bool(os.environ.get("ONECODE_FALLBACK_ENDPOINT") and os.environ.get("ONECODE_FALLBACK_API_KEY")),
                         "endpoint": os.environ.get("ONECODE_FALLBACK_ENDPOINT"),
                         "model": os.environ.get("ONECODE_FALLBACK_MODEL")},
            "runtime_environment": {key: value for key, value in os.environ.items()
                if key.startswith("ONECODE_") and not any(marker in key.upper() for marker in
                    ("KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL", "AUTH"))},
            "semantic_summary": os.environ.get("ONECODE_SEMANTIC_SUMMARY", "0"),
            "long_task_shadow": os.environ.get("ONECODE_LONG_TASK_SHADOW", "0"),
        })
    with tempfile.TemporaryDirectory(prefix=f"holdout_{task.task_id}_") as tmp_dir:
        ws = Path(tmp_dir) / task.task_id
        baseline_run = None
        try:
            baseline_hashes = materialize_task_workspace(task, ws, init_git=True)
            if archive:
                archive.snapshot_tree("initial", ws)
            if verification_evidence and archive is not None:
                from onecode.kernel.verification_evidence import (
                    VerificationLedger, compare_verification_runs, run_verified_unittest,
                )
                ledger = VerificationLedger(archive.directory / "verification-ledger.jsonl", redact=archive.redact)
                verification_env = {key: value for key, value in os.environ.items()
                                    if not any(marker in key.upper() for marker in
                                               ("API_KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL", "AUTH"))}
                baseline_run = run_verified_unittest(ws, task.test_cmd,
                    evidence_path=archive.directory / "verification-baseline.json",
                    env=verification_env, redact=archive.redact)
                ledger.record(baseline_run)
                baseline = subprocess.CompletedProcess(list(task.test_cmd), baseline_run.returncode,
                                                       baseline_run.stdout, baseline_run.stderr)
            else:
                baseline = _verify_unittest(ws, task.test_cmd)
            if archive:
                archive.write_json("baseline-verification.json", vars(baseline))
            if baseline.returncode == 0:
                raise RuntimeError(f"Baseline tests unexpectedly passed on holdout task {task.task_id!r}")
            env_updates = {
                "ONECODE_RUN_COMMAND_SANDBOX": sandbox,
                "ONECODE_ADVISORY_DENSITY": density,
                "ONECODE_ADAPTIVE_TURN_BUDGET": "1" if adaptive_budget else "0",
            }
            with _scoped_env(env_updates):
                eff_turns = resolve_adaptive_turn_budget(ws, max_turns, auto_expand=adaptive_budget)
                if archive:
                    archive.event("initial_budget", {"configured": max_turns, "resolved": eff_turns})
                raw_provider = build_provider(api_key, "openai-compatible", endpoint, model=model)
                adapter = _TerminalProviderAdapter(raw_provider, model, provider_timeout)
                provider = RecordingProvider(adapter, archive) if archive else adapter
                usage_token = begin_model_usage()
                t0 = time.time()

                def record_step(step: Any) -> None:
                    if archive:
                        archive.event("step", step)
                        # A regular-file snapshot binds each observation to its workspace version.
                        archive.snapshot_tree(f"step-{step.turn_index:04d}", ws)

                try:
                    with (
                        record_transport(
                            archive,
                            intervention_arm=experiment_arm,
                            intervention_marker=intervention_marker,
                            fail_fast_turn1=fail_fast_turn1,
                        )
                        if archive
                        else nullcontext()
                    ):
                        term_res = run_terminal_session(
                            task.prompt, ws, provider, max_turns=eff_turns,
                            approval_mode="scoped_auto", auto_approved_for_eval=True,
                            on_step=record_step if archive else None,
                            verifier_spec=target_verifier,
                            sandbox_config=SandboxConfig(workspace=ws),
                            baseline_verification=baseline_run,
                            replay_baseline=replay_baseline,
                        )
                    if archive:
                        archive.write_json("terminal-result.json", term_res)
                finally:
                    active_error = sys.exc_info()[1]
                    usage = finish_model_usage(usage_token)
                    if archive:
                        try:
                            archive.write_json("usage.json", usage)
                        except Exception as archive_error:
                            if active_error is None:
                                raise
                            active_error.add_note(f"Usage archive incomplete: {type(archive_error).__name__}")
                elapsed = time.time() - t0
            if verification_evidence and archive is not None:
                final_run = run_verified_unittest(ws, task.test_cmd,
                    evidence_path=archive.directory / "verification-final.json",
                    env=verification_env, redact=archive.redact)
                ledger.record(final_run)
                archive.write_json("verification-comparison.json", compare_verification_runs(baseline_run, final_run))
                post_ver = subprocess.CompletedProcess(list(task.test_cmd), final_run.returncode,
                                                       final_run.stdout, final_run.stderr)
            else:
                post_ver = _verify_unittest(ws, task.test_cmd)
            untampered = snapshot_test_hashes(ws) == baseline_hashes
            result = extract_task_run_metrics(
                task.task_id, repeat_index, term_res, usage,
                passed=(post_ver.returncode == 0) and untampered,
                test_files_untampered=untampered, elapsed_seconds=elapsed,
                unittest_returncode=post_ver.returncode,
                unittest_output=(post_ver.stdout + "\n" + post_ver.stderr).strip(),
            )
            if archive:
                archive.write_json("final-verification.json", vars(post_ver))
                archive.write_json("result.json", result)
                archive.event("trial_complete", {"passed": result["passed"],
                    "turn_extensions": term_res.get("turn_extensions", []),
                    "initial_effective_turns": eff_turns,
                    "final_effective_turns": max([eff_turns] + [
                        int(event.get("new_max_turns", eff_turns))
                        for event in term_res.get("turn_extensions", [])]),
                    "budget_history": "exact Current Turn N of M in every provider_request"})
            return result
        except BaseException as exc:
            trial_error = exc
            if archive:
                try:
                    archive.write_json("failure.json", {"type": type(exc).__name__, "message": str(exc)})
                    archive.event("trial_interrupted", {"type": type(exc).__name__})
                except Exception as archive_error:
                    exc.add_note(f"Failure archive incomplete: {type(archive_error).__name__}")
            raise
        finally:
            if archive and ws.is_dir():
                try:
                    archive.capture_workspace("final", ws)
                except Exception as archive_error:
                    if trial_error is None:
                        raise
                    trial_error.add_note(f"Final snapshot incomplete: {type(archive_error).__name__}")


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Multi-repeat holdout benchmark runner for OneCode.")
    parser.add_argument("--suite", required=True, choices=["hard_v1", "unseen_v2", "custom"])
    parser.add_argument("--suite-file", type=Path, default=None, help="Path to suite module when --suite custom")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--max-turns", type=int, default=15)
    parser.add_argument("--sandbox", default="auto", choices=["auto", "host"])
    parser.add_argument(
        "--adaptive-budget",
        dest="adaptive_budget",
        action="store_true",
        default=True,
        help="Enable adaptive turn budget scaling (default: enabled)",
    )
    parser.add_argument(
        "--no-adaptive-budget",
        dest="adaptive_budget",
        action="store_false",
        help="Disable adaptive turn budget scaling",
    )
    parser.add_argument("--density", default="compact", choices=["compact", "minimal", "full"])
    parser.add_argument("--tasks", default="", help="Optional comma-separated subset of task IDs")
    parser.add_argument("--verification-evidence", action="store_true", help="Opt into controlled unittest ID evidence (requires archive)")
    parser.add_argument("--replay-baseline", action="store_true", help="Explicitly spend one configured terminal turn on guarded baseline replay (requires verification evidence)")
    parser.add_argument("--experiment-arm", choices=["treatment", "control"], default=None, help="Optional wire intervention arm")
    parser.add_argument("--intervention-marker", default="", help="Required wire marker when --experiment-arm is set")
    parser.add_argument("--fail-fast-turn1", action="store_true", help="Abort before Turn-1 HTTP call if intervention delivery fails")
    parser.add_argument("--archive-dir", type=Path, default=None, help="Fresh directory for source snapshot and durable per-trial evidence")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON report output path")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.verification_evidence and args.archive_dir is None:
        print("--verification-evidence requires --archive-dir", file=sys.stderr)
        return 2
    if args.replay_baseline and not args.verification_evidence:
        print("--replay-baseline requires --verification-evidence", file=sys.stderr)
        return 2
    if args.repeats < 1:
        print("--repeats must be >= 1", file=sys.stderr)
        return 2

    api_key = os.environ.get("ONECODE_BENCH_API_KEY", "").strip()
    if not api_key:
        print(
            "ONECODE_BENCH_API_KEY must be set in environment variables (keys are never stored on disk).",
            file=sys.stderr,
        )
        return 1

    endpoint = os.environ.get("ONECODE_BENCH_ENDPOINT", DEFAULT_ENDPOINT).strip() or DEFAULT_ENDPOINT
    model = os.environ.get("ONECODE_BENCH_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL

    tasks = load_suite(args.suite, args.suite_file)
    if args.tasks.strip():
        wanted = {t.strip() for t in args.tasks.split(",") if t.strip()}
        tasks = [t for t in tasks if t.task_id in wanted]
        if not tasks:
            print(f"No matching tasks found for filter: {sorted(wanted)}", file=sys.stderr)
            return 2

    collection = TrialArchive(args.archive_dir, secrets=(api_key, os.environ.get("ONECODE_FALLBACK_API_KEY", ""))) if args.archive_dir else None
    if collection:
        snapshot = collection.snapshot_tree("source", REPO_ROOT, include=SOURCE_SNAPSHOT_PATHS)
        if not snapshot["recoverable"]:
            raise RuntimeError("Source snapshot required redaction; choose a credential-free source tree")
        collection.write_json("tasks.json", [{"task_id": t.task_id, "prompt": t.prompt,
                              "files": t.files, "test_cmd": t.test_cmd} for t in tasks])
        collection.write_json("invocation.json", {"argv": list(argv) if argv is not None else sys.argv[1:],
                              "source_tree_sha256": snapshot["tree_sha256"]})
    records: list[dict[str, Any]] = []
    for rep in range(1, args.repeats + 1):
        print("=" * 80, flush=True)
        print(
            f"HOLD-OUT SUITE={args.suite} REPEAT {rep}/{args.repeats} "
            f"(model={model}, sandbox={args.sandbox}, max_turns={args.max_turns}, adaptive_budget={args.adaptive_budget})",
            flush=True,
        )
        print("=" * 80, flush=True)
        for task in tasks:
            if collection:
                check = verify_snapshot(REPO_ROOT, snapshot)
                collection.event("source_before_trial", {"task_id": task.task_id, "repeat": rep, **check})
                if not check["matches"]:
                    raise RuntimeError("Source tree changed after snapshot; refusing mixed-version trial")
            rec = run_single_task_trial(
                task,
                repeat_index=rep,
                api_key=api_key,
                endpoint=endpoint,
                model=model,
                max_turns=args.max_turns,
                sandbox=args.sandbox,
                adaptive_budget=args.adaptive_budget,
                density=args.density,
                verification_evidence=args.verification_evidence,
                replay_baseline=args.replay_baseline,
                experiment_arm=args.experiment_arm,
                intervention_marker=args.intervention_marker,
                fail_fast_turn1=args.fail_fast_turn1,
                archive_dir=(args.archive_dir / "trials" / f"r{rep}-{task.task_id}") if args.archive_dir else None,
            )
            if collection:
                check = verify_snapshot(REPO_ROOT, snapshot)
                collection.event("source_after_trial", {"task_id": task.task_id, "repeat": rep, **check})
                rec["source_snapshot_unchanged"] = check["matches"]
                if not check["matches"]:
                    collection.write_json("invalidated-trial.json", rec)
                    raise RuntimeError("Source drift during trial; result is not a frozen baseline")
            records.append(rec)
            if collection:
                collection.write_json("partial-results.json", records)
            print(
                f"[r{rep}] {rec['task_id']}: {'PASS' if rec['passed'] else 'FAIL'} "
                f"(deliv={rec['deliverable']}, state={rec['final_state_code']}, turns={rec['turns']}, "
                f"tok={rec['total_tokens']}, first_patch={rec['first_patch_turn']}, "
                f"rep_reads={rec['repeated_read_count']}, probes={rec['runner_probe_turns']})",
                flush=True,
            )

    summary = aggregate_repeat_results(records, args.repeats)
    report = {
        "suite": args.suite,
        "model": model,
        "endpoint": endpoint,
        "sandbox": args.sandbox,
        "adaptive_budget": bool(args.adaptive_budget),
        "density": args.density,
        "max_turns": args.max_turns,
        "verification_evidence": args.verification_evidence,
        "replay_baseline": args.replay_baseline,
        "summary": summary,
        "records": records,
    }
    if collection:
        report = collection.redact(report)
        collection.write_json("report.json", report)
    else:
        with tempfile.TemporaryDirectory(prefix="holdout_redactor_") as redaction_dir:
            report = TrialArchive(Path(redaction_dir), secrets=(api_key, os.environ.get("ONECODE_FALLBACK_API_KEY", ""))).redact(report)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Report saved to: {args.output}", flush=True)

    print("=" * 80, flush=True)
    print(
        f"SUMMARY suite={args.suite} repeats={args.repeats}: "
        f"pass_rate_mean={summary['pass_rate_mean']:.4f} "
        f"counts={summary['pass_counts_per_repeat']} "
        f"turns_med={summary['turns_median']} tok_med={summary['tokens_median']} "
        f"first_patch_med={summary['first_patch_turn_median']} probes={summary['runner_probe_turns_total']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Regression tests for persistence, WAL recovery, JSONL safety, relocatable evidence, and locking (v1.9.5)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from onecode.kernel import approval_plans, wal as wal_mod
from onecode.kernel.agent_memory import load_agent_memory, remember_turn
from onecode.kernel.checkpoint import (
    append_global_wal_entry,
    last_global_wal_hash,
    write_checkpoint,
    write_ledger,
)
from onecode.kernel.context import create_context
from onecode.kernel.core_state_policy import COMPLETE
from onecode.kernel.evidence_io import append_json_line, atomic_write_json
from onecode.kernel.inspection import validate_evidence_chain
from onecode.kernel.resumption import ResumeEvidenceError, ResumeState, ReadyAsset, checkpoint_to_ready_asset
from onecode.kernel.run_inspection import inspect_run, ledger_matches_workspace, read_global_wal_entries
from onecode.kernel.runner import run_task
from onecode.kernel.trace import TraceEvent, trace_evidence_metrics, write_trace_event
from onecode.kernel.workspace_lock import _canonical_workspace_key, workspace_execution_lock
from onecode.kernel.workspace_recovery import (
    adopt_workspace_baseline,
    recovered_workspace_matches,
    recovery_preview,
)


class PersistenceHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"ONECODE_HOME": str(self.home)}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    # E1: Manifest must not duplicate ready_assets/resume_audit_events per checkpoint,
    # and validation must happen before writing the checkpoint file.
    def test_e1_resumed_checkpoints_stay_compact_and_validate_before_write(self) -> None:
        ws = self.root / "ws_e1"
        ws.mkdir()
        ready = {
            f"src/mod_{i:03d}.py": ReadyAsset(
                path=f"src/mod_{i:03d}.py",
                sha256=f"{i:064x}",
                source_run_id="src-run",
                source_turn_index=i + 1,
            )
            for i in range(100)
        }
        audits = [
            {"path": f"src/mod_{i:03d}.py", "status": "ready", "reason": None, "status_code": 59}
            for i in range(100)
        ]
        ctx = create_context(ws, run_id="resume-many", resume_from_run_id="src-run", load_resume=False)
        from dataclasses import replace

        ctx = replace(ctx, resume_state=ResumeState("src-run", ready, audits))
        for turn in range(30):
            write_checkpoint(
                ctx,
                payload={"path": f"src/mod_{turn:03d}.py", "sha256": f"{turn:064x}"},
                next_state=COMPLETE,
                status="skipped",
                partial=False,
                reason="resumed_asset_ready",
                intent_type="write_text",
                decision="allowed",
            )
        manifest = json.loads(ctx.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["checkpoints"]), 30)
        self.assertEqual(len(manifest["ready_assets"]), 100)
        self.assertEqual(len(manifest["resume_audit_events"]), 100)
        for rec in manifest["checkpoints"]:
            self.assertNotIn("ready_assets", rec)
            self.assertNotIn("resume_audit_events", rec)
            self.assertTrue(rec["path"].startswith("checkpoints/"))

        # Oversized manifest validation must reject BEFORE creating an orphan checkpoint file.
        ws_big = self.root / "ws_e1_big"
        ws_big.mkdir()
        ctx_big = create_context(ws_big, run_id="big-manifest")
        ctx_big.manifest_path.write_text(
            json.dumps({"manifest_schema_version": 1, "run_id": "big-manifest", "checkpoints": [{"path": "x" * 260_000, "sha256": "a" * 64}]}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "manifest_metrics_total_bytes_exceeded"):
            write_checkpoint(ctx_big, payload={"task": "small"}, next_state=COMPLETE, status="completed", partial=False, reason=None)
        orphan_dir = ctx_big.evidence_root / "checkpoints"
        self.assertEqual(list(orphan_dir.glob("*.json")), [])

    # E2: WAL half-line tail fails closed, append rejects gluing, and recovery quarantines/repairs.
    def test_e2_wal_corrupt_tail_detection_and_audited_repair(self) -> None:
        for with_valid_prefix in (True, False):
            with self.subTest(with_valid_prefix=with_valid_prefix):
                ws = self.root / f"ws_e2_{int(with_valid_prefix)}"
                ws.mkdir()
                (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
                wal_path = ws / ".onecode" / "global-ledger.jsonl"
                wal_path.parent.mkdir(parents=True, exist_ok=True)
                if with_valid_prefix:
                    ctx = create_context(ws, run_id="good-1")
                    append_global_wal_entry(ctx, {"run_id": "good-1", "status": "completed", "partial": False, "reason": None})
                with wal_path.open("ab") as handle:
                    handle.write(b'{"v":1,"rid":"crashed')

                self.assertEqual(ledger_matches_workspace(ws), "invalid_global_wal_json")
                with self.assertRaisesRegex(ValueError, "invalid_global_wal_json"):
                    last_global_wal_hash(wal_path)
                with self.assertRaisesRegex(ValueError, "jsonl_trailing_incomplete_line"):
                    append_json_line(wal_path, {"v": 1, "rid": "next"})

                preview = recovery_preview(ws)
                self.assertTrue(preview["wal_corrupt_tail"])
                self.assertEqual(preview["valid_entry_count"], 1 if with_valid_prefix else 0)
                adopted = adopt_workspace_baseline(
                    ws,
                    expected_wal_head=str(preview["wal_head"]),
                    expected_input_sha256=str(preview["input_sha256"]),
                    reason="Repair power-loss truncated WAL tail",
                )
                quarantine = ws / adopted["workspace_recovery"]["quarantine_path"]
                self.assertTrue(quarantine.is_file())
                self.assertEqual(quarantine.read_bytes(), b'{"v":1,"rid":"crashed')
                self.assertIsNone(ledger_matches_workspace(ws))

    def test_e2_model_terminal_catches_wal_value_error(self) -> None:
        from onecode.kernel.model_loop import run_model_task

        ws = self.root / "ws_e2_term"
        ws.mkdir()

        class FinishProvider:
            def complete(self, prompt: str, **kwargs: object) -> str:
                return json.dumps({"action_type": "finish", "explanation": "done"})

        with patch("onecode.kernel.checkpoint.write_global_wal", side_effect=ValueError("invalid_global_wal_json")):
            res = run_model_task("Inspect", ws, provider=FinishProvider(), agent_mode="terminal", execution_scope="read_only", max_turns=1)
        self.assertEqual(res["wal_write_status"], "failed")
        self.assertTrue(any("wal_write_failed: ValueError" in w for w in res.get("warnings", [])))

    # E3: U+2028, U+2029, U+0085 in JSONL payloads never split lines.
    def test_e3_jsonl_unicode_line_separators_safe(self) -> None:
        ws = self.root / "ws_e3"
        ws.mkdir()
        tricky = "hello\u2028line\u2029para\u0085nel"
        run = run_task(f"task {tricky}", ws, run_id="u-sep", patch_path="note.txt", write_path=None)
        self.assertIsNotNone(run["run_id"])
        trace_path = ws / ".onecode" / "runs" / "u-sep-trace.jsonl"
        write_trace_event(
            trace_path,
            TraceEvent("t1", "u-sep", "s1", None, "run_started", "started", {"task": tricky}),
        )
        self.assertEqual(trace_evidence_metrics(trace_path)["event_count"], 1)

        remember_turn(ws, {"text": tricky, "status": "completed"}, confirmed=True, cycle="model_continue")
        # Also verify raw pre-existing unescaped separators are still parsed as one record.
        raw_mem = ws / ".onecode" / "memory.jsonl"
        with raw_mem.open("a", encoding="utf-8") as handle:
            handle.write('{"status":"completed","text":"raw\u2028mid\u2029end\u0085ok"}\n')
        mem = load_agent_memory(ws)
        self.assertEqual(len(mem), 2)
        self.assertEqual(mem[0]["text"], tricky)
        self.assertIn("\u2028", mem[1]["text"])

        ctx = create_context(ws, run_id="chain-u")
        write_ledger(ctx, {"run_id": "chain-u", "status": "completed", "reason": None, "partial": False, "note": tricky})
        corrupt_path, corrupt_reason = validate_evidence_chain(ctx.evidence_root / "evidence-chain.jsonl")
        self.assertIsNone(corrupt_path, corrupt_reason)

    # E4: Moving/renaming workspace preserves inspect and resume validity.
    def test_e4_relocated_workspace_inspect_and_resume(self) -> None:
        ws_orig = self.root / "ws_orig"
        ws_moved = self.root / "ws_moved"
        ws_orig.mkdir()
        first = run_task("create", ws_orig, run_id="src-rel", write_path="src/a.py", write_content="X = 1\n")
        self.assertEqual(first["status"], "completed")
        shutil.move(str(ws_orig), str(ws_moved))
        code, inspected = inspect_run(ws_moved, "src-rel")
        self.assertEqual(code, 0, inspected)
        resumed = run_task("resume", ws_moved, run_id="res-rel", resume_from_run_id="src-rel", write_path="src/a.py", write_content="X = 1\n")
        self.assertEqual(resumed["status"], "skipped")
        self.assertEqual(resumed["reason"], "resumed_asset_ready")

    # E5: Recovery baseline larger than 4 MiB works cleanly.
    def test_e5_large_recovery_baseline_over_4mib(self) -> None:
        ws = self.root / "ws_e5"
        ws.mkdir()
        big_inputs = {f"pkg/sub/module_{i:05d}.py": f"{i:064x}" for i in range(52_000)}
        with patch("onecode.kernel.workspace_recovery.snapshot_verifier_inputs", return_value=big_inputs):
            preview = recovery_preview(ws)
            adopted = adopt_workspace_baseline(
                ws,
                expected_wal_head=preview["wal_head"],
                expected_input_sha256=preview["input_sha256"],
                reason="Adopt large monorepo baseline",
            )
            evidence_file = ws / adopted["workspace_recovery"]["evidence_path"]
            self.assertGreater(evidence_file.stat().st_size, 4 * 1024 * 1024)
            entry = {"wr": adopted["workspace_recovery"]}
            self.assertTrue(recovered_workspace_matches(ws, entry))

    # E6: Short/corrupt approval-plan.key heals cleanly for both WAL and approval_plans.
    def test_e6_short_signing_key_recovers_consistently(self) -> None:
        key_path = self.home / "approval-plan.key"
        key_path.write_bytes(b"short")
        k1 = wal_mod._ledger_mac_key()
        k2 = approval_plans._plan_mac_key()
        self.assertEqual(len(k1), 32)
        self.assertEqual(k1, k2)
        self.assertEqual(key_path.read_bytes(), k1)

    # E7: Custom ONECODE_HOME is forwarded to oneCode, LibreChat, and MCP env.
    def test_e7_onecode_home_forwarded_to_mcp_config(self) -> None:
        from onecode.shell_launcher import ShellLaunchConfig, build_librechat_env, build_onecode_env, build_runtime_config

        cfg = ShellLaunchConfig(
            onecode_root=self.root / "oc",
            librechat_dir=self.root / "lc",
            onecode_host="127.0.0.1",
            onecode_port=19080,
            librechat_host="127.0.0.1",
            librechat_port=14080,
            mongo_port=39017,
            api_token="tok",
            workspace_root=self.root / "ws",
            runtime_state_root=self.root / "state",
        )
        self.assertEqual(build_onecode_env(cfg, {})["ONECODE_HOME"], str(self.home))
        self.assertEqual(build_librechat_env(cfg, {})["ONECODE_HOME"], str(self.home))
        yaml_text = build_runtime_config(cfg).read_text(encoding="utf-8")
        self.assertIn("ONECODE_HOME: '${ONECODE_HOME}'", yaml_text)

    # E8: Canonical inode lock key + timeout + execute_plan / run_task locking.
    def test_e8_workspace_lock_inode_key_and_timeout(self) -> None:
        case_a = self.root / "CaseDir"
        case_a.mkdir()
        case_b = self.root / "casedir"
        if case_b.exists() and case_a.stat().st_ino == case_b.stat().st_ino:
            self.assertEqual(_canonical_workspace_key(case_a), _canonical_workspace_key(case_b))
        entered = threading.Event()
        release = threading.Event()

        def hold() -> None:
            with workspace_execution_lock(case_a, timeout_seconds=5):
                entered.set()
                release.wait(5)

        t = threading.Thread(target=hold)
        t.start()
        self.assertTrue(entered.wait(5))
        try:
            with self.assertRaises(TimeoutError):
                with workspace_execution_lock(case_a, timeout_seconds=0.05):
                    pass
        finally:
            release.set()
            t.join(5)

    # Low 1: Failed resume load must not burn caller's run_id.
    def test_low1_failed_resume_does_not_reserve_run_id(self) -> None:
        ws = self.root / "ws_low1"
        ws.mkdir()
        with self.assertRaises(ResumeEvidenceError):
            create_context(ws, run_id="reuse-me", resume_from_run_id="missing-src", new_run=True)
        ctx = create_context(ws, run_id="reuse-me", new_run=True)
        self.assertEqual(ctx.run_id, "reuse-me")

    # Low 2: OSError while hashing resume asset returns ignored/asset_unreadable.
    def test_low2_resume_asset_hash_oserror_is_classified(self) -> None:
        ws = self.root / "ws_low2"
        (ws / "src").mkdir(parents=True)
        target = ws / "src" / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        checkpoint = {
            "status": "completed",
            "intent_type": "write_text",
            "decision": "allowed",
            "turn_index": 1,
            "payload": {"path": "src/a.py", "sha256": "a" * 64},
        }
        with patch("onecode.kernel.resumption.sha256_file", side_effect=OSError("EIO")):
            ready, event = checkpoint_to_ready_asset(ws, "src-run", checkpoint)
        self.assertIsNone(ready)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event["status"], "ignored")
        self.assertEqual(event["reason"], "asset_unreadable")

    # Low 3: Timed-out LogosGate daemon worker does not hang interpreter exit.
    def test_low3_logos_gate_timeout_does_not_hang_exit(self) -> None:
        src = str(Path(__file__).resolve().parents[1] / "src")
        code = (
            "import time; from onecode.kernel.logos_gate import LogosGate; "
            "g = LogosGate(http_timeout_seconds=0.05); "
            "r = g.run_bounded_action(lambda: time.sleep(30)); "
            "assert r['reason'] == 'http_timeout'"
        )
        t0 = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONPATH": src},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(time.monotonic() - t0, 3.0)

    # Low 4: Release rollback guards current VERSION/config and snapshot completeness.
    def test_low4_release_rollback_guards_drift_and_force(self) -> None:
        from onecode.kernel.release_rollback import rollback_release, snapshot_release, stage_release

        root = self.root / "rel"
        root.mkdir()
        (root / "VERSION").write_text("1.0.0\n", encoding="utf-8")
        (root / "config.json").write_text('{"k":"v1"}\n', encoding="utf-8")
        pending = root / ".onecode" / "pending-cycle"
        pending.mkdir(parents=True)
        (pending / "old.json").write_text("{}", encoding="utf-8")
        snapshot_release(root, "1.0.0")
        stage_release(root, "2.0.0", {"VERSION": "2.0.0\n", "config.json": '{"k":"v2"}\n'})
        (root / "config.json").write_text('{"k":"operator-edited"}\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "config modified"):
            rollback_release(root)
        # Guard rejected before wiping pending-cycle.
        self.assertTrue((pending / "old.json").is_file())
        restored = rollback_release(root, force=True)
        self.assertEqual(restored["version"], "1.0.0")
        self.assertEqual((root / "config.json").read_text(encoding="utf-8"), '{"k":"v1"}\n')

    # Low 5: Second WAL segment missing prev_seg fails validation in both readers.
    def test_low5_wal_missing_prev_seg_rejected(self) -> None:
        ws = self.root / "ws_low5"
        onecode_dir = ws / ".onecode"
        onecode_dir.mkdir(parents=True)
        e1 = {"v": 1, "rid": "r1", "st": "completed", "prev": None}
        e1["hash"] = wal_mod.wal_entry_hash(e1)
        e2 = {"v": 1, "rid": "r2", "st": "completed", "prev": None}
        e2["hash"] = wal_mod.wal_entry_hash(e2)
        (onecode_dir / "global-ledger.1.jsonl").write_text(json.dumps(e1, sort_keys=True) + "\n", encoding="utf-8")
        (onecode_dir / "global-ledger.jsonl").write_text(json.dumps(e2, sort_keys=True) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "global_wal_segment_chain_mismatch"):
            wal_mod.read_validated_global_wal_entries(ws)
        entries, _, err = read_global_wal_entries(ws)
        self.assertIsNone(entries)
        self.assertEqual(err, "global_wal_segment_chain_mismatch")

    # Low 6: atomic_write_json cleans temp file on failure and fsyncs parent dir on success.
    def test_low6_atomic_write_cleans_temp_and_fsyncs_dir(self) -> None:
        target = self.root / "cfg.json"
        with patch("onecode.kernel.evidence_io.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                atomic_write_json(target, {"a": 1})
        self.assertEqual(list(self.root.glob(".cfg.json.*")), [])
        with patch("onecode.kernel.evidence_io._fsync_directory") as fsync_dir:
            atomic_write_json(target, {"a": 2})
            fsync_dir.assert_called_once_with(self.root)

    # Low 7: ensure_local_user supplies password over stdin, never argv.
    def test_low7_ensure_local_user_uses_stdin_not_argv(self) -> None:
        from onecode.shell_launcher import ShellLaunchConfig, ensure_local_user

        cfg = ShellLaunchConfig(
            onecode_root=self.root / "oc",
            librechat_dir=self.root / "lc",
            onecode_host="127.0.0.1",
            onecode_port=19080,
            librechat_host="127.0.0.1",
            librechat_port=14080,
            mongo_port=39017,
            api_token="tok",
            workspace_root=self.root / "ws",
            password="SuperSecretPassword!99",
        )
        with patch("onecode.shell_launcher.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run:
            ensure_local_user(cfg, {})
        mock_run.assert_called_once()
        argv = mock_run.call_args.args[0]
        self.assertNotIn("SuperSecretPassword!99", argv)
        self.assertEqual(mock_run.call_args.kwargs.get("input"), "SuperSecretPassword!99\n")


if __name__ == "__main__":
    unittest.main()

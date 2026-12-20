import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from onecode.kernel.checkpoint import sha256_file
from onecode.kernel.context import create_context
from tests.state_policy_adapter import StatePolicy
from onecode.kernel.resumption import ReadyAsset, ResumeEvidenceError, load_resume_state
from onecode.kernel.runner import run_task


class ResumptionSkeletonTests(unittest.TestCase):
    def test_missing_manifest_raises_resume_evidence_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ResumeEvidenceError) as ctx:
                load_resume_state(Path(tmp), "missing-run")
            self.assertEqual(ctx.exception.corrupt_reason, "missing_manifest")

    def test_deleted_manifest_fails_closed_with_missing_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            source = run_task("create", workspace=workspace, run_id="src-run", write_path="a.py", write_content="x=1\n")
            self.assertEqual(source["status"], "completed")
            manifest_file = workspace / ".onecode" / "runs" / "src-run" / "manifest.json"
            manifest_file.unlink()
            with self.assertRaises(ResumeEvidenceError) as ctx:
                load_resume_state(workspace, "src-run")
            self.assertEqual(ctx.exception.corrupt_reason, "missing_manifest")

    def test_ready_asset_records_source_metadata(self):
        asset = ReadyAsset(
            path="src/a.py",
            sha256="abc123",
            source_run_id="run-1",
            source_turn_index=2,
        )

        self.assertEqual(asset.path, "src/a.py")
        self.assertEqual(asset.sha256, "abc123")
        self.assertEqual(asset.source_run_id, "run-1")
        self.assertEqual(asset.source_turn_index, 2)


class ResumeManifestAuditTests(unittest.TestCase):
    def test_audit_load_valid_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            asset = workspace / "src" / "a.py"
            asset.parent.mkdir(parents=True)
            asset.write_text("x = 1\n", encoding="utf-8")
            asset_hash = sha256_file(asset)

            run_root = workspace / ".onecode" / "runs" / "source-run"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "write_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {"path": str(asset), "sha256": asset_hash},
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "source-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            state = load_resume_state(workspace, "source-run")

            self.assertIn("src/a.py", state.ready_assets)
            ready = state.ready_assets["src/a.py"]
            self.assertEqual(ready.sha256, asset_hash)
            self.assertEqual(ready.source_run_id, "source-run")
            self.assertEqual(ready.source_turn_index, 1)
            self.assertEqual(len(state.audit_events), 1)
            self.assertEqual(state.audit_events[0]["path"], "src/a.py")
            self.assertEqual(state.audit_events[0]["status"], "ready")
            self.assertEqual(
                state.audit_events[0]["status_code"],
                StatePolicy.compute_status(StatePolicy.P111, StatePolicy.P011),
            )

    def test_audit_loads_wal_only_completed_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            run_task(
                "source",
                workspace=workspace,
                run_id="source-run",
                write_path="src/a.py",
                write_content="x = 1\n",
                completed_evidence_mode="wal",
                evidence_durability="relaxed",
            )

            state = load_resume_state(workspace, "source-run")

            self.assertIn("src/a.py", state.ready_assets)
            self.assertEqual(state.ready_assets["src/a.py"].source_run_id, "source-run")
            self.assertEqual(state.audit_events[0]["path"], "src/a.py")
            self.assertEqual(state.audit_events[0]["status"], "ready")

    def test_audit_rejects_tampered_wal_only_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            run_task(
                "source",
                workspace=workspace,
                run_id="source-run",
                write_path="src/a.py",
                write_content="x = 1\n",
                completed_evidence_mode="wal",
                evidence_durability="relaxed",
            )
            wal_path = workspace / ".onecode" / "global-ledger.jsonl"
            entry = json.loads(wal_path.read_text(encoding="utf-8").splitlines()[0])
            entry["st"] = "completed-but-tampered"
            wal_path.write_text(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "global_wal_chain_hash_mismatch"):
                load_resume_state(workspace, "source-run")

    def test_audit_ignores_mismatched_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            asset = workspace / "src" / "bad.py"
            asset.parent.mkdir(parents=True)
            asset.write_text("changed\n", encoding="utf-8")

            run_root = workspace / ".onecode" / "runs" / "source-run"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "write_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {"path": str(asset), "sha256": "wrong"},
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "source-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            state = load_resume_state(workspace, "source-run")

            self.assertEqual(state.ready_assets, {})
            self.assertEqual(len(state.audit_events), 1)
            self.assertEqual(state.audit_events[0]["path"], "src/bad.py")
            self.assertEqual(state.audit_events[0]["status"], "ignored")
            self.assertEqual(state.audit_events[0]["reason"], "sha256_mismatch")
            self.assertEqual(state.audit_events[0]["current_sha256"], sha256_file(asset))
            self.assertEqual(
                state.audit_events[0]["status_code"],
                StatePolicy.compute_status(StatePolicy.P010, StatePolicy.P001),
            )

    def test_audit_loads_completed_patch_when_replacement_is_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            asset = workspace / "src" / "patched.py"
            asset.parent.mkdir(parents=True)
            asset.write_text("def status():\n    return True\n", encoding="utf-8")
            asset_hash = sha256_file(asset)

            run_root = workspace / ".onecode" / "runs" / "source-run"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "patch_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {
                            "path": str(asset),
                            "sha256": asset_hash,
                            "search_block": "return False",
                            "replace_block": "return True",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "source-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            state = load_resume_state(workspace, "source-run")

            self.assertIn("src/patched.py", state.ready_assets)
            self.assertEqual(state.ready_assets["src/patched.py"].sha256, asset_hash)
            self.assertEqual(state.audit_events[0]["status"], "ready")
            self.assertEqual(state.audit_events[0]["intent_type"], "patch_text")

    def test_patch_resume_uses_pre_post_hash_decision_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            asset = workspace / "src" / "patched.py"
            asset.parent.mkdir(parents=True)
            pre_content = "def status():\n    return False\n"
            post_content = "def status():\n    return True\n"
            asset.write_text(post_content, encoding="utf-8")
            post_hash = sha256_file(asset)
            asset.write_text(pre_content, encoding="utf-8")
            pre_hash = sha256_file(asset)
            asset.write_text("def status():\n    return Maybe\n", encoding="utf-8")
            conflict_hash = sha256_file(asset)

            run_root = workspace / ".onecode" / "runs" / "source-run"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "patch_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {
                            "path": str(asset),
                            "sha256": post_hash,
                            "pre_sha256": pre_hash,
                            "post_sha256": post_hash,
                            "search_block": "return False",
                            "replace_block": "return True",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "source-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            conflicted = load_resume_state(workspace, "source-run")
            self.assertEqual(conflicted.ready_assets, {})
            self.assertEqual(conflicted.audit_events[0]["reason"], "patch_resume_conflict")
            self.assertEqual(conflicted.audit_events[0]["current_sha256"], conflict_hash)

            asset.write_text(pre_content, encoding="utf-8")
            apply_state = load_resume_state(workspace, "source-run")
            self.assertEqual(apply_state.ready_assets, {})
            self.assertEqual(apply_state.audit_events[0]["status"], "apply_patch")
            self.assertEqual(apply_state.audit_events[0]["reason"], "patch_base_ready")

            asset.write_text(post_content, encoding="utf-8")
            skip_state = load_resume_state(workspace, "source-run")
            self.assertIn("src/patched.py", skip_state.ready_assets)
            self.assertEqual(skip_state.audit_events[0]["status"], "ready")

    def test_audit_ignores_non_completed_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            asset = workspace / "src" / "halted.py"
            asset.parent.mkdir(parents=True)
            asset.write_text("x = 1\n", encoding="utf-8")
            asset_hash = sha256_file(asset)

            run_root = workspace / ".onecode" / "runs" / "source-run"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "halted",
                        "intent_type": "write_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {"path": str(asset), "sha256": asset_hash},
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "source-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            state = load_resume_state(workspace, "source-run")

            self.assertEqual(state.ready_assets, {})

    def test_audit_ignores_denied_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            asset = workspace / "src" / "denied.py"
            asset.parent.mkdir(parents=True)
            asset.write_text("x = 1\n", encoding="utf-8")
            asset_hash = sha256_file(asset)

            run_root = workspace / ".onecode" / "runs" / "source-run"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "write_text",
                        "decision": "denied",
                        "turn_index": 1,
                        "payload": {"path": str(asset), "sha256": asset_hash},
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "source-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            state = load_resume_state(workspace, "source-run")

            self.assertEqual(state.ready_assets, {})

    def test_audit_ignores_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            run_root = workspace / ".onecode" / "runs" / "source-run"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "write_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {"path": "src/missing.py", "sha256": "abc123"},
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "source-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            state = load_resume_state(workspace, "source-run")

            self.assertEqual(state.ready_assets, {})

    def test_audit_ignores_path_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            outside = workspace.parent / "outside-ready.py"
            outside.write_text("x = 1\n", encoding="utf-8")
            self.addCleanup(lambda: outside.exists() and outside.unlink())

            run_root = workspace / ".onecode" / "runs" / "source-run"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "write_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {"path": str(outside), "sha256": sha256_file(outside)},
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "source-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            state = load_resume_state(workspace, "source-run")

            self.assertEqual(state.ready_assets, {})


class ResumeContextLifecycleTests(unittest.TestCase):
    def test_context_automatically_loads_resume_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            asset = workspace / "src" / "ready.py"
            asset.parent.mkdir(parents=True)
            asset.write_text("ready = True\n", encoding="utf-8")
            asset_hash = sha256_file(asset)

            run_root = workspace / ".onecode" / "runs" / "old_run_123"
            checkpoint_path = run_root / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "write_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {"path": str(asset), "sha256": asset_hash},
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "manifest.json").write_text(
                json.dumps({"run_id": "old_run_123", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            context = create_context(
                workspace_root=workspace,
                http_timeout_seconds=60,
                run_id="retry-run",
                resume_from_run_id="old_run_123",
            )

            self.assertEqual(context.resume_from_run_id, "old_run_123")
            self.assertIsNotNone(context.resume_state)
            self.assertIn("src/ready.py", context.resume_state.ready_assets)
            self.assertEqual(context.resume_state.ready_assets["src/ready.py"].sha256, asset_hash)


class ResumeSkipRuleTests(unittest.TestCase):
    def test_runner_skips_ready_asset_and_writes_missing_normally(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            ready_asset = workspace / "src" / "mesh.py"
            ready_asset.parent.mkdir(parents=True)
            ready_asset.write_text("mesh = 'ready'\n", encoding="utf-8")
            ready_hash = sha256_file(ready_asset)

            old_run = workspace / ".onecode" / "runs" / "old-run"
            checkpoint_path = old_run / "checkpoints" / "0001.json"
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "intent_type": "write_text",
                        "decision": "allowed",
                        "turn_index": 1,
                        "payload": {"path": str(ready_asset), "sha256": ready_hash},
                    }
                ),
                encoding="utf-8",
            )
            (old_run / "manifest.json").write_text(
                json.dumps({"run_id": "old-run", "status": "completed", "checkpoints": [{"path": str(checkpoint_path), "sha256": sha256_file(checkpoint_path), "status": json.loads(checkpoint_path.read_text(encoding="utf-8"))["status"]}]}),
                encoding="utf-8",
            )

            skipped = run_task(
                "resume ready mesh",
                workspace=workspace,
                run_id="retry-ready",
                resume_from_run_id="old-run",
                write_path="src/mesh.py",
                write_content="mesh = 'ready'\n",
            )

            self.assertEqual(skipped["status"], "skipped")
            self.assertEqual(skipped["reason"], "resumed_asset_ready")
            self.assertTrue(skipped["resumed"])
            self.assertEqual(skipped["sha256"], ready_hash)
            self.assertEqual(ready_asset.read_text(encoding="utf-8"), "mesh = 'ready'\n")
            skipped_manifest = json.loads(Path(skipped["manifest_path"]).read_text(encoding="utf-8"))
            self.assertEqual(skipped_manifest["checkpoints"][0]["status"], "skipped")

            written = run_task(
                "resume missing test",
                workspace=workspace,
                run_id="retry-missing",
                resume_from_run_id="old-run",
                write_path="tests/test_mesh.py",
                write_content="def test_mesh():\n    assert True\n",
            )

            missing_asset = workspace / "tests" / "test_mesh.py"
            self.assertEqual(written["status"], "completed")
            self.assertFalse(written["resumed"])
            self.assertTrue(missing_asset.exists())
            self.assertEqual(missing_asset.read_text(encoding="utf-8"), "def test_mesh():\n    assert True\n")


class ResumeFullEvidenceIntegrityTests(unittest.TestCase):
    def create_full_source(self, workspace):
        result = run_task(
            "source evidence", workspace=workspace, run_id="source-full",
            write_path="src/ready.py", write_content="ready = True\n",
        )
        self.assertEqual(result["status"], "completed")
        return workspace / ".onecode" / "runs" / "source-full"

    def damage_evidence(self, source_root, damage):
        manifest_path = source_root / "manifest.json"
        checkpoint_path = source_root / "checkpoints" / "0001.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if damage == "checkpoint_sha":
            checkpoint_path.write_text('{"status": "completed", "payload": {}}', encoding="utf-8")
            return "checkpoint_sha_mismatch"
        if damage == "missing_checkpoint":
            checkpoint_path.unlink()
            return "missing_checkpoint_file"
        if damage in {"checkpoint_json", "checkpoint_non_object", "checkpoint_encoding"}:
            content = {"checkpoint_json": b"{", "checkpoint_non_object": b"[]", "checkpoint_encoding": b"\xff"}[damage]
            checkpoint_path.write_bytes(content)
            manifest["checkpoints"][0]["sha256"] = sha256_file(checkpoint_path)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            return {"checkpoint_json": "invalid_json", "checkpoint_non_object": "non_object_json", "checkpoint_encoding": "invalid_encoding"}[damage]
        if damage == "chain":
            chain_path = source_root / "evidence-chain.jsonl"
            records = [json.loads(line) for line in chain_path.read_text(encoding="utf-8").splitlines()]
            records[0]["artifact_sha256"] = "0" * 64
            chain_path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
            return "evidence_chain_hash_mismatch"
        if damage == "chain_encoding":
            (source_root / "evidence-chain.jsonl").write_bytes(b"\xff")
            return "invalid_encoding"
        if damage in {"manifest_json", "manifest_non_object", "manifest_encoding"}:
            content = {"manifest_json": b"{", "manifest_non_object": b"[]", "manifest_encoding": b"\xff"}[damage]
            manifest_path.write_bytes(content)
            return {"manifest_json": "invalid_json", "manifest_non_object": "non_object_json", "manifest_encoding": "invalid_encoding"}[damage]
        if damage == "missing_checkpoints":
            del manifest["checkpoints"]
            reason = "missing_checkpoints"
        elif damage == "invalid_checkpoints":
            manifest["checkpoints"] = {}
            reason = "invalid_checkpoints"
        elif damage == "invalid_checkpoint_entry":
            manifest["checkpoints"] = [None]
            reason = "invalid_checkpoint_entry"
        elif damage == "missing_checkpoint_sha":
            del manifest["checkpoints"][0]["sha256"]
            reason = "invalid_checkpoint_evidence"
        elif damage == "checkpoint_status":
            manifest["checkpoints"][0]["status"] = "halted"
            reason = "checkpoint_record_mismatch"
        elif damage == "null_checkpoint_path":
            manifest["checkpoints"][0]["path"] = "bad\x00path"
            reason = "invalid_checkpoint_evidence"
        elif damage == "outside_checkpoint":
            outside_path = source_root.parent / "outside-checkpoint.json"
            outside_path.write_bytes(checkpoint_path.read_bytes())
            manifest["checkpoints"][0]["path"] = str(outside_path)
            reason = "checkpoint_path_outside_evidence_root"
        else:
            raise AssertionError(damage)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return reason

    def test_full_resume_rejects_corrupt_source_evidence(self):
        damages = (
            "checkpoint_sha", "missing_checkpoint", "checkpoint_json", "checkpoint_non_object",
            "checkpoint_encoding", "chain", "chain_encoding", "manifest_json", "manifest_non_object",
            "manifest_encoding", "missing_checkpoints", "invalid_checkpoints", "invalid_checkpoint_entry",
            "missing_checkpoint_sha", "checkpoint_status", "outside_checkpoint", "null_checkpoint_path",
        )
        for damage in damages:
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                source_root = self.create_full_source(workspace)
                expected_reason = self.damage_evidence(source_root, damage)
                with self.assertRaisesRegex(ValueError, expected_reason) as caught:
                    load_resume_state(workspace, "source-full")
                self.assertEqual(type(caught.exception).__name__, "ResumeEvidenceError")

    def test_runner_halts_before_business_write_on_corrupt_full_evidence(self):
        for damage in ("checkpoint_sha", "missing_checkpoint", "checkpoint_json", "chain", "manifest_json"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                source_root = self.create_full_source(workspace)
                expected_reason = self.damage_evidence(source_root, damage)
                result = run_task(
                    "resume", workspace=workspace, run_id="retry-corrupt", resume_from_run_id="source-full",
                    write_path="src/later.py", write_content="must not write\n",
                )
                self.assertEqual(result["status"], "halted")
                self.assertEqual(result["reason"], "source_evidence_corrupt")
                self.assertEqual(result["payload"]["corrupt_reason"], expected_reason)
                self.assertEqual(result["resumed_from"], "source-full")
                self.assertFalse((workspace / "src" / "later.py").exists())
                self.assertEqual((workspace / "src" / "ready.py").read_text(encoding="utf-8"), "ready = True\n")
                self.assertTrue(Path(result["ledger_path"]).exists())

    def test_run_plan_corrupt_source_records_halt_without_business_write(self):
        from onecode.cli import main

        for damage in ("checkpoint_sha", "missing_checkpoint", "chain", "manifest_json"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                source_root = self.create_full_source(workspace)
                self.damage_evidence(source_root, damage)
                plan_path = workspace / "recovery.json"
                plan_path.write_text(json.dumps({"task": "recover", "assets": [{"path": "src/later.py", "content": "no write\n"}]}), encoding="utf-8")
                with patch("builtins.print") as printed:
                    code = main(["run-plan", "--workspace", tmp, "--plan", str(plan_path), "--run-id", "retry-plan", "--resume-from", "source-full"])
                self.assertNotEqual(code, 0)
                result = json.loads(printed.call_args.args[0])
                self.assertEqual(result["status"], "halted")
                self.assertEqual(result["reason"], "source_evidence_corrupt")
                self.assertEqual(result["resumed_from"], "source-full")
                self.assertTrue(Path(result["ledger_path"]).exists())
                self.assertFalse((workspace / "src" / "later.py").exists())

    def assert_manifest_status_is_rejected(self, status):
        for entrypoint in ("load", "run"):
            with self.subTest(entrypoint=entrypoint), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                source_root = self.create_full_source(workspace)
                manifest_path = source_root / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if status is None:
                    del manifest["status"]
                    expected_reason = "missing_status"
                else:
                    manifest["status"] = status
                    expected_reason = "invalid_status"
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                if entrypoint == "load":
                    with self.assertRaisesRegex(ValueError, expected_reason) as caught:
                        load_resume_state(workspace, "source-full")
                    self.assertEqual(type(caught.exception).__name__, "ResumeEvidenceError")
                else:
                    result = run_task(
                        "resume invalid manifest", workspace=workspace, run_id="retry-status",
                        resume_from_run_id="source-full", write_path="src/ready.py",
                        write_content="must not overwrite\n",
                    )
                    self.assertEqual(result["status"], "halted")
                    self.assertEqual(result["reason"], "source_evidence_corrupt")
                    self.assertEqual(result["payload"]["corrupt_reason"], expected_reason)
                    self.assertEqual((workspace / "src" / "ready.py").read_text(encoding="utf-8"), "ready = True\n")

    def test_full_resume_rejects_missing_manifest_status(self):
        self.assert_manifest_status_is_rejected(None)

    def test_full_resume_rejects_invalid_manifest_status(self):
        self.assert_manifest_status_is_rejected("bogus")

    def test_valid_full_evidence_keeps_workspace_asset_change_decisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            self.create_full_source(workspace)
            asset_path = workspace / "src" / "ready.py"
            asset_path.write_text("legitimate change\n", encoding="utf-8")
            changed = load_resume_state(workspace, "source-full")
            self.assertEqual(changed.audit_events[0]["reason"], "sha256_mismatch")
            self.assertEqual(changed.audit_events[0]["status"], "ignored")
            asset_path.unlink()
            missing = load_resume_state(workspace, "source-full")
            self.assertEqual(missing.audit_events[0]["reason"], "missing_file")

    def test_full_resume_rejects_forged_checkpoint_not_in_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            source_root = self.create_full_source(workspace)
            # Create a forged checkpoint for victim.py never executed in source run
            forged_cp = source_root / "checkpoints" / "0002.json"
            forged_cp.write_text(
                json.dumps({
                    "status": "completed",
                    "intent_type": "write_text",
                    "payload": {"path": str(workspace / "victim.py"), "sha256": "0" * 64},
                }),
                encoding="utf-8",
            )
            manifest_path = source_root / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["checkpoints"].append({
                "path": "checkpoints/0002.json",
                "sha256": sha256_file(forged_cp),
                "status": "completed",
            })
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            with self.assertRaises(ResumeEvidenceError) as caught:
                load_resume_state(workspace, "source-full")
            self.assertIn(caught.exception.corrupt_reason, {"checkpoint_count_mismatch", "checkpoint_asset_not_in_ledger"})

    def test_full_resume_deleted_manifest_fails_closed_and_leaves_visible_halted_audit(self):
        from onecode.kernel.run_inspection import inspect_run

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            self.create_full_source(workspace)
            manifest_path = workspace / ".onecode" / "runs" / "source-full" / "manifest.json"
            manifest_path.unlink()

            res = run_task(
                "resume with deleted manifest",
                workspace=workspace,
                run_id="retry-deleted-manifest",
                resume_from_run_id="source-full",
                write_path="src/other.py",
                write_content="other\n",
            )
            self.assertEqual(res["status"], "halted")
            self.assertEqual(res["reason"], "source_evidence_corrupt")
            self.assertEqual(res["delivery_status"], "blocked")

            # inspect_run on the halted run must see the halted status and delivery_status, not "missing"
            code, payload = inspect_run(workspace, "retry-deleted-manifest")
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "halted")
            self.assertEqual(payload.get("delivery_status"), "blocked")


if __name__ == "__main__":
    unittest.main()

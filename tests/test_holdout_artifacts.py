"""Deterministic archive checks; no network or real model calls."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import patch

from benchmarks.holdout.artifacts import RecordingProvider, TrialArchive, record_transport, verify_snapshot


class HoldoutArtifactsTests(unittest.TestCase):
    def test_provider_request_is_durable_before_call_and_arguments_are_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td) / "archive")
            response = {"raw": [1, 2]}
            calls = []

            class Provider:
                recommended_temperature = 0.2

                def complete(self, prompt, *args, **kwargs):
                    events = [json.loads(line) for line in archive.events_path.read_text().splitlines()]
                    self_before = events[-1]
                    self_assert = self_before["kind"] == "provider_request"
                    if not self_assert:
                        raise AssertionError("request was not persisted before invocation")
                    calls.append((prompt, args, kwargs, self.recommended_temperature))
                    return response

            inner = Provider()
            recorder = RecordingProvider(inner, archive)
            recorder.recommended_temperature = 0.7
            actual = recorder.complete("exact\n prompt", 3, temperature=0.1)
            self.assertIs(actual, response)
            self.assertEqual(calls, [("exact\n prompt", (3,), {"temperature": 0.1}, 0.7)])
            events = [json.loads(line) for line in archive.events_path.read_text().splitlines()]
            self.assertEqual([e["kind"] for e in events], ["provider_request", "provider_response"])
            self.assertEqual(events[0]["payload"]["prompt"], "exact\n prompt")
            self.assertEqual(events[0]["payload"]["call_id"], events[1]["payload"]["call_id"])

    def test_interrupt_is_persisted_without_replacing_original_exception(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td))
            error = KeyboardInterrupt("stop now")

            class Provider:
                def complete(self, prompt):
                    raise error

            with self.assertRaises(KeyboardInterrupt) as caught:
                RecordingProvider(Provider(), archive).complete("prompt")
            self.assertIs(caught.exception, error)
            events = [json.loads(line) for line in archive.events_path.read_text().splitlines()]
            self.assertEqual(events[-1]["kind"], "provider_error")
            self.assertEqual(events[-1]["payload"]["error_type"], "KeyboardInterrupt")

    def test_redaction_covers_values_fields_urls_and_preserves_usage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td), secrets=("private-value-123",))
            archive.write_json("metadata.json", {
                "api_key": "not-explicitly-provided",
                "headers": {"Authorization": "Bearer also-sensitive"},
                "endpoint": "https://user:pass@example.test/v1?api_key=query-value&version=1",
                "prompt": "private-value-123 in prompt",
                "usage": {"prompt_tokens": 123, "total_tokens": 456},
            })
            text = (Path(td) / "metadata.json").read_text()
            for forbidden in ("private-value-123", "not-explicitly-provided", "also-sensitive", "user:pass", "query-value"):
                self.assertNotIn(forbidden, text)
            saved = json.loads(text)
            self.assertEqual(saved["usage"], {"prompt_tokens": 123, "total_tokens": 456})
            self.assertIn("version=1", saved["endpoint"])

    def test_transport_records_actual_body_route_usage_and_restores(self) -> None:
        from onecode.kernel import model_provider
        import urllib.request

        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td))
            body = {"model": "requested-model", "messages": [{"role": "user", "content": "hello"}]}
            response = {"model": "actual-model", "usage": {"total_tokens": 17}, "choices": []}
            received = []
            sent = []

            class Opener:
                def open(self, request, *args, **kwargs):
                    sent.append((request, args, kwargs))
                    return response

            opener = Opener()

            def direct(endpoint, api_key, payload, timeout_seconds, **kwargs):
                received.append((endpoint, api_key, payload, timeout_seconds, kwargs))
                wire = {**payload, "stream": True}
                request = urllib.request.Request(endpoint, data=json.dumps(wire).encode(),
                                                 headers={"Authorization": "Bearer " + api_key})
                model_provider._SAFE_OPENER.open(request, timeout=timeout_seconds)
                return response

            with patch.object(model_provider, "_post_model_json_direct", direct), patch.object(model_provider, "_SAFE_OPENER", opener):
                original = model_provider._post_model_json
                with record_transport(archive):
                    result = model_provider._post_model_json("https://example.test/v1", "key-must-not-leak", body, 7.0)
                    self.assertIs(result, response)
                    self.assertIs(received[0][2], body)
                    self.assertEqual(sent[0][2], {"timeout": 7.0})
                    self.assertEqual(received[0][4], {'max_attempts': 3})
                self.assertIs(model_provider._post_model_json, original)
                self.assertIs(model_provider._post_model_json_direct, direct)
                self.assertIs(model_provider._SAFE_OPENER, opener)
            text = archive.events_path.read_text()
            self.assertNotIn("key-must-not-leak", text)
            events = [json.loads(line) for line in text.splitlines()]
            wire = next(e for e in events if e["kind"] == "http_wire_request")
            self.assertTrue(json.loads(wire["payload"]["body_utf8"])["stream"])
            output = next(e for e in events if e["kind"] == "http_response")
            self.assertEqual(output["payload"]["response"]["model"], "actual-model")
            self.assertEqual(output["payload"]["response"]["usage"]["total_tokens"], 17)
            route = next(e for e in events if e['kind'] == 'http_route_request')
            self.assertEqual(route['payload']['transport_options'], {'max_attempts': 3})

    def test_stream_recording_preserves_bounded_readline_and_parser_options(self) -> None:
        from onecode.kernel import model_provider
        class Body(io.BytesIO):
            def readline(self, size=-1):
                self.requested_size = size
                return super().readline(size)
        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td))
            response = Body(b'data: ' + b'x' * 10000)
            with record_transport(archive), self.assertRaises(model_provider.ModelResourceBudgetExceeded):
                model_provider._read_streaming_chat_response(response, max_bytes=32, deadline=None)
            self.assertEqual(response.requested_size, 33)
            self.assertEqual(response.tell(), 33)
            events = [json.loads(line) for line in archive.events_path.read_text().splitlines()]
            self.assertEqual(len(events), 1)
            self.assertEqual(len(events[0]['payload']['line_utf8']), 33)

    def test_stream_chunks_preserve_advertised_model_and_usage_without_extra_reads(self) -> None:
        from onecode.kernel import model_provider

        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td))
            lines = [
                b'data: {"id":"r1","model":"actual-stream-model","choices":[{"delta":{"content":"ok"}}]}\n',
                b'data: {"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12},"choices":[]}\n',
                b'data: [DONE]\n',
                b'must not be consumed\n',
            ]
            seen = []

            def stream():
                for line in lines:
                    seen.append(line)
                    yield line

            original = model_provider._read_streaming_chat_response
            with record_transport(archive):
                response = model_provider._read_streaming_chat_response(stream())
            self.assertIs(model_provider._read_streaming_chat_response, original)
            self.assertEqual(seen, lines[:3])
            self.assertEqual(response["choices"][0]["message"]["content"], "ok")
            self.assertEqual(response["usage"]["total_tokens"], 12)
            events = [json.loads(line) for line in archive.events_path.read_text().splitlines()]
            chunks = [e["payload"]["line_utf8"] for e in events if e["kind"] == "http_stream_chunk"]
            self.assertIn("actual-stream-model", chunks[0])
            self.assertEqual(len(chunks), 3)

    def test_transport_interrupt_and_nested_recorder_restore(self) -> None:
        from onecode.kernel import model_provider

        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td))
            error = KeyboardInterrupt("private-transport-key")

            def interrupted(endpoint, api_key, body, timeout_seconds):
                raise error

            with patch.object(model_provider, "_post_model_json", interrupted):
                original_direct = model_provider._post_model_json_direct
                original_opener = model_provider._SAFE_OPENER
                with self.assertRaises(KeyboardInterrupt) as caught:
                    with record_transport(archive):
                        with self.assertRaises(RuntimeError):
                            with record_transport(archive):
                                pass
                        model_provider._post_model_json("https://example.test/v1", "private-transport-key", {}, 2.0)
                self.assertIs(caught.exception, error)
                self.assertIs(model_provider._post_model_json, interrupted)
                self.assertIs(model_provider._post_model_json_direct, original_direct)
                self.assertIs(model_provider._SAFE_OPENER, original_opener)
            self.assertNotIn("private-transport-key", archive.events_path.read_text())
            events = [json.loads(line) for line in archive.events_path.read_text().splitlines()]
            self.assertEqual(events[-1]["kind"], "http_error")

    def test_nonsensitive_prompt_urls_are_recorded_exactly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td))
            text = "https://example.test/q?text=a%20b&v=1&v=2#section and https://example.test/?"
            self.assertEqual(archive.redact(text), text)

    def test_workspace_diff_does_not_archive_excluded_secret_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "workspace"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / ".env").write_text("password=old-credential")
            (root / "app.py").write_text("x = 1\n")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
                            "commit", "-qm", "baseline"], cwd=root, check=True)
            (root / ".env").write_text("password=new-credential")
            (root / "app.py").write_text("x = 2\n")
            archive = TrialArchive(Path(td) / "archive")
            archive.capture_workspace("final", root)
            diff = (archive.directory / "snapshots/final/git-diff.json").read_text()
            self.assertIn("x = 2", diff)
            self.assertNotIn("credential", diff)

    def test_snapshot_captures_dirty_and_untracked_bytes_and_skips_secrets_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "source"
            (root / "src").mkdir(parents=True)
            (root / "src" / "dirty.py").write_text("value = 2\n")
            (root / "src" / "untracked.py").write_text("value = 3\n")
            (root / "src" / ".env").write_text("ACCESS=secret\n")
            (root / "src" / "__pycache__").mkdir()
            (root / "src" / "__pycache__" / "file.pyc").write_bytes(b"generated")
            outside = Path(td) / "outside.txt"
            outside.write_text("outside secret")
            (root / "src" / "external.py").symlink_to(outside)
            archive = TrialArchive(Path(td) / "archive")
            first = archive.snapshot_tree("source", root, include=("src",))
            files = first["files"]
            self.assertEqual(set(files), {"src/dirty.py", "src/untracked.py"})
            saved = archive.directory / "snapshots" / "source" / "files" / "src" / "dirty.py"
            self.assertEqual(saved.read_bytes(), b"value = 2\n")
            self.assertEqual(files["src/dirty.py"]["sha256"], hashlib.sha256(saved.read_bytes()).hexdigest())
            second = archive.snapshot_tree("another", root, include=("src",))
            self.assertEqual(first["tree_sha256"], second["tree_sha256"])
            (root / "src" / "dirty.py").write_text("value = 4\n")
            third = archive.snapshot_tree("changed", root, include=("src",))
            self.assertNotEqual(first["tree_sha256"], third["tree_sha256"])
            self.assertIn("src/external.py", first["excluded"])
            self.assertTrue(first["recoverable"])

    def test_snapshot_redaction_explicitly_marks_nonrecoverable_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "source"
            root.mkdir()
            (root / "code.py").write_text('token = "private-value-123"\n')
            archive = TrialArchive(Path(td) / "archive", secrets=("private-value-123",))
            result = archive.snapshot_tree("source", root)
            self.assertFalse(result["recoverable"])
            saved = archive.directory / "snapshots" / "source" / "files" / "code.py"
            self.assertNotIn(b"private-value-123", saved.read_bytes())
            self.assertNotEqual(result["files"]["code.py"]["sha256"], result["files"]["code.py"]["stored_sha256"])

    def test_verify_snapshot_detects_drift_without_copying_or_following_links(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "source"
            (root / "src").mkdir(parents=True)
            (root / "src/a.py").write_text("x=1\n")
            (root / "src/b.py").write_text("x=2\n")
            archive = TrialArchive(Path(td) / "archive")
            manifest = archive.snapshot_tree("source", root, include=("src",))
            self.assertTrue(verify_snapshot(root, manifest)["matches"])
            (root / "src/a.py").write_text("x=3\n")
            (root / "src/b.py").unlink()
            (root / "src/c.py").write_text("x=4\n")
            (root / "src/.env").write_text("secret")
            (root / "ignored.py").write_text("not selected")
            (root / "src/alias.py").symlink_to(root / "ignored.py")
            result = verify_snapshot(root, manifest)
            self.assertFalse(result["matches"])
            self.assertEqual(result["changed"], ["src/a.py"])
            self.assertEqual(result["missing"], ["src/b.py"])
            self.assertEqual(result["new"], ["src/c.py"])
            self.assertEqual((archive.directory / "snapshots/source/files/src/a.py").read_text(), "x=1\n")

    def test_provider_error_survives_non_oserror_in_error_logging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td))
            original = RuntimeError("original provider error")

            class Provider:
                def complete(self, prompt):
                    raise original

            with patch.object(archive, "event", side_effect=[None, ValueError("log serialization failed")]):
                with self.assertRaises(RuntimeError) as caught:
                    RecordingProvider(Provider(), archive).complete("prompt")
            self.assertIs(caught.exception, original)

    def test_rejects_unsafe_paths_and_archive_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td) / "archive")
            with self.assertRaises(ValueError):
                archive.write_json("../escape.json", {})
            with self.assertRaises(ValueError):
                archive.snapshot_tree("../escape", Path(td))
            with self.assertRaises(ValueError):
                archive.snapshot_tree("source", Path(td), include=("../outside",))
            archive.event("created", {})
            with self.assertRaises(FileExistsError):
                TrialArchive(archive.directory)

    def test_record_transport_forwards_frozen_wire_bytes_and_receipt(self) -> None:
        import os

        from onecode.kernel import model_provider
        from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope
        from onecode.kernel.model_provider import OpenAIChatCompletionsProvider
        from onecode.kernel.terminal_request_planning import plan_terminal_view
        from onecode.kernel.terminal_view_plan import ContextBlock, ViewPlan

        with tempfile.TemporaryDirectory() as td:
            archive = TrialArchive(Path(td) / "archive")
            provider = OpenAIChatCompletionsProvider("offline-key", endpoint="https://offline.invalid/v1/chat/completions")
            seen_wire: list[bytes] = []

            def fake_open(_request, **_kwargs):
                seen_wire.append(bytes(_request.data))
                return io.BytesIO(
                    json.dumps(
                        {
                            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                            "choices": [{"finish_reason": "stop", "message": {"content": '{"action_type":"finish"}'}}],
                        }
                    ).encode("utf-8")
                )

            def render(cap, aux, stg):
                del aux
                return ViewPlan("r", "p", (ContextBlock("id", 0, "hello 汉字"),), read_capacity=cap, stage=stg)

            with patch.dict(os.environ, {"ONECODE_STREAM_CHAT": "0"}), model_budget_scope(
                ModelRuntimeBudget(max_total_tokens=20000)
            ), patch.object(model_provider._SAFE_OPENER, "open", side_effect=fake_open):
                planned = plan_terminal_view(
                    provider, render, focus_capacity=0, minimum_focus_capacity=0, max_read_capacity=0
                )
                assert planned.prepared_turn is not None
                with patch.dict(os.environ, {"ONECODE_STREAM_CHAT": "1"}), record_transport(archive):
                    text = provider.complete_prepared(planned.prepared_request)

            self.assertIn("finish", text)
            self.assertEqual(len(seen_wire), 1)
            self.assertEqual(seen_wire[0], planned.prepared_turn.wire_body_bytes)
            self.assertTrue(provider.last_wire_dispatch["frozen_wire_used"])
            events = [json.loads(line) for line in archive.events_path.read_text().splitlines()]
            wire = next(e for e in events if e["kind"] == "http_wire_request")
            self.assertEqual(wire["payload"]["body_sha256"], planned.prepared_turn.body_sha256)


if __name__ == "__main__":
    unittest.main()

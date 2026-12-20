"""Verifier integrity uncertainty after dispatch cannot be retried into a receipt."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.terminal_acceptance import ExplicitVerifierGate
from onecode.kernel.terminal_loop import (
    TerminalAction,
    TerminalSession,
    _run_explicit_finish_verifiers,
    run_terminal_session,
)
from onecode.kernel.verifier import VerifierResult, VerifierSpec


class ExplicitVerifierIntegrityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / "app.py").write_text("VALUE = 1\n")
        self.specs = tuple(VerifierSpec(name, ["python3", "-m", "unittest"], ".", 1000)
                           for name in ("first", "second"))

    def passed(self, workspace, spec, **kwargs):
        return VerifierResult(spec.id, "passed", None, None, 0, 1, "", "", cwd=spec.cwd, command=spec.command)

    def test_pre_dispatch_snapshot_error_is_failed_without_sticky_side_effect_claim(self):
        gate = ExplicitVerifierGate(self.root, self.specs, None)
        with patch("onecode.kernel.verifier_inputs.snapshot_verifier_inputs", side_effect=OSError("unreadable")), \
                patch("onecode.kernel.terminal_acceptance.run_verifier") as runner:
            self.assertFalse(gate.run())
        runner.assert_not_called()
        self.assertIsNone(gate.integrity_error)
        self.assertEqual(gate.results[0]["reason"], "read_error")

    def test_post_dispatch_snapshot_error_is_sticky_and_records_failed_target(self):
        gate = ExplicitVerifierGate(self.root, self.specs, None)
        with patch("onecode.kernel.verifier_inputs.snapshot_verifier_inputs",
                   side_effect=[{"app.py": "old"}, OSError("unreadable")]), \
                patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=self.passed) as runner:
            self.assertFalse(gate.run())
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(gate.integrity_error, "read_error")
        self.assertEqual(gate.results[0]["status"], "failed")
        self.assertFalse(gate.run())
        self.assertFalse(gate.current())

    def test_callback_exception_is_sticky_and_cannot_publish_passed_result(self):
        gate = ExplicitVerifierGate(self.root, self.specs, None)
        with patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=self.passed) as runner:
            self.assertFalse(gate.run(after_each=lambda: (_ for _ in ()).throw(RuntimeError("guard failed"))))
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(gate.integrity_error, "read_error")
        self.assertEqual(gate.results[0]["status"], "failed")

    def test_dispatch_exception_with_unchanged_snapshot_cannot_be_retried(self):
        gate = ExplicitVerifierGate(self.root, self.specs, None)
        callback_calls = []
        with patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=OSError("dispatch outcome lost")) as runner:
            self.assertFalse(gate.run(after_each=lambda: callback_calls.append(True)))
            self.assertFalse(gate.run())
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(callback_calls, [True])
        self.assertEqual(gate.integrity_error, "read_error")
        self.assertEqual(gate.results[0]["reason"], "read_error")

    def test_known_guard_violation_survives_post_snapshot_error(self):
        gate = ExplicitVerifierGate(self.root, self.specs, None)
        with patch("onecode.kernel.verifier_inputs.snapshot_verifier_inputs",
                   side_effect=[{"app.py": "old"}, OSError("unreadable")]), \
                patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=self.passed):
            self.assertFalse(gate.run(after_each=lambda: "preset_test_immutable"))
        self.assertEqual(gate.integrity_error, "asset_hash_mismatch")
        self.assertEqual(gate.results[0]["reason"], "preset_test_immutable")

    def test_change_between_specs_stops_before_second_dispatch(self):
        gate = ExplicitVerifierGate(self.root, self.specs, None)
        with patch("onecode.kernel.verifier_inputs.snapshot_verifier_inputs",
                   side_effect=[{"app.py": "old"}, {"app.py": "old"}, {"app.py": "new"}, {"app.py": "new"}]), \
                patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=self.passed) as runner:
            self.assertFalse(gate.run())
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(gate.integrity_error, "asset_hash_mismatch")
        self.assertEqual(gate.results[-1]["id"], "second")
        self.assertEqual(gate.results[-1]["status"], "failed")

    def test_read_error_between_specs_stops_before_second_dispatch(self):
        gate = ExplicitVerifierGate(self.root, self.specs, None)
        with patch("onecode.kernel.verifier_inputs.snapshot_verifier_inputs",
                   side_effect=[{"app.py": "old"}, {"app.py": "old"}, OSError("unreadable")]), \
                patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=self.passed) as runner:
            self.assertFalse(gate.run())
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(gate.integrity_error, "read_error")
        self.assertEqual(gate.results[-1]["status"], "failed")

    def test_readonly_declared_verifier_receives_readonly_workspace(self):
        gate = ExplicitVerifierGate(self.root, self.specs, SandboxConfig(self.root), read_only=True)
        with patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=self.passed) as runner:
            self.assertTrue(gate.run())
        self.assertTrue(all(call.kwargs["sandbox_config"].workspace_read_only for call in runner.call_args_list))

    def test_tests_and_control_files_are_both_restored_after_one_verifier(self):
        test_path = self.root / "tests/test_contract.py"
        test_path.parent.mkdir()
        test_path.write_text("ORIGINAL_TEST = 1\n")
        control = self.root / "pyproject.toml"
        control.write_text("[project]\nname = 'original'\n")
        session = TerminalSession(self.root, "Inspect", require_modification=False,
            verifier_specs=self.specs, sandbox_config=SandboxConfig(self.root))

        def mutate(workspace, spec, **kwargs):
            test_path.write_text("MUTATED = 1\n")
            control.write_text("MUTATED = true\n")
            return self.passed(workspace, spec, **kwargs)

        with patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=mutate) as runner:
            result = session.execute_action(TerminalAction("finish"))
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(result.reason, "preset_test_immutable")
        self.assertEqual(test_path.read_text(), "ORIGINAL_TEST = 1\n")
        self.assertEqual(control.read_text(), "[project]\nname = 'original'\n")
        self.assertFalse(session.target_verification_passed())

    def test_snapshot_failure_after_source_write_retains_mutation_observation(self):
        session = TerminalSession(self.root, "Inspect", require_modification=False,
            verifier_specs=self.specs, sandbox_config=SandboxConfig(self.root))

        def mutate(workspace, spec, **kwargs):
            (workspace / "app.py").write_text("VALUE = 2\n")
            return self.passed(workspace, spec, **kwargs)

        with patch("onecode.kernel.verifier_inputs.snapshot_verifier_inputs",
                   side_effect=[{"app.py": "old"}, OSError("unreadable")]), \
                patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=mutate):
            result = session.execute_action(TerminalAction("finish"))
        self.assertIn("app.py", result.changed_paths)
        self.assertEqual(session._explicit_verifiers.integrity_error, "read_error")
        self.assertFalse(session.is_finished)

    def test_test_guard_error_does_not_skip_control_file_restoration(self):
        control = self.root / "pyproject.toml"
        control.write_text("[project]\nname = 'original'\n")
        session = TerminalSession(self.root, "Inspect", require_modification=False,
            verifier_specs=self.specs, sandbox_config=SandboxConfig(self.root))

        def mutate(workspace, spec, **kwargs):
            control.write_text("MUTATED = true\n")
            return self.passed(workspace, spec, **kwargs)

        with patch.object(session, "verify_test_files_integrity", side_effect=OSError("guard read failed")), \
                patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=mutate):
            result = _run_explicit_finish_verifiers(session)
        self.assertEqual(result.reason, "control_plane_protected")
        self.assertEqual(control.read_text(), "[project]\nname = 'original'\n")
        self.assertEqual(session._explicit_verifiers.integrity_error, "asset_hash_mismatch")

    def test_rollback_recording_error_cannot_drop_mutation_observation(self):
        session = TerminalSession(self.root, "Inspect", require_modification=False,
            verifier_specs=self.specs, sandbox_config=SandboxConfig(self.root))

        def mutate(workspace, spec, **kwargs):
            (workspace / "app.py").write_text("VALUE = 2\n")
            return self.passed(workspace, spec, **kwargs)

        with patch("onecode.kernel.terminal_loop._record_command_rollback_changes", side_effect=OSError("read failed")), \
                patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=mutate):
            result = _run_explicit_finish_verifiers(session)
        self.assertIn("app.py", result.changed_paths)
        self.assertEqual(session._explicit_verifiers.integrity_error, "asset_hash_mismatch")

    def test_sticky_integrity_error_halts_session_immediately_without_burning_turns(self):
        spec = VerifierSpec("mut", ["python3", "-m", "unittest"], ".", 1000)
        calls = 0

        class Provider:
            def complete(self, prompt):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return json.dumps({
                        "action_type": "patch",
                        "path": "app.py",
                        "search_block": "VALUE = 1",
                        "replace_block": "VALUE = 2",
                        "explanation": "edit",
                    })
                return json.dumps({"action_type": "finish", "explanation": "done"})

        def mutate_and_pass(workspace, target_spec, **kwargs):
            (workspace / "side_effect.txt").write_text("mutated\n")
            return self.passed(workspace, target_spec, **kwargs)

        with patch("onecode.kernel.terminal_acceptance.run_verifier", side_effect=mutate_and_pass):
            result = run_terminal_session(
                "Update value",
                self.root,
                Provider(),
                max_turns=6,
                approval_mode="scoped_auto",
                verifier_specs=(spec,),
                sandbox_config=SandboxConfig(self.root),
            )
        self.assertEqual(calls, 2)
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "asset_hash_mismatch")
        self.assertEqual(result["verifier_integrity_error"], "asset_hash_mismatch")
        self.assertIs(result["verifier_passed"], False)

    def test_empty_explicit_verifier_specs_omits_declared_targets_prompt_header(self):
        prompts = []
        actions = iter([
            {"action_type": "patch", "path": "app.py", "search_block": "VALUE = 1", "replace_block": "VALUE = 2"},
            {"action_type": "finish", "explanation": "done"},
        ])

        class Provider:
            def complete(self, prompt):
                prompts.append(prompt)
                return json.dumps(next(actions))

        result = run_terminal_session(
            "Update value",
            self.root,
            Provider(),
            max_turns=3,
            approval_mode="scoped_auto",
            verifier_specs=(),
        )
        self.assertNotIn("Declared acceptance targets", prompts[0])
        self.assertEqual(result["status"], "completed")
        self.assertIs(result["verifier_passed"], False)


if __name__ == "__main__":
    unittest.main()

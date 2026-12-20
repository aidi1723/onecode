"""File identity regressions: dotfiles, explicit aliases, and guarded boundaries."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.checkpoint import global_wal_preset_test_entries
from onecode.kernel.model_terminal import _extract_effective_terminal_modifications
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.symbol_locator import ImportRef, WorkspaceSymbolIndex
from onecode.kernel.terminal_batch_actions import execute_atomic_multi_patch
from onecode.kernel.terminal_loop import (
    TerminalAction, TerminalObservation, _reconcile_post_rollback_state, _reset_stall_memory,
)
from tests.read_delivery_harness import AcknowledgedTerminalSession as TerminalSession
from onecode.kernel.terminal_prompt_projection import _sync_visible_read_lines
from onecode.kernel.terminal_observations import effective_history_fields, effective_mutation_paths


def write_step(path: str) -> dict:
    return {"action": {"action_type": "write_file", "path": path}, "observation": {"status": "ok"}}


def surgical_step(path: str, search: str) -> dict:
    return {"action": {"action_type": "patch", "path": path, "search_block": search,
                       "replace_block": search + " changed"}, "observation": {"status": "ok"}}


class PathIdentityClosureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name).resolve()

    def test_effective_modifications_keep_hidden_and_visible_paths_separate(self) -> None:
        steps = [write_step(".hidden.txt"), write_step("hidden.txt")]
        _, paths, command_paths = _extract_effective_terminal_modifications(
            steps, {"net_modified_files": [".hidden.txt"], "command_modified_files": [".hidden.txt"]},
        )
        self.assertEqual(paths, [".hidden.txt"])
        self.assertEqual(command_paths, [".hidden.txt"])
        self.assertEqual(_extract_effective_terminal_modifications(
            steps, {"net_modified_files": ["hidden.txt"]},
        )[1], ["hidden.txt"])

    def test_effective_modification_aliases_reconcile_on_both_sides(self) -> None:
        _, paths, command_paths = _extract_effective_terminal_modifications(
            [write_step("././.hidden.txt"), write_step(".hidden.txt")],
            {"net_modified_files": ["./.hidden.txt"], "command_modified_files": ["./.hidden.txt"]},
        )
        self.assertEqual(paths, [".hidden.txt"])
        self.assertEqual(command_paths, [".hidden.txt"])

    def test_effective_modifications_never_launder_parent_paths(self) -> None:
        for path in ("../hidden.txt", "/hidden.txt", "a/../hidden.txt", r".\hidden.txt"):
            with self.subTest(path=path):
                self.assertEqual(_extract_effective_terminal_modifications(
                    [write_step(path)], {"net_modified_files": ["hidden.txt"]},
                )[1], [])

    def test_wal_only_accepts_test_root_identity(self) -> None:
        entries = global_wal_preset_test_entries({"preset_test_hashes": {
            "tests/test_good.py": "good", "././tests/test_alias.py": "alias",
            r"tests\test_windows.py": "windows", "../tests/test_escape.py": "escape",
            ".tests/test_hidden.py": "hidden", "/tests/test_absolute.py": "absolute",
        }})
        self.assertEqual(entries, [
            {"p": "tests/test_alias.py", "s": "alias"}, {"p": "tests/test_good.py", "s": "good"},
            {"p": "tests/test_windows.py", "s": "windows"},
        ])

    def test_real_hidden_reads_keep_versioned_visible_lines_and_alias_repeat_budget(self) -> None:
        (self.ws / ".hidden.py").write_text("HIDDEN = 1\n")
        (self.ws / "hidden.py").write_text("VISIBLE = 2\n")
        session = TerminalSession(self.ws, "inspect hidden source", max_turns=12)
        first = session.execute_action(TerminalAction("read_file", path=".hidden.py"))
        self.assertEqual(first.status, "ok", first.stderr)
        self.assertEqual(session.file_read_history[".hidden.py"]["lines"], {1})
        self.assertNotIn("hidden.py", session.file_read_history)
        _sync_visible_read_lines(session, "././.hidden.py")
        self.assertEqual(session.file_read_lines[".hidden.py"], {1})
        second = session.execute_action(TerminalAction("read_file", path="./.hidden.py"))
        third = session.execute_action(TerminalAction("read_file", path="././.hidden.py"))
        self.assertEqual(second.reason, "repeated_read")
        self.assertEqual(third.reason, "stagnation_loop")
        self.assertEqual(set(session.file_read_history), {".hidden.py"})

    def test_hidden_edit_does_not_reset_visible_file_repeat_budget(self) -> None:
        session = TerminalSession(self.ws, "file identity", max_turns=10)
        session.file_read_lines = {".hidden.py": {1}, "hidden.py": {1}}
        session.file_redundant_reads = {".hidden.py": 2, "hidden.py": 2}
        _reset_stall_memory(session, modified_path="././.hidden.py")
        self.assertEqual(session.file_read_lines, {"hidden.py": {1}})
        self.assertEqual(session.file_redundant_reads, {"hidden.py": 2})

    def test_real_hidden_rollback_reconciles_only_restored_identity(self) -> None:
        hidden = self.ws / ".hidden.py"
        visible = self.ws / "hidden.py"
        original = b"VALUE = 1\n"
        hidden.write_bytes(original)
        visible.write_bytes(original)
        session = TerminalSession(self.ws, "rollback hidden source", max_turns=10)
        session.snapshot.record_before_write(".hidden.py")
        session._baseline_bytes_by_path[".hidden.py"] = original
        digest = hashlib.sha256(original).hexdigest()
        session._mutation_baselines = {".hidden.py": digest, "hidden.py": digest}
        hidden.write_text("VALUE = 2\n")
        visible.write_text("VALUE = 3\n")
        session.broken_exports = {".hidden.py": ["old"], "hidden.py": ["preserve"]}
        session.signature_drifts = {".hidden.py": ["old"], "hidden.py": ["preserve"]}
        rollback = session.snapshot.rollback()
        self.assertEqual(hidden.read_bytes(), original)
        self.assertIn(".hidden.py", rollback["restored_files"])
        evidence = {}
        _reconcile_post_rollback_state(session, TerminalAction("command"),
                                      TerminalObservation("command", "error"), evidence, rollback)
        self.assertEqual(session._evidence_state["modified"], {"hidden.py"})
        self.assertNotIn(".hidden.py", session.broken_exports)
        self.assertNotIn(".hidden.py", session.signature_drifts)
        self.assertEqual(session.broken_exports["hidden.py"], ["preserve"])

    def test_relative_imports_resolve_in_scope_without_root_guessing(self) -> None:
        (self.ws / "src").mkdir()
        (self.ws / "foo.ts").write_text("export function foo() {}\n")
        (self.ws / "src" / ".hidden.ts").write_text("export function hidden() {}\n")
        index = WorkspaceSymbolIndex(self.ws)
        self.assertEqual(index.resolve_import_file(ImportRef(module="../foo"), importing_file="src/app.ts"), "foo.ts")
        self.assertEqual(index.resolve_import_file(ImportRef(module="./.hidden"), importing_file="src/app.ts"), "src/.hidden.ts")
        self.assertIsNone(index.resolve_import_file(ImportRef(module="../../foo"), importing_file="src/app.ts"))
        self.assertIsNone(index.resolve_import_file(ImportRef(module="./foo"), importing_file="src/app.ts"))

    def test_exact_directory_imports_resolve_from_real_ts_imports(self) -> None:
        (self.ws / "src" / "nested").mkdir(parents=True)
        (self.ws / "src" / "index.ts").write_text("export function local() {}\n")
        (self.ws / "index.ts").write_text("export function root() {}\n")
        for path, module in (("src/app.ts", "."), ("src/nested/app.ts", ".."),
                             ("root-app.ts", "."), ("src/root-app.ts", "..")):
            name = "local" if path in {"src/app.ts", "src/nested/app.ts"} else "root"
            (self.ws / path).write_text(f"import {{ {name} }} from '{module}';\n")
        index = WorkspaceSymbolIndex(self.ws)
        for path, name, target in (("src/app.ts", "local", "src/index.ts"),
                                   ("src/nested/app.ts", "local", "src/index.ts"),
                                   ("root-app.ts", "root", "index.ts"),
                                   ("src/root-app.ts", "root", "index.ts")):
            with self.subTest(path=path):
                imported = index.imports_by_file[path][name]
                self.assertEqual(index.resolve_import_file(imported, importing_file=path), target)

    def test_exact_parent_import_cannot_escape_workspace_or_guess_root(self) -> None:
        (self.ws / "index.ts").write_text("export function root() {}\n")
        (self.ws / "app.ts").write_text("import { root } from '..';\n")
        index = WorkspaceSymbolIndex(self.ws)
        imported = index.imports_by_file["app.ts"]["root"]
        self.assertIsNone(index.resolve_import_file(imported, importing_file="app.ts"))
        self.assertIsNone(index.resolve_import_file(ImportRef(module="..")))
        self.assertIsNone(index.resolve_import_file(ImportRef(module=".")))

    def test_relative_go_packages_use_contained_importing_directory(self) -> None:
        (self.ws / "src" / "local").mkdir(parents=True)
        (self.ws / "local").mkdir()
        (self.ws / "src" / "app.go").write_text('package app\nimport "./local"\n')
        (self.ws / "src" / "local" / "local.go").write_text("package local\nfunc Local() {}\n")
        (self.ws / "local" / "wrong.go").write_text("package local\nfunc Wrong() {}\n")
        index = WorkspaceSymbolIndex(self.ws)
        imported = index.imports_by_file["src/app.go"]["local"]
        self.assertEqual(index.resolve_import_file(imported, importing_file="src/app.go"), "src/local/local.go")
        self.assertIsNone(index.resolve_import_file(ImportRef(module="../../local"), importing_file="src/app.go"))
        self.assertIsNone(index.resolve_import_file(ImportRef(module=".."), importing_file="app.go"))
        self.assertIsNone(index.resolve_import_file(ImportRef(module="./local"), importing_file="src/app.ts"))
        self.assertIsNone(index.resolve_import_file(ImportRef(module="./missing"), importing_file="src/app.go"))

    def test_batch_rejects_external_target_before_any_snapshot_or_local_rollback(self) -> None:
        workspace = self.ws / "workspace"
        workspace.mkdir()
        outside = self.ws / "external.py"
        outside.write_text("OUTSIDE = 1\n")
        shadow = workspace / "external.py"
        shadow.write_text("LOCAL = 2\n")
        initial_stat = outside.stat()
        session = TerminalSession(workspace, "batch boundary", max_turns=10)
        action = TerminalAction.from_dict({"action_type": "patch", "patches": [
            {"path": "./external.py", "search_block": "LOCAL = 2", "replace_block": "LOCAL = 3"},
            {"path": "../external.py", "search_block": "", "replace_block": "OUTSIDE = 4\n"},
        ]})
        observation = execute_atomic_multi_patch(session, action)
        self.assertNotEqual(observation.status, "ok")
        self.assertEqual(outside.read_text(), "OUTSIDE = 1\n")
        self.assertEqual(outside.stat().st_mtime_ns, initial_stat.st_mtime_ns)
        self.assertEqual(shadow.read_text(), "LOCAL = 2\n")
        self.assertFalse(session.snapshot._original_contents)
        self.assertFalse(session._gate_snapshot._original_contents)

    def test_authorized_hidden_batch_patch_and_failed_transaction_restore_distinct_files(self) -> None:
        (self.ws / ".hidden.py").write_text("HIDDEN = 1\n")
        (self.ws / "hidden.py").write_text("VISIBLE = 2\n")
        session = TerminalSession(self.ws, "atomic hidden file", max_turns=10)
        valid = TerminalAction.from_dict({"action_type": "patch", "patches": [
            {"path": "././.hidden.py", "search_block": "HIDDEN = 1", "replace_block": "HIDDEN = 3"},
        ]})
        self.assertEqual(execute_atomic_multi_patch(session, valid).status, "ok")
        failed = TerminalAction.from_dict({"action_type": "patch", "patches": [
            {"path": "./.hidden.py", "search_block": "HIDDEN = 3", "replace_block": "HIDDEN = 4"},
            {"path": "hidden.py", "search_block": "MISSING = 0", "replace_block": "VISIBLE = 5"},
        ]})
        self.assertNotEqual(execute_atomic_multi_patch(session, failed).status, "ok")
        self.assertEqual((self.ws / ".hidden.py").read_text(), "HIDDEN = 3\n")
        self.assertEqual((self.ws / "hidden.py").read_text(), "VISIBLE = 2\n")

    def test_mutation_history_aliases_reconcile_with_checkpoint_paths(self) -> None:
        self.assertEqual(effective_mutation_paths(write_step("././.hidden.py")), (".hidden.py",))
        rollback = {"action": {"action_type": "command"}, "observation": {"status": "error"},
                    "evidence": {"hard_gate_rollback": {"triggered": True, "scope": "checkpoint",
                                                      "restored_files": ["././.hidden.py"]}}}
        history = effective_history_fields([write_step(".hidden.py"), write_step("hidden.py"), rollback])
        self.assertEqual(effective_mutation_paths(history[0]), ())
        self.assertEqual(effective_mutation_paths(history[1]), ("hidden.py",))

    def test_lexical_identity_preserves_non_prefix_path_information(self) -> None:
        for raw, expected in (("././.hidden", ".hidden"), (".hidden", ".hidden"), (".", "."),
                              ("./", "."), ("../a", "../a"), ("./../a", "../a"), ("a/../b", "a/../b"),
                              ("/a", "/a"), (".//a", ".//a"), (r".\a", r".\a"), (" a ", " a ")):
            with self.subTest(raw=raw):
                self.assertEqual(strip_relative_prefix(raw), expected)

    def test_existing_guard_denials_still_apply_to_aliases(self) -> None:
        for path in ("../escape.py", "./../escape.py", ".env", "././.env", ".github/workflows/ci.yml",
                     "./.github/workflows/ci.yml", ".git/config", ".onecode/state.json"):
            with self.subTest(path=path), self.assertRaises(PathGuardError):
                PathGuard.resolve_target(self.ws, path)
        target = PathGuard.resolve_target(self.ws, "././.hidden.py")
        self.assertEqual(target, self.ws / ".hidden.py")


if __name__ == "__main__":
    unittest.main()

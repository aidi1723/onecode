import json
import tempfile
import unittest
from pathlib import Path

from tests.state_policy_adapter import StatePolicy


class SubagentTests(unittest.TestCase):
    def test_more_than_three_subagents_stop_before_any_evidence(self):
        from onecode.kernel.subagents import run_read_only_subagents

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_read_only_subagents(
                workspace=workspace,
                agents=[{"id": f"a{index}", "task": "look"} for index in range(4)],
                propose=lambda task, history, allowed: [],
                execute=lambda name, params: {"status": "completed", "reason": None},
                max_turns=2,
            )
            evidence = workspace / ".onecode" / "subagents"

        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["reason"], "resource_budget_exceeded")
        self.assertEqual(result["subagents"], [])
        self.assertFalse(evidence.exists())

    def test_subagents_are_read_only_with_separate_evidence_and_aggregated_status(self):
        from onecode.kernel.subagents import run_read_only_subagents

        calls = []

        def propose(task, history, allowed):
            if history:
                return []
            if task == "deny":
                return [{"tool_name": "write_text", "params": {"path": "x.txt", "content": "no"}}]
            return [{"tool_name": "read_text", "params": {"path": "a.txt"}}]

        def execute(name, params):
            calls.append(name)
            return {"status": "completed", "reason": None}

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            result = run_read_only_subagents(
                workspace=workspace,
                agents=[{"id": "reader", "task": "read"}, {"id": "writer", "task": "deny"}],
                propose=propose,
                execute=execute,
                max_turns=2,
            )
            reader_path = workspace / ".onecode" / "subagents" / "reader" / "result.json"
            writer_path = workspace / ".onecode" / "subagents" / "writer" / "result.json"
            reader = json.loads(reader_path.read_text(encoding="utf-8"))
            writer = json.loads(writer_path.read_text(encoding="utf-8"))

        self.assertEqual(calls, ["read_text"])
        self.assertEqual(reader["status"], "completed")
        self.assertEqual(writer["reason"], "permission_denied")
        self.assertEqual(
            result["status_code"],
            StatePolicy.aggregate_status(
                [
                    StatePolicy.classify_outcome("completed", None),
                    StatePolicy.classify_outcome("halted", "permission_denied"),
                ]
            ),
        )
        self.assertEqual(result["status"], "halted")
        self.assertNotEqual(result["subagents"][0]["evidence_dir"], result["subagents"][1]["evidence_dir"])

    def test_each_subagent_has_its_own_turn_budget(self):
        from onecode.kernel.subagents import run_read_only_subagents

        def propose(task, history, allowed):
            return [{"tool_name": "read_text", "params": {}}]

        with tempfile.TemporaryDirectory() as tmp:
            result = run_read_only_subagents(
                workspace=Path(tmp),
                agents=[{"id": "loop", "task": "keep"}],
                propose=propose,
                execute=lambda name, params: {"status": "completed", "reason": None},
                max_turns=1,
            )

        self.assertEqual(result["subagents"][0]["reason"], "resource_budget_exceeded")
        self.assertEqual(result["subagents"][0]["turn_count"], 1)
        self.assertEqual(
            result["status_code"],
            StatePolicy.aggregate_status([StatePolicy.classify_outcome("halted", "resource_budget_exceeded")]),
        )

    def test_terminal_subagents_explore_symbols_enforce_read_only_and_aggregate_alignment(self):
        from onecode.kernel.subagents import SubagentSpec, run_terminal_subagents

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            src = workspace / "src"
            src.mkdir()
            (src / "engine.py").write_text(
                "def compute_checksum(data: bytes) -> int:\n    return sum(data)\n",
                encoding="utf-8",
            )
            (src / "caller.py").write_text(
                "from src.engine import compute_checksum\n\ndef run() -> int:\n    return compute_checksum(b'ok')\n",
                encoding="utf-8",
            )
            (src / "extra.py").write_text("FLAG = True\n", encoding="utf-8")

            turn_tracker: dict[str, int] = {"a": 0, "b": 0, "c": 0}

            def mock_provider(prompt: str) -> str:
                if "User Task: Locate compute_checksum" in prompt:
                    step = turn_tracker["a"]
                    turn_tracker["a"] += 1
                    if step == 0:
                        return json.dumps({"action_type": "locate_symbol", "path": "compute_checksum"})
                    return json.dumps({"action_type": "finish", "explanation": "located compute_checksum"})
                if "User Task: Read engine and extra" in prompt:
                    step = turn_tracker["b"]
                    turn_tracker["b"] += 1
                    if step == 0:
                        return json.dumps({"action_type": "read_file", "path": "src/engine.py"})
                    if step == 1:
                        return json.dumps({"action_type": "read_file", "path": "src/extra.py"})
                    return json.dumps({"action_type": "finish", "explanation": "read engine and extra"})
                step = turn_tracker["c"]
                turn_tracker["c"] += 1
                if step == 0:
                    return json.dumps({
                        "action_type": "patch",
                        "path": "src/engine.py",
                        "search_block": "return sum(data)",
                        "replace_block": "return 0",
                    })
                return json.dumps({"action_type": "finish", "explanation": "blocked"})

            over_budget = run_terminal_subagents(
                workspace,
                [SubagentSpec(f"s{i}", "inspect") for i in range(4)],
                mock_provider,
            )
            self.assertEqual(over_budget["status"], "halted")
            self.assertEqual(over_budget["reason"], "resource_budget_exceeded")
            self.assertEqual(over_budget["results"], [])

            bad_spec = run_terminal_subagents(
                workspace,
                [SubagentSpec("bad id!", "inspect")],
                mock_provider,
            )
            self.assertEqual(bad_spec["reason"], "malformed_input")

            result = run_terminal_subagents(
                workspace,
                [
                    SubagentSpec("locator", "Locate compute_checksum"),
                    SubagentSpec("reader", "Read engine and extra"),
                    {"id": "mutator", "task": "Try illegal patch"},
                ],
                mock_provider,
                max_turns=4,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(len(result["results"]), 3)
            loc_rec, read_rec, mut_rec = result["results"]
            self.assertIn("src/engine.py", loc_rec["inspected_files"])
            self.assertIn("src/caller.py", loc_rec["inspected_files"])
            self.assertEqual(read_rec["inspected_files"], ["src/engine.py", "src/extra.py"])
            self.assertEqual(mut_rec["scope_violations"], 1)
            self.assertIn("spatial_vector", loc_rec)
            self.assertEqual(result["alignment_summary"]["consensus_files"], ["src/engine.py"])
            self.assertEqual(result["alignment_summary"]["alignment_score"], 0.3333)
            saved = json.loads(
                (workspace / ".onecode" / "subagents" / "locator" / "result.json").read_text(encoding="utf-8")
            )
            self.assertEqual(saved["agent_id"], "locator")
            self.assertNotIn("jing_" + "fang_stage", saved)
            self.assertNotIn("hexa" + "gram_name", saved["spatial_vector"])
            self.assertNotIn("yin_" + "yang_balance", saved["spatial_vector"])


if __name__ == "__main__":
    unittest.main()

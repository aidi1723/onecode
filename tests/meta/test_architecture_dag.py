"""Meta-tests enforcing acyclic module DAGs and TypedDict governance contracts."""
from __future__ import annotations

import ast
from pathlib import Path
import typing
import unittest

from onecode.kernel import governance_types


def _extract_kernel_edges(modules: tuple[str, ...]) -> dict[str, set[str]]:
    kernel_dir = Path("src/onecode/kernel")
    mod_set = set(modules)
    edges: dict[str, set[str]] = {m: set() for m in modules}
    for mod in modules:
        path = kernel_dir / f"{mod}.py"
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("onecode.kernel."):
                        target = alias.name.removeprefix("onecode.kernel.").split(".")[0]
                        if target in mod_set and target != mod:
                            edges[mod].add(target)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("onecode.kernel."):
                    target = node.module.removeprefix("onecode.kernel.").split(".")[0]
                    if target in mod_set and target != mod:
                        edges[mod].add(target)
    return edges


def _find_cycle(edges: dict[str, set[str]]) -> list[str] | None:
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(u: str) -> list[str] | None:
        state[u] = 1
        stack.append(u)
        for v in sorted(edges.get(u, ())):
            st = state.get(v, 0)
            if st == 1:
                idx = stack.index(v)
                return [*stack[idx:], v]
            if st == 0:
                cyc = dfs(v)
                if cyc is not None:
                    return cyc
        stack.pop()
        state[u] = 2
        return None

    for node in sorted(edges):
        if state.get(node, 0) == 0:
            cyc = dfs(node)
            if cyc is not None:
                return cyc
    return None


class ArchitectureDagTests(unittest.TestCase):
    def test_model_ring_is_acyclic_dag(self) -> None:
        model_mods = (
            "model_config",
            "model_shared",
            "model_types",
            "model_plan_parser",
            "model_provider",
            "model_runtime_context",
            "model_guidance",
            "model_planning",
            "model_repair_helpers",
            "model_repair_grading",
            "model_repair",
            "model_terminal",
            "model_loop",
        )
        edges = _extract_kernel_edges(model_mods)
        self.assertIsNone(_find_cycle(edges), f"Cycle in model_* DAG: {edges}")

    def test_terminal_loop_hierarchy_is_acyclic_dag(self) -> None:
        terminal_mods = (
            "terminal_tamper_guard",
            "terminal_read_projection",
            "terminal_prompt_projection",
            "terminal_static_contracts",
            "terminal_types",
            "terminal_evidence",
            "terminal_actions",
            "terminal_loop",
        )
        edges = _extract_kernel_edges(terminal_mods)
        self.assertIsNone(_find_cycle(edges), f"Cycle in terminal_* DAG: {edges}")

    def test_core_kernel_modules_stay_bounded(self) -> None:
        kernel_dir = Path("src/onecode/kernel")
        oversized = [
            f"{path.name}={len(path.read_text(encoding='utf-8').splitlines())}"
            for path in sorted(kernel_dir.glob("*.py"))
            if len(path.read_text(encoding="utf-8").splitlines()) >= 1800
        ]
        self.assertEqual(oversized, [], f"Kernel modules exceeded 1800-line bound: {oversized}")

    def test_governance_types_exports_neutral_typed_dicts(self) -> None:
        for name in ("TurnBudgetEstimate", "WorkloadEnvelope", "KineticSamplingParams"):
            cls = getattr(governance_types, name)
            self.assertTrue(typing.is_typeddict(cls), f"{name} is not a TypedDict")


if __name__ == "__main__":
    unittest.main()

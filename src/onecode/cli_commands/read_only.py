from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from onecode.kernel.execution_state_policy import (
    STATE_COUNT,
    table_validation_errors,
    transition_for_state,
    transition_table_digest,
    state_energy,
)
from onecode.kernel.line_dynamics import line_dynamics_audit_summary, line_dynamics_invariant_violations
from onecode.kernel.run_inspection import inspect_run, list_runs
from onecode.kernel.shell_projection import (
    attach_shell_projection,
    attach_shell_projection_to_runs_payload,
    shell_projection_schema,
)


READ_ONLY_COMMANDS = frozenset(
    {"inspect", "list-runs", "doctor", "math-audit", "shell-schema"}
)


def run_doctor(**kwargs: Any) -> dict[str, Any]:
    from onecode.kernel.diagnostics import run_doctor as doctor

    return doctor(**kwargs)


def register_read_only_commands(subparsers: argparse._SubParsersAction) -> None:
    inspect_parser = subparsers.add_parser("inspect")
    inspect_parser.add_argument("--workspace", default=".")
    inspect_parser.add_argument("--run-id", required=True)

    list_runs_parser = subparsers.add_parser("list-runs")
    list_runs_parser.add_argument("--workspace", default=".")

    doctor_parser = subparsers.add_parser("doctor")
    doctor_parser.add_argument("--production", action="store_true", help="Require production deployment readiness")
    subparsers.add_parser("math-audit")
    subparsers.add_parser("shell-schema")


def dispatch_read_only_command(args: argparse.Namespace) -> int | None:
    if args.subcommand == "inspect":
        exit_code, result = inspect_run(Path(args.workspace), args.run_id)
        print(json.dumps(attach_shell_projection(result), ensure_ascii=False, sort_keys=True))
        return exit_code

    if args.subcommand == "list-runs":
        result = list_runs(Path(args.workspace))
        print(json.dumps(attach_shell_projection_to_runs_payload(result), ensure_ascii=False, sort_keys=True))
        return 0

    if args.subcommand == "doctor":
        require_production = getattr(args, "production", False)
        result = run_doctor(require_production=require_production)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["status"] == "ok" else 1

    if args.subcommand == "math-audit":
        audit_result = math_audit_payload()
        print(json.dumps(audit_result, ensure_ascii=False, sort_keys=True))
        return 0 if audit_result["status"] == "ok" else 1

    if args.subcommand == "shell-schema":
        print(json.dumps(shell_projection_schema(), ensure_ascii=False, sort_keys=True))
        return 0

    return None


def math_audit_payload() -> dict[str, object]:
    """Audit the deterministic 64-state transition table and bit-dynamics invariants."""
    graph = {state: transition_for_state(state).target_state for state in range(STATE_COUNT)}
    energies = [state_energy(state) for state in range(STATE_COUNT)]
    table_errors = table_validation_errors()
    dynamics_violations = line_dynamics_invariant_violations()
    invariant_violations = (
        [{"kind": "table_error", "message": err} for err in table_errors]
        + [dict(item, family="line_dynamics") for item in dynamics_violations]
    )
    self_loops = sum(1 for src, dst in graph.items() if src == dst)
    energy_decreases = sum(1 for src, dst in graph.items() if energies[dst] < energies[src])
    return {
        "status": "ok" if not invariant_violations else "error",
        "state_count": len(graph),
        "transition_count": len(graph),
        "self_loop_fixed_point_count": self_loops,
        "energy_decrease_transition_count": energy_decreases,
        "lyapunov_min": min(energies),
        "lyapunov_max": max(energies),
        "decision_table_digest": transition_table_digest(),
        "decision_table_time_invariant": True,
        "automaton_scope_note": (
            "State-code lookup table consistency check (64-state Q6 graph); multi-turn "
            "runtime convergence relies orthogonally on --max-turns, turn_budget, and stagnation guards."
        ),
        "line_dynamics": line_dynamics_audit_summary(),
        "invariant_violations": invariant_violations,
        "invariants_ok": not invariant_violations,
    }

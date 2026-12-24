# OneCode Architecture

This document provides visual architecture diagrams for the standalone OneCode Agent Kernel (`onecode-kernel`).

## System Overview

```mermaid
graph TB
    User[User / Client] --> CLI[CLI Commands]
    User --> LibreChat[LibreChat v0.8.9 Shell]
    LibreChat --> WebAPI[Web API :19080]

    CLI --> Runner[Runner / Orchestrator]
    WebAPI --> Runner

    Runner --> StateKernel[64-State Policy Kernel]
    Runner --> PathGuard[Path Guard]
    Runner --> Checkpoint[Checkpoint Manager]

    StateKernel --> StatusCode[6-bit Status Code<br/>0-63 Q6 States]
    StateKernel --> Transition[Transition Decision]

    PathGuard --> Workspace[Workspace Files]
    Checkpoint --> WAL[Write-Ahead Log]
    Checkpoint --> Manifest[Evidence Manifest]

    Transition --> Continue[Continue]
    Transition --> Halt[Halt]
    Transition --> Cooldown[Cooldown]
    Transition --> Discover[Discover]

    Runner --> Sandbox[Docker Sandbox<br/>Optional]

    style StateKernel fill:#e1f5ff
    style PathGuard fill:#ffe1e1
    style Checkpoint fill:#e1ffe1
```

## 64-State Boolean Automaton ($Q_6$)

### Bit-Vector Layout

```text
Status Code 40 = 0b101000 = Binary representation

Bit position:  5 4 3 | 2 1 0
Binary value:  1 0 1 | 0 0 0
               -----   -----
               Outer   Inner
               Class   Class
                 |       |
              safety  context
```

- **Outer vector (bits 3–5)**: environment, contract, and sandbox state.
- **Inner vector (bits 0–2)**: task execution, asset, and verifier state.
- **Domain classes**: `safety`, `runtime`, `config`, `context`.
- **Load-balance states**: `saturated` (6/6 high bits), `idle` (0/6 high bits), `stable` (balanced).

### State Transition Flow

```mermaid
stateDiagram-v2
    [*] --> EvaluateTask

    EvaluateTask --> CheckSafety: Encode 6-bit status
    CheckSafety --> Halt: Path breach / Security violation
    CheckSafety --> Checkpoint: Timeout (17)
    CheckSafety --> AnalyzeLoad: Safety OK

    AnalyzeLoad --> Cooldown: Saturated (all high)
    AnalyzeLoad --> Discover: Idle (all low)
    AnalyzeLoad --> CheckDomains: Balanced

    CheckDomains --> DomainRule[Evaluate Domain Interaction]
    DomainRule --> Continue: Compatible / Normal progress
    DomainRule --> Halt: Boundary conflict
    DomainRule --> Checkpoint: Resumable / Local fault

    Cooldown --> [*]
    Halt --> [*]
    Continue --> [*]
    Discover --> [*]
    Checkpoint --> [*]
```

## Three-Layer Rule Boundary (L0 / L1 / L2)

1. **L0 Deterministic Kernel Invariants (Highest Authority)**: Single I/O & path-containment reference monitor (`PathGuard`, `ToolCapabilityPolicy`), sandbox containment, tamper-evident WAL/manifest evidence verification before resumption, non-substitutable required verifiers (`--verifier`), and transactional workspace rollback covering patches, shell-command mutations, and final verifier failures.
2. **L1 Physical Engineering Control Layer**: Driven strictly by measurable runtime signals (AST validity, test assertion deltas, stagnation/thrashing detection, failure fingerprints, turn budgets, and resource budgets).
3. **L2 Observability Telemetry Layer**: Read-only structured telemetry (`state_profile`, `changed_bits`, `changed_bands`, `load_balance_state`) decoupled from L0 security and delivery decisions.

## Static Lookup Graph Scope

Across all 64 vertices in $Q_6$:
- **56 states** are self-loop classification fixed points (terminal halts or idempotent checkpoint attractors under repeated identical fault inputs).
- **8 states** are strictly energy-decreasing cooling/recovery transitions ($\Delta V < 0$).
- Multi-turn runtime termination is enforced orthogonally by `--max-turns`, `turn_budget`, stagnation/repeat guards, and resource budgets.

## Decision Priority Hierarchy

```mermaid
graph TD
    Start[Task Execution Request] --> Encode[Encode 6-bit status code]
    Encode --> P1{Priority 1:<br/>Hard Safety?}

    P1 -->|Path breach| HaltSafety[HALT:<br/>safety_boundary]
    P1 -->|Timeout| CheckpointTimeout["CHECKPOINT:<br/>resumable_checkpoint (17)"]
    P1 -->|Security| HaltSec[HALT:<br/>safety_policy_halt]

    P1 -->|Safe| P2{Priority 2:<br/>Load Balance?}
    P2 -->|All bits high| Cooldown[COOLDOWN:<br/>capacity_cooldown]
    P2 -->|All bits low| Discover[DISCOVER:<br/>evidence_gap]

    P2 -->|Balanced| P3{Priority 3:<br/>Domain Relation?}
    P3 -->|Supportive| Continue[CONTINUE:<br/>normal_progress]
    P3 -->|Conflict| HaltControl[HALT:<br/>boundary_conflict]
    P3 -->|Local fault| Checkpoint[CHECKPOINT:<br/>executor_fault_checkpoint]

    P3 -->|Fallback| P4[Priority 4:<br/>Neutral Fallback]
    P4 --> Discover2[DISCOVER or CONTINUE]

    style P1 fill:#ff6b6b
    style P2 fill:#ffd93d
    style P3 fill:#6bcf7f
    style P4 fill:#95a5a6
```

## Path Guard Security Model

```mermaid
graph TB
    Request[File Write Request] --> Parse[Parse requested path]
    Parse --> Resolve[Path.resolve<br/>Canonicalize path]
    Resolve --> Check{Inside<br/>workspace?}

    Check -->|No| Reject1[REJECT:<br/>Path traversal]
    Check -->|Yes| Blacklist{In protected<br/>blacklist?}

    Blacklist -->|.git/*| Reject2[REJECT:<br/>Version control]
    Blacklist -->|.github/*| Reject3[REJECT:<br/>CI/CD config]
    Blacklist -->|pyproject.toml| Reject4[REJECT:<br/>Root config]
    Blacklist -->|.env| Reject5[REJECT:<br/>Secrets]

    Blacklist -->|Safe| DirCheck{Parent dir<br/>exists?}
    DirCheck -->|No| Reject6[REJECT:<br/>Invalid parent]
    DirCheck -->|Yes| Atomic[Atomic write:<br/>temp -> fsync -> replace]

    Atomic --> WAL[Record in WAL]
    WAL --> Success[Write successful]

    style Reject1 fill:#ff6b6b
    style Reject2 fill:#ff6b6b
    style Reject3 fill:#ff6b6b
    style Reject4 fill:#ff6b6b
    style Reject5 fill:#ff6b6b
    style Reject6 fill:#ff6b6b
    style Success fill:#51cf66
```

## Docker Sandbox Isolation

```mermaid
graph LR
    subgraph Host System
        Runner[OneCode Runner]
    end

    subgraph Docker Container
        subgraph Restrictions
            NoNet[Network disabled<br/>--network=none]
            NoCap[All capabilities dropped<br/>--cap-drop=ALL]
            ReadOnly[Root filesystem read-only<br/>--read-only]
            Limited[Memory: 512MB<br/>CPUs: 1<br/>PIDs: 256]
        end

        Exec[Command Execution<br/>shell=False]
        TmpFS[/tmp tmpfs<br/>noexec, nosuid, 64MB]
        Mount[Workspace mount<br/>read-write]
    end

    Runner -->|Execute| Exec
    Exec --> Mount

    style NoNet fill:#ff6b6b
    style NoCap fill:#ff6b6b
    style ReadOnly fill:#ff6b6b
    style Limited fill:#ffd93d
    style Mount fill:#51cf66
```

## Common Status Code Examples

| Code | Binary | Outer / Inner | Action | Reason |
|------|--------|---------------|--------|--------|
| 0 | `000000` | `context` / `context` | `discover` | `evidence_gap` |
| 17 | `010001` | `runtime` / `context` | `checkpoint` | `resumable_checkpoint` |
| 32 | `100000` | `config` / `context` | `checkpoint` | `executor_fault_checkpoint` |
| 35 | `100011` | `config` / `safety` | `accelerate` | `normal_progress` |
| 39 | `100111` | `config` / `safety` | `accelerate` | `normal_progress` |
| 40 | `101000` | `safety` / `context` | `halt` | `safety_boundary` |
| 49 | `110001` | `context` / `context` | `continue` | `null` |
| 63 | `111111` | `safety` / `safety` | `cooldown` | `capacity_cooldown` |

## Module Layout

```mermaid
graph TB
    subgraph "CLI & Interfaces"
        CLI[cli.py / cli_commands/]
        Web[web/api.py]
        Shell[shell_launcher.py -> LibreChat v0.8.9]
    end

    subgraph "Core Kernel (src/onecode/kernel/)"
        Policy[core_state_policy.py<br/>execution_state_policy.py]
        Runner[runner.py<br/>Orchestrator]
        ModelTypes[model_types.py<br/>model_plan_parser.py]
        Model[model_provider.py<br/>model_loop.py]
        Repair[model_repair_helpers.py<br/>model_repair_grading.py<br/>model_repair.py]
        TermTypes[terminal_types.py<br/>terminal_evidence.py<br/>terminal_actions.py]
        TermProj[terminal_read_projection.py<br/>terminal_prompt_projection.py]
        Term[terminal_loop.py<br/>Terminal Loop]
        Sched[terminal_scheduling.py<br/>Adaptive Budgets]
        Guard[path_guard.py<br/>Security]
        Check[checkpoint.py<br/>WAL & State]
        Exec[execution_tools.py<br/>Command Runner]
        Sand[sandbox.py<br/>Docker Isolation]
    end

    CLI --> Runner
    Web --> Runner
    Shell --> Web

    Runner --> Policy
    Runner --> Guard
    Runner --> Check
    Runner --> Model
    Runner --> Term

    ModelTypes --> Model
    Model --> Repair
    Repair --> Model
    TermTypes --> Term
    TermProj --> Term
    Term --> Sched
    Term --> Exec
    Model --> Exec
    Exec --> Sand
    Check --> Exec

    style Policy fill:#e1f5ff
    style Guard fill:#ffe1e1
    style Check fill:#e1ffe1
```

Both kernel rings are enforced as strictly acyclic DAGs by `tests/meta/test_architecture_dag.py`:
- **`model_*` DAG**: `model_config` / `model_shared` → `model_types` → `model_plan_parser` → `model_provider` → `model_runtime_context` / `model_guidance` / `model_planning` → `model_repair_helpers` → `model_repair_grading` → `model_repair` → `model_terminal` → `model_loop`
- **`terminal_*` DAG**: `terminal_tamper_guard` / `terminal_read_projection` → `terminal_prompt_projection` / `terminal_static_contracts` / `terminal_types` → `terminal_evidence` → `terminal_actions` → `terminal_loop`
- Every kernel module under `src/onecode/kernel/` is kept bounded below 1,800 lines.

## Additional Resources

- [CONTRIBUTING.md](../CONTRIBUTING.md) - Developer onboarding and testing tiers
- [SECURITY_ARCHITECTURE.md](SECURITY_ARCHITECTURE.md) - Six-layer security architecture
- [CLI_REFERENCE.md](CLI_REFERENCE.md) - Full CLI reference
- [INDEX.md](INDEX.md) - Documentation index

For interactive exploration:
```bash
onecode doctor                 # Run boundary and environment smoke checks
onecode math-audit             # Verify 64-state table invariants
onecode inspect --run-id <id>  # Inspect run evidence and state profile
```

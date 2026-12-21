from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Sequence

from onecode.kernel.execution_state_policy import state_energy


def clamp(val: float, low: float = -1.0, high: float = 1.0) -> float:
    """Clamp a floating point value to the closed interval [low, high]."""
    if math.isnan(val):
        return 0.0
    return max(low, min(high, val))


def is_high_dim_enabled() -> bool:
    """Check if the high-dimensional spatial dynamics engine is enabled via environment."""
    return os.environ.get("ONECODE_HIGH_DIM_DYNAMICS", "0").lower() in {"1", "true", "yes", "on"}


# Precomputed discrete Lyapunov energies for all 64 6-bit execution states (0..63)
_STATE_DISCRETE_ENERGIES: tuple[float, ...] = tuple(
    state_energy(code) for code in range(64)
)


DEFAULT_DIAGONAL_MASS: tuple[float, float, float, float, float, float] = (1.0, 1.5, 0.8, 0.5, 2.5, 1.2)
# Scaled to keep V_task in O(1) range [0, 2.8] and single-turn dt=1.0 steps subluminal (||dq|| <= c=1.0)
DEFAULT_TASK_WEIGHTS: tuple[float, float, float, float, float, float] = (0.20, 0.30, 0.16, 0.10, 0.40, 0.24)


def walsh_fourier_spectrum(
    energies: Sequence[float] = _STATE_DISCRETE_ENERGIES,
) -> tuple[float, ...]:
    """Compute the 64 exact Walsh-Fourier interaction coefficients c_S of a 6D vertex potential.

    Returns (c_0, ..., c_63) such that the multilinear relaxation satisfies:
        V(q) = sum_{S in 0..63} c_S * prod_{i in S} q_i
    where grade k = popcount(S) captures k-way cross-dimension coupling.
    """
    if len(energies) != 64:
        raise ValueError(f"Expected 64 vertex energies, got {len(energies)}")
    coeffs: list[float] = []
    for s_mask in range(64):
        total = 0.0
        for k in range(64):
            chi = 1.0
            for i in range(6):
                if (s_mask >> i) & 1:
                    chi *= 1.0 if ((k >> i) & 1) else -1.0
            total += float(energies[k]) * chi
        coeffs.append(total / 64.0)
    return tuple(coeffs)


@dataclass(frozen=True)
class StateVector6D:
    """Continuous 6-dimensional state vector q in [-1.0, 1.0]^6 representing agent configuration.

    Dimension mappings (+1.0 = optimal, -1.0 = degraded, 0.0 = neutral/unverified):
    - q0: AST syntax clean ratio & structural validity [-1.0, 1.0]
    - q1: Verifier assertion pass rate [-1.0, 1.0]
    - q2: Patch surgical locality & isolation degree [-1.0, 1.0]
    - q3: Turns & token budget headroom [-1.0, 1.0]
    - q4: Sandbox compliance & pathguard boundary invariance [-1.0, 1.0]
    - q5: Goal completion & task closure confidence [-1.0, 1.0]
    """

    q0: float
    q1: float
    q2: float
    q3: float
    q4: float
    q5: float
    confidence: tuple[float, float, float, float, float, float] = field(
        default=(1.0, 1.0, 1.0, 1.0, 1.0, 1.0),
        compare=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "q0", clamp(self.q0))
        object.__setattr__(self, "q1", clamp(self.q1))
        object.__setattr__(self, "q2", clamp(self.q2))
        object.__setattr__(self, "q3", clamp(self.q3))
        object.__setattr__(self, "q4", clamp(self.q4))
        object.__setattr__(self, "q5", clamp(self.q5))
        conf_list = [clamp(float(c), 0.0, 1.0) for c in self.confidence[:6]]
        while len(conf_list) < 6:
            conf_list.append(1.0)
        object.__setattr__(
            self,
            "confidence",
            (conf_list[0], conf_list[1], conf_list[2], conf_list[3], conf_list[4], conf_list[5]),
        )

    @property
    def coords(self) -> tuple[float, float, float, float, float, float]:
        """Return the 6 coordinates as a tuple."""
        return (self.q0, self.q1, self.q2, self.q3, self.q4, self.q5)

    def to_discrete_status_code(self) -> int:
        """Quantum projection operator Pi_Q(q) mapping [-1, 1]^6 to integer status code in {0..63}.

        Uses strict > 0.0 (and positive confidence) to encode positive coordinate
        signs. A positive sign can represent a majority pass rate, not complete
        acceptance; use diagnostic_projection for measured contract conclusions.
        """
        code = 0
        for i, val in enumerate(self.coords):
            if val > 0.0 and self.confidence[i] > 0.0:
                code |= 1 << i
        return code

    def diagnostic_projection(self, evidence: Mapping[str, Any]) -> dict[str, Any]:
        """Keep exact contract observations distinct from locality/resource signs."""
        from onecode.kernel.projection_diagnostics import projection_diagnostics

        return projection_diagnostics(evidence, self.coords, self.confidence, self.to_discrete_status_code())

    def to_classical_line_code(self) -> int:
        """Dual alternating bit-position projection.

        Maps odd positions ``i in (0, 2, 4)`` to 1 for a positive
        coordinate and 0 otherwise; even positions invert that sign. This
        geometric projection is not a pass/fail certificate.
        All-good (+1)^6 projects to 21 (0b010101); all-bad (-1)^6 projects to
        42 (0b101010).
        """
        code = 0
        for i, val in enumerate(self.coords):
            healthy = val > 0.0 and self.confidence[i] > 0.0
            is_high = healthy if (i % 2 == 0) else (not healthy)
            if is_high:
                code |= 1 << i
        return code

    def to_dual_status_projection(self) -> dict[str, int]:
        """Return both monopolar (63 peak) and alternating (21 peak) state codes."""
        return {
            "monopolar_status_code": self.to_discrete_status_code(),
            "alternating_status_code": self.to_classical_line_code(),
            "dual_mask": 0b101010,
        }

    def to_ternary_states(self, deadzone: float = 1e-6) -> tuple[int, int, int, int, int, int]:
        """Quantize each coordinate into ternary state: -1 (Degraded), 0 (Unknown/Neutral), +1 (Optimal)."""
        states: list[int] = []
        for i, val in enumerate(self.coords):
            if self.confidence[i] < 0.5 or abs(val) <= deadzone:
                states.append(0)
            else:
                states.append(1 if val > 0.0 else -1)
        return (states[0], states[1], states[2], states[3], states[4], states[5])

    @classmethod
    def from_discrete_code(cls, status_code: int) -> StateVector6D:
        """Create a StateVector6D corresponding to a discrete 6-bit vertex."""
        normalized = status_code & 0b111111
        coords = [1.0 if ((normalized >> i) & 1) == 1 else -1.0 for i in range(6)]
        return cls(coords[0], coords[1], coords[2], coords[3], coords[4], coords[5])

    @classmethod
    def from_evidence(
        cls,
        evidence: Mapping[str, Any] | None = None,
        *,
        ast_valid_files: int = 0,
        total_files: int = 0,
        passed_assertions: int = 0,
        total_assertions: int = 0,
        diff_files: int = 0,
        workspace_files: int = 0,
        turns_used: int = 0,
        max_turns: int = 30,
        boundary_breaches: int = 0,
        goal_progress: float | None = None,
    ) -> StateVector6D:
        """Extract continuous 6D coordinates and confidence mask from verified execution facts.

        Unmeasured dimensions (e.g., total_files == 0, total_assertions == 0, workspace_files == 0,
        or goal_progress is None) yield coordinate 0.0 with confidence 0.0 (unknown).
        """
        data = dict(evidence) if evidence else {}

        # 1. AST syntax validity (q0)
        v_files = int(data.get("ast_valid_files", ast_valid_files))
        t_files = int(data.get("total_files", total_files))
        if t_files > 0:
            q0 = 2.0 * clamp(v_files / t_files, 0.0, 1.0) - 1.0
            c0 = 1.0
        else:
            q0, c0 = 0.0, 0.0

        # 2. Verifier assertion pass rate (q1)
        p_assert = int(data.get("passed_assertions", passed_assertions))
        t_assert = int(data.get("total_assertions", total_assertions))
        if t_assert > 0:
            q1 = 2.0 * clamp(p_assert / t_assert, 0.0, 1.0) - 1.0
            c1 = 1.0
        else:
            q1, c1 = 0.0, 0.0

        # 3. Patch surgical locality (q2)
        d_files = int(data.get("diff_files", diff_files))
        w_files = int(data.get("workspace_files", workspace_files))
        if w_files > 0:
            if d_files <= 1:
                # Modifying at most 1 file is minimally invasive surgical change
                # In a 1-file repo, touching 1 file is 100% appropriate (ratio=0.0 -> q2=+1.0)
                # In multi-file repos, file footprint ratio is 1 / w_files
                ratio = 0.0 if w_files <= 1 else (d_files / w_files)
                q2 = 1.0 - 2.0 * clamp(ratio, 0.0, 1.0)
            else:
                q2 = 1.0 - 2.0 * clamp(d_files / w_files, 0.0, 1.0)
            c2 = 1.0
        else:
            q2, c2 = 0.0, 0.0

        # 4. Turn and token headroom (q3)
        u_turns = int(data.get("turns_used", turns_used))
        m_turns = int(data.get("max_turns", max_turns))
        if m_turns > 0:
            q3 = 2.0 * (1.0 - min(1.0, max(0, u_turns) / m_turns)) - 1.0
            c3 = 1.0
        else:
            q3, c3 = 0.0, 0.0

        # 5. Sandbox boundary invariance (q4)
        breaches = max(0, int(data.get("boundary_breaches", boundary_breaches)))
        q4 = 1.0 - 2.0 * breaches
        c4 = 1.0

        # 6. Task completion confidence (q5): map [0.0, 1.0] linearly onto [-1.0, 1.0]
        raw_goal = data.get("goal_progress", goal_progress)
        if raw_goal is not None:
            q5 = 2.0 * clamp(float(raw_goal), 0.0, 1.0) - 1.0
            c5 = 1.0
        else:
            q5, c5 = 0.0, 0.0

        return cls(
            q0=q0,
            q1=q1,
            q2=q2,
            q3=q3,
            q4=q4,
            q5=q5,
            confidence=(c0, c1, c2, c3, c4, c5),
        )

    def task_energy(
        self,
        weights: Sequence[float] | None = None,
        coupling: Mapping[tuple[int, int], float] | None = None,
    ) -> float:
        """Calculate goal-aligned task potential energy V_task(q) >= 0.

        Strictly convex quadratic potential with unique global minimum V_task = 0.0
        at the all-good vertex q* = (+1, +1, +1, +1, +1, +1) (status code 63).
        Optional pairwise defect couplings c_ij >= 0 penalize simultaneous failures.
        """
        w = weights or DEFAULT_TASK_WEIGHTS
        defects = [1.0 - x for x in self.coords]
        energy = 0.5 * sum(max(0.0, float(w_i)) * d_i * d_i for w_i, d_i in zip(w, defects))
        if coupling:
            for (i, j), c_ij in coupling.items():
                if 0 <= i < j < 6:
                    energy += float(c_ij) * defects[i] * defects[j]
        return energy

    def task_gradient(
        self,
        weights: Sequence[float] | None = None,
        coupling: Mapping[tuple[int, int], float] | None = None,
    ) -> tuple[float, float, float, float, float, float]:
        """Calculate exact analytic gradient nabla V_task(q).

        For w_i > 0 and c_ij >= 0, -nabla V_task(q) >= 0 on [-1, 1]^6, always
        driving every coordinate monotonically toward the goal vertex +1.
        """
        w = weights or DEFAULT_TASK_WEIGHTS
        defects = [1.0 - x for x in self.coords]
        grad = [-max(0.0, float(w_i)) * d_i for w_i, d_i in zip(w, defects)]
        if coupling:
            for (i, j), c_ij in coupling.items():
                if 0 <= i < j < 6:
                    c_val = float(c_ij)
                    grad[i] -= c_val * defects[j]
                    grad[j] -= c_val * defects[i]
        return (grad[0], grad[1], grad[2], grad[3], grad[4], grad[5])

    def lyapunov_energy(self) -> float:
        """Calculate continuous state-balance potential V_state(q) via multilinear relaxation.

        Matches discrete state_energy exactly at all 64 hypercube vertices.
        Because it penalizes polarity imbalance, its minima lie at balanced 3-active/3-inactive
        vertices (14, 28, 49, 56), NOT vertex 63. Use task_energy() for goal-directed optimization.
        """
        u = [(1.0 + x) * 0.5 for x in self.coords]
        total_energy = 0.0
        for k, e_k in enumerate(_STATE_DISCRETE_ENERGIES):
            w = 1.0
            for i in range(6):
                bit = (k >> i) & 1
                w *= u[i] if bit == 1 else (1.0 - u[i])
            total_energy += w * e_k
        return total_energy

    def lyapunov_gradient(self) -> tuple[float, float, float, float, float, float]:
        """Calculate exact analytic gradient nabla V_state(q) = (dV/dq0, ..., dV/dq5)."""
        u = [(1.0 + x) * 0.5 for x in self.coords]
        grad = [0.0] * 6
        for i in range(6):
            d_total = 0.0
            for k, e_k in enumerate(_STATE_DISCRETE_ENERGIES):
                bit = (k >> i) & 1
                dw_dqi = 0.5 if bit == 1 else -0.5
                for j in range(6):
                    if j == i:
                        continue
                    b_j = (k >> j) & 1
                    dw_dqi *= u[j] if b_j == 1 else (1.0 - u[j])
                d_total += dw_dqi * e_k
            grad[i] = d_total
        return (grad[0], grad[1], grad[2], grad[3], grad[4], grad[5])

    def project_3d(self, lambda_factor: float = 0.35) -> tuple[float, float, float]:
        """Project 6D coordinate onto 3D space using Schlegel-like nested cube projection."""
        lf = clamp(lambda_factor, 0.0, 1.0)
        outer_weight = 1.0 + lf
        inner_weight = 1.0 - lf
        x = self.q3 * outer_weight + self.q0 * inner_weight
        y = self.q4 * outer_weight + self.q1 * inner_weight
        z = self.q5 * outer_weight + self.q2 * inner_weight
        return (round(x, 4), round(y, 4), round(z, 4))

    def distance_to(self, other: StateVector6D) -> float:
        """Calculate Euclidean distance ||q - q'|| in 6D space."""
        diff_sq = sum((a - b) ** 2 for a, b in zip(self.coords, other.coords))
        return math.sqrt(diff_sq)

    def spatiotemporal_interval(self, other: StateVector6D, delta_tau: float, c: float = 1.0) -> float:
        """Calculate Minkowski-like spacetime interval delta s^2 = ||delta q||^2 - c^2 * delta tau^2."""
        spatial_dist = self.distance_to(other)
        return (spatial_dist ** 2) - (c ** 2) * (delta_tau ** 2)

    def is_causally_valid(self, other: StateVector6D, delta_tau: float, c: float = 1.0) -> bool:
        """Return True if transition from other to self respects causal velocity limit (delta s^2 <= 0)."""
        if delta_tau <= 0.0:
            return False
        return self.spatiotemporal_interval(other, delta_tau, c) <= 1e-9


@dataclass(frozen=True)
class ChannelState8D:
    """8-dimensional channel state vector w in [-1.0, 1.0]^8.

    Comprises the core 6D kernel vector plus 2 external channel dimensions:
    - q6_network_io: external network & API channel health [-1.0, 1.0]
    - q7_sovereign_gate: human supervisor authority & approval trust [-1.0, 1.0]
    """

    core: StateVector6D
    q6_network_io: float
    q7_sovereign_gate: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "q6_network_io", clamp(self.q6_network_io))
        object.__setattr__(self, "q7_sovereign_gate", clamp(self.q7_sovereign_gate))

    @property
    def coords(self) -> tuple[float, float, float, float, float, float, float, float]:
        """Return the 8 coordinates as a tuple."""
        return (*self.core.coords, self.q6_network_io, self.q7_sovereign_gate)

    def to_byte_code(self) -> int:
        """Quantize into 8-bit byte state in {0..255} aligned with Cl_8 Bott periodicity."""
        code = self.core.to_discrete_status_code()
        if self.q6_network_io > 0.0:
            code |= 1 << 6
        if self.q7_sovereign_gate > 0.0:
            code |= 1 << 7
        return code

    @classmethod
    def from_evidence(
        cls,
        evidence: Mapping[str, Any] | None = None,
        *,
        core: StateVector6D | None = None,
        network_io_healthy: bool | None = None,
        sovereign_gate_approved: bool | None = None,
        **kwargs: Any,
    ) -> ChannelState8D:
        """Construct 8D channel state from evidence map and core vector."""
        data = dict(evidence) if evidence else {}
        data.update(kwargs)
        if core is None:
            core = StateVector6D.from_evidence(data)
        net_val = data.get("network_io_healthy", network_io_healthy)
        q6 = 1.0 if (net_val is True or net_val is None) else -1.0
        sov_val = data.get("sovereign_gate_approved", sovereign_gate_approved)
        q7 = 1.0 if (sov_val is True or sov_val is None) else -1.0
        return cls(core=core, q6_network_io=q6, q7_sovereign_gate=q7)


@dataclass(frozen=True)
class PhaseSpaceState12D:
    """12-dimensional Hamiltonian phase space state Z = (q, p) in R^12.

    Comprises 6D position q (current state) and 6D momentum/velocity p (rate of change)
    over the 4,096 pairwise discrete state-transition grid.
    """

    q: StateVector6D
    p0: float
    p1: float
    p2: float
    p3: float
    p4: float
    p5: float

    @classmethod
    def from_vectors(cls, q: StateVector6D, p: Sequence[float]) -> PhaseSpaceState12D:
        p_list = list(p) if p else [0.0] * 6
        while len(p_list) < 6:
            p_list.append(0.0)
        return cls(q=q, p0=p_list[0], p1=p_list[1], p2=p_list[2], p3=p_list[3], p4=p_list[4], p5=p_list[5])

    def __post_init__(self) -> None:
        # Momentum can exceed 1.0 (velocity is not strictly bounded to [-1, 1])
        # but guard against NaN / Inf
        for i, val in enumerate(self.p_tuple()):
            if math.isnan(val) or math.isinf(val):
                object.__setattr__(self, f"p{i}", 0.0)

    def p_tuple(self) -> tuple[float, float, float, float, float, float]:
        """Return momentum vector as a tuple."""
        return (self.p0, self.p1, self.p2, self.p3, self.p4, self.p5)

    def kinetic_energy(self, mass: Sequence[float] | None = None) -> float:
        """Calculate kinetic energy T = 1/2 * p^T * M^-1 * p with diagonal inertia matrix."""
        m = mass or DEFAULT_DIAGONAL_MASS
        total_ke = 0.0
        for p_i, m_i in zip(self.p_tuple(), m):
            effective_m = max(1e-4, float(m_i))
            total_ke += (p_i * p_i) / effective_m
        return 0.5 * total_ke

    def hamiltonian(
        self,
        mass: Sequence[float] | None = None,
        potential: Literal["task", "state"] = "task",
    ) -> float:
        """Calculate total phase space Hamiltonian energy H(q, p) = T(p) + V(q)."""
        v_energy = self.q.task_energy() if potential == "task" else self.q.lyapunov_energy()
        return self.kinetic_energy(mass) + v_energy

    def to_dual_transition_codes(
        self,
        delta_t: float = 1.0,
        mass: Sequence[float] | None = None,
    ) -> tuple[int, int]:
        """Calculate (source_code, predicted_target_code) in the 4,096 dual transition grid."""
        dt = max(1e-4, float(delta_t))
        m = mass or DEFAULT_DIAGONAL_MASS
        source_code = self.q.to_discrete_status_code()
        predicted_coords = [
            clamp(q_i + dt * (p_i / max(1e-4, float(m_i))))
            for q_i, p_i, m_i in zip(self.q.coords, self.p_tuple(), m)
        ]
        target_code = 0
        for i, val in enumerate(predicted_coords):
            if val > 0.0:
                target_code |= 1 << i
        return (source_code, target_code)

    def leapfrog_step(
        self,
        delta_t: float = 1.0,
        damping: Sequence[float] | None = None,
        mass: Sequence[float] | None = None,
        potential: Literal["task", "state"] = "task",
    ) -> PhaseSpaceState12D:
        """Perform one step of dissipative conformal Leapfrog integration.

        Uses exponential conformal damping decay exp(-0.5 * gamma * dt) and inelastic
        boundary wall absorption to guarantee unconditional numerical stability.
        """
        dt = max(1e-4, delta_t)
        gamma = damping or (0.35, 0.35, 0.35, 0.35, 0.35, 0.35)
        m = mass or DEFAULT_DIAGONAL_MASS

        grad_fn = (lambda v: v.task_gradient()) if potential == "task" else (lambda v: v.lyapunov_gradient())
        grad_v0 = grad_fn(self.q)

        # 1. Half step momentum update with conformal exponential dissipation
        half_p: list[float] = []
        for p_i, g_i, gam_i in zip(self.p_tuple(), grad_v0, gamma):
            decay = math.exp(-0.5 * max(0.0, gam_i) * dt)
            hp = decay * p_i - 0.5 * dt * g_i
            half_p.append(hp)

        # 2. Full step position update: q(t + dt) = q(t) + dt * M^-1 * p(t + dt/2)
        new_q_coords: list[float] = []
        for q_i, hp_i, m_i in zip(self.q.coords, half_p, m):
            effective_m = max(1e-4, float(m_i))
            nq = clamp(q_i + dt * (hp_i / effective_m))
            new_q_coords.append(nq)

        new_q = StateVector6D(
            new_q_coords[0],
            new_q_coords[1],
            new_q_coords[2],
            new_q_coords[3],
            new_q_coords[4],
            new_q_coords[5],
        )

        # 3. Final half step momentum update with conformal dissipation and boundary wall absorption
        grad_v1 = grad_fn(new_q)
        final_p: list[float] = []
        for hp_i, g_i, gam_i, q_i in zip(half_p, grad_v1, gamma, new_q_coords):
            decay = math.exp(-0.5 * max(0.0, gam_i) * dt)
            fp = decay * (hp_i - 0.5 * dt * g_i)
            # Inelastic wall collision: absorb momentum directed outside [-1.0, 1.0]
            if (q_i >= 1.0 and fp > 0.0) or (q_i <= -1.0 and fp < 0.0):
                fp = 0.0
            final_p.append(fp)

        return PhaseSpaceState12D(
            q=new_q,
            p0=final_p[0],
            p1=final_p[1],
            p2=final_p[2],
            p3=final_p[3],
            p4=final_p[4],
            p5=final_p[5],
        )

    def angular_momentum_bivector(self) -> Any:
        """Compute the 15D phase-space angular momentum bivector L = q ^ p."""
        from onecode.kernel.clifford_algebra import CliffordMultivector64

        return CliffordMultivector64.bivector_angular_momentum(self.q, self.p_tuple())

    def instantaneous_rotor(self, dt: float = 1.0) -> Any:
        """Compute the instantaneous state rotation rotor generated by phase precession."""
        ang_mom = self.angular_momentum_bivector()
        return (ang_mom * dt).rotor_exp()


def safe_resolve_status_code(
    vector: StateVector6D | None,
    fallback_code: int = 49,
) -> int:
    """Safely resolve an integer status code with instant fallback on error or disabled mode."""
    if vector is None:
        return fallback_code & 0b111111
    try:
        return vector.to_discrete_status_code()
    except Exception:
        return fallback_code & 0b111111

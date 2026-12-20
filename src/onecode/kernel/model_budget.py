"""Shared model request limits; reservations include prompt bytes and output caps."""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field
import hashlib
import json
import math
import time
from typing import Any, Callable, Iterator, TypeVar


def _exceeded(detail: str) -> None:
    from onecode.kernel.model_provider import ModelResourceBudgetExceeded

    raise ModelResourceBudgetExceeded(detail)


def model_request_body_bound(body: dict[str, Any]) -> int:
    """Shared conservative budget metric, not tokenizer counts or encoded wire bytes."""
    return len(json.dumps(body, ensure_ascii=False).encode('utf-8'))


@dataclass(frozen=True)
class ModelRequestPlan:
    """A pure conservative admission plan; only before_request commits a wire attempt."""

    prepared_body: dict[str, Any]
    timeout_seconds: float
    prompt_token_bound: int
    output_token_bound: int
    minimum_output_tokens: int
    max_prompt_bytes: int | None
    remaining_tokens: int | None
    remaining_cost_usd: float | None
    reserve_cost_usd: float


@dataclass
class ModelRuntimeBudget:
    max_total_tokens: int | None = None
    max_cost_usd: float | None = None
    max_wallclock_seconds: float | None = None
    max_requests: int = 128
    max_attempts_per_turn: int = 3
    input_cost_per_million: float | None = None
    output_cost_per_million: float | None = None
    minimum_output_tokens: int = 256
    requests: int = field(default=0, init=False)
    total_tokens: int = field(default=0, init=False)
    cost_usd: float = field(default=0.0, init=False)
    usage_unresolved: bool = field(default=False, init=False)
    started_at: float = field(default_factory=lambda: time.monotonic(), init=False)
    _reservation: tuple[int, float] | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        for name in ('max_total_tokens', 'max_requests', 'max_attempts_per_turn', 'minimum_output_tokens'):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f'{name} must be a positive integer')
        for name in ('max_cost_usd', 'max_wallclock_seconds', 'input_cost_per_million', 'output_cost_per_million'):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                      or not math.isfinite(value) or value <= 0):
                raise ValueError(f'{name} must be positive and finite')
        if self.max_cost_usd is not None and (self.input_cost_per_million is None or self.output_cost_per_million is None):
            raise ValueError('cost budgets require input and output prices per million tokens')

    def check(self) -> None:
        """Authorize a new request; an exactly exhausted budget admits no more work."""
        self.check_processing()
        if self.max_total_tokens is not None and self.total_tokens >= self.max_total_tokens:
            _exceeded('model token budget exhausted')
        if self.max_cost_usd is not None and self.cost_usd >= self.max_cost_usd:
            _exceeded('model cost budget exhausted')
        if self.requests >= self.max_requests:
            _exceeded('model request budget exhausted')
        turn = _TURN.get()
        if turn is not None and turn[0] >= self.max_attempts_per_turn:
            _exceeded('model wire-attempt budget exhausted for this turn')

    def check_processing(self) -> None:
        """Allow a paid response at the exact cap, retaining deadline and excess checks."""
        if self.max_wallclock_seconds is not None and time.monotonic() - self.started_at >= self.max_wallclock_seconds:
            _exceeded('model wallclock budget exhausted')
        if self.usage_unresolved and (self.max_total_tokens is not None or self.max_cost_usd is not None):
            _exceeded('model usage unavailable; resource budget cannot authorize another request')
        if self.max_total_tokens is not None and self.total_tokens > self.max_total_tokens:
            _exceeded('model token budget exceeded')
        if self.max_cost_usd is not None and self.cost_usd > self.max_cost_usd:
            _exceeded('model cost budget exceeded')

    def plan_request(self, body: dict[str, Any], timeout: float) -> ModelRequestPlan:
        """Plan without dispatch, mutation, or a learned bytes/token admission claim."""
        self.check()
        prepared = dict(body)
        cap_key = next((key for key in ('max_output_tokens', 'max_completion_tokens', 'max_tokens') if key in body),
                       'max_output_tokens' if 'input' in body else 'max_tokens')
        prompt_bound = model_request_body_bound(body)
        output_bound = int(body.get(cap_key) or 4096)
        minimum_output = min(self.minimum_output_tokens, output_bound)
        remaining_tokens = None if self.max_total_tokens is None else self.max_total_tokens - self.total_tokens
        remaining_cost = None if self.max_cost_usd is None else self.max_cost_usd - self.cost_usd
        max_prompt_bytes: int | None = None
        for _ in range(3):
            prompt_limits = []
            if self.max_total_tokens is not None:
                assert remaining_tokens is not None
                prompt_limits.append(remaining_tokens - minimum_output)
                output_bound = min(output_bound, remaining_tokens - prompt_bound)
            if self.max_cost_usd is not None:
                assert remaining_cost is not None
                assert self.input_cost_per_million is not None and self.output_cost_per_million is not None
                input_rate, output_rate = float(self.input_cost_per_million), float(self.output_cost_per_million)
                prompt_limits.append(math.floor((remaining_cost * 1_000_000 - minimum_output * output_rate) / input_rate))
                output_bound = min(output_bound, math.floor((remaining_cost * 1_000_000 - prompt_bound * input_rate) / output_rate))
            max_prompt_bytes = max(0, min(prompt_limits)) if prompt_limits else None
            if output_bound < max(1, minimum_output):
                from onecode.kernel.model_provider import ModelRequestAdmissionError

                raise ModelRequestAdmissionError('model budget cannot reserve prompt and useful output before dispatch',
                    planning_facts={'prompt_token_bound': prompt_bound, 'output_token_bound': max(0, output_bound),
                                    'minimum_output_tokens': minimum_output, 'max_prompt_bytes': max_prompt_bytes,
                                    'remaining_tokens': remaining_tokens, 'remaining_cost_usd': remaining_cost})
            if self.max_total_tokens is not None or self.max_cost_usd is not None:
                prepared[cap_key] = output_bound
                re_prompt_bound = model_request_body_bound(prepared)
                if re_prompt_bound > prompt_bound:
                    prompt_bound = re_prompt_bound
                    continue
                if cap_key not in body:
                    prompt_bound = re_prompt_bound
            break
        reserve_cost = (prompt_bound * float(self.input_cost_per_million or 0)
                        + output_bound * float(self.output_cost_per_million or 0)) / 1_000_000
        if self.max_wallclock_seconds is not None:
            remaining = self.started_at + self.max_wallclock_seconds - time.monotonic()
            if remaining <= 0:
                _exceeded('model wallclock budget exhausted before dispatch')
            timeout = min(timeout, remaining)
        return ModelRequestPlan(prepared, timeout, prompt_bound, output_bound, minimum_output,
                                max_prompt_bytes, remaining_tokens, remaining_cost, reserve_cost)

    def before_frozen_request(
        self,
        body: dict[str, Any],
        timeout: float,
        *,
        frozen_wire_bytes: bytes,
        expected_body_sha256: str | None = None,
    ) -> tuple[dict[str, Any], float, bytes]:
        """Authorize previously frozen wire bytes without re-encoding or silent mutation."""
        from onecode.kernel.model_provider import ModelRequestAdmissionError

        if not isinstance(frozen_wire_bytes, bytes):
            raise TypeError('frozen_wire_bytes must be bytes')
        if expected_body_sha256 is not None and hashlib.sha256(frozen_wire_bytes).hexdigest() != expected_body_sha256:
            raise ModelRequestAdmissionError(
                'frozen wire body digest mismatch before dispatch',
                planning_facts={'admission_reason': 'frozen_wire_digest_mismatch'},
            )
        try:
            decoded = json.loads(frozen_wire_bytes.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ModelRequestAdmissionError(
                'frozen wire body is not valid JSON before dispatch',
                planning_facts={'admission_reason': 'frozen_wire_invalid_json'},
            ) from exc
        if not isinstance(decoded, dict) or decoded != body:
            raise ModelRequestAdmissionError(
                'frozen wire body mutated before dispatch',
                planning_facts={'admission_reason': 'frozen_wire_body_mutated'},
            )
        try:
            plan = self.plan_request(decoded, timeout)
        except ModelRequestAdmissionError as exc:
            raise ModelRequestAdmissionError(
                'budget state drifted after request planning',
                planning_facts={
                    **dict(exc.planning_facts),
                    'admission_reason': 'frozen_wire_body_drift',
                },
            ) from exc
        if plan.prepared_body != decoded:
            cap_key = next(
                (key for key in ('max_output_tokens', 'max_completion_tokens', 'max_tokens') if key in decoded),
                'max_output_tokens' if 'input' in decoded else 'max_tokens',
            )
            raise ModelRequestAdmissionError(
                'budget state drifted after request planning',
                planning_facts={
                    'admission_reason': 'frozen_wire_body_drift',
                    'planned_output_cap': decoded.get(cap_key),
                    'admitted_output_cap': plan.output_token_bound,
                },
            )
        self._reservation = (plan.prompt_token_bound + plan.output_token_bound, plan.reserve_cost_usd)
        self.requests += 1
        turn = _TURN.get()
        if turn is not None:
            turn[0] += 1
        return plan.prepared_body, plan.timeout_seconds, frozen_wire_bytes

    def before_request(self, body: dict[str, Any], timeout: float) -> tuple[dict[str, Any], float]:
        plan = self.plan_request(body, timeout)
        self._reservation = (plan.prompt_token_bound + plan.output_token_bound, plan.reserve_cost_usd)
        self.requests += 1
        turn = _TURN.get()
        if turn is not None:
            turn[0] += 1
        return plan.prepared_body, plan.timeout_seconds

    def after_response(self, payload: dict[str, Any]) -> None:
        raw_usage = payload.get('usage')
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        reported = bool(usage) and payload.get('_usage_estimated') is not True
        total = usage.get('total_tokens') if reported else None
        if reported:
            incoming, outgoing = usage.get('input_tokens', usage.get('prompt_tokens')), usage.get('output_tokens', usage.get('completion_tokens'))
            if type(incoming) is int and type(outgoing) is int and incoming >= 0 and outgoing >= 0:
                components = incoming + outgoing
                if type(total) is int and total >= 0:
                    self.usage_unresolved = self.usage_unresolved or total != components
                    total = max(total, components)
                else:
                    total = components
        if type(total) is not int or total < 0:
            self.request_failed()
            return
        self.total_tokens += total
        cost = next((usage.get(key) for key in ('cost_usd', 'total_cost', 'cost') if usage.get(key) is not None), None)
        if isinstance(cost, (float, int)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
            self.cost_usd += float(cost)
        elif self.max_cost_usd is not None:
            incoming, outgoing = usage.get('input_tokens', usage.get('prompt_tokens')), usage.get('output_tokens', usage.get('completion_tokens'))
            if type(incoming) is int and type(outgoing) is int and incoming >= 0 and outgoing >= 0:
                self.cost_usd += (incoming * float(self.input_cost_per_million or 0) + outgoing * float(self.output_cost_per_million or 0)) / 1_000_000
            else:
                self.usage_unresolved = True
        self._reservation = None
        self.check_processing()

    def request_failed(self) -> None:
        if self._reservation is not None:
            self.total_tokens += self._reservation[0]
            self.cost_usd += self._reservation[1]
            self._reservation = None
            self.usage_unresolved = True

    def snapshot(self) -> dict[str, Any]:
        return {'requests': self.requests, 'total_tokens': self.total_tokens, 'cost_usd': self.cost_usd,
                'usage_unresolved': self.usage_unresolved, 'elapsed_seconds': time.monotonic() - self.started_at,
                'max_requests': self.max_requests, 'max_total_tokens': self.max_total_tokens,
                'max_cost_usd': self.max_cost_usd, 'max_wallclock_seconds': self.max_wallclock_seconds,
                'remaining_tokens': None if self.max_total_tokens is None else max(0, self.max_total_tokens - self.total_tokens),
                'remaining_cost_usd': None if self.max_cost_usd is None else max(0.0, self.max_cost_usd - self.cost_usd),
                'minimum_output_tokens': self.minimum_output_tokens}


_ACTIVE: contextvars.ContextVar[ModelRuntimeBudget | None] = contextvars.ContextVar('model_runtime_budget', default=None)
_TURN: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar('model_turn_wire_attempts', default=None)


def current_model_budget() -> ModelRuntimeBudget | None:
    return _ACTIVE.get()


_T = TypeVar('_T')


def budget_provider_call(provider: Any, prompt: str, invoke: Callable[[], _T]) -> _T:
    """Account custom providers once; built-in wire transports account each attempt."""
    budget = current_model_budget()
    if budget is None or getattr(provider, 'manages_model_budget', False) is True:
        return invoke()
    if any(value is not None for value in (budget.max_total_tokens, budget.max_cost_usd, budget.max_wallclock_seconds)):
        _exceeded('custom provider lacks a controlled transport for hard token/cost/time limits')
    budget.before_request({'messages': [{'role': 'user', 'content': prompt}]}, 60)
    try:
        response = invoke()
    except Exception:
        budget.request_failed()
        raise
    budget.after_response({'usage': getattr(provider, 'last_usage', None)})
    return response


@contextmanager
def model_budget_scope(runtime_budget: ModelRuntimeBudget | None = None, *, default_requests: int = 128) -> Iterator[ModelRuntimeBudget]:
    current = _ACTIVE.get()
    if current is not None:
        if runtime_budget is not None and runtime_budget is not current:
            raise ValueError('nested model budgets must share the same object')
        yield current
        return
    budget = runtime_budget or ModelRuntimeBudget(max_requests=default_requests)
    token = _ACTIVE.set(budget)
    try:
        yield budget
    finally:
        _ACTIVE.reset(token)


use_model_budget = model_budget_scope


@contextmanager
def begin_model_turn() -> Iterator[None]:
    if _TURN.get() is not None:
        yield
        return
    token = _TURN.set([0])
    try:
        yield
    finally:
        _TURN.reset(token)

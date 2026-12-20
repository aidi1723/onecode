"""Bounded, pre-dispatch capacity planning against a complete provider request."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
from typing import Any, Callable

from onecode.kernel.model_budget import ModelRequestPlan, current_model_budget
from onecode.kernel.model_provider import ModelRequestAdmissionError, PreparedModelRequest
from onecode.kernel.terminal_view_plan import PreparedTurn, ViewPlan


@dataclass(frozen=True)
class PlannedTerminalView:
    view_plan: ViewPlan
    prepared_turn: PreparedTurn | None
    _budget_plan: ModelRequestPlan | None
    search_attempts: int
    output_cap_checks: int

    @property
    def prompt(self) -> str:
        return self.view_plan.serialize()

    @property
    def read_capacity(self) -> int:
        return self.view_plan.read_capacity

    @property
    def compact_auxiliary(self) -> bool:
        return self.view_plan.stage != 'full'

    @property
    def stage(self) -> str:
        return self.view_plan.stage

    @property
    def planning_attempts(self) -> int:
        return self.search_attempts + self.output_cap_checks

    @property
    def prepared_request(self) -> PreparedModelRequest | None:
        return self.prepared_turn.as_model_request() if self.prepared_turn is not None else None

    @property
    def budget_plan(self) -> ModelRequestPlan | None:
        if self._budget_plan is None:
            return None
        return replace(self._budget_plan, prepared_body=json.loads(json.dumps(self._budget_plan.prepared_body)))


def _frozen_prompt_preparer(provider: Any) -> Callable[[str], PreparedModelRequest | None]:
    """Capture provider packaging once and bind only its exact user prompt leaf."""
    prepare = (getattr(provider, 'prepare_complete_request', None)
               if getattr(provider, 'supports_request_planning', False) is True else None)
    template: tuple[PreparedModelRequest, bytes] | None = None
    preparation_checked = False

    def prepared(prompt: str) -> PreparedModelRequest | None:
        """Freeze transport fields once; replace only the bound user text leaf."""
        nonlocal template, preparation_checked
        if not preparation_checked:
            first = prepare(prompt) if callable(prepare) else None
            preparation_checked = True
            if first is not None:
                if not isinstance(first, PreparedModelRequest):
                    raise TypeError('prepare_complete_request must return PreparedModelRequest or None')
                if first.prompt != prompt:
                    raise ValueError('provider preparation changed its input prompt')
                template = first, json.dumps(first.body).encode('utf-8')
        if template is None:
            return None
        first, raw_body = template
        body = json.loads(raw_body)
        matches = 0
        for message in body.get('messages', ()):
            if message.get('role') == 'user' and message.get('content') == first.prompt:
                message['content'] = prompt
                matches += 1
        for message in body.get('input', ()):
            if not isinstance(message, dict) or message.get('role') != 'user':
                continue
            for content in message.get('content', ()):
                if content.get('type') == 'input_text' and content.get('text') == first.prompt:
                    content['text'] = prompt
                    matches += 1
        if matches != 1:
            raise ValueError('prepared body requires exactly one bound user prompt')
        return PreparedModelRequest(prompt, first.endpoint, body, first.timeout_seconds)

    return prepared


def plan_terminal_view(
    provider: Any, render_view: Callable[[int, bool, str], ViewPlan], *,
    focus_capacity: int, minimum_focus_capacity: int, max_read_capacity: int = 15500,
    max_planning_attempts: int = 18,
) -> PlannedTerminalView:
    """Plan a pure monotonic prefix view through the finite Context-L0..L3 ladder.

    The callback must keep its snapshot and non-source byte cost fixed within a
    stage. Source rows form a monotonic complete-line prefix. The search limit
    bounds distinct view candidates; each may need one fixed-width output-cap
    correction, counted separately. No candidate dispatches or reserves usage.
    Existing arbitrary string renderers use ``plan_terminal_request`` instead.
    """
    if any(type(value) is not int or value < 0 for value in
           (focus_capacity, minimum_focus_capacity, max_read_capacity)):
        raise ValueError('source capacities must be nonnegative integers')
    if minimum_focus_capacity > focus_capacity:
        raise ValueError('minimum focus capacity cannot exceed full focus capacity')
    if type(max_planning_attempts) is not int or max_planning_attempts < 6:
        raise ValueError('layered planning needs at least six bounded candidates')
    budget = current_model_budget()
    searches = corrections = 0
    last_error: ModelRequestAdmissionError | None = None
    prepared = _frozen_prompt_preparer(provider)

    def candidate(capacity: int, auxiliary: bool, stage: str, *, target: bool) -> PlannedTerminalView:
        nonlocal searches, corrections, last_error
        if searches >= max_planning_attempts:
            raise ModelRequestAdmissionError('bounded view planning exhausted', planning_facts={
                'admission_reason': 'view_search_exhausted', 'planning_attempts': searches + corrections})
        searches += 1
        view = render_view(capacity, auxiliary, stage)
        if not isinstance(view, ViewPlan) or view.read_capacity != capacity:
            raise TypeError('render_view must return the requested immutable ViewPlan')
        if not auxiliary and any(block.level == 3 for block in view.blocks):
            raise ValueError('degraded ViewPlan retains optional Context-L3 text')
        request = prepared(view.serialize())
        if request is None:
            return PlannedTerminalView(view, None, None, searches, corrections)
        if not isinstance(request, PreparedModelRequest):
            raise TypeError('prepare_complete_request must return PreparedModelRequest or None')
        cap_key = next((key for key in ('max_output_tokens', 'max_completion_tokens', 'max_tokens')
                        if key in request.body), 'max_output_tokens' if 'input' in request.body else 'max_tokens')
        requested = int(request.body.get(cap_key) or 4096)
        explicit_cap = cap_key in request.body or (budget is not None and any(
            limit is not None for limit in (budget.max_total_tokens, budget.max_cost_usd)))
        view = view.with_output_allowance(requested, requested, max(0, focus_capacity - capacity),
                                          explicit_cap=explicit_cap)
        request = prepared(view.serialize())
        if not isinstance(request, PreparedModelRequest):
            raise TypeError('preparation contract changed within a candidate')
        plan: ModelRequestPlan | None = None
        try:
            plan = budget.plan_request(request.body, request.timeout_seconds) if budget is not None else None
            actual = plan.output_token_bound if plan is not None else requested
            if target and actual < requested:
                raise ModelRequestAdmissionError('view cannot preserve requested output allowance', planning_facts={
                    'admission_reason': 'requested_output_unavailable', 'output_token_bound': actual,
                    'requested_output_tokens': requested,
                    'prompt_token_bound': plan.prompt_token_bound if plan else None})
            if actual != requested:
                corrections += 1
                view = view.with_output_allowance(requested, actual, max(0, focus_capacity - capacity),
                                                  explicit_cap=explicit_cap)
                corrected = prepared(view.serialize())
                if not isinstance(corrected, PreparedModelRequest):
                    raise TypeError('preparation contract changed during output correction')
                corrected_plan = budget.plan_request(corrected.body, corrected.timeout_seconds) if budget is not None else None
                if (corrected_plan is None or plan is None
                        or corrected_plan.prompt_token_bound != plan.prompt_token_bound
                        or corrected_plan.output_token_bound != actual):
                    raise ModelRequestAdmissionError('output correction changed fixed candidate cost', planning_facts={
                        'admission_reason': 'output_allowance_changed'})
                request, plan = corrected, corrected_plan
            effective_body = plan.prepared_body if plan is not None else request.body
            effective = replace(request, body=effective_body,
                                timeout_seconds=plan.timeout_seconds if plan is not None else request.timeout_seconds)
            frozen = PreparedTurn.freeze(view, effective, admission_body=request.body,
                requested_output_tokens=requested, actual_output_tokens=actual)
            return PlannedTerminalView(view, frozen, plan, searches, corrections)
        except ModelRequestAdmissionError as error:
            error.planning_facts.update(read_capacity=capacity, stage=stage, compact_auxiliary=not auxiliary,
                planning_attempts=searches + corrections, search_attempts=searches, output_cap_checks=corrections)
            last_error = error
            raise

    def finish(result: PlannedTerminalView) -> PlannedTerminalView:
        return replace(result, search_attempts=searches, output_cap_checks=corrections)

    def maximize(best: PlannedTerminalView, high: int, stage: str, *, target: bool) -> PlannedTerminalView:
        low = best.read_capacity
        while high - low > 1 and searches < max_planning_attempts:
            middle = (low + high) // 2
            try:
                best = candidate(middle, False, stage, target=target)
                low = middle
            except ModelRequestAdmissionError:
                high = middle
        return finish(best)

    initial_stages = ((True, 'full'), (False, 'no_auxiliary')) if focus_capacity <= max_read_capacity else ()
    for auxiliary, stage in initial_stages:
        try:
            return candidate(max_read_capacity, auxiliary, stage, target=True)
        except ModelRequestAdmissionError:
            pass
    # Preserve full focus before expanding any remaining Context-L2 prefix.
    if focus_capacity <= max_read_capacity:
        try:
            best = candidate(focus_capacity, False, 'shrink_l2', target=True)
        except ModelRequestAdmissionError:
            best = None
        if best is not None:
            return maximize(best, max_read_capacity, 'shrink_l2', target=True)
    # Shrink source before degrading the caller's requested output allowance.
    # Keep the minimum fair focus unit whenever it can coexist with the hard
    # output floor; once output degrades, never spend its remainder on refill.
    lower = min(minimum_focus_capacity, max_read_capacity)
    upper = min(focus_capacity, max_read_capacity + 1)
    try:
        best = candidate(lower, False, 'shrink_l1', target=True)
    except ModelRequestAdmissionError:
        best = None
    if best is not None:
        return maximize(best, upper, 'shrink_l1', target=True)
    try:
        return candidate(lower, False, 'shrink_l1', target=False)
    except ModelRequestAdmissionError:
        if lower == 0:
            assert last_error is not None
            last_error.planning_facts['admission_reason'] = 'minimum_contract_unfit'
            raise last_error
        try:
            best = candidate(0, False, 'shrink_l1', target=False)
        except ModelRequestAdmissionError:
            assert last_error is not None
            last_error.planning_facts['admission_reason'] = 'minimum_contract_unfit'
            raise last_error
    # The minimum unit itself is unfit. An empty view may still support full
    # output plus a partial prefix; expand only without reducing that output.
    frozen = best.prepared_turn
    if frozen is None or frozen.actual_output_tokens == frozen.requested_output_tokens:
        return maximize(best, lower, 'shrink_l1', target=True)
    return finish(best)


@dataclass(frozen=True)
class PlannedTerminalRequest:
    prompt: str
    read_capacity: int
    compact_auxiliary: bool
    planning_attempts: int
    prepared_request: PreparedModelRequest | None
    budget_plan: ModelRequestPlan | None


def plan_terminal_request(
    provider: Any,
    render_prompt: Callable[[int, bool], str],
    *,
    max_read_capacity: int = 15500,
    max_planning_attempts: int = 18,
) -> PlannedTerminalRequest:
    """Find an admitted read capacity without any provider invocation or reservation.

    Body bounds guide a bounded search, never an inferred token/character ratio.
    Each candidate goes through the budget's complete-body admission. Projection
    notices can shrink when source becomes visible, so a rejected zero view also
    triggers bounded nonzero probes. This search does not prove global optimality
    for arbitrary nonmonotonic renderers. The chosen capacity is rendered and
    checked last so callers can bind its exact receipt.
    Arbitrary providers retain their own dispatch path without a guessed body.
    This compatibility helper remains for arbitrary string renderers; the
    terminal loop uses the typed, layered ``plan_terminal_view`` path.
    """
    if type(max_read_capacity) is not int or max_read_capacity < 0:
        raise ValueError('max_read_capacity must be a nonnegative integer')
    if type(max_planning_attempts) is not int or max_planning_attempts < 4:
        raise ValueError('max_planning_attempts must allow at least four candidates')
    budget = current_model_budget()
    prepare = (getattr(provider, 'prepare_complete_request', None)
               if getattr(provider, 'supports_request_planning', False) is True else None)
    attempts = 0

    def candidate(capacity: int, compact: bool) -> PlannedTerminalRequest:
        nonlocal attempts
        prompt = render_prompt(capacity, compact)
        request = prepare(prompt) if callable(prepare) else None
        if request is None:
            return PlannedTerminalRequest(prompt, capacity, compact, attempts, None, None)
        if not isinstance(request, PreparedModelRequest):
            raise TypeError('prepare_complete_request must return PreparedModelRequest or None')
        attempts += 1
        try:
            plan = budget.plan_request(request.body, request.timeout_seconds) if budget is not None else None
        except ModelRequestAdmissionError as error:
            error.planning_facts.update(planning_attempts=attempts, read_capacity=capacity,
                                        compact_auxiliary=compact)
            raise
        return PlannedTerminalRequest(prompt, capacity, compact, attempts, request, plan)

    try:
        return candidate(max_read_capacity, False)
    except ModelRequestAdmissionError:
        pass
    try:
        return candidate(max_read_capacity, True)
    except ModelRequestAdmissionError as error:
        upper_facts = error.planning_facts
    low, high = 0, max_read_capacity
    best: PlannedTerminalRequest | None = None
    last_error: ModelRequestAdmissionError | None = None
    try:
        best = candidate(0, True)
    except ModelRequestAdmissionError as error:
        last_error = error
    # An omitted-view notice can cost more than a short complete source view.
    # Halve from the rejected upper capacity until one fits or the bounded
    # search is exhausted; do not claim zero was a mathematical lower bound.
    while best is None and high > 1 and attempts < max_planning_attempts - 1:
        probe = high // 2
        try:
            best = candidate(probe, True)
            low = probe
        except ModelRequestAdmissionError as error:
            last_error = error
            high = probe
    if best is None:
        assert last_error is not None
        last_error.planning_facts.update(admission_reason='capacity_search_exhausted',
                                        planning_attempts=attempts)
        raise last_error
    if max_read_capacity == 0:
        return best

    # Interpolate one starting capacity from actual whole-body bounds. Rendering
    # can be discontinuous (whole lines, headings, escaping), so this is a probe
    # only; subsequent bracketing and final admission remain authoritative.
    floor_bound = best.budget_plan.prompt_token_bound if best.budget_plan is not None else 0
    upper_bound = upper_facts.get('prompt_token_bound')
    limit = upper_facts.get('max_prompt_bytes')
    probe = (low + high) // 2
    if low == 0 and type(upper_bound) is int and type(limit) is int and upper_bound > floor_bound:
        probe = max(1, min(high - 1, max_read_capacity * max(0, limit - floor_bound) // (upper_bound - floor_bound)))
    while high - low > 1 and attempts < max_planning_attempts - 1:
        try:
            best = candidate(probe, True)
            low = probe
        except ModelRequestAdmissionError:
            high = probe
        probe = (low + high) // 2
    try:
        return candidate(best.read_capacity, best.compact_auxiliary)
    except ModelRequestAdmissionError as error:
        error.planning_facts['admission_reason'] = 'final_projection_changed'
        raise

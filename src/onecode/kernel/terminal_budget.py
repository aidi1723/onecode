"""Keep direct and wrapped terminal calls in one model resource scope."""
from functools import wraps
from typing import Any, Callable

from onecode.kernel.model_budget import begin_model_turn, model_budget_scope


def terminal_budget_scope(function: Callable[..., dict]) -> Callable[..., dict]:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> dict:
        turns = max(1, int(kwargs.get('max_turns', 15)))
        with model_budget_scope(kwargs.get('runtime_budget'), default_requests=turns * 3):
            return function(*args, **kwargs)
    return wrapped


def model_turn_scope(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with begin_model_turn():
            return function(*args, **kwargs)
    return wrapped


def observed_action_boundary(function: Callable[..., Any]) -> Callable[..., Any]:
    """An unreadable post-dispatch state is a stop, never an empty source manifest."""
    @wraps(function)
    def wrapped(session: Any, action: Any) -> Any:
        try:
            return function(session, action)
        except (OSError, ValueError) as exc:
            import time
            from onecode.kernel.terminal_loop import TerminalObservation, TerminalStep

            session._target_verification = None
            session._candidate_restore_error = True
            session._evidence_state['passed'] = session._evidence_state['total'] = 0
            if session._explicit_verifiers is not None:
                session._explicit_verifiers.invalidate()
            observation = TerminalObservation(action.action_type, 'halted', reason='read_error', stderr=str(exc))
            session.steps.append(TerminalStep(len(session.steps) + 1, action, observation, 40, time.time_ns(),
                {'observation_state': 'unknown', 'outcome_classification': {'session_action': 'halt'}}))
            return observation
    return wrapped

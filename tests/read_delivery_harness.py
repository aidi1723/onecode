"""Explicit provider-acknowledgment harness for action-level read policy tests."""
from onecode.kernel.terminal_loop import TerminalSession
from onecode.kernel.terminal_prompt_projection import commit_prompt_delivery
from onecode.kernel.terminal_prompt_projection import _record_projected_read_delivery, bind_prompt_delivery


def acknowledge_prompt(session, **projection_options):
    """Simulate a provider confirming the complete rendered request."""
    prompt = session.render_turn_prompt(include_fault_hints=False, **projection_options)
    assert commit_prompt_delivery(session, prompt)
    return prompt


class AcknowledgedTerminalSession(TerminalSession):
    def execute_action(self, action):
        observation = super().execute_action(action)
        acknowledge_prompt(self)
        return observation


def acknowledge_projection(session, rendered):
    """Acknowledge an explicitly supplied complete projection for boundary tests."""
    _record_projected_read_delivery(session, session.steps, rendered)
    prompt = '\n\n'.join(rendered.values())
    assert bind_prompt_delivery(session, prompt)
    assert commit_prompt_delivery(session, prompt)

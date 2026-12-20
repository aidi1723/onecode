"""Status advice must distinguish observed test evidence from source inspection."""
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.terminal_loop import TerminalAction, TerminalObservation, TerminalStep
from onecode.kernel.terminal_prompt_projection import _status_directive, _status_directive_pre_edit


def source_read(index, path='source.py', *, test=False):
    text = 'assert answer() == 42' if test else 'return 42'
    return TerminalStep(index, TerminalAction('read_file', path=path), TerminalObservation(
        'read_file', 'ok', output=f'## {path} (lines 2-2 of 2)\n   2 | {text}',
        read_events=({'path': path, 'content_sha256': 'v1', 'kind': 'initial',
                      'delivered': True, 'delivered_lines': [2], 'start_line': 2, 'end_line': 2},),
    ))


def test_command(code, output, *, command=('pytest', '-q')):
    return TerminalStep(1, TerminalAction('command', command=command), TerminalObservation(
        'command', 'error' if code else 'ok', exit_code=code, stderr=output,
        executed_command=command, logical_command=command, changed_paths=(),
    ))


class PublicBenchEvidenceGuidanceTests(unittest.TestCase):
    def test_no_test_contract_does_not_claim_visibility_and_keeps_focus_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'source.py').write_text('def answer():\n    return 42\n')
            text = _status_directive_pre_edit(
                [source_read(i) for i in range(1, 6)], root, pending_targets=('source.py:answer',),
            )
        self.assertIn('ACTION REQUIRED', text)
        self.assertIn("Lock onto single target 'source.py:answer'", text)
        self.assertNotIn('Test constraints are already in view', text)
        self.assertIn('not established', text)

    def test_actual_test_excerpt_retains_evidence_sentence_and_focus(self):
        steps = [source_read(1, 'tests/test_source.py', test=True)]
        steps.extend(source_read(i) for i in range(2, 6))
        text = _status_directive_pre_edit(steps, None, pending_targets=('source.py',))
        self.assertIn('Test-contract evidence is available', text)
        self.assertIn("Lock onto single target 'source.py'", text)
        self.assertNotIn('all tests', text.lower())

    def test_zero_collection_is_not_a_missing_function_or_shape_repair(self):
        text = _status_directive([test_command(5, 'NO TESTS RAN')], current_modified_paths=())
        self.assertIn('no usable test results', text)
        self.assertNotIn('reported a missing test', text)
        self.assertNotIn('every downstream equality', text)
        self.assertNotIn('set or list', text)
        self.assertNotIn('Do not retry it', text)

    def test_pytest_usage_error_is_not_a_missing_test(self):
        text = _status_directive([test_command(4, 'usage: pytest\nunrecognized arguments: --bad')],
                                 current_modified_paths=())
        self.assertIn('arguments', text)
        self.assertNotIn('reported a missing test', text)
        self.assertNotIn('membership', text)

    def test_runner_unavailable_is_reported_without_replacement_claim(self):
        text = _status_directive(
            [test_command(1, 'No module named pytest')], current_modified_paths=(),
            unavailable_runners={'pytest'},
        )
        self.assertIn('unavailable', text)
        self.assertIn('No tests were verified', text)
        self.assertNotIn('automatically ran', text)

    def test_changed_return_shape_does_not_command_equality_to_membership(self):
        step = TerminalStep(1, TerminalAction(
            'patch', path='source.py', search_block="return 'ok'", replace_block="return ['ok']",
        ), TerminalObservation('patch', 'ok', changed_paths=('source.py',)))
        text = _status_directive([step], current_modified_paths=('source.py',))
        self.assertIn('consumers', text)
        self.assertNotIn("change equality checks ('==')", text)
        self.assertIn('not interchangeable', text)

    def test_non_collection_exit_five_is_not_claimed_as_zero_tests(self):
        step = test_command(5, 'custom runner failure', command=('jest', '--runInBand'))
        text = _status_directive([step], current_modified_paths=())
        self.assertNotIn('zero collection', text)

    def test_non_test_output_does_not_establish_test_collection(self):
        step = test_command(0, 'NO TESTS RAN', command=('echo', 'NO TESTS RAN'))
        text = _status_directive([step], current_modified_paths=())
        self.assertNotIn('reported a missing test', text)
        self.assertNotIn('no usable test results', text)


if __name__ == '__main__':
    unittest.main()

"""Target admission and regression comparison agree on unittest display flags."""
from pathlib import Path
import tempfile
import unittest

from onecode.kernel.terminal_verification import target_command_matches
from onecode.kernel.verifier import VerifierSpec


class VerificationTargetIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.base = ('python3', '-m', 'unittest', 'discover')

    def matches(self, expected, actual):
        return target_command_matches(VerifierSpec('target', list(expected), '.', 1000),
                                      actual, workspace=self.root)

    def test_verbose_aliases_match_the_same_declared_target(self):
        for flag in ('-v', '--verbose'):
            with self.subTest(flag=flag):
                self.assertTrue(self.matches(self.base, (*self.base, flag)))
                self.assertTrue(self.matches((*self.base, flag), self.base))

    def test_option_values_and_end_of_options_are_not_presentation_flags(self):
        for prefix in (('-k',), ('-p',), ('-s',), ('-t',), ('--',)):
            for flag in ('-v', '--verbose'):
                with self.subTest(prefix=prefix, flag=flag):
                    self.assertFalse(self.matches((*self.base, *prefix), (*self.base, *prefix, flag)))

    def test_semantic_args_and_cwd_remain_exact(self):
        for args in (('-k', 'one'), ('-f',), ('tests.other',)):
            self.assertFalse(self.matches(self.base, (*self.base, *args)))
        (self.root / 'nested').mkdir()
        spec = VerifierSpec('target', list(self.base), 'nested', 1000)
        self.assertFalse(target_command_matches(spec, (*self.base, '--verbose'), workspace=self.root))


if __name__ == '__main__':
    unittest.main()

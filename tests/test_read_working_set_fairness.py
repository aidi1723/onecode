"""Same-capacity allocation must not let one merged file evict every neighbor."""
from types import SimpleNamespace
import unittest

from onecode.kernel.terminal_prompt_projection import _build_merged_read_projection


def read_step(path, start, end, turn, width=75):
    return SimpleNamespace(turn_index=turn, evidence={},
        action=SimpleNamespace(action_type='read_file', path=path),
        observation=SimpleNamespace(status='ok', output=f'## {path} (lines {start}-{end} of 250)\n' +
            '\n'.join(f'{number:4d} | VALUE_{number} = "' + 'x' * width + '"' for number in range(start, end + 1)),
            read_events=(), changed_paths=None))


class ReadWorkingSetFairnessTests(unittest.TestCase):
    def test_largest_merged_test_file_cannot_take_two_thirds_of_same_capacity(self):
        steps = [read_step('a.py', 1, 80, 1), read_step('b.py', 1, 80, 2),
                 read_step('c.py', 1, 80, 3), read_step('tests/test_impl.py', 1, 80, 4),
                 read_step('tests/test_impl.py', 81, 160, 5)]
        projected = _build_merged_read_projection(steps)
        self.assertLessEqual(sum(map(len, projected.values())), 15500)
        self.assertLess(len(projected[4]), 5000)
        for index in (0, 1, 2):
            self.assertGreater(len(projected[index]), 2500)
            self.assertIn('VALUE_', projected[index])

    def test_small_demand_returns_unused_share_and_in_budget_views_are_identical(self):
        steps = [read_step('a.py', 1, 3, 1), read_step('b.py', 1, 60, 2)]
        self.assertEqual(_build_merged_read_projection(steps),
                         _build_merged_read_projection(steps, fair_allocation=False))

    def test_single_atomic_line_borrows_share_without_partial_line_claim(self):
        steps = [read_step('a.py', 1, 100, 1), read_step('long.py', 1, 1, 2, width=7000)]
        projected = _build_merged_read_projection(steps, global_budget_chars=10000)
        self.assertIn('x' * 7000, projected[1])
        self.assertIn('VALUE_', projected[0])
        self.assertLessEqual(sum(map(len, projected.values())), 10000)

    def test_targeted_long_line_borrows_share_in_existing_merged_view(self):
        steps = [read_step('a.py', 1, 100, 1), read_step('long.py', 1, 3, 2),
                 read_step('long.py', 4, 4, 3, width=7000)]
        projected = _build_merged_read_projection(steps, global_budget_chars=10000)
        self.assertIn('x' * 7000, projected[2])
        self.assertLessEqual(sum(map(len, projected.values())), 10000)

    def test_large_history_cannot_starve_new_requested_minimum(self):
        steps = [read_step(f'file_{i}.py', 1, 25, i + 1, width=100) for i in range(60)]
        projected = _build_merged_read_projection(steps)
        self.assertIn('VALUE_1', projected[59])
        self.assertLessEqual(sum(map(len, projected.values())), 15500)

    def test_multiple_long_lines_get_a_complete_minimum_unit(self):
        projected = _build_merged_read_projection([read_step('long.py', 1, 2, 1, width=7000)])
        self.assertIn('x' * 7000, projected[0])
        self.assertLessEqual(sum(map(len, projected.values())), 15500)

    def test_unusable_long_line_share_returns_to_complete_units(self):
        steps = [read_step('old1.py', 1, 1, 1, width=7000),
                 read_step('old2.py', 1, 1, 2, width=7000), read_step('new.py', 1, 25, 3)]
        projected = _build_merged_read_projection(steps)
        self.assertIn('x' * 7000, '\n'.join(projected.values()))
        self.assertIn('VALUE_1', projected[2])
        self.assertLessEqual(sum(map(len, projected.values())), 15500)


if __name__ == '__main__':
    unittest.main()

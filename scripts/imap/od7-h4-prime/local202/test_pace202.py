"""Tests of archived selection and episode boundaries without a running fixture."""
import unittest
from pace202 import rank, compare, episodes, segment


class PaceTests(unittest.TestCase):
    def test_exact_thresholds_and_endpoints(self):
        slow = [90, 90, 90, 91, 85, 85] + [100]*21 + [80, 80, 80]
        self.assertEqual(episodes([100]*30, slow, 10), [(1, 3, 3), (5, 6, 2), (28, 30, 3)])
        self.assertEqual(episodes([100]*30, slow, 15), [(5, 6, 2), (28, 30, 3)])
        with self.assertRaises(ValueError):
            episodes([0] + [100]*29, slow, 10)
        with self.assertRaises(ValueError):
            episodes([100]*30, slow[:-1], 10)

    def test_spike_outside_sustained(self):
        data = {1: {1: (1, 100)}, 2: {1: (1, 101)}}
        a = [dict(n=100, p99_ns=100) for _ in range(30)]
        b = [dict(n=90 if i < 3 else 100, p99_ns=125 if i < 4 else 124) for i in range(30)]
        row = segment(201, (1, 2), data, {1: a, 2: b})[1]
        self.assertEqual((row["spikes"], row["spikes_outside"], row["outside_seconds"]), (4, 1, "4"))

    def test_strict_ranks_and_empty_right(self):
        self.assertEqual(rank(list(range(1, 101))), 99)
        a = {i: (i % 3, 5, i, 3) for i in range(100)}
        result = compare(201, (1, 2), {1: a, 2: a}, set(a))
        self.assertEqual((result[0]["above_pair"], result[0]["equal_pair"]), (0, 100))
        self.assertIsNone(result[3]["p99_ns"])
        self.assertEqual(result[3]["n"], 0)

    def test_changed_owner_or_core(self):
        a = {i: (i % 3, 5, i, 3) for i in range(100)}
        b = dict(a)
        b[50] = (0, 5, 50, 3)
        for other, core in [(b, set(a)), (a, set(a)-{50}), (a, set(range(1, 101)))]:
            with self.assertRaises(ValueError):
                compare(201, (1, 2), {1: a, 2: other}, core)


if __name__ == "__main__":
    unittest.main()

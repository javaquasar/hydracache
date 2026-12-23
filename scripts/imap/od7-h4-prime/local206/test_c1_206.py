"""Synthetic checks of censoring, ranks, episodes and reference construction."""
import unittest
from c1_206 import contrast, rank, remaining, segment
from review206 import cohort, omitted, shift


class Cuts(unittest.TestCase):
    def test_exact_fence_and_rank(self):
        block = {1:(1, 900, 999_999_999, 300), 2:(1, 401, 1_000_000_000, 100),
                 3:(2, 600, 1_000_000_000, 340)}
        self.assertEqual(segment(block, 0, 1000, "all")["n"], 1)
        self.assertEqual(segment(block, 1000, 30000, "all")["p99_ns"], 600)
        self.assertEqual(segment(block, 1000, 30000, 1)["p99_ns"], 401)
        self.assertEqual(rank(range(1, 101)), 99)
        self.assertEqual(rank(range(1, 102)), 100)
        with self.assertRaises(ValueError):
            segment(block, 0, 1000, 0)

    def test_relabel_only_retained_seconds(self):
        fast = [100]*30
        slow = [90]*3+[91]*24+[75]*3
        self.assertEqual(remaining(fast, slow, 0, 10)["sustained"], "1-3 28-30")
        kept = remaining(fast, slow, 1, 10)
        self.assertEqual(kept["sustained"], "28-30")
        self.assertEqual(kept["short_seconds"], 2)
        with self.assertRaises(ValueError):
            remaining(fast, slow[:-1], 0, 5)

    def test_direction_is_fixed(self):
        item = contrast((3,4), 3, 0, "rest", 1000, 30000,
                        dict(n=80, p99_ns=100), dict(n=100, p99_ns=101))
        self.assertEqual(item["slow_deficit_pct"], 20)
        self.assertEqual(item["right_p99_change_pct"], 1)
        self.assertFalse(item["same_p99_direction"])

    def test_exclude_subject_from_median(self):
        ids = range(16)
        data = {(s,i):dict(inner_cpu=(110 if s == 7 else 100), inner_wall=100)
                for s in range(1,9) for i in ids}
        rows = [r for r in omitted(data, ids) if r["series"] == 7 and
                r["threshold_pct"] == 10 and r["clock"] == "inner_cpu"]
        self.assertEqual(len(rows), 12)
        self.assertTrue(all(r["exceeding"] == r["longest"] == 16 for r in rows))
        self.assertEqual({r["peer_count"] for r in rows}, {5,6,7})
        with self.assertRaises(ValueError):
            cohort([])
        with self.assertRaises(ValueError):
            shift({}, [], 1, "inner_cpu", 10_000_000)

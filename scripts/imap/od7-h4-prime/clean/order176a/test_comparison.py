"""Local checks of the offline design. No sockets or campaign actions."""
import unittest
from collections import Counter

from comparison import METRICS, ORDERS, matrix, repeatability


class Comparison(unittest.TestCase):
    def test_equal_limit_and_one_ns_over(self):
        for metric in METRICS:
            for delta in (-51, -50, 0, 50, 51):
                a = dict.fromkeys(METRICS, 1000)
                b = dict(a)
                b[metric] += delta
                flags = repeatability({"A": a, "B": b})
                self.assertEqual(flags[metric], abs(delta) <= 50)
                self.assertEqual(sum(flags.values()), 6 if abs(delta) <= 50 else 5)

    def test_reject_incomplete_or_invalid_pairs(self):
        full = dict.fromkeys(METRICS, 100)
        bad = [{}, {**full, "extra": 1}, *({**full, METRICS[-1]: x} for x in (0, -1, True, 1.0, None))]
        for arm in bad:
            for a, b in ((full, arm), (arm, full)):
                with self.assertRaises(ValueError):
                    repeatability({"A": a, "B": b})
        with self.assertRaises(ValueError):
            repeatability({"A": full})

    def test_independent_comparison_is_balanced(self):
        positions = list(matrix())
        self.assertEqual(len(set(x["position"] for x in positions)), 14)
        self.assertEqual([x["phase"] for x in positions], ["calibration"] * 2 + ["aa"] * 8 + ["comparison"] * 4)
        self.assertEqual([x["variant"] for x in positions[10:]], ["original", "cap4", "cap4", "original"])
        self.assertEqual([x["block_order"] for x in positions[10:]], [ORDERS[0]] * 2 + [ORDERS[1]] * 2)
        for block_order in ORDERS:
            aa = [x["variant"] for x in positions[2:10] if x["block_order"] == block_order]
            self.assertEqual(Counter(aa), {"original": 2, "cap4": 2})
            self.assertEqual(block_order.count("A"), 4)
            self.assertEqual(block_order.count("B"), 4)
        for key, counts in (("measured", (8192, 786432, 393216)), ("warmup", (2168, 65536, 32768))):
            self.assertEqual(tuple(sum(len(p["block_order"]) * p[key] for p in phase)
                                   for phase in (positions[:2], positions[2:10], positions[10:])), counts)


if __name__ == "__main__":
    unittest.main(verbosity=2)

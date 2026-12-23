"""Synthetic edge cases for chronology and retrospective phase prediction."""
import random
import unittest
import numpy as np
from timeline import timeline, nearest
from periods import fit, distance, MS, PERIOD
from controls import lag_counts
import pandas as pd


class TimeTests(unittest.TestCase):
    def test_strict_touch(self):
        v = timeline([2, 4], [4, 8], [0, 0], [-4, -2, -3])
        self.assertEqual(list(v["same"]), [0, 0])
        self.assertEqual(list(v["reply_ties"]), [0, 1])
        self.assertEqual(list(v["reply_end_ties"]), [1, 0])
        self.assertEqual(list(v["since_same_reply_ns"]), [6, 0])

    def test_simultaneous_starts_are_peers(self):
        v = timeline([1, 1, 2], [6, 3, 5], [1, 1, 0], [-1, -3, -9])
        self.assertEqual(list(v["same"]), [0, 0, 0])
        self.assertEqual(list(v["other"]), [0, 0, 2])
        self.assertEqual(list(v["start_ties"]), [1, 1, 0])
        self.assertEqual(list(v["later_other"]), [1, 1, 0])

    def test_response_reversal(self):
        v = timeline([1, 2, 7], [10, 4, 9], [0, 0, 0], [-2, -1, -3])
        self.assertEqual(int(v["same"][2]), 1)
        self.assertEqual(int(v["since_same_reply_ns"][2]), 3)
        self.assertEqual(int(v["same_age_ns"][2]), 6)
        self.assertEqual(int(v["signed_gap_ns"][2]), 3)
        self.assertEqual(int(v["prior_span_ns"][2]), 2)
        self.assertEqual(int(v["after_prior_ns"][2]), 0)

    def test_plan_reversal(self):
        v = timeline([5, 6, 2], [9, 7, 8], [1, 2, 1], [-1]*3)
        self.assertEqual(list(v["start_rank"]), [1, 2, 0])
        self.assertEqual(list(v["planned_pending"]), [0, 0, 1])
        self.assertEqual(list(v["same"]), [1, 0, 0])
        self.assertEqual(list(v["sdk_streak"]), [2, 1, 1])

    def test_direct_oracle(self):
        rnd = random.Random(75007)
        for _ in range(60):
            starts = [rnd.randrange(50) for i in range(30)]
            ends = [v + rnd.randrange(1, 13) for v in starts]
            owners = [rnd.randrange(3) for _ in starts]
            v = timeline(starts, ends, owners, [-9, -8, -7])
            for i, t in enumerate(starts):
                for same, tag in [(True, "same"), (False, "other")]:
                    sample = [j for j in range(len(starts)) if (owners[j] == owners[i]) == same]
                    earlier = [t-starts[j] for j in sample if starts[j] < t < ends[j]]
                    later = sum(t < starts[j] < ends[i] for j in sample)
                    self.assertEqual(int(v[tag][i]), len(earlier))
                    self.assertEqual(int(v[tag+"_age_ns"][i]), max(earlier, default=0))
                    self.assertEqual(int(v["later_"+tag][i]), later)

    def test_order_and_clocks(self):
        with self.assertRaises(ValueError):
            timeline([0], [1], [3], [-1]*3)
        with self.assertRaises(ValueError):
            timeline([1], [1], [0], [-1]*3)
        with self.assertRaises(ValueError):
            timeline([0], [2], [1], [0, -3, -5])

    def test_nearest_with_equal_cut(self):
        a = [1]*99 + [2]*2
        self.assertEqual(nearest(a, 99), 2)
        self.assertEqual(sum(r > nearest(a, 99) for r in a), 0)

    def test_circular_phase(self):
        pulses = np.array([PERIOD-1000, 2*PERIOD, 3*PERIOD+1500])
        self.assertEqual(fit(pulses, PERIOD), [0])
        self.assertEqual(list(distance(pulses, [0], PERIOD)), [1000, 0, 1500])

    def test_independent_cycles_and_max_modes(self):
        self.assertEqual(fit(np.array([1,2,3,4,PERIOD]), PERIOD), [])
        a = np.array([cycle*PERIOD+offset*MS for cycle in range(5) for offset in [5,15,25,40]])
        self.assertEqual(fit(a, PERIOD), [5*MS, 15*MS, 25*MS])

    def test_inclusive_lag(self):
        frame = pd.DataFrame(dict(same=[0,0,1,0,0], sdk_ns=[1300000,1200000,1300000,10,1700000],
                                  scheduled_ns=[0,748*MS,750*MS,752*MS,753*MS]))
        self.assertEqual(lag_counts(frame,[750]), [(750,2,1)])


if __name__ == "__main__":
    unittest.main()

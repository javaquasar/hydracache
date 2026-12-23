"""Verify the A/A period reader against the retained §176 results and exact boundaries."""

import csv
from pathlib import Path
import unittest

import numpy as np

import periods_aa as check

POSITION = "aa-e-linux-1"
ATTEMPT = Path("target/od7-pipeline-075/section-175c/s2-175c-aa/attempts") / POSITION
TABLES = Path("docs/testing/imap/0.75/od7-local-176/tables")


def original(name):
    with (TABLES / name).open(newline="", encoding="utf-8") as file:
        return [row for row in csv.DictReader(file) if row["name"] == POSITION]


class Boundaries(unittest.TestCase):
    def test_exact_lag_endpoints(self):
        times = np.array([0, 748, 750, 752, 753], dtype=np.int64) * check.MS
        is_slow = np.array([True, True, False, True, True])
        self.assertEqual(list(check.lag_counts(times, is_slow, (750,))),
                         [{"lag_ms": 750, "pairs": 3, "both_slow": 2}])

    def test_sdk_cohort_and_streak_sensitivity(self):
        start = np.array([10, 20, 20, 21])
        reply = np.array([20, 25, 30, 31])
        owner = np.array([0, 0, 1, 0])
        observed = check.timeline(start, reply, owner, [-1] * 3)
        # A reply at start time and a simultaneous peer are outside the earlier active set.
        self.assertEqual(observed["same"].tolist(), [0, 0, 0, 1])
        self.assertEqual(observed["sdk_streak"].tolist(), [1, 2, 1, 1])
        self.assertEqual(check.sdk_streak_with_reverse_ties(start, owner).tolist(), [1, 1, 1, 2])

    def test_reject_out_of_scope_before_reading(self):
        with self.assertRaisesRegex(ValueError, "expected one A/A attempt"):
            check.loaded_blocks(ATTEMPT, historical=False)
        with self.assertRaisesRegex(ValueError, "expected one A/A attempt"):
            check.loaded_blocks(ATTEMPT.with_name("comparison-1-cap4"), historical=False)


class HistoricalReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        blocks, cls.arms, _ = check.loaded_blocks(ATTEMPT, historical=True)
        cls.frame, warm, bridge = check.observations(blocks, cls.arms)
        cls.ranks, cls.centers, cls.windows = check.compare_windows(cls.frame, warm, bridge)

    def test_all_four_arm_ranks(self):
        self.assertEqual(self.ranks, {"sdk": {"A": 1255771, "B": 1248081},
                                      "schedule": {"A": 1322152, "B": 1311567}})

    def test_reproduce_all_centers(self):
        fields = ("fit_events", "centers", "centers_ns", "bridge_width_ns")
        observed = {(row["method"], str(row["held_block"]), str(row["period_ms"])):
                    tuple(str(row[key]) for key in fields) for row in self.centers}
        expected = {(row["method"], row["held"], row["period_ms"]):
                    tuple(row[key] for key in fields) for row in original("centers.csv")}
        self.assertEqual(len(expected), 14)
        self.assertEqual(observed, expected)

    def test_reproduce_all_original_windows(self):
        fields = {"n": "n", "inside": "inside", "sdk_tail": "sdk_tail", "sdk_inside": "sdk_tail_inside",
                  "fixed": "fixed", "fixed_inside": "fixed_inside", "schedule_tail": "schedule_tail",
                  "schedule_inside": "schedule_tail_inside", "sdk_start_inside": "sdk_start_inside",
                  "sdk_tail_at_start": "sdk_tail_at_sdk_start"}
        common = ("method", "period_ms", "shift_ms", "radius_ms", "state")
        expected = {(row["held"], *(row[key] for key in common)):
                    tuple(row[key] for key in fields) for row in original("windows.csv")}
        observed = {(str(row["held_block"]), *(str(row[key]) for key in common)):
                    tuple(str(row[key]) for key in fields.values()) for row in self.windows
                    if row["arm"] == row["role"] == "all" and row["state"] in ("all", "no_same", "same", "empty")}
        self.assertGreater(len(expected), 200)
        self.assertEqual(observed, expected)

    def test_reproduce_all_lag_pairs(self):
        expected = {(int(row["block"]), int(row["lag_ms"])): (int(row["pairs"]), int(row["both_slow"]))
                    for row in original("lag-blocks.csv") if int(row["lag_ms"]) in check.LAGS}
        observed = {}
        for block in range(8):
            use = (self.frame["block"] == block) & (self.frame["same"] == 0)
            for row in check.lag_counts(self.frame["planned"][use], self.frame["sdk"][use] >= check.FIXED):
                observed[block, row["lag_ms"]] = (row["pairs"], row["both_slow"])
        self.assertEqual(len(expected), 24)
        self.assertEqual(observed, expected)


if __name__ == "__main__":
    unittest.main()

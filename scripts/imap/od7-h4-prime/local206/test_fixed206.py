"""Synthetic checks of the §206 archive projections and matched-series calculations."""

import unittest

from fixed206 import (
    attach_matched_baseline, compare_first, coverage, position_records,
)
from analysis204 import SNAPS
from verify204 import schedule

BOOT = "069dd11b-321a-47b6-a270-1d640b931adb"


def receipts():
    rows = []
    for ref in schedule():
        i = ref["index"]
        start = 1_000 + i * 1_000
        whole = 500 if i == 2 else 50
        rows.append(dict(
            **ref, boot_id=BOOT, outer_start_ns=start, outer_finish_ns=start + whole + 20,
            outer_cpu_start_ns=i * 1_000, outer_cpu_finish_ns=i * 1_000 + whole + 5,
            work_start_ns=start + 5, work_finish_ns=start + 5 + whole,
            work_cpu_start_ns=i * 1_000 + 2, work_cpu_finish_ns=i * 1_000 + 2 + whole,
            before=dict.fromkeys(SNAPS, i), after=dict.fromkeys(SNAPS, i + 2),
        ))
    return rows


class Fixed206Test(unittest.TestCase):
    def test_positions_keep_the_previous_zero_and_missing_launch(self):
        rows = position_records(204, 1, "C", BOOT, None, receipts())
        p2, p3 = rows[:2]
        self.assertEqual(len(rows), 16)
        self.assertEqual(p2["index"], 2)
        self.assertEqual(p2["previous_iterations"], 0)
        self.assertEqual(p2["start_from_first_ns"], 1_000)
        self.assertIsNone(p2["start_from_spawn_ns"])
        self.assertEqual(p2["gap_before_outer_ns"], 930)
        self.assertEqual(p2["inner_cpu_ns_per_iter"], 500 / 10_000_000)
        self.assertEqual(p3["previous_iterations"], 10_000_000)
        self.assertEqual([p2[k] for k in SNAPS], [2] * len(SNAPS))
        live = position_records(205, 1, "A", BOOT, 1_000, receipts())
        self.assertEqual(live[0]["start_from_spawn_ns"], 2_000)
        with self.assertRaisesRegex(ValueError, "spawn"):
            position_records(205, 1, "A", BOOT, 2_001, receipts())
        changed = receipts()
        changed[2]["boot_id"] = "different"
        with self.assertRaisesRegex(ValueError, "boot"):
            position_records(205, 1, "A", BOOT, None, changed)

    def test_first_and_next_vs_same_length_only(self):
        positions = position_records(204, 1, "C", BOOT, None, receipts())
        first, next_size = compare_first(positions)
        self.assertEqual(first["rest_count"], 7)
        self.assertEqual(first["inner_cpu_ratio"], 10)
        self.assertEqual(first["outer_wall_rest_median_ns"], 70)
        self.assertEqual(next_size["index"], 3)
        self.assertEqual(next_size["inner_cpu_ratio"], 1)

    def synthetic_positions(self):
        return [position_records(205, i, mode, BOOT, 1_000, receipts())
                for i, mode in enumerate("ABBABAAB", 1)]

    def test_peer_baseline_excludes_itself_and_tracks_position(self):
        campaign = self.synthetic_positions()
        for i, sample in enumerate(campaign, 1):
            sample[0]["inner_cpu"] = 100 + i
            sample[1]["inner_cpu"] = 1_000 + i
        campaign[0][0]["inner_cpu"] = 10_000
        attach_matched_baseline(campaign)
        self.assertEqual(campaign[0][0]["inner_cpu_peer_median_ns"], 105)
        self.assertEqual(campaign[-1][1]["inner_cpu_peer_median_ns"], 1_004)
        self.assertEqual(campaign[0][0]["inner_wall_peer_ratio"], 1)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            attach_matched_baseline(campaign[:-1])
        campaign[-1][0]["index"] = 40
        with self.assertRaisesRegex(ValueError, "mismatched"):
            attach_matched_baseline(campaign)

    def test_thresholds_skip_empty_positions_preserve_span_and_report_earliest_tie(self):
        campaign = self.synthetic_positions()
        series = campaign[0]
        attach_matched_baseline(campaign)
        by_index = {p["index"]: p for p in series}
        for index in (4, 5, 7, 9):
            by_index[index]["inner_cpu"] = 55
        by_index[2]["inner_cpu"] = 525
        totals, episodes = coverage(series)
        keyed = {(r["clock"], r["threshold_pct"]): r for r in totals}
        threshold10 = keyed["inner_cpu", 10]
        self.assertEqual(threshold10["exceeding_count"], 4)
        self.assertEqual(threshold10["longest_count"], 4)
        self.assertEqual(threshold10["longest_first_index"], 4)
        self.assertEqual(threshold10["longest_last_index"], 9)
        self.assertEqual(threshold10["longest_outer_span_ns"], 5_070)
        self.assertEqual(threshold10["longest_work_sum_ns"], 220)
        self.assertEqual(keyed["inner_cpu", 5]["exceeding_count"], 5)
        self.assertEqual(keyed["inner_cpu", 20]["longest_count"], 0)
        self.assertIsNone(keyed["inner_cpu", 20]["longest_work_sum_ns"])
        self.assertEqual(keyed["inner_wall", 10]["exceeding_count"], 0)
        self.assertEqual(len(episodes), 3)
        by_index[5]["inner_cpu"] = 50
        by_index[7]["inner_cpu"] = 50
        thresholds, _ = coverage(series)
        threshold10 = next(r for r in thresholds if r["clock"] == "inner_cpu" and r["threshold_pct"] == 10)
        self.assertEqual(threshold10["longest_first_index"], 4)


if __name__ == "__main__":
    unittest.main()

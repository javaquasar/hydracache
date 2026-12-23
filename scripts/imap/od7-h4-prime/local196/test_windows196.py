"""Boundary, rank, and leave-window-out controls for the §196 reader."""
import unittest

import windows196 as reader

NS = reader.NSEC


class WindowsTests(unittest.TestCase):
    def test_shifted_grid_drops_only_incomplete_edges(self):
        points = [0, NS // 2, 3 * NS // 2 - 1, 3 * NS // 2, 29 * NS + NS // 2 - 1,
                  29 * NS + NS // 2, 30 * NS - 1]
        groups = reader.windows([(x,) for x in points], NS, NS // 2)
        self.assertEqual(len(groups), 29)
        self.assertEqual(groups[0], [(points[1],), (points[2],)])
        self.assertEqual(groups[1], [(points[3],)])
        self.assertEqual(groups[-1], [(points[4],)])
        self.assertEqual(sum(map(len, groups)), 4)

    def test_full_windows_cover_interval_and_exclude_close(self):
        positions = [(0,), (2 * NS - 1,), (2 * NS,), (30 * NS - 1,)]
        groups = reader.windows(positions, 2 * NS, 0)
        self.assertEqual(len(groups), 15)
        self.assertEqual(groups[0], positions[:2])
        self.assertEqual(groups[1], positions[2:3])
        self.assertEqual(groups[-1], positions[3:])
        with self.assertRaisesRegex(ValueError, "outside scoring"):
            reader.windows([(30 * NS,)], 2 * NS, 0)

    def test_balance_preserves_window_order(self):
        rows = [(0, 100, 90, 10, 0, 0), (1, 200, 190, 10, 0, 1),
                (2, 300, 290, 10, 0, 2), (3, 400, 390, 10, 0, 3),
                (4, 100, 90, 10, 1, 4), (5, 200, 190, 10, 1, 5),
                (6, 200, 190, 10, 2, 6), (7, 300, 290, 10, 2, 7)]
        result = reader.bin_stats(rows, 0, NS)
        self.assertEqual(result["balanced_count_per_slot"], 2)
        self.assertEqual(result["balanced_sdk_p50_ns"], [190, 140, 240])
        self.assertEqual(result["all"]["sdk"]["p50"], 190)
        self.assertEqual(result["all"]["total"]["p99"], 400)
        self.assertEqual(result["by_slot_share"], [0.5, 0.25, 0.25])
        with self.assertRaisesRegex(ValueError, "missing owner"):
            reader.bin_stats(rows[:-2], 0, NS)

    def test_omission_includes_all_rows_outside_half_open_window(self):
        rows = [(0, 999), (NS // 2, 9999), (3 * NS // 2 - 1, 10000), (3 * NS // 2, 1000)]
        self.assertEqual(reader.without_window(rows, NS // 2, 3 * NS // 2), 1000)
        self.assertFalse(reader.is_outside(1_000, 1_050))
        self.assertTrue(reader.is_outside(1_000, 1_051))
        self.assertFalse(reader.is_outside(1_000, 950))
        self.assertTrue(reader.is_outside(1_000, 949))

    def test_coincidence_counts_ties_and_complete_window_denominator(self):
        rows = []
        for second in range(30):
            latency = 200 if second in (0, 1) else 100
            for slot in reader.SLOTS:
                rows.append((second * NS + NS // 2, latency, latency - 10, 10, slot, len(rows)))
        data = reader.summarize_grid(rows, NS, 0, 2)
        self.assertEqual(data["coincidence"]["sdk_p50"]["bins"], list(range(6)))
        self.assertEqual(sum(data["coincidence"]["sdk_p50"]["histogram"].values()), 900)
        self.assertAlmostEqual(data["coincidence"]["sdk_p50"]["mean"], 0.24)
        self.assertEqual(data["sdk_p50_common_vs_other"]["common"]["windows"], 6)
        shift = reader.summarize_grid(rows, NS, NS // 2, 2)
        self.assertEqual(sum(shift["coincidence"]["sdk_p50"]["histogram"].values()), 29 ** 2)
        self.assertEqual(shift["outside_grid_scored"], 3)


if __name__ == "__main__":
    unittest.main()


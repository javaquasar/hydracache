import copy
import unittest

from d1_virtual import (CELLS, COUNT, ONE, REPEATED, SECOND, one_cell,
                        read_virtual, rows_on_clock)


class VirtualD1Tests(unittest.TestCase):
    def test_deadlines_match_independent_rational_schedule(self):
        for rate in CELLS.values():
            if not rate:
                continue
            rows = rows_on_clock(rate, 8192, (), 90, 100)
            for index, (deadline, start, response, terminal) in enumerate(rows):
                self.assertEqual(deadline, -((-index * SECOND) // rate))
                self.assertEqual((start, response, terminal), (deadline, deadline + 90, deadline + 100))

    def test_paused_clock_matches_max_plus_solution(self):
        for rate in CELLS.values():
            if not rate:
                continue
            for events in (ONE, REPEATED):
                step = -(-SECOND // rate)
                execution = step * 4 // 5
                pausing = dict(events)
                # Max-plus formula: each possible latest empty-queue deadline
                # can seed a busy interval lasting through the current issue.
                for index in (199, 200, 201, 299, 300, 600, 621, 1100, 4000):
                    paused = sum(pausing.values()) - sum(t for j, t in events if j > index)
                    predicted = max(-((-prior * SECOND) // rate) + execution * (index - prior) +
                                    paused - sum(t for j, t in events if j < prior)
                                    for prior in range(index + 1))
                    actual = rows_on_clock(rate, COUNT, events, step * 3 // 4, execution)[index][1]
                    self.assertEqual(actual, predicted)

    def test_equal_pauses_have_distinct_peaks_and_real_censoring(self):
        for rate in filter(None, CELLS.values()):
            case = one_cell(rate)
            baseline = case["baseline"]["stats"]
            one = case["one"]["stats"]
            repeated = case["repeated"]["stats"]
            cutoff = case["repeated_censored"]["stats"]
            self.assertEqual(baseline["count_with_debt"], 0)
            self.assertIsNone(baseline["global_peak"])
            for multiplier in ("1", "4", "16"):
                one_run = one["thresholds"][multiplier]
                repeated_run = repeated["thresholds"][multiplier]
                truncated_run = cutoff["thresholds"][multiplier]
                self.assertEqual(one_run["peak_ns"], 350000)
                self.assertLess(repeated_run["peak_ns"], one_run["peak_ns"])
                self.assertGreater(repeated_run["rise_rows"], one_run["rise_rows"])
                self.assertEqual(truncated_run["peak"], repeated_run["peak"])
                self.assertEqual(truncated_run["censored"], 1)
                self.assertIsNone(truncated_run["recovery_ns"])
                self.assertNotIn("mean_drop_ns_per_get", truncated_run)

    def test_c1_starting_gap_does_not_change_measured_dispatch(self):
        case = one_cell(0)
        for key, gaps in (("one", 1), ("repeated", 5)):
            summary = case[key]["stats"]
            stats = summary["c1"]
            self.assertIsNone(summary["schedule_inheritance"])
            self.assertEqual(stats["dispatch_ns"]["maximum"], 800)
            self.assertFalse(summary["reference_192_compared"])
            self.assertEqual(stats["dispatch_clusters"]["peak_index"], 8110)
            self.assertEqual(stats["gap_context"]["50000"]["gaps"], gaps)
            during = case[key + "_in_dispatch"]["stats"]["c1"]
            self.assertEqual(during["gap_context"]["50000"]["gaps"], 0)
            self.assertGreater(during["dispatch_ns"]["maximum"], 800)

    def test_bad_event_inputs(self):
        for pauses in (((8, 1),), ((-1, 1),), ((2, -1),), ((1, 0),), ((3, 10), (3, 20)),
                       ((True, 1),), ((3, True),), ((2, 1.5),)):
            with self.subTest(pauses=pauses):
                with self.assertRaisesRegex(ValueError, "invalid or repeated pause"):
                    rows_on_clock(10**6, 8, pauses, 95, 100)
        for reply, terminal in ((0, 100), (110, 100), (100, -1), (10.5, 100)):
            with self.subTest(reply=reply, terminal=terminal):
                with self.assertRaises(ValueError):
                    rows_on_clock(10**6, 8, (), reply, terminal)

    def test_shift_duplicate_omission_overlap_and_wrong_c1_time_rejected(self):
        with self.assertRaisesRegex(ValueError, "ledger cardinality"):
            read_virtual([], 10**6, 8)
        control = [list(row) for row in rows_on_clock(10**6, 8, ((0, 5000),), 95, 100)]
        for label in ("deadline", "duplicate", "omission", "overlap", "reply"):
            rows = copy.deepcopy(control)
            if label == "deadline":
                rows[1][0] -= 1
            elif label == "duplicate":
                rows[2] = rows[1][:]
            elif label == "omission":
                del rows[3]
            elif label == "overlap":
                rows[1][1] = rows[0][3] - 1
            elif label == "reply":
                rows[1][2] = rows[1][3] + 1
            with self.subTest(label=label), self.assertRaises(ValueError):
                read_virtual(rows, 10**6, 8)
        bad_c1 = [list(row) for row in rows_on_clock(0, 8, ((1, 5000),), 95, 100)]
        bad_c1[1][0] -= 1
        with self.assertRaisesRegex(ValueError, "inflight_1 must time from call start"):
            read_virtual(bad_c1, 0, 8)


if __name__ == "__main__":
    unittest.main()

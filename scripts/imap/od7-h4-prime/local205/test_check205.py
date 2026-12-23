"""Synthetic checks of the §205 parent clock and gap accounting."""
import copy
import unittest

from check205 import check_series


def sample(number, *, first_ready_late=False):
    mode = "ABBABAAB"[number - 1]
    rows = []
    events = []
    gaps = [80 + i for i in range(23)]
    for index in range(1, 25):
        ready = events[-1]["checked_ns"] + 7 if events else 999_999_980
        target = rows[-1]["outer_finish_ns"] + gaps[index - 2] if mode == "A" and rows else None
        if index == 2 and first_ready_late:
            ready = target + 9
        issue = max(ready, target or 0) + 2
        start = issue + 4
        end = start + 11
        rows.append(dict(index=index, outer_start_ns=start, outer_finish_ns=end,
                         before=dict(wall_ns=issue + 1), after=dict(wall_ns=end + 1)))
        events.append(dict(series=number, mode=mode, index=index, ready_ns=ready, target_ns=target,
                           issue_ns=issue, received_ns=end + 3, stored_ns=end + 8, checked_ns=end + 14))
    return rows, events, gaps


class Check205Tests(unittest.TestCase):
    def test_complete_order_and_clock_rollover(self):
        for number in range(1, 9):
            with self.subTest(number=number):
                rows, events, gaps = sample(number)
                measured = check_series(number, rows, events, gaps)
                self.assertEqual(len(measured), 23)
                self.assertEqual(measured[-1]["index"], 24)
                self.assertEqual(sum(r["observed_gap_ns"] for r in measured),
                                 rows[-1]["outer_finish_ns"] - rows[0]["outer_start_ns"]
                                 - sum(r["outer_finish_ns"] - r["outer_start_ns"] for r in rows))
                self.assertTrue(all(r["remaining_ns"] == 0 for r in measured))
                self.assertLess(events[0]["ready_ns"], 10**9)
                self.assertGreater(events[0]["checked_ns"], 10**9)

    def test_gap_decomposition(self):
        a = check_series(1, *sample(1))[0]
        self.assertEqual(a["observed_gap_ns"], 86)
        self.assertEqual([a[k] for k in ("prev_finish_to_receive_ns", "store_ns", "check_ns", "prepare_ns",
                                         "hold_ns", "dispatch_ns", "startup_ns")], [3, 5, 6, 7, 59, 2, 4])
        self.assertEqual((a["issue_late_ns"], a["start_late_ns"]), (2, 6))
        b = check_series(2, *sample(2))[0]
        self.assertEqual((b["observed_gap_ns"], b["hold_ns"], b["dispatch_ns"]), (27, 0, 2))
        self.assertIsNone(b["issue_late_ns"])

    def test_ready_after_target(self):
        a = check_series(1, *sample(1, first_ready_late=True))[0]
        self.assertEqual((a["hold_ns"], a["dispatch_ns"], a["issue_late_ns"]), (0, 2, 11))

    def test_corrupt_chronology(self):
        rows, events, gaps = sample(1)
        changes = (
            (0, "series", 2, "series"),
            (0, "index", 2, "index"),
            (0, "mode", "B", "mode"),
            (0, "stored_ns", True, "invalid stored_ns"),
            (0, "target_ns", 1, "target"),
            (1, "ready_ns", events[0]["checked_ns"] - 1, "before check"),
            (1, "issue_ns", events[1]["target_ns"] - 1, "early issue"),
            (1, "target_ns", events[1]["target_ns"] + 1, "target"),
            (1, "issue_ns", rows[1]["outer_start_ns"] + 1, "boundaries"),
            (1, "received_ns", rows[1]["outer_finish_ns"], "boundaries"),
            (1, "stored_ns", events[1]["received_ns"] - 1, "boundaries"),
            (1, "checked_ns", events[1]["stored_ns"] - 1, "boundaries"),
        )
        for index, key, value, reason in changes:
            with self.subTest(index=index, key=key, expected=reason):
                altered = copy.deepcopy(events)
                altered[index][key] = value
                with self.assertRaisesRegex(ValueError, reason):
                    check_series(1, rows, altered, gaps)

    def test_reject_incomplete_or_corrupt_reference(self):
        rows, events, gaps = sample(1)
        for args in ((1, rows[:-1], events, gaps), (1, rows, events[:-1], gaps),
                     (1, rows, events, gaps[1:]), (1, rows, events, [True] + gaps[1:]),
                     (9, rows, events, gaps), (1, rows[::-1], events, gaps)):
            with self.subTest(number=args[0], row_count=len(args[1]), event_count=len(args[2])):
                with self.assertRaises(ValueError):
                    check_series(*args)


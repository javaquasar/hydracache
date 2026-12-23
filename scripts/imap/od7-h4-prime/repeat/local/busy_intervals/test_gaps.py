import hashlib
import json
from pathlib import Path
from random import Random
import tarfile
import unittest

from gaps import Timeline


class TimelineTests(unittest.TestCase):
    def test_idle_slot_and_idle_between_calls(self):
        empty = Timeline([]).window(0, 20)
        self.assertEqual((empty["idle_ns"], empty["busy_ns"], empty["area_ns"]), (20, 0, 0))
        self.assertEqual((empty["gap_count"], empty["top1_ns"], empty["top5_ns"]), (0, 0, 0))
        self.assertEqual(empty["top5"], [])
        self.assertIsNone(empty["rate_hz"])
        self.assertIsNone(empty["after_hz"])

        timeline = Timeline([(3, 10, 12), (1, 2, 4)])
        self.assertEqual(timeline.gaps, [(2, 4), (10, 12)])
        window = timeline.window(0, 20)
        self.assertEqual((window["idle_ns"], window["one_ns"], window["multi_ns"]), (16, 4, 0))
        self.assertEqual(window["top1_ns"], 2)

    def test_incoming_calls_do_not_split_a_service_pause(self):
        calls = [(2, 8, 31), (0, 0, 10), (4, 6, 11), (1, 25, 32)]
        timeline = Timeline(calls)
        self.assertEqual(timeline.gaps, [(0, 10), (10, 11), (11, 31), (31, 32)])
        window = timeline.window(0, 35)
        self.assertEqual((window["starts"], window["replies"], window["peak"]), (4, 4, 3))
        self.assertEqual((window["idle_ns"], window["one_ns"], window["multi_ns"]), (3, 21, 11))
        self.assertEqual((window["area_ns"], window["area_intersection_ns"]), (45, 45))
        self.assertEqual((window["gap_count"], window["top1_ns"], window["top5_ns"]), (4, 20, 32))
        self.assertEqual(window["removed_replies"], 2)
        self.assertEqual(window["rate_hz"], 4e9 / 32)
        self.assertEqual(window["after_hz"], 2e9 / 12)
        self.assertEqual(window, Timeline(list(reversed(calls))).window(0, 35))

    def test_uniform_slowdown_and_earliest_tied_gap(self):
        calls = [(i, 0, t) for i, t in enumerate(range(5, 35, 5))]
        window = Timeline(calls).window(0, 30)
        self.assertEqual((window["gap_count"], window["top1_ns"], window["top5_ns"]), (6, 5, 25))
        self.assertEqual([gap["left_ns"] for gap in window["top5"]], [0, 5, 10, 15, 20])
        self.assertEqual(window["removed_replies"], 1)
        self.assertEqual(window["rate_hz"], window["after_hz"])
        self.assertEqual(Timeline(calls).window(1, 30)["top5"][0]["left_ns"], 5)

    def test_reply_bursts_count_every_boundary_reply(self):
        timeline = Timeline([(0, 0, 4), (1, 3, 4), (2, 0, 9), (3, 2, 9),
                             (4, 4, 9), (5, 4, 4)])
        self.assertEqual(timeline.starts, [0, 0, 2, 3, 4, 4])
        self.assertEqual(timeline.replies, [4, 4, 4, 9, 9, 9])
        self.assertEqual(timeline.gaps, [(0, 4), (4, 9)])
        window = timeline.window(0, 9)
        self.assertEqual((window["peak"], window["replies"], window["removed_replies"]), (4, 6, 6))
        self.assertEqual(window["after_hz"], 0)
        left_edge = timeline.window(4, 9)
        self.assertEqual((left_edge["pending_L"], left_edge["starts"], left_edge["replies"]), (3, 0, 3))
        self.assertEqual(left_edge["removed_replies"], 3)
        self.assertIsNone(left_edge["after_hz"])

    def test_event_at_right_boundary_updates_pending_but_not_occupancy(self):
        timeline = Timeline([(2, 0, 5), (7, 5, 10), (1, 5, 8), (9, 5, 5)])
        first = timeline.window(0, 5)
        self.assertEqual((first["starts"], first["replies"], first["pending_L"], first["pending_R"]),
                         (4, 2, 0, 2))
        self.assertEqual((first["peak"], first["one_ns"], first["multi_ns"], first["area_ns"]), (1, 5, 0, 5))
        self.assertEqual(first["removed_replies"], 2)
        self.assertEqual(first["top5"][0], dict(full_left_ns=0, full_right_ns=5, left_ns=0, right_ns=5,
                                              duration_ns=5, left_censored=False, right_censored=False))
        second = timeline.window(5, 8)
        self.assertEqual((second["starts"], second["replies"], second["pending_L"], second["pending_R"]),
                         (0, 1, 2, 1))

    def test_zero_duration_events_are_counted_at_origin(self):
        first = Timeline([(0, 0, 0), (1, 0, 5)]).window(0, 5)
        self.assertEqual((first["starts"], first["replies"], first["peak"], first["pending_L"]), (2, 2, 1, 0))
        self.assertEqual(first["removed_replies"], 2)
        self.assertIsNone(first["after_hz"])
        instant = Timeline([(0, 0, 0)]).window(0, 5)
        self.assertEqual((instant["starts"], instant["replies"], instant["peak"], instant["gap_count"]),
                         (1, 1, 0, 0))
        self.assertIsNone(instant["rate_hz"])

    def test_partial_window_censors_both_edges_of_original_gap(self):
        timeline = Timeline([(0, 5, 40), (1, 12, 41)])
        window = timeline.window(10, 30)
        self.assertEqual((window["starts"], window["replies"], window["pending_L"], window["pending_R"]),
                         (1, 0, 1, 2))
        self.assertEqual((window["busy_ns"], window["area_ns"], window["rate_hz"]), (20, 38, 0))
        self.assertEqual(window["top5"], [dict(full_left_ns=5, full_right_ns=40, left_ns=10, right_ns=30,
                                              duration_ns=20, left_censored=True, right_censored=True)])
        right_slice = timeline.window(0, 30)["top5"][0]
        self.assertFalse(right_slice["left_censored"])
        self.assertTrue(right_slice["right_censored"])
        left_slice = timeline.window(30, 40)["top5"][0]
        self.assertTrue(left_slice["left_censored"])
        self.assertFalse(left_slice["right_censored"])
        self.assertEqual(timeline.window(40, 41)["gap_count"], 1)

    def test_rank_gaps_after_clipping(self):
        timeline = Timeline([(5, 0, 100), (1, 98, 120), (7, 110, 150)])
        window = timeline.window(95, 122)
        self.assertEqual([(gap["left_ns"], gap["right_ns"]) for gap in window["top5"]],
                         [(100, 120), (95, 100), (120, 122)])
        self.assertEqual((window["top1_ns"], window["top5_ns"], window["removed_replies"]), (20, 27, 2))

    def test_invalid_calls_and_windows(self):
        for calls in ([(0, 0, 1), (0, 1, 2)], [(0, 2, 1)], [(0, -1, 1)],
                      [(-1, 2, 3)], [(False, 1, 2)], [(0, 0, None)], [(0, 0, 1.0)]):
            with self.subTest(calls=calls), self.assertRaises(ValueError):
                Timeline(calls)
        timeline = Timeline([])
        for start, end in ((-1, 0), (0, 0), (3, 2), (0, 1.0), (False, 1)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                timeline.window(start, end)

    def test_integer_timestamps_against_direct_slot_occupancy(self):
        rng = Random(167)
        for _ in range(100):
            calls = [(i, *sorted(rng.choices(range(13), k=2))) for i in range(rng.randrange(16))]
            rng.shuffle(calls)
            timeline = Timeline(calls)
            a, b = sorted(rng.sample(range(15), 2))
            window = timeline.window(a, b)
            full_q = [sum(start <= t < reply for _, start, reply in calls) for t in range(15)]
            q = full_q[a:b + 1]
            expected = (q[:-1].count(0), q[:-1].count(1), sum(n > 1 for n in q[:-1]),
                        max(q[:-1]), sum(q[:-1]), q[0] if a else 0, q[-1])
            fields = ("idle_ns", "one_ns", "multi_ns", "peak", "area_ns", "pending_L", "pending_R")
            self.assertEqual(tuple(window[k] for k in fields), expected)
            self.assertEqual(window["area_intersection_ns"], expected[4])
            response_times = [reply for _, _, reply in calls]
            full_gaps = []
            for t, depth in enumerate(full_q):
                if depth and (not t or not full_q[t - 1] or t in response_times):
                    next_reply = min(reply for reply in response_times if reply > t)
                    full_gaps.append((t, next_reply))
            self.assertEqual(timeline.gaps, full_gaps)
            clipped = [(max(a, l), min(b, r)) for l, r in full_gaps if a < r and l < b]
            ranked = sorted(clipped, key=lambda gap: (gap[0] - gap[1], gap[0]))
            self.assertEqual(window["gap_count"], len(ranked))
            self.assertEqual([(gap["left_ns"], gap["right_ns"]) for gap in window["top5"]], ranked[:5])
            removed = sum(reply in ranked[0] and (a < reply <= b or reply == a == 0)
                          for reply in response_times) if ranked else 0
            self.assertEqual(window["removed_replies"], removed)

    def test_exact_area_and_clipping_at_large_integer_timestamps(self):
        origin = 2 ** 60
        timeline = Timeline([(0, origin, origin + 4), (1, origin + 1, origin + 3)])
        window = timeline.window(origin + 1, origin + 4)
        self.assertEqual((window["area_ns"], window["area_intersection_ns"], window["top1_ns"]), (5, 5, 2))

    def test_real_c06_archive_first_second_and_drain(self):
        root = Path(__file__).resolve().parents[6]
        archive = root / "target/od7-pipeline-075/section-165/runs/c06-one-forward.tar.gz"
        if not archive.is_file():
            self.skipTest("local section-165 C06 archive unavailable")
        self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(),
                         "45e0747a759bb8bc204062330c1b3a2aef16c903507bb8bfc672f65ff55eab98")
        with tarfile.open(archive, "r:gz") as tar, tar.extractfile("evidence/block-000.json") as member:
            phase = json.load(member)["measurement"]
        rows = phase["phase"]["attempts"]
        self.assertEqual(phase["phase"]["first_failure_id"], 2578)
        pending, starts, replies = [], 0, 0
        for slot in (0, 1, 2):
            calls = [(row["id"], row["primary"]["start_ns"], row["primary"]["reply_ns"])
                     for row in rows if row["owner_slot"] == slot and row["primary"]["reply_ns"] is not None]
            timeline = Timeline(calls)
            cutoff = 1_000_000_000
            first = timeline.window(0, cutoff)
            pending.append(first["pending_R"])
            starts += first["starts"]
            replies += first["replies"]
            for a, b in ((0, cutoff), (cutoff, phase["window_end_ns"]),
                         (phase["window_end_ns"], phase["phase"]["elapsed_ns"])):
                actual = timeline.window(a, b)
                self.assertEqual(actual["area_ns"],
                                 sum(max(0, min(b, r) - max(a, s)) for _, s, r in calls))
                self.assertEqual(actual["area_intersection_ns"], actual["area_ns"])
                self.assertEqual(actual["busy_ns"], sum(max(0, min(b, r) - max(a, l)) for l, r in timeline.gaps))
            self.assertEqual(timeline.window(0, phase["phase"]["elapsed_ns"])["pending_R"], 0)
        self.assertEqual(pending, [289, 268, 101])
        self.assertEqual((starts, replies), (1736, 1078))


if __name__ == "__main__":
    unittest.main()

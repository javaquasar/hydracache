import unittest

import resources
from offline import comparison


class LocalWindows(unittest.TestCase):
    def test_counter_split(self):
        points = [{"ticks": a} for a in (63, 117, 129)]
        deltas = resources.intervals(points, ("ticks",))
        self.assertEqual([deltas[k]["ticks"] for k in ("issue", "drain", "total")], [54, 12, 66])
        with self.assertRaises(ValueError):
            resources.intervals(points[::-1], ("ticks",))

    def test_outer_edges(self):
        group = dict(clock_start_mono_ns=500, window_end_ns=300, drain_end_ns=320)
        sample = lambda x: dict(read_begin_mono_ns=x, read_end_mono_ns=x+2)
        self.assertEqual(resources.bounds([sample(i) for i in [490, 800, 822]], group),
                         [[-10,-8], [0,2], [2,4]])
        for sequence in ([490, 799, 821], [490, 810, 819], [500, 822, 823]):
            with self.assertRaises(ValueError):
                resources.bounds([sample(i) for i in sequence], group)

    def test_no_counter_join_on_tid_reuse(self):
        old = resources.tasks({"tasks":[{"tid": 6, "start_ticks": 5}]})
        new = resources.tasks({"tasks":[{"tid": 6, "start_ticks": 9}]})
        self.assertFalse(old.keys() & new.keys())
        with self.assertRaises(ValueError):
            resources.tasks({"tasks":[{"tid":6,"start_ticks":5}]*2})

    def test_read_overlaps_are_not_samples(self):
        sample = lambda a, b: dict(begin_ns=a, end_ns=b)
        probe = dict(samples=[sample(4,6),sample(10,11),sample(12,21)])
        data = resources.probe_slice(dict(clock_start_mono_ns=5, window_end_ns=15), probe, {})
        self.assertEqual(data["samples"], 1)
        self.assertIn("unavailable", data)

    def test_incomplete_cost_control(self):
        a = dict(order="ABBABAAB", tag="a")
        b = dict(order="ABBABAAB", tag="b", stop={})
        self.assertEqual(comparison(a, b)["status"], "incomplete")
        with self.assertRaises(ValueError):
            comparison(a, dict(b, order="BAABABBA"))


if __name__ == "__main__":
    unittest.main()

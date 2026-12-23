"""Cross-slot controls and the distinction between concentrated and sustained shortfalls."""
import unittest

from gaps import Timeline
from flow import NS, HALF, common_pauses, evaluate, intersect, rank_exposure, runs, shared_window

MS = 1_000_000


def demand(reply_times, count):
    # All calls outstanding from origin. Extra calls end after this 500 ms interval.
    times = reply_times + [NS]*(count-len(reply_times))
    return Timeline([(i, 0, t) for i,t in enumerate(times)]).window(0, HALF)


class RateControls(unittest.TestCase):
    def test_equal_counts_different_spacing(self):
        # Both admit 100, answer 80 and leave 20 pending, with continuous demand.
        even = evaluate(demand([i*6*MS for i in range(1,81)], 100), HALF)
        pause = evaluate(demand([150*MS+i*4*MS for i in range(1,81)], 100), HALF)
        self.assertEqual(even["pending_R"], pause["pending_R"])
        self.assertEqual((even["rate_hz"], pause["rate_hz"]), (160,160))
        self.assertTrue(even["robust1"])
        self.assertTrue(even["robust5"])
        self.assertFalse(pause["robust1"])
        self.assertTrue(pause["sensitive"])
        self.assertEqual(pause["removed_replies"], 1)
        self.assertGreaterEqual(pause["after_hz"], 200)

    def test_boundaries_and_small_exposure(self):
        edge = evaluate(demand([50*MS, 50*MS, 250*MS, 400*MS, HALF], 8), HALF)
        self.assertEqual(edge["removed_replies"], 3)
        self.assertEqual(edge["mode"], "boundary_dependent")
        self.assertLess(edge["after_hz"], edge["starts_hz"])
        self.assertGreater(edge["upper1_hz"], edge["starts_hz"])
        empty = evaluate(Timeline([]).window(0, HALF), HALF)
        self.assertIsNone(empty["upper1_hz"])
        self.assertFalse(empty["robust1"])
        single = evaluate(demand([], 8), HALF)
        self.assertIsNone(single["after_hz"])
        self.assertEqual(single["mode"], "short_exposure")

    def test_consecutive_bins_only(self):
        def row(n, good=True):
            return dict(kind="regular", a_ns=HALF*n, b_ns=HALF*(n+1), slots=[
                dict(robust1=good, starts=101, replies=100, pending_L=n, pending_R=n+1)])
        seq = [row(0), row(1), row(2), row(3,False), row(4), row(6), row(7)]
        seq[-1]["b_ns"] -= 1
        self.assertEqual([(x["a_ns"], x["b_ns"]) for x in runs(seq,0,"robust1")],[(0,3*HALF)])

    def test_contact_and_leader_activity(self):
        self.assertEqual(list(intersect([(0,3),(8,12)],[(3,8)])), [])
        f0 = Timeline([(0, 0, 20*MS)])
        f1 = Timeline([(1, 5*MS, 30*MS)])
        leader = Timeline([(0, MS,5*MS), (1, 6*MS,13*MS), (2,18*MS,20*MS)])
        lines = [f0,f1,leader]
        pauses = common_pauses(lines)
        view = shared_window(lines, pauses, 0,30*MS)["10"]
        self.assertEqual(view["coincident_ns"], 15*MS)
        self.assertEqual(view["leader_replies"], 1)
        self.assertEqual(view["leader_busy_ns"], 9*MS)
        self.assertEqual(view["three_ns"], 0)
        part = shared_window(lines, pauses, 13*MS,17*MS)["10"]
        self.assertEqual(part["coincident_ns"], 4*MS)
        self.assertEqual(part["leader_replies"], 0)
        self.assertEqual(part["leader_busy_ns"], 0)

    def test_clock_and_clip(self):
        lines = [Timeline([(0,0,t*MS)]) for t in (15,19,21)]
        both = common_pauses(lines)
        result = shared_window(lines,both,4*MS,12*MS)
        self.assertEqual(result["10"]["three_ns"], 8*MS)
        self.assertEqual(result["20"]["coincident_ns"], 0)
        self.assertEqual(result["10"]["leader_replies"], 0)

    def test_same_id_beyond_boundary(self):
        lines = [Timeline([(1,NS+1,NS+11),(0,NS,NS+4)]),Timeline([]),Timeline([])]
        row = dict(id=1,owner_slot=0,scheduled_ns=NS-5,primary=dict(start_ns=NS+1,reply_ns=NS+11))
        item = rank_exposure(lines,row,NS+8)
        self.assertTrue(item["late"] and item["start_after_second"] and item["drained"])
        self.assertEqual((item["max_gap_ns"],item["interior_replies"],item["sdk_duration_ns"]),(7,1,10))

    def test_long_exposure_uses_whole_gap(self):
        from flow import long_exposure
        line = Timeline([(0,2*MS,22*MS), (1,7*MS,26*MS)])
        a, b = 15*MS, 25*MS
        slot = evaluate(line.window(a,b), b-a)
        result = long_exposure(line, a, b, slot)
        self.assertEqual(result["20"]["long_ns"], 7*MS)
        self.assertFalse(result["20"]["enough"])
        self.assertFalse(result["20"]["below"])
        self.assertEqual(result["5"]["pieces"], 1)

    def test_corruption(self):
        sample = demand([2*MS], 2)
        for key in ("area_ns", "pending_R", "busy_ns", "rate_hz"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                evaluate(dict(sample, **{key: sample[key]+1}), HALF)


if __name__ == "__main__":
    unittest.main()

"""Cross-width selection must use matched horizons and slot-level backlog."""
import unittest
from comparison import completions, compare, complete_windows, pressure, summarize


class Comparison(unittest.TestCase):
    def test_strictly_shared_backlog(self):
        blocks=[dict(intervals=[dict(slot=0,one=[0,5,4,1],two=[8,4,10,2]),
                                dict(slot=1,one=[1,4,3,2],two=[3,6,6,3]),
                                dict(slot=2,one=[9,2,6,5],two=[8,2,6,4])])]
        self.assertEqual(completions(blocks,0)["n"],3)
        x=completions(blocks,1)
        self.assertEqual((x["n"],x["more_at_two"],x["one"]["replies"],x["two"]["replies"]),(2,1,9,12))
        self.assertEqual(completions(blocks,8)["n"],1)
        self.assertEqual(completions(blocks,1,0)["n"],0)
        self.assertIsNone(completions(blocks,1,0)["one"]["replies_per_slot_second"])

    def test_conservation(self):
        with self.assertRaises(ValueError):
            completions([dict(intervals=[dict(slot=0,one=[3,2,1,4],two=[4,5,6,4])])],0)

    def test_truncate_to_shared_windows(self):
        v=[dict(begin_ns=i*500000000, end_ns=(i+1)*500000000) for i in range(15)]
        v.insert(2,dict(begin_ns=999900000,end_ns=1000000000))
        self.assertEqual(len(complete_windows(dict(intervals=v))),14)
        self.assertEqual(summarize([]), dict(n=0))

    def test_different_slot_lane_peaks(self):
        slot=lambda n:dict(peak_pending=n)
        x=dict(all=dict(peak_pending=9,starts=5,replies=6,surplus=-1,pending_end=5,max_pending_age_ns=99),
               slots=[slot(6),slot(4),slot(3)],lanes=[slot(3),slot(3),slot(3),slot(1),slot(2),slot(1)],
               all_slots_deficit=False,all_lanes_deficit=False)
        out=pressure([x])
        self.assertEqual((out["peak"],out["peak_slot"],out["peak_lane"],out["recovery"]),(9,6,3,1))
        self.assertIsNone(pressure([]))
        self.assertEqual(compare([(1,2),(2,2),(3,2)])["equal"],1)

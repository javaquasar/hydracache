import unittest

from overlap import annotate, describe


def call(ident, start, end, older=0, ties=0, slot=0, block=0):
    return dict(block=block,slot=slot,id=ident,sdk_start_ns=start,sdk_reply_ns=end,
                pre_sdk_ns=5,reply_from_sdk=end-start,reply_from_schedule=end-start+5,
                producer_lag_ns=2,older_unanswered=older,coincident_starts=ties,slice_slot_surplus=1)


class OverlapTests(unittest.TestCase):
    def test_strictly_earlier_on_same_block_and_slot(self):
        rows = [call(0,20,45), call(1,25,55,1), call(2,30,40,2),
                call(3,30,50,slot=1), call(4,30,50,block=1), call(5,55,70)]
        annotate(rows)
        self.assertEqual([x["overlap_ns"] for x in rows],[0,20,10,0,0,0])
        self.assertEqual([x["remaining_ns"] for x in rows],[25,10,0,20,20,15])
        self.assertTrue(rows[2]["earlier_outlasted"])
        self.assertEqual(describe(rows)["empty_count"],4)

    def test_start_ties_excluded_from_both_earlier_and_empty(self):
        rows = [call(0,30,70,ties=1),call(1,30,40,ties=1),call(2,41,90,1)]
        annotate(rows)
        self.assertEqual([x["overlap_ns"] for x in rows],[0,0,29])
        self.assertEqual(describe(rows)["empty_count"],0)
        self.assertEqual(describe(rows)["growing_count"],1)

    def test_counter_and_split_must_agree(self):
        with self.assertRaises(ValueError):
            annotate([call(0,30,70),call(1,50,90)])
        with self.assertRaises(ValueError):
            annotate([dict(call(0,30,70),pre_sdk_ns=10)])

    def test_rank_with_repeated_latency(self):
        rows = [call(i,10*i,10*i+7) for i in range(100)]
        annotate(rows)
        stat = describe(rows)
        self.assertEqual(stat["rank"]["id"],98)
        self.assertEqual((stat["tail"],stat["earlier"],stat["sdk_dominant"]),(1,0,1))

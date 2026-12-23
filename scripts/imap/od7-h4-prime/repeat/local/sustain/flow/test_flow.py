"""Exercise exact window edges, conservative gaps, and startup exclusions."""

import unittest
from inputs import Call
from metrics import Slot, grids, episodes, summarize

M = 1_000_000


def call(ident, admit, start, reply, reap):
    return Call(ident,0,admit*M,start*M,start*M,reply*M,reply*M,reap*M)


class FlowTests(unittest.TestCase):
    def test_before_sdk_and_after_reply_accounted_against_permits(self):
        slot=Slot([call(0,0,250,500,700),call(1,240,600,700,780),call(2,500,900,930,940)])
        a,b = slot.evaluate(0,500*M),slot.evaluate(500*M,940*M)
        self.assertEqual((a["admit_count"],a["start_count"],a["reply_count"],a["reap_count"]),(3,1,1,0))
        self.assertEqual((a["pending_right"],a["before_worker_right"],a["before_reap_right"]),(3,2,1))
        self.assertEqual((b["pending_left"],b["pending_right"],b["start_count"],b["reap_count"]),(3,0,2,3))
        self.assertEqual(a["busy_ns"]+b["busy_ns"],380*M)

    def test_queued_work_without_reply_for_full_window(self):
        slot=Slot([call(0,0,0,700,720),call(1,200,300,800,860)])
        row=slot.evaluate(0,500*M)
        self.assertEqual((row["growth_sdk"],row["busy_ns"],row["longest_gap_ns"]),(2,500*M,500*M))
        self.assertTrue(row["raw_deficit"])
        self.assertFalse(row["gap_resistant"]) # No informative exposure after removing the pause.
        self.assertIsNone(row["gap_removed_upper_hz"])
        self.assertTrue(row["longest_gap_right_censored"])

    def test_robust_growth_even_with_all_replies_retained(self):
        calls=[call(0,0,0,800,910)]
        calls += [call(i+1,i*20,i*20,800+i,920+i) for i in range(24)]
        calls += [call(30+i,0,0,i*50,i*50+20) for i in range(1,11)]
        row=Slot(calls).evaluate(0,500*M)
        self.assertTrue(row["gap_resistant"])
        self.assertEqual(row["adjusted_busy_ns"],450*M)
        self.assertEqual(row["gap_removed_upper_hz"],22.222222)

    def test_exact_floor_and_clipped_prefix(self):
        rows=list(grids(978*M, 2476*M))
        self.assertIn(("prefix_900ms",0,900*M,True),rows)
        self.assertIn(("regular",500*M,978*M,False),rows)
        self.assertIn(("shifted",250*M,750*M,True),rows)
        self.assertIn(("shifted",750*M,978*M,False),rows)
        self.assertIn(("drain",978*M,2476*M,True),rows)
        self.assertNotIn(("prefix_900ms",0,900*M,True),list(grids(899*M,910*M)))

    def test_adjacency_requires_two_complete_windows(self):
        def form(i,a,b,complete=True,robust=True):
            return dict(grid=i, begin_ns=a*M,end_ns=b*M,complete_window=complete,
                        gap_resistant=robust,growth_sdk=5,start_count=10,reply_count=5)
        rows=[form("regular",0,500),form("regular",500,1000),form("regular",1000,1300,False),
              form("shifted",250,750),form("shifted",750,1250,True,False),form("regular",1500,2000)]
        result=list(episodes(rows,"regular","gap_resistant"))
        self.assertEqual(len(result),1)
        self.assertEqual((result[0]["duration_ns"],result[0]["growth_sdk"]),(1000*M,10))
        self.assertFalse(list(episodes(rows,"shifted","gap_resistant")))

    def test_cut_complete_matches_current_phase_and_respects_exclusion(self):
        w=dict(tag="p01",block=0,grid="regular",duration_ns=500*M,phase_complete=False,
               waiting_sdk_left=3,busy_ns=500*M,start_hz=600,reply_hz=350,adjusted_busy_ns=490*M,
               gap_removed_upper_hz=357, gap_resistant=True, growth_sdk=100, complete_window=True)
        cases=[dict(tag="p01"),dict(tag="p04")]
        a=summarize("P-off","measurement","regular",0,[w],[],cases)
        self.assertEqual((a["eligible_positions"],a["positions_sampled"],a["complete_blocks_sampled"]),(2,1,0))
        self.assertEqual(a["continuous_backlog_completion_min_hz"],350)
        b=summarize("P-off","measurement","regular",0,[w],[],cases,excluded="p01")
        self.assertEqual((b["positions_sampled"],b["windows"]),(0,0))
        self.assertIsNone(b["completion_min_hz"])


if __name__=="__main__":
    unittest.main()

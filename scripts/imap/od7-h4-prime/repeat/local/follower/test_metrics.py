"""Synthetic checks of joins, interval cuts and deliberately inconsistent observations."""
import unittest
from metrics import Slot, Occupied, offsets, stages
from detail import service_gap, busy_islands
from replay import enqueue_marks, join


class Offline(unittest.TestCase):
    def setUp(self):
        self.calls = [dict(id=4, slot=0, start=0, reply=100), dict(id=1, slot=0, start=10, reply=80)]
        self.rows = [dict(id=1, dispatch=110, done=150, poll=165, begin=115, read_state=143),
                     dict(id=4, dispatch=155, done=187, poll=190, begin=156, read_state=170)]

    def test_permutation_is_joined_by_id(self):
        self.assertEqual(offsets(self.calls, self.rows, True), (90,100))
        changed = [dict(r, id=i) for r, i in zip(self.rows, (4,1))]
        # Even a wrong pairing can leave a singleton offset. Timestamps alone cannot identify calls.
        self.assertEqual(offsets(self.calls, changed, True), (110,110))
        tighter = [self.calls[0],dict(self.calls[1], reply=79)]
        self.assertEqual(offsets(tighter, self.rows, True), (90,100))
        with self.assertRaisesRegex(ValueError, "clock"):
            offsets(tighter, changed, True)

    def test_no_assignment_without_mapping(self):
        missing = [dict(r,id=None) for r in self.rows]
        model = Slot(self.calls, missing, False)
        self.assertEqual(model.mapping, {})
        self.assertEqual((model.lo,model.hi),(90,110))
        with self.assertRaisesRegex(ValueError, "binding"):
            offsets(self.calls,self.rows,False)
        with self.assertRaisesRegex(ValueError, "mapping"):
            offsets(self.calls,missing,True)

    def test_grpc_narrows_bounds(self):
        grpc = [dict(r,request=r["start"]+2,decoded=r["reply"]-2) for r in self.calls]
        self.assertEqual(offsets(grpc, self.rows, True), (92,98))

    def test_conflicting_clocks_rejected(self):
        with self.assertRaisesRegex(ValueError, "clock"):
            offsets(self.calls,[self.rows[0],dict(self.rows[1],poll=201)],True)

    def test_integral_matches_direct_clipping(self):
        data = Occupied(self.rows,"dispatch","done")
        for a,b in [(100,250),(115,171),(150,155),(140,144),(153,153),(170,205)]:
            expected = sum(max(0,min(r["done"],b)-max(a,r["dispatch"])) for r in self.rows)
            self.assertEqual(data.in_window(a,b),expected)
        with self.assertRaisesRegex(ValueError, "overlap"):
            Occupied([self.rows[0],dict(self.rows[1],dispatch=149)],"dispatch","done")

    def test_no_completion_while_busy(self):
        model = Slot(self.calls,self.rows,True)
        self.assertEqual(busy_islands(model.timeline),[(0,100)])
        gap = service_gap(model, [(123,180)])
        self.assertEqual((gap["no_done_ns"],gap["gap_service"],gap["gap_read"]),(30,25,14))
        self.assertEqual(service_gap(model,[(22,15)]),dict(guaranteed_ns=0))
        pair = service_gap(model,[(110,115),(168,177)])
        self.assertEqual(pair["no_done_ns"],9)

    def test_disjoint_not_idle(self):
        from gaps import Timeline
        self.assertEqual(busy_islands(Timeline([(0,2,4),(1,3,7),(2,19,21)])),[(2,7),(19,21)])

    def test_bad_generation_and_duplicate_queue_event(self):
        row = b"10\thc2_reply_enqueued\t0\t75001\t2\t\n"
        self.assertEqual(enqueue_marks([row]),{(75001,2):10})
        for slices in ([row+row],[b"",row]):
            with self.assertRaisesRegex(ValueError,"witness"):
                enqueue_marks(slices)

    def test_unmatched_correlation(self):
        row = dict(slot=0,event="hc2_dispatch",fields=["75001","3"])
        with self.assertRaisesRegex(ValueError,"key mismatch"):
            join([row],None,[{}],{(75001,4):1},{})
        with self.assertRaisesRegex(ValueError,"duplicate"):
            join([row,row],None,[],{},{})
        with self.assertRaisesRegex(ValueError,"generation"):
            join([dict(row,slot=1)],None,[],{},{})

    def test_no_cross_clock_subtraction(self):
        r = dict(self.rows[0],slot=0,heartbeat_0=None,heartbeat_1=None,ack_0=None,ack_1=None,
                 forward=120, request_step=250000, answer=250015)
        self.assertEqual(stages(r)["paired_unattributed"],8)
        r.update(request_step=200,answer=199)
        self.assertEqual(stages(r)["request_step_to_response_tx"],-1)
        r["answer"] = None
        self.assertNotIn("paired_unattributed", stages(r))


if __name__ == "__main__":
    unittest.main()

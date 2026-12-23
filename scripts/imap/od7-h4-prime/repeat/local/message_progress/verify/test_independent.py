"""Positive and negative controls for the independent H6 auditor."""
import unittest
from independent import ack_matches, bridge, marks_by_context, one, ranges, trace_rows

CTX = "a" * 32
PAIR = "b" * 32


def trace(epoch=4, drop=0, closing=True, late=False):
    lines = [
        "od7-h6-v1\t11\t7\tclock\tgroup",
        "0\t0\tclock_origin\t-\t101\t100\t102",
        "42\t4\tclock_begin\t-\t101\t141\t144",
        f"45\t4\t{'late_event' if late else 'raft_read_begin'}\t{CTX}\t101\t7\t8\t3\t5",
    ]
    if closing:
        lines.append("55\t4\tclock_end\t-\t101\t155\t159")
    lines.append(f"-\t4\tblock_end\t-\t101\t{epoch+1}\t1\t{drop}")
    return ("\n".join(lines)+"\n").encode()


class H6Controls(unittest.TestCase):
    def test_exact_capture_and_clock(self):
        node, _, windows = trace_rows(trace(),11)
        self.assertEqual(node,7)
        self.assertEqual(windows[4],((100,102),[(4,(45,"raft_read_begin",CTX,101,("7","8","3","5")))]))

    def test_missing_receipt_late_event_and_drop(self):
        for log in (trace()[:-1],trace(closing=False),trace(late=True),trace(drop=1),trace(epoch=5)):
            with self.subTest(log=log):
                with self.assertRaises(ValueError):
                    trace_rows(log,11)

    def test_wrong_pid_and_clock_bounds(self):
        with self.assertRaisesRegex(ValueError,"wrong H6 process"):
            trace_rows(trace(),12)
        with self.assertRaisesRegex(ValueError,"empty clock"):
            trace_rows(trace().replace(b"141\t144",b"143\t144").replace(b"155\t159",b"159\t160"),11)

    def test_wire_identity_filter_and_duplicate(self):
        marker = 11,"http_send_submit",CTX,22,("MsgReadIndex","7","8","0","0","0")
        self.assertEqual(one([marker],"http_send_submit",("MsgReadIndex","7","8","0")),marker)
        for rows,term in (([marker],"3"),([marker,marker],"0")):
            with self.assertRaisesRegex(ValueError,"ambiguous or missing"):
                one(rows,"http_send_submit",("MsgReadIndex","7","8",term))

    def test_ack_advances_prior_context(self):
        ack = 54,"heartbeat_ack_step",PAIR,22,("4","9","8","3")
        generated = 57,"quorum_response_generated",CTX,22,("4","8","7","3","100",PAIR)
        self.assertEqual(ack_matches(ack,generated,7,8,"follower",3,100,{7,8,9}),(PAIR,4,9))
        for context,fields in ((CTX,ack[4]),(PAIR,("4","9","8","2")),(PAIR,("4","8","8","3")),
                               (PAIR,("4","99","8","3")),(PAIR,("5","9","8","3"))):
            with self.subTest(context=context,fields=fields):
                with self.assertRaisesRegex(ValueError,"decisive ACK identity"):
                    ack_matches(ack[:2]+(context,22,fields),generated,7,8,"follower",3,100,{7,8,9})
        with self.assertRaisesRegex(ValueError,"duplicate ACK sequence"):
            marks_by_context([(1,ack),(2,ack)])

    def test_clock_interval_includes_unresolved_order(self):
        self.assertEqual(bridge((100,),(20,),(100,105),(184,187)),[0,7])
        with self.assertRaisesRegex(ValueError,"backwards HTTP"):
            bridge((100,),(10,),(100,105),(184,187))

    def test_ranges_are_inclusive_without_gap_inference(self):
        self.assertEqual(ranges([2,4,1,7,3,9]),[[1,4],[7,7],[9,9]])


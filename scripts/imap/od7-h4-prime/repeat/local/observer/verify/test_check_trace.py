"""Synthetic gate, loss and interval checks for the binary observer reader."""
import unittest

from check_trace import (Event, ROW, acknowledgements, bind_ids, calculate_member, calculate_local,
                         candidates, check_receipt, match_proofs, observer_arm, owner_results, receipt)


def event(kind, ns, generation=1, context=None):
    return Event(ns,kind,101,17,7,9,1,100,context or b"x"*16,generation,0,0,0)


def pack(events):
    return b"".join(ROW.pack(e.ns,e.kind,e.ticket,e.tid,e.source,e.target,e.term,
                             e.index,e.context,e.first,e.second,e.third,e.fourth) for e in events)


def test_receipt(mode=1,n=3,drop=0):
    return receipt((f"od7-progress-v1\t17\t2\t{mode}\t50\t600\t{n+drop}\t{n}\t{drop}\t"
                    "cce42942-87f2-4621-99df-108d95dc3d5a\ttime:[4026531834]\n").encode())


class Checks(unittest.TestCase):
    def test_loss_accounting_and_known_size(self):
        r = test_receipt(n=3,drop=1)
        self.assertEqual(r["attempted"],4)
        self.assertEqual(r["dropped"],1)
        self.assertEqual(ROW.size,112)
        raw = pack([event(22,51),event(23,55),event(24,60)])
        groups, counts, _ = calculate_member(raw,r)
        self.assertEqual(counts["http_submit"],1)
        metrics,_ = calculate_local(groups)
        self.assertEqual(metrics["http_poll.http_return"]["median_ns"],5)

    def test_loss_and_wrong_pid_fail_gate(self):
        bounds = dict(open=(30,{0:55},60),close=(590,{0:610},630))
        check_receipt(test_receipt(),17,2,True,bounds,0)
        with self.assertRaisesRegex(ValueError,"losses"):
            check_receipt(test_receipt(drop=1),17,2,True,bounds,0)
        with self.assertRaisesRegex(ValueError,"PID"):
            check_receipt(test_receipt(),18,2,True,bounds,0)

    def test_off_disables_recording_and_truncation_detected(self):
        self.assertEqual(calculate_member(None,test_receipt(mode=0,n=0))[1],{})
        raw = pack([event(22,100)])
        with self.assertRaisesRegex(ValueError,"bytes disagree"):
            calculate_member(raw,test_receipt(mode=0,n=1))
        with self.assertRaisesRegex(ValueError,"bytes disagree"):
            calculate_member(raw[:-1],test_receipt(n=1))

    def test_process_gate_order_and_duplicate(self):
        members = {(0,17),(1,18),(2,19)}
        begin = dict(requested_ns=10,confirmed_ns=25,acknowledgements=[
            dict(slot=s,pid=p,received_ns=15) for s,p in sorted(members)])
        end = dict(requested_ns=30,confirmed_ns=70,acknowledgements=[
            dict(slot=s,pid=p,received_ns=40) for s,p in sorted(members)])
        acknowledgements(dict(open=begin,close=end),members)
        end["acknowledgements"][0]["pid"] = 19
        with self.assertRaisesRegex(ValueError,"gate lacks"):
            acknowledgements(dict(open=begin,close=end),members)

    def test_nearest_repeat_is_not_a_join(self):
        tx, rx = event(22,100),event(25,190)
        t, misses = candidates([(0,tx),(1,rx)])
        self.assertEqual(t["median_ns"],90)
        t, misses = candidates([(0,tx),(0,event(22,185)),(1,rx)])
        self.assertEqual(t["count"],0)
        self.assertEqual(misses["missing_or_repeated_header"],1)

    def test_acks_trigger_a_distinct_context(self):
        ack, proof = event(27,100),event(28,110,context=b"y"*16)
        _, coverage = calculate_local({101:[ack,proof]})
        self.assertEqual(coverage["quorum_response_other_context"],1)
        with self.assertRaisesRegex(ValueError,"decisive ACK"):
            calculate_local({101:[proof]})

    def test_only_ordered_unique_wake_is_attributed(self):
        records = [event(16,100),event(18,110),event(19,120),event(17,130,2)]
        m, coverage = calculate_local({101:records})
        self.assertEqual(m["pending_waker_marker.next_poll"]["median_ns"],10)
        m, coverage = calculate_local({101:records+[event(19,125)]})
        self.assertNotIn("pending_waker_marker.next_poll", m)
        self.assertEqual(coverage["pending_waker_unresolved"],1)

    def test_calibration_and_offoff_are_distinct(self):
        self.assertFalse(observer_arm("ABBA","calibration",0))
        self.assertTrue(observer_arm("ABBA","calibration",1))
        self.assertFalse(observer_arm("ABBABAAB","off_off",1))

    def test_owner_proof_requires_right_kind_and_index(self):
        begin, end = event(1,100,75001),event(2,155)
        begin.second = 88
        owner = owner_results({101:[begin,end]})
        observed = [(2,event(28,110)),(0,event(31,130,100)),(0,event(33,140))]
        observed[1][1].second = 100
        observed[1][1].third = 1
        accepted, failed = match_proofs({0:owner},observed,2,90,170)
        self.assertEqual(accepted[0],1)
        self.assertFalse(failed)
        observed[1][1].first = 101
        accepted, failed = match_proofs({0:owner},observed,2,90,170)
        self.assertFalse(accepted)
        self.assertEqual(failed[0],1)

    def test_exact_sdk_to_owner_binding(self):
        row = dict(id=0,generation=75001,correlation=88)
        ledger = dict(index=0,epoch=1,phase="measurement",expected=1,recorded=[row],
                      identities=dict(rows=[row],repeated_stages=0))
        window = {"phase":{"planned":1,"attempts":[dict(id=0,owner_slot=0,issue=None,primary=dict(issue=None))]}}
        self.assertTrue(bind_ids(ledger,window,{0:{(75001,88):(b"x"*16,1,100,150)}},0)["complete"])
        self.assertFalse(bind_ids(ledger,window,{0:{(75001,89):(b"x"*16,1,100,150)}},0)["complete"])
        ledger["recorded"].append(row)
        with self.assertRaisesRegex(ValueError,"SDK identity"):
            bind_ids(ledger,window,{0:{}},0)


if __name__ == "__main__":
    unittest.main()

from pathlib import Path
import io
from unittest.mock import Mock
import sys
import unittest
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
from join_io import candidate,origin


def proof():
    def message(pid,stage,ns):
        return {"pid":pid,"event":stage,"ns":ns,"context":"unique","fields":["MsgReadIndexResp",1,2,1,7]}
    return {"role":"follower","owner_pid":2,"leader_pid":1,"context":"unique","causal_path":[
        message(1,"http_send_submit",50),message(2,"http_envelope_received",200)]}


class Matching(unittest.TestCase):
    def setUp(self):
        self.obs=(1180,1170,(88,99),3,"a",[1130,1140,1150],(55,0,1100,1101),0,55)
        self.clocks={1:(1000,1001),2:(1000,1001)}

    def test_exact_bounds(self):
        r=candidate(proof(),self.clocks,{2:[self.obs]},set())
        self.assertEqual(r["reason"],"unique_candidate")
        self.assertEqual(r["intervals_ns"]["submit_to_loopback"],[49,51])
        self.assertEqual(r["intervals_ns"]["waker_to_poll"],[20,20])

    def test_no_nearest_fallback(self):
        for choices in ([],[self.obs,self.obs]):
            r=candidate(proof(),self.clocks,{2:choices},set())
            self.assertEqual(r["reason"],"multiple_or_no_reads")

    def test_multiple_possible_sequence_epochs(self):
        r=candidate(proof(),self.clocks,{2:[self.obs]},{(88,99)})
        self.assertEqual(r["reason"],"unresolved_byte_range")

    def test_no_wake_and_reversed_order(self):
        for wake,reason in ((None,"no_single_readiness_wake"),([1130,1140,1181],"order_not_proved")):
            obs=self.obs[:5]+(wake,)+self.obs[6:]
            self.assertEqual(candidate(proof(),self.clocks,{2:[obs]},set())["reason"],reason)

    def test_wrong_term(self):
        row=proof()
        row["causal_path"][0]["fields"][3]=2
        with self.assertRaises(ValueError):
            candidate(row,self.clocks,{2:[self.obs]},set())

    def test_disjoint_origin_constraints(self):
        p=Mock()
        p.name="h6-42.tsv"
        p.open.return_value=io.StringIO("od7-h6-v1\t42\t1\tboot\tns\n0\t0\tclock_origin\t-\t42\t1000\t1001\n"
                                        "100\t2\tclock_begin\t-\t42\t1200\t1202\n")
        with self.assertRaisesRegex(ValueError,"contradictory"):
            origin(p,{"boot_id":"boot","time_namespace":"ns"})


if __name__=="__main__":
    unittest.main()

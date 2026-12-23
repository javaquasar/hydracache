"""Boundary checks for the CPU, sampling, rank and validation paths."""
import unittest
from copy import deepcopy
from pathlib import Path
from compare import indexed
from receipts import validate_pin
from cpu import cpu_gate, compare_rank, clean_counts, tick_sample, census, PROCS


class Checks(unittest.TestCase):
    def test_equal_arms(self):
        for a in range(0,800):
            self.assertEqual(cpu_gate(a,a)["admits_observed"],a>=352)
        self.assertTrue(cpu_gate(351,350)["admits_observed"])
        self.assertFalse(cpu_gate(351,350)["admits_equal"])
        self.assertFalse(cpu_gate(352,353)["admits_observed"])
        self.assertEqual(cpu_gate(7261,8735)["margin"],-93)

    def test_ceiling(self):
        for a in (59,352,842,1010,2193,3528,7261):
            b=cpu_gate(a,0)["max_b"]
            self.assertTrue(cpu_gate(a,b)["admits_observed"])
            self.assertFalse(cpu_gate(a,b+1)["admits_observed"])

    def test_integer_rank(self):
        for n in (100,16324,16500,49152):
            z=compare_rank([100]*n,[105]*n,n)
            self.assertTrue(z["passed"])
            self.assertEqual(z["rank"],(99*n+99)//100)
            self.assertFalse(compare_rank([100]*n,[94]*n,n)["passed"])
        self.assertRaises(ValueError,compare_rank,[1,1],[1],2)
        self.assertFalse(clean_counts([16500,16325,16327]))
        self.assertFalse(clean_counts([694,680,674]))
        self.assertTrue(clean_counts([694,680,674],True))

    def test_reader_refuses_duplicate_or_changed_input(self):
        self.assertRaises(ValueError,indexed,[{"id":1},{"id":1}],["id"])
        here=Path(__file__)
        self.assertRaises(ValueError,validate_pin,here,dict(bytes=here.stat().st_size,sha256="0"*64))

    def synthetic(self):
        roster=[dict(pid=i+2,role=p) for i,p in enumerate(PROCS)]
        raw={}
        for edge,t,c in (("before",10,0),("window_end",111,18),("after",135,81)):
            raw[edge]=[dict(process=item,usage={"Ok":dict(start_ticks=10,user_ticks=c,system_ticks=c)},
                            read_begin_mono_ns=t,read_end_mono_ns=t+1,
                            affinity=None if edge=="window_end" else {"Ok":"0,5-7"}) for item in roster]
        return dict(clock={"start_mono_ns":50},window_end_ns=60,resources=raw),roster

    def test_cpu_ends_before_drain(self):
        phase,roster=self.synthetic()
        values=list(tick_sample(phase,roster,{}))
        self.assertEqual([x["issue_ticks"] for x in values],[36]*4)
        self.assertEqual([x["drain_ticks"] for x in values],[126]*4)

    def test_cpu_refuses_incomplete_or_reused_pid(self):
        phase,roster=self.synthetic()
        for key in ("boundary","start","clock","counter","affinity","pid"):
            bad=deepcopy(phase)
            r=bad["resources"]["window_end"][1]
            if key=="boundary":
                del bad["resources"]["after"]
            if key=="start":
                r["usage"]["Ok"]["start_ticks"]=11
            if key=="clock":
                r["read_begin_mono_ns"]=109
            if key=="counter":
                r["usage"]["Ok"]["user_ticks"]=99
            if key=="affinity":
                bad["resources"]["before"][1]["affinity"]={"Ok":"1"}
            if key=="pid":
                r["process"]["pid"]+=1
            with self.subTest(key=key):
                self.assertRaises(ValueError,list,tick_sample(bad,roster,{}))

    def test_raw_permit_and_drain(self):
        op=dict(id=0,permit_ns=2,scheduled_ns=0,issue=None,endpoint_slot=0,owner_slot=0,
                primary=dict(start_ns=6,reply_ns=11,issue=None),restore=None)
        phase=dict(phase=dict(attempts=[op],planned=1,peak_active=1,first_failure_id=None),
                   reaps=[dict(id=0,reaped_ns=12)],passed=True,window_end_ns=10,active_at_window_end=1)
        plan=[dict(id=0,owner=0,endpoint=0)]
        result=census(phase,plan,1,1,[0,0,0],[])
        self.assertEqual((result["replied_in_issue"],result["late_replies"],result["drain_ns"]),(0,1,2))
        for key,value in (("endpoint_slot",2),("connection_lane",1),("permit_ns",None)):
            changed=deepcopy(phase)
            changed["phase"]["attempts"][0][key]=value
            self.assertRaises(ValueError,census,changed,plan,1,1,[0,0,0],[])


if __name__=="__main__":
    unittest.main()

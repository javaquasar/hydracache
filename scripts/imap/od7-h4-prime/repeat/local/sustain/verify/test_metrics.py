import unittest

from metrics import HALF, Slot, calls, cpu_pair, p99, tick_fields


def slot_from(steps):
    return Slot([(*row,row[1],row[2]) for row in steps])


def usage(tick, stamp, role="generator", slot=None):
    pid=1 if slot is None else slot+2
    return dict(process=dict(pid=pid,role=role,slot=slot),read_begin_mono_ns=stamp,read_end_mono_ns=stamp,
                usage={"Ok":dict(user_ticks=tick,system_ticks=tick,start_ticks=7)})


class Metrics(unittest.TestCase):
    def test_exact_gate_boundary(self):
        self.assertFalse(cpu_pair(351,351)["admits_observed"])
        self.assertTrue(cpu_pair(352,352)["admits_observed"])
        self.assertTrue(cpu_pair(351,350)["admits_observed"])
        self.assertFalse(cpu_pair(351,350)["admits_equal"])
        self.assertFalse(cpu_pair(352,353)["admits_observed"])
        self.assertFalse(cpu_pair(32,0)["admits_observed"])

    def test_percentile_ceil(self):
        self.assertEqual(p99(list(range(1,102))),100)
        self.assertEqual(p99(list(range(1,101))),99)

    def test_boundaries_and_busy_split(self):
        line=slot_from([(0,0,10,40,0),(5,5,20,45,2),(20,20,30,50,5),(21,28,28,30,6)])
        a,b=line.window(0,20),line.window(20,40)
        self.assertEqual((a["starts"],a["replies"],a["busy_ns"],a["max_gap_ns"]),(3,2,20,10))
        self.assertEqual((b["starts"],b["replies"],b["busy_ns"],b["max_gap_ns"]),(1,2,10,8))
        self.assertEqual((a["pending_sdk_right"],b["pending_sdk_left"],b["pending_sdk_right"]),(1,1,0))
        self.assertEqual((a["held_right"],b["held_left"],b["held_right"]),(3,3,2))

    def test_robust_at_backlog(self):
        m=1_000_000
        begins=[(100+i)*m for i in range(100)]
        ends=[i*m for i in range(80,480,20)]
        end_times=sorted(ends+[(600+i)*m for i in range(100-len(ends))])
        starts=[0]*len(ends)+begins[:100-len(ends)]
        line=slot_from([(a,a,b,b,a) for a,b in zip(starts,end_times)])
        result=line.window(50*m,550*m)
        self.assertTrue(result["robust_deficit"])
        self.assertGreater(result["pending_sdk_left"],0)
        self.assertGreater(result["starts"],result["replies"])
        self.assertEqual(result["busy_ns"],HALF)

    def test_long_pause_case(self):
        calls=[(0,0,100_000_000,100_000_000,0),(0,0,490_000_000,490_000_000,0),
               (1,1,495_000_000,495_000_000,0),(2,2,550_000_000,550_000_000,1)]
        row=slot_from(calls).window(0,HALF)
        self.assertEqual(row["max_gap_ns"],390_000_000)
        self.assertFalse(row["robust_deficit"])

    def test_cpu_time_and_ticks(self):
        resources = {
            label: [usage(t,stamp),*(usage(t,stamp,"member",i) for i in range(3))]
            for label,t,stamp in [("before",40,50),("window_end",63,360),("after",101,390)]
        }
        window = dict(resources=resources,window_end_ns=250,clock=dict(start_mono_ns=100))
        self.assertEqual(tick_fields(window,{})["member0"]["issue_ticks"],46)
        self.assertEqual(tick_fields(window,{})["generator"]["drain_ticks"],76)
        window["resources"]["after"][0]["usage"]["Ok"]["start_ticks"] = 20
        with self.assertRaisesRegex(ValueError,"inconsistent CPU"):
            tick_fields(window,{})

    def test_call_order_and_at_cut(self):
        row=dict(id=0,issue=None,owner_slot=1,endpoint_slot=1,scheduled_ns=0,released_ns=0,permit_ns=10,
                 worker_start_ns=11,primary=dict(issue=None,start_ns=13,reply_ns=46),done_ns=46)
        window=dict(window_end_ns=20,passed=True,active_at_window_end=1,
                    phase=dict(attempts=[row],peak_active=1,first_failure_id=None,planned=1),
                    releases=[dict(id=0,sequence=0)],reaps=[dict(id=0,reaped_ns=51,sequence=1)])
        slots,s= calls(window)
        self.assertEqual((s["peak"],s["replied_in_issue"],s["reaped_in_issue"],s["drain_end_ns"]),(1,0,0,51))
        self.assertEqual(len(slots[1]),1)
        window["phase"]["attempts"]*=2
        with self.assertRaisesRegex(ValueError,"duplicate ID"):
            calls(window)


if __name__=="__main__":
    unittest.main()

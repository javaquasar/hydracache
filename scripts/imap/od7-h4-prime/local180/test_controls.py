"""§180. Mutations of read and process evidence plus synthetic refusal boundaries."""
from copy import deepcopy
import json
import unittest
import controls as c
import windows180 as w
import r9_schedule as schedule


class Frames(unittest.TestCase):
    def test_whole_split_mixed_and_invalid(self):
        update=dict(ty=8,length=4,window_increment_nonzero=True)
        for frames,ends,lo,hi,tag,whole in [
            ([update],[13],0,13,"eligible",True),
            ([update,update],[13,26],0,26,"eligible",True),
            ([update],[13],0,7,"partial_frame",False),
            ([update],[13],7,13,"partial_frame",False),
            ([update,dict(ty=0,length=1)],[13,23],0,23,"mixed_frames",True),
            ([dict(update,window_increment_nonzero=False)],[13],0,13,"invalid_window_update",True),
            ([dict(ty=0,length=8)],[17],0,5,"no_window_update",False)]:
            self.assertEqual(w.shape(frames,ends,lo,hi)[:2],(tag,whole))
        with self.assertRaises(ValueError):
            w.shape([update],[13],0,15)

    def test_cursor_integrity(self):
        read=dict(plain_lo=0,plain_hi=12,read_number=1,poll_began_ns=4,observed_ns=5,mono_ns=6)
        self.assertEqual(w.cursor((0,0,3),read),(12,1,6))
        for bad in (dict(plain_lo=1),dict(read_number=2),dict(poll_began_ns=6),dict(observed_ns=7)):
            with self.assertRaises(ValueError):
                w.cursor((0,0,3),dict(read,**bad))

    def test_no_colliding_identity(self):
        with self.assertRaises(ValueError):
            w.unique({(0,1):1},(0,1),2)


class Counters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with c.open_part(5) as z:
            prefix,=[p.removesuffix("analysis.json") for p in z.namelist()
                     if p.endswith(w.ATTEMPT+"/analysis.json")]
            a=json.loads(z.read(prefix+"analysis.json"))
            items=c.raw_files(z.read(prefix+"archive/evidence.tar.gz"))
        cls.inputs=(json.loads(items["evidence/run.json"]),
                    json.loads(items["evidence/block-001.json"])["measurement"],
                    a["blocks"][1]["measurement"]["cpu"]["combined"],1,
                    json.loads(items["diag/window-001-measurement.json"]))
        cls.counter=json.loads(items["evidence/quickack-block-001-measurement.json"])

    def test_combined_and_missing_or_wrong_frequency(self):
        self.assertEqual(len(c.ticks(*self.inputs)),4)
        for hz in (None,True,100.0,250):
            run=self.inputs[0].copy()
            if hz is None:
                del run["clk_tck"]
            else:
                run["clk_tck"]=hz
            with self.assertRaises(ValueError):
                c.ticks(run,*self.inputs[1:])

    def test_cpu_end_lost_or_aliased_to_cutoff(self):
        for fault in ("cut","missing","process","short_receipt","hz_receipt"):
            run,m,old,i,window=deepcopy(self.inputs)
            if fault=="cut":
                m["resources"]["after"]=m["resources"]["window_end"]
                window["resources"]["after"]=m["resources"]["window_end"]
            if fault=="missing":
                m["resources"].pop("after")
            if fault=="process":
                run["processes"][0]["pid"]+=1
            if fault=="short_receipt":
                old.pop()
            if fault=="hz_receipt":
                old[0]["cpu_clock_ticks_per_sec"]=250
            with self.assertRaises(ValueError):
                c.ticks(run,m,old,i,window)

    def test_counter_failure_and_slot_swap(self):
        run,m,*_=self.inputs
        owners=c.Counter(row["owner_slot"] for row in m["phase"]["attempts"])
        self.assertEqual(len(c.counter_rows(run,1,"B",self.counter,owners)),3)
        broken=deepcopy(self.counter)
        broken["slots"][0]["after"]["window_update"]["failures"]+=1
        with self.assertRaises(ValueError):
            c.counter_rows(run,1,"B",broken,owners)
        broken=deepcopy(self.counter)
        broken["slots"][1]["slot"]=0
        with self.assertRaises(ValueError):
            c.counter_rows(run,1,"B",broken,owners)

    def test_integer_equality_and_neighbor(self):
        self.assertTrue(c.exact(100,105))
        self.assertFalse(c.exact(100,106))
        self.assertTrue(c.cpu_gate(402,412))
        self.assertFalse(c.cpu_gate(402,413))
        self.assertFalse(c.cpu_gate(32,0))


class ProposedGrid(unittest.TestCase):
    def test_span_and_tail(self):
        self.assertEqual(schedule.grid()["margin_after_last_timeout_ns"],2397500000)
        self.assertGreaterEqual(schedule.grid(step=1499851)["planned_first_to_last_start_ns"],15*10**9)
        for fields in (dict(step=500000),dict(step=1499850),dict(step=3000000),
                       dict(lead=4897500000),dict(step=True)):
            with self.assertRaises(ValueError):
                schedule.grid(**fields)

    def test_inclusive_slot_count(self):
        self.assertEqual(schedule.background(3125000),100000)
        with self.assertRaises(ValueError):
            schedule.background(3125001)
        self.assertEqual((schedule.rank(10002),schedule.rank(1667)),(9902,1651))


if __name__=="__main__":
    unittest.main(verbosity=2)

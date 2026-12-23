"""Local invariants on isolated registrations, quantity checks and failure propagation."""
import copy
import unittest

import control
import sequence as seq


class SequenceTests(unittest.TestCase):
    def plan(self, step, profile):
        cells = seq.CELLS if step in ("plain", "short") else seq.BOTH
        rows = [seq.attempt(item, "s01", step, "a"*64)
                for item in seq.schedule(step,cells) if item["profile"] == profile]
        return dict(profile=profile, scope="s01", attempts=rows, scratch=512*seq.MIB,
                    budget=seq.pc.CALIBRATION_BUDGET, phase=rows[0]["stage"],
                    build_receipt_sha256="a"*64)

    def test_schedule(self):
        for step in seq.STEPS:
            cells = seq.CELLS if step in ("plain", "short") else seq.BOTH
            schedule = seq.schedule(step,cells)
            if step not in seq.SHORT:
                half = len(schedule)//2
                self.assertEqual([(s["cell"],s["profile"])for s in schedule[:half]],
                                 [(s["cell"],s["profile"])for s in schedule[half:][::-1]])
            for mode in set(x["profile"] for x in schedule):
                plan = self.plan(step,mode)
                runner = control.runner(plan)
                self.assertEqual(runner.compose.compose(),control.runner(copy.deepcopy(plan)).compose.compose())
                runner.verify_probes(seq.WORK)
                for item in plan["attempts"]:
                    self.assertEqual(item["operations_per_block"],1024 if step in seq.SHORT else
                                     16384 if item["arm_a"]["generator"]=="c1" else 12288)
                    self.assertFalse(item["arm_a"]["marked"])

    def test_each_network_window(self):
        from unittest.mock import patch
        for profile in ("plain","instrumented"):
            for stage in (("short", "plain") if profile == "plain" else ("wire","pair")):
                plan = self.plan(stage,profile)
                obj = control.runner(plan)
                short = stage in seq.SHORT
                self.assertIn(b"stop.wait(0.1)" if short else b"stop.wait(1)",obj.compose.compose())
                spec = plan["attempts"][0]
                samples = [{"in_block":i} for i in range(len(spec["order"]))]
                with patch.object(seq.c,"check_traffic",return_value={"samples":samples}):
                    self.assertTrue(all(obj.check_traffic(None,None,spec)["block_counts"]))
                    samples[1] = {"in_block":None}
                    with self.assertRaisesRegex(ValueError,"complete live network witness"):
                        obj.check_traffic(None,None,spec)

    def test_size_sensor_and_role(self):
        for mode,step in [("plain","plain"),("instrumented","pair")]:
            for field,value in [("operations_per_block",12288),("sensors","sdk"),("map_sha256","0"*64)]:
                plan=self.plan(step,mode)
                last=next(x for x in plan["attempts"] if x["cell"]=="d-c1-both")
                last[field]=value
                with self.assertRaises(ValueError):
                    control.runner(plan)

    def test_admission(self):
        ok=dict(step="plain",complete=True,qualification=False,eligible=["e-c1-both"])
        self.assertEqual(seq.eligibility("wire",ok),("e-c1-both",))
        for field,v in [("step","pair"),("complete",False),("qualification",True)]:
            with self.assertRaises(ValueError):
                seq.eligibility("wire",ok | {field:v})
        for cells in [(),("e-linux-sdk",),("d-c1-both","b-c1-both"),("b-c1-both",)*2]:
            with self.assertRaises(ValueError):
                seq.schedule("pair",cells)

    def test_forecast(self):
        good=dict(cell="b-c1-both",temp=45*seq.MIB,raw=36*seq.MIB,persistent=4*seq.MIB,
                  mem=4*1024*seq.MIB,free=384*seq.MIB)
        x=seq.forecast([good])
        self.assertEqual(x["projected_export_bytes"],1152*seq.MIB)
        self.assertEqual(x["scratch"],1800*seq.MIB)
        for k,v in [("temp",0),("persistent",0),("raw",43*seq.MIB),("mem",1500*seq.MIB),("free",384*seq.MIB-1)]:
            with self.assertRaises(ValueError):
                seq.forecast([good | {k:v}])


if __name__ == "__main__":
    unittest.main(verbosity=2)

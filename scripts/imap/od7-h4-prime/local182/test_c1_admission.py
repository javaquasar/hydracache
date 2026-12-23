"""Exercise fail-closed C1 admission on locally constructed records with zero issued GETs."""
from copy import deepcopy
from unittest import TestCase

import c1_admission as a

SEAL = "0"*64
MICROB = 1 << 20


def samples(p99):
    return {"p99":[p99]*6,"counts":a.COUNTS[:],"ranks":a.RANKS[:]}


def resources():
    return [[dict(ended_ns=(i+1)*1_000_000,drain_ns=0,raw_bytes=4096,refusals=0,
                  model_resources=dict(temp=1,persistent=1,free=384*MICROB,mem=1536*MICROB))
             for i in range(8)]for _ in range(2)]


def evidence(gate, position):
    receipts = []
    before = dict(generation=[1,1,1],calls=[0,0,0],time_ns=0)
    for phase in gate.phase_roster[position["position"]]:
        after = dict(generation=before["generation"][:],
                     calls=[n+d for n,d in zip(before["calls"],phase["slot_counts"],strict=True)],
                     time_ns=before["time_ns"]+12)
        receipts.append(dict(stamp=SEAL, position=position["position"], phase=phase["part"],
                             plan_sha256=phase["plan_sha256"],
                             before=deepcopy(before),after=deepcopy(after),completed=phase["get_count"],
                             reserved_end=64*MICROB,error=None))
        before = after
    return receipts


class AdmissionTests(TestCase):
    @classmethod
    def setUpClass(cls):
        _, cls.roster, _, _ = a.plan.source()

    def gate(self):
        return a.frozen_gate(SEAL)

    def advance(self,obj,ok=True):
        expected = obj.next()
        receipts = evidence(obj,expected)
        stats = (samples(100),samples(105 if ok else 106))
        obj.accept(expected,receipts,stats)
        return expected["policy"]

    def calibrate(self,obj):
        self.assertEqual(self.advance(obj),"B")
        self.assertEqual(self.advance(obj),"E")
        self.assertIsNone(obj.next())
        obj.calibrate(resources())

    def test_exact_forecast_boundaries(self):
        r = resources()
        result, refusal = a.forecast(r)
        self.assertIsNone(refusal)
        self.assertEqual(result["protected_bytes"],64*MICROB)
        self.assertFalse(result["execution_authorized"])
        r[1][-1]["model_resources"]["free"] -= 1
        self.assertIsNone(a.forecast(r)[0])
        r = resources()
        r[1][-1]["model_resources"]["mem"] -= 1
        self.assertIsNone(a.forecast(r)[0])
        r = resources()
        r[1][-1]["drain_ns"] = 30_000_000_000//32+1
        r[1][-1]["ended_ns"] = 30_000_000_000//32+1
        self.assertIn("drain",a.forecast(r)[1])

    def test_missing_last_calibration_stops(self):
        gate = self.gate()
        position = gate.next()
        rows = evidence(gate,position)
        with self.assertRaisesRegex(ValueError,"missing phase"):
            gate.accept(position,rows[:-1])
        self.assertIsNone(gate.next())

    def test_discontinuous_generation_and_cpu_independent_counters(self):
        def reassign_without_changing_sum(rows):
            rows[0]["after"]["calls"][0] += 1
            rows[0]["after"]["calls"][1] -= 1
        changes = (
            lambda x:x[-1]["after"]["generation"].__setitem__(0,2),
            lambda x:x[1]["before"]["calls"].__setitem__(0,0),
            lambda x:x[0]["after"]["calls"].__setitem__(0,3),
            lambda x:x[1]["before"].__setitem__("time_ns",1),
            lambda x:x[1].__setitem__("stamp","1"*64),
            lambda x:x[1].__setitem__("plan_sha256","c"*64),
            lambda x:x[-1].__setitem__("reserved_end",64*MICROB-1),
            lambda x:x.reverse(),
            reassign_without_changing_sum,
        )
        for alter in changes:
            gate = self.gate()
            position = gate.next()
            rows = evidence(gate,position)
            alter(rows)
            with self.assertRaises(ValueError):
                gate.accept(position,rows)
            self.assertIsNone(gate.next())

    def test_stop_after_failed_warmup(self):
        gate = self.gate()
        position = gate.next()
        rows = evidence(gate,position)
        rows[0]["completed"] = 8
        rows[0]["error"] = "mock receipt for missing Value"
        with self.assertRaisesRegex(ValueError, "technical stop"):
            gate.accept(position,rows)
        self.assertIsNone(gate.next())

    def test_complete_order_and_aa(self):
        gate = self.gate()
        self.calibrate(gate)
        for _ in range(8):
            self.advance(gate)
        self.assertEqual((gate.passed_b,gate.passed_e),(4,4))
        self.assertEqual(gate.next()["stage"],"pair")
        for _ in range(4):
            self.advance(gate)
        self.assertIsNone(gate.next())

    def test_partial_aa_and_reordering_block_effect(self):
        gate = self.gate()
        self.calibrate(gate)
        self.advance(gate,False)
        for _ in range(4):
            self.assertEqual(self.advance(gate),"E")
        self.assertIsNone(gate.next())
        self.assertEqual((gate.passed_b,gate.passed_e),(0,4))
        gate = self.gate()
        pos = self.roster[-1]
        rows = evidence(gate,pos)
        with self.assertRaisesRegex(ValueError,"not admitted"):
            gate.accept(pos,rows)
        self.assertIsNone(gate.next())

    def test_six_metrics_rank_and_threshold(self):
        self.assertTrue(a.passes_aa(samples(100),samples(95)))
        self.assertFalse(a.passes_aa(samples(100),samples(94)))
        altered = samples(100)
        altered["ranks"][0] += 1
        with self.assertRaises(ValueError):
            a.passes_aa(samples(100),altered)

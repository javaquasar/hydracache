"""Boundary checks for the registered observer rules."""

import copy
import unittest

import decision as d


def row(policy="C", mode="linux", rep=1):
    fit = dict(total=49152, finite=49140, terminal=12, slope_us=500000 / d.c.check.RATE)
    arm = dict(count=49152, cpu_ticks=3000, cpu_ticks_by_block=[750] * 4,
               quickack=dict(value_failures=0, value_unbound=0, window_update_failures=0,
                             window_update_unbound=0, window_update_successes=10),
               k_all=fit, k_tail=dict(fit, total=491, finite=480, terminal=11))
    pair = dict(a_p99_ns=1000000, b_p99_ns=1050000)
    six = {g: {t: pair.copy() for t in ("reply_from_schedule", "reply_from_sdk")}
           for g in ("all", "follower_slot_0", "follower_slot_1")}
    return dict(id=f"observation-{policy.lower()}-{mode}-{rep}", policy=policy, mode=mode,
                stage="observation", profile="plain", status="verified", measured=98304,
                warmup=8192, cpu_windows=16, six=six, within_five=6, analysis_sha256="e" * 64,
                arms=dict(A=arm, B=copy.deepcopy(arm)))


class Decisions(unittest.TestCase):
    def test_one_nanosecond_and_missing_population(self):
        r = row()
        self.assertTrue(d.gate(r)["passed"])
        r["six"]["follower_slot_1"]["reply_from_sdk"]["b_p99_ns"] += 1
        r["within_five"] = 5
        self.assertEqual(d.gate(r)["failed_p99"], ["follower_slot_1/reply_from_sdk"])
        del r["six"]["all"]
        with self.assertRaises((ValueError, RuntimeError)):
            d.gate(r)

    def test_unresolved_cpu_roundoff(self):
        r = row()
        r["arms"]["B"]["cpu_ticks"] = 3600
        self.assertEqual(d.gate(r)["stops"], ["cpu_resolution"])
        r["arms"]["B"]["cpu_ticks"] = 3601
        self.assertEqual(d.gate(r)["stops"], ["markers_cpu"])

    def test_slope_not_pooled(self):
        r = row()
        r["arms"]["A"]["k_tail"]["slope_us"] = -287
        self.assertEqual(d.gate(r)["stops"], ["slope_A_k_tail"])
        r["arms"]["A"]["k_all"]["slope_us"] = None
        self.assertEqual(len(d.gate(r)["stops"]), 2)
        r["policy"] = "D"
        self.assertTrue(d.gate(r)["passed"])

    def test_control_reads_are_per_marked_arm(self):
        r = row("E", "c1")
        self.assertTrue(d.gate(r)["passed"])
        r["arms"]["B"]["quickack"]["window_update_successes"] = 9
        self.assertEqual(d.gate(r)["stops"], ["insufficient_control_reads"])
        r["policy"] = "B"
        self.assertTrue(d.gate(r)["passed"])

    def test_mirror_cannot_rescue_and_standard_has_no_overlay(self):
        rows = [row(p, g, n) for p in "ABCDE" for g in d.MODES for n in (1, 2)]
        rows[4]["status"] = "not_admitted"
        for item in rows:
            item["gate"] = d.gate(item)
        outcomes = d.reduce_scope(rows)
        self.assertEqual(outcomes[2]["state"], "stop")
        self.assertTrue(outcomes[0]["admitted"])
        self.assertFalse(outcomes[0]["observer_next"])
        self.assertEqual(sum(r["observer_next"] for r in outcomes), 7)
        with self.assertRaises((ValueError, RuntimeError)):
            d.admission(dict(observed=19, rows=rows))

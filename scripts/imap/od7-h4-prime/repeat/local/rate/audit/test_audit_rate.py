"""Exercise the audit on read-only §163 evidence and mutated copies."""
from copy import deepcopy
from fractions import Fraction
import json
from pathlib import Path
import unittest

from audit_rate import (
    ORDERS, bind, checked_deadlines, compact, document, inspect, load, rust_block, sha,
    target_rate, verified_previous, SLOT,
)


class ArchivedRateControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        previous = Path("target/od7-pipeline-075")
        cls.data = load(previous / "section-163/runs/u01-off-forward.tar.gz")
        cls.historical = verified_previous(previous / "section-161", "off", ORDERS[0], "full")
        cls.reference = document(cls.data,"reference.json")
        cls.plan = document(cls.data,"evidence/plan.json")["slots"]
        cls.window = document(cls.data,"evidence/block-007.json")["warmup"]
        cls.stopped = load(previous / "section-163/runs/u02-off-reverse.tar.gz")
        cls.reverse = verified_previous(previous / "section-161", "off", ORDERS[1], "full")

    def compatible_copy(self, original):
        trial = dict(original)
        for name in ("evidence/run.json", "evidence/verdict.json"):
            metadata = document(trial,name)
            metadata.update(rate_percent=100, local_experiment=164)
            trial[name] = json.dumps(metadata).encode()
        return trial

    def test_completed_primary_ranks_and_cpu(self):
        trial = self.compatible_copy(self.data)
        result = inspect(trial,100,ORDERS[0],sha(trial["reference.json"]),self.historical,True)
        self.assertEqual(result["status"],"not_admitted")
        self.assertEqual(result["p99_passed"],0)
        self.assertEqual(result["cpu_totals"],[6813,6609])
        self.assertEqual(result["ranks"]["all"]["reply_from_schedule"]["a_ns"],12587840)

    def test_partial_drain_has_no_pair_gate(self):
        trial = self.compatible_copy(self.stopped)
        result = inspect(trial,100,ORDERS[1],sha(trial["reference.json"]),self.reverse,False)
        self.assertNotIn("ranks",result)
        last = result["windows"][-1]
        self.assertEqual((last["reaped"],last["released"],last["peak"]),(10262,10263,1024))
        self.assertEqual(last["failed"][0]["queue"]["stages_by_slot"],
                         [{"sdk_pending":541},{"sdk_pending":478},{"sdk_pending":5}])
        with self.assertRaisesRegex(ValueError,"verdict"):
            inspect(trial,100,ORDERS[1],sha(trial["reference.json"]),self.reverse,True)

    def half_reference(self):
        new = deepcopy(self.reference)
        ordered = [{k: row[k] for k in SLOT} for row in self.plan]
        for block in new["blocks"]:
            block["dispatch"]["rate"] = target_rate(50)
            new["plans"][block["name"]]["schedule_sha256"] = sha(compact([rust_block(block), ordered[:block["count"]]]))
        return new

    def test_primary_archive_hashes_and_full_schedule(self):
        report = bind(self.reference,self.historical,ORDERS[0],100,self.plan)
        self.assertEqual(len(report["windows"]),16)
        self.assertEqual(sum(r["count"] for r in report["windows"]),106496)
        full = checked_deadlines(self.window,100)
        self.assertEqual(full["deadlines"],1024)
        self.assertEqual(len(full["reference_origin"]["negative_ticket_residuals"]),10)

    def test_half_and_full_are_not_substitutable_even_with_valid_hashes(self):
        half = self.half_reference()
        result = bind(half,self.historical,ORDERS[0],50,self.plan)
        self.assertEqual(len(result["windows"]),16)
        with self.assertRaisesRegex(ValueError,"rate"):
            bind(half,self.historical,ORDERS[0],100,self.plan)
        with self.assertRaisesRegex(ValueError,"rate"):
            bind(self.reference,self.historical,ORDERS[0],50,self.plan)
        with self.assertRaisesRegex(ValueError,"deadline"):
            checked_deadlines(self.window,50)

    def test_changed_period_by_one_ns_rejected(self):
        bad = deepcopy(self.window)
        bad["phase"]["attempts"][19]["scheduled_ns"] += 1
        bad["releases"][19]["deadline_mono_ns"] += 1
        with self.assertRaisesRegex(ValueError,"deadline"):
            checked_deadlines(bad,100)

    def test_exact_half_period_positive_with_synthetic_clock(self):
        half = deepcopy(self.window)
        start = half["clock"]["start_mono_ns"]
        for op, release in zip(half["phase"]["attempts"],half["releases"],strict=True):
            i = op["id"]
            self.assertEqual(release["id"],i)
            t = round(Fraction.from_float(i/target_rate(50))*1_000_000_000)
            op["scheduled_ns"] = t
            release.update(deadline_mono_ns=start+t,decision_mono_ns=start+t,
                           decision_ns=t, producer_release_ns=t,producer_release_mono_ns=start+t,
                           ticket_receive_ns=t+1,wake_kind="already_due",wake_ns=None,wake_mono_ns=None)
        self.assertEqual(checked_deadlines(half,50)["max_rounding_error_ns"]<0.501,True)
        with self.assertRaisesRegex(ValueError,"deadline"):
            checked_deadlines(half,100)

    def test_wrong_order_rejected(self):
        with self.assertRaisesRegex(ValueError,"order"):
            bind(self.reference,self.historical,ORDERS[1],100,self.plan)

    def test_owner_map_replacement_is_rejected(self):
        bad = deepcopy(self.reference)
        bad["owners"][0]["primary"] = (bad["owners"][0]["primary"]+1)%3
        with self.assertRaisesRegex(ValueError,"map"):
            bind(bad,self.historical,ORDERS[0],100,self.plan)

    def test_changed_slot_is_rejected(self):
        bad = deepcopy(self.plan)
        bad[19]["endpoint"] = (bad[19]["endpoint"]+1)%3
        with self.assertRaisesRegex(ValueError,"slot"):
            bind(self.reference,self.historical,ORDERS[0],100,bad)

    def test_short_reference_is_rejected(self):
        bad = deepcopy(self.reference)
        bad["blocks"] = bad["blocks"][:-2]
        with self.assertRaisesRegex(ValueError,"denominator"):
            bind(bad,self.historical,ORDERS[0],100,self.plan)

    def test_unknown_profile_is_rejected(self):
        for value in (90,True,100.0,"100"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError,"profile"):
                target_rate(value)


if __name__ == "__main__":
    unittest.main()

"""Admission and counterbalancing checks. No external processes or host needed."""
from pathlib import Path
import tempfile
import types
from unittest import TestCase
from unittest.mock import patch

import closed as ctl

c = ctl.c
BUILD = {"source_lock_sha256": "1"*64, "binaries": {}}
SHA = c.digest(c.json_bytes(BUILD))


def metrics(size, value):
    values = {}
    for key in ("all", "follower_slot_0", "follower_slot_1"):
        values[key] = {clock: dict(a_p99_ns=value, b_p99_ns=value,
                                   count_per_arm=49152 if key == "all" else 16324)
                       for clock in ("reply_from_schedule","reply_from_sdk")}
    return dict(six_p99=values, payload_bytes=size)


class ClosedControl(TestCase):
    def test_schedule(self):
        for stage, order in ((ctl.SHORT, ["A128","B128","B4096","A4096"]),
                             (ctl.FULL, ["A128","B128","B4096","A4096","A4096","B4096","B128","A128"])):
            schedule = ctl.schedule("test-01", stage, SHA)
            self.assertEqual(order, [r["quickack_variant"]+str(r["payload_bytes"]) for r in schedule])
            self.assertEqual(list(range(len(order))), [r["slot"] for r in schedule])
            self.assertTrue(all(not r["arm_a"]["marked"] and not r["arm_b"]["marked"] for r in schedule))
            self.assertEqual(len(order),len({r["attempt_id"] for r in schedule}))

    def test_exact_input_binding(self):
        for stage in (ctl.SHORT, ctl.FULL):
            rows = ctl.schedule("test-01",stage,SHA)
            valid = ctl.ClosedCompose("test-01",rows,ctl.forecasts([])).compose()
            self.assertEqual(valid,ctl.ClosedCompose("test-01",c.load(c.json_bytes(rows)),ctl.forecasts([])).compose())
            module = types.ModuleType("test_c4_controller")
            module.__file__ = str(ctl.HERE/"tests.py")
            exec(compile(valid, "c4_controller.py", "exec"), vars(module))
            for row in rows:
                module.prime_inputs(row, "test-01", BUILD)
            for incorrect in (dict(payload_bytes=4096), dict(quickack_variant="E"),
                              dict(stage="aa"), dict(order="BAAB"), dict(map_sha256="9"*64),
                              dict(arm_a=dict(generator="c1",marked=False)),
                              dict(arm_b=dict(generator="c4",marked=True)), dict(attempt_id="foreign")):
                new = [dict(rows[0], **incorrect), *rows[1:]]
                with self.assertRaises(ValueError):
                    module.prime_inputs(new[0], "test-01", BUILD)
                with self.assertRaises(ValueError):
                    ctl.ClosedCompose("test-01",new,ctl.forecasts([]))

    def test_one_sided_per_arm_per_size(self):
        for size in ctl.SIZES:
            base = metrics(size, 1000)
            for value, passed in ((500,True), (1050,True), (1051,False)):
                probe = metrics(size,value)
                self.assertEqual(ctl.measure(base,probe)["passed"], passed)
                probe["six_p99"]["all"]["reply_from_schedule"]["b_p99_ns"] = 1051
                self.assertFalse(ctl.measure(base,probe)["passed"])
            descriptive = metrics(size,1000)
            descriptive["six_p99"]["follower_slot_1"]["reply_from_sdk"]["a_p99_ns"] = 5000
            self.assertTrue(ctl.measure(base,descriptive)["passed"])
            with self.assertRaises(ValueError):
                ctl.measure(base,metrics(size,0))
            with self.assertRaises(ValueError):
                ctl.measure(base,metrics(4224-size,1000))

    def test_forecast(self):
        rows = [dict(payload_bytes=size,policy=policy,raw_bytes=12*ctl.MIB,storage={
            "maximum_ext4_consumed_bytes":20*ctl.MIB,"minimum_ext4_free_bytes":900*ctl.MIB,
            "minimum_tmpfs_free_bytes":4000*ctl.MIB,"retained_tmpfs_allocated_bytes":16*ctl.MIB})
                for size,policy in ((128,"A"),(128,"B"),(4096,"B"),(4096,"A"))]
        self.assertGreaterEqual(ctl.forecasts(rows)["budget"]["local_peak_bytes"], 1728*ctl.MIB)
        for incomplete in (rows[:3], list(reversed(rows)), [rows[0]]*4):
            with self.assertRaises(ValueError):
                ctl.forecasts(incomplete)
        rows[0]["storage"]["minimum_ext4_free_bytes"] = 300*ctl.MIB
        with self.assertRaises(ValueError):
            ctl.forecasts(rows)

    def test_requires_joint_aa(self):
        for contrasts in ([], [["A","B"],["B","E"]], [["B","E"]]):
            with patch.object(ctl.compare, "aa_proof", return_value={"contrasts":contrasts}), self.assertRaises(ValueError):
                ctl.plan_for(Path("."),"unit-test","c4-02",ctl.SHORT,None)

    def test_scoped_calibration_eligibility(self):
        scope, label = "cal-01", "c4-02"
        eligibility = {"contrasts":[["A","B"]]}
        short = dict(schema_version=1, scope=scope, stage=ctl.SHORT, label=label, build_receipt_sha256=SHA,
                     qualification=False, eligibility=eligibility, calibration=None, prior_sha256=None,
                     attempts=ctl.schedule(scope, ctl.SHORT, SHA), forecast=ctl.forecasts([]))
        with patch.object(ctl,"summarize",return_value=dict(completed=True,attempts=[{}]*4)) as audit:
            with patch.object(c,"read",return_value=short):
                ctl.short_digest(Path("."),scope,label,SHA,eligibility)
            for key, value in (("calibration", "other"), ("build_receipt_sha256", "0"*64),
                               ("eligibility", {}), ("prior_sha256", SHA), ("forecast", {}), ("attempts", [])):
                with patch.object(c,"read",return_value=dict(short,**{key:value})), self.assertRaises(ValueError):
                    ctl.short_digest(Path("."),scope,label,SHA,eligibility)
            self.assertEqual(audit.call_count, 1)

    def test_partial_status_is_not_a_calibration(self):
        with tempfile.TemporaryDirectory() as name:
            out = Path(name)
            rows = ctl.schedule("test-01",ctl.SHORT,SHA)
            first = out/"attempts"/rows[0]["attempt_id"]
            first.mkdir(parents=True)
            data = types.SimpleNamespace(checked_plan=lambda w,s:(out,dict(build={"session":"s"}),
                                                                  dict(attempts=rows),{}))
            with patch.object(ctl,"runner",return_value=data):
                state = ctl.inventory(out, dict(scope="test-01"))
                self.assertEqual(state["attempts"][0]["status"],"pending_disposition")
                self.assertNotIn("completed",state)
                c.create_file(first/"failure.log",b"fixture stopped before preload")
                state = ctl.inventory(out,dict(scope="test-01"))
                self.assertEqual([x["status"] for x in state["attempts"]], ["technical_stop"]+["unissued"]*3)
                self.assertFalse(state["qualification"])

    def test_no_replacement_after_stop_and_reversed_baseline(self):
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            (work/"session-c4.txt").write_text("s")
            rows = ctl.schedule("test-01",ctl.FULL,SHA)
            spec = dict(stage=ctl.FULL,attempts=rows,scope="test-01",qualification=False)
            out = work/"test-01"
            (out/"attempts").mkdir(parents=True)
            c.save(out/"closed-plan.json",spec)
            c.save(out/"seal.json",{})
            f = types.SimpleNamespace(checked_plan=lambda w,s:(out,dict(attempts=rows,phase=ctl.FULL,build={"session":"s"}),
                                                               {"attempts":rows},{}))
            def consume(_, row, seal, session):
                quantity = 1000 if row["quickack_variant"] == "A" else (1051 if row["payload_bytes"] == 128 else 920)
                return metrics(row["payload_bytes"],quantity), {}
            for row in rows:
                folder = out/"attempts"/row["attempt_id"]
                folder.mkdir()
                if row["slot"] >= 6:
                    c.save(folder/"unissued.json",ctl.unissued(row,1))
            with patch.object(ctl,"runner",return_value=f), patch.object(ctl,"retain",side_effect=consume), \
                    patch.object(ctl.compare,"chronology"):
                result = ctl.summarize(work,spec)
                self.assertEqual(result["stopped"],{"128":1})
                self.assertEqual([x["passed"] for x in result["results"]],[False,True,True])
                c.save(folder/"analysis.json",{})
                with self.assertRaises(ValueError):
                    ctl.summarize(work,spec)

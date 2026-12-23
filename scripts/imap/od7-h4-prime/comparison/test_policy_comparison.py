"""Offline gates and negative controls for the fresh Linux policy comparison."""

import copy
from pathlib import Path
import types
import unittest
from unittest.mock import patch

import policy_comparison as pc


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.build = dict(session="fixture")
        self.sha = pc.c.digest(pc.c.json_bytes(self.build))
        self.scope = "compare-test-01"
        self.roster = pc.roster(self.scope, self.sha, pc.CONTRASTS)
        self.forecast = dict(tmpfs_forecast_per_run=512*1024**2,
                             budget=dict(ext4_peak_bytes=192*1024**2, drain_reserve_bytes=64*1024**2,
                                         local_peak_bytes=2048*1024**2, max_seconds=420, drain_seconds=20))

    def test_only_the_four_followup_rows_can_be_scheduled(self):
        self.assertEqual([x["quickack_variant"] for x in self.roster], list("ABBA"))
        self.assertEqual([x["order"] for x in self.roster], ["ABBABAAB","ABBABAAB","BAABABBA","BAABABBA"])
        self.assertEqual(len({x["attempt_id"] for x in self.roster}), 4)
        self.assertTrue(all(x["stage"] == pc.STAGE and x["arm_a"] == x["arm_b"] == dict(generator="linux",marked=False)
                            and (x["operations_per_block"],x["warmup_operations"]) == (12288,1024)
                            for x in self.roster))
        for bad in ([("B","A")], [("A","E")], [("B","E")], [("A","B"),("B","E")], [("A","B"),("A","B")]):
            with self.assertRaisesRegex(ValueError, "FOLLOWUP permits only the Linux A to B contrast"):
                pc.roster(self.scope, self.sha, bad)

    def test_server_rejects_mixed_stage_modes_map_and_denominator(self):
        embedded = types.ModuleType("test_scoped_comparison")
        boot = pc.ComparisonCompose(self.scope, self.roster, self.forecast).compose()
        exec(compile(boot, "controller.py", "exec"), vars(embedded))
        for spec in self.roster:
            embedded.prime_inputs(spec, self.scope, self.build)
            embedded.prime_inputs(dict(spec,reference_sha256="b"*64), self.scope, self.build)
        base = self.roster[0]
        for field,value in (("slot", 99), ("stage", "aa"), ("scope", "other"), ("profile","instrumented"),
                            ("quickack_variant", "E"), ("warmup_operations",1023), ("operations_per_block",12287),
                            ("arm_a", dict(generator="c1",marked=False)), ("arm_b",dict(generator="linux",marked=True)),
                            ("map_sha256","b"*64)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                embedded.prime_inputs(dict(base,**{field:value}), self.scope, self.build)
        self.assertEqual(boot, pc.ComparisonCompose(self.scope, pc.c.load(pc.c.json_bytes(self.roster)),
                                                   self.forecast).compose())
        self.assertEqual(embedded.AA_SCRATCH, self.forecast["tmpfs_forecast_per_run"])
        self.assertFalse(embedded.export_allowed("attempts", "diag/h5-205.jsonl"))
        foreign = [dict(row,quickack_variant="B" if i in (0,3) else "E")
                   for i,row in enumerate(self.roster)]
        with self.assertRaisesRegex(ValueError, "four registered Linux A to B rows"):
            pc.ComparisonCompose(self.scope, foreign, self.forecast)

    def test_followup_hash_is_bound_before_registration(self):
        work = pc.c.DEFAULT
        sha = pc.c.file_sha(pc.FOLLOWUP)
        proof = dict(contrasts=[["A","B"]], followup_sha256=sha, build_receipt_sha256=self.sha,
                     forecast=self.forecast)
        spec = dict(scope=self.scope, admission=proof, attempts=self.roster)
        engine = pc.runner(work, spec)
        self.assertEqual(engine.anchors(work)["FOLLOWUP.md"], sha)
        bad = dict(spec, admission=dict(proof, followup_sha256="0"*64))
        with self.assertRaisesRegex(ValueError, "does not match FOLLOWUP"):
            pc.runner(work, bad)

    def test_a_and_e_without_b_can_never_register(self):
        work = pc.c.DEFAULT
        original = dict(plain={}, qualification=False)
        plan = dict(scope=pc.AASCOPE, admission=dict(path="aa-admission.json", sha256="1"*64),
                    outline=[], attempts=[], forecast=None)
        result = dict(scope=pc.AASCOPE, qualification=False, rows=[], cells=[
            dict(policy=p, generator=g, admitted=p in "AE" and g == "linux",
                 statuses=["verified"]*4, verified_pairs=4, p99_passed_pairs=4, schedule_slope_passed_pairs=4)
            for p,g in pc.aa.CELLS])
        with (patch.object(pc.c, "read", return_value=plan), patch.object(pc.c, "file_sha", return_value="1"*64),
              patch("pathlib.Path.is_file", return_value=True),
              patch.object(pc.profile, "checked_path", side_effect=lambda w,p:w/p),
              patch.object(pc.aa, "verify_admission", return_value=original),
              patch.object(pc.aa, "aa_roster", return_value=([],[])),
              patch.object(pc.aa, "forecasts", return_value=None),
              patch.object(pc.aa, "results", return_value=result),
              patch.object(pc, "runner") as runner):
            proof = pc.preview(work, self.scope)
            self.assertEqual(proof["attempts"], [])
            runner.assert_not_called()
            for row in result["cells"]:
                if (row["policy"],row["generator"]) in {("A","linux"),("B","linux")}:
                    row["admitted"] = row["policy"] == "B"
            proof = pc.preview(work, self.scope)
            self.assertEqual(proof["attempts"], [])
            runner.assert_not_called()
            for row in result["cells"]:
                if (row["policy"],row["generator"]) == ("B","linux"):
                    row.update(admitted=True, verified_pairs=3)
            with self.assertRaisesRegex(ValueError, "four complete"):
                pc.preview(work, self.scope)
            result["rows"].append(dict(status="technical_stop",generator="linux"))
            with self.assertRaisesRegex(ValueError, "unresolved Linux technical stop"):
                pc.preview(work, self.scope)
            runner.assert_not_called()

    def test_builds_preview_from_exact_four_linux_witnesses(self):
        work = pc.c.DEFAULT
        out = work/"aa-01"
        budget = self.forecast["budget"]
        build = dict(self.build, source_lock_sha256="7"*64)
        approval = dict(plain=dict(build_receipt_sha256=self.sha, source_lock_sha256=build["source_lock_sha256"]))
        plan = dict(scope=pc.AASCOPE, admission=dict(path="aa-admission.json",sha256="1"*64),
                    outline=[], attempts=[], forecast=dict(budget=budget), build_receipt_sha256=self.sha)
        stats = dict(maximum_ext4_consumed_bytes=25*1024**2, retained_tmpfs_allocated_bytes=768*1024**2)
        result = dict(scope=pc.AASCOPE, qualification=False, rows=[], cells=[
            dict(policy=p, generator=g, admitted=p in "AB" and g == "linux",
                 statuses=["verified"]*4, verified_pairs=4, p99_passed_pairs=4, schedule_slope_passed_pairs=4)
            for p,g in pc.aa.CELLS])
        registered = dict(attempts=[dict(quickack_variant=p,arm_a=dict(generator=g),attempt_id=f"aa-{p.lower()}-{g}-{n}",
                                         replicate=n) for p,g in pc.aa.CELLS for n in range(1,5)])
        engine = types.SimpleNamespace(checked_plan=lambda w,s:(out,dict(build=build),registered,
                                                                 dict(registration_sha256="3"*64)))
        accesses = []
        def verify(w,s,*args,**kwargs):
            accesses.append(s["attempt_id"])
            return dict(status="verified",storage=stats,export_manifest_sha256="4"*64), {"example":True}
        def read(path):
            if path.name == "aa-plan.json":
                return plan
            if path.name == "export-receipt.json":
                return {"files":{"example":{"bytes":256*1024**2}}}
            return {"archive_sha256":"5"*64}
        with (patch.object(pc.c, "read", side_effect=read), patch.object(pc.c, "file_sha", return_value="1"*64),
              patch("pathlib.Path.is_file", return_value=True),
              patch("pathlib.Path.read_text", return_value=build["session"]),
              patch.object(pc.profile, "checked_path", side_effect=lambda w,p:w/p),
              patch.object(pc.aa, "verify_admission", return_value=approval),
              patch.object(pc.aa, "aa_roster", return_value=([],[])),
              patch.object(pc.aa, "forecasts", return_value=plan["forecast"]),
              patch.object(pc.aa, "results", return_value=result),
              patch.object(pc.aa, "runner", return_value=engine),
              patch.object(pc.aa, "checked_attempt", side_effect=verify),
              patch.object(pc.c.check, "verify_build", return_value=(build,{},self.sha)),
              patch.object(pc, "runner")):
            proof = pc.preview(work, self.scope)
        self.assertEqual(len(accesses),8)
        self.assertEqual(accesses, [f"aa-{p}-linux-{n}" for p in "ab" for n in range(1,5)])
        self.assertEqual([x["quickack_variant"] for x in proof["attempts"]], list("ABBA"))
        self.assertEqual(proof["admission"]["forecast"]["tmpfs_forecast_per_run"],1536*1024**2)

    def test_cross_policy_difference_has_no_five_percent_gate(self):
        metrics = {}
        for arm in "AB":
            metrics[arm] = {group+"/"+clock:dict(count=49152,p99_ns=1000)
                            for group in pc.CELLS for clock in pc.CLOCKS}
        p = dict(p99=metrics, measured_gets_per_arm=49152, cpu_ticks_by_arm={"A":3000,"B":2990})
        q = copy.deepcopy(p)
        q["p99"]["A"]["all/reply_from_schedule"]["p99_ns"] = 1500
        q["cpu_ticks_by_arm"]["A"] = 3200
        report = pc.differences(p,q)
        metric = report["A"]["p99"]["all/reply_from_schedule"]
        self.assertEqual(metric["delta_ns"], 500)
        self.assertEqual(metric["relative_pct"], 50)
        self.assertEqual(len(report["A"]["p99"]), 6)
        self.assertEqual(report["A"]["cpu"]["candidate_ticks"], 3200)
        q["p99"]["A"]["all/reply_from_schedule"]["count"] -= 1
        with self.assertRaisesRegex(ValueError,"populations differ"):
            pc.differences(p,q)

    def test_overlap_refused_and_gap_uses_receipt_utc(self):
        first = dict(finished_utc="2026-12-16T21:24:48.100000+00:00")
        self.assertEqual(pc.chronology(first,dict(started_utc="2026-12-16T21:24:48.100017+00:00")),17)
        with self.assertRaisesRegex(ValueError,"overlap"):
            pc.chronology(first,dict(started_utc="2026-12-16T21:24:48.099999+00:00"))

    def test_frozen_checker_accepts_only_the_new_schema2_stage(self):
        work = pc.c.DEFAULT
        reader = pc.checker(work)
        path = work/"compare-dev/synthetic-reference.json"
        build = dict(schema_version=1, purpose="final", exit_code=0, binaries={
            "hc2_daemon_process":dict(path="target/release/harness",sha256="2"*64),
            "hydracache-server":dict(path="target/release/member",sha256="3"*64),
        })
        raw = pc.c.json_bytes(dict(map_sha256=pc.c.MAP,quickack_variant="B",
                                   build=dict(harness_sha256="2"*64,daemon_sha256="3"*64)))
        spec = dict(pc.roster("pc-reference-test", pc.c.digest(pc.c.json_bytes(build)), [("A","B")])[1],
                    reference_sha256=pc.c.digest(raw))
        with patch("pathlib.Path.read_bytes", return_value=raw):
            reader.binding(path, spec, pc.STAGE, build)
            with self.assertRaisesRegex(ValueError,"stage differs"):
                reader.binding(path,dict(spec,stage="aa"),"aa",build)

    def test_verified_run_checks_raw_populations_and_rejects_pacing_stop(self):
        raw = {group:{clock:dict(a_p99_ns=1000,b_p99_ns=1100,count_per_arm=49152)
                      for clock in pc.CLOCKS} for group in pc.CELLS}
        reader = types.SimpleNamespace(six_p99=lambda *args: raw)
        spec = self.roster[0]
        report = dict(status="verified", qualification=False, manifest_sha256="a"*64, comparison=dict(p99=copy.deepcopy(raw)),
                      prime_blocks=[dict(n=12288,label=label,issued_per_second=1745) for label in spec["order"]],
                      cpu_windows=[None]*16, blocks=[dict(measurement=dict(drain_ns=15)) for _ in range(8)])
        with (patch.object(pc.c.check, "manifest_sources", return_value=(None,None,None)),
              patch.object(pc.profile, "cpu_by_arm", return_value=dict(A=1000,B=2000))):
            measurements = pc.verify_measurements(reader, Path("fixture"), spec, report)
            self.assertEqual(measurements["p99"]["B"]["all/reply_from_sdk"]["p99_ns"],1100)
            report["comparison"]["p99"]["follower_slot_0"]["reply_from_sdk"]["b_p99_ns"] += 1
            with self.assertRaisesRegex(ValueError,"p99 differs"):
                pc.verify_measurements(reader, Path("fixture"), spec, report)
            report["prime_stops"] = ["block 0 issued rate"]
            with self.assertRaisesRegex(ValueError,"invalid physical run"):
                pc.verify_measurements(reader, Path("fixture"), spec, report)


if __name__ == "__main__":
    unittest.main()

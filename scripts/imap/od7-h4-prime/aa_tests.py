"""Offline admission, roster, and stop tests for the H4′ A/A campaign."""

import copy
from pathlib import Path
import types
import unittest
from unittest.mock import patch

import aa_campaign as aa
import campaign as c


def evidence(policy, generator, replicate, passed=True):
    return dict(id=f"observation-{policy.lower()}-{generator}-{replicate}",
                policy=policy, mode=generator, analysis_sha256="b"*64,
                gate=dict(passed=passed, stops=[] if passed else ["markers_p99"]))


def admission(rows):
    build = {"session": "plain-test"}
    digest = c.digest(c.json_bytes(build))
    data = {"schema_version": 1, "plain": {"scope":"obs-01", "build_receipt_sha256":digest,
            "budget":dict(ext4_peak_bytes=192*aa.MIB, drain_reserve_bytes=64*aa.MIB,
                          local_peak_bytes=2048*aa.MIB, max_seconds=420, drain_seconds=20),
            "rows":[dict(attempt="observation-a-linux-1", policy="A", generator="linux", raw_export_bytes=240*aa.MIB,
                         storage=dict(maximum_ext4_consumed_bytes=25*aa.MIB, retained_tmpfs_allocated_bytes=480*aa.MIB))]},
            "observer":{"kind":"not_required"}, "rows":rows}
    return build, data


def metrics(after=1050):
    clocks = ("reply_from_schedule", "reply_from_sdk")
    counts = {"all":49152, "follower_slot_0":16500, "follower_slot_1":16324}
    return {group: {clock: dict(a_p99_ns=1000, b_p99_ns=after, count_per_arm=count,
                              within_5_percent=20*abs(after-1000)<=1000) for clock in clocks}
            for group,count in counts.items()}


class AATests(unittest.TestCase):
    def setUp(self):
        self.work = c.DEFAULT
        self.scope = "aa-test-01"
        self.original = {"rows": [evidence(p,g,n, not(p=="A" and g=="c1" and n==2))
                                  for p,g in aa.CELLS for n in (1,2)]}
        decisions = aa.cell_decisions(self.original, {}, "common_observer_technical_stop")
        self.build, self.admission = admission(decisions)
        self.outline, self.rows = aa.aa_roster(self.scope, self.admission)
        self.forecast = aa.forecasts(self.admission)

    def test_retains_forty_positions_and_registers_four_unmarked_exact_pairs(self):
        self.assertEqual(len(self.outline), 40)
        self.assertEqual([r["registration_slot"] for r in self.outline if r["disposition"] == "selected"], [0,1,2,3])
        self.assertEqual([r["original"]["slot"] for r in self.outline if r["disposition"] == "selected"], [0,18,28,30])
        self.assertEqual([r["order"] for r in self.rows], c.ORDERS)
        self.assertEqual([r["replicate"] for r in self.rows], [1,2,3,4])
        self.assertTrue(all(r["arm_a"] == r["arm_b"] == {"generator":"linux", "marked":False} for r in self.rows))
        self.assertEqual({r["reason"] for r in self.outline if r["disposition"] == "withheld"},
                         {"original_observer_gate_failed", "common_observer_technical_stop"})

    def test_b_to_e_require_both_fresh_profile_pairs(self):
        fresh = {("B","linux"): [dict(status="observed"), dict(status="observed")],
                 ("C","linux"): [dict(status="observed"), dict(status="pair_stop")],
                 ("D","linux"): [dict(status="observed")]}
        rows = aa.cell_decisions(self.original, fresh, None)
        self.assertEqual({(r["policy"],r["generator"]) for r in rows if r["admitted"]}, {("A","linux"),("B","linux")})
        self.assertFalse(any(r["policy"] != "A" and r["admitted"]
                             for r in aa.cell_decisions(self.original, fresh, "common_observer_technical_stop")))

    def test_complete_profile_input_cannot_silently_omit_an_eligible_cell(self):
        plan = {"rows":[], "inputs":{"plain_admission":{"path":"plain-admission.json"}}}
        registered = (self.work/"paired", plan, {}, {})
        with (patch.object(aa.profile_pair, "open_paired", return_value=registered),
              patch.object(aa.profile_pair, "read_history"),
              patch.object(aa.profile, "checked_path"),
              patch.object(c, "read", return_value={"verified":True}),
              patch.object(aa.decision, "admission", return_value={"verified":True})):
            with self.assertRaisesRegex(ValueError, "missing its two fresh dispositions"):
                aa.profile_evidence(self.work, "paired", self.original, {("B","linux")})

    def test_runtime_requires_registered_input_and_keeps_old_commands(self):
        crate = types.ModuleType("aa_controller_test")
        exec(compile(aa.AACompose(self.scope, self.rows, self.forecast).compose(), "controller.py", "exec"), vars(crate))
        for row in self.rows:
            crate.prime_inputs(row, self.scope, self.build)
            for field,value in (("slot", 31), ("order", "BAABABBA" if row["order"] == "ABBABAAB" else "ABBABAAB"),
                                ("quickack_variant", "B"), ("arm_b", {"generator":"linux", "marked":True}),
                                ("scope", "other"), ("profile","instrumented")):
                with self.subTest(field=field, replicate=row["replicate"]):
                    with self.assertRaises(ValueError):
                        crate.prime_inputs(dict(row, **{field:value}), self.scope, self.build)
        self.assertEqual(crate.AA_BUDGET, self.forecast["budget"])
        self.assertEqual(crate.AA_SCRATCH, self.forecast["tmpfs_forecast_per_run"])
        self.assertFalse(crate.export_allowed("attempts", "tcp.pcap"))
        self.assertFalse(crate.export_allowed("attempts", "diag/h5-12.jsonl"))
        spec = dict(scope=self.scope, attempts=self.rows, forecast=self.forecast,
                    build_receipt_sha256=self.admission["plain"]["build_receipt_sha256"])
        runner = aa.runner(self.work, spec)
        self.assertIs(runner.audit, aa.audit)
        self.assertEqual(crate.AA_ATTEMPTS, runner.roster(self.scope, spec["build_receipt_sha256"], "aa"))

    def test_storage_forecast_uses_matching_raw_rows_and_preserves_reserves(self):
        self.assertEqual(self.forecast["measured_raw_export_peak"], 240*aa.MIB)
        self.assertEqual(self.forecast["tmpfs_forecast_per_run"], 960*aa.MIB)
        self.assertEqual(self.forecast["budget"], self.admission["plain"]["budget"])
        self.assertEqual(self.forecast["persistent_reserved_bytes"], 64*aa.MIB)
        oversized = copy.deepcopy(self.admission)
        oversized["plain"]["rows"][0]["raw_export_bytes"] = 1024*aa.MIB
        with self.assertRaisesRegex(ValueError, "evidence bound"):
            aa.forecasts(oversized)

    def test_nearest_rank_p99_boundary_checked_for_all_six(self):
        self.assertTrue(all(aa.six_checks({"six_p99":metrics()}).values()))
        self.assertTrue(all(aa.six_checks({"six_p99":metrics(950)}).values()))
        self.assertFalse(any(aa.six_checks({"six_p99":metrics(1051)}).values()))
        values = metrics()
        values["follower_slot_1"]["reply_from_sdk"]["b_p99_ns"] = 1051
        with self.assertRaisesRegex(ValueError, "reader disagrees"):
            aa.six_checks({"six_p99":values})
        values["follower_slot_1"]["reply_from_sdk"]["within_5_percent"] = False
        flags = aa.six_checks({"six_p99":values})
        self.assertEqual([k for k,ok in flags.items() if not ok], ["follower_slot_1/reply_from_sdk"])

    def test_schedule_slope_and_p99_have_separate_verdicts(self):
        spec = dict(self.rows[0], quickack_variant="C")
        out = self.work/self.scope
        folder = out/"attempts"/spec["attempt_id"]
        raw = {arm:{sample:dict(total=n, finite=n-1, terminal=1, slope_us=0.25, within_half_period=True)
                    for sample,n in (("all",49152),("tail",491))} for arm in "AB"}
        raw["B"]["tail"] = dict(raw["B"]["tail"], slope_us=-420.0, within_half_period=False)
        input_fields = dict(status="verified", six_p99=metrics(), export_manifest_sha256="b"*64)
        engine = lambda *args: dict(input_fields)
        with (patch.object(aa.profile, "fitted_slopes", return_value=raw),
              patch.object(c, "audit", side_effect=engine),
              patch.object(c, "read", return_value={"registration_sha256":"a"*64}),
              patch.object(c, "file_sha", return_value="1"*64),
              patch.object(c, "save")):
            report = aa.audit(self.work, out, self.build, spec, folder)
            self.assertTrue(report["aa_p99_passed"])
            self.assertEqual(report["aa_schedule_slopes"]["checks"], {"A":{"all":True,"tail":True},
                                                                      "B":{"all":True,"tail":False}})
            self.assertEqual(report["aa_stop_reasons"], ["schedule_slopes"])
            self.assertEqual(report["observer"]["stop_class"], "pair")
            input_fields.update(status="not_admitted", prime_stops=["block 1 issued rate"])
            report = aa.audit(self.work, out, self.build, spec, folder)
            self.assertEqual(report["aa_stop_reasons"], ["timing_rate", "schedule_slopes"])
            self.assertEqual(report["observer"]["stop_class"], "technical")

    def test_common_technical_incident_requires_independent_pins_and_actual_failure(self):
        path = self.work/"devprofile/incident.json"
        out = self.work/"prime-i"
        attempt = "calibration-b-linux-1"
        raw = out/"attempts"/attempt/"attempt-receipt.json"
        review_a = self.work/"devprofile/architect.json"
        review_r = self.work/"devprofile/reviewer.json"
        original = dict(scope="obs-01", registration_sha256="3"*64, build_receipt_sha256="2"*64)
        build = dict(build_receipt_sha256="4"*64, source_lock_sha256="5"*64, overlay_sha256="6"*64,
                     plain_build_receipt_sha256=original["build_receipt_sha256"])
        spec = dict(attempt_id=attempt, profile="instrumented", scope=out.name)
        proof = dict(scope=out.name, attempt_id=attempt, registration_sha256="1"*64, receipt_sha256="1"*64,
                     **build, failure=dict(path=raw.relative_to(self.work).as_posix(), sha256="1"*64, reason="TCP incomplete"))
        incident = dict(schema_version=1, kind="observer_common_technical_stop", qualified=False,
                        protocol_sha256=c.compose.PROTOCOL, plain_scope="obs-01", plain_registration_sha256="3"*64,
                        affected="all_instrumented", reason="observer failed during the registered run",
                        instrumented=proof,
                        evidence=[dict(path=raw.relative_to(self.work).as_posix(), sha256="1"*64)],
                        reviews=[dict(role=role, path=doc.relative_to(self.work).as_posix(), sha256="1"*64)
                                 for role, doc in (("architect", review_a), ("reviewer", review_r))])
        digest = c.digest(c.json_bytes({k:v for k,v in incident.items() if k != "reviews"}))
        data = {
            path:incident,
            out/"profile.json":dict(build, scope=out.name, qualified=False, profile="instrumented", phase="calibration",
                                    label="instrument-02", plain_admission_sha256="1"*64,
                                    inputs=dict(overlay_receipt=dict(path="source-instrument-02/overlay.json"),
                                                plain_admission=dict(path="obs-01/profile-admission.json"))),
            self.work/"obs-01/profile-admission.json":dict(scope="obs-01", registration_sha256="3"*64),
            raw:dict(attempt=spec, scope=out.name, status="failed", stop_reason="TCP incomplete",
                     registration_sha256="1"*64, build_receipt_sha256="4"*64),
        }
        for role,doc in (("architect",review_a),("reviewer",review_r)):
            data[doc] = dict(schema_version=1, role=role, qualified=False,
                             decision="confirmed_common_instrumented_technical_stop", diagnosis_sha256=digest,
                             scope=out.name, attempt_id=attempt)
        runner = types.SimpleNamespace(checked_plan=lambda w,s: (out, dict(registered_utc="2026-12-16T20:01:00+00:00"),
                                                                 dict(attempts=[spec]), dict(registration_sha256="1"*64)))
        with (patch.object(c, "read", side_effect=data.__getitem__),
              patch.object(c, "file_sha", return_value="1"*64),
              patch.object(aa.profile, "checked_path", side_effect=lambda w,p: w/p),
              patch.object(aa.profile, "build_proof", return_value=build),
              patch.object(aa.profile, "profile_runner", return_value=runner),
              patch("pathlib.Path.glob", return_value=[])):
            self.assertEqual(aa.incident_proof(self.work, path, original)["kind"], incident["kind"])
            proof["failure"]["reason"] = "exit_code=101"
            data[raw].update(stop_reason=None, exit_code=101)
            aa.incident_attempt(self.work, incident, original)
            proof["failure"]["reason"] = "TCP incomplete"
            data[raw]["stop_reason"] = "TCP incomplete"
            data[raw]["status"] = "completed"
            with self.assertRaisesRegex(ValueError, "did not fail"):
                aa.incident_proof(self.work, path, original)
            data[raw]["status"] = "failed"
            data[review_r]["diagnosis_sha256"] = "0"*64
            with self.assertRaisesRegex(ValueError, "same failed attempt"):
                aa.incident_proof(self.work, path, original)
            data[review_r]["diagnosis_sha256"] = digest
            build_exit = (self.work/"devprofile/build.exit").relative_to(self.work).as_posix()
            proof["failure"]["path"] = build_exit
            incident["evidence"][0]["path"] = build_exit
            with self.assertRaisesRegex(ValueError, "from the registered instrumented attempt"):
                aa.incident_proof(self.work, path, original)
            proof["failure"]["path"] = raw.relative_to(self.work).as_posix()
            incident["evidence"][0]["path"] = raw.relative_to(self.work).as_posix()
            newer = self.work/"newer-profile"
            data[newer/"profile.json"] = data[out/"profile.json"]
            data[newer/"plan.json"] = dict(registered_utc="2026-12-16T20:02:00+00:00")
            with (patch("pathlib.Path.glob", return_value=[newer/"profile.json"]),
                  patch("pathlib.Path.is_file", return_value=True)):
                with self.assertRaisesRegex(ValueError, "superseded"):
                    aa.incident_proof(self.work, path, original)
            incident["reviews"][1]["path"] = incident["reviews"][0]["path"]
            with self.assertRaisesRegex(ValueError, "both reviews"):
                aa.incident_proof(self.work, path, original)

    def test_a_pair_stop_can_resume_but_a_technical_stop_cannot(self):
        out = self.work/self.scope
        first, second = self.rows[:2]
        data = {out/"seal.json": {"registration_sha256":"b"*64}, out/"plan.json": dict(build=dict(session="session-a"))}
        path = out/"attempts"/first["attempt_id"]
        session = "session-a"
        report = {"six_p99":metrics(1051), "qualification":False, "status":"not_admitted",
                  "observer":{"stop_class":"pair"}, "attempt_id":first["attempt_id"],
                  "execution_scope":self.scope, "export_manifest_sha256":"a"*64, "manifest_sha256":"9"*64,
                  "started_utc":"from", "finished_utc":"to", "aa_p99_passed":False,
                  "aa_schedule_slopes":None, "aa_stop_reasons":["six_p99"]}
        report["aa_checks"] = aa.six_checks(report)
        data[path/"analysis.json"] = report
        data[path/"attempt-receipt.json"] = dict(attempt=first, scope=self.scope,
                                                 build_receipt_sha256=first["build_receipt_sha256"],
                                                 registration_sha256="b"*64, host_qdisc_unchanged=True, status="completed",
                                                 started_utc="from", finished_utc="to")
        identity = dict(key=first["attempt_id"], scope=self.scope, area="attempts", session=session)
        data[path/"archive/data/attempt-receipt.json"] = data[path/"attempt-receipt.json"]
        data[path/"archive/data/export-receipt.json"] = dict(
            identity, schema_version=1, files={"attempt-receipt.json":{"sha256":"a"*64},
                                               "evidence/manifest.json":{"sha256":"9"*64}})
        transfer_path = path/"archive/verified-transfer.json"
        data[transfer_path] = dict(identity, manifest_sha256="a"*64, archive_sha256="a"*64, files_checked=2)
        data[path/"journal/journal-disposal.json"] = dict(journal_removed=True, scope=self.scope,
                                                         attempt_id=first["attempt_id"],
                                                         transfer_manifest_sha256="a"*64, session=session)
        data[path/"aa-analysis-seal.json"] = dict(attempt=first["attempt_id"], scope=self.scope, session=session,
                                                 registration_sha256="b"*64, analysis_sha256="a"*64,
                                                 export_manifest_sha256="a"*64, receipt_sha256="a"*64,
                                                 qualification=False)
        data[out/"attempts"/second["attempt_id"]/"unissued.json"] = dict(
            attempt=second, reason=first["attempt_id"], qualification=False)
        with (patch.object(c, "read", side_effect=data.__getitem__),
              patch.object(c, "file_sha", return_value="a"*64),
              patch("pathlib.Path.exists", new=lambda p: p in data)):
            self.assertEqual(aa.prior_stops(out, [first, second]), {("A","linux"):first["attempt_id"]})
            data[path/"failure.log"] = "clock audit failed"
            with self.assertRaisesRegex(ValueError, "technical stop"):
                aa.prior_stops(out, [first])
            del data[path/"failure.log"]
            report["execution_scope"] = "other-scope"
            with self.assertRaisesRegex(ValueError, "analysis belongs to"):
                aa.prior_stops(out, [first])
            report["execution_scope"] = self.scope
            report["export_manifest_sha256"] = "0"*64
            with self.assertRaisesRegex(ValueError, "analysis belongs to"):
                aa.prior_stops(out, [first])
            report["export_manifest_sha256"] = "a"*64
            data[transfer_path]["session"] = "elsewhere"
            with self.assertRaisesRegex(ValueError, "retained transfer"):
                aa.prior_stops(out, [first])
            data[transfer_path]["session"] = session
            data[path/"aa-analysis-seal.json"]["analysis_sha256"] = "0"*64
            with self.assertRaisesRegex(ValueError, "analysis SHA-256"):
                aa.prior_stops(out, [first])
            data[path/"aa-analysis-seal.json"]["analysis_sha256"] = "a"*64
            conflict = out/"attempts"/second["attempt_id"]/"attempt-receipt.json"
            data[conflict] = dict(attempt=second)
            with self.assertRaisesRegex(ValueError, "dependent A/A disposition changed"):
                aa.prior_stops(out, [first, second])
            del data[conflict]
            report["prime_stops"] = ["block 1 issued rate"]
            with self.assertRaisesRegex(ValueError, "technical stop"):
                aa.prior_stops(out, [first])
            del report["prime_stops"]
            report["observer"]["stop_class"] = "technical"
            with self.assertRaisesRegex(ValueError, "technical stop"):
                aa.prior_stops(out, [first])

    def test_changed_admission_is_refused_before_registration(self):
        changed = copy.deepcopy(self.admission)
        changed["rows"][3]["admitted"] = True
        with (patch.object(c, "read", return_value=changed),
              patch.object(aa, "make_admission", return_value=self.admission)):
            with self.assertRaisesRegex(ValueError, "independently recomputed"):
                aa.verify_admission(self.work, Path("admission.json"))

    def test_offline_preview_never_registers_or_launches(self):
        approval = self.work/"aa-admission.json"
        mock = types.SimpleNamespace(prepare=lambda *args: self.fail("offline tried to register"))
        with (patch.object(aa.profile, "checked_path", return_value=approval),
              patch.object(aa, "verify_admission", return_value=self.admission),
              patch.object(aa, "runner", return_value=mock),
              patch.object(c, "file_sha", return_value="9"*64)):
            result = aa.prepare(self.work, self.scope, approval, offline=True)
        self.assertEqual(result["admission"]["sha256"], "9"*64)
        self.assertEqual(result["attempts"], self.rows)
        self.assertEqual(result["outline"], self.outline)

    def test_unverified_disposition_cannot_count_as_success(self):
        folder = self.work/self.scope
        path = folder/"attempts"/self.rows[0]["attempt_id"]
        plans = {folder/"aa-plan.json": dict(scope=self.scope, qualification=False, outline=self.outline)}
        files = {path/"analysis.json", path/"attempt-receipt.json"}
        with (patch.object(c, "read", side_effect=plans.__getitem__),
              patch("pathlib.Path.is_file", new=lambda p: p in files)):
            result = aa.results(self.work, self.scope)
        self.assertEqual(result["cells"][0]["verified_pairs"], 0)
        self.assertEqual(result["rows"][0]["status"], "pending_disposition")


if __name__ == "__main__":
    unittest.main()

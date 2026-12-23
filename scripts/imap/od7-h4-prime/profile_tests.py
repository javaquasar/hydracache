"""Offline checks for the separate instrumented registration and reader."""

import copy
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

import campaign as plain
import profile_campaign as profile
import profile_compose
import profile_pair


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.scope = "instrument-cal-test"
        self.build = {"binaries": {}}
        self.digest = plain.digest(plain.json_bytes(self.build))
        self.eligible = {("B", "linux"), ("E", "c1")}
        self.rows = profile.roster(self.scope, self.digest, "calibration", self.eligible)
        self.budget = profile.CALIBRATION_BUDGET
        self.scratch = 1024*profile.MIB
        self.controller = profile_compose.Compose(self.scope, self.rows, self.budget, self.scratch)
        self.embedded = types.ModuleType("instrumented_test")
        exec(compile(self.controller.body, "controller.py", "exec"), vars(self.embedded))

    def test_selects_b_to_e_in_registered_order(self):
        self.assertEqual([(r["quickack_variant"], r["arm_a"]["generator"]) for r in self.rows],
                         [("E", "c1"), ("B", "linux")])
        self.assertEqual([r["slot"] for r in self.rows], [0, 1])
        self.assertEqual([r["profile"] for r in self.rows], ["instrumented"]*2)
        obs = profile.roster("instrument-obs-test", self.digest, "observation", self.eligible)
        self.assertEqual([(r["quickack_variant"], r["replicate"], r["order"]) for r in obs],
                         [("B", 1, "ABBABAAB"), ("E", 1, "ABBABAAB"), ("E", 2, "BAABABBA"),
                          ("B", 2, "BAABABBA")])

    def test_embedded_controller_rejects_changes_to_registered_profile(self):
        for row in self.rows:
            self.embedded.prime_inputs(row, self.scope, self.build)
            self.embedded.prime_inputs(dict(row, reference_sha256="b"*64), self.scope, self.build)
            for key, changed in (("slot", 99), ("profile", "plain"), ("stage", "aa"), ("scope", "other"),
                                 ("quickack_variant", "A"), ("quickack_variant", "C"),
                                 ("build_receipt_sha256", "0"*64), ("network", {"kind": "host"})):
                with self.subTest(key=key):
                    with self.assertRaises(ValueError):
                        self.embedded.prime_inputs(dict(row, **{key:changed}), self.scope, self.build)

    def test_export_is_metadata_only(self):
        allowed = self.embedded.export_allowed
        for name in profile_compose.TCP_OUTPUTS + ("diag/h5-200.jsonl", "diag/h4-native-seal.json",
                                                   "diag/window-001-measurement.json"):
            self.assertTrue(allowed("attempts", name), name)
            self.assertFalse(allowed("builds", name), name)
        for name in ("tcp.pcap", "diag/localhost.pcap", "diag/server.key", "diag/member.pem",
                     "diag/ports.incoming", "diag/private/log.json", "tmp/ports.json"):
            self.assertFalse(allowed("attempts", name), name)
        with self.assertRaises(ValueError):
            allowed("attempts", "diag/../204.jsonl")

    def test_plain_controller_and_module_unchanged(self):
        normal = types.ModuleType("plain_test")
        exec(compile(plain.compose.compose(), "controller.py", "exec"), vars(normal))
        with self.assertRaises(ValueError):
            normal.prime_inputs(self.rows[0], self.scope, self.build)
        normals = plain.roster(self.scope, self.digest, "calibration")
        self.assertEqual(len(normals), 11)
        self.assertTrue(all(row["profile"] == "plain" for row in normals))
        p = dict(scope=self.scope, attempts=self.rows, budget=self.budget, tmpfs_forecast_per_run=self.scratch,
                 phase="calibration", build_receipt_sha256=self.digest)
        runner = profile.profile_runner(plain.DEFAULT, self.scope, p)
        self.assertEqual(self.controller.sha256, runner.compose.sha256)
        self.assertEqual(runner.roster(self.scope, self.digest, "calibration"), self.rows)
        with self.assertRaises(ValueError):
            runner.roster(self.scope, self.digest, "observation")

    def test_reader_requires_only_the_registered_diagnostic_directory(self):
        # Reuse an existing full native launch's primary receipts. The test only
        # adapts in-memory envelope fields and invokes the frozen reader copy.
        work = plain.DEFAULT
        retained = work/"obs-01/attempts/observation-a-linux-1/archive/data"
        if not (retained/"harness-command.json").is_file():
            self.skipTest("retained H4′ observation is unavailable")
        reader = profile.profile_checker(work)
        origin = reader.read
        attempt = reader.read(retained, "attempt-receipt.json")["attempt"]
        refs = work/"obs-01/references"/(attempt["attempt_id"]+".json")
        build = plain.read(work/"transfer-plain-01/data/build-receipt.json")
        reference = plain.read(refs)
        manifest = plain.file_sha(retained/"evidence/manifest.json")
        subject = dict(attempt, profile="instrumented")
        method = reader.read(retained, "harness-command.json")
        config = reader.read(retained, "config.json")
        diag = str(reader.PurePosixPath(config["evidence_dir"]).parent / "diag")
        options = [f"OD7_156_DIR={diag}", "OD7_156_PORT_GATE=1",
                   f"HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR={diag}"]

        def alias(data, name):
            row = origin(data, name)
            if name == "attempt-receipt.json":
                return dict(row, attempt=subject)
            if name == "harness-command.json":
                return dict(method, argv=method["argv"][:-6]+options+method["argv"][-6:])
            return row

        with patch.object(reader, "read", alias):
            reader.launch(retained, subject, build, reference, manifest)
            for idx, key in enumerate(options):
                with self.subTest(key=key):
                    original = options[idx]
                    options[idx] = original + "-other"
                    with self.assertRaisesRegex(ValueError, "environment"):
                        reader.launch(retained, subject, build, reference, manifest)
                    options[idx] = original

    def test_reference_rejects_bad_measurement_count(self):
        work = plain.DEFAULT
        path = work/"obs-01/references/observation-b-linux-1.json"
        if not path.is_file():
            self.skipTest("retained full reference is unavailable")
        row = next(r for r in plain.read(work/"obs-01/registration.json")["attempts"]
                   if r["attempt_id"] == path.stem)
        build = plain.read(work/"transfer-plain-01/data/build-receipt.json")
        registered = plain.read(path)
        profile.bind_reference(registered, row, build)
        changed = copy.deepcopy(registered)
        changed["blocks"][1]["count"] -= 1
        with self.assertRaisesRegex(ValueError, "plan drift"):
            profile.bind_reference(changed, row, build)
        changed = copy.deepcopy(registered)
        changed["blocks"].append(changed["blocks"][-1])
        with self.assertRaisesRegex(ValueError, "block count"):
            profile.bind_reference(changed, row, build)

    def test_comparison_checks_all_six_and_cpu_rounding(self):
        folder = plain.DEFAULT/"obs-01/attempts/observation-a-linux-1"
        if not (folder/"analysis.json").is_file():
            self.skipTest("retained full attempt is unavailable")
        spec = plain.read(folder/"attempt-receipt.json")["attempt"]
        report = plain.read(folder/"analysis.json")
        result = profile.full_comparison(report, report, spec, spec, "AB")
        self.assertTrue(result["passed"])
        self.assertEqual(len(result["p99"]), 6)
        changed = copy.deepcopy(report)
        changed["comparison"]["p99"]["follower_slot_0"]["reply_from_sdk"]["b_p99_ns"] *= 2
        self.assertFalse(profile.full_comparison(report, changed, spec, spec, "AB")["passed"])
        changed = copy.deepcopy(report)
        for label, block in zip(spec["order"], changed["blocks"], strict=True):
            if label == "B":
                block["measurement"]["cpu"]["combined"][0]["user_ticks"] += 500
        result = profile.full_comparison(report, changed, spec, spec, "AB")
        self.assertFalse(result["passed"])
        self.assertFalse(result["cpu_within_20_percent"])

    def test_isolated_observer_subprocess_loads_dependencies(self):
        replay = profile.HERE/"observe_replay.py"
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", profile.ISOLATED_REPLAY,
                                 str(replay), "--help"], capture_output=True, check=True)
        self.assertIn(b"--export-sha256", result.stdout)

    def test_pair_stop_leaves_independent_attempts_available(self):
        roster = profile.roster("instrument-obs-test", self.digest, "observation", self.eligible)
        first, second, third, fourth = roster
        out = plain.DEFAULT/"test-branch-stop"
        analyses = {
            (out/"attempts"/first["attempt_id"]/"analysis.json"): {
                "status": "not_admitted", "observer": {"stop_class": "pair"}},
            (out/"attempts"/second["attempt_id"]/"analysis.json"): {"status": "verified"},
            (out/"attempts"/third["attempt_id"]/"analysis.json"): {"status": "verified"},
            (out/"attempts"/fourth["attempt_id"]/"unissued.json"): {
                "attempt": fourth, "reason": first["attempt_id"], "qualification": False},
        }

        def read(path):
            return {"journal_removed": True} if path.name == "journal-disposal.json" else analyses[path]

        with (patch.object(plain, "read", read),
              patch("pathlib.Path.is_file", new=lambda p: p in analyses),
              patch("pathlib.Path.exists", new=lambda p: p in analyses)):
            stops = profile.prior_stops(out, roster)
            self.assertEqual(stops, {profile.pair_key(first): first["attempt_id"]})
            stopped = analyses[out/"attempts"/first["attempt_id"]/"analysis.json"]
            stopped["observer"]["stop_class"] = "technical"
            with self.assertRaisesRegex(ValueError, "earlier technical stop"):
                profile.prior_stops(out, roster)

    def test_joint_order_and_dependency_stops(self):
        labels, rows = profile_pair.pair_roster("joint", dict(plain_build_receipt_sha256=self.digest,
                                                              build_receipt_sha256="b"*64), self.eligible)
        work = plain.DEFAULT
        parent = work/"joint"
        plan = dict(rows=rows, profiles={k: dict(scope=r[0]["scope"], label=k) for k, r in labels.items()})
        issued, saved, skipped = [], {}, []
        issue_status = {}

        def runner(work, scope, entry, check):
            def launch(work, scope, start, stop):
                self.assertEqual(start, stop)
                self.assertEqual(check(work/scope, labels[entry["label"]][:start]), {})
                marker = (start, entry["label"])
                issued.append(marker)
                return 3 if marker in issue_status else 0

            return types.SimpleNamespace(launch=launch)

        def describe(work, spec):
            key = spec["slot"], "I" if spec["profile"] == "instrumented" else "P"
            n = len(issued)
            return dict(status="not_admitted" if key in issue_status else "verified",
                        started_utc=f"2026-12-16T20:00:{n:02}+00:00",
                        finished_utc=f"2026-12-16T20:00:{n:02}+00:00")

        def run():
            with (patch.object(profile_pair, "open_paired", return_value=(parent, plan, {}, labels)),
                  patch.object(profile_pair, "read_history", return_value={}),
                  patch.object(profile, "profile_runner", side_effect=runner),
                  patch.object(profile_pair, "describe_attempt", side_effect=describe),
                  patch.object(profile_pair, "mark_unissued", side_effect=lambda w,s,r: skipped.append((s["slot"], s["profile"], r))),
                  patch.object(profile_pair, "compare_pair", return_value=dict(marked=dict(passed=True))),
                  patch.object(plain, "file_sha", return_value="9"*64),
                  patch.object(plain, "read", side_effect=lambda p: dict(observer=dict(stop_class=issue_status[issued[-1]]))),
                  patch.object(plain, "save", side_effect=lambda p,d: saved.update({p.parent.name:copy.deepcopy(d)})),
                  patch("pathlib.Path.mkdir")):
                return profile_pair.run_paired(work, "joint", 0, 3)

        issue_status[(1, "P")] = "pair"
        self.assertEqual(run(), 3)
        self.assertEqual(issued, [(0, "P"), (0, "I"), (1, "P"), (3, "I"), (3, "P")])
        self.assertEqual(skipped, [(1, "instrumented", 1), (2, "instrumented", 1), (2, "plain", 1)])
        self.assertEqual([r["status"] for r in saved.values()], ["observed", "pair_stop", "unissued", "observed"])
        issued.clear()
        skipped.clear()
        saved.clear()
        issue_status[(1, "P")] = "technical"
        self.assertEqual(run(), 3)
        self.assertEqual(issued, [(0, "P"), (0, "I"), (1, "P")])
        self.assertEqual(saved["001"]["status"], "technical_stop")

    def test_calibration_rejects_late_failure_missing_row_and_resealed_replay(self):
        work = plain.DEFAULT
        out = work/"prime-03"
        if not (out/"registration.json").is_file():
            self.skipTest("retained calibration is unavailable")
        previous = plain.read(out/"registration.json")
        registered = [dict(row, profile="instrumented") for row in previous["attempts"][1:3]]
        seal = plain.read(out/"seal.json")
        plan = plain.read(out/"plan.json")
        build = dict(build_receipt_sha256=registered[0]["build_receipt_sha256"])
        admit = "8"*64
        proof = dict(schema_version=1, qualified=False, scope=out.name, protocol_sha256=previous["protocol_sha256"],
                     registration_sha256=seal["registration_sha256"], **build, plain_admission_sha256=admit,
                     budget=dict(ext4_peak_bytes=1024**3, drain_reserve_bytes=64*1024**2,
                                 local_peak_bytes=4*1024**3, max_seconds=180, drain_seconds=12),
                     tmpfs_forecast_per_run=2*1024**3, rows=[])
        fake_path = work/"test-allow-calibration.json"
        fake_reads, fake_hashes = {fake_path: proof}, {}
        actual_read, actual_sha = plain.read, plain.file_sha
        fake_reads[out/"profile.json"] = dict(**build, plain_admission_sha256=admit)
        for spec in registered:
            folder = out/"attempts"/spec["attempt_id"]
            original = actual_read(folder/"analysis.json")
            receipt = actual_read(folder/"attempt-receipt.json")
            transfer = actual_read(folder/"archive/verified-transfer.json")
            receipt["attempt"] = spec
            summary_path = folder/"observer-replay/summary.json"
            summary = dict(scope=out.name, attempt=spec["attempt_id"], stage="calibration", total_planned=4096,
                           generator=spec["arm_a"]["generator"], variant=spec["quickack_variant"],
                           export_sha256=transfer["manifest_sha256"], technical_reasons=[])
            fake_reads[summary_path] = summary
            fake_hashes[summary_path] = "4"*64
            original["observer"] = dict(summary_sha256="4"*64, export_sha256=transfer["manifest_sha256"], technical_reasons=[])
            fake_reads[folder/"analysis.json"] = original
            fake_reads[folder/"attempt-receipt.json"] = receipt
            proof["rows"].append(dict(policy=spec["quickack_variant"], generator=spec["arm_a"]["generator"],
                                      admitted=True, attempt_id=spec["attempt_id"],
                                      analysis_sha256=actual_sha(folder/"analysis.json")))

        stub = types.SimpleNamespace(checked_plan=lambda w,s: (out, plan, dict(previous, attempts=registered), seal))
        allowed = {profile.pair_key(row) for row in registered}
        with (patch.object(profile, "profile_runner", return_value=stub),
              patch.object(plain, "read", side_effect=lambda p: fake_reads[p] if p in fake_reads else actual_read(p)),
              patch.object(plain, "file_sha", side_effect=lambda p: fake_hashes[p] if p in fake_hashes else actual_sha(p))):
            eligible, _ = profile.calibration_receipts(work, fake_path, build, admit, allowed)
            self.assertEqual(eligible, allowed)
            last = proof["rows"].pop()
            with self.assertRaisesRegex(ValueError, "roster"):
                profile.calibration_receipts(work, fake_path, build, admit, allowed)
            proof["rows"].append(last)
            last_analysis = fake_reads[out/"attempts"/last["attempt_id"]/"analysis.json"]
            last["admitted"] = False
            last_analysis["status"] = "not_admitted"
            last_analysis["observer"]["stop_class"] = "technical"
            with self.assertRaisesRegex(ValueError, "technical stop"):
                profile.calibration_receipts(work, fake_path, build, admit, allowed)
            last["admitted"] = True
            last_analysis["status"] = "verified"
            fake_reads[out/"attempts"/last["attempt_id"]/"observer-replay/summary.json"]["scope"] = "other"
            with self.assertRaisesRegex(ValueError, "short replay disagrees"):
                profile.calibration_receipts(work, fake_path, build, admit, allowed)

    def test_build_proof_preserves_plain_binary_session_and_binds_overlay(self):
        work = plain.DEFAULT
        token = {"plain-01": "plain-session", "instrument-02": "observer-session"}
        scope_path = work/"source-instrument-02/h4-prime-observer-overlay.json"
        previous = {"files": {name:dict(mode=0o644, bytes=8, sha256="0"*64)
                              for name in ("Cargo.toml", "Cargo.lock")}}
        source = copy.deepcopy(previous)
        source["files"]["Cargo.toml"]["sha256"] = "2"*64
        source.update(parent_source_lock_sha256="3"*64,
                      diagnostic=dict(h4_prime_observer=True, protocol_sha256=plain.compose.PROTOCOL,
                                      overlay_sha256="4"*64))
        overlay = {"sha256": {name:row["sha256"] for name,row in source["files"].items()}}
        names = ("hc2_daemon_process", "hydracache-server")
        normal = dict(session=token["plain-01"], source_lock_sha256="3"*64,
                      binaries={name:dict(sha256="0"*64) for name in names})
        observed = dict(session=token["instrument-02"], source_lock_sha256="5"*64,
                        binaries={name:dict(sha256="2"*64) for name in names})

        def verify(path):
            return (observed, source, "6"*64) if path.parent.name == "transfer-instrument-02" else (normal, previous, "7"*64)

        def pins(path):
            return token["instrument-02" if path.name == "session-instrument.txt" else "plain-01"]

        with (patch.object(plain.check, "verify_build", side_effect=verify),
              patch.object(plain, "file_sha", return_value="4"*64),
              patch.object(plain, "read", return_value=overlay),
              patch("pathlib.Path.read_text", new=pins)):
            self.assertEqual(profile.build_proof(work, "instrument-02", scope_path)["build_receipt_sha256"], "6"*64)
            observed["session"] = normal["session"]
            with self.assertRaisesRegex(ValueError, "build provenance"):
                profile.build_proof(work, "instrument-02", scope_path)
            observed["session"] = token["instrument-02"]
            source["files"]["scripts/imap/od7-netem.sh"] = dict(mode=0o644, bytes=8, sha256="9"*64)
            with self.assertRaisesRegex(ValueError, "source delta"):
                profile.build_proof(work, "instrument-02", scope_path)


if __name__ == "__main__":
    unittest.main()

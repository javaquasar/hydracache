import copy
import unittest
from hashlib import sha256

from i5_cells import CONTROL_PLACEMENT, CONTROL_SATURATION, analyze, native_control, saturation_report
from i5_common import Incomplete, json_bytes
from i5_examples import LABELS, MARGINS, N, items, phase_artifacts, registration
from i5_native import phase_report, profile_for
from i5_pair import background_report, r9_summary


class MemoryEvidence:
    def __init__(self, base, overrides=None):
        self.base = base
        self.overrides = {} if overrides is None else overrides
        self.files = {}

    def read(self, name, with_hash=False):
        if name in self.overrides:
            value = self.overrides[name]
        else:
            value = self.base[name]
        if value is None:
            raise FileNotFoundError(name)
        if with_hash:
            return value, sha256(json_bytes(value)).hexdigest()
        return value


class I5Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = dict(items())
        cls.reg = registration()

    def altered(self, name, mutation):
        value = copy.deepcopy(self.base[name])
        mutation(value)
        return MemoryEvidence(self.base, {name: value})

    def test_six_cells_at_integer_boundaries(self):
        report = analyze(MemoryEvidence(self.base))
        self.assertFalse(report["release_eligible"])
        self.assertFalse(report["member_rtt_qualified"])
        self.assertEqual(report["od7_closure"], "open")
        self.assertEqual(set(report["cells"]), set(LABELS))
        expected = [779999, 780000, 780001, 820001, 820000, 819999]
        for (label, cell), p99 in zip(report["cells"].items(), expected):
            self.assertEqual(cell["status"], "synthetic_arithmetic")
            self.assertEqual(cell["observation"]["rank"], 9900)
            self.assertEqual(cell["observation"]["p99_ns"], p99)
            self.assertEqual(cell["margin_ns"], MARGINS[label])
            self.assertEqual(cell["shortfall_ns"], max(0, -MARGINS[label]))
            self.assertEqual(cell["verdict"], "over_budget" if MARGINS[label] < 0 else "within_budget")
            self.assertEqual(cell["journal"]["coefficient"], 0)
            self.assertGreater(cell["r9_loaded"]["p99_ns"], 620000)
        rates = [row["observation"]["offered_ops_per_sec"] for row in report["cells"].values()]
        self.assertEqual([rate["approx"] if rate else None for rate in rates],
                         [None, 500, 800, None, 250, 400])
        self.assertEqual(report["ladders"]["4096"]["rungs"][1]["decision"], "continue")

    def test_diagnostic_provenance_never_gets_a_budget(self):
        forced = analyze(MemoryEvidence(self.base), diagnostic_only=True)
        changed = analyze(self.altered("registration.json", lambda row: row.update(scope="diagnostic")))
        for report in (forced, changed):
            for cell in report["cells"].values():
                self.assertIsNone(cell["verdict"])
                self.assertIsNone(cell["budget_ns"])
                self.assertIn("R9 provenance", cell["missing"])
            self.assertFalse(report["release_eligible"])

    def test_failure_retains_complete_siblings_and_omits_verdict(self):
        name = "i5-native/128-util_80/phase.json"
        def mutate(row):
            row["measurement"]["ledger"]["attempts"][99]["id"] = 98
        report = analyze(self.altered(name, mutate))
        broken = report["cells"]["128-util_80"]
        self.assertIn("id mismatch", broken["missing"]["GET ledger"])
        self.assertIsNone(broken["budget_ns"])
        self.assertIsNone(broken["margin_ns"])
        self.assertIsNone(broken["verdict"])
        self.assertEqual(report["cells"]["4096-util_50"]["verdict"], "within_budget")

    def test_stale_ladder_wrong_map_and_wrong_threshold(self):
        for name, change, reason in [
            ("i5-native/4096-saturation.json", lambda row: row["profile"].update(payload_bytes=128),
             "profile mismatch"),
            ("i5-native/4096-saturation-2/placement-after.json",
             lambda row: row["primary"].__setitem__(0, 1), "placement changed"),
            ("i5-native/4096-saturation-2/level.json",
             lambda row: row.update(decision="below_gain"), "exact ladder decision"),
            ("i5-native/4096-saturation-1/level.json",
             lambda row: row.update(decision="read_refused"), "ladder stopped"),
        ]:
            with self.subTest(name=name), self.assertRaisesRegex(Incomplete, reason):
                saturation_report(self.altered(name, change), profile_for(self.reg, 4096), N)

    def test_missing_r8_ticket_and_c1_chain_and_truncation(self):
        cases = [
            ("util_50", 500, 1024,
             lambda measure: measure["dispatch"]["releases"][10].pop("deadline_mono_ns"), Incomplete),
            ("util_50", 500, 1024,
             lambda measure: measure["dispatch"]["releases"][10].update(deadline_mono_ns=1), Incomplete),
            ("inflight_1", None, 1,
             lambda measure: measure["ledger"]["attempts"][10].update(
                 scheduled_ns=measure["ledger"]["attempts"][9]["done_ns"] + 1), Incomplete),
            ("inflight_1", None, 1,
             lambda measure: measure["ledger"]["attempts"].pop(), Incomplete),
            ("util_50", 500, 1024,
             lambda measure: measure.update(
                 stop_reason="external_disk_stop"), Incomplete),
        ]
        for label, rate, limit, change, error in cases:
            name = f"i5-native/128-{label}/phase.json"
            with self.subTest(label=label, error=error), self.assertRaises(error):
                evidence = self.altered(name, lambda row: change(row["measurement"]))
                phase_report(evidence, profile_for(self.reg, 128), label, N, limit, rate)

    def test_timer_receive_respects_bridge_uncertainty(self):
        def set_receive(measure, delta):
            ticket = measure["dispatch"]["releases"][100]
            clock = measure["clock"]
            width = clock["bridge_after_ns"] - clock["bridge_before_ns"]
            ticket["ticket_receive_ns"] = ticket["producer_release_ns"] - width + delta
        name = "i5-native/128-util_50/phase.json"
        profile = profile_for(self.reg, 128)
        exact = self.altered(name, lambda row: set_receive(row["measurement"], 0))
        report = phase_report(exact, profile, "util_50", N, 1024, 500)
        self.assertTrue(report["linux_absolute_wake_observed"])
        too_early = self.altered(name, lambda row: set_receive(row["measurement"], -1))
        with self.assertRaisesRegex(Incomplete, "absolute ticket/actual release timestamps"):
            phase_report(too_early, profile, "util_50", N, 1024, 500)
        near_origin = self.altered(name, lambda row:
            row["measurement"]["dispatch"]["releases"][100].update(ticket_receive_ns=0))
        with self.assertRaisesRegex(Incomplete, "absolute ticket/actual release timestamps"):
            phase_report(near_origin, profile, "util_50", N, 1024, 500)

    def test_r9_d1_journal_and_background_gaps(self):
        for name, mutation, label, missing in [
            ("r9/idle.json", lambda row: row.update(p50_ns=179999), "128-inflight_1", "R9 idle"),
            ("r9/read-4096-util_80.json", None, "4096-util_80", "R9 under-load"),
            ("d1/128-inflight_1.json", lambda row: row.update(host_id="a" * 64), "128-inflight_1", "D1"),
            ("journal.json", lambda row: row.update(tmpfs=True), "128-util_50", "journal/fsync"),
            ("journal.json", lambda row: row["fsync"].update(samples=9999), "128-util_50", "journal/fsync"),
            ("background/write-128-util_50.json", lambda row: row["with_probe"]["attempts"].pop(),
             "4096-util_80", "canonical paired background"),
        ]:
            with self.subTest(name=name):
                input_evidence = (MemoryEvidence(self.base, {name: None}) if mutation is None
                                  else self.altered(name, mutation))
                cell = analyze(input_evidence)["cells"][label]
                self.assertIn(missing, cell["missing"])
                self.assertIsNone(cell["verdict"])

    def test_background_read_profile_deficit_inside_probe_span(self):
        name = "background/read-128-util_50.json"
        loaded = r9_summary(self.base["r9/read-128-util_50.json"], self.reg, "read-128-util_50")
        def move_completions(row):
            attempts = row["with_probe"]["attempts"]
            first, last = loaded["probe_span"]
            for attempt in attempts:
                if first <= attempt[4] < first + (last - first) // 5:
                    attempt[4] += (last - first) // 5
        evidence = self.altered(name, move_completions)
        with self.assertRaisesRegex(Incomplete, "background active limit|outside ±10%"):
            background_report(evidence.read(name), self.reg, "read-128-util_50", loaded, 500)

    def test_native_control_binds_independent_rungs_map_count_and_rates(self):
        reg = dict(registration_id="e" * 64, placement=CONTROL_PLACEMENT, seed=75007)
        fixture = {"i5-native/diagnostic.json": dict(
            output_kind="i5_local_timer_control", release_eligible=False, local_control=True,
            run_id=reg["registration_id"], schema_version=1, emulated_rtt_us=200, failure=None)}
        for size, accepted in CONTROL_SATURATION.items():
            profile = profile_for(reg, size)
            fixture[f"i5-native/{size}-saturation.json"] = dict(
                local_control=True, workers=1, profile=profile, ops_per_sec=accepted)
            duration = 100_000_000_000 // accepted
            for workers, decision in ((1, "continue"), (2, "below_gain")):
                fixture[f"i5-native/{size}-saturation-{workers}/level.json"] = dict(
                    workers=workers, planned=100, released=100, admitted=100, completed=100,
                    failures=0, decision=decision, peak_active=workers, service_elapsed_ns=duration,
                    started_ns=(workers - 1) * duration, ended_ns=workers * duration, ops_per_sec=accepted)
            for load, rate in (("inflight_1", None), ("util_50", accepted // 2),
                               ("util_80", 4 * accepted // 5)):
                phase = phase_artifacts(reg, size, load, 30_000_000, rate=rate, target=50_000,
                                        level=1024 if rate else 1, count=101)
                phase["admission"].update(local_control=True, preload_operations=0)
                fixture.update({f"i5-native/{size}-{load}/{name}.json": value
                                for name, value in phase.items()})
        report = native_control(MemoryEvidence(fixture))
        self.assertTrue(all(cell["observation"] for cell in report["cells"].values()))
        self.assertEqual(report["cells"]["4096-util_80"]["observation"]["offered_ops_per_sec"]["approx"],
                         4000)
        name = "i5-native/128-saturation-1/level.json"
        missing = native_control(MemoryEvidence(fixture, {name: None}))
        self.assertIn("control ladder", missing["cells"]["128-inflight_1"]["missing"])
        substitute = native_control(MemoryEvidence(fixture, {
            "i5-native/128-saturation.json": fixture["i5-native/4096-saturation.json"]}))
        self.assertIn("control ladder", substitute["cells"]["128-util_80"]["missing"])
        name = "i5-native/128-util_50/phase.json"
        counterfeit = dict(fixture[name], offered_ops_per_sec=8000)
        bad_rate = native_control(MemoryEvidence(fixture, {name: counterfeit}))
        self.assertIn("fresh saturation", bad_rate["cells"]["128-util_50"]["missing"]["GET ledger"])
        self.assertIsNone(bad_rate["cells"]["128-util_50"]["observation"])

    def test_timer_mode_rejects_an_ordinary_synthetic_bundle(self):
        report = native_control(MemoryEvidence(self.base))
        self.assertIn("native control", report["problems"])
        self.assertFalse(report["release_eligible"])


if __name__ == "__main__":
    unittest.main()

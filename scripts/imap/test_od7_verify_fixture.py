import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from od7_verify_fixture import diagnostic_rtt_summary, digest, read_json, replay, replay_ladder, seal, verify_ledger
from od7_verify_h33 import verify_window


ROOT = Path(os.environ["HYDRACACHE_OD7_H34_TEST_INPUT"]) if "HYDRACACHE_OD7_H34_TEST_INPUT" in os.environ else None
READ = "h32-read-owner-128-inflight_1"
BULK = "h32-bulk_group-owner-128-inflight_1"


def json_bytes(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


class FixtureReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if ROOT is None:
            raise unittest.SkipTest("use exported H3.4 synthetic input")
        cls.files = {p.name: p.read_bytes() for p in ROOT.iterdir() if p.name != "manifest.json"}

    def replay_files(self, missing=None, corrupt=None, stale_digest=False, prepare=None):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            for name, raw in self.files.items():
                if name != missing:
                    (root / name).write_bytes(raw)
            if corrupt and not stale_digest:
                self.corrupt(root, *corrupt)
            if prepare:
                prepare(root)
            seal(root)
            sha = digest((root / "manifest.json").read_bytes())
            if corrupt and stale_digest:
                self.corrupt(root, *corrupt)
            if prepare or (corrupt and not stale_digest):
                original_sha = digest((ROOT / "manifest.json").read_bytes())
                with self.assertRaisesRegex(ValueError, "manifest SHA-256"):
                    replay(root, original_sha)
            return replay(root, sha)

    @staticmethod
    def corrupt(root, name, mutate):
        path = root / name
        data = read_json(path.read_bytes())
        mutate(data)
        path.write_bytes(json_bytes(data))

    def test_exact_rank_and_all_family_counts(self):
        result = self.replay_files()
        self.assertFalse(result["publishable"])
        self.assertEqual(len(result["cells"]), 4)
        read = result["cells"]["read-owner-128-inflight_1"]
        self.assertEqual(read["p99_us"], 3000.0)
        self.assertEqual(read["confirmed"], 10_000)
        self.assertEqual(result["cells"]["conditional-owner-128-inflight_1"]["restore_calls"], 68)

    def test_missing_ledger_and_changed_bytes(self):
        with self.assertRaisesRegex(ValueError, "missing or invalid evidence file"):
            self.replay_files(missing=READ + "-ledger.json")
        with self.assertRaisesRegex(ValueError, "file SHA-256 mismatch"):
            self.replay_files(corrupt=("run.json", lambda r: r["cells"].clear()), stale_digest=True)

    def test_cross_bulk_version_order(self):
        def regress(bound):
            items = bound["ledger"]["attempts"][33]["batch_items"]
            self.assertEqual([(i["partition"], i["version"]) for i in items[10:12]], [(113, 67), (113, 68)])
            for item, version in zip(items[10:12], (5, 6)):
                item["version"] = version

        with self.assertRaisesRegex(ValueError, "slot 33: partition 113 epoch .* version 5 does not exceed 6 at slot 2"):
            self.replay_files(corrupt=(BULK + "-ledger.json", regress))

    def test_independent_partition_assignment(self):
        def swap(root):
            def swap_keys(plan):
                plan["keys"][0], plan["keys"][1] = plan["keys"][1], plan["keys"][0]

            name = BULK + "-plan.json"
            self.corrupt(root, name, swap_keys)
            sha = digest((root / name).read_bytes())
            (root / (BULK + "-plan-sha256.json")).write_bytes(json_bytes(sha))
            for suffix in ("-admission.json", "-ledger.json"):
                self.corrupt(root, BULK + suffix, lambda data: data.update(plan_sha256=sha))

        expected = ("set 0 key 0: computes partition 1; set 0 key 1: computes partition 1; "
                    "set 1 key 0: computes partition 0; set 1 key 1: computes partition 0")
        with self.assertRaisesRegex(ValueError, expected):
            self.replay_files(prepare=swap)

    def test_recomputed_manifest_still_rejects_bad_trace(self):
        def attempts(bound):
            return bound["ledger"]["attempts"]

        cases = [
            ("missing last row", READ + "-ledger.json", lambda b: attempts(b).pop(),
             "planned=10000, released=9999"),
            ("duplicate same size", READ + "-ledger.json", lambda b: attempts(b)[12].update(id=11),
             "slot 12: missing, duplicate"),
            ("foreign high ID", READ + "-ledger.json", lambda b: attempts(b)[12].update(id=10000),
             "slot 12: missing, duplicate"),
            ("bad read value", READ + "-ledger.json",
             lambda b: attempts(b)[12].update(observed_value_sha256="b" * 64), "slot 12: read value hash"),
            ("bad clock", READ + "-ledger.json",
             lambda b: attempts(b)[12]["primary"].update(reply_ns=1), "slot 12: inconsistent"),
            ("wrong endpoint", READ + "-ledger.json",
             lambda b: attempts(b)[12].update(endpoint_slot=4), "slot 12: wrong owner or endpoint"),
            ("foreign run", READ + "-ledger.json", lambda b: b.update(run_id="f" * 64),
             "ledger belongs to another run or plan"),
            ("wrong units", "run.json", lambda r: r["cells"][0].update(member_p99_us=3_000_000),
             "member_p99_us"),
            ("missing receipt", BULK + "-ledger.json", lambda b: attempts(b)[12]["batch_items"].pop(),
             "slot 12: expected 16 bulk receipts"),
            ("refusal", READ + "-ledger.json", lambda b: attempts(b)[12]["primary"].update(
                issue={"kind": "sdk", "code": "DeadlineExceeded"}), "slot 12: DeadlineExceeded"),
        ]
        for case, name, mutate, reason in cases:
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, reason):
                self.replay_files(corrupt=(name, mutate))

    def test_manifest_digest_is_external(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            (root / "manifest.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "manifest SHA-256"):
                replay(root, "a" * 64)

    def test_intentional_ladder_read_refusal_has_explicit_denominators(self):
        plan = read_json(self.files[READ + "-plan.json"])
        ledger = read_json(self.files[READ + "-ledger.json"])["ledger"]
        ledger["attempts"] = ledger["attempts"][:2]
        ledger["first_failure_id"] = 1
        row = ledger["attempts"][1]
        row.pop("observed_value_sha256")
        row["primary"]["issue"] = {
            "kind": "sdk", "code": "DeadlineExceeded", "peer_refused": True,
            "mutation_outcome_unproven": False,
        }
        stats = verify_ledger(plan, ledger, {"kind": "closed"}, 1, "read", allow_read_stop=True)
        self.assertEqual(stats["refusals_by_code"], {"DeadlineExceeded": 1})
        self.assertEqual(stats["refusal_denominator"], 2)
        self.assertEqual(stats["unissued"], 9998)


class BackgroundReplayTests(unittest.TestCase):
    def test_saturation_ladder_stops_at_first_low_gain(self):
        labels = ["h33-read-owner-128-saturation-1.json", "h33-read-owner-128-saturation-2.json"]
        phases = [
            {"workers": workers, "service_elapsed_ns": 10_000_000_000,
             "planned": count, "released": count, "admitted": count, "completed": count,
             "failures": 0, "peak_active": workers, "ops_per_sec": count / 10,
             "started_ns": workers, "ended_ns": workers + 1, "decision": decision}
            for workers, count, decision in ((1, 1000, "continue"), (2, 1040, "below_gain"))
        ]
        def fake_phase(get, config, run_id, family, route, size, phase, count, allow_read_stop):
            step = phases[int(phase[-1]) - 1]
            row = {**step, "confirmed": step["completed"], "issued": step["admitted"], "refusals_by_code": {}}
            return row, {"elapsed_ns": step["service_elapsed_ns"], "peak_active": step["peak_active"]}, {}

        with patch("od7_verify_fixture.phase_evidence", side_effect=fake_phase) as verify:
            rate, workers, _ = replay_ladder(dict(zip(labels, phases)).__getitem__, {"samples": 1000}, "run", "read", "owner", 128)
        self.assertEqual((rate, workers), (100.0, 1))
        self.assertEqual(verify.call_count, 2)

    def test_idle_cannot_be_substituted_for_loaded_rtt(self):
        samples = [{"condition":"idle", "id":i, "endpoint":i % 3, "request_bytes":0,
                    "response_bytes":34, "elapsed_ns":200_000} for i in range(6)]
        loaded = [{**row, "condition": "under_load", "elapsed_ns": 300_000} for row in samples]
        rtt = {"transport": "fixture_to_member_capabilities", "member_rtt_qualified": False,
               "conditions": ["idle", "under_load"], "samples": 6, "under_load_samples": 6,
               "p50_us": 200.0, "p99_us": 200.0, "under_load_p99_us": 300.0}
        diagnostic_rtt_summary(rtt, samples, loaded, 6)
        with self.assertRaisesRegex(ValueError, "under_load/sample 0: RTT condition mismatch"):
            diagnostic_rtt_summary(rtt, samples, samples, 6)

    def test_empty_background_and_mislabeled_probe(self):
        path = os.environ.get("HYDRACACHE_OD7_H34_BACKGROUND")
        if path is None:
            self.skipTest("use stored H3.3 background input")
        good = read_json(Path(path).read_bytes())
        self.assertGreater(verify_window(good)["load_probe_completed"], 0)
        empty = copy.deepcopy(good)
        empty["background"]["attempts"].clear()
        with self.assertRaisesRegex(ValueError, "background plan"):
            verify_window(empty)
        wrong = copy.deepcopy(good)
        for row in wrong["probe"]["result"]["Ok"]:
            row["request_bytes"] = 64
        with self.assertRaisesRegex(ValueError, "capabilities body"):
            verify_window(wrong)


if __name__ == "__main__":
    unittest.main()

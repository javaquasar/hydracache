import unittest
import copy
import json
import os
from pathlib import Path

from od7_verify_h33 import DIRECTIONS, verify_reused_keys, verify_scenario, verify_window


class EvidenceTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("HYDRACACHE_OD7_H33A_INPUT"), "requires H3.3a local evidence")
    def test_long_series_rejects_method_key_and_early_dependency(self):
        path = Path(os.environ["HYDRACACHE_OD7_H33A_INPUT"])
        plan = json.loads((path / "h33-background-plan.json").read_bytes())
        original = json.loads((path / "h33-background-window.json").read_bytes())
        self.assertEqual(verify_reused_keys(plan, original)["with_predecessor"]["count"], 529)
        for field, value, reason in (
            ("mutation_method", "delete", "method"),
            ("mutation_key_sha256", "0" * 64, "key"),
            ("key_ready_ns", 0, "early key access"),
        ):
            with self.subTest(field=field):
                bad = copy.deepcopy(original)
                bad["background"]["attempts"][271][field] = value
                with self.assertRaisesRegex(ValueError, reason):
                    verify_reused_keys(plan, bad)
        probe_without_put = copy.deepcopy(original)
        probe_without_put["probe"]["end_ns"] = original["background"]["attempts"][271]["done_ns"]
        with self.assertRaisesRegex(ValueError, "probe: both PUT and DELETE"):
            verify_reused_keys(plan, probe_without_put)
        no_put = copy.deepcopy(plan)
        for slot in no_put["slots"]:
            slot["operation"] = "delete"
        with self.assertRaisesRegex(ValueError, "slot 271: method"):
            verify_reused_keys(no_put, original)
    def test_six_directions_and_reject_repeated_sample(self):
        samples = []
        for loaded in (False, True):
            samples.append([
                {"context": {"ordinal": i, "run": 75_007, "loaded": loaded,
                             "from": DIRECTIONS[i % 6][0], "to": DIRECTIONS[i % 6][1]},
                 "request_bytes": 64, "response_bytes": 64,
                 "elapsed_ns": 300_000 if loaded else 200_000}
                for i in range(10_002)
            ])
        data = {"transport": "scripted", "member_rtt_qualified": False, "samples": samples}
        self.assertEqual(verify_scenario(data)["idle"], [1667] * 6)
        samples[0][3] = samples[0][2]
        with self.assertRaisesRegex(ValueError, "identity"):
            verify_scenario(data)

    def test_tail_completion_cannot_be_charged_to_probe(self):
        rows = [
            {"id": i, "scheduled_ns": i * 1_000_000_000, "released_ns": i * 1_000_000_000,
             "permit_ns": i * 1_000_000_000, "done_ns": i * 1_000_000_000 + 5,
             "primary": {"start_ns": i * 1_000_000_000,
                         "reply_ns": i * 1_000_000_000 + 5, "issue": None},
             "restore": None, "issue": None}
            for i in range(3)
        ]
        probes = [{"id": i, "endpoint": i % 3, "request_bytes": 0, "response_bytes": 34}
                  for i in range(60)]
        aggregate = {k: 2 for k in ("scheduled", "released", "admitted", "sdk_replies",
                                     "terminal", "completed")}
        aggregate.update(warmup_completed=1, inflight_start=0, inflight_end=0,
                         issue_rows=0, actual_ops_per_sec=1.0, problems=[],
                         release_lag_p99_us=0.0)
        data = {
            "window": {"warmup_ns": 1_000_000_000, "duration_ns": 2_000_000_000,
                       "minimum_warmup": 1, "minimum_completed": 1, "rate_tolerance": 0.1,
                       "max_growth": 0},
            "target_ops_per_sec": 1.0,
            "background": {"planned": 3, "first_failure_id": None, "attempts": rows, "peak_active": 1},
            "accounting": aggregate,
            "probe": {"start_ns": 1_000_000_000, "end_ns": 3_000_000_000, "result": {"Ok": probes}},
            "probe_overlap": {"admitted": 2, "completed": 2, "actual_ops_per_sec": 1.0},
        }
        self.assertEqual(verify_window(data)["load_probe_completed"], 2)
        rows[-1]["done_ns"] = 3_000_000_000
        with self.assertRaisesRegex(ValueError, "aggregate mismatch"):
            verify_window(data)


if __name__ == "__main__":
    unittest.main()

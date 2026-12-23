import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from r9_208 import (
    KEYS, REQUIRED, ROUTES, RTTS, SECOND, capacity_examples, cases, example_binding, export,
    issued_slots, make_group, verify_group,
)


class R9ModelTests(unittest.TestCase):
    def setUp(self):
        self.binding = example_binding(200, "owner")
        self.group = make_group(self.binding)

    def reject(self, reason):
        with self.assertRaisesRegex(ValueError, reason):
            verify_group(self.group, self.binding)

    def test_six_groups_and_exact_pooled_ranks(self):
        for rtt in RTTS:
            for route in ROUTES:
                with self.subTest(rtt=rtt, route=route):
                    binding = example_binding(rtt, route)
                    group = make_group(binding)
                    self.assertEqual([w["label"] for w in group["windows"]], list(REQUIRED))
                    result = verify_group(group, binding)
                    self.assertEqual(result["idle_ns"], rtt * 1000)
                    self.assertEqual(result["slots"], 24)
                    self.assertEqual(result["canonical_ns"], rtt * 1000 + 5)
                    self.assertEqual(result["loaded_ns"], {
                        key: rtt * 1000 + 8 + 3 * index for index, key in enumerate(KEYS)
                    })

    def test_phase_budget_estimates_and_partial_attempt(self):
        estimates = capacity_examples()
        self.assertEqual({key: value["slots"] for key, value in estimates.items()}, {
            "shared_idle_six_reads": 24, "idle_per_read": 39, "both_routes_one_registration": 42,
        })
        self.assertEqual([value["within_capacity"] for value in estimates.values()],
                         [True, False, False])
        rows = cases()
        self.group = rows["cost_two"]
        self.assertEqual(verify_group(self.group, self.binding)["slots"], 30)
        self.assertEqual(verify_group(self.group, self.binding)["cost_slots"], 6)
        self.group = rows["partial32"]
        self.assertEqual(issued_slots(self.group["windows"]), 32)
        self.reject("r9_phase_stopped")
        self.group = rows["cost_three"]
        self.assertEqual(issued_slots(self.group["windows"]), 33)
        self.reject("r9_capacity")

    def test_issued_after_stop_and_phase_gaps(self):
        phase = self.group["windows"][0]["phases"][1]
        phase["stopped"] = "direction_busy"
        self.reject("r9_phase_stopped")
        phase["stopped"] = None
        self.group["windows"][0]["phases"].pop(1)
        self.reject("r9_phase_sequence")

    def test_sequence_and_loaded_identity(self):
        phase = self.group["windows"][1]["phases"][0]
        phase["run"] = 1
        self.reject("r9_phase_sequence")
        phase["run"] = 4
        phase["loaded"] = False
        self.reject("r9_phase_sequence")
        phase["loaded"] = True
        phase["run"] = True
        self.reject("r9_phase_sequence")

    def test_phase_inventory(self):
        phase = self.group["windows"][0]["phases"][2]
        phase["counts"][-1] -= 1
        self.reject("r9_phase_counts")
        phase["counts"][-1] += 1
        phase["buckets"][-1][-1][-1] -= 1
        self.reject("r9_direction_count")

    def test_rpc_profile_and_idle_floor(self):
        phase = self.group["windows"][0]["phases"][2]
        phase["request_bytes"] = 63
        self.reject("r9_rpc_profile")
        phase["request_bytes"] = 64
        phase["buckets"] = [[[20000, 1667]] for _ in range(6)]
        self.reject("r9_idle_floor")

    def test_long_direction_tail_despite_unchanged_p99(self):
        phase = self.group["windows"][0]["phases"][2]
        buckets = phase["buckets"][0]
        duration, _ = buckets[-1]
        buckets[-1] = [20_000_000, 16]
        self.reject("r9_direction_busy")
        # A long final observation can fit when all earlier ones could end
        # by the next deadline. An RTT equal to the step may also fit.
        buckets[-1:] = [[duration, 14], [15_000_000, 1], [100_000_000, 1]]
        result = verify_group(self.group, self.binding)
        self.assertEqual(result["idle_ns"], 200000)
        buckets[-1][0] += 1
        self.reject("r9_buckets")

    def test_foreign_idle_generation_expiry_and_drain_receipt(self):
        for case, reason in (
            ("foreign_idle", "r9_window_binding"),
            ("other_generation", "r9_window_binding"),
            ("expired", "r9_expiry"),
            ("lost_drain", "r9_window_drain"),
        ):
            with self.subTest(case=case):
                self.group = cases()[case]
                self.reject(reason)

    def test_group_scope_even_when_idle_latency_matches(self):
        other = make_group(example_binding(200, "non_owner"))
        self.group["windows"][0] = other["windows"][0]
        self.reject("r9_window_binding")

    def move_ladder(self, key, delta):
        ladder = self.group["ladders"][key]
        original_end = ladder["end_ns"]
        for level in ladder["levels"]:
            level["start_ns"] += delta
            level["end_ns"] += delta
        ladder["end_ns"] += delta
        for window in self.group["windows"]:
            if window["ladder_end_ns"] == original_end:
                window["ladder_end_ns"] += delta

    def test_all_ladders_finish_before_idle(self):
        self.move_ladder("write-128", 6 * SECOND)
        self.reject("r9_ladders_before_idle")

    def test_ladders_cannot_overlap(self):
        self.move_ladder("4096", -SECOND)
        self.reject("r9_ladder_overlap")

    def test_fresh_ladder_link(self):
        self.group["windows"][2]["ladder_end_ns"] -= 1
        self.reject("r9_ladder_link")

    def test_loaded_window_exact_background_warmup(self):
        window = self.group["windows"][2]
        phase = window["phases"][-1]
        phase["start_ns"] += 1
        phase["end_ns"] += 1
        window["end_ns"] += 1
        window["background"]["end_ns"] += 1
        self.reject("r9_background_warmup")

    def test_canonical_write_and_loaded_work(self):
        window = self.group["windows"][1]
        window["operation"] = "read"
        self.reject("r9_window_profile")
        window["operation"] = "write"
        window["background"]["completed"] -= 1
        self.reject("r9_background_outcomes")
        window["background"]["completed"] += 1
        window["background"]["planned"] += 1
        window["background"]["completed"] += 1
        self.reject("r9_background_rate")

    def test_overlap_and_missing_measurement_window(self):
        window, following = self.group["windows"][1:3]
        then = window["drained_ns"]
        window["drained_ns"] = following["start_ns"] + 1
        self.reject("r9_prior_drain")
        window["drained_ns"] = then
        self.group["windows"].pop()
        self.reject("r9_missing_window")

    def test_export_is_deterministic_and_never_publishable(self):
        with TemporaryDirectory(dir=Path.cwd()) as first, TemporaryDirectory(dir=Path.cwd()) as second:
            a, b = Path(first), Path(second)
            export(a)
            export(b)
            self.assertEqual({p.name: p.read_bytes() for p in a.iterdir()},
                             {p.name: p.read_bytes() for p in b.iterdir()})
            results = json.loads((a / "r9-model-results.json").read_bytes())
            self.assertEqual(len(results), 13)
            self.assertEqual(sum(r["status"] == "complete" for r in results.values()), 7)
            self.assertTrue(all(not r["publishable"] and not r["release_eligible"]
                                for r in results.values()))


if __name__ == "__main__":
    unittest.main()

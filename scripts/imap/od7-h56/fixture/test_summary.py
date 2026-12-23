from pathlib import Path
import unittest
from unittest.mock import patch

from summary import (compact_report, compare_variants, exact_comparison, placement_change, summarize,
                     within_gate)
from summary_resources import aggregate_resources


def latency(stamp):
    return {scope: {"confirmed": 100, "reply_from_schedule": stamp, "reply_from_sdk": stamp}
            for scope in ("all", "follower1", "follower2")}


def topology(slots, owners):
    mapping = {slot: role for role, slot in slots.items()}
    return {"slots": slots, "key_plan_sha256": "example", "leader_term": 4, "leader_epoch": 2,
            "partition_roles": [mapping[slot] for slot in owners],
            "partition_owner_slots": owners, "request_partitions_by_id": [2, 0, 1, 2]}


def attempt(profile, stamp):
    return {"attempt": profile, "status": "verified", "native_status": "verified",
            "launch": {"scope": "scope", "build_receipt_sha256": "build", "registration_sha256": "reg"},
            "topology": topology({"leader": 1, "follower1": 0, "follower2": 2}, [0, 1, 2]),
            "arms": {arm: {"p99_ns": latency(stamp)} for arm in "AB"}}


class SummaryTests(unittest.TestCase):
    def test_compact_keeps_incomplete_attempts(self):
        state = {"status": "incomplete", "blocks": [], "findings": ["missing transfer"], "b_vs_a": None}
        report = {"attempts": {"plain": state}, "status": "partial", "qualification": False}
        compact = compact_report(report)
        self.assertEqual(compact["status"], "partial")
        self.assertEqual(compact["attempts"]["plain"]["findings"], ["missing transfer"])
        self.assertIsNone(compact["attempts"]["plain"]["b_vs_a"])

    def test_six_observations_require_one_ordered_execution(self):
        registration, results = {}, {}
        slot = 1
        for generator in ("c1", "linux", "tokio"):
            for profile in ("plain", "instrumented"):
                name = f"h56-{slot}-{generator}-{profile}"
                registration[name] = {"generator": generator, "profile": profile, "stage": "observation"}
                row = attempt(name, 1_000)
                row["launch"].update(started_utc=f"2026-12-15T15:{slot:02}:00+00:00",
                                     finished_utc=f"2026-12-15T15:{slot:02}:30+00:00")
                results[name] = row
                slot += 1
        paths = [Path(name) for name in registration]
        with patch("summary.registration", return_value=("protocol", registration)), patch(
            "summary.attempt_report", side_effect=lambda path, _: results[path.name]
        ):
            result = summarize(paths, Path("protocol.json"))
            self.assertEqual(result["status"], "all_six_observations_verified")
            self.assertEqual(summarize(paths[:-1], Path("protocol.json"))["status"], "partial")
            results[paths[-1].name]["status"] = "incomplete"
            self.assertEqual(summarize(paths, Path("protocol.json"))["status"],
                             "all_six_native_verified_with_observation_gaps")
            results[paths[-1].name]["launch"]["started_utc"] = "2026-12-15T15:01:00+00:00"
            self.assertEqual(summarize(paths, Path("protocol.json"))["status"], "partial")

    def test_exact_p99_gate_in_both_directions(self):
        baseline = latency(1_000)
        for value in (950, 1_050):
            effect = exact_comparison(baseline, latency(value))
            self.assertTrue(within_gate(effect))
            self.assertEqual(sum(len(scope) for scope in effect.values()), 6)
        self.assertFalse(within_gate(exact_comparison(baseline, latency(949))))
        self.assertFalse(within_gate(exact_comparison(baseline, latency(1_051))))
        self.assertFalse(within_gate(exact_comparison(latency(0), latency(0))))

    def test_changed_leader_keeps_physical_roles_visible(self):
        a = topology({"leader": 1, "follower1": 0, "follower2": 2}, [0, 1, 2])
        b = topology({"leader": 0, "follower1": 1, "follower2": 2}, [0, 1, 2])
        result = placement_change(a, b)
        self.assertEqual(result["changed_physical_owner_partitions"], 0)
        self.assertTrue(result["same_partition_order_by_id"])
        self.assertEqual(result["same_physical_slot_by_role"],
                         {"leader": False, "follower1": False, "follower2": True})
        self.assertEqual(result["role_transitions_by_planned_id"],
                         {"follower1->leader": 1, "follower2->follower2": 2, "leader->follower1": 1})

    def test_no_contrast_for_missing_or_mismatched_attempt(self):
        a, b = attempt("plain", 1_000), attempt("instrumented", 1_049)
        self.assertIsNone(compare_variants(a, None)["effects"])
        b["status"] = "incomplete"
        self.assertEqual(compare_variants(a, b)["status"], "native_only")
        b["native_status"] = "incomplete"
        self.assertIsNone(compare_variants(a, b)["effects"])
        b["status"] = "verified"
        b["native_status"] = "verified"
        result = compare_variants(a, b)
        self.assertTrue(result["restart_confounded"])
        self.assertEqual(result["effects"]["A"]["all"]["reply_from_schedule"]["b_minus_a_ns"], 49)
        b["topology"] = topology({"leader": 0, "follower1": 1, "follower2": 2}, [0, 1, 2])
        self.assertEqual(set(compare_variants(a, b)["same_physical_follower_effects"]), {2})
        b["launch"]["build_receipt_sha256"] = "different"
        self.assertIsNone(compare_variants(a, b)["effects"])

    def test_missing_tid_switches_are_null_and_not_zero(self):
        process = {"pid": 7, "slot": None, "role": "generator"}
        sample = {"process": process, "process_start_ticks": 4, "clk_tck": 100, "duration_ns": 10,
                  "user_ticks": 3, "system_ticks": 2, "duration_below_tick_quantum": True,
                  "matched_tids": [], "matched_tid_totals": None, "unmatched_before": [],
                  "unmatched_after": [], "unreadable_before": None, "unreadable_after": None}
        one = {"arm": "A", "index": 0, "resources": {"window": [sample]}}
        group = aggregate_resources([one], "A", "ABBABAAB")["window"]["processes"][0]
        self.assertEqual(group["cpu"]["user_ticks"]["sum_observed"], 3)
        self.assertFalse(group["cpu"]["user_ticks"]["complete"])
        self.assertEqual(group["cpu"]["user_ticks"]["expected_blocks"], 4)
        self.assertIsNone(group["matched_tid_totals"]["voluntary"]["sum_observed"])
        self.assertFalse(group["matched_tid_totals"]["voluntary"]["complete"])
        self.assertEqual(group["blocks_below_tick_quantum"], [0])


if __name__ == "__main__":
    unittest.main()

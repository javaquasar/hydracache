from copy import deepcopy
from pathlib import Path
import unittest

from lanes import arm, describe


SLICE = 500_000_000
HISTORICAL = Path(__file__).resolve().parents[6] / "target/od7-pipeline-075/section-164/runs"


def observation(block, ident, slot, planned, start, end, older=0, ties=0):
    return dict(block=block, id=ident, slot=slot, scheduled_ns=planned, sdk_start_ns=start,
                sdk_reply_ns=end, pre_sdk_ns=start-planned, reply_from_schedule=end-planned,
                reply_from_sdk=end-start, older_unanswered=older, coincident_starts=ties)


class Lanes(unittest.TestCase):
    def test_round_robin_follows_id_in_each_slot_and_not_start_order(self):
        rows = [observation(0, i, s, 0, t, e) for i, (s,t,e) in enumerate(
            ((0, 3, 10), (1, 2, 8), (0, 1, 7), (0, 5, 6), (1, 6, 8), (2, 6, 9)))]
        for row in rows:
            row["older_unanswered"] = sum(row["slot"] == r["slot"] and
                                         r["sdk_start_ns"] < row["sdk_start_ns"] < r["sdk_reply_ns"]
                                         for r in rows)
        original = deepcopy(rows)
        result = describe(rows, 2, 6)
        self.assertEqual(rows, original)
        self.assertEqual([(r["slot"], r["lane"], r["n"]) for r in result["lanes"]],
                         [(0, 0, 2), (0, 1, 1), (1, 0, 1), (1, 1, 1), (2, 0, 1), (2, 1, 0)])
        self.assertEqual(result["all"]["p99"]["reply_from_schedule"]["id"], 0)
        rank = result["slots"][0]["p99"]["reply_from_schedule"]
        self.assertEqual([rank[k] for k in ("lane", "slot_overlap_ns", "lane_overlap_ns",
                                           "slot_remaining_ns", "lane_remaining_ns")], [0, 4, 0, 3, 7])
        self.assertEqual(result["slots"][0]["peak_pending"], 3)
        self.assertEqual(result["lanes"][0]["peak_pending"], 2)

    def test_strictly_earlier_and_synchronized_window(self):
        rows = [observation(1, i, i // 2, 0, 2, 2*SLICE, ties=1) for i in range(6)]
        result = describe(rows, 2, SLICE+10)
        self.assertEqual(result["deficit"], dict(full_windows=1, all_slots=1, all_lanes=1))
        first, partial = result["intervals"]
        self.assertEqual([first["all"][k] for k in ("starts","replies","pending_end","peak_pending")],
                         [6, 0, 6, 6])
        self.assertEqual(first["all"]["oldest_pending_end_ns"], SLICE-2)
        self.assertEqual(partial["all"]["max_pending_age_ns"], SLICE+8)
        self.assertFalse(partial["all_lanes_deficit"])
        self.assertEqual(result["last_500ms"]["all"]["pending_start"], 6)
        rank = result["all"]["p99"]["reply_from_schedule"]
        self.assertEqual([rank[k] for k in ("slot_older", "slot_ties", "lane_ties", "slot_overlap_ns")],
                         [0, 1, 0, 0])

    def test_answers_on_boundary_and_age_of_calls_that_already_replied(self):
        rows = [observation(0, 0, 0, 0, 1, SLICE), observation(0, 1, 0, 0, SLICE, SLICE+4)]
        result = describe(rows, 1, SLICE+5)
        first, second = result["intervals"]
        self.assertEqual([first["all"][k] for k in ("starts", "replies", "pending_end")], [2, 1, 1])
        self.assertEqual(first["all"]["max_pending_age_ns"], SLICE-1)
        self.assertEqual(first["all"]["oldest_pending_end_ns"], 0)
        self.assertEqual(second["all"]["max_pending_age_ns"], 4)
        self.assertIsNone(second["all"]["oldest_pending_end_ns"])

    def test_rejects_missing_prefix_and_mismatched_census_and_lane(self):
        row = observation(0, 0, 0, 0, 1, 3, older=1)
        with self.assertRaisesRegex(ValueError, "primary slot census"):
            describe([row], 1, 5)
        self.assertEqual(describe([row], 1, 5, check_slot_census=False)["all"]["n"], 1)
        with self.assertRaisesRegex(ValueError, "contiguous"):
            describe([dict(row, id=1)], 2, 5)
        with self.assertRaisesRegex(ValueError, "executed lane"):
            describe([dict(row, connection_lane=1)], 2, 5)

    def test_empty_prefix_and_unsupported_width(self):
        result = describe([], 2, 0)
        self.assertEqual(result["all"]["n"], 0)
        self.assertEqual(result["all"]["peak_pending"], 0)
        self.assertIsNone(result["all"]["p99"]["reply_from_schedule"])
        self.assertEqual(result["intervals"], [])
        with self.assertRaises(ValueError):
            describe([], False, 0)
        with self.assertRaisesRegex(ValueError, "complete arm"):
            arm([], 2)

    def test_arm_resets_clocks_and_routes_and_has_491_above_rank(self):
        blocks = [[observation(b, i, i%3, i*10, i*10+1, i*10+2+b) for i in range(12_288)]
                  for b in (0, 2, 5, 7)]
        result = arm(blocks, 2)
        self.assertEqual(result["all"]["n"], 49_152)
        self.assertEqual(result["all"]["tail"]["n"], 491)
        witnesses = result["all"]["tail"]["witnesses"]
        self.assertEqual(len(witnesses), 491)
        self.assertTrue(all(r["block"] == 7 and
                            r["reply_from_schedule"] == r["pre_sdk_ns"] + r["lane_remaining_ns"] and
                            r["lane_overlap_ns"] == r["slot_overlap_ns"] == 0 for r in witnesses))
        self.assertEqual(result["all"]["peak_pending"], 1)
        self.assertEqual(result["all"]["p99"]["reply_from_schedule"]["block"], 7)
        self.assertTrue(all(r["n"] == 8192 for r in result["lanes"]))


class ArchivedFlow(unittest.TestCase):
    def test_matches_primary_shutoff_witness_and_slots(self):
        tag = "r04-full-reverse"
        if not (HISTORICAL / (tag+".tar.gz")).is_file():
            self.skipTest("local §164 positive-control archive unavailable")
        from flow import analyze
        phase = analyze(HISTORICAL, tag)["blocks"][2]["measurement"]
        result = describe(phase["observations"], 1, phase["issue_end_ns"])
        self.assertEqual(result["all"]["n"], 3918)
        self.assertEqual(result["last_500ms"]["all"]["pending_end"], 1015)
        for derived, original in zip(result["last_500ms"]["slots"],
                                     phase["final_500ms"]["slots"][:3], strict=True):
            self.assertEqual({k: derived[k] for k in original["sdk"] if k != "known_unanswered_end"},
                             {k:v for k,v in original["sdk"].items() if k != "known_unanswered_end"})
        self.assertEqual(result["all"]["p99"]["reply_from_schedule"]["reply_from_schedule"],
                         phase["summary"]["all"]["reply_from_schedule"]["p99"]["reply_from_schedule"])


if __name__ == "__main__":
    unittest.main()

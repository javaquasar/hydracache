import json
from pathlib import Path
import tempfile
import unittest

from summarize import closest_controls, controls_by_owner, duration, native_owner_p99, rank_index, sensitivity


class H6CohortTests(unittest.TestCase):
    def test_registered_rank_and_physical_owner_controls(self):
        def row(request, block=4, slot=2):
            return {"id": request, "block": block, "slot": slot}

        controls = controls_by_owner(
            [row(i) for i in range(10, 22)] + [row(100, block=1), row(100, slot=1)]
        )
        self.assertEqual(49152 - rank_index(49152, 99), 491)
        self.assertEqual([r["id"] for r in closest_controls(row(16), controls)], [16, 15, 17, 14, 18])
        self.assertEqual([r["id"] for r in closest_controls(row(99, block=1), controls)], [100])
        self.assertEqual(closest_controls(row(99, block=1, slot=1), controls), [])

    def test_replacement_retains_uncovered_ids_in_denominator(self):
        target = {"block": 4, "id": 8, "slot": 2, "role": "follower", "context": "test",
                  "reply": 905_000, "done": 910_000, "intervals": {"read": duration(100_000, 110_000)}}
        unchanged = {**target, "id": 9, "intervals": {}}
        donor = {**target, "id": 10, "intervals": {"read": duration(35_000, 40_000)}}
        ledger = []
        output = sensitivity([target, unchanged], {(4, 8): [donor], (4, 9): []}, ledger.append)
        cut = output["888000"]
        self.assertEqual(cut["denominator"], 2)
        self.assertEqual(cut["observed_exceedances"], {"reply": 2, "done": 2})
        self.assertEqual(cut["bands_with_50us_margin"]["reply"]["upper_half"], 2)
        self.assertEqual(cut["one_interval_replacements"]["read"]["reply_exceedances"], [1, 1])
        self.assertEqual([row["controls"] for row in ledger if row["cut_ns"] == 888_000], [[10], []])

    def test_native_control_compares_same_owner_and_stage(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "plan.json").write_text(json.dumps({"slots": [{"id": 4, "owner": 0}]}))
            for index, (arm, marked, reply) in enumerate((("A", False, 6), ("B", True, 7))):
                attempt = {"id": 4, "owner_slot": 0, "endpoint_slot": 0, "issue": None,
                           "scheduled_ns": 1, "primary": {"start_ns": 2, "reply_ns": reply, "issue": None},
                           "done_ns": 8}
                block = {"arm": arm, "marked": marked,
                         "measurement": {"phase": {"attempts": [attempt]}}}
                (path / f"block-{index:03d}.json").write_text(json.dumps(block))
            p99 = native_owner_p99(path, {0: "leader"}, 1)["0"]["p99"]
            self.assertEqual(p99["reply_from_schedule"], {"A_ns": 5, "B_ns": 6, "B_minus_A_percent": 20.0})
            self.assertEqual(p99["done_from_sdk"], {"A_ns": 6, "B_ns": 6, "B_minus_A_percent": 0.0})


if __name__ == "__main__":
    unittest.main()

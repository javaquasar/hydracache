"""Verify the comparison readers on immutable archives and reject mismatched inputs."""

import copy
from pathlib import Path
import unittest

import numpy as np

import match_ids as check
from periods_comparison import SCOPE, STAGE, read_position

SECTION = Path("target/od7-pipeline-075/section-176g")
AA = "order176e-176g-aa"
ORIGINAL = "aa-1-original"
CAP4 = "aa-1-cap4"
ROWS = {ORIGINAL: ("original", 1, "ABBABAAB"), CAP4: ("cap4", 1, "ABBABAAB")}


class ArchivedBindings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cases = {}
        for name in ROWS:
            path = SECTION / AA / "attempts" / name
            cases[name] = read_position(path, scope=AA, stage="aa", definitions=ROWS)
        cls.original, cls.cap4 = cases[ORIGINAL], cases[CAP4]

    def test_strict_cli_scope_excludes_aa(self):
        self.assertEqual(STAGE, "policy_comparison")
        for name in ROWS:
            with self.assertRaisesRegex(ValueError, "registered comparison attempt"):
                read_position(SECTION / AA / "attempts" / name)
        self.assertNotEqual(SCOPE, AA)

    def test_forward_periods_preserve_reference(self):
        for name, binding in ((ORIGINAL, self.original), (CAP4, self.cap4)):
            doc = check.read(SECTION / "observations" / name / "summary.json")
            frame, warm, bridge = check.periods.observations(binding["blocks"], binding["arms"])
            self.assertEqual(len(frame["block"]), 98304)
            self.assertGreater(len(warm), 0)
            self.assertEqual(bridge, doc["bridge_width_ns"])
            self.assertEqual(check.fit_forward(frame),
                             [int(x) for x in self.forward_reference(name).split()])

    @staticmethod
    def forward_reference(name):
        import csv

        with (SECTION / "observations" / name / "centers.csv").open(newline="", encoding="utf-8") as file:
            return next(row["centers_ns"] for row in csv.DictReader(file)
                        if row["method"] == "forward" and row["period_ms"] == "750")

    def test_every_frozen_group_and_identity(self):
        table, inverse = check.cohorts(self.original, self.cap4)
        self.assertEqual(table["cohort"].value_counts().to_dict(), check.COUNTS)
        self.assertEqual(table.loc[table["cohort"] == "old_follower_5_plus", "slot_change"].eq(0).sum(), 45)
        self.assertEqual(table["cap4_ordinal"].tolist(), inverse.tolist())
        bad = self.cap4 | {"order": copy.deepcopy(self.cap4["order"])}
        corrupt = bad["order"]["mapping"]["ordinal_by_original"]
        corrupt[0] = corrupt[1]
        with self.assertRaisesRegex(ValueError, "not an inverse"):
            check.cohorts(self.original, bad)

    def test_reject_route_change_at_unchanged_id(self):
        bad = self.cap4 | {"measurement": copy.deepcopy(self.cap4["measurement"])}
        bad["measurement"]["slots"][0]["endpoint"] = 0
        with self.assertRaisesRegex(ValueError, "operation changed"):
            check.cohorts(self.original, bad)

    def test_full_size_block_is_a_bijection_and_uses_its_own_schedule(self):
        base, inverse = check.cohorts(self.original, self.cap4)
        matched, sdk_order = check.match_block(base, inverse, self.original, self.cap4, 3, ([0], [0]))
        self.assertEqual(len(matched), 12288)
        self.assertEqual(matched["original_id"].nunique(), 12288)
        self.assertEqual(matched["cap4_ordinal"].nunique(), 12288)
        self.assertEqual(set(matched["arm"]), {"A"})
        self.assertEqual(matched["cap4_scheduled_ns"].sub(matched["original_scheduled_ns"]).tolist(),
                         matched["release_shift_ns"].tolist())
        for clock in ("sdk", "schedule"):
            self.assertTrue(np.all(matched[f"delta_{clock}_ns"] ==
                                   matched[f"cap4_{clock}_ns"] - matched[f"original_{clock}_ns"]))
        self.assertEqual([x["n"] for x in sdk_order], [12288, 12288])

    def test_first_two_blocks_have_no_out_of_sample_period_label(self):
        block, result = check.timing_block(self.cap4, 0, [0])
        self.assertEqual(set(block["period_inside"]), {-1})
        self.assertEqual(set(block["period_inside_sdk"]), {-1})
        self.assertEqual(result["arm"], "A")

    def test_summary_ranks_and_drift_on_synthetic_samples(self):
        source, _ = check.cohorts(self.original, self.cap4)
        shapes = []
        for arm in "AB":
            for _ in range(4):
                block = source[["owner", "cohort"]].copy()
                block["traversal"] = 1
                block["arm"] = arm
                for variant, delay in (("original", 10), ("cap4", 20)):
                    for clock in ("sdk", "schedule"):
                        block[f"{variant}_{clock}_ns"] = delay
                    for key in ("same", "other", "start_gap_ns", "reply_gap_ns", "since_same_reply_ns",
                                "since_any_reply_ns", "previous_id"):
                        block[f"{variant}_{key}"] = 0
                shapes.append(block)
        whole = check.pd.concat(shapes, ignore_index=True)
        first = list(check.cohort_summary(whole))
        arm_all = next(x for x in first if (x["arm"], x["role"], x["cohort"]) == ("A", "all", "all"))
        self.assertEqual(arm_all["n"], 49152)
        self.assertEqual(arm_all["delta_sdk_p99_ns"], 10)
        self.assertEqual(arm_all["delta_sdk_p99_percent"], 100.0)
        self.assertEqual(arm_all["cap4_no_same_n"], arm_all["n"])
        self.assertEqual(arm_all["original_sdk_ge_1200000_n"], 0)
        whole["traversal"] = 2
        whole["cap4_sdk_ns"] = 30
        second = list(check.cohort_summary(whole))
        drift = check.drift_rows(first + second)
        both = next(x for x in drift if (x["arm"], x["role"], x["cohort"]) == ("A", "all", "all"))
        self.assertEqual(both["traversal_2_minus_1_delta_sdk_p99_ns"], 10)
        self.assertEqual(both["traversal_2_minus_1_delta_schedule_p99_ns"], 0)


if __name__ == "__main__":
    unittest.main()

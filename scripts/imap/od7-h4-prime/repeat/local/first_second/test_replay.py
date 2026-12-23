"""Regression checks against frozen archives and intentionally altered inputs."""
import copy
from pathlib import Path
import unittest

import readers
import replay
import summary


class ArchiveChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = list(readers.catalog(Path(".")))
        runs, cls.case = cls.catalog[0]
        path = runs / (cls.case["tag"] + ".tar.gz")
        cls.data = readers.metadata(path)
        cls.run_meta, cls.slots = readers.profile(cls.data, cls.case)
        cls.block = readers.original.archive(runs, cls.case["tag"])[2]["evidence/block-007.json"]

    def test_population(self):
        self.assertEqual(len(self.catalog), 18)
        self.assertEqual(sum(r["width"] == 1 for _, r in self.catalog), 14)
        self.assertEqual(sum(r["series"] == "V" for _, r in self.catalog), 2)
        self.assertEqual(readers.DEADLINES[1745] < readers.ONE < readers.DEADLINES[1746], True)

    def test_clock_origin_and_gap(self):
        # Ten negative raw residuals share one physical phase origin in U01 block 7.
        b = self.block
        _, bracket, left, _ = readers.validate_phase(b["warmup"], self.slots, 1024, 1, False)
        self.assertEqual(len(bracket["negative_ticket_residuals"]), 10)
        self.assertEqual((left, bracket["origin_right_ns"]), (6319, 7750))
        w = b["warmup"]
        warm = dict(clock_start_mono_ns=w["clock"]["start_mono_ns"],
                    last_reply_ns=max(x["primary"]["reply_ns"] for x in w["phase"]["attempts"]))
        first = min(x["producer_release_mono_ns"] for x in b["measurement"]["releases"])
        result = replay.consistent_gap(warm, first, dict(clock=bracket, compatible_left_ns=left))
        self.assertEqual(result, {"min_ns": 23398763, "max_ns": 23400194})
        with self.assertRaisesRegex(ValueError, "no feasible"):
            readers.common_origin(bracket, [dict(producer_release_ns=7752, ticket_receive_ns=1)])

    def test_wrong_profile(self):
        for key, value in (("quickack_variant", "B"), ("observation_sensors", "on"),
                           ("connections_per_slot", 2), ("rate_percent", 50), ("clk_tck", 1000)):
            data = dict(self.data)
            data["evidence/run.json"] = dict(self.run_meta, **{key: value})
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "profile"):
                readers.profile(data, self.case)

    def test_altered_key_and_term(self):
        changed = copy.deepcopy(self.data)
        changed["evidence/plan.json"]["keys"][0][0] += "x"
        with self.assertRaisesRegex(ValueError, "keys"):
            readers.profile(changed, self.case)
        changed["evidence/owners-block-007-before-issue.json"]["observation"]["Ok"]["placement"]["leader"]["term"] = 2
        with self.assertRaisesRegex(ValueError, "term"):
            readers.check_block(self.block, 7, self.case, changed)

    def test_changed_slot_or_clock(self):
        for key in ("owner_slot", "scheduled_ns"):
            warm = copy.deepcopy(self.block["warmup"])
            warm["phase"]["attempts"][0][key] += 1
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "route|calendar"):
                readers.validate_phase(warm, self.slots, 1024, 1, False)

    def test_changed_cpu_process(self):
        warm = copy.deepcopy(self.block["warmup"])
        warm["resources"]["after"][1]["process"]["pid"] += 1
        bridge = readers.original.clock_bridge(warm["clock"], {x["id"]: x for x in warm["releases"]})
        with self.assertRaisesRegex(ValueError, "PID"):
            readers.cpu(warm, self.data["evidence/cpu-block-007-warmup.json"], self.run_meta, bridge, 1024)

    def test_no_double_count_on_edge(self):
        rows = [dict(owner_slot=0, scheduled_ns=0, primary=dict(start_ns=0, reply_ns=500000000)),
                dict(owner_slot=1, scheduled_ns=500000000,
                     primary=dict(start_ns=500000000, reply_ns=1000000001))]
        slices = replay.slot_slices(rows, None)
        self.assertEqual([r["starts"] for r in slices], [1, 0, 0, 0, 1, 0, 0, 0, 0, 0])
        self.assertEqual([r["pending"] for r in slices], [1] * 10)
        self.assertEqual(sum(r["replies"] for r in slices), 1)
        self.assertEqual(summary.category(dict(total_ns=6, before_sdk_ns=3, overlap_ns=3,
                                               remainder_ns=0)), "mixed")


if __name__ == "__main__":
    unittest.main()

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from d1_208 import CELLS, _example_binding, controls, export, make_d1, reseal, verify_d1


class D1ModelTests(unittest.TestCase):
    def setUp(self):
        self.binding = _example_binding()
        self.key = "128-util_50"
        self.receipt = make_d1(self.binding, self.key)

    def test_six_cells_and_both_routes(self):
        for rtt in (200, 500, 1000):
            owner = {**self.binding, "rtt_us": rtt}
            other = {**owner, "route": "non_owner"}
            for key, local_ns in CELLS.items():
                with self.subTest(rtt=rtt, cell=key):
                    by_route = [make_d1(binding, key) for binding in (owner, other)]
                    self.assertNotEqual(by_route[0]["source_id"], by_route[1]["source_id"])
                    for receipt, binding in zip(by_route, (owner, other), strict=True):
                        self.assertEqual(verify_d1(receipt, binding, key), local_ns)

    def test_every_binding_dimension(self):
        for field in self.binding:
            with self.subTest(field=field):
                changed = dict(self.binding)
                replacement = {"route": "non_owner", "rtt_us": 500, "generation": 2, "attempt": 2}
                changed[field] = replacement.get(field, "0" * 64)
                with self.assertRaisesRegex(ValueError, "binding or cell"):
                    verify_d1(self.receipt, changed, self.key)
                forged = {**self.receipt, "binding": changed}
                reseal(forged)
                with self.assertRaisesRegex(ValueError, "source identity"):
                    verify_d1(forged, changed, self.key)

    def test_seed_75007_pair_order(self):
        expected = [["b", "a"], ["a", "b"], ["b", "a"], ["a", "b"], ["b", "a"], ["a", "b"]]
        for stage in ("aa", "ab"):
            with self.subTest(stage=stage):
                pairs = self.receipt["pairs"][stage]
                self.assertEqual([pair["order"] for pair in pairs], expected)
                altered = deepcopy(self.receipt)
                altered["pairs"][stage][0]["order"].reverse()
                reseal(altered)
                with self.assertRaisesRegex(ValueError, "D1 pair order"):
                    verify_d1(altered, self.binding, self.key)

    def test_one_B74_calibration_per_binding_and_size(self):
        results = {key: make_d1(self.binding, key)["calibration"] for key in CELLS}
        for size in (128, 4096):
            with self.subTest(size=size):
                prefix = str(size) + "-"
                c1, u50, u80 = (c for key, c in results.items() if key.startswith(prefix))
                self.assertEqual(c1["rates"], u50["rates"])
                self.assertEqual(c1["rates"], u80["rates"])
                self.assertEqual(c1["saturation_ops_s"], u50["saturation_ops_s"])
                self.assertEqual(c1["saturation_ops_s"], u80["saturation_ops_s"])
                self.assertEqual([c["target_ops_s"] for c in (c1, u50, u80)],
                                 [0, c1["saturation_ops_s"] // 2, c1["saturation_ops_s"] * 4 // 5])
        for source in (make_d1(self.binding, "4096-util_50"),
                       make_d1({**self.binding, "attempt": 2}, self.key)):
            altered = deepcopy(self.receipt)
            altered["calibration"] = source["calibration"]
            reseal(altered)
            with self.assertRaisesRegex(ValueError, "B74 calibration ID"):
                verify_d1(altered, self.binding, self.key)

    def test_nearest_rank_from_independent_expansion(self):
        def rank_of(receipt):
            values = [ns for pair in receipt["pairs"]["ab"]
                      for first, last, ns in pair["arms"]["b"]["spans"]
                      for _ in range(last - first)]
            self.assertEqual(len(values), 150_000)
            return sorted(values)[148_499]

        self.assertEqual(rank_of(self.receipt), verify_d1(self.receipt, self.binding, self.key))
        for pair in self.receipt["pairs"]["ab"]:
            pair["arms"]["b"]["spans"][1][2] += 1
        self.receipt["p99_ns"] += 1
        reseal(self.receipt)
        self.assertEqual(rank_of(self.receipt), verify_d1(self.receipt, self.binding, self.key))
        self.assertEqual(self.receipt["p99_ns"], CELLS[self.key] + 1)

    def test_exact_ratio_gates(self):
        self.receipt["intervals"]["aa"].update(p99=[970_000, 1_030_000], cpu=[970_000, 1_030_000],
                                               goodput=[980_000, 1_020_000], background_cpu_ppm=200_000)
        self.receipt["intervals"]["ab"].update(p99=[900_000, 1_030_000], cpu=[900_000, 1_030_000],
                                               goodput=[980_000, 1_070_000], background_cpu_ppm=200_000)
        reseal(self.receipt)
        self.assertEqual(verify_d1(self.receipt, self.binding, self.key), CELLS[self.key])
        for stage, metric, edge, value in (("aa", "p99", 0, 969_999), ("aa", "p99", 1, 1_030_001),
                                            ("ab", "cpu", 1, 1_030_001), ("ab", "goodput", 0, 979_999)):
            with self.subTest(stage=stage, metric=metric, edge=edge):
                altered = deepcopy(self.receipt)
                altered["intervals"][stage][metric][edge] = value
                reseal(altered)
                with self.assertRaisesRegex(ValueError, f"{stage} {metric}"):
                    verify_d1(altered, self.binding, self.key)

    def test_schema_stops_malformed_numeric_and_provenance_fields(self):
        for patch in ({"schema_version": 2.0}, {"model_only": False}, {"release_eligible": True},
                      {"payload_bytes": 128.0}, {"p99_ns": 90_000.0}, {"rank": True},
                      {"calibration": None}, {"intervals": []}, {"gates": {}}, {"pairs": False}):
            with self.subTest(patch=patch):
                altered = {**self.receipt, **patch}
                reseal(altered)
                with self.assertRaises(ValueError):
                    verify_d1(altered, self.binding, self.key)
        for bad in (None, {}, {"build": True}, {**self.binding, "attempt": True}):
            with self.subTest(binding=bad):
                with self.assertRaises(ValueError):
                    verify_d1(self.receipt, bad, self.key)

    def test_export_controls_reproducible(self):
        contexts = list(controls(self.binding))
        self.assertEqual(len(contexts), 21)
        expected = {
            "other_cell": "D1 binding or cell differs",
            "other_attempt": "D1 binding or cell differs",
            "mismatched_hash": "D1 evidence hash",
            "substitute_common_L": "D1 pooled p99",
            "lost_allocation": "D1 gate allocation_observed",
            "aa_band": "D1 aa p99 upper bound",
            "ab_band": "D1 ab goodput lower bound",
            "changed_method": "D1 method_release",
            "reversed_pair_order": "D1 pair order",
            "missing_ID": "D1 ID gap or overlap",
            "overlapping_ID": "D1 ID gap or overlap",
            "foreign_run_ID": "D1 run identity",
            "truncated_pair": "D1 ab pair count",
            "wrong_rank": "D1 nearest rank",
            "calibration_reused": "B74 calibration ID",
        }
        self.assertEqual({row["case"]: row["reason"] for row in contexts
                          if row["status"] == "rejected"}, expected)
        with TemporaryDirectory(dir=Path.cwd()) as first, TemporaryDirectory(dir=Path.cwd()) as second:
            report = export(Path(first))
            self.assertEqual(report["accepted_models"], 6)
            self.assertEqual(report["rejected_models"], 15)
            self.assertFalse(report["release_eligible"])
            self.assertEqual(report, export(Path(second)))
            self.assertEqual((Path(first) / "d1-results.json").read_bytes(),
                             (Path(second) / "d1-results.json").read_bytes())


if __name__ == "__main__":
    unittest.main()

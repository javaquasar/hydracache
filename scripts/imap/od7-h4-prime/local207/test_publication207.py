from collections import Counter
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from publication207 import assess, cases, digest, example, expected_cells, export, limit


class PublicationModelTests(unittest.TestCase):
    def test_exact_matrix_and_closed_boundary(self):
        model = example()
        self.assertEqual(len(expected_cells("B4")), 144)
        self.assertEqual(len(expected_cells("D4")), 48)
        self.assertEqual(Counter(row["emulated_rtt_us"] for row in model["B4"]["cells"]),
                         {200: 48, 500: 48, 1000: 48})
        self.assertEqual({row["emulated_rtt_us"] for row in model["D4"]["cells"]}, {None})
        self.assertTrue(all(limit(row) == row["member_p99_ns"]
                            for stage in ("B4", "D4") for row in model[stage]["cells"]))
        result = assess(model)
        self.assertTrue(result["hypothetical_complete"])
        self.assertEqual(result["model_findings"], [])
        self.assertEqual(len(result["current_publication_blockers"]), 3)
        self.assertFalse(result["publishable"])
        self.assertFalse(result["release_eligible"])

    def test_table_of_negative_cases(self):
        expected = {
            "missing_B4_cell": "B4/matrix_keys", "duplicate_D4_cell": "D4/matrix_keys",
            "D4_emulated": "D4/matrix_keys", "miss_by_1_ns": "B4/absolute_budget_miss",
            "synthetic": "B4/non_release_provenance", "diagnostic": "D4/non_release_provenance",
            "impossible_RTT": "B4/impossible_idle_floor",
            "dirty": "B4/source_cleanliness", "other_build": "cross_layout_source_or_build",
            "other_commit": "cross_layout_source_or_build", "no_measurement_approval": "D4/owner_measurement_approval",
            "bool_numeric": "B4/cell_shape_or_types", "too_few_samples": "D4/cell_shape_or_types",
            "other_receipt_hash": "D4/receipt_hash", "open_budget": "closure_state_for_release",
            "only_single_host_accepted": "closure_state_for_release",
            "no_owner_closure_acceptance": "owner_closure_acceptance",
        }
        scenarios = cases()
        self.assertEqual(set(scenarios)-{"model_complete_at_limits"}, set(expected))
        for name, reason in expected.items():
            with self.subTest(case=name):
                output = assess(scenarios[name])
                self.assertIn(reason, output["model_findings"])
                self.assertFalse(output["hypothetical_complete"])
                self.assertFalse(output["publishable"])
                self.assertFalse(output["release_eligible"])
        result = assess(scenarios["miss_by_1_ns"])
        self.assertIn("B4/claimed_measurement_state", result["model_findings"])
        self.assertEqual(result["matrices"]["B4"]["budget_misses"], 1)

    def test_incomplete_or_forged_records_are_not_promoted(self):
        self.assertIn("bundle_shape", assess({"publishable": True})["model_findings"])
        for attr, value, reason in (("layout", "D4", "receipt_layout"),
                                    ("provenance", "release", "unknown_provenance"),
                                    ("clean_source", 1, "source_cleanliness"),
                                    ("owner_approved", 1, "owner_measurement_approval"),
                                    ("measurement_state", True, "claimed_measurement_state"),
                                    ("source_commit", "g"*40, "source_or_build_identity"),
                                    ("cells", None, "matrix_type")):
            with self.subTest(attr=attr):
                model = example()
                model["B4"][attr] = value
                model["receipt_sha256"]["B4"] = digest(model["B4"])
                self.assertIn("B4/"+reason, assess(model)["model_findings"])
        model = example()
        model["receipt_sha256"].pop("D4")
        self.assertIn("receipt_hash_inventory", assess(model)["model_findings"])
        model = example()
        model["receipt_sha256"]["D4"] = model["receipt_sha256"]["B4"]
        self.assertIn("reused_receipt_hash", assess(model)["model_findings"])

    def test_export_is_repeatable_and_only_contains_model_decisions(self):
        with TemporaryDirectory(dir=".") as name:
            folder = Path(name)
            a, b = folder/"first", folder/"second"
            a.mkdir()
            b.mkdir()
            export(a)
            export(b)
            self.assertEqual({p.name:p.read_bytes() for p in a.iterdir()},
                             {p.name:p.read_bytes() for p in b.iterdir()})
            outputs = json.loads((a/"publication-results.json").read_bytes())
            with (a/"publication-results.csv").open(newline="", encoding="utf-8") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(len(outputs), 18)
            self.assertEqual({r["case"] for r in rows}, set(outputs))
            self.assertTrue(all(r["publishable"] == "False" and r["release_eligible"] == "False" for r in rows))


import csv
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from history207 import Archive, d1_decision, export, rank, within_five


class HistoricalDecisions(unittest.TestCase):
    def test_receipt_digest_rejects_changed_bytes(self):
        digest = hashlib.sha256(b"archived").hexdigest()
        with TemporaryDirectory(dir=".") as name:
            root = Path(name)
            source = root / "summary.json"
            source.write_bytes(b"archived")
            archive = Archive(root)
            self.assertEqual(archive.bytes(Path("summary.json"), digest), b"archived")
            source.write_bytes(b"mutated")
            with self.assertRaisesRegex(ValueError, "source hash differs"):
                archive.bytes(Path("summary.json"), digest)

    def test_exact_p99_and_five_percent_boundaries(self):
        self.assertEqual(rank(10_002), 9_902)
        self.assertEqual(rank(150_000), 148_500)
        self.assertTrue(within_five(1_000, 1_050))
        self.assertTrue(within_five(1_000, 950))
        self.assertFalse(within_five(1_000, 1_051))
        self.assertFalse(within_five(1_000, 949))
        self.assertFalse(within_five(True, 1))

    def test_d1_inconclusive_on_confidence_bound_or_background(self):
        names = ("p99_ns", "goodput_operations_per_second", "cpu_ns_per_sample_process_inclusive")
        row = dict(aa_intervals={metric: dict(lower=0.98, upper=1.02) for metric in names},
                   aa_background_max_pct=20)
        self.assertEqual(d1_decision(row), ([], True))
        row["aa_intervals"]["p99_ns"]["upper"] = 1.030001
        self.assertEqual(d1_decision(row), (["p99_ns"], False))
        row["aa_intervals"]["p99_ns"]["upper"] = 1.03
        row["aa_background_max_pct"] = 20.001
        self.assertEqual(d1_decision(row), ([], False))

    def test_pinned_history_and_deterministic_outputs(self):
        with TemporaryDirectory(dir=".") as folder:
            first = Path(folder) / "first"
            second = Path(folder) / "second"
            first.mkdir()
            second.mkdir()
            data = export(first)
            export(second)
            self.assertEqual({p.name: p.read_bytes() for p in first.iterdir()},
                             {p.name: p.read_bytes() for p in second.iterdir()})
            saved = json.loads((first / "history-summary.json").read_bytes())
            self.assertEqual(data, saved)
            self.assertEqual([x["on_probe_confirmed"] for x in saved["section_189"]["incomplete_util_80"]],
                             [8197, 6896])
            self.assertEqual(saved["section_189"]["pairs_within_five"], 1)
            self.assertEqual(saved["section_190"]["off_off_passed"], 2)
            self.assertEqual(saved["section_201"]["off_off_passed"], 0)
            self.assertFalse(saved["publishable"])
            self.assertEqual(len(saved["d1_decisions"]), 12)
            self.assertFalse(any(x["admitted"] for x in saved["d1_decisions"]))
            with (first / "history-withheld.csv").open() as stream:
                budgets = list(csv.DictReader(stream))
            self.assertEqual(len(budgets), 9)
            self.assertTrue(all(not r["budget_ns"] and not r["verdict"] for r in budgets))


if __name__ == "__main__":
    unittest.main()

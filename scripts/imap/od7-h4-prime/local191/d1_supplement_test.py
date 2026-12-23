"""Dry tests of the repaired BAAB and rejection of the old palindrome reversal."""
import copy
from pathlib import Path
import unittest

from d1_supplement import read, schedule
from d1_supplement_review import validate_schedule

ROOT = Path(__file__).resolve().parents[4]
OLD = ROOT / "target/od7-pipeline-075/section-191/d1/attempt-03"


class CorrectedOrder(unittest.TestCase):
    def setUp(self):
        self.design = schedule(OLD)
        self.rates = {row["path"].split("/")[0]: row["rate"] for row in self.design}
        old = read(OLD / "controls/design.json")
        self.before = [row for row in old if row["path"].split("/")[0] in self.rates]

    def test_exact_profiles_and_complement(self):
        self.assertEqual(self.rates.keys(), {"128-util_50", "4096-inflight_1", "4096-util_80"})
        new = validate_schedule(self.design, self.rates, 7, 6, missing_order=True)
        old = validate_schedule(self.before, self.rates, 7, 6, missing_order=False)
        self.assertEqual(len(new), 24)
        self.assertEqual(set(new), set(old))
        for path, target in new.items():
            prior = old[path]
            self.assertEqual((prior["size"], prior["rate"]), (target["size"], target["rate"]))
            self.assertNotEqual((prior["cpu"], prior["sampled"]), (target["cpu"], target["sampled"]))

    def test_reject_palindrome_reversal(self):
        with self.assertRaises(ValueError):
            validate_schedule(self.before, self.rates, 7, 6, missing_order=True)

    def test_reject_foreign_rates_and_duplicate_profiles(self):
        bad_rate = copy.deepcopy(self.design)
        bad_rate[1]["rate"] += 1
        duplicate = self.design[:4] + self.design[:-4]
        lost = self.design[:-1]
        for rows in (bad_rate, duplicate, lost):
            with self.subTest(rows=len(rows)), self.assertRaises(ValueError):
                validate_schedule(rows, self.rates, 7, 6, missing_order=True)


if __name__ == "__main__":
    unittest.main()

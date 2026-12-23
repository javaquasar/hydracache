from copy import deepcopy
import unittest
import review208

import campaign208 as m
from historical208 import exercise, historical
from independent208 import audit
from r9_208 import append_window


class Campaign(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.full = m.fixture("reads")

    def test_review_regressions(self):
        self.assertEqual(len(review208.exercise(m.fixture("pilot"))), 5)

    def test_cells(self):
        for scope in m.PLAN:
            row = m.fixture(scope)
            result = m.assess(row, m.plan(scope), m.seal(row))
            self.assertEqual(result["status"], "complete")
            self.assertFalse(result["publishable"])
            by_cell = audit(row)
            self.assertEqual(len(by_cell), 6 * len(m.PLAN[scope]))
            for peer, cell in zip(by_cell, result["cells"], strict=True):
                self.assertEqual(peer, {k: cell[k] for k in peer})
                self.assertEqual(cell["claim_withheld"], cell["get_ns"] > 2000000)

    def test_join_controls(self):
        checks = m.checks(self.full, m.plan("reads"), m.seal(self.full))
        self.assertEqual(len(checks["rejected"]), 22)
        self.assertEqual(checks["miss"]["margin_ns"], -1)
        self.assertFalse(checks["publishable"])

    def test_not_legacy(self):
        with self.assertRaises(ValueError):
            historical(self.full)
        self.assertEqual(len(exercise()["rejected"]), 5)

    def test_integral_ids_and_duplicate_keys(self):
        for data in ('{"key":1,"key":2}', '{"rtt":NaN}'):
            with self.assertRaises(ValueError):
                m.strict_loads(data)
        r = deepcopy(self.full)
        r["passport"]["attempt"] = True
        self.assertEqual(m.assess(r, r["passport"], m.seal(r))["status"], "incomplete")

    def test_cost_not_allowed_in_primary_group(self):
        row = m.fixture("pilot")
        append_window(row["scenarios"][0]["groups"][0]["r9"], "cost-1")
        self.assertIn("extra probes", m.assess(row, m.plan("pilot"), m.seal(row))["error"])

    def test_attempts_are_independent(self):
        r = m.fixture("reads", 2)
        self.assertEqual(m.assess(r, m.plan("reads", 2), m.seal(r))["status"], "complete")
        self.assertEqual(m.assess(r, m.plan("reads"), m.seal(r))["status"], "incomplete")
        mixed = deepcopy(self.full)
        mixed["scenarios"][0] = r["scenarios"][0]
        with self.assertRaises(ValueError):
            audit(mixed)
        self.assertIsNone(m.assess(mixed, m.plan("reads"), m.seal(mixed))["verdict"])


if __name__ == "__main__":
    unittest.main()

import unittest

import admission207 as a
from i5_common import Evidence
import independent207
from negative207 import negative


class AdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = a.replay()
        cls.bundle = a.model(cls.report)
        cls.result = a.evaluate(cls.bundle, cls.report)

    def test_exact_ns(self):
        self.assertEqual(self.result["status"], "complete")
        self.assertFalse(self.result["release_eligible"])
        self.assertFalse(self.result["publishable"])
        self.assertEqual(self.report["phase_slots_per_direction"], 24)
        for key, margin in zip(a.KEYS, (1, 0, -1, -1, 0, 1), strict=True):
            r = self.result["cells"][key]
            self.assertEqual(r["margin_ns"], margin)
            self.assertEqual(r["budget_ns"], 780000 if key.startswith("128-") else 820000)
            self.assertEqual(r["verdict"], "pass" if margin >= 0 else "miss")

    def test_rejections(self):
        rejected = negative(self.report)
        self.assertEqual(len(rejected), 53)
        self.assertTrue(all(v["reason"] for v in rejected.values()))

    def test_independent(self):
        other = independent207.analyze(a.INPUTS)
        self.assertEqual(other["validated_get_ids"], 60000)
        self.assertEqual({k: len(v) for k, v in other["verdict_flips"].items()},
                         dict(min=2, mean=3, max=1, loaded_instead_of_idle=2))

    def test_capacity(self):
        pairs = [(i, True) for i in range(32)]
        self.assertEqual(a.phase_capacity(pairs), 32)
        with self.assertRaisesRegex(ValueError, "capacity"):
            a.phase_capacity(pairs + [(0, False)])
        with self.assertRaisesRegex(ValueError, "alias"):
            a.phase_capacity(pairs + [(0, True)])

    def test_chronology(self):
        key = "128-util_50"
        window = self.report["cells"][key]["r9_loaded"]["window"]
        correct = Evidence(a.INPUTS).read(f"background/read-{key}.json")
        old = Evidence(a.BASE / "pre-review")
        wrong = old.read(f"background/read-{key}.json")
        limits = self.report["ladders"]["128"]["absolute_end_ns"]
        self.assertGreater(a.ordering(correct, window, 0, limits), limits)
        with self.assertRaisesRegex(ValueError, "before ladder"):
            a.ordering(wrong, tuple(wrong["with_probe"]["window"]), 0, limits)
        with self.assertRaisesRegex(ValueError, "previous window"):
            a.ordering(correct, window, correct["control"]["window"][0], limits)
        correct["control"]["attempts"][-1][4] = window[0] - 1999999999
        with self.assertRaisesRegex(ValueError, "drain"):
            a.ordering(correct, window, 0, limits)

    def test_previous_controls_never_publish(self):
        for name in ("failed-double-run", "pre-review", "model", "absent"):
            result = a.run(a.BASE / name)
            self.assertEqual(result["status"], "incomplete")
            self.assertFalse(result["publishable"])
            self.assertTrue(all(row["verdict"] is None for row in result["cells"].values()))

    def test_first_mismatch_independent(self):
        with self.assertRaisesRegex((ValueError, AssertionError), "background"):
            independent207.analyze(a.BASE / "failed-double-run")


if __name__ == "__main__":
    unittest.main()

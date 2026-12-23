"""Offline controls for the local A–E runner. No network or daemon."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

import od7_local_variants as runner


def put(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


class Controls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "smoke"
        self.root.mkdir()
        r = self.root
        ref = dict(schema_version=2, quickack_variant="E", map_sha256=runner.MAP)
        put(r.parent / "reference.json", ref)
        self.sha = runner.digest(r.parent / "reference.json")
        put(r / "owners-reference.json", dict(sha256=self.sha, reference=ref))
        stamp = dict(**ref, reference_sha256=self.sha)
        put(r / "run.json", stamp)
        for label in ("initial", "stable", "c1-before-preload", "c1-before-issue", "c1-after"):
            put(r / f"owners-{label}.json", dict(**stamp, passed=True, boundary=label))
        slots = [dict(owner=i % 3, endpoint=i % 3) for i in range(1024)]
        put(r / "c1-plan.json", dict(slots=slots))
        common = dict(plan_sha256=runner.digest(r / "c1-plan.json"))
        put(r / "c1-admission.json", dict(**common, expected_value_sha256="ok", placement=1, write_counters=1))
        put(r / "c1-placement-after.json", dict(**common, placement=1, write_counters=1))
        phase = dict(name="c1", passed=False, attempts=1024, first_failure_id=1023,
                     placement_stable=True, write_counters_unchanged=True, **common)
        put(r / "verdict.json", dict(**stamp, phases=[phase], passed=False,
                                     error="owner GET c1 failed: first failed slot Some(1023): DeadlineExceeded"))
        rows = [dict(id=i, owner_slot=i % 3, endpoint_slot=i % 3, issue=None, restore=None,
                     observed_value_sha256="ok", primary={"issue": None}) for i in range(1024)]
        rows[-1]["primary"]["issue"] = {"code": "DeadlineExceeded"}
        rows[-1]["observed_value_sha256"] = None
        put(r / "c1.json", dict(passed=False, phase=dict(planned=1024, attempts=rows, first_failure_id=1023),
                                reaps=[dict(id=i, sequence=i * 2) for i in range(1024)]))
        put(r / "owners-c1-poll-successors.json", dict(repeated_stages=0, rows=[{}] * 1024,
            issues=["poll present but SDK stage chain incomplete for id 1023"]))
        zero = dict(attempts=0, successes=0, failures=0, unbound=0, skipped=0)
        before = dict(value=zero, window_update=zero)
        after = dict(value=dict(zero, attempts=341, successes=341), window_update=zero)
        put(r / "quickack-c1.json", dict(**stamp, window="c1",
            slots=[dict(slot=i, variant="E", before=before, after=after) for i in range(3)]))
        self.seal()

    def seal(self):
        put(self.root / "manifest.json", {"files": {p.name: runner.digest(p) for p in self.root.iterdir()
                                                    if p.name != "manifest.json"}})

    def verify(self):
        runner.check_deadline(self.root, "E", self.sha)

    def test_deadline_is_a_retained_failure(self):
        self.verify()
        self.assertFalse(runner.load(self.root / "verdict.json")["passed"])

    def test_resealed_secondary_errors_stop_the_series(self):
        cases = [
            ("verdict", ("phases", 0, "placement_stable"), False),
            ("verdict", ("phases", 0, "write_counters_unchanged"), False),
            ("verdict", ("phases", 0, "first_failure_id"), 888),
            ("verdict", ("quickack_variant",), "C"),
            ("c1-placement-after", ("placement",), 2),
            ("owners-c1-after", ("passed",), False),
            ("owners-reference", ("reference", "quickack_variant"), "A"),
            ("quickack-c1", ("window",), "paced"),
            ("quickack-c1", ("slots", 0, "after", "value", "unbound"), 1),
            ("quickack-c1", ("slots", 1, "after", "window_update", "attempts"), 1),
            ("quickack-c1", ("slots", 2, "variant"), "B"),
            ("owners-c1-poll-successors", ("issues", 0), "invalid stream identity or route for id 1023"),
            ("c1", ("phase", "attempts", 77, "primary", "issue"), {"code": "Other"})]
        for name, keys, replacement in cases:
            with self.subTest(file=name, path=keys):
                path = self.root / (name + ".json")
                old = runner.load(path)
                bad = copy.deepcopy(old)
                row = bad
                for field in keys[:-1]:
                    row = row[field]
                row[keys[-1]] = replacement
                put(path, bad)
                self.seal()
                with self.assertRaises(ValueError):
                    self.verify()
                put(path, old)
        self.seal()
        self.verify()

    def test_damaged_seal(self):
        (self.root / "c1.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "seal"):
            self.verify()

    def test_pair_controls_match_transport_only(self):
        plain = runner.calibration(self.root, "B", False)
        marked = runner.calibration(self.root, "E", True)
        self.assertEqual(plain["arm_a"], plain["arm_b"])
        self.assertEqual(plain["quickack_variant"], "B")
        self.assertEqual(marked["quickack_variant"], "E")
        self.assertEqual(plain["arm_a"], marked["arm_a"])
        self.assertEqual(marked["arm_b"], dict(generator="linux", marked=True))
        self.assertEqual(plain["network"], {"kind": "local_loopback"})


if __name__ == "__main__":
    unittest.main()

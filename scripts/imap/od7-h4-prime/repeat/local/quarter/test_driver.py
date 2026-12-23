"""Check offline registration and admission without starting native processes."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

# Only the native process path needs Linux resource accounting.
if importlib.util.find_spec("resource") is None:
    sys.modules["resource"] = types.ModuleType("resource")

import driver
import profile


ROOT161 = Path("target/od7-pipeline-075/section-161")


class Quarter(unittest.TestCase):
    def test_duration_and_fractional_ns(self):
        self.assertEqual(profile.timing()["schedule_ns"], 244054248624)
        values = {625: 1432512259, 1023: 2344736066, 12287: 28162045012}
        self.assertEqual({i: profile.deadline_ns(i) for i in values}, values)
        # Exact rationals for the rounded f64 division differ from float multiply here.
        for i in (625, 3125, 4375, 6875, 8125, 9375):
            self.assertNotEqual(profile.deadline_ns(i), round((i / profile.RATE) * 10**9))
        with self.assertRaisesRegex(ValueError, "timeout"):
            profile.timing(240)

    def test_bound_native_schedule_and_refusals(self):
        for order in profile.ORDERS:
            base, blocks, plans, derived = profile.derive(ROOT161, order)
            native = dict(base, blocks=blocks, plans=plans)
            spec = dict(order=order, schedules=derived["schedules"])
            self.assertEqual(profile.binding(native, ROOT161, spec), derived)
            old_rate = deepcopy(native)
            old_rate["blocks"][0]["dispatch"]["rate"] = profile.FULL_RATE
            with self.assertRaisesRegex(ValueError, "native quarter schedule"):
                profile.binding(old_rate, ROOT161, spec)
            altered = deepcopy(spec)
            altered["schedules"][blocks[0]["name"]] = "0" * 64
            with self.assertRaisesRegex(ValueError, "registered quarter schedule"):
                profile.binding(native, ROOT161, altered)
            bad_owners = deepcopy(native)
            bad_owners["owners"][0]["primary"] = -1
            with self.assertRaisesRegex(ValueError, "owners"):
                profile.binding(bad_owners, ROOT161, spec)

    def admission(self):
        rows, cases, archives = [], [], {}
        for i, (mode, order) in enumerate(zip(driver.MODES, driver.ORDERS, strict=True)):
            tag = f"q{i:02d}-" + mode.replace("_", "-")
            cases.append(dict(tag=tag, mode=mode, order=order))
            row = deepcopy(cases[-1])
            rows.append(row)
            if i >= 5:
                row["status"] = "unissued"
                continue
            pin = str(i) * 64
            archives[tag] = pin
            members = [dict(slot=n, written=0, attempted=0, dropped=0) for n in range(3)]
            windows = [dict(index=n, arm=a, on=False, measurement_present=True, members=members)
                       for n, a in enumerate(order)]
            row.update(archive_sha256=pin, status="verified", p99_passed=6,
                       windows=list(range(16)), owner_map=dict(problems=[]),
                       cpu=dict(every_process_passed=True, aggregate_passed=True),
                       observer=dict(tag=tag, mode=mode, sha256=pin, status="complete",
                                     verified_baseline_absence=i == 0, windows=windows))
        doc = dict(cases=cases)
        matches = {tag: dict(passed=True, baseline_sha256=archives[rows[0]["tag"]],
                             archive_sha256=archives[tag]) for tag in driver.MATCHES}
        return doc, "9" * 64, dict(registration_sha256="9" * 64, rows=rows,
                                   off_off_passed=4, baseline_matches=matches,
                                   controls_admissible=True), archives

    def test_incomplete_baseline_cannot_admit(self):
        doc, pin, controls, archives = self.admission()
        self.assertTrue(driver.decision(doc, pin, controls, archives)["accepted"])
        controls["rows"][0]["status"] = "not_admitted"
        self.assertFalse(driver.decision(doc, pin, controls, archives)["accepted"])

    def test_require_affirmative_independent_admission(self):
        doc, pin, controls, archives = self.admission()
        controls["controls_admissible"] = False
        denied = driver.decision(doc, pin, controls, archives)
        self.assertEqual(denied["complete_passes"], 4)
        self.assertFalse(denied["accepted"])
        self.assertIn("independent controls did not admit OFF/ON", denied["issues"])
        del controls["controls_admissible"]
        missing = driver.decision(doc, pin, controls, archives)
        self.assertEqual(missing, denied)

    def test_cross_build_comparison_must_bind_both_archives(self):
        doc, pin, controls, archives = self.admission()
        controls["baseline_matches"][driver.MATCHES[1]]["archive_sha256"] = "f" * 64
        self.assertFalse(driver.decision(doc, pin, controls, archives)["accepted"])

    def test_OFF_with_nonzero_records_or_incomplete_arm_rejected(self):
        for key in ("records", "arm"):
            doc, pin, controls, archives = self.admission()
            row = controls["rows"][2]
            if key == "records":
                row["observer"]["windows"][2]["members"][1]["written"] = 1
            else:
                row["windows"].pop()
            self.assertFalse(driver.decision(doc, pin, controls, archives)["accepted"])

    def test_forged_receipt_and_premature_ON_rejected(self):
        doc, pin, controls, archives = self.admission()
        controls["rows"][4]["archive_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "wrong archive"):
            driver.decision(doc, pin, controls, archives)
        doc, pin, controls, archives = self.admission()
        controls["rows"][5]["status"] = "technical_stop"
        with self.assertRaisesRegex(ValueError, "ON already attempted"):
            driver.decision(doc, pin, controls, archives)

    def test_early_term_refusal_and_timeout_are_distinct(self):
        with tempfile.TemporaryDirectory(dir="target") as temp:
            path = Path(temp)
            evidence = path / "evidence"
            evidence.mkdir()
            (evidence / "verdict.json").write_text(json.dumps(
                dict(attempted_blocks=0, error="quarter-rate diagnostic expected stable election term 1")))
            (evidence / "quarter-authority.json").write_text(json.dumps(
                dict(observed_term=2, expected_term=1, passed=False)))
            self.assertEqual(driver.outcome(path, dict(exit_code=1, issue="fixture refused")),
                             "term_mismatch")
            (evidence / "preload.json").touch()
            self.assertEqual(driver.outcome(path, dict(exit_code=1, issue="fixture refused")),
                             "technical_stop")
            self.assertEqual(driver.outcome(path, dict(exit_code=1, issue="diagnostic timeout")),
                             "timeout")


if __name__ == "__main__":
    unittest.main()

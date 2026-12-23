"""Positive and negative Â§195 arithmetic and export controls."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

import audit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local193"))
from c1_prefix import ROOT, TIMELINE, read_attempt


def put(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")
    return audit.sha(path)


def phase(index, p99=1000):
    rows = []
    done = 0
    for i, done_next in enumerate([i*400_000_000 for i in range(1,81)]):
        rows.append(dict(id=i, owner_slot=i%3, endpoint_slot=i%3, issue=None, restore=None,
                         done_ns=done_next, scheduled_ns=done, permit_ns=done+1,
                         primary=dict(start_ns=done+2, reply_ns=done+p99, issue=None)))
        done = done_next
    return dict(schema_version=1, mode="closed", in_flight_limit=1, offered_ops_per_sec=None,
                profile=dict(run_id="model"),
                measurement=dict(clock=dict(start_mono_ns=index*40_000_000_000), stop_reason=None,
                                 ledger=dict(peak_active=1, elapsed_ns=done+10, planned=100_000,
                                             attempts=rows, first_failure_id=None),
                                 dispatch=dict(window_end_ns=done+1)))


def model(root, *, last_p99=1050):
    diag = root/"export"
    series = dict(schema_version=1, position="aa", release_eligible=False, aa_series_sha256=None,
                  run_id="model", build_sha256="b", fixture_sha256="f", blocks=[],
                  aa_passed=last_p99 <= 1050, base_files={"grid.json":put(root/"grid.json", {})},
                  diag_files={"seal.json":put(diag/"seal.json", {})})
    for filename in ("role.json", "connect-194.jsonl", *(f"results/ready-{i}.json" for i in range(3))):
        series["base_files"][filename] = put(root/filename, {})
    for filename in ("h4-native-seal.json", "local-h6-seal.json", *(f"h4-member-{i}.tsv" for i in range(3))):
        series["diag_files"][filename] = put(diag/filename, {})
    for i in range(1, 9):
        for filename in (f"window-{i:03}-measurement.json", f"local-h6-block-{i:03}.json",
                         f"h4-gate-{2*i-1:03}.json", f"h4-gate-{2*i:03}.json"):
            series["diag_files"][filename] = put(diag/filename, {})
        val = last_p99 if i == 8 else 1000
        folder = root/f"block-{i:03}/c1-off"
        row = phase(i, val)
        plan = put(folder/"plan.json", {"test":True})
        row["plan_sha256"] = plan
        files = {"plan.json":plan, "phase.json":put(folder/"phase.json", row)}
        block = dict(index=i, run_id="model", position="aa", marked=False, arm="A", transport=None,
                     plan_sha256=plan, files=files, issued=80, p99_ns=val)
        series["blocks"].append(dict(index=i, p99_ns=val, marked=False,
                                     sha256=put(folder/"h6-block.json", block)))
    return diag, put(root/"h6-series.json", series)


class AuditChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="target", prefix="od7-195-audit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_equal_five_percent_valid(self):
        diag, pin = model(self.root)
        results = audit.audit(self.root, diag=diag, series_pin=pin)
        self.assertTrue(results["passed"])
        self.assertEqual(results["pairs"][3]["delta_pct"], 5)
        self.assertEqual(results["blocks"][0]["scored"], 75)
        self.assertEqual(results["blocks"][0]["stats"]["all"]["ops_per_s"], 2.5)
        self.assertEqual(results["pairs"][3]["common_second"]["all"]["p50_ns"], 1050)
        self.assertEqual(results["pairs"][3]["common_second"]["slots"][0]["p99_ns"], 1050)
        self.assertTrue(audit.within_five(1000,950))

    def test_one_ns_past_five_percent(self):
        diag, pin = model(self.root, last_p99=1051)
        self.assertFalse(audit.audit(self.root, diag=diag, series_pin=pin)["passed"])
        self.assertFalse(audit.within_five(1000,949))

    def test_missing_and_changed_exports(self):
        diag, pin = model(self.root)
        path = self.root/"block-003/c1-off/phase.json"
        original = path.read_bytes()
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            audit.audit(self.root, diag=diag, series_pin=pin)
        path.write_bytes(original)
        (diag/"seal.json").unlink()
        with self.assertRaisesRegex(ValueError, "diagnostic inventory"):
            audit.audit(self.root, diag=diag, series_pin=pin)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "block 3 inventory"):
            audit.audit(self.root, series_pin=pin)

    def test_missing_receipt_and_its_manifest_entry(self):
        diag, _ = model(self.root)
        filename = "local-h6-block-003.json"
        path = self.root/"h6-series.json"
        series = audit.load_json(path)
        del series["diag_files"][filename]
        (diag/filename).unlink()
        pin = put(path, series)
        with self.assertRaisesRegex(ValueError, "required diagnostic receipt"):
            audit.audit(self.root, diag=diag, series_pin=pin)

    def test_series_wrong_pin(self):
        model(self.root)
        with self.assertRaisesRegex(ValueError, "series SHA mismatch"):
            audit.audit(self.root, series_pin="0"*64)

    def test_post_warm_fence_and_changed_common_slot(self):
        data = phase(1)
        rows, _ = audit.samples(data)
        self.assertIn(4, rows)
        self.assertNotIn(79, rows)
        changed = copy.copy(rows)
        changed[4] = (2, 1000)
        with self.assertRaisesRegex(ValueError, "slot drift"):
            audit.pair(rows,changed,{},{})

    def test_actual_archives_01_and_15(self):
        timeline_path = ROOT/"section-192/c1/timeline-01.json"
        self.assertEqual(audit.sha(timeline_path), TIMELINE)
        timeline = audit.load_json(timeline_path)
        for i in ("01","15"):
            ref = next(x for x in timeline["inputs"] if x["manifest"] == f"attempt-{i}.sha256")
            files = read_attempt(ref)
            historical = json.loads(files["c1-off/phase.json"])
            expected = next(x for x in timeline["attempts"] if x["attempt"] == i)
            if i == "01":
                rows, counts = audit.samples(historical)
                self.assertEqual(counts["scored"], expected["scored"])
                # The comparator is the independently frozen Â§192 table.
                self.assertEqual(audit.stats(rows)["all"]["p99_ns"], expected["overall"]["total"]["p99"])
            else:
                last = historical["measurement"]["ledger"]["attempts"][-1]
                self.assertEqual(audit.END-last["done_ns"], 13020)
                with self.assertRaisesRegex(ValueError, "last GET before close"):
                    audit.samples(historical)


if __name__ == "__main__":
    unittest.main()


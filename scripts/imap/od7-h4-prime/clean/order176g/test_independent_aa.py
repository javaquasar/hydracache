"""Offline tests. Historical data validate arithmetic and cannot authorize a new position."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import independent_aa as aa


ROOT = Path(__file__).resolve().parents[5]
TARGET = ROOT / "target" / "od7-pipeline-075"
HISTORY = TARGET / "section-175c" / "s2-175c-aa" / "attempts" / "aa-e-linux-1"
CALIBRATION = TARGET / "section-176f" / "order176e-176f-cal"
OUTPUT = TARGET / "section-176g" / "tester"


class ReadingTests(unittest.TestCase):
    def test_registered_matrix(self):
        for r, order in enumerate(("ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB"), start=1):
            for variant in ("original", "cap4"):
                with self.subTest(round=r, variant=variant):
                    self.assertEqual(aa.expected_order(f"aa-{r}-{variant}"), order)
        for invalid in ("aa-5-cap4", "calibration-1-original", "comparison-1-original"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "outside"):
                aa.expected_order(invalid)

    def test_six_gates_at_exact_integer_boundaries(self):
        a = {pop: dict.fromkeys(aa.CLOCKS, 20_000) for pop in aa.POPS}
        b = {pop: dict(schedule=21_000, sdk=19_000) for pop in aa.POPS}
        b["L2"]["sdk"] = 48_000
        scores = aa.compare_arms(dict(A=a, B=b))
        self.assertEqual(list(scores), list(aa.GATE_POPS))
        self.assertEqual(sum(v["passed"] for group in scores.values() for v in group.values()), 6)
        b["F0"]["schedule"] += 1
        b["F1"]["sdk"] -= 1
        scores = aa.compare_arms(dict(A=a, B=b))
        self.assertFalse(scores["F0"]["schedule"]["passed"])
        self.assertFalse(scores["F1"]["sdk"]["passed"])

    def test_tail_threshold_equality_and_denominator(self):
        samples = []
        for slot, pop in enumerate(aa.POPS[1:]):
            n = aa.COUNTS[pop]
            samples.extend([(slot, 1_200_000, 1_199_999)]*(n-2) +
                           [(slot, 1_200_001, 1_200_000), (slot, 1_200_002, 1_200_001)])
        report = aa.summarize(dict(A=samples, B=samples))
        self.assertEqual(report["denominator"]["A"], aa.COUNTS)
        self.assertEqual(report["rank"]["A"]["all"]["sdk"], 48_661)
        self.assertEqual(report["sdk_at_or_above_threshold"]["A"]["all"], dict(count=6, denominator=49152))
        with self.assertRaisesRegex(ValueError, "denominator"):
            aa.summarize(dict(A=samples, B=samples[1:]))

    def test_cross_owner_tie_changes_sdk_streak(self):
        rows = [dict(id=i, owner_slot=owner, permit_ns=i, primary=dict(start_ns=t))
                for i, (owner, t) in enumerate([(0, 0), (0, 1), (0, 2), (0, 3), (0, 4), (1, 4)])]
        result = aa.order_stats(rows)
        self.assertEqual(result["cross_owner_tie_groups"], 1)
        self.assertEqual(result["sdk_ascending_id_ties"]["five_plus"], [1, 0, 0])
        self.assertEqual(result["sdk_descending_id_ties"]["five_plus"], [0, 0, 0])
        rows[-1]["primary"]["start_ns"] = 3
        result = aa.order_stats(rows)
        self.assertEqual(result["progression"]["all"]["first_adjacent_inversion_ids"], [4, 5])
        self.assertEqual(result["progression"]["F0"]["adjacent_inversions"], 0)

    def test_historical_full_position_recomputes_primary_ranks(self):
        phases, stats = aa.inspect_blocks(HISTORY / "archive" / "data", "ABBABAAB", legacy=True)
        historical = aa.read(HISTORY / "crosscheck.json")["independent"]
        for arm in aa.ARMS:
            for new, old in zip(aa.GATE_POPS, ("all", "follower_slot_0", "follower_slot_1"), strict=True):
                for clock, key in zip(aa.CLOCKS, ("reply_from_schedule", "reply_from_sdk"), strict=True):
                    with self.subTest(arm=arm, role=new, clock=clock):
                        self.assertEqual(stats["p99_ns"][arm][new][clock], historical["ranks"][arm][old][key])
        self.assertEqual(len(phases), 16)
        self.assertGreater(aa.cpu_by_arm(phases)["A"]["ticks"]["triple"], 0)
        self.assertGreater(stats["sdk_at_or_above_threshold"]["B"]["L2"]["count"], 0)

    def test_real_calibration_rejected_as_full_position(self):
        real = CALIBRATION / "attempts" / "calibration-1-cap4"
        with self.assertRaisesRegex(ValueError, "outside"):
            aa.inspect_blocks(real / "archive" / "data", "ABBABAAB")

    def test_terminal_failure_has_no_statistics_or_permission(self):
        result = aa.state_stop("aa-2-cap4", "simulated storage error")
        for key in ("can_advance", "order_can_continue", "qualification", "authorization_granted_by_reader"):
            self.assertIs(result[key], False)
        for key in ("p99_ns", "denominator", "gates", "aa_result"):
            self.assertIsNone(result[key])

    def test_bad_external_pin_creates_explicit_stop_report(self):
        source = TARGET / "section-176f"
        pin = source / "developer" / "calibration-1-cap4" / "pin.json"
        with tempfile.TemporaryDirectory(dir=OUTPUT) as sandbox:
            path = Path(sandbox) / "report.json"
            args = ["attempt", str(CALIBRATION), "aa-1-cap4", str(pin), str(source / "rust01/export"),
                    str(path), "--pin-sha256", "0"*64]
            self.assertEqual(aa.main(args), 1)
            report = aa.read(path)
            self.assertEqual(report["technical_result"], "STOP")
            self.assertIn("external SHA-256 pin", report["reason"])
            self.assertIsNone(report["p99_ns"])

    def test_cleanup_replay_pins_previous_result_and_disposal(self):
        # Isolate report comparison using a copy of a real §176f cleanup receipt.
        original = CALIBRATION / "attempts" / "calibration-1-cap4"
        manifest = aa.read(original / "archive" / "verified-transfer.json")
        disposal = original / "journal" / "journal-disposal.json"
        with tempfile.TemporaryDirectory(dir=OUTPUT) as sandbox:
            root = Path(sandbox)
            folder = root / original.name
            journal = folder / "journal"
            journal.mkdir(parents=True)
            report = dict(aa_result="FAIL", can_advance=False, order_can_continue=False)
            self.assertEqual(aa.verify_cleanup(report, folder, manifest), report)
            receipt = journal / disposal.name
            raw = disposal.read_bytes()
            receipt.write_bytes(raw)
            (journal / "ssh.exit-code").write_text("0\n")
            receipt_hash = hashlib.sha256(raw).hexdigest()
            with self.assertRaisesRegex(ValueError, "pre-cleanup"):
                aa.verify_cleanup(report, folder, manifest)
            pending = root / "pending.json"
            pending.write_text(json.dumps(report))
            pending_hash = aa.sha(pending)
            with self.assertRaisesRegex(ValueError, "external SHA-256 pin"):
                aa.verify_cleanup(report, folder, manifest, pending, "0"*64, receipt_hash)
            with self.assertRaisesRegex(ValueError, "cleanup requires"):
                aa.verify_cleanup(report, folder, manifest, pending, pending_hash, "0"*64)
            with self.assertRaisesRegex(ValueError, "does not exactly reproduce"):
                aa.verify_cleanup(report | {"aa_result": "PASS"}, folder, manifest, pending, pending_hash, receipt_hash)
            closed = aa.verify_cleanup(report, folder, manifest, pending, pending_hash, receipt_hash)
            self.assertTrue(closed["can_advance"])
            self.assertFalse(closed["order_can_continue"])
            self.assertEqual(closed["cleanup"]["receipt_sha256"], receipt_hash)


if __name__ == "__main__":
    unittest.main()

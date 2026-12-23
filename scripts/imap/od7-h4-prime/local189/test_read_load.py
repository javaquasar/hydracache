import os
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import read_load as load
from read_grid import read_grid


def rows_at(rate, lag=2_000_000):
    rows = []
    for ident in range(load._planned_count(rate)):
        at = round(ident / rate * load.SECOND)
        rows.append(dict(scheduled_ns=at, released_ns=at, permit_ns=at,
                         primary=dict(reply_ns=at + lag), done_ns=at + lag + 1))
    return rows


def grid():
    return dict(registration_sha256="a" * 64, leader_slot=2, term=1, epoch=3,
                members=[dict(slot=i, node_id=f"member-{i}", generation=1) for i in range(3)],
                owners=[dict(primary=i % 3) for i in range(load.PARTITIONS)])


class WindowTests(unittest.TestCase):
    def test_full_warmup_and_fifths_exclude_last_drain(self):
        rows = rows_at(20)
        rows[-1]["done_ns"] = load.CLOSE + 3
        report = load._window(rows, 20, (4 * load.SECOND, 29 * load.SECOND))
        self.assertEqual(report["warmup"]["completed"], 40)
        self.assertEqual(report["full"]["completed"], 599)
        self.assertEqual(report["full"]["p99_ns"], 2_000_000)
        self.assertEqual(report["span"]["completed"], 500)
        self.assertEqual([row["completed"] for row in report["fifths"]], [100] * 5)
        self.assertEqual(report["drain"], 1)
        self.assertFalse(report["problems"])

    def test_backlog_and_low_fifth_keep_all_observations(self):
        rows = rows_at(20)
        for row in rows[180:280]:
            row["done_ns"] = load.CLOSE + 1
        report = load._window(rows, 20, (4 * load.SECOND, 29 * load.SECOND))
        self.assertIn("full:growing_backlog", report["problems"])
        self.assertIn("span:growing_backlog", report["problems"])
        self.assertIn("fifth_2:growing_backlog", report["problems"])
        self.assertIn("fifth_2:too_few_completions", report["problems"])
        self.assertEqual(report["drain"], 100)
        self.assertEqual(report["full"]["p99_ns"], 2_000_000)
        self.assertEqual(len(report["fifths"]), 5)

    def test_closed_loop_must_observe_a_completion_crossing_the_cutoff(self):
        rows = rows_at(20)
        incomplete = load._window(rows, None, closed=True)
        self.assertIn("C1_ended_before_close", incomplete["problems"])
        self.assertEqual(incomplete["full"]["completed"], 600)
        rows[-1]["done_ns"] = load.CLOSE
        complete = load._window(rows, None, closed=True)
        self.assertFalse(complete["problems"])
        self.assertEqual(complete["drain"], 1)

    def test_completion_rate_tolerance_includes_both_ten_percent_boundaries(self):
        for rate in (18, 22):
            self.assertFalse(load._window(rows_at(rate), 20)["problems"])
        for rate in (17, 23):
            self.assertIn("full:completion_rate_outside_tolerance", load._window(rows_at(rate), 20)["problems"])

    def test_partial_window_keeps_terminal_drain_separate(self):
        rows = rows_at(20)[:101]
        observed = load.Phase(0, 5_008_000_000, 5_001_000_000, 1, rows, "external_disk_stop")
        report = load._partial_window("write-on", observed, 20)
        self.assertEqual(report["warmup"]["completed"], 40)
        self.assertEqual(report["measured_prefix"]["completed"], 60)
        self.assertEqual(report["terminal_after_coverage"], 1)
        self.assertEqual(report["observed_rows"], 101)
        self.assertFalse(report["acceptable"])
        self.assertIsNone(report["r9_p99_ns"])

    def test_paired_p99_boundary_preserves_negative_comparisons(self):
        def result(p99, problems=()):
            return {"full": {"p99_ns": p99}, "problems": list(problems)}

        self.assertTrue(load._paired(result(100), result(105))["within_five_percent"])
        self.assertTrue(load._paired(result(100), result(95))["within_five_percent"])
        self.assertFalse(load._paired(result(100), result(106))["within_five_percent"])
        refused = load._paired(result(100), result(103, ["growing_backlog"]))
        self.assertEqual((refused["off_p99_ns"], refused["on_p99_ns"]), (100, 103))
        self.assertFalse(refused["comparable"])

    def test_r9_clock_uses_guaranteed_overlap_and_rejects_substitutions(self):
        s = load.SECOND
        row = dict(first_ns=104*s, last_ns=129*s, p99_ns=333, loaded=True,
                   first_bounds_ns=[104*s-2, 104*s+1], last_bounds_ns=[129*s-1, 129*s+3])
        windows = {"write-on": row}
        self.assertEqual(load._r9_span(windows, "write-on", 100*s), ((4*s+1, 29*s-1), 333))
        with self.assertRaisesRegex(ValueError, "clock bounds"):
            load._r9_span(windows, "write-on", 104*s)
        row["loaded"] = False
        with self.assertRaisesRegex(ValueError, "unloaded"):
            load._r9_span(windows, "write-on", 100*s)

    def test_altered_native_accounting_is_rejected(self):
        rows = rows_at(20)
        report = load._window(rows, 20)
        full = report["full"]
        receipt = {key: full[key] for key in ("scheduled", "released", "admitted", "sdk_replies", "terminal", "completed")}
        receipt.update(warmup_completed=report["warmup"]["completed"], inflight_start=0, inflight_end=0,
                       issue_rows=0, problems=[], actual_ops_per_sec=20.0, release_lag_p99_us=0.0)

        class Evidence:
            def read(self, _):
                return receipt

        load._accounting(Evidence(), "write-on", rows, report)
        receipt["terminal"] -= 1
        with self.assertRaisesRegex(ValueError, "accounting: terminal mismatch"):
            load._accounting(Evidence(), "write-on", rows, report)


class ReaderTests(unittest.TestCase):
    def test_read_only_scope_requires_partial_and_keeps_all_paired_results(self):
        with patch.object(Path, "exists", return_value=False), patch.object(Path, "glob", return_value=iter(())):
            root = Path(__file__).parent
            windows = {f"read-{size}-{name}-on": dict(first_ns=(size + 104)*load.SECOND,
                        last_ns=(size + 129)*load.SECOND, p99_ns=1200)
                       for size in load.SIZES for name in load.LOADS}

            def observe(_, label, profile, family, limit, rate, **kwargs):
                self.assertEqual(family, "read")
                size = profile["payload_bytes"]
                _, _, load_name, arm = label.split("-")
                self.assertEqual(limit, 1 if load_name == "inflight_1" else 1024)
                origin = (size + (100 if arm == "on" else 0)) * load.SECOND
                rows = rows_at(rate or 20)
                if limit == 1:
                    rows[-1]["done_ns"] = load.CLOSE
                return load.Phase(origin, load.CLOSE, load.CLOSE, 1, rows, None)

            with (patch.object(load.Evidence, "read", return_value=grid()),
                  patch.object(load, "_interrupted_label", return_value=None),
                  patch.object(load, "saturation_report", return_value=(Fraction(40), {"absolute_end_ns": 1})),
                  patch.object(load, "_observations", side_effect=observe),
                  patch.object(load, "_accounting"),
                  patch.object(load, "_write_saturation", side_effect=ValueError("write missing"))):
                report = load.read_load(root, windows, partial=True)
                self.assertIsNone(report["write"])
                self.assertEqual(len(report["pairs"]), 6)
                self.assertTrue(report["paired_p99_acceptable"])
                self.assertFalse(report["background_acceptable"])
                large = load.read_load(root, windows, partial=True, sizes=(4096,))
                self.assertEqual(list(large["pairs"]), [f"read-4096-{name}" for name in load.LOADS])
                self.assertEqual(large["sizes"], [4096])
                self.assertTrue(large["paired_p99_acceptable"])
                self.assertFalse(large["complete"])
                with self.assertRaisesRegex(ValueError, "4096-only background scope"):
                    load.read_load(root, windows, sizes=(4096,))
                with self.assertRaisesRegex(ValueError, "write missing"):
                    load.read_load(root, windows)

    def test_terminal_off_rejection_preserves_accounting_and_earlier_pair(self):
        root = Path(__file__).parent
        windows = {"read-4096-inflight_1-on": dict(first_ns=104*load.SECOND, last_ns=129*load.SECOND, p99_ns=1200)}
        genuine = True

        def observation(_, label, profile, family, limit, rate, **kwargs):
            rows = rows_at(rate or 20)
            if limit == 1:
                rows[-1]["done_ns"] = load.CLOSE
                origin = 100*load.SECOND if label.endswith("-on") else 0
            else:
                self.assertEqual(label, "read-4096-util_50-off")
                origin = 200*load.SECOND
                if genuine:
                    rows[-1].update(released_ns=load.CLOSE+1, permit_ns=load.CLOSE+1,
                                    primary=dict(reply_ns=load.CLOSE+2), done_ns=load.CLOSE+3)
            return load.Phase(origin, load.CLOSE+3, load.CLOSE+1, 1, rows, None)

        def read(_, name):
            if name == "grid.json":
                return grid()
            self.assertEqual(name, "read-4096-util_50-off/accounting.json")
            done = 599 if genuine else 600
            return dict(scheduled=600, released=done, admitted=done, sdk_replies=done, terminal=done,
                        completed=done, warmup_completed=40, inflight_start=0, inflight_end=0, issue_rows=0,
                        actual_ops_per_sec=done/30, release_lag_p99_us=0.0,
                        problems=["incomplete_or_failed_background_plan"] if genuine else [])

        with (patch.object(Path, "exists", return_value=False), patch.object(Path, "glob", return_value=iter(())),
              patch.object(load.Evidence, "read", read), patch.object(load, "_interrupted_label", return_value=None),
              patch.object(load, "saturation_report", return_value=(Fraction(40), {"absolute_end_ns": 0})),
              patch.object(load, "_observations", side_effect=observation)):
            report = load.read_load(root, windows, partial=True, sizes=(4096,))
            self.assertEqual(list(report["pairs"]), ["read-4096-inflight_1"])
            self.assertEqual(report["incomplete"]["label"], "read-4096-util_50-off")
            self.assertEqual(report["incomplete"]["off"]["native_accounting_problems"],
                             ["incomplete_or_failed_background_plan"])
            self.assertIsNone(report["incomplete"]["on"])
            self.assertFalse(report["complete"])
            genuine = False
            with self.assertRaisesRegex(ValueError, "missing ON without a verified terminal OFF"):
                load.read_load(root, windows, partial=True, sizes=(4096,))

    @unittest.skipUnless(os.environ.get("OD7_LOCAL_189_TEST_ARCHIVE"), "no stopped §189 archive supplied")
    def test_real_partial_archive_and_substituted_native_route(self):
        root = Path(os.environ["OD7_LOCAL_189_TEST_ARCHIVE"])
        windows = read_grid(root, partial=True)["windows"]
        report = load.read_load(root, windows, partial=True)
        write = report["write"]
        self.assertFalse(report["complete"])
        self.assertIsNone(write["r9_p99_ns"])
        self.assertGreater(write["measured_prefix"]["p99_ns"], 0)
        self.assertEqual(write["warmup"]["completed"] + write["measured_prefix"]["completed"]
                         + write["terminal_after_coverage"], write["observed_rows"])

        original_read = load.Evidence.read

        def tampered(evidence, name, with_hash=False):
            value = original_read(evidence, name, with_hash=with_hash)
            if name == "write-on/phase.json":
                attempt = value["measurement"]["ledger"]["attempts"][0]
                attempt["endpoint_slot"] = (attempt["endpoint_slot"] + 1) % 3
            return value

        with patch.object(load.Evidence, "read", tampered):
            with self.assertRaisesRegex(ValueError, "observed ID/route: endpoint_slot mismatch"):
                load.read_load(root, windows, partial=True)


if __name__ == "__main__":
    unittest.main()

"""Exercise the §205 reducer using manufactured receipts and known effects."""
import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from analysis205 import SNAPS, export


FIRST = (0, 1, 2, 1, 2, 0, 2, 0, 1, 0, 2, 1)


def fixture():
    batches = []
    for mode in "ABBABAAB":
        rows = []
        cursor = 10**9
        gap = 900 if mode == "A" else 100
        for i, size in enumerate(FIRST + FIRST[::-1], 1):
            half = 1 if i <= 12 else 2
            scale = {"A": 12, "B": 9}[mode] if half == 2 else 10
            work = max(1, size) * scale * 1000
            baseline = {k: 5 * i for k in SNAPS}
            after = dict(baseline, sched_wait_ns=baseline["sched_wait_ns"] + int(i == 14) * 55,
                         involuntary_csw=baseline["involuntary_csw"] + int(i == 14))
            outer_finish = cursor+work+500
            rows.append(dict(index=i, repeat=half, iterations=size*10_000_000, arm="C",
                             outer_start_ns=cursor, outer_finish_ns=outer_finish,
                             work_start_ns=cursor+200, work_finish_ns=cursor+200+work,
                             outer_cpu_start_ns=cursor, outer_cpu_finish_ns=cursor+work+360,
                             work_cpu_start_ns=cursor+100, work_cpu_finish_ns=cursor+100+work+300,
                             before=baseline, after=after))
            cursor = outer_finish + gap
        batches.append(rows)
    return batches


def read(dest, table):
    with (dest / (table + ".csv")).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


class Analysis205Tests(unittest.TestCase):
    def test_paired_contrast_and_timelines(self):
        batches = fixture()
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            dest = Path(temp)
            export(batches, dest)
            self.assertEqual(len(read(dest, "positions")), 192)
            self.assertEqual(len(read(dest, "gaps")), 184)
            self.assertEqual(len(read(dest, "medians")), 288)
            self.assertEqual(len(read(dest, "ratios")), 64)
            self.assertEqual(len(read(dest, "shifts")), 64)
            self.assertEqual(len(read(dest, "spread")), 16)
            self.assertEqual(len(read(dest, "pair_spread")), 8)
            self.assertEqual(len(read(dest, "pairs")), 32)
            series = read(dest, "series")
            for row, mode in zip(series, "ABBABAAB", strict=True):
                gap = 900 if mode == "A" else 100
                self.assertEqual(int(row["gap_median_ns"]), gap)
                self.assertEqual(int(row["gap_total_ns"]), gap*23)
                self.assertEqual(int(row["gap_count"]), 23)
                self.assertEqual(int(row["outer_span_ns"]),
                                 int(row["outer_measured_ns"]) + gap * 23)
                self.assertEqual(int(row["sched_wait_ns"]), 55)
                self.assertEqual(int(row["involuntary_csw"]), 1)
            pairs = [p for p in read(dest, "pairs")
                     if (p["clock"], p["iterations"]) == ("inner_wall", "10000000")]
            self.assertEqual([p["order"] for p in pairs], ["AB", "BA", "BA", "AB"])
            self.assertEqual([(int(p["a_series"]), int(p["b_series"])) for p in pairs],
                             [(1, 2), (4, 3), (6, 5), (7, 8)])
            for p in pairs:
                self.assertAlmostEqual(float(p["a_change_pct"]), 20.)
                self.assertAlmostEqual(float(p["b_change_pct"]), -10.)
                self.assertAlmostEqual(float(p["a_minus_b_pp"]), 30.)
                self.assertEqual(int(p["a_minus_b_gap_median_ns"]), 800)
                self.assertEqual(int(p["a_minus_b_gap_total_ns"]), 800*23)

    def test_files_are_deterministic(self):
        with TemporaryDirectory(dir=Path.cwd()) as a, TemporaryDirectory(dir=Path.cwd()) as b:
            a, b = Path(a), Path(b)
            export(fixture(), a)
            export(fixture(), b)
            self.assertEqual({p.name: p.read_bytes() for p in a.iterdir()},
                             {p.name: p.read_bytes() for p in b.iterdir()})

    def test_reject_incomplete_or_invalid_order_before_export(self):
        batches = fixture()
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            dest = Path(temp)
            with self.assertRaisesRegex(ValueError, "eight complete series"):
                export(batches[:-1], dest)
            batches[-1][1]["index"] = 25
            with self.assertRaisesRegex(ValueError, "position order"):
                export(batches, dest)
            self.assertEqual(list(dest.iterdir()), [])

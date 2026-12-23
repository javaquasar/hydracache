import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import threads202 as subject

ATTEMPT = subject.REPO / "target/od7-pipeline-075/section-201/attempt-01"


def task(tid, cpu=0):
    row = dict.fromkeys(subject.FIELDS, 0)
    row.update(tid=tid, role="client", group="client", comm="tokio-rt-worker",
               kind="runtime-worker", allowed_cpus="0,1", cpu_ns=cpu, timeslices=2)
    return row


def csv_data(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


class ThreadTests(unittest.TestCase):
    def test_exclusion_uses_combined_cpu_and_retains_both_denominators(self):
        first = dict(block=1, issued=10, span_midpoint_ns=2e9, p99_ns=100)
        second = dict(block=2, issued=20, span_midpoint_ns=4e9, p99_ns=200)
        left = [task(3, 70), task(5, 50), task(7, 20)]
        right = [task(3, 30), task(5, 50), task(7, 60)]
        blocks = {index: (first, left) if index % 2 else (second, right) for index in subject.BLOCKS}
        selected = [r for r in subject.sensitivity_table(blocks) if r["pair"] == "1-2"]
        self.assertEqual({row["excluded_tid"] for row in selected}, {3})
        cpu = next(row for row in selected if row["metric"] == "cpu_ns")
        self.assertEqual((cpu["first_excluded_delta"], cpu["second_excluded_delta"]), (70, 30))
        self.assertEqual((cpu["remaining_first_delta"], cpu["remaining_second_delta"]), (70, 110))
        self.assertEqual((cpu["remaining_first_per_get"], cpu["remaining_second_per_get"]), (7, 5.5))
        self.assertEqual((cpu["remaining_first_per_second"], cpu["remaining_second_per_second"]), (35, 27.5))
        self.assertEqual(cpu["remaining_per_get_direction"], "opposite")
        self.assertEqual(cpu["remaining_per_second_direction"], "opposite")
        self.assertEqual(cpu["remaining_first_cpu_ns_per_timeslice"], 17.5)
        self.assertEqual(cpu["remaining_second_cpu_ns_per_timeslice"], 27.5)
        self.assertEqual(cpu["first_excluded_share"], 0.5)

    def test_zero_and_rare_counters_preserve_block_ids(self):
        blocks = {}
        for i in subject.BLOCKS:
            rows = [task(1), task(2, 1 if i in (2, 8) else 0), task(3, 1 if i % 2 else 0)]
            blocks[i] = ({"block": i}, rows)
        rows = [r for r in subject.activity_table(blocks) if r["metric"] == "cpu_ns"]
        self.assertEqual([r["activity"] for r in rows], ["all_zero", "rare_positive", "regular_positive"])
        self.assertEqual([r["zero_blocks"] for r in rows], [8, 6, 4])
        self.assertEqual(rows[1]["positive_in"], "2,8")
        self.assertEqual(rows[1]["zero_in"], "1,3,4,5,6,7")
        self.assertIsNone(subject.percent_change(0, 5))
        self.assertEqual(subject.direction(0, 5, 10), "same")

    def test_published_comparison_rejects_counter_mismatch_and_duplicate_key(self):
        with TemporaryDirectory(dir=subject.REPO) as folder, patch.object(subject, "PUBLISHED", Path(folder)):
            path = Path(folder) / "cpu.csv"
            row = {"block": 1, "metric": "cpu_ns", "observed_delta": 8, "per_get": 0.5}
            actual = [row]
            head = "block,metric,observed_delta,per_get\n"
            line = "1,cpu_ns,8,0.5\n"
            path.write_text(head + "1,cpu_ns,9,0.5\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "mismatch.*observed_delta"):
                subject.compare_published("cpu.csv", ("block", "metric"), actual)
            path.write_text(head + line + line, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate row"):
                subject.compare_published("cpu.csv", ("block", "metric"), actual)
            path.write_text(head + line, encoding="utf-8")
            self.assertEqual(subject.compare_published("cpu.csv", ("block", "metric"), actual), 1)

    def test_nonempty_output_and_unpinned_attempt_are_rejected(self):
        with TemporaryDirectory(dir=subject.REPO) as folder:
            out = Path(folder) / "output"
            out.mkdir()
            sentinel = out / "keep.txt"
            sentinel.write_text("existing output", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "empty directory"):
                subject.analyze(Path(folder), out)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "existing output")
            sentinel.unlink()
            (Path(folder) / "source.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "hash mismatch source.json"):
                subject.analyze(Path(folder), out)
            self.assertEqual(list(out.iterdir()), [])

    @unittest.skipUnless((ATTEMPT / "source.json").is_file(), "archived §201 attempt unavailable")
    def test_section201_archive_recalculation(self):
        with TemporaryDirectory(dir=subject.REPO) as folder:
            out = Path(folder)
            report = subject.analyze(ATTEMPT, out)
            self.assertEqual(json.loads((out / "thread-summary.json").read_bytes()), report)
            self.assertEqual(report["threads"], 69)
            self.assertEqual(report["boundary_snapshots"], 16)
            self.assertEqual(report["published_rows_matched"], {"cpu.csv": 392, "directions.csv": 196, "ticks.csv": 64})
            self.assertEqual(report["counter_activity"]["nonvoluntary_ctxt_switches"],
                             {"all_zero": 43, "rare_positive": 4, "regular_positive": 22})
            threads = csv_data(out / "threads.csv")
            self.assertEqual(len(threads), 8 * 69)
            roster = {r["tid"] for r in threads if r["block"] == "1"}
            self.assertEqual(len(roster), 69)
            self.assertTrue(all({r["tid"] for r in threads if r["block"] == str(i)} == roster
                                for i in subject.BLOCKS))
            example = next(r for r in threads if r["block"] == "1" and r["tid"] == "417")
            self.assertEqual((example["group"], example["kind"], example["allowed_cpus"]),
                             ("member-0/grid", "grid-drive", "2"))
            pair = ATTEMPT / "evidence/cpu-198/001/pair"
            before, after = [
                next(t for t in json.loads((pair / f"{side}.json").read_bytes())["snapshot"]
                     ["processes"]["member-0"]["tasks"] if t["tid"] == 417)
                for side in ("before", "after")
            ]
            for name in subject.FIELDS:
                self.assertEqual(int(example[name]), after[name] - before[name], name)
            sensitivity = report["cpu_sensitivity"]
            self.assertEqual(len(sensitivity), 28)
            self.assertTrue(all(r["remaining_per_get_direction"] == r["remaining_per_second_direction"] == "same"
                                for r in sensitivity))


if __name__ == "__main__":
    unittest.main()

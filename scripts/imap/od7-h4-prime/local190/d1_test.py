"""Check timing decomposition and rejection of substituted CPU envelopes."""

from pathlib import Path
import unittest
from unittest.mock import patch

from d1_review import append_arm, busy, cpu_envelope, tail, verify_sequential


class TimingTests(unittest.TestCase):
    def test_paced_rank_keeps_issue_and_dispatch_from_the_same_row(self):
        rows = [[0, 0, 2, 2] for _ in range(98)]
        rows.extend(([0, 11, 12, 12], [0, 4, 17, 17]))
        ranked = tail(rows)
        self.assertEqual(ranked["rank"], 99)
        self.assertEqual(ranked["observed_p99_ns"], 12)
        self.assertEqual(ranked["at_rank_issue_lag_ns"], 11)
        self.assertEqual(ranked["at_rank_dispatch_ns"], 1)
        self.assertEqual(ranked["dispatch_p99_ns"], 2)
        self.assertEqual(ranked["tail_count"], 2)
        self.assertEqual(ranked["lag_majority_count"], 1)

    def test_c1_has_no_scheduled_issue_lag(self):
        measured = tail([[7, 7, 9, 10], [12, 12, 13, 14]])
        self.assertEqual(measured["issue_lag_p99_ns"], 0)
        self.assertEqual(measured["lag_majority_count"], 0)
        self.assertEqual(measured["max_between_rows_ns"], 2)

    def test_busy_rejects_non_monotonic_jiffies_and_empty_interval(self):
        zeros = [0] * 8
        self.assertIsNone(busy(zeros, zeros))
        self.assertIsNone(busy([0, 0, 0, 1, 0, 0, 0, 0], zeros))
        self.assertEqual(busy(zeros, [2, 0, 0, 3, 5, 0, 0, 0]), 20)

    def test_envelope_rejects_shifted_cpu_and_clock(self):
        fields = {"cpu": [0] * 8, "cpu7": [0] * 8, "ctxt": [0]}
        packet = {"cpu": 7, "before": {"unix_ns": 10, "monotonic_ns": 3, "proc_stat": fields},
                  "after": {"unix_ns": 40, "monotonic_ns": 33, "proc_stat": fields}}
        receipt = {"cpu": 7, "start_unix_ns": 20, "end_unix_ns": 30}
        with patch("d1_review.load", return_value=packet), patch("d1_review.sha", return_value="0" * 64):
            path = Path("cpu-envelope.json")
            self.assertEqual(cpu_envelope(path, receipt)["elapsed_ns"], 30)
            with self.assertRaisesRegex(ValueError, "target CPU"):
                cpu_envelope(path, {**receipt, "cpu": 6})
            with self.assertRaisesRegex(ValueError, "bracket"):
                cpu_envelope(path, {**receipt, "end_unix_ns": 41})

    def test_receipt_rejects_overlap_and_changed_affinity(self):
        plan = {"cpu": 7}
        command = ["taskset", "-c", "7", "/somewhere/b74", "--ignored", "--exact",
                   "measure_static_embedded_get", "--test-threads=1"]
        row = dict(command=command, cpu=7, role="b74", start_unix_ns=12, end_unix_ns=32, pid=42)
        attempts = []
        append_arm(attempts, row, plan)
        verify_sequential(attempts, 11, 33)
        with self.assertRaisesRegex(ValueError, "overlaps"):
            verify_sequential(attempts + [(31, 33, 43)], 11, 34)
        with self.assertRaisesRegex(ValueError, "profile"):
            append_arm(attempts, row, {"cpu": 5})


if __name__ == "__main__":
    unittest.main()

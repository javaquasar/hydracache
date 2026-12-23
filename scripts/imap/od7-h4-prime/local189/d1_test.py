"""Controls for D1 primary evidence and independent admission checks."""

import copy
from pathlib import Path
import tempfile
import unittest

import d1_fsync
import d1_run
import d1_verify


def result(rate=0):
    return {"seed": 75007, "keys": 271, "mutations": 271, "payload_bytes": 128,
            "rate": rate, "samples": 2, "warmup": 1, "wall_ns": 700,
            "rows": [[0, 0, 100, 110], [500, 530, 610, 630]] if rate else
            [[2, 2, 100, 115], [530, 530, 610, 630]]}


class EvidenceTests(unittest.TestCase):
    def test_paced_get_counts_delayed_release(self):
        rate = 2_000_000
        row = result(rate)
        self.assertEqual(d1_run.durations(row, 128, 2, 1, rate), [100, 110])
        self.assertEqual(d1_verify.duration_rows(row, 128, rate, 2, 1), [100, 110])

    def test_closed_loop_has_no_artificial_planned_delay(self):
        row = result()
        self.assertEqual(d1_run.durations(row, 128, 2, 1, 0), [98, 80])
        self.assertEqual(d1_verify.duration_rows(row, 128, 0, 2, 1), [98, 80])

    def test_wrong_payload_rate_missing_row_and_overlapping_calls_fail(self):
        rate = 2_000_000
        variants = [dict(payload_bytes=4096), dict(rate=1), dict(rows=[[0, 0, 100, 110]]),
                    dict(rows=[[0, 0, 100, 540], [500, 530, 610, 630]]),
                    dict(rows=[[0, 0, 100, 110], [529, 530, 610, 630]])]
        for variant in variants:
            row = dict(result(rate), **variant)
            with self.subTest(variant=variant):
                with self.assertRaises(ValueError):
                    d1_run.durations(row, 128, 2, 1, rate)
                with self.assertRaises(ValueError):
                    d1_verify.duration_rows(row, 128, rate, 2, 1)

    def test_hash_rejects_replaced_primary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "primary.json"
            expected = result()
            d1_run.write(path, expected)
            digest = d1_run.sha(path)
            self.assertEqual(d1_verify.load(d1_verify.verified_file(path, digest)), expected)
            corrupted = copy.deepcopy(expected)
            corrupted["rows"][0][2] = 90
            path.unlink()
            d1_run.write(path, corrupted)
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                d1_verify.verified_file(path, digest)

    def test_nearest_rank_keeps_p99_separate_from_max(self):
        values = list(reversed(range(1, 101)))
        self.assertEqual(d1_run.nearest(values), 99)
        self.assertEqual(d1_verify.order_stat(values, 99), 99)

    def test_fsync_raw_rows_have_contiguous_ids_and_exact_cardinality(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "samples.csv"
            rows = [f"{index},{index + 1}" for index in range(d1_fsync.SAMPLES)]
            path.write_text("\n".join(rows))
            self.assertEqual(d1_verify.order_stat(d1_fsync.timings(path), 99), 9900)
            path.write_text("\n".join(rows[:-1]))
            with self.assertRaisesRegex(ValueError, "expected 10000 fsync samples"):
                d1_fsync.timings(path)
            path.write_text("\n".join([*rows[:-1], rows[-2]]))
            with self.assertRaisesRegex(ValueError, "invalid fsync sample 9999"):
                d1_fsync.timings(path)

    def test_build_reference_resolves_after_archive_move(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "moved-d1"
            build = root.parent / "moved-build" / "build.json"
            build.parent.mkdir()
            d1_run.write(build, {"identity": "original build"})
            plan = {"build_receipt": "/old/archive/build/build.json", "build_receipt_sha256": d1_run.sha(build)}
            self.assertEqual(d1_verify.build_receipt(root, plan), build)
            substituted = root.parent / "build" / "build.json"
            substituted.parent.mkdir()
            d1_run.write(substituted, {"identity": "substituted build"})
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                d1_verify.build_receipt(root, plan)


if __name__ == "__main__":
    unittest.main()

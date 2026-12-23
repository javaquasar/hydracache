import contextlib
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import d1_210 as d1


class VersionedBinding(unittest.TestCase):
    def setUp(self):
        self.key = "128-util_50"
        self.identity = {"completed_sha256": "1" * 64, "machine_id_sha256": "2" * 64,
                         "boot_id_sha256": "3" * 64}
        source = {**self.identity, "plan_sha256": "4" * 64, "build_sha256": "5" * 64}
        self.cell = {"observed_p99_ns": 10, "local_p99_ns": None, "admitted": False,
                     "reference": {"schema_version": 1, "cell": self.key, **source,
                                   "pairs_sha256": "6" * 64, "compact_sha256": "7" * 64}}
        self.report = {"schema_version": 1, "scope": "local_control", "release_eligible": False,
                       "source": source, "cells": {self.key: self.cell}}

    def test_selected_reference_preserves_withholding(self):
        row = d1.bind_cell(self.report, self.key, **self.identity)
        self.assertIsNone(row["local_p99_ns"])
        self.assertFalse(row["admitted"])
        self.assertEqual(row["observed_p99_ns"], 10)

    def test_rejects_foreign_host_boot_and_campaign(self):
        for field in self.identity:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "does not match"):
                d1.bind_cell(self.report, self.key, **{**self.identity, field: "f" * 64})

    def test_rejects_foreign_cells_and_promoted_values(self):
        substitutions = (
            lambda row: row["reference"].update(cell="4096-util_50"),
            lambda row: row["reference"].update(schema_version=2),
            lambda row: row["reference"].update(plan_sha256="7" * 64),
            lambda row: row.update(admitted=True),
            lambda row: row.update(local_p99_ns=row["observed_p99_ns"]),
        )
        for edit in substitutions:
            report = deepcopy(self.report)
            edit(report["cells"][self.key])
            with self.assertRaisesRegex(ValueError, "foreign or promoted"):
                d1.bind_cell(report, self.key, **self.identity)


class PrimaryEvidence(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.plan = {"cpu": 7, "build_receipt": "/archived/build.json", "start_unix_ns": 1}
        self.raw = {"seed": d1.SEED, "keys": 271, "mutations": 271, "payload_bytes": 128, "pid": 42,
                    "rate": 1000, "samples": 2, "warmup": d1.WARMUP, "warmup_ns": 1,
                    "wall_ns": 1_000_200, "rows": [[0, 0, 20, 20],
                                                   [1_000_000, 1_000_170, 1_000_200, 1_000_200]]}
        self.receipt = {"role": "b74", "pid": 42, "cpu": 7, "payload_bytes": 128,
                        "offered_ops_per_sec": 1000, "samples": 2, "warmup": d1.WARMUP,
                        "start_unix_ns": 2, "end_unix_ns": 2_000_000, "background_cpu_percent": 20,
                        d1.CPU: 50, d1.GOODPUT: 2_000_000_000 / self.raw["wall_ns"],
                        "p50_ns": 20, "p95_ns": 200, "p99_ns": 200, "max_ns": 200,
                        "command": ["taskset", "-c", "7", "/archived/b74", *d1.COMMAND]}
        self.write_rows()

    def write_rows(self):
        raw = json.dumps(self.raw).encode()
        (self.root / "rows.json").write_bytes(raw)
        self.receipt["rows_sha256"] = sha256(raw).hexdigest()

    def reader(self):
        return d1._AttemptReader(self.plan, 10_000_000)

    def read(self, reader=None):
        return (reader or self.reader()).read(self.root, self.receipt, "b74", 128, 1000, 2)

    def test_rank_includes_pre_issue_time(self):
        self.assertEqual(self.read(), [20, 200])

    def test_rejects_repeated_pid(self):
        reader = self.reader()
        self.read(reader)
        self.receipt.update(start_unix_ns=2_000_001, end_unix_ns=4_000_000)
        with self.assertRaisesRegex(ValueError, "reused PID"):
            self.read(reader)

    def test_rejects_rows_with_refreshed_hash_but_wrong_deadline(self):
        self.raw["rows"][1][0] -= 1
        self.write_rows()
        with self.assertRaisesRegex(ValueError, "schedule mismatch"):
            self.read()

    def test_rejects_missing_rows_and_resigned_wrong_rank(self):
        self.raw["rows"].pop()
        self.write_rows()
        with self.assertRaisesRegex(ValueError, "cardinality"):
            self.read()
        self.raw["rows"].append([1_000_000, 1_000_170, 1_000_200, 1_000_200])
        self.write_rows()
        self.receipt["p99_ns"] = 30
        with self.assertRaisesRegex(ValueError, "rank or goodput"):
            self.read()

    def test_rejects_changed_placement_and_unobserved_cpu(self):
        self.receipt["command"][2] = "6"
        with self.assertRaisesRegex(ValueError, "command or workload"):
            self.read()
        self.receipt["command"][2] = "7"
        self.receipt[d1.CPU] = 0
        with self.assertRaisesRegex(ValueError, "CPU observation"):
            self.read()

    def test_rejects_modified_completion_before_reading_other_files(self):
        (self.root / "completed.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "digest mismatch for completed.json"):
            d1.inspect_campaign(self.root, "1" * 64)

    def test_cli_withholds_missing_input_with_no_partial_report(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as result:
                d1.main([str(self.root), "--completed-sha256", "1" * 64])
        self.assertEqual(result.exception.code, 1)
        self.assertIn("D1 import withheld", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")

    def test_duplicate_keys_are_refused(self):
        path = self.root / "duplicate.json"
        path.write_text('{"a":1,"a":2}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            d1._read(path)

    def test_reversed_pair_order_fails_before_reading_arm(self):
        rows = [{"index": 1, "order": ["a", "b"], "arms": {"a": {}, "b": {}}}] * d1.PAIRS
        with patch.object(d1, "_read") as read:
            with self.assertRaisesRegex(ValueError, "pair index or order"):
                d1._phase(self.reader(), {"ab": {"attempts": rows}}, self.root, "ab", 128, 1000)
        read.assert_not_called()


if __name__ == "__main__":
    unittest.main()

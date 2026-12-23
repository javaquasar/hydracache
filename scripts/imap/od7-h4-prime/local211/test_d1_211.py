import contextlib
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import d1_211 as d1


def primary(pid=1, size=128, rate=0, count=4):
    rows = []
    for i in range(count):
        clock = (i * d1.SECOND + rate - 1) // rate if rate else i * 1000
        rows.append([clock, clock, clock + 400, clock + 450])
    wall = rows[-1][-1] + 10_000
    return {"schema_version": 2, "pid": pid, "warmup_ns": 2000, "wall_ns": wall,
            "seed": d1.SEED, "keys": 271, "mutations": 271, "payload_bytes": size,
            "rate": rate, "samples": count, "warmup": d1.WARMUP, "rows": rows,
            "allocation": {"schema_version": 1, "source": "rust_global_alloc_system",
                           "scope": "calling_thread_measured_phase", "unit": d1.ALLOCATION,
                           "operations": count, "gross_allocated_bytes": count * 100,
                           d1.ALLOCATION: 100.0, "start_ns": 0, "end_ns": wall,
                           "allocations": count, "zeroed_allocations": 0,
                           "reallocations": 0, "overflow": False}}


class AllocationTests(unittest.TestCase):
    def test_exact_bytes_and_operations(self):
        raw = primary()
        raw["allocation"]["gross_allocated_bytes"] = 401
        raw["allocation"][d1.ALLOCATION] = 100.25
        self.assertEqual(d1.allocation(raw, 4)[d1.ALLOCATION], 100.25)

    def test_invalid_or_missing_measurement(self):
        bad = (("source", "external"), ("scope", "process"),
               ("unit", "count"), ("operations", 0), ("operations", True),
               ("start_ns", 1), ("end_ns", 0), ("overflow", True),
               ("gross_allocated_bytes", -1), ("gross_allocated_bytes", d1.U64_MAX + 1),
               ("allocations", True), ("allocations", d1.U64_MAX + 1),
               (d1.ALLOCATION, 99.0), (d1.ALLOCATION, float("inf")))
        for key, value in bad:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                raw = primary()
                raw["allocation"][key] = value
                d1.allocation(raw, 4)
        raw = primary()
        del raw["allocation"]
        with self.assertRaisesRegex(ValueError, "missing allocation"):
            d1.allocation(raw, 4)

    def test_no_events_and_combined_overflow(self):
        for count, other in ((0, 0), (d1.U64_MAX, 1)):
            raw = primary()
            raw["allocation"].update(allocations=count, reallocations=other)
            with self.assertRaisesRegex(ValueError, "allocation counts"):
                d1.allocation(raw, 4)

    def test_exact_limit_passes_and_excess_fails(self):
        arm = {d1.P99: 400, d1.CPU: 50, d1.GOODPUT: 1000,
               d1.ALLOCATION: 100, "background_cpu_percent": 20}
        for mode in ("aa", "ab"):
            for value, expected in ((95, True), (105, True), (105.0001, False)):
                with self.subTest(mode=mode, value=value):
                    result = d1.paired_metrics([{"arms": {"a": arm, "b": {**arm, d1.ALLOCATION: value}}}] * 6, mode)
                    self.assertIs(result["allocation_passed"], expected)
                    self.assertIs(result["observed_bounds_passed"], expected)


class BuildReceiptTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.build = {"schema_version": 2, "b74_commit": d1.B74, "b74_tree": d1.B74_TREE,
                      "harness_sha256": "1" * 64, "frozen_unix_ns": 10, "binaries": {}}
        self.build["candidate_sources"] = {p.as_posix(): "1" * 64 for p in d1.CANDIDATE_FILES}
        for role in d1.ROLES:
            src = self.root / (role + "-source")
            binary = self.root / role
            binary.write_text(role, encoding="utf-8")
            log = self.root / f"{role}-build.jsonl"
            self.write_log(log, src, binary, True)
            self.build["binaries"][role] = {"sha256": d1.sha(binary), "source": str(src),
                                           "cargo_log_sha256": d1.sha(log),
                                           "lock_sha256": d1.B74_LOCK if role == "b74" else "1" * 64}

    def write_log(self, log, src, binary, release):
        artifact = {"reason": "compiler-artifact", "executable": str(binary),
                    "target": {"name": d1.HARNESS.stem, "src_path": str(src / d1.HARNESS)},
                    "profile": {"test": True, "debug_assertions": not release,
                                "opt_level": "3" if release else "0"}}
        log.write_bytes(d1.byte_json(artifact) + d1.byte_json({"reason": "build-finished", "success": True}))

    def verify(self):
        path = self.root / "build.json"
        path.write_bytes(d1.byte_json(self.build))
        return d1.pinned_build(self.root, d1.sha(path))

    def test_pins_both_optimizer_outputs(self):
        self.assertEqual(self.verify(), self.build)

    def test_rejects_relabelled_copy_with_refreshed_hashes(self):
        src, dst = (self.root / role for role in d1.ROLES)
        dst.write_bytes(src.read_bytes())
        self.build["binaries"]["static"]["sha256"] = d1.sha(dst)
        with self.assertRaisesRegex(ValueError, "candidate source identity"):
            self.verify()

    def test_rejects_wrong_build_source_and_debug_profiles(self):
        binary = self.root / "static"
        log = self.root / "static-build.jsonl"
        static = self.build["binaries"]["static"]
        for source, release, reason in ((self.root / "foreign", True, "another source"),
                                        (Path(static["source"]), False, "optimized")):
            with self.subTest(reason=reason):
                self.write_log(log, source, binary, release)
                static["cargo_log_sha256"] = d1.sha(log)
                with self.assertRaisesRegex(ValueError, reason):
                    self.verify()


def replace(path, value):
    path.write_bytes(d1.byte_json(value))


class CampaignTests(unittest.TestCase):
    def setUp(self):
        scope = contextlib.ExitStack()
        self.addCleanup(scope.close)
        scope.enter_context(patch.multiple(d1, SAMPLES=4, CALIBRATION=5, WARMUP=2, PAIRS=2))
        tmp = scope.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.build = {"binaries": {"static": {"sha256": "1" * 64}, "b74": {"sha256": "2" * 64}},
                      "frozen_unix_ns": 10}
        scope.enter_context(patch.object(d1, "pinned_build", return_value=self.build))
        self.plan = {"schema_version": 2, "method": d1.method(), "cpu": 7, "scope": "local_control",
                     "release_eligible": False, "build_sha256": "3" * 64,
                     "contract_sha256": d1.sha(d1.ROOT / d1.STATISTICS),
                     "binaries": {"static": "1" * 64, "b74": "2" * 64}, "prepared_unix_ns": 20,
                     "machine_id_sha256": "4" * 64, "boot_id_sha256": "5" * 64}
        d1.put(self.root / "plan.json", self.plan)
        self.origin = "/tmp/local-d1-build"
        self.pin = d1.sha(self.root / "plan.json")
        d1.put(self.root / "started.json", {"plan_sha256": self.pin, "start_unix_ns": 30,
                                          "build_directory": self.origin})
        self.pid = 60
        self.index = {}
        self.cells = d1.collect(self.arm)
        self.completed = {"schema_version": 2, "plan_sha256": self.pin, "receipts": self.index,
                          "started_sha256": d1.sha(self.root / "started.json"),
                          "end_unix_ns": d1.SECOND ** 2, "observations": self.cells}
        d1.put(self.root / "completed.json", self.completed)

    def arm(self, loc, role, size, rate, count):
        self.pid += 1
        raw = primary(self.pid, size, rate, count)
        folder = self.root / loc
        folder.mkdir(parents=True)
        d1.put(folder / "rows.json", raw)
        (folder / "stdout.log").write_bytes(b"synthetic exercise")
        start = self.pid * 10_000_000
        receipt = {"role": role, "binary_sha256": self.plan["binaries"][role], "cpu": 7,
                   "command": d1.command_for(7, self.origin + "/" + role),
                   "payload_bytes": size, "offered_ops_per_sec": rate, "samples": count,
                   "warmup": d1.WARMUP, "start_unix_ns": start, "end_unix_ns": start + 5_000_000,
                   "pid": self.pid, "child_cpu_ns": [400, 500], "background_cpu_ticks": [[1, 2], [10, 12]],
                   "stdout_sha256": d1.sha(folder / "stdout.log"), "rows_sha256": d1.sha(folder / "rows.json"),
                   "exit_code": 0}
        metrics, spans = d1.derive(raw, receipt, size, rate, count)
        receipt.update(metrics)
        d1.put(folder / "receipt.json", receipt)
        self.index[loc] = d1.sha(folder / "receipt.json")
        return receipt, spans

    def inspect(self):
        return d1.inspect_campaign(self.root, self.root, d1.sha(self.root / "completed.json"))

    def replace_primary(self, change, refreeze=True):
        arm = next(p for p in self.index if p.startswith("primary/"))
        folder = self.root / arm
        primary_path = folder / "rows.json"
        raw = d1.decode(primary_path.read_bytes())
        change(raw)
        replace(primary_path, raw)
        if refreeze:
            r = d1.decode((folder / "receipt.json").read_bytes())
            r["rows_sha256"] = d1.sha(primary_path)
            replace(folder / "receipt.json", r)
            self.completed["receipts"][arm] = d1.sha(folder / "receipt.json")
            replace(self.root / "completed.json", self.completed)

    def test_six_cells_and_secondary_per_size_c1(self):
        report = self.inspect()
        self.assertEqual(set(report["cells"]), set(d1.CELLS))
        self.assertTrue(all(v["paired_method_pass"] for v in report["cells"].values()))
        self.assertTrue(all(v["local_p99_ns"] is None for v in report["cells"].values()))
        self.assertFalse(report["release_eligible"])
        for size in d1.SIZES:
            key = f"{size}-inflight_1"
            self.assertEqual(report["secondary_c1"][str(size)]["reference"], report["cells"][key]["reference"])

    def test_refrozen_missing_counter_is_refused(self):
        self.replace_primary(lambda row: row.pop("allocation"))
        with self.assertRaisesRegex(ValueError, "missing allocation"):
            self.inspect()

    def test_refrozen_valid_raw_with_stale_receipt_is_refused(self):
        def alter(row):
            row["allocation"]["gross_allocated_bytes"] = 404
            row["allocation"][d1.ALLOCATION] = 101.0

        self.replace_primary(alter)
        with self.assertRaisesRegex(ValueError, "altered arm summary"):
            self.inspect()

    def test_primary_bytes_must_match_pinned_arm(self):
        self.replace_primary(lambda row: row["allocation"].update(overflow=True), refreeze=False)
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            self.inspect()

    def test_plan_refuses_changed_sensitivity(self):
        foreign = deepcopy(self.plan)
        foreign["method"]["secondary_c1"]["role"] = "primary"
        with self.assertRaisesRegex(ValueError, "preregistration"):
            d1.validate_plan(foreign, self.build)

    def test_completed_pin_is_required(self):
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            d1.inspect_campaign(self.root, self.root, "0" * 64)


if __name__ == "__main__":
    unittest.main()

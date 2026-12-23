#!/usr/bin/env python3
"""Recount real local-control D1 receipts and bind their diagnostic cell references."""

import argparse
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local189"))
from d1_verify import check, duration_rows, order_stat, pair_intervals


VERSION = 1
SIZES = (128, 4096)
LOADS = {"inflight_1": 0, "util_50": 50, "util_80": 80}
CELLS = tuple(f"{size}-{load}" for size in SIZES for load in LOADS)
SEED = 75007
PAIRS = 6
SAMPLES = 25_000
WARMUP = 4_000
CALIBRATION = 90_000
B74 = "bcba511f0c1f4b3e965c9e17f81b248deb0ea331"
B74_TREE = "93d3f20b1c358af093ad068989185ded83896894"
B74_LOCK = "7cd4d3f6688c33b9e680d0af7390d8909ef0e0c4c053f66584c1f9b3128427c3"
COMMAND = ["--ignored", "--exact", "measure_static_embedded_get", "--test-threads=1"]
P99 = "p99_ns"
GOODPUT = "goodput_operations_per_second"
CPU = "cpu_ns_per_sample_process_inclusive"


def _unique_pairs(pairs):
    obj = {}
    for key, value in pairs:
        check(key not in obj, f"duplicate JSON key {key}")
        obj[key] = value
    return obj


def _invalid_constant(value):
    raise ValueError(f"non-finite JSON value {value}")


def _read(path):
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    return json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)


def _sha(value):
    check(type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value) is not None,
          "invalid evidence digest")
    return value


def _verified(path, expected):
    _sha(expected)
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    check(actual == expected, f"evidence digest mismatch for {path.name}")
    return path


def _number(value, minimum=0):
    return type(value) is int and value >= minimum


def _build(directory, expected):
    build = _read(_verified(directory / "build.json", expected))
    binaries = build["binaries"]
    check(build["b74_commit"] == B74 and build["b74_tree"] == B74_TREE and
          set(binaries) == {"b74", "static"} and binaries["b74"]["lock_sha256"] == B74_LOCK,
          "D1 baseline build mismatch")
    check(re.fullmatch(r"[a-f0-9]{40}", build["static_head"]) is not None,
          "invalid candidate revision")
    for field in ("static_library_sha256", "static_dispatcher_sha256", "static_backend_sha256",
                  "harness_sha256", "runner_sha256"):
        _sha(build[field])
    for role, binary in binaries.items():
        _sha(binary["lock_sha256"])
        _verified(directory / role, binary["sha256"])
        log = _verified(directory / f"{role}-build.jsonl", binary["cargo_log_sha256"])
        records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        artifacts = [row for row in records if row["reason"] == "compiler-artifact" and
                     row["target"]["name"] == "od7_d1_189" and row.get("executable")]
        check(len(artifacts) == 1 and records[-1] == {"reason": "build-finished", "success": True},
              f"missing successful build record for {role}")
    return build


class _AttemptReader:
    def __init__(self, plan, completed):
        self.plan = plan
        self.completed = completed
        self.last = plan["start_unix_ns"]
        self.pids = set()

    def read(self, directory, receipt, role, size, rate, count):
        planned_binary = self.plan["build_receipt"].rsplit("/", 1)[0] + "/" + role
        check(receipt["command"] == ["taskset", "-c", str(self.plan["cpu"]), planned_binary, *COMMAND]
              and receipt["role"] == role and receipt["cpu"] == self.plan["cpu"] and
              receipt["payload_bytes"] == size and receipt["offered_ops_per_sec"] == rate and
              receipt["samples"] == count and receipt["warmup"] == WARMUP,
              "attempt command or workload mismatch")
        pid = receipt["pid"]
        start, end = receipt["start_unix_ns"], receipt["end_unix_ns"]
        check(_number(pid, 1) and pid not in self.pids and _number(start, 1) and _number(end, 1)
              and self.last <= start < end <= self.completed, "reused PID or unordered D1 attempt")
        self.pids.add(pid)
        self.last = end
        background, cpu = receipt["background_cpu_percent"], receipt[CPU]
        check(type(background) in (float, int) and math.isfinite(background) and 0 <= background <= 100
              and type(cpu) in (float, int) and math.isfinite(cpu) and cpu > 0,
              "invalid D1 process CPU observation")
        raw = _read(_verified(directory / "rows.json", receipt["rows_sha256"]))
        check(raw["pid"] == pid and _number(raw["warmup_ns"], 1) and _number(raw["wall_ns"], 1)
              and raw["wall_ns"] + raw["warmup_ns"] <= end - start,
              "primary process or time span mismatch")
        timing = duration_rows(raw, size, rate, count, WARMUP)
        check(all(receipt[f"p{p}_ns"] == order_stat(timing, p) for p in (50, 95, 99)) and
              receipt["max_ns"] == max(timing) and receipt[GOODPUT] == count * 1_000_000_000 / raw["wall_ns"],
              "attempt rank or goodput differs from raw rows")
        return timing


def _phase(attempts, pairs, directory, mode, size, rate):
    rows = pairs[mode]["attempts"]
    check(len(rows) == PAIRS, "D1 pair count mismatch")
    candidate = []
    for index, pair in enumerate(rows, 1):
        order = ["b", "a"] if (index - 1 + SEED) % 2 else ["a", "b"]
        check(pair["index"] == index and pair["order"] == order and set(pair["arms"]) == {"a", "b"},
              "D1 pair index or order mismatch")
        for arm in order:
            relative = f"{mode}/{index:02d}/{arm}"
            arm_root = directory / relative
            receipt = _read(arm_root / "receipt.json")
            check(pair["arms"][arm] == {**receipt, "raw": f"{relative}/rows.json",
                                       "receipt": f"{relative}/receipt.json"},
                  "D1 arm differs from paired evidence")
            role = "static" if mode == "ab" and arm == "b" else "b74"
            durations = attempts.read(arm_root, receipt, role, size, rate, SAMPLES)
            if role == "static":
                candidate.extend(durations)
    intervals, background = pair_intervals(pairs[mode])
    if mode == "aa":
        passed = all(intervals[metric]["lower"] >= lower and intervals[metric]["upper"] <= upper
                     for metric, lower, upper in ((P99, .97, 1.03), (CPU, .97, 1.03),
                                                  (GOODPUT, .98, 1.02)))
    else:
        passed = (intervals[P99]["upper"] <= 1.03 and intervals[CPU]["upper"] <= 1.03 and
                  intervals[GOODPUT]["lower"] >= .98)
    return candidate, {"intervals": intervals, "background_cpu_percent": background,
                       "observed_bounds_passed": passed and background <= 20}


def _read_cell(root, attempts, completed, source, calibration, saturation, size, load):
    key = f"{size}-{load}"
    compact_name = f"{key}.json.gz"
    compact_sha = completed["receipts"][compact_name]
    compact = _read(_verified(root / compact_name, compact_sha))
    pair_sha = compact["evidence_sha256"]
    directory = root / "primary" / key
    pairs = _read(_verified(directory / "pairs.json", pair_sha))
    check(pairs["calibration"] == calibration and pairs["saturation_ops_per_sec"] == saturation and
          pairs["plan_sha256"] == source["plan_sha256"], "D1 calibration or plan mismatch")
    check(pairs["allocation_observed"] is False and pairs["release_eligible"] is False,
          "unsupported admission fields in local D1 receipt")
    rate = saturation * LOADS[load] // 100
    check(load == "inflight_1" or rate > 0, "zero paced D1 rate")
    _, aa = _phase(attempts, pairs, directory, "aa", size, rate)
    durations, ab = _phase(attempts, pairs, directory, "ab", size, rate)
    aa_passed = aa["observed_bounds_passed"]
    check(pairs["aa_passed"] is aa_passed, "D1 A/A verdict differs from primary evidence")
    p99 = order_stat(durations, 99)
    expected = {"payload_bytes": size, "load": load, "operation": "get", "scope": "local_control",
                "run_id": attempts.plan["run_id"], "backend": "LocalClientDataBackend",
                "dispatch": "static", "method_release": "0.74", "paired": True,
                "paired_aa_passed": aa_passed, "release_eligible": False,
                "evidence": f"primary/{key}/pairs.json", "p99_ns": p99, "p99_us": p99 / 1000}
    check(all(type(compact[k]) is type(v) and compact[k] == v for k, v in expected.items()) and
          compact["durations_ns"] == durations, "D1 candidate receipt differs from primary evidence")
    withheld = ["allocation_not_observed", "local_control_only"]
    if not aa_passed:
        withheld.append("aa_bounds_failed")
    if not ab["observed_bounds_passed"]:
        withheld.append("ab_observed_bounds_failed")
    return {"observed_p99_ns": p99, "candidate_samples": len(durations),
            "rank": (99 * len(durations) + 99) // 100, "admitted": False, "local_p99_ns": None,
            "offered_ops_per_sec": rate, "aa": aa, "ab": ab, "withheld": withheld,
            "reference": {"schema_version": VERSION, "cell": key, **source, "pairs_sha256": pair_sha,
                          "compact_sha256": compact_sha}}


def inspect_campaign(root, completed_sha256, *, build_dir=None):
    """Verify a pinned archive and return six diagnostic references in a versioned report."""
    root = Path(root)
    completed = _read(_verified(root / "completed.json", completed_sha256))
    plan_sha = completed["plan_sha256"]
    plan = _read(_verified(root / "plan.json", plan_sha))
    check(set(completed["receipts"]) == {f"{key}.json.gz" for key in CELLS},
          "D1 campaign is missing cell receipts")
    check(plan["platform"] == "linux" and plan["sizes"] == list(SIZES) and plan["loads"] == LOADS and
          plan["pairs_per_phase"] == PAIRS and plan["warmup"] == WARMUP and
          plan["samples_per_process"] == SAMPLES and plan["seed"] == SEED and
          plan["bootstrap_replicates"] == 4000 and plan["maximum_background_cpu_percent"] == 20 and
          plan["aa_p99_and_cpu_equivalence"] == [.97, 1.03] and
          plan["aa_goodput_equivalence"] == [.98, 1.02] and plan["release_eligible"] is False and
          _number(plan["cpu"]) and _number(plan["start_unix_ns"], 1) and
          _number(completed["end_unix_ns"], plan["start_unix_ns"] + 1), "D1 plan mismatch")
    build_sha = plan["build_receipt_sha256"]
    build = _build(Path(build_dir) if build_dir is not None else root.parent / "build", build_sha)
    check(_number(build["frozen_unix_ns"], 1) and build["frozen_unix_ns"] < plan["start_unix_ns"],
          "D1 source build must precede the campaign")
    source = {"completed_sha256": completed_sha256, "plan_sha256": plan_sha, "build_sha256": build_sha,
              "machine_id_sha256": _sha(plan["machine_id_sha256"]),
              "boot_id_sha256": _sha(plan["boot_id_sha256"])}
    attempts = _AttemptReader(plan, completed["end_unix_ns"])
    cells = {}
    for size in SIZES:
        calibration = []
        for index in range(1, 4):
            cal_root = root / "calibration" / str(size) / str(index)
            receipt = _read(cal_root / "receipt.json")
            attempts.read(cal_root, receipt, "b74", size, 0, CALIBRATION)
            calibration.append(receipt)
        saturation = round(statistics.median(row[GOODPUT] for row in calibration))
        for load in LOADS:
            cells[f"{size}-{load}"] = _read_cell(root, attempts, completed, source, calibration,
                                                saturation, size, load)
    return {"schema_version": VERSION, "scope": "local_control", "release_eligible": False,
            "source": source, "cells": cells}


def bind_cell(report, key, *, completed_sha256, machine_id_sha256, boot_id_sha256):
    """Bind the result of inspect_campaign within a join, using independently pinned identities."""
    check(type(report["schema_version"]) is int and report["schema_version"] == VERSION and
          report["scope"] == "local_control" and
          report["release_eligible"] is False and key in CELLS, "unsupported D1 campaign or cell")
    expected = {"completed_sha256": completed_sha256, "machine_id_sha256": machine_id_sha256,
                "boot_id_sha256": boot_id_sha256}
    source = report["source"]
    check(all(source[field] == _sha(value) for field, value in expected.items()),
          "D1 campaign, host or boot does not match the group")
    cell = report["cells"][key]
    reference = cell["reference"]
    check(type(reference["schema_version"]) is int and reference["schema_version"] == VERSION and
          reference["cell"] == key and
          all(reference[field] == value for field, value in source.items()) and
          cell["admitted"] is False and cell["local_p99_ns"] is None, "foreign or promoted D1 reference")
    for field in ("plan_sha256", "build_sha256", "pairs_sha256", "compact_sha256"):
        _sha(reference[field])
    return cell


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--completed-sha256", required=True, help="pinned digest of completed.json")
    parser.add_argument("--build-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        report = inspect_campaign(args.root, args.completed_sha256, build_dir=args.build_dir)
    except (OSError, EOFError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"D1 import withheld: {error}\n")
    print(json.dumps(report, separators=(",", ":"), sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()

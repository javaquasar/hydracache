#!/usr/bin/env python3
"""Preregister, collect and independently recount allocation-aware local D1 runs."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local210"))
from d1_210 import B74, B74_LOCK, B74_TREE, CALIBRATION, CELLS, COMMAND, CPU, GOODPUT
from d1_210 import LOADS, PAIRS, P99, SAMPLES, SEED, SIZES, WARMUP, _sha
from d1_verify import check, duration_rows, order_stat

ROOT = Path(__file__).resolve().parents[4]
HARNESS = Path("crates/hydracache-client-transport-axum/tests/od7_d1_211.rs")
STATISTICS = Path("docs/testing/performance/0.74/statistics.toml")
CANDIDATE_FILES = (HARNESS, Path("Cargo.toml"), Path("Cargo.lock"),
                   *(HARNESS.parent.parent / f"src/{name}.rs" for name in ("lib", "backend", "local_backend")))
ALLOCATION = "gross_allocated_bytes_per_operation"
SECOND = 1_000_000_000
U64_MAX = (1 << 64) - 1
RESERVE = 64 * 1024 * 1024
VERSION = 2
ROLES = ("b74", "static")
ALLOCATION_FIELDS = {"schema_version", "source", "scope", "unit", "operations",
                     "gross_allocated_bytes", ALLOCATION, "start_ns", "end_ns",
                     "allocations", "zeroed_allocations", "reallocations", "overflow"}
AA_BOUNDS = {P99: [0.97, 1.03], CPU: [0.97, 1.03], GOODPUT: [0.98, 1.02]}
AB_LIMITS = {P99: 1.03, CPU: 1.03, GOODPUT: 0.98, ALLOCATION: 1.05}


def byte_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"


def put(path, value):
    with path.open("xb") as stream:
        stream.write(byte_json(value))


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_pin(path, expected):
    data = path.read_bytes()
    check(hashlib.sha256(data).hexdigest() == _sha(expected), f"hash mismatch for {path.name}")
    return decode(data)


def decode(data):
    return json.loads(data, object_pairs_hook=unique_keys, parse_constant=invalid_constant)


def unique_keys(items):
    result = {}
    for key, value in items:
        check(key not in result, f"duplicate JSON key {key}")
        result[key] = value
    return result


def invalid_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def uint(value, lo=0):
    return type(value) is int and lo <= value <= U64_MAX


def valid_number(value):
    return type(value) in (float, int) and math.isfinite(value)


def allocation(raw, count):
    check(type(raw.get("schema_version")) is int and raw["schema_version"] == VERSION,
          "unsupported D1 primary schema")
    evidence = raw.get("allocation")
    check(type(evidence) is dict and set(evidence) == ALLOCATION_FIELDS, "missing allocation evidence")
    expected = {"schema_version": 1, "source": "rust_global_alloc_system",
                "scope": "calling_thread_measured_phase", "unit": ALLOCATION,
                "operations": count, "start_ns": 0, "end_ns": raw["wall_ns"], "overflow": False}
    check(all(type(evidence[k]) is type(v) and evidence[k] == v for k, v in expected.items()),
          "allocation scope, boundary, denominator or overflow mismatch")
    gross = evidence["gross_allocated_bytes"]
    calls = [evidence[k] for k in ("allocations", "zeroed_allocations", "reallocations")]
    check(uint(gross, 1) and all(uint(v) for v in calls) and 0 < sum(calls) <= U64_MAX,
          "missing or invalid allocation counts")
    computed = gross / count
    check(valid_number(evidence[ALLOCATION]) and evidence[ALLOCATION] == computed,
          "allocation bytes per operation differ from gross bytes")
    return evidence


def artifact(log, source):
    rows = [json.loads(line, object_pairs_hook=unique_keys, parse_constant=invalid_constant)
            for line in log.read_text(encoding="utf-8").splitlines()]
    matching = [r for r in rows if r.get("reason") == "compiler-artifact" and
                r.get("target", {}).get("name") == HARNESS.stem and r.get("executable")]
    check(len(matching) == 1 and rows[-1] == {"reason": "build-finished", "success": True},
          "missing successful D1 Cargo artifact")
    row, = matching
    check(row["profile"]["test"] is True and row["profile"]["debug_assertions"] is False
          and row["profile"]["opt_level"] in ("2", "3"), "D1 requires an optimized test binary")
    check(Path(row["target"]["src_path"]) == Path(source) / HARNESS,
          "Cargo artifact belongs to another source directory")
    return Path(row["executable"])


def verify_baseline(source, git_dir):
    git = ["git", "-C", str(ROOT)]
    if git_dir is not None:
        git.append(f"--git-dir={git_dir.resolve()}")
    tree = subprocess.check_output([*git, "rev-parse", B74 + "^{tree}"]).decode().strip()
    check(tree == B74_TREE, "foreign B74 tree")
    roots = ("Cargo.toml", "Cargo.lock", ".cargo", "crates", "vendor")
    data = subprocess.check_output([*git, "ls-tree", "-r", "-z", B74, "--", *roots])
    expected = set()
    for row in data.split(b"\0"):
        if not row:
            continue
        meta, name = row.split(b"\t", 1)
        mode, kind, object_id = meta.decode().split()
        rel = Path(name.decode())
        path = source / rel
        check(kind == "blob" and mode in ("100644", "100755") and
              path.is_file() and not path.is_symlink(), "invalid B74 source path")
        raw = path.read_bytes()
        actual = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest()
        check(actual == object_id, f"B74 source differs from its tree at {rel.as_posix()}")
        expected.add(rel)
    for dirname in (".cargo", "crates", "vendor"):
        for path in (source / dirname).rglob("*"):
            if path.is_file():
                rel = path.relative_to(source)
                check(rel == HARNESS or rel in expected, f"foreign B74 source {rel.as_posix()}")


def pin_build(args):
    """Seal the two compiler outputs supplied by the coordinator."""
    out = args.output.resolve()
    static_src, b74_src = ROOT.resolve(), args.b74_source.resolve()
    check(static_src != b74_src, "D1 role sources must be distinct")
    check(sha(b74_src / "Cargo.lock") == B74_LOCK, "wrong B74 lockfile")
    verify_baseline(b74_src, args.git_dir)
    harness_sha = sha(ROOT / HARNESS)
    check(all(sha(src / HARNESS) == harness_sha for src in (static_src, b74_src)),
          "build sources must have the same D1 harness")
    out.mkdir(parents=True, exist_ok=False)
    binaries = {}
    executables = set()
    for name in ROLES:
        source = b74_src if name == "b74" else static_src
        log = getattr(args, name + "_log").resolve()
        source_binary = artifact(log, source)
        check(source_binary.is_file() and source_binary.resolve() not in executables,
              f"missing or reused compiled {name} executable")
        executables.add(source_binary.resolve())
        log_hash, binary_hash = sha(log), sha(source_binary)
        shutil.copyfile(log, out / f"{name}-build.jsonl")
        shutil.copy2(source_binary, out / name)
        check(sha(out / name) == binary_hash and sha(out / f"{name}-build.jsonl") == log_hash,
              "build changed during copy")
        binaries[name] = {"sha256": binary_hash, "cargo_log_sha256": log_hash,
                          "lock_sha256": sha(source / "Cargo.lock"), "source": str(source)}
    check(binaries["b74"]["sha256"] != binaries["static"]["sha256"], "D1 role executable bytes are identical")
    put(out / "build.json", {"schema_version": VERSION, "b74_commit": B74, "b74_tree": B74_TREE,
                             "harness_sha256": harness_sha, "binaries": binaries,
                             "candidate_sources": {path.as_posix(): sha(static_src / path)
                                                   for path in CANDIDATE_FILES},
                             "frozen_unix_ns": time.time_ns()})


def pinned_build(directory, expected):
    evidence = read_pin(directory / "build.json", expected)
    check(evidence["schema_version"] == VERSION and evidence["b74_commit"] == B74 and
          evidence["b74_tree"] == B74_TREE and set(evidence["binaries"]) == set(ROLES) and
          evidence["binaries"]["b74"]["lock_sha256"] == B74_LOCK and
          uint(evidence["frozen_unix_ns"], 1), "wrong D1 build identity")
    _sha(evidence["harness_sha256"])
    binaries = evidence["binaries"]
    check(binaries["b74"]["source"] != binaries["static"]["source"] and
          binaries["b74"]["sha256"] != binaries["static"]["sha256"] and
          set(evidence["candidate_sources"]) == {path.as_posix() for path in CANDIDATE_FILES} and
          evidence["candidate_sources"][HARNESS.as_posix()] == evidence["harness_sha256"] and
          evidence["candidate_sources"]["Cargo.lock"] == binaries["static"]["lock_sha256"],
          "D1 candidate source identity mismatch")
    for digest in evidence["candidate_sources"].values():
        _sha(digest)
    paths = set()
    for role, row in evidence["binaries"].items():
        _sha(row["lock_sha256"])
        executable, log = directory / role, directory / f"{role}-build.jsonl"
        check(executable.is_file() and sha(executable) == _sha(row["sha256"]) and
              sha(log) == _sha(row["cargo_log_sha256"]), "changed D1 binary or Cargo log")
        original_artifact = artifact(log, row["source"])
        check(original_artifact not in paths, "D1 role binaries are identical artifacts")
        paths.add(original_artifact)
    return evidence


def method():
    return {"seed": SEED, "sizes": list(SIZES), "loads": LOADS, "pairs": PAIRS,
            "samples": SAMPLES, "warmup": WARMUP, "calibration_samples": CALIBRATION,
            "maximum_background_cpu_percent": 20, "bootstrap_replicates": 4000,
            "aa_equivalence": AA_BOUNDS, "ab_non_regression": AB_LIMITS,
            "allocation_aa_upper": AB_LIMITS[ALLOCATION],
            "secondary_c1": {"source": "same_payload_candidate_inflight_1", "role": "sensitivity_only"}}


def platform_identity():
    check(sys.platform == "linux", "D1 execution requires Linux")
    return {"machine_id_sha256": sha(Path("/etc/machine-id")),
            "boot_id_sha256": sha(Path("/proc/sys/kernel/random/boot_id")), "kernel": os.uname().release}


def prepare(args):
    build = pinned_build(args.build, args.build_sha256)
    check(all(sha(ROOT / path) == build["candidate_sources"][path.as_posix()] for path in CANDIDATE_FILES),
          "candidate files changed since the build receipt")
    host = platform_identity()
    check(args.cpu in os.sched_getaffinity(0), "D1 CPU outside current affinity")
    args.output.mkdir(parents=True, exist_ok=False)
    plan = {"schema_version": VERSION, "method": method(), "scope": "local_control",
            "release_eligible": False, "build_sha256": args.build_sha256,
            "binaries": {r: build["binaries"][r]["sha256"] for r in ROLES},
            "contract_sha256": sha(ROOT / STATISTICS), **host,
            "cpu": args.cpu, "prepared_unix_ns": time.time_ns()}
    put(args.output / "plan.json", plan)
    return sha(args.output / "plan.json")


def validate_plan(plan, build):
    check(plan["schema_version"] == VERSION and plan["scope"] == "local_control" and
          plan["release_eligible"] is False and byte_json(plan["method"]) == byte_json(method()) and
          uint(plan["cpu"]) and uint(plan["prepared_unix_ns"], 1) and
          build["frozen_unix_ns"] <= plan["prepared_unix_ns"] and
          plan["binaries"] == {r: build["binaries"][r]["sha256"] for r in ROLES},
          "D1 preregistration differs from the method or build")
    for field in ("machine_id_sha256", "boot_id_sha256", "contract_sha256"):
        _sha(plan[field])
    check(plan["contract_sha256"] == sha(ROOT / STATISTICS), "changed 0.74 pairing contract")


def paired_order(index):
    return ("b", "a") if (index - 1 + SEED) % 2 else ("a", "b")


def paired_interval(ratios):
    def middle(values):
        return statistics.median((left + right) * 0.5 for i, left in enumerate(values)
                                 for right in values[i:])

    rng = random.Random(SEED)
    ranked = sorted(middle(rng.choices(ratios, k=len(ratios))) for _ in range(4000))
    return {"estimate": middle(ratios), "lower": ranked[99], "upper": ranked[3899]}


def paired_metrics(pairs, mode):
    intervals = {}
    for metric in AB_LIMITS:
        ratios = [row["arms"]["b"][metric] / row["arms"]["a"][metric] for row in pairs]
        intervals[metric] = paired_interval(ratios)
    background = max(arm["background_cpu_percent"] for row in pairs for arm in row["arms"].values())
    if mode == "aa":
        passes = all(low <= intervals[k]["lower"] <= intervals[k]["upper"] <= high
                     for k, (low, high) in AA_BOUNDS.items())
    else:
        passes = (intervals[GOODPUT]["lower"] >= AB_LIMITS[GOODPUT] and
                  all(intervals[k]["upper"] <= AB_LIMITS[k] for k in (P99, CPU, ALLOCATION)))
    allocation_passed = intervals[ALLOCATION]["upper"] <= AB_LIMITS[ALLOCATION]
    return {"intervals": intervals, "background_cpu_percent": background,
            "allocation_passed": allocation_passed,
            "observed_bounds_passed": bool(passes and allocation_passed and background <= 20)}


def command_for(cpu, binary_path):
    return ["taskset", "-c", str(cpu), binary_path, *COMMAND]


def derive(raw, record, size, rate, count):
    check(uint(raw["pid"], 1) and raw["pid"] == record["pid"] and
          uint(raw["warmup_ns"], 1) and uint(raw["wall_ns"], 1) and
          raw["wall_ns"] + raw["warmup_ns"] <= record["end_unix_ns"] - record["start_unix_ns"],
          "raw PID or elapsed time mismatch")
    spans = duration_rows(raw, size, rate, count, WARMUP)
    counter = allocation(raw, count)
    cpu_before, cpu_after = record["child_cpu_ns"]
    check(uint(cpu_before) and uint(cpu_after) and cpu_after > cpu_before, "invalid process CPU counter")
    (idle, total), (next_idle, next_total) = record["background_cpu_ticks"]
    check(all(uint(v) for v in (idle, total, next_idle, next_total)) and
          idle <= total and next_idle <= next_total and next_total > total and
          0 <= next_idle - idle <= next_total - total, "invalid background CPU counter")
    return {"allocation": counter, ALLOCATION: counter[ALLOCATION],
            "p50_ns": order_stat(spans, 50), "p95_ns": order_stat(spans, 95), P99: order_stat(spans, 99),
            "max_ns": max(spans), CPU: (cpu_after - cpu_before) / count,
            GOODPUT: count * SECOND / raw["wall_ns"],
            "background_cpu_percent": 100 * (1 - (next_idle - idle) / (next_total - total))}, spans


def measured_arm(root, plan, build_dir, role, size, rate, count):
    from d1_run import background_snapshot, child_cpu_ns

    root.mkdir(parents=True, exist_ok=False)
    binary = (build_dir / role).resolve()
    check(sha(binary) == plan["binaries"][role], "D1 binary changed before start")
    check(shutil.disk_usage(root).free >= RESERVE, "D1 evidence disk below reserve")
    raw_path = root / "rows.json"
    cmd = command_for(plan["cpu"], str(binary))
    env = {**os.environ, "OD7_D1_PAYLOAD": str(size), "OD7_D1_RATE": str(rate),
           "OD7_D1_SAMPLES": str(count), "OD7_D1_WARMUP": str(WARMUP), "OD7_D1_RAW": str(raw_path)}
    before_tick = background_snapshot()
    time.sleep(.1)
    after_tick = background_snapshot()
    before = child_cpu_ns()
    started = time.time_ns()
    with (root / "stdout.log").open("xb") as log:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)
        try:
            rc = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait()
    ended = time.time_ns()
    after = child_cpu_ns()
    record = {"role": role, "binary_sha256": plan["binaries"][role], "command": cmd, "cpu": plan["cpu"],
              "pid": proc.pid, "payload_bytes": size, "offered_ops_per_sec": rate,
              "samples": count, "warmup": WARMUP, "start_unix_ns": started, "end_unix_ns": ended,
              "child_cpu_ns": [before, after], "background_cpu_ticks": [before_tick, after_tick],
              "stdout_sha256": sha(root / "stdout.log"), "exit_code": rc}
    try:
        check(rc == 0, f"D1 process failed with status {rc}")
        check(sha(binary) == record["binary_sha256"], "D1 binary changed during attempt")
        check(shutil.disk_usage(root).free >= RESERVE, "D1 evidence disk below reserve after attempt")
        raw_bytes = raw_path.read_bytes()
        raw, raw_sha = decode(raw_bytes), hashlib.sha256(raw_bytes).hexdigest()
        metrics, spans = derive(raw, record, size, rate, count)
        receipt = {**record, **metrics, "rows_sha256": raw_sha}
        put(root / "receipt.json", receipt)
    except (OSError, ValueError, KeyError) as error:
        put(root / "failure.json", {**record, "failure": str(error)})
        raise
    return receipt, spans


def collect(reader):
    """Apply the same fixed traversal to collection and immutable primary replay."""
    cells = {}
    for size in SIZES:
        calibrate = [reader(f"calibration/{size}/{index}", "b74", size, 0, CALIBRATION)[0]
                     for index in range(1, 4)]
        saturation = round(statistics.median(r[GOODPUT] for r in calibrate))
        for load, percent in LOADS.items():
            rate = saturation * percent // 100
            check(not percent or rate > 0, "zero paced rate")
            key = f"{size}-{load}"
            phases = {}
            rows = []
            for mode in ("aa", "ab"):
                pairs = []
                for index in range(1, PAIRS + 1):
                    arms = {}
                    for arm in paired_order(index):
                        role = "static" if mode == "ab" and arm == "b" else "b74"
                        receipt, spans = reader(f"primary/{key}/{mode}/{index:02d}/{arm}", role,
                                                size, rate, SAMPLES)
                        arms[arm] = receipt
                        if role == "static":
                            rows.extend(spans)
                    pairs.append({"index": index, "order": list(paired_order(index)), "arms": arms})
                phases[mode] = paired_metrics(pairs, mode)
            cells[key] = {"observed_p99_ns": order_stat(rows, 99), "candidate_samples": len(rows),
                          "rank": (99 * len(rows) + 99) // 100, "offered_ops_per_sec": rate, **phases}
    return cells


def measure(args):
    root, build_dir = args.campaign.resolve(), args.build.resolve()
    plan = read_pin(root / "plan.json", args.plan_sha256)
    validate_plan(plan, pinned_build(build_dir, plan["build_sha256"]))
    check(all(plan[k] == v for k, v in platform_identity().items()) and
          plan["cpu"] in os.sched_getaffinity(0), "D1 host, boot or CPU differs from plan")
    check(set(root.iterdir()) == {root / "plan.json"}, "D1 campaign already has evidence")
    started = time.time_ns()
    put(root / "started.json", {"plan_sha256": args.plan_sha256, "start_unix_ns": started,
                                "build_directory": str(build_dir)})
    digests = {}

    def arm(rel, role, size, rate, count):
        receipt, spans = measured_arm(root / rel, plan, build_dir, role, size, rate, count)
        digests[rel] = sha(root / rel / "receipt.json")
        return receipt, spans

    try:
        cells = collect(arm)
        put(root / "completed.json", {"schema_version": VERSION, "plan_sha256": args.plan_sha256,
                                      "started_sha256": sha(root / "started.json"), "receipts": digests,
                                      "observations": cells, "end_unix_ns": time.time_ns()})
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        put(root / "failed.json", {"failure": str(error), "end_unix_ns": time.time_ns()})
        raise
    return sha(root / "completed.json")


def inspect_campaign(root, build_dir, completed_sha256):
    completed = read_pin(root / "completed.json", completed_sha256)
    check(completed["schema_version"] == VERSION, "unsupported allocation-aware campaign version")
    plan = read_pin(root / "plan.json", completed["plan_sha256"])
    build = pinned_build(build_dir, plan["build_sha256"])
    validate_plan(plan, build)
    start = read_pin(root / "started.json", completed["started_sha256"])
    check(start["plan_sha256"] == completed["plan_sha256"] and
          uint(start["start_unix_ns"], plan["prepared_unix_ns"]) and
          uint(completed["end_unix_ns"], start["start_unix_ns"] + 1) and
          type(start["build_directory"]) is str and start["build_directory"].startswith("/"),
          "invalid D1 campaign interval or origin")
    last, seen, consumed = start["start_unix_ns"], set(), set()

    def arm(rel, role, size, rate, count):
        nonlocal last
        folder = root / rel
        consumed.add(rel)
        r = read_pin(folder / "receipt.json", completed["receipts"][rel])
        expected = {"role": role, "binary_sha256": plan["binaries"][role], "cpu": plan["cpu"],
                    "command": command_for(plan["cpu"], start["build_directory"] + "/" + role),
                    "payload_bytes": size, "offered_ops_per_sec": rate, "samples": count,
                    "warmup": WARMUP, "exit_code": 0}
        check(all(type(r[k]) is type(v) and r[k] == v for k, v in expected.items()), "foreign D1 arm")
        check(uint(r["pid"], 1) and r["pid"] not in seen and uint(r["start_unix_ns"], last) and
              uint(r["end_unix_ns"], r["start_unix_ns"] + 1) and r["end_unix_ns"] <= completed["end_unix_ns"],
              "invalid D1 process identity or timing")
        seen.add(r["pid"])
        last = r["end_unix_ns"]
        check(sha(folder / "stdout.log") == _sha(r["stdout_sha256"]), "changed process log")
        raw = read_pin(folder / "rows.json", r["rows_sha256"])
        metrics, spans = derive(raw, r, size, rate, count)
        check(all(byte_json(r[k]) == byte_json(v) for k, v in metrics.items()), "altered arm summary")
        return r, spans

    cells = collect(arm)
    check(consumed == set(completed["receipts"]) and set(cells) == set(CELLS) and
          byte_json(cells) == byte_json(completed["observations"]), "changed D1 campaign summary")
    source = {"completed_sha256": completed_sha256, "plan_sha256": completed["plan_sha256"],
              "build_sha256": plan["build_sha256"], "machine_id_sha256": plan["machine_id_sha256"],
              "boot_id_sha256": plan["boot_id_sha256"]}
    for key, cell in cells.items():
        cell["paired_method_pass"] = all(cell[mode]["observed_bounds_passed"] for mode in ("aa", "ab"))
        cell["local_p99_ns"] = None
        withheld = ["local_control_only"]
        for mode in ("aa", "ab"):
            if not cell[mode]["observed_bounds_passed"]:
                withheld.append(f"{mode}_bounds_failed")
            if not cell[mode]["allocation_passed"]:
                withheld.append(f"{mode}_allocation_limit_exceeded")
        cell["withheld"] = withheld
        size = key.split("-", 1)[0]
        cell["reference"] = {"schema_version": VERSION, "cell": key, **source,
                             "arms": {a: completed["receipts"][a] for a in sorted(consumed)
                                      if a.startswith("primary/" + key + "/") or
                                      a.startswith("calibration/" + size + "/")}}
    sensitivity = {str(size): {"key": f"{size}-inflight_1",
                               "observed_p99_ns": cells[f"{size}-inflight_1"]["observed_p99_ns"],
                               "reference": cells[f"{size}-inflight_1"]["reference"]} for size in SIZES}
    return {"schema_version": VERSION, "scope": "local_control", "release_eligible": False,
            "source": source, "cells": cells, "secondary_c1": sensitivity}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    p = commands.add_parser("pin-build")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--b74-source", type=Path, required=True)
    p.add_argument("--git-dir", type=Path)
    for role in ROLES:
        p.add_argument(f"--{role}-log", type=Path, required=True)
    p = commands.add_parser("prepare")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--build", type=Path, required=True)
    p.add_argument("--build-sha256", required=True)
    p.add_argument("--cpu", type=int, required=True)
    for action, pin in (("measure", "plan"), ("inspect", "completed")):
        p = commands.add_parser(action)
        p.add_argument("--campaign", type=Path, required=True)
        p.add_argument("--build", type=Path, required=True)
        p.add_argument(f"--{pin}-sha256", required=True)
    args = parser.parse_args()
    try:
        if args.action == "pin-build":
            pin_build(args)
            print(sha(args.output / "build.json"))
        elif args.action == "prepare":
            print(prepare(args))
        elif args.action == "measure":
            print(measure(args))
        else:
            report = inspect_campaign(args.campaign, args.build, args.completed_sha256)
            print(byte_json(report).decode().rstrip())
    except (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError) as error:
        parser.exit(1, f"D1 withheld: {error}\n")


if __name__ == "__main__":
    main()

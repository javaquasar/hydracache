#!/usr/bin/env python3
"""Run the §189 same-host D1 diagnostic and the existing journal flush probe."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[4]
TEST = Path("crates/hydracache-client-transport-axum/tests/od7_d1_189.rs")
B74 = "bcba511f0c1f4b3e965c9e17f81b248deb0ea331"
B74_TREE = "93d3f20b1c358af093ad068989185ded83896894"
B74_LOCK = "7cd4d3f6688c33b9e680d0af7390d8909ef0e0c4c053f66584c1f9b3128427c3"
TARGET = "/var/tmp/od7-local-188-target"
SIZES = (128, 4096)
LOADS = {"inflight_1": 0, "util_50": 50, "util_80": 80}
SEED = 75007
PAIRS = 6
SAMPLES = 25000
WARMUP = 4000
SECOND = 1_000_000_000
RESERVE = 64 * 1024 * 1024
ENV = {"CARGO_TARGET_DIR": TARGET, "CARGO_PROFILE_DEV_DEBUG": "0",
       "CARGO_PROFILE_TEST_DEBUG": "0", "CARGO_INCREMENTAL": "0", "CARGO_BUILD_JOBS": "6"}
CARGO = ["cargo", "+1.94.0", "test", "--locked", "--offline", "--release", "-p",
         "hydracache-client-transport-axum", "--test", "od7_d1_189", "--no-run",
         "--message-format=json"]
TEST_CMD = ["--ignored", "--exact", "measure_static_embedded_get", "--test-threads=1"]


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write(path, value):
    data = json.dumps(value, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    with path.open("xb") as stream:
        stream.write(gzip.compress(data, compresslevel=3, mtime=0) if path.suffix == ".gz" else data)


def read(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def capture(cmd, cwd=ROOT):
    return subprocess.check_output(cmd, cwd=cwd).decode().strip()


def nearest(values, percent=99):
    if not values:
        raise ValueError("empty timing sample")
    return sorted(values)[(len(values) * percent + 99) // 100 - 1]


def build(args):
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    git_dir = args.git_dir.resolve()
    git = ["git", f"--git-dir={git_dir}", "-c", "core.autocrlf=false"]
    tree = capture([*git, "rev-parse", B74 + "^{tree}"])
    if tree != B74_TREE:
        raise ValueError("B74 tree does not match the predecessor receipt")
    source = None
    if args.logs is None:
        source = Path(tempfile.mkdtemp(prefix="od7-local-189-b74.", dir="/var/tmp"))
        members = [".cargo", "Cargo.toml", "Cargo.lock", "crates", "vendor", "benches",
                   "README.md", "LICENSE", "fuzz", "tests", "tools"]
        with subprocess.Popen([*git, "archive", B74, *members], stdout=subprocess.PIPE) as archive:
            subprocess.run(["tar", "-xf", "-", "-C", source], stdin=archive.stdout, check=True)
            if archive.wait() != 0:
                raise ValueError("could not extract pinned B74 sources")
        if sha(source / "Cargo.lock") != B74_LOCK:
            raise ValueError("B74 lockfile does not match the predecessor receipt")
        shutil.copyfile(ROOT / TEST, source / TEST)
    else:
        source = Path((args.logs / "b74-source-path.txt").read_text().strip())
        if sha(source / "Cargo.lock") != B74_LOCK or sha(source / TEST) != sha(ROOT / TEST):
            raise ValueError("adopted B74 sources differ in lockfile or shared workload")

    binaries = {}
    for role, cwd in (("static", ROOT), ("b74", source)):
        log = out / f"{role}-build.jsonl"
        if args.logs is None:
            with log.open("xb") as stream:
                subprocess.run(CARGO, cwd=cwd, env={**os.environ, **ENV}, stdout=stream, check=True)
        else:
            shutil.copyfile(args.logs / log.name, log)
        messages = [json.loads(line) for line in log.read_text().splitlines()]
        artifacts = [m["executable"] for m in messages if m["reason"] == "compiler-artifact"
                     and m["target"]["name"] == TEST.stem and m.get("executable")]
        if len(artifacts) != 1 or messages[-1] != {"reason": "build-finished", "success": True}:
            raise ValueError(f"missing successful {role} Cargo artifact")
        binary = out / role
        shutil.copy2(artifacts[0], binary)
        binaries[role] = {"sha256": sha(binary), "cargo_log_sha256": sha(log),
                          "lock_sha256": sha(cwd / "Cargo.lock")}
    current_git = [*git, f"--work-tree={ROOT}"]
    write(out / "build.json", {"cwd": str(ROOT), "b74_source": str(source), "b74_commit": B74,
          "b74_tree": B74_TREE, "static_head": capture([*current_git, "rev-parse", args.static_head]),
          "static_library_sha256": sha(ROOT / TEST.parent.parent / "src/lib.rs"),
          "static_dispatcher_sha256": sha(ROOT / TEST.parent.parent / "src/backend.rs"),
          "static_backend_sha256": sha(ROOT / TEST.parent.parent / "src/local_backend.rs"),
          "harness_sha256": sha(ROOT / TEST), "runner_sha256": sha(Path(__file__)),
          "compiler": capture(["rustc", "+1.94.0", "-vV"]), "command": CARGO,
          "env": ENV, "binaries": binaries, "frozen_unix_ns": time.time_ns()})


def durations(row, size, count, warmup, rate):
    if (row["seed"], row["keys"], row["mutations"], row["payload_bytes"], row["rate"],
            row["samples"], row["warmup"], len(row["rows"])) != (
            SEED, 271, 271, size, rate, count, warmup, count):
        raise ValueError("D1 sample identity or cardinality drift")
    result = []
    prev_done = 0
    for index, (scheduled, started, replied, done) in enumerate(row["rows"]):
        expected = (index * SECOND + rate - 1) // rate if rate else started
        if scheduled != expected or not (scheduled <= started < replied <= done and
                                         prev_done <= started and done <= row["wall_ns"]):
            raise ValueError(f"invalid timing for GET {index}")
        result.append(replied - scheduled)
        prev_done = done
    return result


def child_cpu_ns():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return round((usage.ru_utime + usage.ru_stime) * SECOND)


def background_snapshot():
    fields = [int(value) for value in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    return fields[3] + fields[4], sum(fields[:8])


def attempt(build_dir, out, role, size, count, warmup, rate, cpu):
    out.mkdir(parents=True, exist_ok=False)
    raw = out / "rows.json"
    cmd = ["taskset", "-c", str(cpu), str(build_dir / role), *TEST_CMD]
    env = {**os.environ, "OD7_D1_PAYLOAD": str(size), "OD7_D1_SAMPLES": str(count),
           "OD7_D1_WARMUP": str(warmup), "OD7_D1_RATE": str(rate), "OD7_D1_RAW": str(raw)}
    idle, total = background_snapshot()
    time.sleep(0.1)
    next_idle, next_total = background_snapshot()
    if next_total <= total:
        raise ValueError("could not establish background CPU sample")
    background = 100 * (1 - (next_idle - idle) / (next_total - total))
    start = time.time_ns()
    cpu_before = child_cpu_ns()
    with (out / "stdout.log").open("xb") as log:
        proc = subprocess.run(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=60)
    ended = time.time_ns()
    cpu_ns = child_cpu_ns() - cpu_before
    if proc.returncode != 0:
        write(out / "failure.json", {"command": cmd, "exit_code": proc.returncode,
              "start_unix_ns": start, "end_unix_ns": ended, "background_cpu_percent": background})
        raise ValueError(f"{role} failed; see {out}")
    primary = read(raw)
    spans = durations(primary, size, count, warmup, rate)
    receipt = {"role": role, "pid": primary["pid"], "command": cmd, "cpu": cpu,
               "payload_bytes": size, "offered_ops_per_sec": rate, "samples": count,
               "warmup": warmup, "start_unix_ns": start, "end_unix_ns": ended,
               "background_cpu_percent": background, "cpu_ns_per_sample_process_inclusive": cpu_ns / count,
               "goodput_operations_per_second": count * SECOND / primary["wall_ns"],
               "p50_ns": nearest(spans, 50), "p95_ns": nearest(spans, 95), "p99_ns": nearest(spans),
               "max_ns": max(spans), "rows_sha256": sha(raw)}
    write(out / "receipt.json", receipt)
    return receipt, spans


def hodges_lehmann(values):
    return statistics.median((value + partner) / 2 for index, value in enumerate(values)
                             for partner in values[index:])


def interval(values):
    rng = random.Random(SEED)
    estimates = sorted(hodges_lehmann(rng.choices(values, k=len(values))) for _ in range(4000))
    return {"estimate": hodges_lehmann(values), "lower": estimates[99], "upper": estimates[3899]}


def pairs(build_dir, out, size, rate, cpu, mode, new_role):
    results, measured = [], []
    for index in range(PAIRS):
        order = [("a", "b74"), ("b", new_role)]
        if (index + SEED) % 2:
            order.reverse()
        rows = {}
        for variant, role in order:
            relative = f"{mode}/{index + 1:02d}/{variant}"
            row, spans = attempt(build_dir, out / relative, role, size, SAMPLES, WARMUP, rate, cpu)
            rows[variant] = {**row, "raw": f"{relative}/rows.json", "receipt": f"{relative}/receipt.json"}
            if variant == "b" and new_role == "static":
                measured.extend(spans)
        results.append({"index": index + 1, "order": [name for name, _ in order], "arms": rows})
    ratios = {metric: interval([row["arms"]["b"][metric] / row["arms"]["a"][metric]
                               for row in results])
              for metric in ("p99_ns", "goodput_operations_per_second",
                             "cpu_ns_per_sample_process_inclusive")}
    largest_background = max(arm["background_cpu_percent"] for pair in results
                             for arm in pair["arms"].values())
    return {"attempts": results, "ratios": ratios, "largest_background_cpu_percent": largest_background}, measured


def run(args):
    if args.cpu not in os.sched_getaffinity(0):
        raise ValueError("D1 CPU is outside current affinity")
    out = args.output.resolve()
    build_dir = args.build.resolve()
    build_receipt = read(build_dir / "build.json")
    for role, evidence in build_receipt["binaries"].items():
        if sha(build_dir / role) != evidence["sha256"]:
            raise ValueError(f"binary mismatch for {role}")
    out.mkdir(parents=True, exist_ok=False)
    plan = out / "plan.json"
    write(plan, {"run_id": out.name, "platform": "linux",
          "machine_id_sha256": sha(Path("/etc/machine-id")),
          "boot_id_sha256": sha(Path("/proc/sys/kernel/random/boot_id")),
          "kernel": os.uname().release, "build_receipt": str(build_dir / "build.json"),
          "build_receipt_sha256": sha(build_dir / "build.json"), "cpu": args.cpu, "seed": SEED,
          "sizes": SIZES, "loads": LOADS, "pairs_per_phase": PAIRS, "warmup": WARMUP,
          "samples_per_process": SAMPLES, "release_eligible": False, "start_unix_ns": time.time_ns(),
          "bootstrap_replicates": 4000, "aa_p99_and_cpu_equivalence": [0.97, 1.03],
          "aa_goodput_equivalence": [0.98, 1.02], "maximum_background_cpu_percent": 20,
          "comparison_after_failed_aa": "retain measured A/B for diagnostics only",
          "rate_source": "median of three local B74 back-to-back closed-loop full-payload GET runs"})
    for size in SIZES:
        calibrate = [attempt(build_dir, out / f"calibration/{size}/{index}", "b74", size,
                             90000, WARMUP, 0, args.cpu)[0] for index in range(1, 4)]
        saturation = round(statistics.median(row["goodput_operations_per_second"] for row in calibrate))
        for label, percent in LOADS.items():
            key = f"{size}-{label}"
            rate = saturation * percent // 100
            cell = out / "primary" / key
            aa, _ = pairs(build_dir, cell, size, rate, args.cpu, "aa", "b74")
            ab, measured = pairs(build_dir, cell, size, rate, args.cpu, "ab", "static")
            bounds = {"p99_ns": (0.97, 1.03), "goodput_operations_per_second": (0.98, 1.02),
                      "cpu_ns_per_sample_process_inclusive": (0.97, 1.03)}
            aa_passed = aa["largest_background_cpu_percent"] <= 20 and all(
                aa["ratios"][metric]["lower"] >= limits[0] and
                aa["ratios"][metric]["upper"] <= limits[1] for metric, limits in bounds.items())
            pair_receipt = cell / "pairs.json"
            write(pair_receipt, {"plan_sha256": sha(plan), "saturation_ops_per_sec": saturation,
                  "calibration": calibrate, "aa": aa, "ab": ab, "aa_passed": aa_passed,
                  "release_eligible": False, "allocation_observed": False})
            p99 = nearest(measured)
            write(out / f"{key}.json.gz", {"run_id": out.name, "payload_bytes": size,
                  "load": label, "operation": "get", "backend": "LocalClientDataBackend",
                  "dispatch": "static", "method_release": "0.74", "paired": True,
                  "paired_aa_passed": aa_passed, "evidence_sha256": sha(pair_receipt),
                  "evidence": pair_receipt.relative_to(out).as_posix(), "durations_ns": measured,
                  "p99_ns": p99, "p99_us": p99 / 1000, "scope": "local_control",
                  "release_eligible": False})
            print(f"{key}: {p99} ns, A/A {'pass' if aa_passed else 'inconclusive'}", flush=True)
    write(out / "completed.json", {"plan_sha256": sha(plan), "end_unix_ns": time.time_ns(),
          "receipts": {p.name: sha(p) for p in sorted(out.glob("*.json.gz"))}})


def fsync(args):
    path = args.journal_dir.resolve(strict=True)
    before = shutil.disk_usage(path).free
    mount = json.loads(capture(["findmnt", "--json", "--target", path,
                                "--output", "TARGET,SOURCE,FSTYPE,MAJ:MIN"]))["filesystems"][0]
    if mount["fstype"] != "ext4" or before < RESERVE + 10000 * 4096:
        raise ValueError("journal requires ext4 with protected space for the probe")
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    probe = out / "probe.json"
    command = ["cargo", "+1.94.0", "run", "--locked", "--offline", "-p", "xtask", "--",
               "imap-fsync-probe", "--dir", str(path), "--samples", "10000",
               "--payload-bytes", "4096", "--output", str(probe)]
    started = time.time_ns()
    with (out / "stdout.log").open("xb") as log:
        subprocess.run(command, cwd=ROOT, env={**os.environ, **ENV}, stdout=log,
                       stderr=subprocess.STDOUT, check=True)
    ended = time.time_ns()
    after = shutil.disk_usage(path).free
    result = read(probe)
    if (result["dir"], result["samples"], result["payload_bytes"]) != (str(path), 10000, 4096):
        raise ValueError("unexpected fsync probe receipt")
    if after < RESERVE or (path / "od7-fsync-probe.bin").exists():
        raise ValueError("journal space floor or probe cleanup failed")
    write(out / "fsync.json", {**result, "evidence_sha256": sha(probe), "device_id": mount["maj:min"],
          "mount": mount, "free_before_bytes": before, "free_after_bytes": after,
          "start_unix_ns": started, "end_unix_ns": ended, "command": command,
          "method": "sequential_write_then_File::sync_data", "complete": True,
          "separate_probe_file": True, "p99_ns": round(result["p99_us"] * 1000),
          "source_sha256": sha(ROOT / "crates/xtask/src/imap_fsync_probe_075.rs")})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("build", "run", "fsync"):
        commands.add_parser(name).add_argument("--output", type=Path, required=True)
    commands.choices["build"].add_argument("--git-dir", type=Path, default=ROOT.parent / "hydracache/.git")
    commands.choices["build"].add_argument("--logs", type=Path)
    commands.choices["build"].add_argument("--static-head", default="885302834")
    commands.choices["run"].add_argument("--build", type=Path, required=True)
    commands.choices["run"].add_argument("--cpu", type=int, required=True)
    commands.choices["fsync"].add_argument("--journal-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    {"build": build, "run": run, "fsync": fsync}[args.action](args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"D1 incomplete: {error}")

#!/usr/bin/env python3
"""Measure and retain the filesystem sync sample from the registered journal directory."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from d1_run import RESERVE, capture, nearest, sha, write

SOURCE = Path(__file__).with_suffix(".rs")
PROBE_FILE = "od7-d1-189-fsync-probe.bin"
SAMPLES = 10_000
PAYLOAD = 4096


def timings(path):
    values = []
    for index, line in enumerate(path.read_text().splitlines()):
        ordinal, value = map(int, line.split(","))
        if ordinal != index or value <= 0:
            raise ValueError(f"invalid fsync sample {index}")
        values.append(value)
    if len(values) != SAMPLES:
        raise ValueError(f"expected {SAMPLES} fsync samples, found {len(values)}")
    return values


def mount_at(path):
    result = json.loads(capture(["findmnt", "--json", "--target", path,
                                 "--output", "TARGET,SOURCE,FSTYPE,MAJ:MIN"]))["filesystems"][0]
    device = path.stat().st_dev
    if result["maj:min"] != f"{os.major(device)}:{os.minor(device)}":
        raise ValueError("mount and journal device identities differ")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    path = args.journal_dir.resolve(strict=True)
    if not path.is_dir():
        raise ValueError("expected an existing journal directory")
    mount = mount_at(path)
    if mount["fstype"] != "ext4" or shutil.disk_usage(path).free < RESERVE + SAMPLES * PAYLOAD:
        raise ValueError("journal requires ext4 with protected space for the probe")
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    source = out / SOURCE.name
    shutil.copyfile(SOURCE, source)
    binary = out / "d1-fsync"
    compile_cmd = ["rustc", "+1.94.0", "--edition=2021", "-O", str(source), "-o", str(binary)]
    with (out / "build.log").open("xb") as log:
        subprocess.run(compile_cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
    cmd = [str(binary), str(path)]
    raw = out / "samples.csv"
    before = shutil.disk_usage(path).free
    if before < RESERVE + SAMPLES * PAYLOAD:
        raise ValueError("journal free space fell below the protected reserve before measurement")
    started = time.time_ns()
    with raw.open("xb") as csv, (out / "stderr.log").open("xb") as stderr:
        subprocess.run(cmd, stdout=csv, stderr=stderr, check=True)
    ended = time.time_ns()
    after = shutil.disk_usage(path).free
    if after < RESERVE or (path / PROBE_FILE).exists() or mount_at(path) != mount:
        raise ValueError("journal reserve, mount identity, or probe cleanup failed")
    values = timings(raw)
    p99 = nearest(values)
    receipt = {"probe_version": 1, "dir": str(path), "mount": mount, "device_id": mount["maj:min"],
               "payload_bytes": PAYLOAD, "samples": len(values), "raw_file": raw.name,
               "evidence_sha256": sha(raw), "source_sha256": sha(source), "binary_sha256": sha(binary),
               "p99_ns": p99, "p99_us": p99 / 1000, "p50_ns": nearest(values, 50), "max_ns": max(values),
               "machine_id_sha256": sha(Path("/etc/machine-id")),
               "boot_id_sha256": sha(Path("/proc/sys/kernel/random/boot_id")),
               "free_before_bytes": before, "free_after_bytes": after, "method":
               "sequential_write_then_File::sync_data", "complete": True, "separate_probe_file": True,
               "probe_file_cleaned": True, "start_unix_ns": started, "end_unix_ns": ended,
               "command": cmd, "compile_command": compile_cmd,
               "compiler": capture(["rustc", "+1.94.0", "-vV"]), "release_eligible": False}
    write(out / "fsync.json", receipt)
    print(f"ext4 fsync p99: {p99} ns from {len(values)} samples")


if __name__ == "__main__":
    main()

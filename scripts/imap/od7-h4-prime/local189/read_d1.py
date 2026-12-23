"""Import verified local D1 and filesystem diagnostics for the §189 run inventory."""

import argparse
import json
from pathlib import Path
import re

from d1_fsync import PAYLOAD, SAMPLES, SOURCE, timings
from d1_run import B74, B74_LOCK, B74_TREE, RESERVE, ROOT, TEST
from d1_verify import build_receipt, check, load, order_stat, verified_file, verify


def read_d1(d1: Path, fsync: Path) -> dict:
    d1, fsync = Path(d1).resolve(), Path(fsync).resolve()
    if fsync.is_dir():
        fsync = fsync / "fsync.json"
    plan = load(d1 / "plan.json")
    build = load(build_receipt(d1, plan))
    check(build["b74_commit"] == B74 and build["b74_tree"] == B74_TREE and
          build["binaries"]["b74"]["lock_sha256"] == B74_LOCK, "build is not pinned to B74")
    verified_file(ROOT / TEST, build["harness_sha256"])
    verified_file(ROOT / "scripts/imap/od7-h4-prime/local189/d1_run.py", build["runner_sha256"])
    client_source = ROOT / TEST.parent.parent / "src"
    verified_file(client_source / "lib.rs", build["static_library_sha256"])
    verified_file(client_source / "backend.rs", build["static_dispatcher_sha256"])
    verified_file(client_source / "local_backend.rs", build["static_backend_sha256"])

    flush = load(fsync)
    for field in ("machine_id_sha256", "boot_id_sha256"):
        check(type(plan[field]) is str and re.fullmatch(r"[a-f0-9]{64}", plan[field]) and
              flush[field] == plan[field], f"D1 and fsync {field} differ")
    check(flush["probe_version"] == 1 and flush["method"] == "sequential_write_then_File::sync_data" and
          flush["complete"] is True and flush["separate_probe_file"] is True and
          flush["probe_file_cleaned"] is True and flush["release_eligible"] is False and
          flush["samples"] == SAMPLES and flush["payload_bytes"] == PAYLOAD and
          flush["raw_file"] == "samples.csv" and flush["mount"]["fstype"] == "ext4" and
          flush["mount"]["maj:min"] == flush["device_id"] and Path(flush["dir"]).is_absolute() and
          flush["free_before_bytes"] >= RESERVE + SAMPLES * PAYLOAD and flush["free_after_bytes"] >= RESERVE and
          0 < flush["start_unix_ns"] < flush["end_unix_ns"], "invalid journal probe receipt")
    verified_file(SOURCE, flush["source_sha256"])
    verified_file(fsync.parent / SOURCE.name, flush["source_sha256"])
    verified_file(fsync.parent / "d1-fsync", flush["binary_sha256"])
    values = timings(verified_file(fsync.parent / "samples.csv", flush["evidence_sha256"]))
    p99 = order_stat(values, 99)
    check(flush["p99_ns"] == p99 and flush["p99_us"] == p99 / 1000 and
          flush["p50_ns"] == order_stat(values, 50) and flush["max_ns"] == max(values),
          "journal percentiles differ from raw samples")
    return {"cells": verify(d1), "machine_sha256": plan["machine_id_sha256"],
            "boot_id_sha256": plan["boot_id_sha256"], "fsync_p99_ns": p99}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("d1", type=Path)
    parser.add_argument("fsync", type=Path)
    args = parser.parse_args()
    print(json.dumps(read_d1(args.d1, args.fsync), indent=2))

"""Repeat the frozen §189 D1 series with local CPU observations outside each arm."""

import argparse
import os
from pathlib import Path
import shutil
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local189"))
import d1_run


def snapshot(cpu):
    raw = Path("/proc/stat").read_text()
    rows = {line.split(maxsplit=1)[0]: line.split()[1:] for line in raw.splitlines() if line}
    keys = ("cpu", f"cpu{cpu}", "ctxt", "procs_running", "procs_blocked")
    pressure_path = Path("/proc/pressure/cpu")
    return {
        "unix_ns": time.time_ns(),
        "monotonic_ns": time.monotonic_ns(),
        "proc_stat": {key: [int(value) for value in rows[key]] for key in keys},
        "cpu_pressure": pressure_path.read_text() if pressure_path.exists() else None,
    }


def run(args):
    build = args.build.resolve(strict=True)
    metadata = args.output.resolve()
    arm_output = metadata / "local-d1-repeat"
    if metadata.exists():
        raise ValueError(f"fresh experiment directory required: {metadata}")
    metadata.mkdir(parents=True)
    stamp = metadata / "protocol.json"
    d1_run.write(stamp, {
        "schema_version": 1,
        "section": 190,
        "method": "repeat §189 frozen binaries and runner",
        "scope": "local_diagnostic",
        "run_id": arm_output.name,
        "argv": sys.argv,
        "cpu": args.cpu,
        "available_cpus": sorted(os.sched_getaffinity(0)),
        "previous_build_manifest_sha256": d1_run.sha(build / "build.json"),
        "runner_sha256": d1_run.sha(Path(d1_run.__file__)),
        "wrapper_sha256": d1_run.sha(Path(__file__)),
        "initial_free_bytes": shutil.disk_usage(metadata).free,
        "clock_before": snapshot(args.cpu),
        "snapshot_scope": "per-arm before and after the complete wrapper, including the 100 ms baseline",
        "release_eligible": False,
    })
    original_attempt = d1_run.attempt

    def observe_attempt(build_dir, out, role, size, count, warmup, rate, cpu):
        if shutil.disk_usage(metadata).free < d1_run.RESERVE:
            raise OSError("entire series stopped below the 64 MiB free-space guard")
        before = snapshot(cpu)
        try:
            return original_attempt(build_dir, out, role, size, count, warmup, rate, cpu)
        finally:
            after = snapshot(cpu)
            d1_run.write(out / "cpu-envelope.json", {"cpu": cpu, "before": before, "after": after})

    d1_run.attempt = observe_attempt
    try:
        d1_run.run(argparse.Namespace(build=build, output=arm_output, cpu=args.cpu))
    finally:
        d1_run.attempt = original_attempt
        d1_run.write(metadata / "protocol-end.json", {
            "protocol_sha256": d1_run.sha(stamp),
            "clock_after": snapshot(args.cpu),
            "final_free_bytes": shutil.disk_usage(metadata).free,
            "completed": (arm_output / "completed.json").is_file(),
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cpu", type=int, required=True)
    run(parser.parse_args())

"""Restore the six omitted BAAB controls without modifying §191's original results."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time


PROFILES = ((128, "util_50"), (4096, "inflight_1"), (4096, "util_80"))
PERCENT = {"inflight_1": 0, "util_50": 50, "util_80": 80}
KINDS = ("placement", "observer")


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, indent=2, allow_nan=False)
        out.write("\n")


def configurations(kind, cpu, other):
    if kind == "placement":
        return (cpu, False), (other, False)
    if kind == "observer":
        return (cpu, False), (cpu, True)
    raise ValueError(f"unknown kind {kind}")


def schedule(original):
    protocol = read(original / "protocol.json")
    cpu, other = protocol["cpu"], protocol["other_cpu"]
    cells = original / "local-d1-repeat/primary"
    design = []
    for size, name in PROFILES:
        key = f"{size}-{name}"
        prior = read(cells / key / "pairs.json")
        rate = prior["saturation_ops_per_sec"] * PERCENT[name] // 100
        for kind in KINDS:
            a, b = configurations(kind, cpu, other)
            for i, (target, observed) in enumerate((b, a, a, b), 1):
                design.append(dict(path=f"{key}/{kind}/{i}", kind=kind, size=size, rate=rate,
                                   cpu=target, sampled=observed))
    return design


def run(args):
    import os
    import shutil
    import subprocess
    from types import SimpleNamespace
    import d1_observe
    import d1_run

    old = args.original.resolve(strict=True)
    output = args.output.resolve()
    previous = read(old / "protocol.json")
    cpu, other, observer = (previous[k] for k in ("cpu", "other_cpu", "observer_cpu"))
    if set((cpu, other, observer)) - os.sched_getaffinity(0) or len({cpu, other, observer}) != 3:
        raise ValueError("the original three distinct vCPUs must be available")
    build = old / "build"
    manifest = build / "build.json"
    if sha(manifest) != previous["previous_build_manifest_sha256"]:
        raise ValueError("original build manifest mismatch")
    if any(sha(build / role) != expected["sha256"]
           for role, expected in read(manifest)["binaries"].items()):
        raise ValueError("original binary mismatch")
    design = schedule(old)
    output.mkdir(parents=True, exist_ok=False)
    design_path = output / "design.json"
    write(design_path, design)
    prior_design = old / "controls/design.json"
    stamp = output / "protocol.json"
    write(stamp, dict(
        schema_version=1, scope="local_diagnostic_staggered_complement", release_eligible=False,
        sequence="BAAB", original_sequence="ABBA", design_sha256=sha(design_path),
        source_sha256=sha(Path(__file__)), observer_source_sha256=sha(Path(d1_observe.__file__)),
        build_receipt_sha256=sha(manifest), original_protocol_sha256=sha(old / "protocol.json"),
        original_end_sha256=sha(old / "protocol-end.json"), original_design_sha256=sha(prior_design),
        original_plan_sha256=sha(old / "local-d1-repeat/plan.json"),
        current_machine_id_sha256=sha(Path("/etc/machine-id")),
        current_boot_id_sha256=sha(Path("/proc/sys/kernel/random/boot_id")),
        frozen_rate_source="original six-cell D1 receipts; no new calibration",
        start_unix_ns=time.time_ns(), environment=d1_observe.probe([cpu, other, observer]),
        command=sys.argv, scheduler_scope="complete process wait4; partial thread samples",
    ))
    successful = 0
    original_subprocess = d1_run.subprocess
    try:
        for arm in design:
            if shutil.disk_usage(output).free < d1_run.RESERVE:
                raise ValueError("free-space floor reached before arm")
            dest = output / "controls" / arm["path"]
            row = {}

            def observe(command, env, stdout, stderr, timeout):
                return d1_observe.observed_run(command, env, stdout, stderr, timeout,
                                              result=row, sample=arm["sampled"])

            previous_affinity = os.sched_getaffinity(0)
            os.sched_setaffinity(0, {observer})
            d1_run.subprocess = SimpleNamespace(run=observe, STDOUT=subprocess.STDOUT)
            try:
                d1_run.attempt(build, dest, "b74", arm["size"], d1_run.SAMPLES,
                               d1_run.WARMUP, arm["rate"], arm["cpu"])
                successful += 1
            finally:
                d1_run.subprocess = original_subprocess
                os.sched_setaffinity(0, previous_affinity)
                if dest.is_dir():
                    write(dest / "scheduler.json", row)
            print(f"{arm['path']} completed", flush=True)
    finally:
        write(output / "finished.json", dict(
            protocol_sha256=sha(stamp), completed=successful, end_unix_ns=time.time_ns(),
            final_free_bytes=shutil.disk_usage(output).free, release_eligible=False,
        ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("output", type=Path, nargs="?")
    args = parser.parse_args()
    if args.output is None:
        print(json.dumps(schedule(args.original), indent=2))
    else:
        run(args)


if __name__ == "__main__":
    main()

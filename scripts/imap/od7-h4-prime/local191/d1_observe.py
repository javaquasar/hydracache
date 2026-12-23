"""Observe frozen embedded D1 runs locally, with process and optional task counters."""
import argparse
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace


HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "local190"))
import d1_repeat
import d1_run

SAMPLE_MS = 2


def optional_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def task_snapshot(pid):
    stamp = time.monotonic_ns()
    rows = []
    for path in sorted(Path(f"/proc/{pid}/task").glob("[0-9]*")):
        name = optional_text(path / "comm")
        timing = optional_text(path / "schedstat")
        status = optional_text(path / "status")
        if name is None or timing is None or status is None:
            continue
        keys = ("voluntary_ctxt_switches", "nonvoluntary_ctxt_switches", "Cpus_allowed_list")
        fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
        if all(key in fields for key in keys):
            rows.append(dict(tid=int(path.name), comm=name, schedstat=list(map(int, timing.split())),
                             switches=[int(fields[key]) for key in keys[:2]], affinity=fields[keys[2]].strip()))
    return dict(monotonic_ns=stamp, tasks=rows)


def observed_run(command, env, stdout, stderr, timeout, *, result, sample):
    start = time.monotonic_ns()
    snapshots = []
    with subprocess.Popen(command, env=env, stdout=stdout, stderr=stderr) as child:
        with_pid = os.pidfd_open(child.pid)
        try:
            poll = select.poll()
            poll.register(with_pid, select.POLLIN)
            expires = start + timeout * 1_000_000_000
            timed_out = False
            while True:
                left_ms = (expires - time.monotonic_ns()) // 1_000_000
                if left_ms <= 0:
                    os.kill(child.pid, signal.SIGKILL)
                    timed_out = True
                    break
                if poll.poll(min(left_ms, SAMPLE_MS) if sample else left_ms):
                    break
                if sample:
                    snapshots.append(task_snapshot(child.pid))
            pid, status, usage = os.wait4(child.pid, 0)
            child.returncode = os.waitstatus_to_exitcode(status)
            result.update(pid=pid, runtime_ns=time.monotonic_ns()-start, voluntary=usage.ru_nvcsw,
                          involuntary=usage.ru_nivcsw, user_ns=round(usage.ru_utime*1e9),
                          system_ns=round(usage.ru_stime*1e9), sampled=sample, task_observations=snapshots,
                          code=child.returncode, timed_out=timed_out)
            if timed_out:
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, child.returncode)
        finally:
            os.close(with_pid)


def cpu_evidence(cpu):
    top = Path(f"/sys/devices/system/cpu/cpu{cpu}")
    return {name: optional_text(top / name) for name in (
        "topology/thread_siblings_list", "topology/core_siblings_list", "topology/physical_package_id",
        "topology/core_id", "cpufreq/scaling_cur_freq", "cpufreq/scaling_governor")}


def probe(cpus):
    return dict(kernel=os.uname().release, available=sorted(os.sched_getaffinity(0)),
                cpus={str(cpu): cpu_evidence(cpu) for cpu in cpus},
                isolated=optional_text("/sys/devices/system/cpu/isolated"),
                nohz_full=optional_text("/sys/devices/system/cpu/nohz_full"),
                sched_schedstats=optional_text("/proc/sys/kernel/sched_schedstats"),
                schedstat=optional_text("/proc/self/schedstat"), perf=shutil.which("perf"),
                perf_event_paranoid=optional_text("/proc/sys/kernel/perf_event_paranoid"),
                release_eligible=False)


def controls(build, main, directory, cpu, other, attempt):
    schedule = []
    for size in d1_run.SIZES:
        for label, percent in d1_run.LOADS.items():
            name = f"{size}-{label}"
            receipt = d1_run.read(main / "primary" / name / "pairs.json")
            rate = receipt["saturation_ops_per_sec"] * percent // 100
            for kind, sequence in (
                ("placement", [(cpu, False), (other, False), (other, False), (cpu, False)]),
                ("observer", [(cpu, False), (cpu, True), (cpu, True), (cpu, False)]),
            ):
                if (size == 4096) ^ (label == "util_50"):
                    sequence.reverse()
                for run, (target, observed) in enumerate(sequence, 1):
                    schedule.append(dict(path=f"{name}/{kind}/{run}", kind=kind, size=size, rate=rate,
                                         cpu=target, sampled=observed))
    directory.mkdir()
    d1_run.write(directory / "design.json", schedule)
    for arm in schedule:
        attempt(build, directory / arm["path"], "b74", arm["size"], d1_run.SAMPLES,
                d1_run.WARMUP, arm["rate"], arm["cpu"], sample=arm["sampled"])


def run(args):
    build = args.build.resolve(strict=True)
    metadata = args.output.resolve()
    arm_output = metadata / "local-d1-repeat"
    if len({args.cpu, args.other_cpu, args.observer_cpu}) != 3:
        raise ValueError("observer and measured vCPUs must be distinct")
    config = probe([args.cpu, args.other_cpu, args.observer_cpu])
    if not {args.cpu, args.other_cpu, args.observer_cpu}.issubset(config["available"]):
        raise ValueError("a requested CPU is outside current affinity")
    metadata.mkdir(parents=True, exist_ok=False)
    stamp = metadata / "protocol.json"
    d1_run.write(stamp, dict(
        schema_version=1, section=191, scope="local_diagnostic",
        method="unchanged D1 runner with wait4 then fixed-rate B74 placement and sample controls",
        argv=sys.argv, cpu=args.cpu, other_cpu=args.other_cpu, observer_cpu=args.observer_cpu,
        previous_build_manifest_sha256=d1_run.sha(build / "build.json"),
        runner_sha256=d1_run.sha(Path(d1_run.__file__)), observer_sha256=d1_run.sha(Path(__file__)),
        initial_free_bytes=shutil.disk_usage(metadata).free, clock_before=d1_repeat.snapshot(args.cpu),
        policy=dict(sample_ms=SAMPLE_MS, target_cpu_control="counterbalanced ABBA or BAAB",
                    observer_control="counterbalanced sample off/on on main measured cpu",
                    scope="wait4 covers full process; transient task snapshots may be partial",
                    comparison="diagnostic; no independent host isolation observed"),
        environment=config, release_eligible=False,
    ))
    original_attempt = d1_run.attempt
    original_subprocess = d1_run.subprocess

    def observe(build_dir, out, role, size, count, warmup, rate, cpu, *, sample=False):
        if shutil.disk_usage(metadata).free < d1_run.RESERVE:
            raise OSError("entire series stopped below the 64 MiB free-space guard")
        before = d1_repeat.snapshot(cpu)
        counters = {}

        def runner(command, env, stdout, stderr, timeout):
            return observed_run(command, env, stdout, stderr, timeout,
                                result=counters, sample=sample)

        affinity = os.sched_getaffinity(0)
        os.sched_setaffinity(0, {args.observer_cpu})
        d1_run.subprocess = SimpleNamespace(run=runner, STDOUT=subprocess.STDOUT)
        try:
            return original_attempt(build_dir, out, role, size, count, warmup, rate, cpu)
        finally:
            d1_run.subprocess = original_subprocess
            os.sched_setaffinity(0, affinity)
            if out.is_dir():
                d1_run.write(out / "scheduler.json", counters)
                d1_run.write(out / "cpu-envelope.json", dict(cpu=cpu, before=before,
                                                            after=d1_repeat.snapshot(cpu)))

    d1_run.attempt = observe
    try:
        d1_run.run(argparse.Namespace(build=build, output=arm_output, cpu=args.cpu))
        controls(build, arm_output, metadata / "controls", args.cpu, args.other_cpu, observe)
    finally:
        d1_run.attempt = original_attempt
        d1_run.write(metadata / "protocol-end.json", dict(
            protocol_sha256=d1_run.sha(stamp), clock_after=d1_repeat.snapshot(args.cpu),
            final_free_bytes=shutil.disk_usage(metadata).free,
            completed=(arm_output / "completed.json").is_file(),
            control_receipts=len(list((metadata / "controls").rglob("receipt.json"))),
        ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--build", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--cpu", type=int, default=7)
    parser.add_argument("--other-cpu", type=int, default=6)
    parser.add_argument("--observer-cpu", type=int, default=5)
    args = parser.parse_args()
    if args.probe:
        print(json.dumps(probe([args.cpu, args.other_cpu, args.observer_cpu]), indent=2))
    elif not args.build or not args.output:
        parser.error("--build and --output are required for an experiment")
    else:
        run(args)


if __name__ == "__main__":
    main()

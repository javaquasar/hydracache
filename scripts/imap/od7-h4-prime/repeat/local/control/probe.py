"""Run the two registered §163 off/off observer cases on Linux loopback."""
import os
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run as runner


PERIOD = 100_000_000
CLOCK = time.monotonic_ns
EXERCISE = runner.exercise
PLACE = runner.place


def counters(path):
    item = (path / "stat").read_text().rsplit(")", 1)[1].split()
    return dict(start_ticks=int(item[19]), user_ticks=int(item[11]),
                system_ticks=int(item[12]), cpu=int(item[36]))


def snapshot(pid, start):
    proc = Path("/proc") / str(pid)
    out = dict(pid=pid, begin_ns=CLOCK(), tasks=[], missing=[])
    try:
        p = counters(proc)
        runner.check(p["start_ticks"] == start, "process changed")
        out["process"] = p
        for path in sorted((proc / "task").iterdir()):
            tid = int(path.name)
            try:
                first = counters(path)
                cpu, wait, count = map(int, (path / "schedstat").read_text().split())
                if first["start_ticks"] != counters(path)["start_ticks"]:
                    out["missing"].append(tid)
                    continue
                out["tasks"].append(dict(tid=tid, runtime_ns=cpu, delay_ns=wait,
                                         intervals=count, **first))
            except (FileNotFoundError, ProcessLookupError):
                out["missing"].append(tid)
        runner.check(counters(proc)["start_ticks"] == start, "process changed during sample")
    except (FileNotFoundError, ProcessLookupError):
        out["ended"] = True
    out["end_ns"] = CLOCK()
    return out


def sample(roster, record, stop):
    try:
        os.sched_setaffinity(0, {0})
        base = time.thread_time_ns()
        record.update(tid=threading.get_native_id(), affinity=sorted(os.sched_getaffinity(0)))
        runner.check(record["affinity"] == [0], "observer CPU")
        target = CLOCK()
        while not stop.is_set():
            row = dict(target_ns=target, begin_ns=CLOCK())
            row["processes"] = [snapshot(pid, first) for pid, first in roster]
            row["cpu_ticks"] = {fields[0]: list(map(int, fields[1:]))
                                for fields in (line.split() for line in Path("/proc/stat").read_text().splitlines())
                                if fields[0].startswith("cpu")}
            row["pressure_us"] = {line.split()[0]: int(line.split("total=")[1])
                                  for line in Path("/proc/pressure/cpu").read_text().splitlines()}
            row.update(end_ns=CLOCK(), observer_ns=time.thread_time_ns()-base)
            record["samples"].append(row)
            target += PERIOD
            while target < row["end_ns"]:
                target += PERIOD
                record["skipped"] += 1
            if stop.wait(max(0, target-CLOCK())/1e9):
                break
        record["thread_cpu_ns"] = time.thread_time_ns()-base
    except Exception as exc:
        record["error"] = repr(exc)


def exercise(work, d, build, args, cfg, out):
    runner.check(args.tag in ("v02-probe-forward", "v03-probe-reverse") and
                 args.family == "buffer" and args.mask == "off" and args.shape == "full"
                 and args.mode == "legacy" and not args.barrier, "probe not registered")
    stop = threading.Event()
    observer = None
    record = dict(period_ns=PERIOD, clock="CLOCK_MONOTONIC", samples=[], skipped=0,
                  hz=os.sysconf("SC_CLK_TCK"), probe_sha256=runner.sha(Path(__file__)))
    out["probe_sha256"] = record["probe_sha256"]

    def place(request, ready, pid, binary, server, earlier, expected):
        nonlocal observer
        if earlier is not None:
            stop.set()
        checked = PLACE(request, ready, pid, binary, server, earlier, expected)
        if earlier is None:
            pids = [pid, *(r["pid"] for r in checked)]
            roster = [(p, counters(Path("/proc") / str(p))["start_ticks"]) for p in pids]
            record.update(roster=roster, grid=checked)
            observer = threading.Thread(target=sample, args=(roster, record, stop), daemon=True)
            observer.start()
        return checked

    runner.place = place
    try:
        EXERCISE(work, d, build, args, cfg, out)
    finally:
        runner.place = PLACE
        stop.set()
        if observer:
            observer.join()
        runner.put(work / "control/scheduler-163.json", record)
    runner.check("error" not in record and len(record["samples"]) >= 2, "observer failed")


if __name__ == "__main__":
    runner.exercise = exercise
    sys.exit(runner.main())

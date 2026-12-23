"""Read a single Linux procfs snapshot at a C1 block boundary."""
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid


class SnapshotError(ValueError):
    """The snapshot does not contain a stable process and task roster."""


def counter(text):
    if not text.isascii() or not text.isdigit():
        raise SnapshotError(f"invalid Linux counter {text!r}")
    return int(text)


def cpu_list(text):
    cpus = []
    for entry in text.split(","):
        first, separator, last = entry.partition("-")
        lo = counter(first)
        hi = counter(last) if separator else lo
        if hi < lo or (cpus and lo <= cpus[-1]):
            raise SnapshotError("invalid or overlapping CPU range")
        cpus.extend(range(lo, hi + 1))
    return cpus


def task_stat(path, expected_pid):
    # The comm field can contain spaces, newlines and parentheses.
    prefix, end, suffix = path.read_text(encoding="utf-8", errors="replace").rpartition(")")
    pid, sep, name = prefix.partition(" (")
    fields = suffix.split()
    if not end or not sep or counter(pid) != expected_pid or len(fields) <= 19:
        raise SnapshotError(f"invalid stat for PID/TID {expected_pid}")
    if fields[0] in ("X", "x", "Z"):
        raise SnapshotError(f"inactive PID/TID {expected_pid}")
    # Linux stat fields 14 (utime), 15 (stime), and 22 (starttime).
    return dict(name=name, user_ticks=counter(fields[11]), system_ticks=counter(fields[12]),
                start_ticks=counter(fields[19]))


def task_status(path, pid, tid):
    required = {"Tgid", "Pid", "Cpus_allowed_list"}
    switches = ("voluntary_ctxt_switches", "nonvoluntary_ctxt_switches")
    values = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        field, sep, value = line.partition(":")
        if sep and (field in required or field in switches):
            if field in values:
                raise SnapshotError(f"duplicate status field {field} for TID {tid}")
            values[field] = value.strip()
    if (required - values.keys() or counter(values["Tgid"]) != pid or
            counter(values["Pid"]) != tid):
        raise SnapshotError(f"status identity or CPU mask for PID {pid} TID {tid}")
    return dict(allowed_cpus=cpu_list(values["Cpus_allowed_list"]),
                **{field: counter(values[field]) if field in values else None
                   for field in switches})


def optional_text(path):
    try:
        return path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None


def scheduler_counters(path):
    text = optional_text(path)
    if text is None:
        runtime = wait = turns = None
    else:
        fields = text.split()
        if len(fields) != 3:
            raise SnapshotError("expected three schedstat counters")
        runtime, wait, turns = map(counter, fields)
    return dict(cpu_ns=runtime, runqueue_wait_ns=wait, timeslices=turns)


def boot_identity(root):
    raw = (root / "sys/kernel/random/boot_id").read_bytes()
    value = raw.decode("ascii").strip()
    try:
        canonical = str(uuid.UUID(value))
    except ValueError as error:
        raise SnapshotError("invalid boot identity") from error
    if canonical != value:
        raise SnapshotError("invalid boot identity")
    return hashlib.sha256(raw).hexdigest()


def task_ids(base):
    return sorted(counter(path.name) for path in base.iterdir())


def read_process(root, pid, now):
    started = now()
    process = root / str(pid)
    identity = task_stat(process / "stat", pid)["start_ticks"]
    base = process / "task"
    tids = task_ids(base)
    if pid not in tids:
        raise SnapshotError(f"missing leader task for PID {pid}")
    tasks = []
    for tid in tids:
        begin = now()
        folder = base / str(tid)
        before = task_stat(folder / "stat", tid)
        status = task_status(folder / "status", pid, tid)
        counters = scheduler_counters(folder / "schedstat")
        after = task_stat(folder / "stat", tid)
        if (before["start_ticks"] != after["start_ticks"] or before["name"] != after["name"] or
                (tid == pid and after["start_ticks"] != identity)):
            raise SnapshotError(f"task identity changed for PID {pid} TID {tid}")
        if any(after[k] < before[k] for k in ("user_ticks", "system_ticks")):
            raise SnapshotError(f"CPU ticks regressed for TID {tid}")
        tasks.append(dict(tid=tid, started_ns=begin, finished_ns=now(),
                          **after, **status, **counters))
    if task_ids(base) != tids:
        raise SnapshotError(f"task roster changed for PID {pid}")
    if task_stat(process / "stat", pid)["start_ticks"] != identity:
        raise SnapshotError(f"process identity changed for PID {pid}")
    return dict(pid=pid, start_ticks=identity, started_ns=started, finished_ns=now(), tasks=tasks)


def snapshot(processes, *, proc_root=Path("/proc"), clock=None, ticks_per_second=None,
             namespace_reader=os.readlink):
    """Read the named PIDs once. Missing optional counters are represented by None."""
    pids = list(processes.values())
    if (not pids or any(type(pid) is not int or pid <= 0 for pid in pids) or
            len(set(pids)) != len(pids) or any(type(name) is not str or not name for name in processes)):
        raise SnapshotError("expected distinct positive PIDs and nonempty role names")
    if clock is None:
        def clock():
            return time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    if ticks_per_second is None:
        ticks_per_second = os.sysconf("SC_CLK_TCK")
    if type(ticks_per_second) is not int or ticks_per_second <= 0:
        raise SnapshotError("invalid SC_CLK_TCK")
    started = clock()
    boot = boot_identity(proc_root)
    namespace_file = proc_root / "self/ns/time"
    namespace = namespace_reader(namespace_file)
    if not re.fullmatch(r"time:\[[1-9][0-9]*\]", namespace):
        raise SnapshotError("invalid monotonic clock namespace")
    control = proc_root / "sys/kernel/sched_schedstats"
    configured = optional_text(control)
    if configured not in (None, "0", "1"):
        raise SnapshotError("invalid sched_schedstats control value")
    try:
        samples = {name: read_process(proc_root, pid, clock) for name, pid in processes.items()}
    except FileNotFoundError as error:
        raise SnapshotError("required process or task entry disappeared") from error
    if (boot_identity(proc_root) != boot or optional_text(control) != configured or
            namespace_reader(namespace_file) != namespace):
        raise SnapshotError("boot, clock namespace or scheduler configuration changed during snapshot")
    return dict(schema_version=1, clock="CLOCK_MONOTONIC", boot_sha256=boot,
                time_namespace=namespace,
                started_ns=started, finished_ns=clock(), ticks_per_second=ticks_per_second,
                sched_schedstats=int(configured) if configured is not None else None,
                processes=samples)


if __name__ == "__main__":
    print(json.dumps(snapshot({"self": os.getpid()}), indent=2))

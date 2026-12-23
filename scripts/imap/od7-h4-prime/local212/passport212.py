"""§212. Offline checks for a single-host model. No daemon, probe or benchmark."""
from __future__ import annotations

import hashlib
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys

RESERVE = 64 * 1024**2
COUNT, SIZE = 10_000, 4096
ROLES = ("generator", "grid0", "grid1", "grid2", "background", "d1", "r8")
R11 = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def encode(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def pin(x):
    return hashlib.sha256(encode(x)).hexdigest()


def number(x, low=0):
    return type(x) is int and low <= x < (1 << 64)


def valid_hash(x):
    return isinstance(x, str) and re.fullmatch("[0-9a-f]{64}", x) and int(x, 16)


def snapshot():
    """Read-only inventory. Affinity is no evidence of exclusivity."""
    allowed = sorted(os.sched_getaffinity(0))
    def info(p):
        try:
            return Path(p).read_text().strip()
        except OSError:
            return None

    def identity(p):
        try:
            return hashlib.sha256(Path(p).read_bytes()).hexdigest()
        except OSError:
            return None

    group = info("/proc/self/cgroup") or ""
    rel = next((s[3:] for s in group.splitlines() if s.startswith("0::")), None)
    root = Path("/sys/fs/cgroup")
    folder = (root / rel.lstrip("/")).resolve() if rel else None
    if not folder or not folder.is_relative_to(root):
        folder = None
    cpu_root = Path("/sys/devices/system/cpu")
    return dict(kernel=os.uname().release, machine=identity("/etc/machine-id"),
                boot=identity("/proc/sys/kernel/random/boot_id"), affinity=allowed,
                cgroup=pin(group), cpu_max=info(folder/"cpu.max") if folder else None,
                cpuset=info(folder/"cpuset.cpus.effective") if folder else None,
                siblings=[info(cpu_root/f"cpu{i}/topology/thread_siblings_list") for i in allowed],
                clock=info("/sys/devices/system/clocksource/clocksource0/current_clocksource"),
                isolation_verified=False, journal_verified=False, release_eligible=False)


def example(link, start_ns=0, registration=None):
    """Synthesize observations for one *model*, independent of the actual laptop."""
    plan = dict(scope="virtual_only", link=link, machine=pin("machine"), boot=pin("boot"),
                kernel="Linux-model", clock="CLOCK_MONOTONIC", cgroup=pin("exclusive"),
                cpu_max="max 100000", affinity=list(range(9)), cores=list(range(9)),
                roles=dict(zip(ROLES, (0, 1, 2, 3, 4, 7, 8))), map_sha256=R11, leader=2,
                member_generation=[1, 1, 1], pids=[101, 102, 103],
                journal=dict(device="8:1", fs="ext4", mount=pin("mount"), directory=pin("dir")),
                journal_start_ns=start_ns, release_eligible=False)
    if registration is not None:
        plan.update(machine=registration["machine_id_sha256"], boot=registration["boot_id_sha256"],
                    pids=[m["pid"] for m in registration["roster"]],
                    map_sha256=registration["r11"]["owners_sha256"],
                    registration_sha256=registration["registration_sha256"],
                    executable_sha256=registration["executable_sha256"],
                    member_generation=[m["generation"] for m in registration["roster"]])
    rows = [[i, i*SIZE, SIZE, True, 100+i%100] for i in range(COUNT)]
    end = start_ns + sum(r[4] for r in rows)
    receipt = dict(plan_sha256=pin(plan), before=deepcopy(plan), after=deepcopy(plan),
                   isolated=True, no_migration=True, background_interference=False,
                   free_before=RESERVE+COUNT*SIZE, free_after=RESERVE, cleaned=True,
                   samples=rows, start_ns=start_ns, end_ns=end, p99_ns=198,
                   results_free=[RESERVE, RESERVE], rows_sha256=pin(rows))
    return plan, receipt


def verify(plan, receipt, expected_pin, expected_link):
    check(valid_hash(expected_link) and plan["link"] == expected_link and
          plan["scope"] == "virtual_only" and plan["release_eligible"] is False,
          "source or scope")
    check(expected_pin == pin(plan) == receipt["plan_sha256"], "plan pin")
    check(all(encode(receipt[k]) == encode(plan) for k in ("before", "after")),
          "missing or changed observation")
    check(all(valid_hash(plan[k]) for k in ("boot", "machine", "cgroup")) and
          plan["kernel"] == "Linux-model" and plan["cpu_max"] == "max 100000" and
          plan["clock"] == "CLOCK_MONOTONIC", "Linux identity or clock")
    roles, cpus, cores = plan["roles"], plan["affinity"], plan["cores"]
    check(set(roles) == set(ROLES) and len(cpus) == len(set(cpus)) == len(cores)
          and all(number(i) for i in [*cpus, *cores, *roles.values()])
          and set(roles.values()) <= set(cpus)
          and len({cores[cpus.index(cpu)] for cpu in roles.values()}) == len(ROLES),
          "role or SMT collision")
    check(receipt["isolated"] is True and receipt["no_migration"] is True and
          receipt["background_interference"] is False, "CPU isolation")
    check(plan["map_sha256"] == R11 and type(plan["leader"]) is int and plan["leader"] == 2
          and len(plan["pids"]) == len(set(plan["pids"])) == 3
          and len(plan["member_generation"]) == 3
          and all(number(i, 1) for i in plan["pids"] + plan["member_generation"]),
          "trio, generation or map")
    volume = plan["journal"]
    check(volume["fs"] == "ext4" and re.fullmatch(r"[0-9]+:[0-9]+", volume["device"])
          and all(valid_hash(volume[k]) for k in ("mount", "directory")), "journal volume")
    check(number(receipt["free_before"], RESERVE + COUNT * SIZE)
          and number(receipt["free_after"], RESERVE) and len(receipt["results_free"]) == 2
          and all(number(i, RESERVE) for i in receipt["results_free"])
          and receipt["cleaned"] is True, "reserve or cleanup")
    rows = receipt["samples"]
    check(len(rows) == COUNT and pin(rows) == receipt["rows_sha256"], "journal coverage")
    timings = []
    for i, row in enumerate(rows):
        check(len(row) == 5 and all(number(v) for v in row[:3])
              and row[:3] == [i, i*SIZE, SIZE] and row[3] is True and number(row[4], 1),
              "journal order, write, sync_data or duration")
        timings.append(row[4])
    check(number(receipt["start_ns"]) and number(plan["journal_start_ns"])
          and plan["journal_start_ns"] == receipt["start_ns"] and number(receipt["end_ns"])
          and receipt["end_ns"] - receipt["start_ns"] >= sum(timings), "journal clocks")
    p99 = sorted(timings)[9899]
    check(number(receipt["p99_ns"]) and receipt["p99_ns"] == p99, "journal rank")
    return dict(plan_sha256=expected_pin, rows_sha256=pin(rows), samples=COUNT,
                journal_bytes=SIZE*COUNT, minimum_before_bytes=RESERVE+SIZE*COUNT,
                model_p99_ns=p99, end_ns=receipt["end_ns"], release_eligible=False)


if __name__ == "__main__":
    if sys.argv[1:] != ["--inventory"] or sys.platform != "linux":
        raise SystemExit("use --inventory on Linux for a read-only snapshot")
    print(json.dumps(snapshot(), indent=2))

"""Reconstruct local issue, SDK starts and queue depth without treating a smoke run as A/A."""
import argparse
import hashlib
import json
from collections import Counter
from fractions import Fraction
from pathlib import Path

from comparison import CAP4, ORIGINAL, RATE, WARMUP, check_plan, need, streaks, write_csv


def read(path):
    return json.loads(path.read_bytes())


def tally(values):
    return sum(a > b for a, b in zip(values, values[1:]))


def audit(plan, receipt, rate, version, name, phase):
    attempts = sorted(receipt["phase"]["attempts"], key=lambda a: a["id"])
    slots = plan["slots"]
    dep = receipt["dispatch"]
    released, reaped = dep["releases"], dep["reaps"]
    n = len(attempts)
    need(receipt["diagnostic_only"] is True and receipt["qualification"] is False, "scope")
    need(0 < n <= len(slots) == receipt["phase"]["planned"], "volume")
    need([a["id"] for a in attempts] == [r["id"] for r in released] == list(range(n)), "ID")
    admitted = [a for a in attempts if a["permit_ns"] is not None]
    m = len(admitted)
    need(sorted(r["id"] for r in reaped) == list(range(m)), "undrained or duplicate")
    def start(a):
        return a["primary"]["start_ns"]

    def reply(a):
        return a["primary"]["reply_ns"]
    if "rate" in receipt:
        need(receipt["rate"] == rate, "wrong local rate")
    complete = receipt["passed"]
    need(receipt["timer"]["error"] is None, "producer error")
    if complete:
        need(m == len(slots) and receipt["phase"]["first_failure_id"] is None, "incomplete")
        need(receipt["timer"]["producer_terminal"] == "completed", "timer")
    else:
        last = attempts[-1]
        need(m == n - 1 and last["id"] == receipt["phase"]["first_failure_id"] == m, "first failure")
        need(last["issue"] == {"kind": "in_flight_limit", "limit": 1024} and
             last["permit_ns"] is None and start(last) is None and reply(last) is None, "unknown stop")
        need(m - sum(r["sequence"] < released[-1]["sequence"] for r in reaped) == 1024, "stop depth")
    for a in attempts:
        i = a["id"]
        need(a["scheduled_ns"] == round(Fraction.from_float(i / rate) * 10**9), f"deadline {i}")
        if i >= m:
            continue
        slot = slots[i]
        key = plan["keys"][slot["partitions"][0]][0]
        need(a["issue"] is None and a["primary"]["issue"] is None and a["restore"] is None, f"SDK issue {i}")
        need(a["owner_slot"] == slot["owner"] == a["endpoint_slot"] == slot["endpoint"], f"route {i}")
        need(a["read_key_sha256"] == hashlib.sha256(key.encode()).hexdigest(), f"key {i}")
        need(a["observed_value_sha256"] == "005b6774edce2ecfaa4cf78bf8090daa36cbca5d10b70bd28b855952c10a5698",
             f"value {i}")
        clocks = [a[k] for k in ("scheduled_ns", "released_ns", "permit_ns", "worker_start_ns", "key_ready_ns")]
        clocks.extend((start(a), reply(a), a["done_ns"]))
        need(all(type(v) is int and v >= 0 for v in clocks) and clocks == sorted(clocks), f"clocks {i}")

    labels = dict(run=version, variant=name, phase=phase)
    last_release = attempts[-1]["released_ns"]
    windows = []
    for t in [*range(500_000_000, last_release, 500_000_000), last_release]:
        active = Counter(a["owner_slot"] for a in admitted if start(a) < t < reply(a))
        windows.append(dict(**labels, t_ns=t, f0=active[0], f1=active[1], l2=active[2], total=sum(active.values())))
    starts = [start(a) for a in admitted]
    chronological = sorted(admitted, key=lambda a: (start(a), a["id"]))
    rank = {a["id"]: i for i, a in enumerate(chronological)}
    observed = [slots[a["id"]] for a in chronological]
    sdk_positions = list(streaks(observed))
    owner_drops = [tally([start(a) for a in admitted if a["owner_slot"] == o]) for o in range(3)]
    def deep(seq):
        return sum(pos >= 5 and s["owner"] != 2 for pos, s in zip(streaks(seq), seq))
    exceptions = [dict(**labels, ordinal=i, sdk_rank=rank[i], owner=slots[i]["owner"],
                       start_ns=starts[i], sdk_position=sdk_positions[rank[i]])
                  for i in range(m) if rank[i] != i]
    where = next((i for i in range(1, m) if starts[i] <= starts[i-1]), None)
    stats = dict(**labels, rate=rate, passed=complete, planned=len(slots), issued=n, admitted=m,
                 completed=m, first_failed_id=receipt["phase"]["first_failure_id"],
                 peak_active=receipt["phase"]["peak_active"], at_last_release=windows[-1]["total"],
                 release_drops=tally([a["released_ns"] for a in attempts]),
                 permit_drops=tally([a["permit_ns"] for a in admitted]),
                 sdk_adjacent_drops=tally(starts), sdk_excess_ties=m-len(set(starts)),
                 sdk_rank_changed=len(exceptions), first_nonincreasing_id=where,
                 drops_f0=owner_drops[0], drops_f1=owner_drops[1], drops_l2=owner_drops[2],
                 planned_deep_in_admitted=deep(slots[:m]), sdk_deep=deep(observed))
    return stats, windows, exceptions


def analyze(folder, evidence, out, run_id, speed):
    rate = RATE / (4 if speed == "quarter" else 1)
    results, windows, exceptions = [], [], []
    config = evidence / "loopback-config.json"
    if config.exists():
        spec = read(config)
        need(spec["rate_mode"] == speed and spec["rate"] == rate and spec["profile"] in ("original", "cap4"), "profile")
        need((evidence / f"loopback-{spec['profile']}-warmup.json").is_file(), "missing warmup")
        if read(evidence / "loopback.json")["complete"]:
            need((evidence / f"loopback-{spec['profile']}-measurement.json").is_file(), "missing measurement")
    for name in ("original", "cap4"):
        for phase in ("warmup", "measurement"):
            p = evidence / f"loopback-{name}-{phase}.json"
            if not p.exists():
                continue
            if config.exists():
                need(spec["profile"] == name, "unexpected profile")
            receipt = read(p)
            filename, checksum = (("warmup", WARMUP) if phase == "warmup" else
                                  ("plan-" + name, ORIGINAL if name == "original" else CAP4))
            plan = check_plan(folder / (filename + ".json"), checksum)
            need(receipt["plan_sha256"] == checksum, "phase identity")
            row, samples, errors = audit(plan, receipt, rate, run_id, name, phase)
            results.append(row)
            windows.extend(samples)
            exceptions.extend(errors)
    need(results, "empty local export")
    out.mkdir()
    write_csv(out / "phases.csv", results)
    write_csv(out / "queue.csv", windows)
    if exceptions:
        write_csv(out / "reordered.csv", exceptions)
    for row in results:
        print(row)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for key in ("plans", "evidence", "out"):
        cli.add_argument(key, type=Path)
    cli.add_argument("run_id")
    cli.add_argument("speed", choices=("full", "quarter"))
    opts = cli.parse_args()
    analyze(opts.plans, opts.evidence, opts.out, opts.run_id, opts.speed)

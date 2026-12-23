"""Offline design and receipt checks for the proposed fixed-work control. Never runs it."""
import json
from pathlib import Path
from statistics import median

SIZES = (0, 10_000_000, 20_000_000)
ORDER = ("ABBA", "BAAB")
CPU = 2
LIMIT_PCT = 2


def design():
    records = []
    for repeat, seq in enumerate(ORDER, 1):
        for size in (SIZES if repeat == 1 else SIZES[::-1]):
            for mode in seq:
                records.append(dict(index=len(records)+1, repeat=repeat, iterations=size, arm=mode))
    return dict(schema_version=1, status="proposal_only", authorized=False, cpu=CPU, workers=1,
                imap=False, release_eligible=False, events=["instructions", "cycles"],
                scope="user", required_running_fraction=1, min_enabled_to_work_cpu=0.98, tolerance_pct=LIMIT_PCT,
                arms={"A": "no event group", "B": "grouped per-thread events"}, rows=records)


def check(flag, why):
    if not flag:
        raise ValueError(why)


def positive(x):
    return type(x) is int and x > 0


def assess(rows, expected, binary):
    """Check normalized records from a future collector or an in-memory model."""
    plan = design()["rows"]
    check(len(rows) == len(plan) and len(expected) == 3 and set(expected) == set(SIZES), "incomplete design")
    check(all(type(v) is int and 0 <= v < 2**64 for v in expected.values()), "bad reference")
    check(isinstance(binary, str) and len(binary) == 64 and
          all(c in "0123456789abcdef" for c in binary), "bad build ID")
    for item, ref in zip(rows, plan, strict=True):
        check(all(item[k] == v and type(item[k]) is type(v) for k, v in ref.items()), "schedule")
        check(item["cpu_mask"] == [CPU] and item["binary_sha256"] == binary, "placement or build")
        check(type(item["result"]) is int and item["result"] == expected[item["iterations"]], "fixed work")
        check(positive(item["cpu_ns"]) and positive(item["wall_ns"]), "missing interval")
        start, stop = item["work_start_ns"], item["work_finish_ns"]
        check(positive(start) and positive(stop) and start < stop and stop-start <= item["wall_ns"]
              and positive(item["work_cpu_ns"]) and item["work_cpu_ns"] <= item["cpu_ns"], "work fences")
        if item["arm"] == "A":
            check(item["group"] is None, "control contamination")
            continue
        ev = item["group"]
        check(isinstance(ev, dict) and ev.get("scope") == "user", "missing or mixed scope")
        check(all(positive(ev.get(k)) for k in ("enabled_ns", "running_ns", "instructions", "cycles")),
              "unusable counter")
        check(ev["enabled_ns"] == ev["running_ns"], "multiplexing")
        check(positive(ev["enable_ack_ns"]) and positive(ev["disable_request_ns"])
              and ev["enable_ack_ns"] <= start < stop <= ev["disable_request_ns"]
              and ev["disable_request_ns"]-ev["enable_ack_ns"] <= item["wall_ns"], "group fences")
        check(100*ev["enabled_ns"] >= 98*item["work_cpu_ns"], "insufficient coverage")
    contrasts = []
    for repeat in (1, 2):
        def sample(size, arm, name):
            chosen = [r for r in rows if r["repeat"] == repeat and r["iterations"] == size and r["arm"] == arm]
            return median((r["group"] if name in ("instructions", "cycles") else r)[name] for r in chosen)

        zero, one, two = [sample(n, "B", "instructions") for n in SIZES]
        check(one > zero and two > one, "no instruction growth")
        baseline, first, second = [sample(n, "B", "cycles") for n in SIZES]
        check(second > first > baseline, "cycles did not advance with work")
        ratio = (two-zero)/(one-zero)
        check(abs(ratio-2) <= 2*LIMIT_PCT/100 + 1e-12, "nonlinear instruction count")
        for size in SIZES[1:]:
            delta = {name: 100*(sample(size, "B", name)/sample(size, "A", name)-1)
                     for name in ("cpu_ns", "wall_ns")}
            contrasts.append(dict(repeat=repeat, iterations=size, ratio=ratio, change_pct=delta))
    return dict(scope="user", within_overhead=all(abs(x) <= LIMIT_PCT + 1e-12 for r in contrasts
                for x in r["change_pct"].values()), contrasts=contrasts, release_eligible=False)


if __name__ == "__main__":
    print(json.dumps(design(), indent=2))

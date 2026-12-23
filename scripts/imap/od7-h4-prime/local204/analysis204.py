"""Offline export of the clock-only series. Durations are ns unless labeled otherwise."""
import csv
from statistics import median
import sys
from pathlib import Path

from control204 import replay, require, put

SIZES = (0, 10_000_000, 20_000_000)
METRICS = ("inner_wall", "inner_cpu", "outer_wall", "outer_cpu")
SNAPS = ("user_us", "system_us", "sched_run_ns", "sched_wait_ns", "sched_slices",
         "voluntary_csw", "involuntary_csw")


def ratio(a, b, baseline=0):
    return (a-baseline)/(b-baseline) if b > baseline else None


def records(rows):
    require(len(rows) == 24, "no estimates for an incomplete series")
    positions = []
    for i, row in enumerate(rows):
        n = row["iterations"]
        values = dict(index=row["index"], half=row["repeat"], iterations=n,
                      gap_before_outer_ns=(row["outer_start_ns"]-rows[i-1]["outer_finish_ns"] if i else None),
                      inner_wall=row["work_finish_ns"]-row["work_start_ns"],
                      inner_cpu=row["work_cpu_finish_ns"]-row["work_cpu_start_ns"],
                      outer_wall=row["outer_finish_ns"]-row["outer_start_ns"],
                      outer_cpu=row["outer_cpu_finish_ns"]-row["outer_cpu_start_ns"])
        values.update({k+"_ns_per_iter": values[k]/n if n else None for k in METRICS})
        values.update({k: row["after"][k]-row["before"][k] for k in SNAPS})
        positions.append(values)
    return positions


def summaries(positions):
    metrics, comparisons = [], []
    for half in (1, 2, "both"):
        subset = [p for p in positions if half == "both" or p["half"] == half]
        for k in METRICS:
            medians = []
            for n in SIZES:
                sample = [p[k] for p in subset if p["iterations"] == n]
                require(len(sample) == (8 if half == "both" else 4), "unbalanced sample")
                m = median(sample)
                medians.append(m)
                metrics.append(dict(half=half, clock=k, iterations=n, count=len(sample), min_ns=min(sample),
                                    median_ns=m, max_ns=max(sample), median_ns_per_iter=m/n if n else None))
            if half != "both":
                zero, one, two = medians
                comparisons.append(dict(half=half, clock=k, zero_ns=zero, n_ns=one, twice_ns=two,
                                        raw=ratio(two, one), corrected=ratio(two, one, zero)))
    return metrics, comparisons


def table(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def export(dest):
    raw = replay()
    rows = records(raw)
    metrics, comparisons = summaries(rows)
    dest.mkdir()
    for name, items in (("positions", rows), ("medians", metrics), ("ratios", comparisons)):
        table(dest/(name+".csv"), items)
    span = raw[-1]["outer_finish_ns"]-raw[0]["outer_start_ns"]
    gaps = [p["gap_before_outer_ns"] for p in rows[1:]]
    measured = sum(p["outer_wall"] for p in rows)
    require(measured+sum(gaps) == span, "span reconstruction")
    put(dest/"totals.json", dict(issued=len(rows), iterations=sum(p["iterations"] for p in rows),
        outer_span_ns=span, outer_measured_ns=measured, interposition_ns=sum(gaps),
        gap_min_ns=min(gaps), gap_max_ns=max(gaps), gap_median_ns=median(gaps),
        wider_snapshot_delta_sums={k: sum(p[k] for p in rows) for k in SNAPS},
        snapshot_positive_positions={k: [p["index"] for p in rows if p[k] > 0] for k in SNAPS},
        release_eligible=False))


if __name__ == "__main__":
    export(Path(sys.argv[1]))
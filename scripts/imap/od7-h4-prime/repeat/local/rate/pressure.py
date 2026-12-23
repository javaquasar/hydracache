"""Descriptive §164 checks on the results of offline.py. Never changes the A/A verdict."""
import argparse
import csv
import json
from itertools import groupby
from pathlib import Path
from statistics import correlation, median


def require(test, message):
    if not test:
        raise ValueError(message)


def ranks(values):
    out = [None] * len(values)
    i = 0
    for _, indices in groupby(sorted(range(len(values)), key=values.__getitem__), key=values.__getitem__):
        items = list(indices)
        for k in items:
            out[k] = i + (len(items) + 1) / 2
        i += len(items)
    return out


def associations(rows):
    # Descriptive only. Repeated blocks from one session are dependent.
    p = ranks([r["p99_ns"] for r in rows])
    return {"n": len(p), **{field: round(correlation(p, ranks([r[field] for r in rows])), 5)
                            for field in ("process_cpu_us_per_get", "peak", "older_count",
                                          "producer_p99_ns", "max_grid_issue_delay_ns")}}


def reduced(pairs, field):
    lhs, rhs = [[b[k][field] for b in pairs] for k in ("full", "half")]
    return dict(n=len(pairs), full=median(lhs), half=median(rhs),
                lower_at_half=sum(x > y for x, y in zip(lhs, rhs, strict=True)),
                higher_at_half=sum(x < y for x, y in zip(lhs, rhs, strict=True)))


def sensitivity(rounds):
    pairs = [block for pair in rounds for block in pair["blocks"]]
    groups = {"common": pairs,
              "entire_blocks": [b for b in pairs if all(b[k]["full_window"] for k in ("full", "half"))],
              "complete_rounds": [b for r in rounds if r["full_pair"] for b in r["blocks"]]}
    groups.update({r["full"] + "_vs_" + r["half"]: r["blocks"] for r in rounds})
    return {name: {metric: reduced(blocks, metric)
                   for metric in ("p99_ns", "max_single_slot", "max_half_second_deficit", "older_count")}
            for name, blocks in groups.items() if blocks}


def summarize(path):
    def load(file):
        return json.loads((path/file).read_bytes())

    def read_rows(file):
        with (path/file).open("r", encoding="utf-8", newline="") as stream:
            return list(csv.DictReader(stream))

    latency = load("latency.json")
    rounds = load("matched.json")
    raw = read_rows("windows.csv")
    windows = {(x["tag"], int(x["block"])): x for x in raw if x["phase"] == "measurement"}
    require(2 * len(windows) == len(raw), "incomplete phase records")
    intervals = {}
    for q in read_rows("queues.csv"):
        key = (q["tag"], int(q["block"]))
        if q["kind"] == "regular" and int(q["end_ns"]) - int(q["begin_ns"]) == 500_000_000:
            intervals.setdefault(key, {}).setdefault(int(q["begin_ns"]), []).append(q)
    blocks = []
    for case in latency:
        for record in case["blocks"]:
            key = (case["tag"], record["block"])
            row = windows.pop(key)
            desc = record["descriptive"]
            n = desc["n"]
            require(n == int(row["successful"]) and not row["missing"], "scope mismatch")
            require(desc["rank"]["reply_from_schedule"] == int(row["rank_total_ns"]), "rank differs")
            phase_ticks = [int(row[role+"_total_ticks"]) for role in ("generator", "f0", "f1", "leader")]
            slices = []
            for t, slots in sorted(intervals[key].items()):
                require([s["slot"] for s in slots] == ["0","1","2"], "incomplete slot set")
                counts = {name: [int(x[name]) for x in slots] for name in
                          ("starts", "replies", "surplus", "pending_end")}
                require(all(s-r == d for s,r,d in zip(counts["starts"], counts["replies"],
                                                      counts["surplus"], strict=True)), "counts differ")
                slices.append(dict(begin_ns=t, net=sum(counts["surplus"]), **counts))
            blocks.append(dict(tag=key[0], rate=case["rate_percent"], block=key[1], arm=record["arm"],
                               n=n, complete=record["complete"], peak=record["peak"],
                               p99_ns=int(row["rank_total_ns"]), older_count=desc["older_count"],
                               empty_p99_ns=desc["empty_p99_ns"], producer_p99_ns=desc["producer_p99_ns"],
                               process_cpu_ticks=phase_ticks,
                               process_cpu_us_per_get=round(10_000 * sum(phase_ticks) / n, 3),
                               max_grid_issue_delay_ns=max(int(row[f"grid{i}_issue_delay_ns"]) for i in range(3)),
                               timer_issue_delay_ns=int(row["timer_issue_delay_ns"]),
                               max_growth=max(slices, key=lambda x:x["net"]),
                               max_recovery=min(slices, key=lambda x:x["net"])))
    require(not windows, "unprocessed windows")
    return dict(blocks=blocks, matched=sensitivity(rounds), qualification=False,
                note="Exploratory Spearman rho with p99 across full measurement blocks only. CPU includes drain. "
                     "Growth and recovery are signed extrema over full regular 500 ms intervals. No causal inference.",
                rho={str(rate):associations([b for b in blocks if b["rate"] == rate and b["complete"]])
                     for rate in (100, 50)})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("offline_output", type=Path)
    folder = cli.parse_args().offline_output
    result = summarize(folder)
    with (folder/"pressure.json").open("x", encoding="utf-8", newline="\n") as f:
        json.dump(result, f, sort_keys=True, indent=2, allow_nan=False)
        f.write("\n")
    print(len(result["blocks"]), "measurement blocks", result["rho"])

"""Audit the order statistics on either side of the admitted p99 cut."""

import argparse
from collections import Counter
import math
from pathlib import Path

import analyse
import campaign as c


def summarise(values):
    rows = sorted(values, key=lambda x: (x[0], x[1], x[2]))
    pos = math.ceil(.99 * len(rows)) - 1
    latency = rows[pos][0]
    def split(row):
        return dict(ns=row[0], block=row[1], id=row[2], slot=row[3], k=row[4])

    def histogram(items):
        return dict(Counter("last" if r[4] is None else str(r[4]) for r in items))

    return dict(n=len(rows), rank=pos+1, p99=split(rows[pos]), before=split(rows[pos-1]), after=split(rows[pos+1]),
                ranks_either_side=[split(rows[j]) for j in (pos-10, pos-5, pos+5, pos+10)],
                ties=sum(row[0] == latency for row in rows), k_all=histogram(rows),
                k_tail=histogram(rows[pos+1:]), tail_size=len(rows)-pos-1)


def report(folder, spec):
    trial = folder / "attempts" / spec["attempt_id"]
    summary = c.read(trial / "analysis.json")
    root = trial / "archive/data"
    seal = c.read(root / "export-receipt.json")
    c.need(c.file_sha(root / "export-receipt.json") == c.read(trial / "archive/verified-transfer.json")["manifest_sha256"]
           and c.read(root / "attempt-receipt.json")["attempt"] == spec, "unbound registration")

    def get(file):
        data = (root / file).read_bytes()
        c.need(c.digest(data) == seal["files"][file]["sha256"], "raw data drift")
        return c.load(data)

    gaps = analyse.placement(get("evidence/plan.json")["slots"])
    population = {arm:{side:[] for side in ("all", "follower_slot_0", "follower_slot_1")} for arm in "AB"}
    for i, arm in enumerate(spec["order"]):
        window = get(f"evidence/block-{i:03}.json")["measurement"]
        for r in window["phase"]["attempts"]:
            slot, j = r["owner_slot"], r["id"]
            point = (r["primary"]["reply_ns"] - r["scheduled_ns"], i, j, slot, gaps[j])
            population[arm]["all"].append(point)
            if slot in (0, 1):
                population[arm][f"follower_slot_{slot}"].append(point)
    results = {}
    for arm, samples in population.items():
        results[arm] = {}
        for side, values in samples.items():
            value = summarise(values)
            actual = summary["comparison"]["p99"][side]["reply_from_schedule"]
            c.need(value["n"] == actual["count_per_arm"] and
                   value["p99"]["ns"] == actual[arm.lower() + "_p99_ns"], "wrong rank")
            results[arm][side] = value
    return dict(attempt_id=spec["attempt_id"], manifest=c.file_sha(root / "export-receipt.json"), arms=results)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("out", type=Path)
    cli.add_argument("--first", type=int, default=0)
    cli.add_argument("--last", type=int, default=19)
    args = cli.parse_args()
    reg = c.read(args.folder/"registration.json")
    c.need(0 <= args.first <= args.last < len(reg["attempts"]), "row interval")
    result = []
    for spec in reg["attempts"][args.first:args.last+1]:
        outcome = report(args.folder, spec)
        result.append(outcome)
        print(outcome["attempt_id"], [v["all"]["p99"]["k"] for v in outcome["arms"].values()], flush=True)
    c.save(args.out, dict(rows=result, registration_sha256=c.file_sha(args.folder/"registration.json")))

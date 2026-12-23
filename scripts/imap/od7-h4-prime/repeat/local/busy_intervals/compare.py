"""Cross-check a replay against a separate pass over the historical archives."""
import argparse
from collections import Counter
import json
from pathlib import Path


def compare(positions, records, independent):
    errors, counts = [], Counter()

    def same(where, what, actual, expected):
        counts[what] += 1
        if actual != expected:
            errors.append(dict(where=where, field=what, actual=actual, expected=expected))

    same("all", "positions", sorted(positions), sorted(independent["archives"]))
    same("all", "blocks", sorted((x["label"], x["index"]) for x in records),
         sorted((label, int(i)) for label, blocks in independent["blocks"].items() for i in blocks))
    for label, case in positions.items():
        same(label, "archive_sha256", case["sha256"], independent["archives"][label]["archive_sha256"])
    for row in records:
        label, number = row["label"], row["index"]
        other = independent["blocks"][label][str(number)]
        key = f"{label}/{number}"
        rank = row["measurement"]["tails"][0]
        for field in ("id", "slot", "latency_ns", "sdk_duration_ns", "max_gap_ns", "interior_replies"):
            same(key, "rank_"+field, rank[field], other["p99"][field])
        for name in ("warmup", "measurement"):
            p, q = row[name], other["phases"][name]
            for field in ("window_end_ns", "elapsed_ns"):
                same(key+"/"+name, field, p[field], q[field])
            a, b = [v["windows"] + ([v["first"]] if name == "measurement" else []) for v in (p, q)]
            same(key+"/"+name, "window_count", len(a), len(b))
            for x, y in zip(a, b, strict=True):
                root = f"{key}/{name}/{x['kind']}/{x['a_ns']}"
                for field in ("kind","a_ns","b_ns"):
                    same(root, field, x[field], y[field])
                for s in range(3):
                    r = x["slots"][s]
                    witness = y["slots"][str(s)]
                    for field in ("starts","replies","idle_ns","one_ns","multi_ns","busy_ns","area_ns",
                                  "top1_ns","top5_ns","removed_replies","adjusted_replies","adjusted_busy_ns",
                                  "adjusted_rate_per_second"):
                        same(root+"/slot"+str(s),field,r[field if field!="adjusted_rate_per_second" else "after_hz"],
                             witness[field])
    return dict(passed=not errors, total=sum(counts.values()), failed=len(errors),
                differences=errors, checks=dict(counts))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("witness", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--negative", action="store_true", help="change one area in memory for rejection control")
    args = parser.parse_args()
    records = json.loads((args.candidate/"intervals.json").read_bytes())
    if args.negative:
        records[0]["measurement"]["first"]["slots"][0]["area_ns"] += 1
    positions = json.loads((args.candidate/"coverage.json").read_bytes())
    result = compare(positions, records, json.loads(args.witness.read_bytes()))
    with args.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(result, f, sort_keys=True, indent=2)
        f.write("\n")
    print(result["total"], "checks,", result["failed"], "differences", result["differences"][:2])
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

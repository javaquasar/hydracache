"""Cross-check directional coverage against all follower IDs and the separate §168 T windows."""
import argparse
from collections import Counter, defaultdict
import csv
import gzip
import json
from pathlib import Path

from common import checked, emit, inputs, need, rank, save, stats


def rows(p):
    with (gzip.open(p, "rt") if p.suffix == ".gz" else p.open()) as f:
        yield from csv.DictReader(f)


def cross(tag, stages, io):
    f = {(r["block"], r["id"], r["slot"]): r for r in rows(stages/(tag+"-follower.csv.gz"))}
    sets = defaultdict(set)
    for row in rows(stages/(tag+"-matches.csv")):
        if row["role"] == "follower":
            sets[row["selection"]].add((row["block"], row["id"], row["slot"]))
    known = json.loads((stages/(tag+".json")).read_bytes())
    raw = json.loads((io/(tag+".json")).read_bytes())
    need(raw["p99_ns"] == known["p99_ns"], "wrong cut")
    seen, groups = set(), defaultdict(Counter)
    for r in rows(io/(tag+".csv.gz")):
        key = r["block"], r["id"], r["slot"]
        dr = r["direction"]
        need((key, dr) not in seen and dr in ("forward", "response"), "direction")
        seen.add((key, dr))
        item = f[key]
        need(item["schedule"] == r["schedule_to_reply_ns"] and
             (int(item["schedule"]) > raw["p99_ns"]) == (key in sets["schedule"]), "schedule tail tie")
        compatible = r["reason"] in ("unique_candidate", "mono_only")
        if compatible:
            need((r["reason"] == "unique_candidate") == raw["tcp"], "stopped TCP")
            need(int(item[dr+"_http_lo"]) <= int(r["http_lo"]) <= int(r["http_hi"]) <=
                 int(item[dr+"_http_hi"]), "not nested in per-epoch H6")
        for group in ["all"]+[s for s in ("owner_wait", "schedule") if key in sets[s]]:
            a = groups[group, dr]
            a["n"] += 1
            for edge in ("lo", "hi"):
                a["http_"+edge] += int(item[dr+"_http_"+edge])
            if not compatible:
                continue
            a["candidates"] += 1
            if int(r["claims"]) != 1:
                continue
            a["exclusive"] += 1
            for m in ("http", "submit_to_epoll", "submit_to_loopback", "loopback_to_epoll",
                      "epoll_to_waker", "waker_to_poll", "positive_poll", "read_to_envelope"):
                for edge in ("lo", "hi"):
                    if r[m+"_"+edge]:
                        a["exclusive_"+m+"_"+edge] += int(r[m+"_"+edge])
            for m in ("submit_to_epoll", "waker_to_poll", "read_to_envelope"):
                a["majority_"+m] += int(2*int(r[m+"_lo"]) > int(r["http_hi"]))
    need(len(seen) == 2*len(f), "lost direction")
    for (group, dr), a in sorted(groups.items()):
        yield dict(run=tag, selection=group, direction=dr, packets=int(raw["tcp"]),
                   **{name: a.get(name) for name in sorted(EXPECTED)})


EXPECTED = ({"n", "candidates", "exclusive", "http_lo", "http_hi",
             "majority_submit_to_epoll", "majority_waker_to_poll", "majority_read_to_envelope"} |
            {"exclusive_"+m+"_"+e for m in ("http", "submit_to_epoll", "submit_to_loopback", "loopback_to_epoll",
             "epoll_to_waker", "waker_to_poll", "positive_poll", "read_to_envelope") for e in ("lo", "hi")})


def compare_t(files):
    pins = json.loads(files["checks.json"].read_bytes())["outputs"]
    need(all(pins[k] == m["sha256"] for k, m in inputs()["T"].items() if k != "checks.json"), "T manifest")
    prefix = defaultdict(dict)
    for row in rows(files["stages.csv"]):
        if row["run"] == "T12" and row["block"] in ("5", "6") and row["cohort"] == "prefix_4059":
            prefix[row["block"], row["slot"]][row["metric"]] = row
    names = ("dispatch_to_done", "begin_to_read_state", "begin_to_request_tx", "request_step_to_response_tx",
             "paired_unattributed", "selected_heartbeat_round", "request_step_lock", "done_to_poll")
    def add(run, block, slot, kind, a, b, values):
        r = dict(run=run, block=block, slot=slot, selection=kind, start_ns=a, end_ns=b)
        for k in names:
            r[k+"_n"], r[k+"_sum_ns"] = values.get(k, (0, None))
        if slot != "2":
            parts = names[2:5]
            n, elapsed = values[names[1]]
            need(all(values[m][0] == n for m in parts) and sum(values[m][1] for m in parts) == elapsed, "T split")
        return r
    for (block, slot), values in sorted(prefix.items()):
        yield add("T12", block, slot, "prefix_4059", None, None,
                  {m: (int(r["present"]), int(r["sum_ns"])) for m, r in values.items() if int(r["present"])})
    occasions = {("T07", "7", "full"): (0, 500, 1000), ("T08", "1", "short"): (200, 300, 700),
                 ("T08", "2", "full"): (3500, 4000, 4500)}
    for r in rows(files["completed.csv"]):
        run, b, s, w = (r[m] for m in ("run", "block", "slot", "kind"))
        if not ((run == "T12" and b == "6" and w in ("ticket_last_half", "ticket_drain")) or
                int(r["a_ns"])/1e6 in occasions.get((run, b, w), ())):
            continue
        yield add(run, b, s, w, r["a_ns"], r["b_ns"],
                  {m: (int(r[m+"_n"]), int(r[m+"_sum_ns"])) for m in names if int(r[m+"_n"])})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("stages", "io", "out"):
        parser.add_argument(key, type=Path)
    opt = parser.parse_args()
    opt.out.mkdir()
    cfg = inputs()
    emit(opt.out/"T-windows.csv", compare_t({k: checked(m) for k, m in cfg["T"].items()}))
    emit(opt.out/"coverage.csv", (z for r in cfg["runs"] for z in cross(r["label"], opt.stages, opt.io)))
    audit = {}
    for meta in cfg["runs"]:
        tag = meta["label"]
        report = json.loads((opt.stages/(tag+".json")).read_bytes())
        io = json.loads((opt.io/(tag+".json")).read_bytes())
        need(report["p99_ns"] == io["p99_ns"], "inconsistent inventory cut")
        audit[tag] = dict(report | io, fixture=meta["fixture"], archive=meta["raw"]["sha256"],
                          ledger=meta["ledger"]["sha256"], links=meta["links"]["sha256"] if meta["links"] else None)
    save(opt.out/"inventory.json", audit)
    print("All application and I/O cuts agree. All compatible I/O intervals nested. T sums verified.")


if __name__ == "__main__":
    main()

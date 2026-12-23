"""Descriptive §167 tables. Keep phases, series and denominators explicit."""
from collections import Counter
import csv
import json
from pathlib import Path
from statistics import median

from flow import HALF, THRESHOLDS, check


def write_csv(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def facet(row):
    return dict(label=row["label"], block=row["index"], series=row["series"], arm=row["arm"],
                complete=row["complete"])


def enrich_ranks(rows):
    # Diagnostic exposure. Count only overlap *inside the same request*, even across issue end.
    for row in rows:
        phase = row["measurement"]
        for op in phase["tails"]:
            for ms in THRESHOLDS:
                shared = sum(max(0, min(op["b_ns"], w["right_ns"])-max(op["a_ns"], w["left_ns"]))
                             for w in phase["pauses"][str(ms)]["intervals"])
                check(shared <= op["sdk_duration_ns"], "coincident time cannot exceed the call")
                op[f"both_{ms}_ns"] = shared


def rank_details(values):
    shares = [p["share1"] for p in values]
    shared = {str(ms):dict(zero=sum(p[f"both_{ms}_ns"] == 0 for p in values),
                           majority=sum(2*p[f"both_{ms}_ns"] >= p["sdk_duration_ns"] for p in values))
              for ms in THRESHOLDS}
    return dict(n=len(values), simultaneous=shared, majority1=sum(v >= .5 for v in shares),
                majority5=sum(v["share5"] >= .5 for v in values),
                median1=median(shares), max1=max(shares), min1=min(shares),
                median5=median(p["share5"] for p in values), max5=max(p["share5"] for p in values),
                min_replies=min(p["interior_replies"] for p in values),
                max_replies=max(p["interior_replies"] for p in values),
                beyond=sum(p["late"] for p in values), drain=sum(p["drained"] for p in values),
                start_late=sum(p["start_after_second"] for p in values))


def count_windows(windows):
    flat = [x for w in windows for x in w["slots"]]
    check(len({w["b_ns"]-w["a_ns"] for w in windows}) == 1, "mixed window lengths")
    result = dict(windows=len(windows), slots=len(flat), categories=dict(Counter(x["mode"] for x in flat)),
                  signed_change={k:sum(x["growth"] for x in flat if x["mode"] == k)
                                 for k in sorted({x["mode"] for x in flat})},
                  all_recover=sum(all(x["growth"] < 0 for x in w["slots"]) for w in windows),
                  growth=sum(x["growth"] > 0 for x in flat), deficit=sum(x["raw_deficit"] for x in flat),
                  all_grow=sum(all(x["growth"] > 0 for x in w["slots"]) for w in windows),
                  followers_alone_grow=sum(w["slots"][2]["growth"] <= 0 and
                                           all(x["growth"] > 0 for x in w["slots"][:2]) for w in windows))
    for k in ("robust1", "robust5", "no_long_5", "no_long_10", "no_long_20"):
        def enough(x):
            if k.startswith("robust"):
                return (x["busy_ns"]-x["top"+k[-1]+"_ns"])*2 >= windows[0]["b_ns"]-windows[0]["a_ns"]
            return x["long"][k.rsplit("_", 1)[1]]["enough"]
        short = sum(x["raw_deficit"] and not enough(x) for x in flat)
        selected = sum(x[k] for x in flat)
        result[k] = dict(below=selected, insufficient=short, remaining=result["deficit"]-short-selected,
                         by_slot=[sum(w["slots"][s][k] for w in windows) for s in range(3)],
                         both_f=sum(all(x[k] for x in w["slots"][:2]) for w in windows),
                         all_slots=sum(all(x[k] for x in w["slots"]) for w in windows))
    return result


def episode_counts(rows, key):
    groups = [r["measurement"]["episodes"][key] for r in rows]
    episodes = [e for g in groups for e in g]
    return dict(runs=len(episodes), windows=sum(x["windows"] for x in episodes),
                runs_by_slot=[sum(e["slot"] == s for e in episodes) for s in range(3)],
                windows_by_slot=[sum(e["windows"] for e in episodes if e["slot"] == s) for s in range(3)],
                blocks=sum(bool(g) for g in groups),
                stopped=sum(bool(g) and not r["complete"] for g,r in zip(groups, rows, strict=True)),
                with_follower=sum(any(e["slot"] < 2 for e in g) for g in groups),
                from_zero=sum(any(e["a_ns"] == 0 for e in g) for g in groups),
                max_windows=max((e["windows"] for e in episodes), default=0))


def overlap_counts(shared):
    result = {}
    for ms in map(str, THRESHOLDS):
        items = [q[ms] for q in shared]
        result[ms] = {k:sum(v[k] for v in items) for k in
                      ("pieces", "coincident_ns", "leader_busy_ns", "leader_replies",
                       "pieces_with_leader_reply", "three_ns")}
        result[ms]["max_ns"] = max(v["longest_ns"] for v in items)
    return result


def group(rows):
    phases = [r["measurement"] for r in rows]
    full = [w for p in phases for w in p["windows"] if w["full"]]
    first = [p["first"] for p in phases]
    return dict(blocks=len(rows), stopped=sum(not r["complete"] for r in rows),
                measured=sum(p["successes"] for p in phases), warmup=sum(r["warmup"]["successes"] for r in rows),
                unavailable=sum(p["unavailable"] for p in phases),
                drain_starts=sum(s["starts"] for p in phases for s in p["windows"][-1]["slots"]),
                drain_replies=sum(s["replies"] for p in phases for s in p["windows"][-1]["slots"]),
                regular=count_windows(full), first=count_windows(first),
                episodes={k:episode_counts(rows,k) for k in phases[0]["episodes"]},
                ranks=rank_details([p["tails"][0] for p in phases]),
                upper18=rank_details([x for p in phases for x in p["tails"]]),
                whole_issue=overlap_counts([p["issue_overlap"] for p in phases]),
                first_overlap=overlap_counts([p["first"]["shared"] for p in phases]),
                full_overlap=overlap_counts([w["shared"] for w in full]))


def summarize(rows, positions):
    matched = {k: group([r for r in rows if r["series"] == k]) for k in ("U","V","R","C1")}
    cuts = {}
    for threshold in (20, 50, 100):
        subset = [r["measurement"]["tails"] for r in rows
                  if r["measurement"]["tails"][0]["latency_ns"] >= threshold*1_000_000]
        selected = [r["measurement"] for r in rows
                    if r["measurement"]["tails"][0]["latency_ns"] >= threshold*1_000_000]
        patterns = Counter()
        for p in selected:
            counts = [sum(w["slots"][s]["robust1"] for w in p["windows"][:2]) for s in range(3)]
            patterns["both_followers" if counts[:2] == [2, 2] else "mixed" if sum(counts) else "none"] += 1
        cuts[str(threshold)] = dict(ranks=rank_details([t[0] for t in subset]),
                                    upper18=rank_details([x for t in subset for x in t]),
                                    first_two_halves=dict(patterns),
                                    no_simultaneous_10ms=sum(not p["first"]["shared"]["10"]["pieces"]
                                                             for p in selected))
    return dict(all=group(rows), by_series=matched, by_cut_ms=cuts,
                first_blocks=group([r for r in rows if r["index"] == 0]),
                later_blocks=group([r for r in rows if r["index"] != 0]),
                planned=sum(c["reached"]+c["unreached"] for c in positions.values()),
                unstarted=sum(c["unreached"] for c in positions.values()), qualification=False)


def extract(rows, out):
    slots, overlap, ranks, episodes = [], [], [], []
    for row in rows:
        meta = facet(row)
        for phase in ("warmup", "measurement"):
            p = row[phase]
            windows = ([p["first"]] if phase == "measurement" else []) + p["windows"]
            for w in windows:
                info = dict(meta, phase=phase, kind=w["kind"], full=w["full"], a_ns=w["a_ns"], b_ns=w["b_ns"])
                for s, x in enumerate(w["slots"]):
                    flat = {key:x[key] for key in sorted(x) if key not in ("top5","long")}
                    largest = x["top5"][0] if x["top5"] else {}
                    for key in ("full_left_ns", "full_right_ns", "left_ns", "right_ns",
                                "left_censored", "right_censored"):
                        flat["max_"+key] = largest.get(key)
                    for ms in map(str, THRESHOLDS):
                        flat.update({f"cut{ms}_"+k:v for k,v in sorted(x["long"][ms].items())})
                    slots.append(dict(info, slot=s, **flat))
            for ms in map(str, THRESHOLDS):
                for event in p["pauses"][ms]["intervals"]:
                    overlap.append(dict(meta, phase=phase, threshold_ms=ms, issue_end_ns=p["window_end_ns"],
                                        **{k:event[k] for k in sorted(event)}))
        for test, series in sorted(row["measurement"]["episodes"].items()):
            for run in series:
                episodes.append(dict(meta, criterion=test, **{k:run[k] for k in sorted(run)}))
        for rank, op in enumerate(row["measurement"]["tails"], 1729):
            ranks.append(dict(meta, rank=rank, **{k:op[k] for k in sorted(op) if k!="longest"},
                              **{"max_"+k:v for k,v in sorted(op["longest"].items())}))
    check(len(slots)==3663 and len(ranks)==1152, "export coverage")
    for filename, values in (("slot-windows",slots), ("coincidences",overlap),
                             ("ranks",ranks), ("episodes",episodes)):
        write_csv(out/(filename+".csv"), values)


def viewer(out, rows):
    data = []
    fields = ("starts", "replies", "pending_L", "pending_R", "busy_ns", "top1_ns", "top5_ns",
              "share1", "share5", "rate_hz", "after_hz", "adjusted_busy_ns", "starts_hz", "upper5_hz",
              "mode", "long")
    for row in rows:
        p = row["measurement"]
        cells = [dict(k=w["kind"], full=w["full"], a=w["a_ns"], b=w["b_ns"], shared=w["shared"],
                      s=[{k:x[k] for k in fields} for x in w["slots"]]) for w in [p["first"], *p["windows"]]]
        data.append(dict(name=f'{row["label"]}/{row["index"]}', index=row["index"], complete=row["complete"],
                         p=p["tails"][0], w=cells, e=p["episodes"]["robust1"]))
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    template = Path(__file__).with_name("viewer.html").read_text("utf-8")
    check(template.count("__DATA__") == 1 and "<" not in payload, "viewer payload")
    with (out/"overview.html").open("x", encoding="utf-8", newline="\n") as f:
        f.write(template.replace("__DATA__", payload))


def build(out, positions, rows):
    enrich_ranks(rows)
    summary = summarize(rows, positions)
    extract(rows, out)
    viewer(out, rows)
    with (out/"summary.json").open("x", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, sort_keys=True, indent=2, allow_nan=False)
        f.write("\n")
    return summary

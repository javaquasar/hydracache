"""Derived tables and sensitivity checks, separated by source series and width."""
import csv
from collections import Counter
import itertools
import json
from pathlib import Path
from statistics import median

from readers import GROUPS, ONE, emit, require


def table(path, rows):
    with path.open("x", encoding="utf-8", newline="") as out:
        # Identical ordering for a raw replay and for re-tabulating sorted JSON.
        fields = {
            "flow-100ms.csv": "label block width slot end_ns due starts replies pending awaiting_start",
            "windows-500ms.csv": ("label block width phase slot begin_ns end_ns full producer_inputs "
                                  "starts replies pending_at_begin pending pending_oldest_age_ns "
                                  "peak_pending deficit producer_inputs_without_slot"),
        }.get(path.name)
        columns = fields.split() if fields else list(rows[0])
        writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def category(entry):
    for name in ("before_sdk_ns", "overlap_ns", "remainder_ns"):
        if 2*entry[name] > entry["total_ns"]:
            return name[:-3]
    return "mixed"


def kind(w):
    f0, f1, leader = (w["by_slot"][str(slot)]["deficit"] for slot in range(3))
    if f0 > 0 and f1 > 0:
        return "all_grow" if leader > 0 else "followers_only"
    return "other"


def flat(record):
    t = record["timing"]
    warm, m = t["warmup"], t["measurement"]
    audit = record["audit"]
    cuts = m["first_second_windows"]
    second = record["second"]
    require(second is not None, "published cohort needs a fully observed second")
    cohort = m["cohorts"]["scheduled_lt_1s"]
    op = cohort["p99_operation"]
    oldest = cuts[1]["all"]["pending_oldest_age_ns"]
    gap = t["warmup_to_measurement"]["consistent_gap_ns"]
    growth = m["accumulation"]["first_sustained"]
    full = [x for x in m["half_second_windows"] if x["complete"]]
    pending = cuts[1]["all"]["pending"]
    pairs = list(zip(full, full[1:]))
    start, reply = [sum(w["all"][k] for w in cuts) for k in ("starts", "replies")]
    require(start-reply == pending and cohort["expected"]-reply == cohort["after_1s"], "bad flow")
    result = dict(series=record["series"], label=record["label"], block=t["index"], arm=t["arm"],
                  width=record["width"], pair=record["round"], complete=t["native_passed"],
                  admitted=audit["measurement"]["successes"], refused_id=audit["measurement"]["refusal_id"],
                  warm_p99_ns=warm["cohorts"]["all"]["p99_total_ns"],
                  gap_min_ns=gap["min_ns"], gap_max_ns=gap["max_ns"],
                  first_1024_ns=m["cohorts"]["first_1024"]["p99_total_ns"],
                  h1_p99_ns=m["cohorts"]["scheduled_0_500ms"]["p99_total_ns"],
                  h2_p99_ns=m["cohorts"]["scheduled_500ms_1s"]["p99_total_ns"],
                  n=cohort["expected"], rank=cohort["p99_rank"], p99_ns=cohort["p99_total_ns"],
                  p99_sdk_ns=cohort["p99_sdk_ns"], p99_pre_ns=cohort["p99_before_sdk_ns"],
                  p99_lag_ns=cohort["p99_producer_lag_ns"],
                  max_lag_h1_ns=second["max_lag_by_half"][0]["ns"],
                  max_lag_h2_ns=second["max_lag_by_half"][1]["ns"],
                  id=op["id"], slot=op["slot"], lag_ns=op["producer_lag_ns"],
                  pre_ns=op["before_sdk_ns"], sdk_ns=op["sdk_ns"], earlier=op["earlier_sdk_overlap"]["count"],
                  overlap_ns=op["earlier_sdk_overlap"]["union_ns"], dominant=category(second["tails"][0]),
                  tail_majority_overlap=sum(category(x) == "overlap" for x in second["tails"]),
                  tail_majority_pre=sum(category(x) == "before_sdk" for x in second["tails"]),
                  issued=sum(w["all"]["producer_inputs"] for w in cuts),
                  prefix_hz=second["producer_hz_by_id"], phase_hz=audit["measurement"]["producer_hz"],
                  starts=start, replies=reply, pending_half=cuts[0]["all"]["pending"], pending=pending,
                  late=cohort["after_1s"], not_started=cohort["expected"]-start,
                  peak=max(w["all"]["peak_pending"] for w in cuts), oldest_ns=oldest,
                  first_growth_ns=growth["begin_ns"] if growth else None,
                  first_growth_slot=growth["slot"] if growth else None,
                  early_h1=kind(cuts[0]), early_h2=kind(cuts[1]),
                  all_grow=sum(kind(w) == "all_grow" for w in full),
                  followers_only=sum(kind(w) == "followers_only" for w in full),
                  paired_followers_only=sum(kind(left) == kind(right) == "followers_only" for left, right in pairs),
                  full_windows=len(full), warm_cpu_us=audit["warmup"]["cpu"]["full_phase_cpu_us_per_get"],
                  phase_cpu_us=audit["measurement"]["cpu"]["full_phase_cpu_us_per_get"],
                  drain_ns=m["drain_ns"])
    for s, slot in enumerate(("f0", "f1", "leader")):
        result[slot] = cuts[1]["by_slot"][str(s)]["pending"]
        result[slot+"_scheduled"] = sum(x["due"] for x in second["slices"][str(s)])
        result[slot+"_tail"] = sum(t["slot"] == s for t in second["tails"])
    require(sum(result[k+"_tail"] for k in ("f0", "f1", "leader")) == 18, "tail inventory")
    return result


def describe(rows):
    if not rows:
        return {"blocks": 0}
    out = dict(blocks=len(rows), initial=sum(x["block"] == 0 for x in rows),
               stopped=sum(not x["complete"] for x in rows),
               dominant=dict(Counter(x["dominant"] for x in rows)),
               late=sum(x["late"] for x in rows), not_started=sum(x["not_started"] for x in rows),
               tail_n=18 * len(rows), tail_majority_overlap=sum(x["tail_majority_overlap"] for x in rows),
               tail_majority_pre=sum(x["tail_majority_pre"] for x in rows),
               confirmed_by_second=sum(x["first_growth_ns"] == 0 for x in rows),
               later_first_growth=sum((x["first_growth_ns"] or 0) > 0 for x in rows),
               without_growth=sum(x["first_growth_ns"] is None for x in rows),
               early_patterns=dict(Counter(x[k] for x in rows for k in ("early_h1", "early_h2"))))
    for k in ("issued", "starts", "replies", "pending", "gap_min_ns", "gap_max_ns", "prefix_hz",
              "first_1024_ns", "p99_ns", "warm_p99_ns", "p99_lag_ns", "phase_cpu_us", "warm_cpu_us"):
        vals = [x[k] for x in rows]
        out[k] = dict(min=min(vals), median=median(vals), max=max(vals))
    out["slot_distribution"] = {slot: {k: sum(x[slot+"_"+k] for x in rows) for k in ("scheduled", "tail")}
                                for slot in ("f0", "f1", "leader")}
    out["both_halves_all_grow"] = sum(x["early_h1"] == x["early_h2"] == "all_grow" for x in rows)
    for k in ("full_windows", "followers_only", "all_grow", "paired_followers_only"):
        out[k] = sum(x[k] for x in rows)
    return out


def width_comparison(rows):
    by_key = {(x["pair"], x["block"], x["width"]): x for x in rows if x["series"] in ("C1", "C2")}
    pairs = []
    for rnd, index in itertools.product(range(1, 5), range(8)):
        left, right = (by_key.get((rnd, index, width)) for width in (1, 2))
        if not (left and right):
            continue
        require(left["n"] == right["n"] and left["arm"] == right["arm"], "unmatched cohorts")
        pairs.append(dict(pair=rnd, block=index, labels=[left["label"], right["label"]],
                          **{k: [left[k], right[k]] for k in
                             ("first_1024_ns", "p99_ns", "pending_half", "pending", "starts", "replies")}))
    spans = {}
    for series in GROUPS:
        group = [x for x in rows if x["series"] == series and x["block"] == 0]
        spans[series] = {}
        for arm in ("A", "B"):
            same = [x for x in group if x["arm"] == arm]
            if len(same) == 2:
                spans[series][arm] = dict(labels=[x["label"] for x in same], **{
                    k: abs(same[0][k] - same[1][k]) for k in ("p99_ns", "first_1024_ns", "pending")})
    return dict(planned=32, available=len(pairs), missing=32-len(pairs), pairs=pairs,
                initial_same_order_absolute_difference=spans)


def summarize(out, records, positions):
    rows = [flat(r) for r in records]
    flows, windows = [], []
    for record in records:
        t = record["timing"]
        info = dict(label=record["label"], block=t["index"], width=record["width"])
        for slot, times in record["second"]["slices"].items():
            flows.extend(dict(**info, slot=slot, **c) for c in times)
        for phase in ("warmup", "measurement"):
            for w in t[phase]["half_second_windows"]:
                for s in ("all", "0", "1", "2"):
                    group = w["all"] if s == "all" else w["by_slot"][s]
                    windows.append(dict(**info, phase=phase, slot=s, begin_ns=w["begin_ns"],
                                        end_ns=w["observed_end_ns"], full=w["complete"], **group))
    table(out/"first-second.csv", rows)
    table(out/"flow-100ms.csv", flows)
    table(out/"windows-500ms.csv", windows)
    groups = {}
    for name in (*GROUPS, "one"):
        group = [x for x in rows if (x["width"] == 1 if name == "one" else x["series"] == name)]
        runs = [p for p in positions.values() if (p["width"] == 1 if name == "one" else p["series"] == name)]
        groups[name] = dict(starts=len(runs), planned=8 * len(runs), absent=sum(p["unreached"] for p in runs),
                            admitted=sum(p["success"] for p in runs), all=describe(group),
                            initial=describe([x for x in group if x["block"] == 0]),
                            subsequent=describe([x for x in group if x["block"] > 0]))
    one = [x for x in rows if x["width"] == 1]
    sensitivity = {str(cutoff): describe([x for x in one if x["p99_ns"] >= cutoff * 1_000_000])
                   for cutoff in (20, 50, 100)}
    summary = dict(qualification=False, groups=groups, exploratory_threshold_ms=sensitivity,
                   comparison=width_comparison(rows))
    emit(out/"summary.json", summary)
    template = Path(__file__).with_name("viewer.html").read_text("utf-8")
    points = [dict(row, flow=record["second"]["slices"])
              for row, record in zip(rows, records, strict=True)]
    payload = json.dumps(points, separators=(",", ":"), sort_keys=True, allow_nan=False)
    require(template.count("__DATA__") == 1 and "<" not in payload, "invalid viewer data")
    with (out/"overview.html").open("x", encoding="utf-8", newline="\n") as writer:
        writer.write(template.replace("__DATA__", payload))
    return rows, summary

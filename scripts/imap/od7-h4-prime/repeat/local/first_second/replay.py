"""Replay the three historical series. Writes a new directory, never starts a workload."""
import argparse
from bisect import bisect_right
from pathlib import Path

import metrics
from summary import summarize
from readers import ONE, PHASES, emit, require, samples


def rank(rows):
    return sorted(rows)[(len(rows) * 99 - 1) // 100]


def slot_slices(rows, slot):
    """Fixed 100 ms slices, including calls whose replies arrive beyond 1s."""
    calls = [r for r in rows if slot is None or r["owner_slot"] == slot]
    starts = sorted(r["primary"]["start_ns"] for r in calls)
    replies = sorted(r["primary"]["reply_ns"] for r in calls)
    schedule = sorted(r["scheduled_ns"] for r in calls)
    finished = entered = planned = 0
    cells = []
    for edge in range(100_000_000, ONE+1, 100_000_000):
        s, r, p = [bisect_right(x, edge) for x in (starts, replies, schedule)]
        require(p >= s >= r, "unbalanced SDK at slice")
        cells.append(dict(end_ns=edge, due=p-planned, starts=s-entered, replies=r-finished,
                          pending=s-r, awaiting_start=p-s))
        entered, finished, planned = s, r, p
    return cells


def inspect_second(p, m):
    calls = [r for r in p["phase"]["attempts"] if r["scheduled_ns"] < ONE and r["permit_ns"] is not None]
    scope = m["cohorts"]["scheduled_lt_1s"]
    if scope["unavailable"] or scope["observed"] != scope["successful"] or p["window_end_ns"] < ONE:
        return None
    require(len(calls) == scope["expected"] == 1746 and len({r["id"] for r in calls}) == 1746,
            "wrong first-second cohort")
    cuts = {str(s): slot_slices(calls, s) for s in range(3)}
    cuts["all"] = slot_slices(calls, None)
    for slot, cells in cuts.items():
        for i, win in enumerate(m["first_second_windows"]):
            expected = win["all"] if slot == "all" else win["by_slot"][slot]
            for key in ("starts", "replies"):
                require(sum(c[key] for c in cells[i*5:i*5+5]) == expected[key], "bin mismatch")
            require(cells[i*5+4]["pending"] == expected["pending"], "pending mismatch")
    last = cuts["all"][-1]
    require(last["pending"] + last["awaiting_start"] == scope["after_1s"], "late identity")
    # Account for the 18 requests at or above the rank, without conditioning on a reply by the cutoff.
    ordered = sorted(calls, key=lambda a: (a["primary"]["reply_ns"]-a["scheduled_ns"], a["id"]))
    tails = ordered[scope["p99_rank"]-1:]
    require(len(tails) == 18 and tails[0]["id"] == scope["p99_operation"]["id"], "rank mismatch")
    fractions = []
    starts = {s: [r["primary"] for r in p["phase"]["attempts"] if r["owner_slot"] == s]
              for s in range(3)}
    for row in tails:
        slot = row["owner_slot"]
        start, end = row["primary"]["start_ns"], row["primary"]["reply_ns"]
        total = end-row["scheduled_ns"]
        last_end = max((x["reply_ns"] for x in starts[slot] if x["start_ns"] < start), default=0)
        overlap = max(0, min(end, last_end)-start)
        pre = start-row["scheduled_ns"]
        fractions.append(dict(id=row["id"], slot=slot, total_ns=total, before_sdk_ns=pre,
                              overlap_ns=overlap, remainder_ns=end-start-overlap))
    require(fractions[0]["overlap_ns"] == scope["p99_operation"]["earlier_sdk_overlap"]["union_ns"],
            "overlap disagreement")
    emissions = {r["id"]: r["producer_release_ns"] for r in p["releases"]}
    lag = [(emissions[x["id"]]-x["scheduled_ns"], x["id"]) for x in calls]
    halves = [[v for v in lag if (v[1] >= 873) == half] for half in (False, True)]
    return dict(slices=cuts, tails=fractions,
                max_lag_by_half=[dict(ns=max(v)[0], id=max(v)[1]) for v in halves],
                max_lag_ns=max(lag)[0], rank_lag_ns=rank(lag)[0],
                producer_hz_by_id=round((len(calls)-1) * ONE / (emissions[1745]-emissions[0]), 6))


def consistent_gap(warmup, first_emission_ns, audit):
    delta = first_emission_ns - warmup["clock_start_mono_ns"] - warmup["last_reply_ns"]
    return dict(min_ns=delta - audit["clock"]["origin_right_ns"],
                max_ns=delta - audit["compatible_left_ns"])


def replay(root, out):
    out.mkdir(parents=True)
    records, positions = [], {}
    for case, b, audit in samples(root):
        label = case["label"]
        if label not in positions:
            info = {k: case[k] for k in ("label", "tag", "section", "series", "build", "order", "width", "round",
                                         "files", "bytes", "sha256", "harness_sha256", "server_sha256")}
            positions[label] = dict(info, reached=0, success=0, phase_failures=0)
        result = metrics.calculate(b)
        for key in PHASES:
            phase = result[key]
            require(phase["planned"] == b[key]["phase"]["planned"] and phase["observed_attempts"] ==
                    audit[key]["successes"] + int(audit[key]["refusal_id"] is not None), "phase denominator")
        result["warmup_to_measurement"]["consistent_gap_ns"] = consistent_gap(
            result["warmup"], result["measurement"]["first_producer_release_mono_ns"], audit["warmup"])
        p = result["measurement"]
        pos = positions[label]
        pos["reached"] += 1
        pos["success"] += audit["measurement"]["successes"]
        pos["phase_failures"] += int(audit["measurement"]["refusal_id"] is not None)
        seconds = inspect_second(b["measurement"], p)
        if seconds:
            require(seconds["rank_lag_ns"] == p["cohorts"]["scheduled_lt_1s"]["p99_producer_lag_ns"],
                    "producer ranking mismatch")
        records.append(dict(label=label, series=case["series"], width=case["width"], round=case["round"],
                            audit=audit, timing=result, second=seconds))
    for pos in positions.values():
        pos["unreached"] = 8 - pos["reached"]
    emit(out/"positions.json", positions)
    emit(out/"blocks.json", records)
    summarize(out, records, positions)
    print("verified positions", len(positions), "blocks", len(records), "seconds",
          sum(r["second"] is not None for r in records), "qualified", False)


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("out", type=Path)
    args.add_argument("--root", type=Path, default=Path("."))
    opt = args.parse_args()
    replay(opt.root, opt.out)

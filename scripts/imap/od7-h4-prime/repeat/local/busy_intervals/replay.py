"""Offline-only OD-7 §167. Execute from the root of the workspace or extracted kit."""
import argparse
from pathlib import Path
import sys

from flow import (HALF, NS, check, common_pauses, evaluate, long_exposure, rank_exposure,
                  runs, shared_window)
from gaps import Timeline
from tables import build

LOCAL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LOCAL / "first_second"))
from readers import emit, read, samples, sha

ANCHOR = "e3ce0201b5b7ee6bdf665c70ba2433c2e9f8381cf8f903d5f285b18fb25a893e"
EXPECTED = {"U": 12, "V": 14, "R": 20, "C1": 18}


def binding(root):
    folder = root / "docs/testing/imap/0.75/od7-local-166"
    check(sha(folder/"checks.json") == ANCHOR, "wrong historical signature")
    pins = read(folder/"checks.json")
    for group in ("inputs", "source_sha256", "outputs"):
        for name, digest in pins[group].items():
            check(sha((folder if group == "outputs" else root)/name) == digest, "changed input "+name)
    positions = read(folder/"positions.json")
    records = read(folder/"blocks.json")
    historical = {(r["label"], r["timing"]["index"]): r for r in records}
    check(len(records) == len(historical) == 76 and len(positions) == 18, "historical coverage")
    return positions, historical


def make_lines(p):
    rows = sorted((x for x in p["phase"]["attempts"] if x["permit_ns"] is not None),
                  key=lambda x: x["id"])
    check(all(i == x["id"] and 0 <= x["primary"]["start_ns"] < x["primary"]["reply_ns"]
              <= p["phase"]["elapsed_ns"] for i, x in enumerate(rows)), "SDK interval")
    return rows, [Timeline([(r["id"], r["primary"]["start_ns"], r["primary"]["reply_ns"])
                            for r in rows if r["owner_slot"] == s]) for s in range(3)]


def interval(lines, pauses, kind, a, b):
    states = [evaluate(line.window(a, b), b-a) for line in lines]
    for slot, line in zip(states, lines, strict=True):
        slot["long"] = long_exposure(line, a, b, slot)
        for key, group in slot["long"].items():
            slot["no_long_"+key] = group["below"]
    return dict(kind=kind, a_ns=a, b_ns=b, full=kind == "regular" and b-a == HALF,
                slots=states, shared=shared_window(lines, pauses, a, b))


def check_windows(series, history, lines, elapsed):
    saved = history["half_second_windows"]
    check(len(series) == 1+len(saved) and series[-1]["kind"] == "drain", "lost issue or drain")
    for item, old in zip(series[:-1], saved, strict=True):
        check((item["a_ns"], item["b_ns"], item["full"]) ==
              (old["begin_ns"], old["observed_end_ns"], old["complete"]), "historical edges")
        for s, w in enumerate(item["slots"]):
            observed = old["by_slot"][str(s)]
            check([w[k] for k in ("starts", "replies", "pending_L", "pending_R")] ==
                  [observed[k] for k in ("starts", "replies", "pending_at_begin", "pending")],
                  "historical flow discrepancy")
    for s, line in enumerate(lines):
        totals = line.window(0, elapsed)
        for key in ("area_ns", "busy_ns", "one_ns", "multi_ns", "idle_ns", "starts", "replies"):
            check(sum(w["slots"][s][key] for w in series) == totals[key], "non-additive " + key)
        check(totals["starts"] == totals["replies"] == len(line.starts) and
              sum(b-a for a,b in line.gaps) == totals["busy_ns"], "whole-phase coverage")
        check(totals["pending_R"] == 0, "missing drained replies")
    check(sum(v["starts"] for v in series[-1]["slots"]) == history["sdk_starts_after_window_end"]
          and sum(v["replies"] for v in series[-1]["slots"]) == history["sdk_replies_after_window_end"],
          "historical drain discrepancy")


def phase_result(p, phase, historical, audit):
    rows, lines = make_lines(p)
    saved = historical["timing"][phase]
    edge, elapsed = p["window_end_ns"], p["phase"]["elapsed_ns"]
    check(edge == saved["window_end_ns"] and elapsed == saved["elapsed_ns"] and elapsed > edge
          and len(rows) == audit["successes"] and audit == historical["audit"][phase], "phase binding")
    pauses = common_pauses(lines)
    series = [interval(lines, pauses, "regular", a, min(a+HALF, edge)) for a in range(0, edge, HALF)]
    series.append(interval(lines, pauses, "drain", edge, elapsed))
    check_windows(series, saved, lines, elapsed)
    whole_issue = shared_window(lines, pauses, 0, edge)
    for ms, group in pauses.items():
        check(sum(w["shared"][ms]["coincident_ns"] for w in series) ==
              sum(v["length_ns"] for v in group["intervals"]), "simultaneous clipping")
        for slot in range(3):
            check(sum(w["slots"][slot]["long"][ms]["long_ns"] for w in series) ==
                  group["long_ns"][slot], "split long gaps")
    out = dict(window_end_ns=edge, elapsed_ns=elapsed, windows=series, pauses=pauses,
               issue_overlap=whole_issue,
               successes=len(rows), refusal_id=p["phase"]["first_failure_id"],
               unavailable=saved["cutoff"]["unavailable"])
    if phase == "measurement":
        check(edge >= NS, "unobserved first second")
        out["first"] = interval(lines, pauses, "first", 0, NS)
        for s, w in enumerate(out["first"]["slots"]):
            for key in ("starts", "replies", "busy_ns", "area_ns"):
                check(w[key] == sum(x["slots"][s][key] for x in series[:2]), "first second mismatch")
        out["episodes"] = {key: [e for s in range(3) for e in runs(series, s, key)]
                           for key in ("robust1", "robust5", "no_long_5", "no_long_10", "no_long_20")}
        cohort = [r for r in rows if r["scheduled_ns"] < NS]
        check(len(cohort) == 1746, "first-second IDs")
        ordered = sorted(cohort, key=lambda x:(x["primary"]["reply_ns"]-x["scheduled_ns"], x["id"]))
        out["tails"] = [rank_exposure(lines, r, edge) for r in ordered[1728:]]
        for x, before in zip(out["tails"], historical["second"]["tails"], strict=True):
            check([x[k] for k in ("id", "slot", "latency_ns", "before_sdk_ns")] ==
                  [before[k] for k in ("id", "slot", "total_ns", "before_sdk_ns")], "rank or tail drift")
        op = saved["cohorts"]["scheduled_lt_1s"]["p99_operation"]
        check(out["tails"][0]["sdk_duration_ns"] == op["sdk_ns"], "wrong same-ID SDK duration")
    return out


def evaluate_all(root):
    positions, known = binding(root)
    cases = {k:v for k,v in positions.items() if v["width"] == 1}
    records = []
    observed = set()
    for case, b, audit in samples(root):
        label, index = case["label"], b["index"]
        key = label, index
        check(key in known and key not in observed, "missing or duplicated block")
        observed.add(key)
        check(all(case[k] == positions[label][k] for k in ("sha256","width","build","order","tag",
                  "server_sha256","harness_sha256","section","series")), "wrong case")
        if case["width"] != 1:
            continue
        out = dict(label=label, series=case["series"], index=index, arm=b["arm"], complete=b["passed"])
        for phase in ("warmup", "measurement"):
            out[phase] = phase_result(b[phase], phase, known[key], audit[phase])
        records.append(out)
    check(observed == set(known) and len(cases) == 14 and len(records) == 64, "all positions")
    check(all(sum(r["series"] == k for r in records) == n for k,n in EXPECTED.items()), "series count")
    for label, item in cases.items():
        subset = [r["measurement"] for r in records if r["label"] == label]
        check(len(subset) == item["reached"] and sum(x["successes"] for x in subset) == item["success"]
              and sum(x["refusal_id"] is not None for x in subset) == item["phase_failures"],
              "missing phase or stop")
    return cases, records


def replay(root, out):
    out.mkdir(parents=True)
    cases, records = evaluate_all(root)
    emit(out/"coverage.json", cases)
    emit(out/"intervals.json", records)
    build(out, cases, records)
    print("verified", len(cases), "positions,", len(records), "blocks, both phases", flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out", type=Path)
    cli.add_argument("--root", type=Path, default=Path("."))
    args = cli.parse_args()
    replay(args.root, args.out)

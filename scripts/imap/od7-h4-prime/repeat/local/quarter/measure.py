"""Reconstruct local quarter-rate positions with the archived §171 flow and tick methods."""
import argparse
import csv
from datetime import datetime
from fractions import Fraction
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
LAB = HERE.parent
for sibling in (LAB/"sustain", LAB/"sustain/flow", HERE/"verify"):
    sys.path.insert(0, str(sibling))

from check_quarter import load_archive
from receipts import check, digest, emit, read, table
from inputs import phase_calls
from metrics import reconstruct, summaries
from cpu import rollup

RATE = 1745.185762579507 / 4
ROOT = Path("target/od7-pipeline-075/section-172")
PROFILES = {"baseline": "Q-base", "off_off": "Q-off", "off_on": "Q-on"}
SLOTS = ("F0", "F1", "L")
DUE = tuple(round(Fraction.from_float(i / RATE) * 10**9) for i in range(12288))


def write_table(out, name, data, empty_header):
    if data:
        table(out/(name + ".csv"), data)
    else:
        with (out/(name + ".csv")).open("x", encoding="utf-8", newline="") as stream:
            csv.writer(stream, lineterminator="\n").writerow(empty_header.split())


def crosscheck(meta, independent, costs, ranks):
    # Compare every underlying counter, not just the final Boolean.
    tag = meta["tag"]
    check(independent["p99_passed"] == meta["p99_passes"], "number of passing ranks")
    points = 0
    for row in ranks:
        if row["tag"] != tag:
            continue
        pop, clock = row["cell"].split("_")
        population = {"all":"all", "F0":"follower_slot_0", "F1":"follower_slot_1"}[pop]
        other = independent["ranks"][population]["reply_from_" + clock]
        check(other["count"] == row["n"] and
              all(row[k] == other[k] for k in ("a_ns", "b_ns", "passed")), "rank mismatch")
        points += 1
    check(points == 6, "six ranks")
    cpu = independent["cpu"]
    matches = 0
    for row in costs:
        if row["tag"] != tag:
            continue
        if row["process"] == "sum":
            check([row["a"],row["b"]] == cpu["total_issue_ticks"] and
                  row["admits_observed"] == cpu["aggregate_passed"], "CPU sum mismatch")
        else:
            name = row["process"]
            proc = "generator/None" if name == "generator" else "member/" + name[-1]
            c = cpu["by_process"][proc]
            check([row["a"],row["b"],row["drain_a"],row["drain_b"]] ==
                  [c["issue_a_ticks"],c["issue_b_ticks"],c["drain_a_ticks"],c["drain_b_ticks"]]
                  and (row["admits_observed"],row["admits_equal"],row["max_b"]) ==
                  (c["passed"],c["neutral_b_equals_a_passed"],c["b_ceiling_ticks"]), "CPU mismatch")
        matches += 1
    check(matches == 5, "five CPU decisions")


def latencies(tag, block, unit):
    """Classify the same IDs in each schedule tail. Ranks of parts do not add."""
    calls = [e for e in unit["phase"]["attempts"] if e["permit_ns"] is not None]
    for slot, role in enumerate(SLOTS):
        rows = [e for e in calls if e["owner_slot"] == slot]
        if not rows:
            continue
        key = lambda e: e["primary"]["reply_ns"] - e["scheduled_ns"]
        ranked = sorted(rows, key=lambda e: (key(e), e["id"]))
        index = (99*len(rows)+99)//100 - 1
        tail = ranked[index:]
        sdk = lambda e: e["primary"]["reply_ns"] - e["primary"]["start_ns"]
        pre = lambda e: e["primary"]["start_ns"] - e["scheduled_ns"]
        receipt = lambda e: e["released_ns"] - e["scheduled_ns"]
        check(all(0 <= receipt(e) <= pre(e) and sdk(e) >= 0 for e in rows), "latency boundaries")
        yield dict(tag=tag, block=block["index"], arm=block["arm"], role=role, complete=unit["passed"],
                   n=len(rows), rank=index+1, schedule_ns=key(tail[0]), sdk_ns=sorted(map(sdk,rows))[index],
                   max_ns=key(tail[-1]), tail=len(tail), tail_pre_sdk_majority=sum(pre(e)*2>key(e) for e in tail),
                   tail_sdk_majority=sum(sdk(e)*2>key(e) for e in tail),
                   tail_release_majority=sum(receipt(e)*2>key(e) for e in tail),
                   tail_schedule_ns=sum(map(key,tail)), tail_pre_sdk_ns=sum(map(pre,tail)),
                   tail_sdk_ns=sum(map(sdk,tail)))


def measure(root, report, out):
    reg = root/"registration.json"
    planned = read(reg)
    witness = read(report)
    check(witness["registration_sha256"] == digest(reg) and
          (planned["section"],planned["rate"],planned["timeout_s"]) == (172,RATE,360),
          "registration / diagnostic profile")
    check(len(planned["cases"]) == len(witness["rows"]) == 9, "matrix length")
    out.mkdir(exist_ok=False)
    cases, phases, ticks, arms, costs, ranks = [], [], [], [], [], []
    positions, windows, growth, tails = [], [], [], []
    for spec, independent in zip(planned["cases"],witness["rows"], strict=True):
        tag, mode = spec["tag"], spec["mode"]
        check((tag,mode,spec["order"]) == tuple(independent[k] for k in ("tag","mode","order")), "roster")
        meta = dict(tag=tag, profile=PROFILES[mode], section=172, order=spec["order"], mode=mode,
                    actual_rate=RATE, rate_hz=RATE, connections=1, audit=independent["status"])
        cases.append(meta)
        archive = load_archive(root/"runs", tag)
        if archive is None:
            check(meta["audit"] == "unissued", "missing position")
            meta["status"] = "unissued"
            continue
        pin, docs, _, _ = archive
        rec = docs["receipt.json"]
        check(pin == independent["archive_sha256"] and rec["registration_sha256"] == digest(reg)
              and rec["rate"] == RATE and rec["timeout_s"] == 360, "archive binding")
        secs = (datetime.fromisoformat(rec["finished"]) - datetime.fromisoformat(rec["started"])).total_seconds()
        meta.update(archive_sha256=pin, duration_s=secs, controller=rec["status"],
                    native_exit=rec.get("native_exit"), placement=rec.get("placement_handshakes"))
        verdict = docs.get("evidence/verdict.json", {})
        count = verdict.get("attempted_blocks",0)
        if not count:
            check(not independent.get("windows") and not any(k.startswith("evidence/block-") for k in docs),
                  "partial position requires separate analysis")
            meta["status"] = meta["audit"]
            continue
        meta["status"] = "complete" if verdict["passed"] else "capacity_stop"
        check((meta["status"] == "complete" and "ranks" in independent) or
              (meta["status"] == meta["audit"] == "capacity_stop"), "unusable position")
        plan = docs["evidence/plan.json"]["slots"]
        rollup(meta, docs, phases, ticks, arms, costs, ranks)
        if meta["status"] == "complete":
            crosscheck(meta, independent, costs, ranks)
        for i in range(count):
            block = docs[f"evidence/block-{i:03}.json"]
            sensor = "on" if mode == "off_on" and block["arm"] == "B" else (
                "absent" if mode == "baseline" else "off")
            for phase in ("warmup","measurement"):
                unit = block[phase]
                length = 1024 if phase == "warmup" else 12288
                check(all(e["scheduled_ns"] == DUE[e["id"]] for e in unit["phase"]["attempts"]),
                      "absolute deadline mismatch")
                calls, end, elapsed, refusal = phase_calls(unit, plan, length, meta)
                a, b, c = reconstruct(calls,phase,meta,block,unit,end,elapsed,refusal,sensor)
                positions.extend(a)
                windows.extend(b)
                growth.extend(c)
                if phase == "measurement":
                    tails.extend(latencies(tag,block,unit))
        print(tag,meta["status"],count,meta["measurement_admitted"],flush=True)
        del docs,archive
    # Reconcile the end of issue on different clocks, retaining the tail after the last reap.
    slots = {}
    for p in positions:
        slots.setdefault((p["tag"],p["block"],p["phase"]),[]).append(p)
    for p in phases:
        who = slots[p["tag"],p["block"],p["phase"]]
        check(len(who) == 3 and sum(w["admit_count"] for w in who) == p["admitted"] and
              sum(w["sdk_replies_draining"] for w in who) == p["late_replies"] and
              sum(w["reap_count"] for w in who) == p["reaped_in_issue"] and
              all(w["admit_count"] == w["start_count"]+w["sdk_starts_draining"] ==
                  w["reply_count"]+w["sdk_replies_draining"] for w in who), "phase flow mismatch")
        p["after_reap_ns"] = who[0]["elapsed_ns"]-p["drain_end_ns"]
        check(p["after_reap_ns"] >= 0, "time after last reap")
    profiles, exclusions = summaries(positions,windows,growth,cases)
    for name, data, header in (
        ("roster",cases,"tag profile status"), ("phases",phases,"tag block phase"),
        ("ticks",ticks,"tag block phase process"), ("arms",arms,"tag arm"),
        ("cpu",costs,"tag profile scope process a b"), ("ranks",ranks,"tag profile scope cell n rank a_ns b_ns passed"),
        ("positions",positions,"tag profile phase slot"), ("windows",windows,"tag phase grid"),
        ("growth",growth,"tag block phase slot grid criterion begin_ns end_ns duration_ns"),
        ("roles",profiles,"profile phase grid slot"), ("leave-one-out",exclusions,"excluded_tag status"),
        ("tails",tails,"tag block role")):
        write_table(out,name,data,header)
    emit(out/"cases.json",cases)
    emit(out/"summary.json",dict(
        full_pairs=sum(c["status"]=="complete" for c in cases),
        verified=[c["tag"] for c in cases if c["audit"]=="verified"],
        admission=witness["controls_admissible"],starts=sum(bool(c.get("blocks")) for c in cases),
        unissued=[c["tag"] for c in cases if c["status"]=="unissued"],
        phases=len(phases), slots=len(positions), windows=len(windows), rank_tests=len(ranks),
        rank_passes=sum(r["passed"] for r in ranks), cpu_tests=len(costs),
        cpu_passes=sum(r["admits_observed"] for r in costs),
        by_phase={label:{key:sum(p[key] for p in phases if p["phase"]==label)
                    for key in ("planned","admitted","successful","late_replies","unissued","refused")}
                  for label in ("warmup","measurement")}))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, default=ROOT)
    cli.add_argument("--report", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    measure(args.root, args.report, args.out)

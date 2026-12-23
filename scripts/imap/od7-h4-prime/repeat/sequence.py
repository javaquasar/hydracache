"""Prerequisites, deterministic mirrored schedules and disposition of a §161 series."""

import argparse
import json
from pathlib import Path
import shutil
import sys

from freeze_repeat import WORK, PIN, PROTOCOL, HERE, c, check_build
from control import runner, anchors, pc, reader

BOTH = ("e-linux-both", "b-linux-both", "b-c1-both", "d-c1-both", "e-c1-both")
CELLS = ("e-linux-sdk", "e-linux-server", *BOTH)
SHORT = ("short", "wire")
STEPS = ("short", "plain", "wire", "pair")
PRIOR = dict(plain="short", wire="plain", pair="wire")
LABELS = {"plain": "plain-04", "instrumented": "instrument-04"}
ORDERS = ("ABBABAAB", "BAABABBA")
MIB = 1024**2
need = c.need
read = c.read
save = c.save
sha = c.file_sha


def schedule(step, eligible):
    need(step in STEPS, "unknown repeat step")
    eligible = tuple(eligible)
    need(eligible and eligible == tuple(v for v in CELLS if v in eligible), "missing or reordered cell")
    if step in ("short", "plain"):
        need(eligible == CELLS, "incomplete plain roster")
    else:
        need(set(eligible) <= set(BOTH), "partial sensors cannot enter profiles")
    rows = []
    for direction in range(1 if step in SHORT else 2):
        for cell in eligible[::1 if not direction else -1]:
            if step == "pair":
                profiles = ("plain", "instrumented")[::1 if not direction else -1]
            else:
                profiles = ("instrumented",) if step == "wire" else ("plain",)
            for profile in profiles:
                rows.append(dict(slot=len(rows), cell=cell, profile=profile, replicate=direction+1,
                                 attempt_id=f"{step}-{cell}-{direction+1}-{profile[0]}"))
    return rows


def attempt(row, scope, step, build_sha):
    short = step in SHORT
    v, gen, sensors = row["cell"].split("-")
    record = dict(row, schema_version=2, group=step+"-"+gen, scope=scope, kind="owner_get",
                  stage="calibration" if short else "observation",
                  order="ABBA" if short else ORDERS[row["replicate"]-1], sensors=sensors,
                  operations_per_block=1024 if short else (16384 if gen == "c1" else 12288),
                  warmup_operations=271 if short else 1024, protocol_sha256=PIN, build_receipt_sha256=build_sha,
                  network={"kind":"private_netns"}, control={"pacer_cpu":4}, requires_gates=[],
                  arm_a=dict(generator=gen, marked=False), arm_b=dict(generator=gen, marked=True),
                  quickack_variant=v.upper(), map_sha256=c.MAP)
    reader.validate_spec(record, record["stage"])
    return record


def forecast(peaks):
    need(peaks and all(x["raw"] > 0 and x["temp"] > 0 and x["persistent"] > 0 for x in peaks),
         "calibration incomplete")
    def ceil(n):
        return ((n+MIB-1)//MIB)*MIB
    projected = max((32 if "-c1-" in x["cell"] else 24)*x["raw"] for x in peaks)
    scratch = max(1024*MIB, ceil(max((40 if "-c1-" in x["cell"] else 30)*x["temp"] for x in peaks)))
    cap = c.parent.MAX_RESULT
    need(3*projected <= cap, "raw capture exceeds forecast ceiling")
    local = max(2048*MIB, min(cap, ceil(4*projected)))
    persistent = max(256*MIB, ceil(48*max(x["persistent"] for x in peaks)))
    budget = dict(ext4_peak_bytes=persistent, drain_reserve_bytes=64*MIB, local_peak_bytes=local,
                  max_seconds=600, drain_seconds=30)
    c.parent.validate_budget(budget)
    need(min(x["free"] for x in peaks) >= persistent+128*MIB, "persistent reserve")
    need(min(x["mem"] for x in peaks) >= scratch+512*MIB, "temporary reserve")
    return dict(budget=budget, scratch=scratch, projected_export_bytes=projected)


def eligibility(step, source):
    if step == "short":
        need(source is None, "unexpected precursor")
        return CELLS
    need(source["step"] == PRIOR[step] and source["complete"] is True and not source["qualification"],
         "wrong precursor stage")
    if step in ("plain", "pair"):
        need(source["forecast"] and all(x["status"] == "verified" for x in source["rows"]),
             "calibration incomplete")
    return tuple(source["eligible"])


def check_local(work):
    proof = read(work/"admission-sampling.json")
    need(proof["admitted"] is True and not proof["qualification"] and proof["protocol_sha256"] == PIN
         and sha(PROTOCOL) == PIN and proof["programs"] == anchors(), "stale local admission")
    for name,pin in proof["inputs"].items():
        need(sha(work/name) == pin, "local test evidence changed")
    return sha(work/"admission-sampling.json")


def make(work, scope, step, previous=None):
    need(c.parent.ID.fullmatch(scope) and (previous is None or c.parent.ID.fullmatch(previous)),
         "invalid registration name")
    local = check_local(work)
    prior = None
    if previous:
        prior = read(work/previous/"results.json")
        need(prior == summarize(work, previous, final=True), "changed previous decision")
    eligible = eligibility(step, prior)
    schedule_rows = schedule(step, eligible)
    profiles = {}
    for profile in sorted({s["profile"] for s in schedule_rows}):
        label = LABELS[profile]
        _, build_sha = check_build(work, profile, label)
        if step in SHORT:
            space = dict(budget=pc.CALIBRATION_BUDGET, scratch=512*MIB)
        elif step == "plain" or profile == "instrumented":
            space = prior["forecast"]
        else:
            parent = read(work/prior["previous"]/"results.json")
            space = read(work/parent["previous"]/"results.json")["forecast"]
        sub = scope+"-"+profile[0]
        rows = [attempt(r, sub, step, build_sha) for r in schedule_rows if r["profile"] == profile]
        profiles[profile] = dict(profile=profile, label=label, scope=sub, phase=rows[0]["stage"],
                                 build_receipt_sha256=build_sha, attempts=rows, **space)
    return dict(step=step, scope=scope, previous=previous, schedule=schedule_rows, profiles=profiles,
                local_sha256=local, protocol_sha256=PIN, qualification=False,
                previous_sha256=sha(work/previous/"results.json") if previous else None)


def prepare(work, plan):
    out = work/plan["scope"]
    out.mkdir()
    save(out/"sequence.json", plan)
    for name, profile in plan["profiles"].items():
        active = runner(profile)
        active.prepare(work, profile["scope"], profile["label"], profile["phase"], None)
        active.checked_plan(work, profile["scope"])
    save(out/"registered.json", dict(sequence=sha(out/"sequence.json"), profiles={
         name:sha(work/profile["scope"]/"seal.json") for name,profile in plan["profiles"].items()}))


def opened(work, scope):
    need(c.parent.ID.fullmatch(scope), "invalid sequence")
    out = work/scope
    plan = read(out/"sequence.json")
    expected = make(work, scope, plan["step"], plan["previous"])
    need(plan == expected, "sequence does not match registered history")
    record = read(out/"registered.json")
    need(record == dict(sequence=sha(out/"sequence.json"), profiles={
         name:sha(work/p["scope"]/"seal.json") for name,p in plan["profiles"].items()}), "registration changed")
    handles = {}
    for profile, spec in plan["profiles"].items():
        active = runner(spec)
        folder, registered, reg, seal = active.checked_plan(work, spec["scope"])
        need(reg["budget"] == spec["budget"] and registered["phase"] == spec["phase"] and
             registered["build"] == read(work/("transfer-"+spec["label"])/"data/build-receipt.json"),
             "registered release build differs")
        for idx, row in enumerate(reg["attempts"]):
            handles[row["slot"]] = (active, idx, folder, row)
    need(sorted(handles) == list(range(len(plan["schedule"]))), "missing slot")
    return plan, handles


def bind_attempt(folder, spec):
    archive = folder/"archive"
    data = archive/"data"
    receipt = read(data/"attempt-receipt.json")
    transfer = read(archive/"verified-transfer.json")
    disposal = read(folder/"journal/journal-disposal.json")
    need(receipt["attempt"] == spec and receipt == read(folder/"attempt-receipt.json") and
         receipt["registration_sha256"] == sha(folder.parents[1]/"registration.json") and
         receipt["exit_code"] == 0 and receipt["host_qdisc_unchanged"] is True and
         transfer["scope"] == spec["scope"] and transfer["key"] == spec["attempt_id"] and
         transfer["archive_sha256"] == sha(archive/"evidence.tar.gz") and
         transfer["manifest_sha256"] == sha(data/"export-receipt.json") and
         disposal["scope"] == spec["scope"] and disposal["attempt_id"] == spec["attempt_id"] and
         disposal["session"] == transfer["session"] and disposal["journal_removed"] is True and
         disposal["transfer_manifest_sha256"] == transfer["manifest_sha256"], "unsigned transfer or journal")
    seals = {n:sha(folder/n) for n in ("passport.json", "attempt-receipt.json", "analysis.json",
                                      "journal/journal-disposal.json", "archive/verified-transfer.json")}
    if spec["profile"] == "instrumented":
        seals["observer-replay/summary.json"] = sha(folder/"observer-replay/summary.json")
    return dict(seals=seals, registration=receipt["registration_sha256"], qualification=False)


def extract(folder, spec):
    need(bind_attempt(folder, spec) == read(folder/"repeat-seal.json"), "attempt changed")
    result = read(folder/"analysis.json")
    need(result["status"] in ("verified", "not_admitted") and not result["qualification"]
         and result["attempt_id"] == spec["attempt_id"] and result["sensors"] == spec["sensors"] and
         result["export_manifest_sha256"] == sha(folder/"archive/data/export-receipt.json")
         and result["fixed_owners"]["reference_sha256"] == spec["reference_sha256"]
         and not result.get("prime_stops"), "technical stop or invalid export")
    key = spec["cell"]
    summary = dict(attempt=spec["attempt_id"], cell=key, profile=spec["profile"],
                   replicate=spec["replicate"], slot=spec["slot"], status=result["status"],
                   analysis_sha256=sha(folder/"analysis.json"), seal_sha256=sha(folder/"repeat-seal.json"),
                   archive_sha256=read(folder/"archive/verified-transfer.json")["archive_sha256"],
                   measured=len(spec["order"])*spec["operations_per_block"], warmup=len(spec["order"])*spec["warmup_operations"],
                   cpu_ticks=result["cpu_ticks_by_arm"], cpu_by_process=result["cpu_ticks_by_process"],
                   p99=result["six_p99"], network_samples=len(result["traffic"]["samples"]),
                   block_probes=result["traffic"]["block_counts"],
                   coverage=[b["sensor_coverage"] for b in result["blocks"]])
    need(len(result["blocks"]) == len(spec["order"]) and
         all(row["block"] == i and row["arm"] == spec["order"][i] for i,row in enumerate(result["blocks"])) and
         all(row[phase]["planned"] == row[phase]["issued"] == row[phase]["reaped"]
             == spec["operations_per_block" if phase == "measurement" else "warmup_operations"]
             and row[phase]["passed"] and not row[phase]["terminal_failures"] and not row[phase]["unissued"]
             for row in result["blocks"] for phase in ("warmup","measurement")), "incomplete GET window")
    if spec["stage"] == "observation":
        summary["gates"] = result["marker_admission"]
        need(pc.full_comparison(result, result, spec, spec, "AB") == summary["gates"]["marker_effect"],
             "marker verdict changed")
    if spec["profile"] == "instrumented":
        observe = read(folder/"observer-replay/summary.json")
        need(observe["export_sha256"] == result["export_manifest_sha256"] and
             result["observer"]["summary_sha256"] == sha(folder/"observer-replay/summary.json")
             and set(observe["technical_reasons"]) <= pc.BRANCH_FAILURES | {
                 "c1_b_positive_control_missing_resolved_window_update_pause"}, "technical observer failure")
        summary.update(observer=observe["marked_arm"], stops=observe["technical_reasons"])
        if spec["stage"] == "observation" and key == "b-linux-both":
            if summary["observer"]["strict_tail"]["categories"].get("strict", 0) <= 24:
                summary["status"] = "not_admitted"
                summary["stops"].append("insufficient_positive_control")
    if spec["stage"] == "calibration":
        need(summary["status"] == "verified", "failed short calibration")
        storage = result["storage"]
        raw = sum(v["bytes"] for v in read(folder/"archive/data/export-receipt.json")["files"].values())
        summary["peak"] = dict(cell=key, raw=raw, temp=storage["retained_tmpfs_allocated_bytes"],
                               persistent=storage["maximum_ext4_consumed_bytes"],
                               free=storage["minimum_ext4_free_bytes"], mem=storage["minimum_tmpfs_free_bytes"])
    return result,summary


def skipped(row, reason):
    return dict(attempt=row["attempt_id"], slot=row["slot"], cell=row["cell"], profile=row["profile"],
                replicate=row["replicate"], status="unissued", dependency=reason, qualification=False)


def evaluate(work, plan, handles, end, issue=False):
    rows, comparisons, blocked, preceding = [], [], {}, None
    profiles = {}
    step = plan["step"]
    need(0 <= end <= len(plan["schedule"]), "prefix out of bounds")
    if issue:
        need(end == len(plan["schedule"]), "only full registered series")
    for item in plan["schedule"][:end]:
        slot = item["slot"]
        key = item["cell"]
        active, idx, scope, spec = handles[slot]
        folder = scope/"attempts"/spec["attempt_id"]
        need(all(spec[n] == v for n,v in item.items()), "attempt order")
        if step == "pair" and key in blocked:
            decision = skipped(item,blocked[key])
            if issue and not folder.exists():
                folder.mkdir()
                save(folder/"unissued.json",decision)
                print("withheld",spec["attempt_id"],blocked[key],flush=True)
            need({x.name for x in folder.iterdir()} == {"unissued.json"} and
                 read(folder/"unissued.json") == decision, "withheld row cannot be replaced")
            rows.append(decision)
            continue
        if issue and not folder.exists():
            actual = {f.name for j,(_,_,where,earlier) in handles.items() if j < slot and where == scope
                      for f in [where/"attempts"/earlier["attempt_id"]] if f.is_dir()}
            need(actual == {p.name for p in (scope/"attempts").iterdir()}, "non-contiguous issue")
            need(sha(PROTOCOL) == PIN and check_local(work) == plan["local_sha256"], "changed admission")
            active.registered_slot = idx
            code = active.launch(work,spec["scope"],idx,idx)
            need(code in (0,3), "unclassified launch stop")
            save(folder/"repeat-seal.json", bind_attempt(folder,spec))
        report, entry = extract(folder, spec)
        if preceding:
            need(c.check.utc_stamp(preceding) <= c.check.utc_stamp(report["started_utc"]), "overlapping runs")
        preceding = report["finished_utc"]
        rows.append(entry)
        if entry["status"] != "verified":
            blocked.setdefault(key, item["attempt_id"])
            continue
        if step != "pair":
            continue
        if slot % 2 == 0:
            profiles[key] = (report,spec)
            continue
        other = profiles.pop(key)
        need(other[1]["slot"] == slot-1 and other[1]["order"] == spec["order"] and
             other[1]["replicate"] == spec["replicate"] and other[1]["profile"] != spec["profile"],
             "unmatched adjacent profiles")
        (before,base),(after,candidate) = (other,(report,spec)) if spec["profile"]=="instrumented" else ((report,spec),other)
        tests = {arm:pc.full_comparison(before,after,base,candidate,arm*2) for arm in "AB"}
        comparisons.append(dict(cell=key,replicate=spec["replicate"],arms=tests,positions=[slot-1,slot]))
        if not all(t["passed"] for t in tests.values()):
            blocked[key] = "profile_effect_"+spec["attempt_id"]
    for active,_,folder,_ in handles.values():
        expected = {s["attempt_id"] for _,_,q,s in handles.values() if q == folder and s["slot"] < end}
        need(expected == {p.name for p in (folder/"attempts").iterdir()}, "unexpected attempt directory")
    complete = end == len(plan["schedule"])
    eligible, forecast_result = [], None
    if complete:
        eligible = [cell for cell in CELLS if any(x["cell"] == cell for x in rows) and cell not in blocked
                    and (step=="short" or cell in BOTH)]
        if step in SHORT:
            forecast_result = forecast([x["peak"] for x in rows])
        if step == "pair":
            need(all(sum(p["cell"] == k for p in comparisons)==2 for k in eligible),
                 "missing profile comparison")
    return dict(scope=plan["scope"], step=step, previous=plan["previous"], complete=complete, rows=rows,
                blocked=blocked, comparisons=comparisons, eligible=eligible, forecast=forecast_result,
                registration_sha256=sha(work/plan["scope"]/"registered.json"), qualification=False)


def summarize(work, scope, final=True):
    plan, handles = opened(work,scope)
    end = len(handles)
    if not final:
        end = next((i for i in range(len(handles)) if not
                    (handles[i][2]/"attempts"/handles[i][3]["attempt_id"]).is_dir()),len(handles))
    return evaluate(work,plan,handles,end)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--step", choices=STEPS)
    parser.add_argument("--previous")
    parser.add_argument("action", choices=("plan","prepare","run","check","results","prefix"))
    args = parser.parse_args()
    work = WORK.resolve()
    scope = args.scope
    if args.action in ("plan","prepare"):
        plan = make(work,scope,args.step,args.previous)
        if args.action == "prepare":
            prepare(work,plan)
        print(json.dumps(plan,sort_keys=True))
    elif args.action == "check":
        plan, handles = opened(work,scope)
        print("checked",len(handles), "registered launches", flush=True)
    elif args.action == "run":
        plan, handles = opened(work,scope)
        out = work/scope
        need(not (out/"results.json").exists(), "closed sequence")
        report = evaluate(work, plan, handles, len(handles), issue=True)
        save(out/"results.json",report)
        print("completed",scope,len(report["rows"]),report["eligible"],report["blocked"])
    else:
        verified = summarize(work,scope,args.action=="results")
        if args.action == "results":
            need(verified==read(work/scope/"results.json"), "replay differs")
        print(json.dumps(verified,sort_keys=True))


if __name__ == "__main__":
    main()

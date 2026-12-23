"""Reproduce the §164 rate experiment locally from archived receipts. No server starts."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import statistics
import sys

from profiles import LAB, TAGS, settings, binding, check, digest, read
from validate import controls
from view import render
from pressure import summarize as pressure
import flow
from overlap import summarize, paired
from audit.audit_rate import audit

sys.path.insert(0,str(LAB/"control"))
import blocks
import resources


NAMES = ("rates.json","matched.json","latency.json","windows.csv","queues.csv","resources.json","overview.html","pressure.json")
COUNTS = {"all":49152, "slot_0":16500, "slot_1":16324}
POPS = {"all":"all","slot_0":"follower_slot_0","slot_1":"follower_slot_1"}


def emit(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value,f,indent=2,sort_keys=True,ensure_ascii=False)
        f.write("\n")


def table(path, rows):
    check(rows, "missing window table")
    with path.open("x",encoding="utf-8",newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def ticks(r, interval):
    return sum(r[interval].values())


def window(tag, observed, native):
    x = native["all"]["p99"]
    row = dict(tag=tag, block=observed["index"], phase=observed["phase"], arm=observed["arm"],
               complete=native["native_passed"], successful=native["successful"], failed_id=native["failure_id"],
               peak=native["peak_active"], active_at_end=native["active_at_window_end"],
               start_mono_ns=native["clock_start_mono_ns"], issue_ns=native["window_end_ns"],
               drain_ns=native["drain_end_ns"]-native["window_end_ns"])
    for key in ("id","slot","total_ns","before_sdk_ns","sdk_ns","producer_lag_ns","done_to_reap_ns"):
        row["rank_"+key] = x[key] if x else None
    for role,process in observed["process"].items():
        for interval in ("issue","drain","total"):
            row[f"{role}_{interval}_ticks"] = ticks(process,interval)
    for name in ("grid0","grid1","grid2","timer"):
        thread = observed["scheduler"].get(name)
        for period in ("issue","drain"):
            for key in ("runtime_ns","delay_ns"):
                row[f"{name}_{period}_{key}"] = thread[period][key] if thread else None
    row["missing"] = "|".join(observed["missing"])
    return row


def intervals(tag, result):
    for block in result["blocks"]:
        phase = block["measurement"]
        if not phase:
            continue
        slices = [("regular",x) for x in phase["intervals"]]
        if phase["final_500ms"] is not None:
            slices.append(("last500",phase["final_500ms"]))
        for kind,slice_ in slices:
            for slot in slice_["slots"][:3]:
                sdk = slot["sdk"]
                check(sdk["pending_start"]+sdk["starts"]-sdk["replies"] == sdk["pending_end"],
                      "slice conservation")
                yield dict(tag=tag,block=block["index"],arm=block["arm"],complete=phase["native_passed"],
                           kind=kind,begin_ns=slice_["begin_ns"],end_ns=slice_["end_ns"],slot=slot["slot"],
                           **sdk,active_end=slot["after"]["active"],**slot["after"]["stages"])


def admission(observed, evaluated, phases):
    """Use one independent start-to-reply ordering, compare with the tester on all six ranks."""
    pairs, cpu = {}, {}
    for key,n in COUNTS.items():
        pairs[key] = {}
        for metric in flow.METRICS:
            pop = [observed["arms"][arm]["ranks"][key][metric] for arm in "AB"]
            check(all(r["count"]==n for r in pop), "arm count")
            a,b = [r["p99"][metric] for r in pop]
            row = dict(count=n, a_ns=a, b_ns=b, passed=a>0 and 20*abs(b-a)<=a)
            check(evaluated["ranks"][POPS[key]][metric] == row, "rank differs from independent audit")
            pairs[key][metric] = row
    for arm in "AB":
        rows = [r for r in phases if r["phase"]=="measurement" and r["arm"]==arm]
        check(len(rows)==4, "incomplete CPU windows")
        cpu[arm] = {role:sum(ticks(r["process"][role],"total") for r in rows) for role in resources.ROLES}
    a,b = [sum(cpu[k].values()) for k in "AB"]
    passed = sum(v["passed"] for group in pairs.values() for v in group.values())
    cpu_pass = a > 32 and 5*(b+32) <= 6*(a-32)
    check([a,b] == evaluated["cpu_totals"] and passed == evaluated["p99_passed"] and
          cpu_pass == evaluated["cpu_pass"] and (evaluated["status"]=="verified") == (cpu_pass and passed==6),
          "admission differs")
    return dict(ranks=pairs, cpu_ticks=cpu, cpu_totals=[a,b], ranks_passed=passed, cpu_passed=cpu_pass)


def summarize_case(d, dest, spec, evaluated, windows, queues, timings):
    tag = spec["tag"]
    print(tag,evaluated["status"],flush=True)
    check(tag==evaluated["tag"] and evaluated["status"] not in ("controller_stop","unissued"), "missing case")
    raw = d/"runs"
    side = read(raw/(tag+".json"))
    receipt = side["receipt"]
    check(receipt["reference_sha256"]==spec["reference_sha256"] and
          receipt["rate"]==spec["rate"] and receipt["rate_percent"]==spec["rate_percent"],"receipt rate")
    result = dict(spec,status=evaluated["status"],archive_sha256=side["sha256"],
                  native_exit=receipt["native_exit"],space=receipt["min_space"])
    forecast = blocks.audit_run(raw,tag)
    emit(dest/(tag+"-blocks.json"),forecast)
    observed = flow.analyze(raw,tag)
    check(forecast["archive_sha256"]==observed["archive_sha256"]==evaluated["archive_sha256"],
          "primary archive mismatch")
    result["attempted_blocks"] = len(observed["blocks"])
    result["complete_blocks"] = sum(b["native_passed"] for b in observed["blocks"])
    result["measured"] = result["warmup"] = 0
    if not observed["blocks"]:
        check(evaluated["status"]=="startup_stop" and not observed["complete"], "unexpected empty run")
        result["startup"] = {k:evaluated[k] for k in ("startup_term","error") if k in evaluated}
        return result, observed
    timing = resources.analyze(raw/(tag+".tar.gz"),forecast)
    timings.append(timing)
    result["peak"] = 0
    result["negative_clock_residuals"] = 0
    check(len(timing["phases"])==len(evaluated["windows"]), "missing phase")
    for record,w in zip(timing["phases"],evaluated["windows"],strict=True):
        i,period = record["index"],record["phase"]
        g = forecast["blocks"][i]["phases"][period]
        check(w["block"]==i and w["phase"]==period and g["successful"]==w["successful"]==g["reaped"] and
              g["quickack"]["value_matches_observed"] and g["peak_active"]==w["peak"], "work census")
        check(not record["missing"] and record["native_cpu_passed"], "scheduler evidence incomplete")
        check(sum(w["cpu_ticks"].values())==sum(ticks(x,"total") for x in record["process"].values()),
              "process CPU mismatch")
        windows.append(window(tag,record,g))
        result["negative_clock_residuals"] += len(record["clock_bridge"]["negative_ticket_residuals"])
        result["warmup" if period=="warmup" else "measured"] += g["successful"]
        if period=="measurement":
            result["peak"] = max(result["peak"],g["peak_active"])
        if g["failures"]:
            refusal, = g["failures"]
            check(not observed["complete"] and refusal["kind"]=="in_flight_limit" and not refusal["admitted"]
                  and refusal["limit"]==g["peak_active"]==1024 and g["released"]==g["successful"]+1
                  and g["successful"]==refusal["id"], "unknown refusal")
            q = refusal["queue"]
            result["stop"] = dict(index=i, period=period, id=refusal["id"], stages=q["stages"],
                                  slots=q["active_by_slot"], stages_by_slot=q["stages_by_slot"],
                                  age_ns=q["age_max_ns"], cutoff_ns=q["at_ns"], drain_ns=q["drain_from_window_end_ns"],
                                  thresholds=q["thresholds"])
            if period=="measurement":
                p = observed["blocks"][i]["measurement"]
                check([r["active"] for r in p["issue_end_slots"][:3]]==q["active_by_slot"], "queue membership")
                check(sum(q["stages"].values())==sum(q["active_by_slot"])==1024, "cutoff balance")
                if p["final_500ms"]:
                    result["stop"]["last_500ms"] = [s["sdk"] for s in p["final_500ms"]["slots"][:3]]
    queues.extend(intervals(tag,observed))
    if observed["complete"]:
        check((result["measured"],result["warmup"])==(98304,8192) and len(timing["phases"])==16,
              "bad denominator")
        result["admission"] = admission(observed,evaluated,timing["phases"])
    else:
        check(evaluated["status"]=="technical_stop" and "stop" in result, "unclassified native failure")
    return result,observed

def paired_summary(matches):
    rows = [r for pair in matches for r in pair["blocks"]]
    result = dict(blocks=len(rows), common_ids=sum(r["n"] for r in rows),
                  full_windows=sum(r["full"]["full_window"] and r["half"]["full_window"] for r in rows),
                  full_pairs=sum(pair["full_pair"] for pair in matches))
    for prop in ("p99_ns","older_count","max_single_slot","max_half_second_deficit"):
        available = [r for r in rows if prop in r["full"] and prop in r["half"]]
        if not available:
            continue
        result[prop] = dict(n=len(available),
                            lower_at_half=sum(r["half"][prop]<r["full"][prop] for r in available),
                            equal=sum(r["half"][prop]==r["full"][prop] for r in available),
                            higher_at_half=sum(r["half"][prop]>r["full"][prop] for r in available),
                            full_median=statistics.median(r["full"][prop] for r in available),
                            half_median=statistics.median(r["half"][prop] for r in available))
    return result


def combined(runs, matches, witness, ref):
    levels = {}
    for rate in (100,50):
        rows = [r for r in runs if r["rate_percent"]==rate]
        check(len(rows)==4, "incomplete level registration")
        complete = [r["admission"] for r in rows if "admission" in r]
        statuses = dict(Counter(r["status"] for r in rows))
        check(statuses==ref["statuses"][str(rate)],"inconsistent series outcome")
        arms = [arm for x in witness if x["rate_percent"]==rate for arm in x.get("arms",{}).values()]
        check(len(arms)==len(complete)*2,"wrong tail cohort")
        levels[str(rate)] = dict(status=statuses,complete=len(complete),accepted=statuses.get("verified",0),
                                ranks_passed=sum(r["ranks_passed"] for r in complete),
                                cpu_passed=sum(r["cpu_passed"] for r in complete),
                                successful_measurements=sum(r["measured"] for r in rows),
                                successful_warmups=sum(r["warmup"] for r in rows),
                                attempted_blocks=sum(r["attempted_blocks"] for r in rows),
                                complete_blocks=sum(r["complete_blocks"] for r in rows),
                                complete_arm_tails={name:sum(arm[name] for arm in arms) for name in
                                    ("tail","earlier","ties","pre_dominant","overlap_dominant",
                                     "residual_dominant","earlier_outlasted","sdk_dominant")},
                                complete_tail_slots=[sum(arm["by_slot"][s] for arm in arms) for s in range(3)])
    check((levels["100"]["accepted"]==4) == ref["original_control_admitted"],"full decision mismatch")
    return dict(qualification=False, registration_sha256=ref["registration_sha256"],
                levels=levels, same_round=paired_summary(matches), runs=runs)


def main(root,dest):
    dest.mkdir(parents=True)
    d = root/"target/od7-pipeline-075/section-164"
    folder = root/"docs/testing/imap/0.75/od7-local-164"
    certificate = controls(root)
    check(certificate==read(d/"preflight.json"),"preflight evidence differs")
    reg = d/"registration.json"
    cases = read(reg)["cases"]
    check({f.name for f in (d/"runs").iterdir()} == {tag+ext for tag in TAGS for ext in (".json",".tar.gz")},
          "run inventory differs")
    print("checking independent ranks, clocks and registrations",flush=True)
    independent = audit(d,d.parent/"section-161",reg)
    emit(dest/"independent.json",independent)
    if (d/"tester/audit-01.json").is_file():
        check(independent == read(d/"tester/audit-01.json"), "tester output mismatch")
    results, matched, witness, phases, windows, queues = [], [], [], [], [], []
    for pos in range(0,len(cases),2):
        pair = {}
        for i in (pos,pos+1):
            result,current = summarize_case(d,dest,cases[i],independent["rows"][i],windows,queues,phases)
            results.append(result)
            info = summarize(current)
            witness.append(info)
            pair[result["rate_percent"]] = current
            emit(dest/(current["tag"]+"-flow.json"),flow.public(current))
        comparison = flow.matched(pair[100],pair[50])
        matched.append(paired(pair[100],pair[50],comparison))
        emit(dest/f"round-{1+pos//2}-common.json",comparison)
    summary = combined(results,matched,witness,independent)
    emit(dest/"rates.json",summary)
    emit(dest/"matched.json",matched)
    emit(dest/"latency.json",witness)
    emit(dest/"resources.json",phases)
    table(dest/"queues.csv",queues)
    table(dest/"windows.csv",windows)
    emit(dest/"pressure.json",pressure(dest))
    render(dest)
    for name in NAMES:
        expected = folder/name
        if expected.exists():
            check(digest(expected)==digest(dest/name), "published file differs "+name)
        print(name,digest(dest/name),flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root",type=Path)
    cli.add_argument("fresh_output",type=Path)
    args = cli.parse_args()
    main(args.root.resolve(),args.fresh_output)

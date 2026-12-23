"""Join process and service evidence. No predictions for unobserved loads."""
from collections import Counter,defaultdict
from pathlib import Path
import argparse
from statistics import median
from receipts import RATE, check, read, table, emit
from compare import indexed, rows

PROFILES=["U","V-plain","V-probe","R100","R50","C1","C2","P-base","P-off","CAL"]


def interval(xs):
    return [min(xs),max(xs)] if xs else [None,None]


def join_phases(cpu,flow):
    slots=defaultdict(list)
    for r in rows(flow,"positions"):
        slots[r["tag"],r["block"],r["phase"]].append(r)
    samples=rows(cpu,"phases")
    check(len(slots)==len(samples),"phase set")
    for w in samples:
        key=(w["tag"],w["block"],w["phase"])
        by_slot=slots[key]
        check(sorted(r["slot"] for r in by_slot)==["0","1","2"],"slot roster")
        for r in by_slot:
            check(w["profile"]==r["profile"] and w["peak"]==r["peak_all_slots"] and
                  w["stop_id"]==r["refusal_id"] and w["issue_ns"]==r["issue_end_ns"] and
                  r["phase_complete"]==str(bool(int(w["complete"]))),"phase metadata")
        for r in by_slot:
            r["total_sdk"]=int(r["start_count"])+int(r["sdk_starts_draining"])
            check(r["total_sdk"]==int(r["reply_count"])+int(r["sdk_replies_draining"])==
                  int(r["admit_count"]),"slot permits, starts and replies")
        check(sum(r["total_sdk"] for r in by_slot)==int(w["admitted"]) and
              sum(int(r["sdk_replies_draining"]) for r in by_slot)==int(w["late_replies"]) and
              sum(int(r["reap_count"]) for r in by_slot)==int(w["reaped_in_issue"]) and
              sum(int(r["active_at_end_issue"]) for r in by_slot)==int(w["active_at_end_issue"]),
              "mismatched issue or drain")
        ends={int(r["elapsed_ns"]) for r in by_slot}
        check(len(ends)==1 and min(ends)>=int(w["drain_end_ns"]),"last reap after phase")
        w["after_reap_ns"]=ends.pop()-int(w["drain_end_ns"])
    return samples,slots


def describe(cpu,flow,out):
    phases,slots=join_phases(cpu,flow)
    cases=read(cpu/"cases.json")
    samples=rows(flow,"windows")
    profiles=rows(flow,"profiles")
    loo=rows(flow,"leave-one-out")
    growth=rows(flow,"growth")
    ticks=rows(cpu,"ticks")
    full=[r for r in cases if r["status"]=="complete"]
    measured=[r for r in phases if r["phase"]=="measurement" and r["profile"]!="CAL"]
    check(len(full)==9 and len(measured)==119,"unexpected full profile census")
    catalog=[]
    roles=[]
    positions=[]
    activity=defaultdict(lambda:defaultdict(dict))
    for group in PROFILES:
        selected=[c for c in cases if c["profile"]==group]
        started=[c for c in selected if c.get("blocks")]
        done=[c for c in started if c["status"]=="complete"]
        profile=group
        catalog.append(dict(profile=group,registered=len(selected),started=len(started),
            complete_pairs=len(done),stops=sum(c["status"]=="capacity_stop" for c in started),
            started_blocks=sum(c["blocks"] for c in started),finished_blocks=sum(c["complete_blocks"] for c in started),
            cpu_pass=sum(c["cpu_all"] for c in done),p99_pass=sum(c["p99_passes"]==6 for c in done),
            minimum_free=min(c["measurement_headroom"] for c in started),
            complete_pair_min_free=min((c["measurement_headroom"] for c in done),default=None),
            maximum_warmup_peak=max(1024-c["warmup_headroom"] for c in started)))
        for phase in ("warmup","measurement"):
            cohort=[p for p in phases if p["profile"]==group and p["phase"]==phase]
            for slot in range(3):
                who=[next(x for x in slots[p["tag"],p["block"],phase] if int(x["slot"])==slot) for p in cohort]
                picked=[s for s in profiles if s["profile"]==group and s["phase"]==phase and int(s["slot"])==slot]
                counters={r["grid"]:r for r in picked}
                outcomes=[r for r in growth if r["profile"]==group and r["phase"]==phase and
                          int(r["slot"])==slot and r["criterion"]=="gap_resistant"]
                totals=sum(r["total_sdk"] for r in who)
                late=sum(int(r["sdk_replies_draining"]) for r in who)
                record=dict(profile=group,phase=phase,slot=slot,blocks=len(who),starts=totals,late=late,
                            weighted_late_pct=100*late/totals,max_late_pct=100*max(int(r["sdk_replies_draining"])/r["total_sdk"] for r in who))
                for ms in (250,500,900):
                    p="prefix_"+str(ms)+"ms"
                    for key in ("blocks_sampled","arrival_min_hz","arrival_max_hz","completion_min_hz","completion_max_hz"):
                        record[p+"_"+key]=counters[p][key]
                for grid in ("regular","shifted"):
                    item=counters[grid]
                    for key in ("windows","initial_sdk_backlog_windows","continuous_sdk_backlog_windows",
                                "continuous_backlog_completion_min_hz","continuous_backlog_completion_max_hz",
                                "gap_resistant_windows","gap_resistant_with_initial_backlog",
                                "sustained_deficit_positions","sustained_deficit_blocks","max_deficit_duration_ns"):
                        record[grid+"_"+key]=item[key]
                    threshold=1_000_000_000 if grid=="regular" else 1_250_000_000
                    eligible={r["tag"] for r in who if int(r["issue_end_ns"])>=threshold}
                    record[grid+"_positions_with_2_windows"]=len(eligible)
                    episodes=[r for r in outcomes if r["grid"]==grid]
                    pos={r["tag"] for r in episodes}
                    check(pos.issubset(eligible) and len(pos)==int(item["sustained_deficit_positions"]),"eligibility")
                    exclusions=[int(r["sustained_deficit_positions"]) for r in loo if r["profile"]==group
                                and r["phase"]==phase and r["grid"]==grid and int(r["slot"])==slot
                                and r["status"]=="comparable"]
                    mn,mx=interval(exclusions)
                    record[grid+"_loo_min"]=mn
                    record[grid+"_loo_max"]=mx
                    for c in selected:
                        episode=[r for r in episodes if r["tag"]==c["tag"]]
                        activity[c["tag"]][phase][str(slot)+"_"+grid]=(
                            max((int(r["duration_ns"]) for r in episode),default=0)/1e9
                            if c["tag"] in eligible else None)
                roles.append(record)
        for c in selected:
            positions.append(dict(tag=c["tag"],profile=group,status=c["status"],**{
                k:c.get(k) for k in ("blocks","complete_blocks","measurement_headroom","warmup_headroom",
                                     "first_failed_id","measurement_admitted","measurement_replied_in_issue",
                                     "measurement_issue_ns","measurement_drain_ns","cpu_all","p99_passes")},
                 **activity[c["tag"]]["measurement"]))
    table(out/"suitability.csv",catalog)
    table(out/"roles.csv",roles)
    table(out/"by-position.csv",positions)
    table(out/"phase-boundaries.csv",phases)
    # First block vs the pool of started blocks. Only include actually covered common 900 ms windows.
    cuts=[]
    for group in PROFILES:
        obs=[s for s in samples if s["grid"]=="prefix_900ms" and s["phase"]=="measurement" and s["profile"]==group]
        for n in range(8):
            group_rows=[s for s in obs if int(s["block"])==n]
            for slot in range(3):
                here=[s for s in group_rows if int(s["slot"])==slot]
                arriving=[int(s["start_count"])/.9 for s in here]
                returned=[int(s["reply_count"])/.9 for s in here]
                cuts.append(dict(profile=group,block=n,slot=slot,positions=len(here),
                                 first_start_min=min(arriving,default=None),first_start_max=max(arriving,default=None),
                                 first_reply_min=min(returned,default=None),first_reply_max=max(returned,default=None)))
    table(out/"coverage.csv",cuts)
    gaps=[r["after_reap_ns"] for r in phases]
    cpu_readings=[r for r in ticks if r["phase"]=="measurement" and r["profile"]!="CAL"]
    offsets={k:interval([int(row[k]) for row in cpu_readings]) for k in
             ("before_begin_offset_ns","before_end_offset_ns","issue_begin_offset_ns","issue_end_offset_ns")}
    def schedule(fraction):
        rate=RATE*fraction
        return dict(rate=rate,role_share=[rate*n/49152 for n in (16500,16324,16328)],
                    minimum_s=8*(12287+1023)/rate)
    report=dict(phases=len(phases),after_reap_ns=[min(gaps),median(gaps),max(gaps)],long_measurement_offsets_ns=offsets,
                measured_blocks=len(measured),long_measurements=sum(int(p["successful"]) for p in measured),
                long_warmups=sum(int(p["successful"]) for p in phases if p["phase"]=="warmup" and p["profile"]!="CAL"),
                completed_blocks=sum(int(p["complete"]) for p in measured),cpu_ok=sum(r["cpu_all"] for r in full),
                whole_pairs=len(full),rank_checks_passed=sum(r["p99_passes"] for r in full),
                full_issue_ticks={},maximum_duration_s={},schedules={})
    for name in ("generator","member0","member1","member2","sum"):
        category=[r for r in rows(cpu,"cpu") if r["scope"]=="full" and r["process"]==name]
        report["full_issue_ticks"][name]={k:interval([int(r[k]) for r in category]) for k in ("a","b","margin")}
    for label,frac in [("native",1),("half",.5),("third",1/3),("quarter",.25)]:
        report["schedules"][label]=schedule(frac)
    for group in ("R100","R50"):
        from datetime import datetime
        elapsed=[(datetime.fromisoformat(r["finished"])-datetime.fromisoformat(r["started"])).total_seconds()
                 for r in full if r["profile"]==group]
        report["maximum_duration_s"][group]=max(elapsed)
    emit(out/"analysis.json",report)
    for profile in PROFILES:
        print(next(r for r in catalog if r["profile"]==profile))


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("cpu",type=Path)
    cli.add_argument("flow",type=Path)
    cli.add_argument("out",type=Path)
    a=cli.parse_args()
    a.out.mkdir(exist_ok=False)
    describe(a.cpu,a.flow,a.out)

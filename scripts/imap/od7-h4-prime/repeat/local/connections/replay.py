"""Reproduce the two-width comparison from verified local archives without a live cluster."""
import argparse
from collections import Counter
from pathlib import Path
from statistics import median
import sys

from design import LAB, TAGS, check, digest, read
from preflight import controls
from comparison import compact, match, summary
import lanes
import flow
sys.path.insert(0,str(LAB))
sys.path.insert(0,str(LAB/"rate"))
from rate.offline import emit, table, summarize_case

sys.path.insert(0,str(Path(__file__).parent / "verify"))
from audit_connections import audit


PUBLIC = ("connections.json","matched.json","ranks.json","windows.csv","queues.csv","lanes.csv",
          "sessions.json","resources.json","overview.html")


def compact_groups(raw):
    keys = ("slots","lanes","all")
    return compact({k:raw[k] for k in keys})


def rank_value(group, metric="reply_from_schedule"):
    x=group["p99"][metric]
    return x[metric] if x is not None else None


def analyze_width(dest, case, run, independent, windows, channels):
    tag=case["tag"]
    width=case["connections_per_slot"]
    timeline=dict(tag=tag,width=width,phases=[],arms={})
    sets={"A":[],"B":[]}
    phases=[r for r in windows if r["tag"]==tag and r["phase"]=="measurement"]
    for block in run["blocks"]:
        phase=block["measurement"]
        if not phase:
            continue
        i=block["index"]
        rows=phase["observations"]
        meta=next(w for w in phases if w["block"]==i)
        observed=next(w for w in independent["windows"] if w["phase"]=="measurement" and w["block"]==i)
        check(i==len(timeline["phases"]) and len(rows)==meta["successful"]==phase["successes"],
              "measurement not contiguous")
        sets[block["arm"]].append(rows)
        data=lanes.describe(rows,width,phase["issue_end_ns"])
        check(rank_value(data["all"])==meta["rank_total_ns"],"p99 mismatch")
        routes={(g["slot"],g["lane"]):g["successful"] for g in observed["lanes"]}
        check(routes=={(g["slot"],g["lane"]):g["n"] for g in data["lanes"]},"lane counts")
        for interval, expected in zip(data["intervals"],phase["intervals"],strict=True):
            for x,y in zip(interval["slots"],expected["slots"][:3],strict=True):
                check(all(x[name]==y["sdk"][name] for name in
                          ("starts","replies","surplus","pending_end","peak_pending")),"independent interval census")
        sections=[("regular",w) for w in data["intervals"]]
        if data["last_500ms"] is not None:
            sections.append(("last500",data["last_500ms"]))
        for kind,slice_ in sections:
            for lane in slice_["lanes"]:
                channels.append(dict(tag=tag,block=i,arm=block["arm"],kind=kind,
                                     begin_ns=slice_["begin_ns"],end_ns=slice_["end_ns"],**lane))
        cost=sum(meta[r+"_total_ticks"] for r in ("generator","f0","f1","leader"))
        data.update(index=i,arm=block["arm"],peak_active=meta["peak"],full=phase["native_passed"],
                    cpu_ticks=cost, cpu_us_per_get=round(10000*cost/len(rows),6) if rows else None,
                    producer_hz=round((observed["released"]-1)*1e9/observed["span_first_last_emission_ns"],6)
                       if len(rows)>1 and phase["native_passed"] else None,
                    coordinator_hz=round((len(rows)-1)*1e9/(rows[-1]["release_ns"]-rows[0]["release_ns"]),6)
                       if len(rows)>1 and phase["native_passed"] else None)
        timeline["phases"].append(data)
    if run["complete"]:
        for arm,blocks in sets.items():
            ranks=lanes.arm(blocks,width)
            for key,group in (("all",ranks["all"]),("slot_0",ranks["slots"][0]),("slot_1",ranks["slots"][1])):
                for metric in flow.METRICS:
                    check(rank_value(group,metric)==case["admission"]["ranks"][key][metric][arm.lower()+"_ns"],
                          "arm rank differs")
            timeline["arms"][arm]={k:v for k,v in ranks.items() if k!="blocks"}
    emit(dest/(tag+"-lanes.json"), timeline)
    emit(dest/(tag+"-flow.json"),flow.public(run))
    return compact(timeline)


def by_width(width, trials, histories, independent):
    rows=[r for r in trials if r["connections_per_slot"]==width]
    status=dict(Counter(r["status"] for r in rows))
    check(len(rows)==4 and status==independent["statuses"][str(width)], "width status")
    decisions=[r["admission"] for r in rows if "admission" in r]
    cases=[x for x in histories if x["width"]==width]
    arms=[r["all"] for x in cases for r in x["arms"].values()]
    phases=[b for x in cases for b in x["phases"]]
    slices=[t for b in phases for t in b["intervals"] if t["end_ns"]-t["begin_ns"]==500000000]
    full=[b for b in phases if b["full"]]
    check(len(arms)==2*len(decisions), "incorrect full arm count")
    return dict(status=status, complete=len(decisions), admitted=status.get("verified",0),
                passed_ranks=sum(d["ranks_passed"] for d in decisions),passed_cpu=sum(d["cpu_passed"] for d in decisions),
                measured=sum(r.get("measured",0) for r in rows),warmup=sum(r.get("warmup",0) for r in rows),
                measured_blocks=len(phases),full_blocks=len(full),
                cpu_us_per_get=median([x["cpu_us_per_get"] for x in full]) if full else None,
                producer_hz=[min(b["producer_hz"] for b in full),max(b["producer_hz"] for b in full)] if full else [],
                coordinator_hz=[min(b["coordinator_hz"] for b in full),max(b["coordinator_hz"] for b in full)] if full else [],
                slices=len(slices),all_slots_deficit=sum(t["all_slots_deficit"] for t in slices),
                all_lanes_deficit=sum(t["all_lanes_deficit"] for t in slices),
                tail={key:sum(g["tail"][key] for g in arms) for key in
                      ("n","pre_dominant","sdk_dominant","earlier_on_slot","earlier_on_lane",
                       "slot_overlap_dominant","lane_overlap_dominant")})



def replay(root,dest):
    dest.mkdir(parents=True)
    d=root/"target/od7-pipeline-075/section-165"
    docs=root/"docs/testing/imap/0.75/od7-local-165"
    check(controls(root)==read(d/"preflight.json"), "preflight was changed")
    registration=d/"registration.json"
    reg=read(registration)
    check({f.name for f in (d/"runs").iterdir()}=={tag+ext for tag in TAGS for ext in (".json",".tar.gz")},
          "run inventory differs")
    checked=audit(d,d.parent/"section-161",registration)
    emit(dest/"independent.json",checked)
    if (d/"tester/audit-01.json").exists():
        check(checked==read(d/"tester/audit-01.json"), "independent replay drift")
    windows,queues,timings,channels=[],[],[],[]
    results,compared,timelines,sockets=[],[],[],[]
    for start in range(0,8,2):
        pair={}
        for i in (start,start+1):
            spec=reg["cases"][i]
            tag=spec["tag"]
            stamp=read(d/"runs"/(tag+".json"))["receipt"]
            proof=stamp["writers"]
            check(proof==dict(group_empty=True,exit_code=stamp["native_exit"],sent=[],requested=False)
                  and stamp["writers_sha256"]==reg["writers_sha256"] and stamp["placement_handshakes"]==2,
                  "missing clean shutdown or placement")
            row=checked["rows"][i]
            result,run=summarize_case(d,dest,spec,row,windows,queues,timings)
            results.append(result)
            timeline=analyze_width(dest,result,run,row,windows,channels)
            timelines.append(timeline)
            pair[spec["connections_per_slot"]]=timeline,run
            sockets.append(dict(tag=tag,width=timeline["width"],connections=row["connections"],
                                warmed_partition_routes=row["warmed_partition_routes"],
                                phases=[{k:x[k] for k in ("block","phase","successful","lanes")} for x in row["windows"]],
                                writers=proof))
        compared.append(match(pair[1], pair[2]))
    levels={str(width):by_width(width,results,timelines,checked) for width in (1,2)}
    check(checked["original_control_admitted"]==(levels["1"]["admitted"]==4),"original result drift")
    result=dict(qualification=False,registration_sha256=digest(registration),levels=levels,
                results=results,comparison=summary(compared))
    public=[]
    for hist in timelines:
        groups=[]
        for p in hist["phases"]:
            groups.append({k:v for k,v in p.items() if k!="intervals"})
        public.append(dict(hist,phases=groups))
    emit(dest/"connections.json",result)
    emit(dest/"matched.json",dict(rounds=compared,interval_columns=["pending_start","starts","replies","pending_end"]))
    emit(dest/"ranks.json",public)
    emit(dest/"resources.json",timings)
    emit(dest/"sessions.json",sockets)
    table(dest/"windows.csv",windows)
    table(dest/"queues.csv",queues)
    table(dest/"lanes.csv",channels)
    from charts import render
    render(dest,result,compared,timelines)
    for name in PUBLIC:
        if (docs/name).is_file():
            check(digest(docs/name)==digest(dest/name),"published digest changed: "+name)
        print(name,digest(dest/name),flush=True)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root",type=Path)
    cli.add_argument("fresh_output",type=Path)
    args=cli.parse_args()
    replay(args.root.resolve(),args.fresh_output)

"""Recompute process ticks, ID counts, occupancy headroom and the six rank checks for §171."""
import argparse
from collections import Counter
import math
from pathlib import Path
from receipts import catalog, check, emit, table

PROCS=("generator","member0","member1","member2")
COUNTS=[16500,16324,16328]
CLOCKS=("before","window_end","after")
PHASES=("warmup","measurement")


def cpu_gate(a,b):
    # Apply the error allowance exactly once to each complete arm.
    ceiling=(6*a-352)//5
    return dict(a=a,b=b,admits_equal=a>=352,admits_observed=a>32 and b<=ceiling,
                max_b=ceiling,margin=ceiling-b,numerator_slack=6*a-352-5*b)


def compare_rank(a,b,expected):
    check(len(a)==len(b)==expected and expected>0,"rank denominator")
    k=math.ceil(expected*99/100)
    x,y=sorted(a)[k-1],sorted(b)[k-1]
    check(x>0 and y>0,"nonpositive time")
    return dict(n=expected,rank=k,a_ns=x,b_ns=y,passed=20*abs(x-y)<=x)


def clean_counts(n,calibration=False):
    return n==([694,680,674] if calibration else COUNTS)


def tick_sample(phase,roster,alive):
    start=phase["clock"]["start_mono_ns"]
    end=start+phase["window_end_ns"]
    stamps=phase["resources"]
    check(set(stamps)==set(CLOCKS) and all(len(stamps[c])==4 for c in CLOCKS),"process count")
    for pos,(name,ident) in enumerate(zip(PROCS,roster,strict=True)):
        logs=[stamps[c][pos] for c in CLOCKS]
        check(all(r["process"]==ident for r in logs) and
              [r["affinity"] for r in logs]==[{"Ok":"0,5-7"},None,{"Ok":"0,5-7"}],"CPU identity")
        usage=[r["usage"]["Ok"] for r in logs]
        life=alive.setdefault(ident["pid"],usage[0]["start_ticks"])
        check(all(p["start_ticks"]==life for p in usage),"changed PID incarnation")
        for field in ("user_ticks","system_ticks"):
            times=[r[field] for r in usage]
            check(min(times)>=0 and times==sorted(times) and all(type(t) is int for t in times),
                  "invalid counter or regression")
        a,b,c=[r["user_ticks"]+r["system_ticks"] for r in usage]
        edges=[e for r in logs for e in [r["read_begin_mono_ns"],r["read_end_mono_ns"]]]
        check(sorted(edges)==edges and edges[1]<=start<end<=edges[2],"tick boundaries do not bracket issue")
        yield dict(process=name,pid=ident["pid"],start_ticks=life,issue_ticks=b-a,drain_ticks=c-b,
                   before_begin_offset_ns=edges[0]-start,before_end_offset_ns=edges[1]-start,
                   issue_begin_offset_ns=edges[2]-end,issue_end_offset_ns=edges[3]-end,
                   after_begin_offset_ns=edges[4]-end,after_end_offset_ns=edges[5]-end)


def census(piece,plan,rate,width,counts,points):
    phase=piece["phase"]
    reaps={r["id"]:r["reaped_ns"] for r in piece["reaps"]}
    raw=phase["attempts"]
    check(len(reaps)==len(piece["reaps"]) and len(raw)<=phase["planned"] and
          {e["id"] for e in raw}==set(range(len(raw))),"incomplete ID sequence")
    end=piece["window_end_ns"]
    replies=0
    lanes=Counter()
    for e in sorted(raw,key=lambda v:v["id"]):
        i=e["id"]
        check(abs(e["scheduled_ns"]-round(i*1e9/rate))<=1,"deadline spacing")
        if e["permit_ns"] is None:
            check(not piece["passed"] and i==len(raw)-1==phase["first_failure_id"] and
                  e["issue"]=={"kind":"in_flight_limit","limit":1024} and i not in reaps and
                  phase["peak_active"]==1024,"unexpected refusal")
            continue
        slot=e["owner_slot"]
        op=e["primary"]
        check(e["issue"] is None and op["issue"] is None and
              slot==e["endpoint_slot"]==plan[i]["owner"]==plan[i]["endpoint"] and
              plan[i]["id"]==i and e["restore"] is None and
              e["scheduled_ns"]<=e["permit_ns"]<=op["start_ns"]<=op["reply_ns"]<=reaps[i],
              "outcome, route or clock")
        if "connection_lane" in e:
            check(e["connection_lane"]==lanes[slot]%width,"connection assignment")
        lanes[slot]+=1
        counts[slot]+=1
        replies+=int(op["reply_ns"]<=end)
        if points is not None:
            points.append((slot,op["reply_ns"]-e["scheduled_ns"],op["reply_ns"]-op["start_ns"]))
    check(sum(lanes.values())==len(reaps) and len(raw)==len(reaps)+int(not piece["passed"])
          and (not piece["passed"] or len(raw)==phase["planned"]),"permit or completion census")
    active=len(reaps)-sum(t<=end for t in reaps.values())
    check(active==piece["active_at_window_end"] and 0<=active<=phase["peak_active"]<=1024,"issue occupancy")
    return dict(complete=int(piece["passed"]),planned=phase["planned"],attempted=len(raw),admitted=len(reaps),
                successful=len(reaps),replied_in_issue=replies,late_replies=len(reaps)-replies,
                reaped_in_issue=len(reaps)-active,active_at_end_issue=active,peak=phase["peak_active"],
                headroom=1024-phase["peak_active"],stop_id=phase["first_failure_id"],
                unissued=phase["planned"]-len(raw),refused=len(raw)-len(reaps),
                issue_ns=end,drain_end_ns=max(reaps.values()),drain_ns=max(0,max(reaps.values())-end))


def rollup(meta,docs,samples,ticks,arms,decisions,ranks):
    tag=meta["tag"]
    base=dict(tag=tag,profile=meta["profile"])
    calibration=meta["profile"]=="CAL"
    order=meta["order"]
    n=docs["evidence/verdict.json"]["attempted_blocks"]
    roster=docs["evidence/run.json"]["processes"]
    plan=docs["evidence/plan.json"]["slots"]
    alive={}
    measured=[]
    counts={a:[0,0,0] for a in "AB"}
    sample={a:[] for a in "AB"}
    by_arm={a:{c:Counter() for c in ("issue","drain")} for a in "AB"}
    by_phase={p:[] for p in PHASES}
    for i in range(n):
        block=docs[f"evidence/block-{i:03}.json"]
        arm=order[i]
        check(block["index"]==i and block["arm"]==arm and block["generator"]=="linux" and
              not block["marked"] and block["server_marks"] is None and
              (block["passed"] or i==n-1),"block order or legacy marks")
        for ph in PHASES:
            piece=block[ph]
            key=dict(**base,block=i,arm=arm,phase=ph)
            window=census(piece,plan,meta["actual_rate"],meta["connections"],
                          counts[arm] if ph=="measurement" else [0]*3,
                          sample[arm] if ph=="measurement" else None)
            meta_cpu=docs[f"evidence/cpu-block-{i:03}-{ph}.json"]
            check(meta_cpu["window_end_ns"]==window["issue_ns"] and meta_cpu["clock"]==piece["clock"] and
                  meta_cpu["block_index"]==i and meta_cpu["phase"]==ph,"CPU boundary receipt")
            for edge in CLOCKS:
                placement=meta_cpu["boundaries"][edge]
                people=[z["Ok"] for z in placement["reactors"]]
                check([z["pid"] for z in people]==[r["pid"] for r in roster[1:]]
                      and [z["affinity"] for z in people]==["1","2","3"],"reactor placement")
                timer=placement["timer"]["Ok"]
                check(timer["affinity"]=="4" and timer["pid"]==roster[0]["pid"]
                      and timer["tid"]==piece["timer"]["thread"]["tid"],"issuer placement")
            by_phase[ph].append(window)
            samples.append(dict(**key,**window))
            for sensor in tick_sample(piece,roster,alive):
                ticks.append(dict(**key,**sensor))
                if ph=="measurement":
                    for c in ("issue","drain"):
                        by_arm[arm][c][sensor["process"]]+=sensor[c+"_ticks"]
            if ph=="measurement":
                measured.append(dict(**key,**window))
    check(n==len(measured)>0 and all(p["complete"] for p in by_phase["warmup"]),"missing warmup")
    for ph,group in by_phase.items():
        for k in ("issue_ns","drain_ns","admitted","replied_in_issue","late_replies","unissued","refused"):
            meta[ph+"_"+k]=sum(p[k] for p in group)
        meta[ph+"_headroom"]=min(p["headroom"] for p in group)
    meta.update(blocks=n,complete_blocks=sum(p["complete"] for p in measured),not_started=len(order)-n,
                first_failed_id=measured[-1]["stop_id"])
    both=True
    for a in "AB":
        rows=[r for r in measured if r["arm"]==a]
        for c in ("issue","drain"):
            counter=by_arm[a][c]
            counter["sum"]=sum(counter.values())
        whole=(len(rows)==(2 if calibration else 4) and all(p["complete"] for p in rows))
        check(whole==clean_counts(counts[a],calibration),"wrong arm size")
        both=both and whole
        arms.append(dict(**base,arm=a,blocks=len(rows),complete_blocks=sum(p["complete"] for p in rows),
                         full_long=whole and not calibration,issue_ns=sum(p["issue_ns"] for p in rows),
                         min_headroom=min((p["headroom"] for p in rows),default=None),
                         slot0=counts[a][0],slot1=counts[a][1],slot2=counts[a][2],
                         **{c+"_"+proc:by_arm[a][c][proc] for c in ("issue","drain")for proc in (*PROCS,"sum")}))
    check(both==(meta["status"] in ("complete","calibration")),"verdict or completion differs")
    if not both:
        return
    scope="calibration_only" if calibration else "full"
    flags=[]
    for proc in (*PROCS,"sum"):
        score=cpu_gate(*(by_arm[a]["issue"][proc] for a in "AB"))
        decisions.append(dict(**base,scope=scope,process=proc,**score,
                              drain_a=by_arm["A"]["drain"][proc],drain_b=by_arm["B"]["drain"][proc]))
        flags.append(score["admits_observed"])
    legacy=cpu_gate(*(sum(v["sum"] for v in by_arm[a].values()) for a in "AB"))
    meta.update(tick_resolution=all(by_arm["A"]["issue"][p]>=352 for p in PROCS),
                cpu_processes=sum(flags[:4]),cpu_aggregate=flags[-1],cpu_all=all(flags),
                aggregate_with_drain=legacy["admits_observed"])
    passing=0
    for name,slot in (("all",None),("F0",0),("F1",1)):
        expected=(2048 if calibration else 49152) if slot is None else counts["A"][slot]
        for j,clock in enumerate(("schedule","sdk"),1):
            values=[[t[j] for t in sample[arm] if slot is None or t[0]==slot] for arm in "AB"]
            z=compare_rank(*values,expected)
            passing+=z["passed"]
            ranks.append(dict(**base,scope=scope,cell=name+"_"+clock,**z))
    meta.update(p99_passes=passing,admitted=bool(not calibration and passing==6 and all(flags)))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",type=Path,required=True)
    opt=parser.parse_args()
    opt.out.mkdir(exist_ok=False)
    rows,samples,ticks,arms,decisions,ranks=[],[],[],[],[],[]
    for meta,docs in catalog():
        print(meta["tag"],meta["status"],flush=True)
        if docs is not None:
            rollup(meta,docs,samples,ticks,arms,decisions,ranks)
        rows.append(meta)
    for name,records in [("roster",rows),("phases",samples),("ticks",ticks),("arms",arms),
                         ("cpu",decisions),("ranks",ranks)]:
        table(opt.out/(name+".csv"),records)
    emit(opt.out/"cases.json",rows)
    print("counts",len(rows),len(samples),len(ticks),len(arms),len(decisions),len(ranks))


if __name__=="__main__":
    main()

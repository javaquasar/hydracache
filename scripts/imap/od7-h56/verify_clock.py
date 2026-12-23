"""Recompute every loopback clock bracket and enumerate technical omissions."""
import argparse
import bisect
from collections import Counter
import json
from pathlib import Path


def check(ok,why):
    if not ok:
        raise ValueError(why)


def verify(d):
    meta=json.loads((d/"tcp.json").read_bytes())
    with (d/"tcp-clock.tsv").open() as f:
        next(f)
        clocks=[tuple(map(int,row.split())) for row in f]
    times=[x[0] for x in clocks]
    check(all(a<b for a,b in zip(times,times[1:])) and all(0<a<=b for t,a,b in clocks),"unordered bridge")
    extra=d/"tcp-clock-all.tsv"
    if extra.exists():
        with extra.open() as f:
            next(f)
            for i,chosen in enumerate(clocks[1:-1]):
                group=[tuple(map(int,next(f).split())) for _ in range(5)]
                check([r[:2] for r in group]==[(i,k) for k in range(5)] and all(r[4]<=r[5] for r in group),
                      f"missing group at {i}")
                pick=min(range(5),key=lambda j: group[j][5]-group[j][4])
                check([j for j in range(5) if group[j][2]]==[pick] and chosen==group[pick][3:],"sample choice differs")
            check(next(f,None) is None,"trailing clock samples")
    limits=[]
    for p in (d/"diag").glob("window-*.json"):
        w=json.loads(p.read_bytes())
        limits.append((w["clock"]["start_mono_ns"],w["drain_completed_observed_mono_ns"],p.stem))
    public=set(json.loads((d/"diag/ports.json").read_bytes())["public"])
    widths=Counter()
    witnesses={}
    count=good=0
    with (d/"tcp-raw.tsv").open() as raw,(d/"tcp.tsv").open() as live:
        next(raw)
        next(live)
        for row in raw:
            count+=1
            stamp,rest=row.split("\t",1)
            wall=int(stamp)
            i=bisect.bisect_right(times,wall)
            check(0<i<len(times),"outside observation range")
            x,y=clocks[i-1:i+1]
            lower=wall+min(x[1]-x[0],y[1]-y[0])
            upper=wall+max(x[2]-x[0],y[2]-y[0])
            if upper-lower>10000 or y[0]-x[0]>100000000:
                entry=witnesses.setdefault(i,{"first":count,"left":x,"right":y,"width_ns":upper-lower,
                    "affected":Counter()})
                entry["last"]=count
                sp,dp=rest.split("\t",2)[:2]
                tag="public" if {int(sp),int(dp)} & public else "member"
                stage=next((k for a,b,k in limits if lower<=b and upper>=a),"between")
                entry["affected"][stage+"/"+tag]+=1
                continue
            check(next(live,None)==f"{lower}\t{upper}\t{rest}",f"row differs at {count}")
            good+=1
            widths[upper-lower]+=1
        check(next(live,None) is None,"trailing normalized rows")
    check(count==meta["captured"]==meta["rows"] and count-good==meta["clock_rejected"] and
          meta["dropped"]==meta["unparsed"]==0 and 2*count==meta["received_by_filter"],"transport counters differ")
    check(max(widths,default=0)==meta["maximum_bridge_width_ns"] and (count==good and count>0)==meta["valid"],
          "incorrect admission")
    return {"raw":count,"accepted":good,"rejected":count-good,"complete":meta["valid"],
            "widest_accepted_ns":max(widths,default=0),"total_clock_observations":len(clocks),
            "five_brackets":extra.exists(),"rejections":witnesses}


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    result=verify(args.data)
    with args.output.open("x") as f:
        json.dump(result,f,indent=2,sort_keys=True)
    print(result["raw"],result["accepted"],result["rejected"])

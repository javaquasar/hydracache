"""Compare §192 call-defined seconds with separate client intervals. Offline only."""
from pathlib import Path
from statistics import median
import argparse
from episodes196 import read, save, require


def rate(a,b):
    return (b-a)*100/a


def summary(block,targets):
    def group(seconds):
        def med(key):
            return median(row["stages"][key]["median"] for row in seconds)
        return dict(n=len(seconds),rate=median(row["n"] for row in seconds),
                    prior_reap=med("prior_reap"),worker=med("worker"),call=med("call"))
    def split(offset):
        active={(i-1+offset)%30+1 for i in targets}
        x,y=[group([r for r in block["seconds"] if (r["second"] in active)==yes])
             for yes in (True,False)]
        return dict(slow=x,rest=y,delta_pct={k:rate(y[k],x[k]) for k in ("rate","prior_reap","worker","call")})
    require(0<len(set(targets))==len(targets)<30 and set(targets)<=set(range(1,31)), "invalid labels")
    actual=split(0)
    # Rotate the entire call-defined set. The client series and durations stay intact.
    shifts=[split(k)["delta_pct"] for k in range(30)]
    def both(d):
        return d["prior_reap"]>0 and d["worker"]>0
    return dict(block=block["block"],target_seconds=targets,**actual,both_higher=both(shifts[0]),
                both_higher_rotations=sum(map(both,shifts)),rotations=shifts)


def analysis(source):
    a=read(source/"episodes-02/episodes.json")
    w=read(source/"windows/analysis.json")
    owners=read(source/"owners/owners.json")
    results=[]
    for i,(b,grid) in enumerate(zip(a["blocks"],w["blocks"],strict=True),1):
        require(i==b["block"]==grid["index"] and len(b["seconds"])==30, "block")
        one=grid["grids"]["second"]
        require(b["common_seconds"]==[x+1 for x in one["coincidence"]["sdk_p50"]["bins"]], "window labels")
        require(all(r["second"]==j and r["n"]==one["bins"][j-1]["all"]["count"]
                    for j,r in enumerate(b["seconds"],1)), "completion alignment")
        r=summary(b,b["common_seconds"])
        r["overlap_pre"]=len(set(b["common_seconds"])&{x+1 for x in one["coincidence"]["before_sdk_p50"]["bins"]})
        results.append(r)
    for i,(p,y) in enumerate(zip(a["pairs"],owners["pairs"],strict=True)):
        for j,k in enumerate(("first","second")):
            require(p["common"][k]["p99"]==y["common"]["arms"][j]["p99_total_ns"]
                    and a["blocks"][i*2+j]["total"]["p99"]==y["full"][j]["p99_total_ns"],"p99")
    pauses=[p for b in a["blocks"] for p in b["pauses"]]
    return dict(release_eligible=False,client=results,pre_overlap=sum(r["overlap_pre"] for r in results),
                observed=sum(r["both_higher"] for r in results),
                rotation_mean=sum(r["both_higher_rotations"] for r in results)/30,
                n_over5=len(pauses),majority_call=sum(2*p["stages"]["call"]>p["total"] for p in pauses),
                nearest_reserve_ns=min(p["nearest_reserve_stamp_ns"] for p in pauses))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source",type=Path)
    parser.add_argument("out",type=Path)
    args=parser.parse_args()
    save(args.out,analysis(args.source))

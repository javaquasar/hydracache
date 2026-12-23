"""Audit actual same-ID tails, block sensitivity and the two independent window readers."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import tarfile

STAGE = Path("target/od7-pipeline-075/section-172")
ROLES = ("F0","F1","L")


def require(ok, label):
    if not ok:
        raise ValueError(label)


def rows(path):
    with path.open(encoding="utf-8-sig",newline="") as stream:
        return list(csv.DictReader(stream))


def write(path, records):
    with path.open("x", encoding="utf-8", newline="") as stream:
        w=csv.DictWriter(stream, fieldnames=records[0].keys(), lineterminator="\n")
        w.writeheader()
        w.writerows(records)


def crosscheck(primary, other):
    reference=rows(other/"flow-windows-01.csv")
    direct=rows(primary/"windows.csv")
    def key(r,begin="begin_ns"):
        return tuple(r[k] for k in ("tag","block","phase","slot","grid",begin,"end_ns"))
    windows={key(r):r for r in direct if r["grid"] in ("regular","shifted") and r["complete_window"]=="True"}
    require(len(windows)==len(reference), "full windows")
    names = dict(admits="admit_count",workers="worker_count",starts="start_count",replies="reply_count",
                 dones="done_count",reaps="reap_count",held_left="pending_left",held_right="pending_right",
                 pending_sdk_left="waiting_sdk_left",pending_sdk_right="waiting_sdk_right",
                 max_gap_ns="longest_gap_ns",robust_deficit="gap_resistant")
    fields=0
    for r in reference:
        w=windows.pop(key(r,"start_ns"))
        for k,v in r.items():
            if k in ("tag","block","phase","slot","grid","start_ns","end_ns"):
                continue
            field=names.get(k,k)
            if field in ("gap_resistant","raw_deficit"):
                v=str(v=="1")
            require(v==w[field],f"{key(w)} {k} {v} vs {w[field]}")
            fields+=1
    require(not windows, "uncompared windows")
    growth=rows(primary/"growth.csv")
    independent=rows(other/"flow-episodes-01.csv")
    episodes={key(r):r for r in growth if r["criterion"]=="gap_resistant"}
    for r in independent:
        w=episodes.pop(key(r,"start_ns"))
        require(all(w[k]==r[k] for k in ("duration_ns","starts","replies","windows")),"episode")
    require(not episodes,"uncompared episodes")
    return dict(windows=len(reference),values=fields,episodes=len(independent),differences=0)


def inspect_run(archive, tag):
    envelope=json.loads((STAGE/"runs"/(tag+".json")).read_bytes())
    with archive.open("rb") as f:
        require(hashlib.file_digest(f,"sha256").hexdigest()==envelope["sha256"],"run hash")
    points=[]
    ticks=[]
    with tarfile.open(archive, "r|gz") as reader:
        for member in reader:
            if not re.fullmatch(r"evidence/block-\d{3}\.json",member.name):
                continue
            b=json.load(reader.extractfile(member))
            w=b["measurement"]
            require(w["passed"] and b["passed"] and len(w["phase"]["attempts"])==12288, "incomplete block")
            resources=w["resources"]
            counters=Counter()
            for a,z in zip(resources["before"],resources["window_end"],strict=True):
                x,y=a["usage"]["Ok"],z["usage"]["Ok"]
                require(a["process"]==z["process"] and x["start_ticks"]==y["start_ticks"], "PID")
                for name in ("user_ticks","system_ticks"):
                    counters[name]+=y[name]-x[name]
            samples=[]
            for e in w["phase"]["attempts"]:
                primary=e["primary"]
                release=e["scheduled_ns"]
                row=(primary["reply_ns"]-release, b["index"],e["id"],e["owner_slot"],b["arm"],
                     primary["start_ns"]-release,primary["reply_ns"]-primary["start_ns"],
                     primary["reply_ns"]>w["window_end_ns"],e["released_ns"]-release)
                samples.append(row)
            points.extend(samples)
            samples.sort()
            rank=(len(samples)*99+99)//100
            ticks.append(dict(tag=tag,block=b["index"],arm=b["arm"],schedule_p99_ns=samples[rank-1][0],
                       sdk_p99_ns=sorted(x[6] for x in samples)[rank-1],
                       user_ticks=counters["user_ticks"],system_ticks=counters["system_ticks"],
                       issue_ticks=sum(counters.values()),peak=w["phase"]["peak_active"],
                       late=sum(x[7] for x in samples),over_500ms_sdk=sum(x[6]>500_000_000 for x in samples)))
    require(len(ticks)==8 and len(points)==98304,"eight measured blocks required")
    return points,sorted(ticks,key=lambda c:c["block"])


def analyze(primary, other, out):
    out.mkdir(exist_ok=False)
    summary=crosscheck(primary,other)
    ranks={(r["tag"],r["cell"]):r for r in rows(primary/"ranks.csv")}
    clocks=rows(primary/"arms.csv")
    tails,contributions,blocks,remove=[],[],[],[]
    for c in rows(primary/"roster.csv"):
        tag=c["tag"]
        if c["status"]!="complete":
            continue
        data,ticks=inspect_run(STAGE/"runs"/(tag+".tar.gz"),tag)
        blocks.extend(ticks)
        for arm in "AB":
            one=[p for p in data if p[4]==arm]
            plan=next(r for r in clocks if r["tag"]==tag and r["arm"]==arm)
            require(sum(r["issue_ticks"] for r in ticks if r["arm"]==arm)==int(plan["issue_sum"]),"aggregated ticks")
            for role in ("all",*ROLES):
                selected=sorted(x for x in one if role=="all" or ROLES[x[3]]==role)
                n=len(selected)
                rank=(99*n+99)//100
                threshold=selected[rank-1][0]
                tail=selected[rank-1:]
                sdk=sorted(x[6] for x in selected)[rank-1]
                if role!="L":
                    for metric,v in (("schedule",threshold),("sdk",sdk)):
                        reference=ranks[tag,role+"_"+metric]
                        require(int(reference[arm.lower()+"_ns"])==v and int(reference["rank"])==rank, "primary p99")
                tails.append(dict(tag=tag,arm=arm,role=role,n=n,rank=rank,schedule_p99_ns=threshold,
                                  sdk_p99_ns=sdk,tail=len(tail),ties=sum(x[0]==threshold for x in selected),
                                  pre_majority=sum(2*x[5]>x[0] for x in tail),sdk_majority=sum(2*x[6]>x[0] for x in tail),
                                  late_in_tail=sum(x[7] for x in tail),sum_ns=sum(x[0] for x in tail),
                                  sdk_ns=sum(x[6] for x in tail),over_500ms_sdk=sum(x[6]>500_000_000 for x in selected)))
                if role=="all":
                    for i,x in enumerate(tail,start=rank):
                        contributions.append(dict(tag=tag,arm=arm,rank=i,block=x[1],id=x[2],role=ROLES[x[3]],
                                             schedule_ns=x[0],release_late_ns=x[8],pre_sdk_ns=x[5],sdk_ns=x[6],late=x[7]))
                    for removed in sorted({x[1] for x in one}):
                        subset=[x for x in selected if x[1]!=removed]
                        i=(99*len(subset)+99)//100-1
                        remove.append(dict(tag=tag,arm=arm,omitted_block=removed,n=len(subset),rank=i+1,
                                           schedule_p99_ns=subset[i][0],sdk_p99_ns=sorted(x[6] for x in subset)[i]))
        print(tag, "rank and CPU totals agree",flush=True)
    for name,data in (("arm-tails",tails),("tail-ids",contributions),("blocks",blocks),("omit-block",remove)):
        write(out/(name+".csv"),data)
    summary.update(arm_roles=len(tails),tail_ids=len(contributions),blocks=len(blocks),omissions=len(remove))
    with (out/"compare.json").open("x",encoding="utf8",newline="\n") as f:
        json.dump(summary,f,sort_keys=True,indent=2)
        f.write("\n")
    print(summary)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("measured",type=Path)
    cli.add_argument("independent",type=Path)
    cli.add_argument("out",type=Path)
    opt=cli.parse_args()
    analyze(opt.measured,opt.independent,opt.out)

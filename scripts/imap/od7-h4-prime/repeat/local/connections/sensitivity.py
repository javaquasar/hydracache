"""Post-run sensitivity: equal first-block prefixes, warmup contrast and equally weighted rounds."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
from statistics import median
import tarfile


def require(condition):
    if not condition:
        raise ValueError("common prefix identity or population mismatch")


def read(path):
    return json.loads(path.read_bytes())


def first_block(work, item):
    tag=item["tag"]
    p=work/"runs"/(tag+".tar.gz")
    with p.open("rb") as f:
        require(hashlib.file_digest(f,"sha256").hexdigest()==item["archive_sha256"])
    with tarfile.open(p) as arc:
        data=json.load(arc.extractfile("evidence/block-000.json"))
    phase=data["measurement"]["phase"]
    ops=sorted(phase["attempts"],key=lambda x:x["id"])
    calls=[x for x in ops if x["permit_ns"] is not None]
    require(len(calls)==(phase["first_failure_id"] if phase["first_failure_id"] is not None else phase["planned"]))
    require(all(i==x["id"] and x["primary"]["reply_ns"]>x["primary"]["start_ns"] for i,x in enumerate(calls)))
    return calls


def rank(calls):
    values=sorted((x["primary"]["reply_ns"]-x["scheduled_ns"], x["id"]) for x in calls)
    ns,ident=values[(99*len(values)-1)//100]
    return dict(p99_ns=ns,id=ident,slot=calls[ident]["owner_slot"])


def evaluate(work,folder):
    trials=read(folder/"connections.json")["results"]
    matches=read(folder/"matched.json")["rounds"]
    raws={r["tag"]:first_block(work,r) for r in trials}
    require(len(raws)==8 and len(matches)==4)
    n=min(map(len,raws.values()))
    horizon=min(7_000_000_000,min(rows[-1]["scheduled_ns"] for rows in raws.values()))//500_000_000*500_000_000
    require(horizon>0)
    with (folder/"windows.csv").open("r",encoding="utf-8",newline="") as stream:
        windows={(x["tag"],int(x["block"]),x["phase"]):x for x in csv.DictReader(stream)}
    common=None
    cases={}
    for tag,rows in raws.items():
        subset=rows[:n]
        signatures=[(x["id"],x["owner_slot"],x["scheduled_ns"]) for x in subset]
        if common is None:
            common=signatures
        require(signatures==common)
        starts=sum(x["primary"]["start_ns"]<=horizon for x in rows)
        replies=sum(x["primary"]["reply_ns"]<=horizon for x in rows)
        warm=windows[tag,0,"warmup"]
        cases[tag]=dict(**rank(subset),starts=starts,replies=replies,pending=starts-replies,
                        warmup_p99_ns=int(warm["rank_total_ns"]),warmup_peak=int(warm["peak"]))
    cpus=[]
    for pair in matches:
        for b in pair["blocks"]:
            if not b["complete"]:
                continue
            row=dict(block=b["block"])
            for side in ("one","two"):
                f=windows[pair[side],b["block"],"measurement"]
                require(f["complete"]=="True" and int(f["successful"])==12288)
                row[side]=round(sum(int(f[role+"_total_ticks"]) for role in
                                    ("generator","f0","f1","leader"))*10_000/12288,6)
            cpus.append(row)
    result=dict(descriptive_only=True, common_ids=n, common_time_ns=horizon, cases=cases,
                complete_block_cpu_us_per_get=cpus, paired_cpu_medians={
                    side:median([r[side] for r in cpus]) if cpus else None for side in ("one","two")})
    return result


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work",type=Path)
    cli.add_argument("review",type=Path)
    cli.add_argument("output",type=Path)
    args=cli.parse_args()
    result=evaluate(args.work,args.review)
    with args.output.open("x",encoding="utf-8",newline="\n") as f:
        json.dump(result,f,indent=2,sort_keys=True)
        f.write("\n")
    print(result["common_ids"],result["common_time_ns"],result["paired_cpu_medians"])

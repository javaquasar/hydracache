"""Descriptive block slices. No selection is used to revise registered admission."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import tarfile
from detail import STAGE, ROLES, rows, write, require


def thread_sample(thread, base):
    identity=[(s["pid"],s["tid"],s["start_ticks"],s["affinity"]) for s in thread]
    require(len(set(identity))==1, "thread incarnation")
    stamps=[v for r in thread for v in (r["read_begin_mono_ns"],r["read_end_mono_ns"])]
    require(stamps==sorted(stamps), "sample clocks")
    info=dict(base, pid=thread[0]["pid"],tid=thread[0]["tid"],cpu=thread[0]["affinity"])
    for left,right,name in ((thread[0],thread[1],"issue"),(thread[1],thread[2],"drain")):
        for field in ("runtime_ns","delay_ns","intervals"):
            delta=right["schedstat"][field]-left["schedstat"][field]
            require(delta>=0,"regressed counter")
            info[name+"_"+field]=delta
        info[name+"_migrations"]=right["nr_migrations"]-left["nr_migrations"]
    return info


def samples(tag, archive):
    with archive.open("rb") as f:
        pin=hashlib.file_digest(f,"sha256").hexdigest()
    require(pin==json.loads((STAGE/"runs"/(tag+".json")).read_bytes())["sha256"],"run hash")
    threads, points = [], []
    with tarfile.open(archive, "r|gz") as reader:
        for item in reader:
            if re.fullmatch(r"evidence/cpu-block-\d{3}-(warmup|measurement)\.json",item.name):
                sample=json.load(reader.extractfile(item))
                for i,role in enumerate((*ROLES,"timer")):
                    positions=[sample["boundaries"][edge] for edge in ("before","window_end","after")]
                    seq=[(r["timer"] if role=="timer" else r["reactors"][i])["Ok"] for r in positions]
                    require(all(s["affinity"]==str(i+1) for s in seq), "thread affinity")
                    threads.append(thread_sample(seq,dict(tag=tag,block=sample["block_index"],
                           phase=sample["phase"],thread=role,issue_ns=sample["window_end_ns"])))
            elif re.fullmatch(r"evidence/block-\d{3}\.json", item.name):
                block=json.load(reader.extractfile(item))
                for row in block["measurement"]["phase"]["attempts"]:
                    p=row["primary"]
                    points.append((block["index"],block["arm"],ROLES[row["owner_slot"]],
                                   p["reply_ns"]-row["scheduled_ns"],p["reply_ns"]-p["start_ns"]))
    require(len(threads)==64 and len(points)==98304,"complete time series")
    return threads,points


def main(measured, out):
    out.mkdir(exist_ok=False)
    threads, sensitivity = [], []
    for c in rows(measured/"roster.csv"):
        if c["status"]!="complete":
            continue
        tag=c["tag"]
        stats, points=samples(tag,STAGE/"runs"/(tag+".tar.gz"))
        threads.extend(stats)
        for start,end in ((0,8),(2,8),(2,6)):
            values=defaultdict(list)
            for block,arm,role,sched,sdk in points:
                if start<=block<end:
                    for pop in ("all",role):
                        for clock,duration in (("schedule",sched),("sdk",sdk)):
                            values[arm,pop,clock].append(duration)
            for pop in ("all","F0","F1"):
                for clock in ("schedule","sdk"):
                    a,b=[values[arm,pop,clock] for arm in "AB"]
                    require(len(a)==len(b)>0,"unbalanced retrospective slice")
                    rank=(len(a)*99+99)//100
                    x,y=sorted(a)[rank-1],sorted(b)[rank-1]
                    sensitivity.append(dict(tag=tag,first_block=start,last_block=end-1,original=start==0,
                         cell=pop+"_"+clock,n=len(a),rank=rank,a_ns=x,b_ns=y,
                         within_five_percent=20*abs(x-y)<=x))
    by_key={(r["tag"],r["cell"]):r for r in rows(measured/"ranks.csv")}
    for r in sensitivity:
        if r["original"]:
            ref=by_key.pop((r["tag"],r["cell"]))
            require(all(r[k]==int(ref[k]) for k in ("a_ns","b_ns","n","rank")),"registered comparison")
    require(not by_key,"missing rank")
    write(out/"thread-times.csv",threads)
    write(out/"slices.csv",sensitivity)
    print(len(threads),"thread samples,",len(sensitivity),"retrospective and original comparisons")


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("measured",type=Path)
    cli.add_argument("out",type=Path)
    opt=cli.parse_args()
    main(opt.measured,opt.out)

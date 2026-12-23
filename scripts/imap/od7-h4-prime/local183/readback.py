"""Audit each controller on the same saved blocks. None of these test cases can issue an RPC."""
import argparse
from collections import Counter
import csv
import gzip
from hashlib import sha256
import json
from pathlib import Path

from binding import FLOOR,GENERATIONS,OLD,ROOT,builds,encode,equal,emit,launch,need,owners,read
from journal import Boundary, points, verify_journal
from local_measures import Arm,ROLES,rank,within,cpu_limit
from history import VALUE


def simulated_checks(spec):
    """Extra local observations are fixture inputs, not inferred production timestamps."""
    return [dict(position=spec["position"],block=i,arm=arm,checkpoint=edge,term=1,
                 generations=GENERATIONS,leader=2,time_ns=n*1000,free_bytes=FLOOR)
            for n,(i,arm,edge) in enumerate(points(spec),1)]


def inputs(ref,index,source):
    spec=launch(ref,index)
    if ref["kind"]=="P":
        return read(source/spec["position"]/"evidence/run.json")
    manifest=read(source/"manifest.json")
    for field in ("registration_sha256","build_sha256"):
        equal(manifest[field],ref[field],field)
    equal([manifest["test_data"],manifest["issued_gets"],manifest["execution_authorized"]],
          [True,0,False],"absolute scope")
    equal({k:r["sha256"] for k,r in manifest["binaries"].items()},ref["binaries"],"ELF binding")
    need(len(manifest["positions"])==14,"incomplete C1 roster")
    return manifest["positions"][index]["run"]


def load_block(path,block_no,kind,arm,run,spec,manifest=None):
    if kind=="P":
        folder=path/spec["position"]/"evidence"
        raw=(folder/f"block-{block_no:03}.json.gz").read_bytes()
    else:
        item=manifest["blocks"][block_no]
        name=f'p{spec["ordinal"]:02}/block-{block_no:03}.json.gz'
        equal(item["file"],name,"block ordering")
        raw=(path/name).read_bytes()
        equal(sha256(raw).hexdigest(),item["gzip_sha256"],"gzip SHA")
    payload=gzip.decompress(raw)
    if kind=="C1":
        equal(sha256(payload).hexdigest(),item["raw_sha256"],"raw SHA")
    block=json.loads(payload)
    equal([block["index"],block["arm"],block["issue"],block["marked"],block["passed"]],
          [block_no,arm,None,kind=="P" and arm=="B",True],"raw block")
    before=block["placement"]["before"]
    equal(before,block["placement"]["after"],"placement drift")
    if kind=="P":
        before=before["Ok"]
        equal([before["leader"]["node_id"],before["leader"]["term"]],
              [run["members"][2]["node_id"],1],"leader or term")
    else:
        equal([before["leader_slot"],before["term"],before["map_sha256"]],
              [2,1,spec["binding"]["map_sha256"]],"C1 leader/term/map")
    equal(before["primary"],spec["primary"],"primary slots")
    return block,sha256(payload).hexdigest()


def compare(kind,summary,arms,registration):
    """Reconstruct counts, order statistics and each user's + system tick window."""
    equal(summary["position"],registration["position"],"position result")
    n=0
    if kind=="C1":
        for tag,data in arms.items():
            published=summary["arms"][tag]
            equal(published["counts"],data["counts"],"C1 roles")
            if registration["stage"]!="cal":
                equal(published["p99_ns"],data["p99"],"C1 p99")
                equal(published["ranks"],{k:rank(v) for k,v in data["counts"].items()},"C1 ranks")
                n+=6
            roles=published["cpu"].get("processes",published["cpu"])
            for role,cost in data["by_role"].items():
                equal({s+"_ticks":v for s,v in cost.items()},roles[role],"C1 CPU intervals")
    else:
        checks=summary["metrics"]
        equal(sorted(r["group"]+"/"+r["clock"] for r in checks),sorted(arms["A"]["p99"]),"P metrics")
        for r in checks:
            name=r["group"]+"/"+r["clock"]
            for tag,data in arms.items():
                suffix=tag.lower()
                count=data["counts"][name]
                equal([r["count_"+suffix],r["rank_"+suffix],r["p99_"+suffix+"_ns"]],
                      [count,rank(count),data["p99"][name]],"P ranks and latencies")
                n+=1
        for tag,data in arms.items():
            published=summary["cpu"][tag]
            for role,cost in data["by_role"].items():
                ticks=published["by_role"][role]
                equal([ticks["total"],ticks["window"],ticks["drain"]],
                      [cost["combined"],cost["window"],cost["drain"]],"P CPU")
    return n


def one(ref,index,path,source_summary,dest,roster):
    kind=ref["kind"]
    run=inputs(ref,index,path)
    spec=launch(ref,index)
    box=Boundary(dest,ref,index,dest/"STOP")
    manifest=None
    if kind=="C1":
        manifest=read(path/"manifest.json")["positions"][index]
        value_hash=sha256((path/"value.bin").read_bytes()).hexdigest()
        equal(value_hash,"3bd2ea1cd7b8b30bc59cc5d988b072f8cf913e4f771b55d241664e8041023bf4","value pin")
    else:
        value_hash=VALUE
    fixture=dict(observed=spec,checks=simulated_checks(spec))
    emit(box.root/"simulated-launch.json",fixture)
    control=read(box.root/"simulated-launch.json")
    phase_order=[]
    samples={s:Arm() for s in "AB"}
    prior={}
    current={}
    fingerprints=[]
    verdict={}

    def consume(i,arm,phase):
        if phase=="warmup":
            current["block"],pin=load_block(path,i,kind,arm,run,spec,manifest)
            fingerprints.append(pin)
        block=current["block"]
        count=spec["warmup" if phase=="warmup" else "measured"]
        target=Arm() if phase=="warmup" else samples[arm]
        target.add(block[phase],count,value_hash,roster,prior)
        phase_order.append((i,arm,phase,count))
        if phase=="measurement":
            del current["block"]
            if i+1==len(spec["order"]):
                totals={a:t.summary() for a,t in samples.items()}
                latency_count=compare(kind,source_summary,totals,spec)
                verdict.update(arms=totals,latencies_compared=latency_count)
        return count

    result=box.verify(control["observed"],run,control["checks"],consume)
    equal(verify_journal(box.root),result,"journal seal")
    need(result["state"]=="local_complete",str((result["checkpoint"],result["reason"])))
    emit(box.root/"audit.json",dict(**verdict,phases=phase_order,input_sha256=fingerprints,test_data=True))
    a,b=(verdict["arms"][tag] for tag in "AB")
    return dict(model=True,kind=kind,position=spec["position"],order=spec["order"],events=result["events"],
                phases=2*result["measurements_verified"],model_ids=result["input_ids_accounted"],
                latency_values_checked=verdict["latencies_compared"],
                process_totals_checked=8,A_window=a["window"],B_window=b["window"],A_drain=a["drain"],
                B_drain=b["drain"],A_combined=a["combined"],B_combined=b["combined"],issued=0)


def replay(kind,source,summaries,out):
    ref=builds()[kind]
    roster=owners()["owners"]
    out.mkdir()
    if kind=="C1":
        summary=read(summaries)
        equal([summary["test_data"],summary["issued_gets"],summary["execution_authorized"]],
              [True,0,False],"summary scope")
        rows=summary["positions"]
    else:
        rows=read(summaries)
    need(len(rows)==len(ref["positions"]),"partial positions")
    total=Counter()
    with (out/"matrix.csv").open("x",encoding="utf8",newline="") as stream:
        for i,summary in enumerate(rows):
            print(kind,i,summary["position"],flush=True)
            data=one(ref,i,source,summary,out,roster)
            if not i:
                writer=csv.DictWriter(stream,fieldnames=list(data),lineterminator="\n")
                writer.writeheader()
            writer.writerow(data)
            stream.flush()
            total["positions"]+=1
            total.update({k:v for k,v in data.items() if type(v) is int})
    need((total["positions"],total["phases"],total["model_ids"])==
         ((15,200,1287468) if kind=="P" else (14,208,1681528)),"wrong coverage")
    emit(out/"audit.json",dict(total,kind=kind,model_only=True,execution_authorized=False))
    print(total)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind",choices=["P","C1"])
    for name in ("source","summaries","output"):
        parser.add_argument(name,type=Path)
    args=parser.parse_args()
    replay(args.kind,args.source,args.summaries,args.output)

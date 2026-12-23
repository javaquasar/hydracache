"""Reconcile both S2 readers and publish slot-only tables from the retained evidence."""
import argparse
import csv
import json
from pathlib import Path

from experiment import WORK, need, read, save, sha, unpack


def export(path, rows):
    with path.open("x", encoding="utf8", newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def reconcile(primary,independent,out):
    proof=read(primary/"summary.json")
    other=read(independent/"replay.json")
    seal=sha(WORK/"registration.json")
    need(seal==proof["registration_sha256"]==other["registration_sha256"] and
         proof["build"]==other["build"] and other["result"]=="PASS" and
         other["sources"]["measured_regions_equal"] and other["same_launch_path"] and
         not other["qualification"] and not other["workload_executed"], "independent summary")
    rows,plans,alerts=[],[],[]
    for p,q in zip(proof["rows"],other["rows"],strict=True):
        tag=p["tag"]
        blobs,side=unpack(WORK,tag)
        get=lambda name:json.loads(blobs[name])
        need(q["outcome"]=="passed" and q["archive_sha256"]==p["sha256"]==side["sha256"] and
             (q["tag"],q["nonce"],q["planned_order"],q["variant"],q["mode"])==
             (tag,p["id"],p["order"],p["variant"],p["mode"]),tag+" scope")
        need(q["preload_operations"]==q["warmup_gets"]==q["planned_gets"]==p["attempted_blocks"]==0 and
             q["placement_handshakes"]==1 and q["archive_files"]==side["files"],tag+" admission")
        inputs=get("inputs.json")
        need(len(inputs["schedules"])==q["schedule_digest_pairs_checked"]==16,tag+" plan count")
        for a in inputs["schedules"]:
            need(a["historical"]!=a["loopback"],tag+" expected different network context")
            plans.append(dict(tag=tag,**a))
        for point in ("initial","stable"):
            x=q["boundaries"][point]
            need(x["passed"] and x["leader"]==p["leader"]==2 and x["term"]==p["term"]==1 and
                 x["matching_pairs"]==p[point+"_pairs"]==271,tag+" snapshot")
        messages=[]
        for slot in range(3):
            need(blobs[f"raw/member-{slot}/od7-read-trace.tsv"]==b"",tag+" trace file")
            for line in blobs[f"member-{slot}.log"].decode().splitlines():
                if "HC_RAFT_QUORUM_NOT_READY" in line:
                    counters=dict(s.split("=",1) for s in line.split() if "=" in s)
                    values={k:int(counters[k]) for k in ("voters","reachable_voters","committed_member_voters","known_peer_voters")}
                    alerts.append(dict(tag=tag,slot=slot,**values))
                    messages.append(slot)
        rows.append(dict(tag=tag,variant=p["variant"],mode=p["mode"],order=p["order"],
                         listener_marks=p["listeners"],timer_releases=p["timer_releases"],
                         campaign_releases=p["campaign_releases"],leader=p["leader"],term=p["term"],
                         initial_pairs=p["initial_pairs"],stable_pairs=p["stable_pairs"],
                         blocks=p["attempted_blocks"],quorum_notice_count=len(messages),
                         archive_files=side["files"],archive_sha256=p["sha256"]))
    need(len(rows)==8 and len(plans)==128 and len({p["id"] for p in proof["rows"]})==8,
         "unexpected sample count")
    path=WORK/"probe-01"
    faults=read(path/"summary.json")
    need(faults["gate_sha256"]==sha(Path(__file__).with_name("gate.rs")) and
         faults["probe_sha256"]==sha(path/"artifacts/probe"),"gate probe identity")
    controls=[]
    for check in faults["rows"]:
        mode=check["case"]
        artifact=path/"artifacts"/mode
        permits=sorted(p.name for p in (artifact/"s2").glob("release-*.json"))
        need(permits==check["releases"] and len(permits)==(4 if mode=="ready" else 0),mode+" releases")
        answers=check["answers"]
        need(set(answers)==({"0","1","2"} if mode=="ready" else {"1","2"}),mode+" participants")
        for slot,v in answers.items():
            need(v==read(artifact/f"result-{slot}.json") and v["success"]==(mode=="ready"),mode+" result")
            if mode=="expired":
                need(v["elapsed_us"]>=4000000,mode+" deadline")
        controls.append(dict(case=mode,answers=len(answers),releases=len(permits),
                             slot1_us=answers["1"]["elapsed_us"],slot2_us=answers["2"]["elapsed_us"]))
    need([v["case"] for v in controls]==["ready","departed","expired","stale","foreign"],"probe matrix")
    out.mkdir(exist_ok=False)
    export(out/"starts.csv",rows)
    export(out/"schedules.csv",plans)
    export(out/"controls.csv",controls)
    export(out/"notices.csv",alerts)
    result=dict(seal=seal,build=proof["build"],starts=len(rows),entries=sum(v["archive_files"] for v in rows),
                snapshot_count=len(rows)*2,matching_pairs_per_snapshot=271,empty_traces=3*len(rows),
                schedule_pairs=len(plans),quorum_notices=[v["tag"] for v in alerts],workload=False,
                primary_sha256=sha(primary/"summary.json"),independent_sha256=sha(independent/"replay.json"))
    save(out/"agreement.json",result)
    print("verified both readers",len(rows),"starts",len(controls),"probe controls")
    print("untimed readiness notices",result["quorum_notices"])


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    for name in ("primary","independent","out"):
        cli.add_argument(name,type=Path)
    reconcile(**vars(cli.parse_args()))

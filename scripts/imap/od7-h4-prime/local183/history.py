"""Reproduce the ten joint-sensor P controls from archived native blocks. Never admit them."""
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import sys

from local_measures import Arm, GROUPS, CLOCKS, ROLES, NATIVE, KIND, RATE, ROUTE_SHA
from local_measures import cpu_limit, need, rank, within, cpu_deltas, uint

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/"prepare179"))
import c1 as sealed
sys.path.insert(0,str(HERE.parent/"local181"))
import phase_cost as pc

raw=pc.old
DOC=raw.ROOT/"docs/testing/imap/0.75"
VALUE="005b6774edce2ecfaa4cf78bf8090daa36cbca5d10b70bd28b855952c10a5698"


def route():
    planner=sealed.frozen_planner()
    place,ports,leader=planner.reference_placement(planner.REFERENCE)
    reference,_=planner.original_workload(place,ports)
    owners=[v["owner"] for v in reference[:271]]
    need(leader==2 and len(owners)==len(place["primary"])==271 and
         raw.digest(bytes(place["primary"]))==ROUTE_SHA,"frozen ownership")
    return owners


def native_timing(m,generator):
    data=m["phase"]
    items=data["attempts"]
    end=m["window_end_ns"]
    count=len(items)
    need(m["passed"] and len(m["releases"])==len(m["reaps"])==count and
         end<=data["elapsed_ns"],"release/reap count or clock")
    release={r["id"]:r for r in m["releases"]}
    reap={r["id"]:r for r in m["reaps"]}
    need(set(release)==set(reap)==set(range(count)),"release/reap ID")
    seq=[None]*(2*count)
    for i,req in enumerate(items):
        a,b=release[i],reap[i]
        need(uint(a["sequence"]) and uint(b["sequence"]) and
             a["sequence"]<b["sequence"]<2*count,"missing terminal")
        need(seq[a["sequence"]] is None and seq[b["sequence"]] is None,"duplicate sequence")
        seq[a["sequence"]]=1
        seq[b["sequence"]]=-1
        need(a["decision_ns"]<=req["released_ns"]<=end and
             req["done_ns"]<=b["reaped_ns"]<=data["elapsed_ns"],"drain ordering")
        if generator=="c1":
            need(a["sequence"]==2*i and b["sequence"]==2*i+1 and
                 req["scheduled_ns"]==(items[i-1]["done_ns"] if i else 0),"C1 predecessor")
        else:
            t=(10**21*i + RATE//2)//RATE
            need(abs(t-req["scheduled_ns"])<=1 and
                 a["deadline_mono_ns"]==m["clock"]["start_mono_ns"]+req["scheduled_ns"],
                 "Linux deadline")
    active=peak=0
    for v in seq:
        active+=v
        need(active>=0,"negative active population")
        peak=max(active,peak)
    last_release=max(v["sequence"] for v in release.values())
    need(active==0 and peak==data["peak_active"] and
         sum(seq[:last_release+1])==m["active_at_window_end"],"last GET or in-flight balance")


def check_position(arc,registration,owners):
    key=registration["attempt"]
    prefix="rplain-01-p/attempts/"+key+"/"
    payload=arc.read(prefix+"archive/evidence.tar.gz")
    report=arc.read(prefix+"analysis.json")
    need(raw.digest(payload)==registration["archive_sha256"] and
         raw.digest(report)==registration["analysis_sha256"],"archived hashes")
    reference=json.loads(report)
    files=raw.raw_files(payload)
    get=lambda name:json.loads(files["evidence/"+name+".json"])
    run=get("run")
    receipt=json.loads(files["attempt-receipt.json"])["attempt"]
    _,policy,group,mask,direction,profile=key.split("-")
    order=("ABBABAAB","BAABABBA")[int(direction)-1]
    n=12288 if group=="linux" else 16384
    need(receipt["attempt_id"]==reference["attempt_id"]==key and mask==run["observation_sensors"]=="both"
         and profile=="p" and run["quickack_variant"]==policy.upper() and run["payload_bytes"]==128
         and run["order"]==order and run["operations_per_block"]==n and run["warmup_operations"]==1024
         and run["map_sha256"]==raw.MAP and run["network_kind"]=="private_netns" and run["seed"]==75007
         and run["clk_tck"]==100 and run["partitions"]==271 and run["kind"]=="owner_get"
         and run["stage"]=="observation" and abs(run["rate"]*10**12-RATE)<1,"profile")
    arms={arm:Arm() for arm in "AB"}
    prior={}
    placement=None
    rows=[]
    for i,arm in enumerate(order):
        block=get(f"block-{i:03}")
        placement=pc.validate_placement(run,block,placement)
        need(raw.digest(bytes(placement["primary"]))==ROUTE_SHA and placement["leader"]["term"]==1,
             "leader term or placement")
        need(block["index"]==i and block["generator"]==group and block["arm"]==arm and
             block["marked"] is (arm=="B") and block["issue"] is None and block["passed"] is True
             and block["write_counters"]["before"]==block["write_counters"]["after"],"block evidence")
        for stage in ("warmup","measurement"):
            measure=stage=="measurement"
            phase=block[stage]
            need((phase["transport"] is not None)==(measure and arm=="B"),"SDK observer phase")
            native_timing(phase,group)
            book=arms[arm] if measure else Arm()
            observed=book.add(phase,n if measure else 1024,VALUE,owners,prior)
            cp=get(f"cpu-block-{i:03}-{stage}")
            need(cp["passed"] and cp["phase"]==stage and cp["clock"]==phase["clock"]
                 and cp["map_sha256"]==raw.MAP and cp["block_index"]==i,"CPU linkage")
            for j,role in enumerate(ROLES):
                if j or group=="linux":
                    pc.verify_thread(cp,role,run["processes"][j],j or 4)
                else:
                    need(all(edge["timer"] is None for edge in cp["boundaries"].values()),"C1 timer")
            if measure:
                ref=reference["blocks"][i][stage]["cpu"]["combined"]
                check=raw.ticks(run,phase,ref,i,cp)
                for r in check:
                    need(observed[r["role"]]==dict(window=r["through_window"],drain=r["drain_extra"],
                         combined=r["combined"]),"process CPU disagreement")
            rows.append(dict(attempt=key,block=i,arm=arm,stage=stage,gets=len(phase["phase"]["attempts"]),
                        active_at_end=phase["active_at_window_end"],
                        window_ticks=sum(r["window"] for r in observed.values()),
                        drain_ticks=sum(r["drain"] for r in observed.values()),
                        combined_ticks=sum(r["combined"] for r in observed.values())))
    a,b=(arms[k].summary() for k in "AB")
    need(a["n"]==b["n"]==n*4 and a["counts"]==b["counts"],"arm denominator")
    gates=[]
    for label,left in a["p99"].items():
        right=b["p99"][label]
        scope,clock=label.split("/")
        prior_row=reference["six_p99"][NATIVE[scope]][KIND[clock]]
        check=registration["p99"][NATIVE[scope]][KIND[clock]]
        size=a["counts"][label]
        ok=within(left,right)
        need(prior_row==check and (left,right,size,ok)==
             (check["a_p99_ns"],check["b_p99_ns"],check["count_per_arm"],check["within_5_percent"]),
             "archive p99 or gate")
        gates.append(dict(attempt=key,metric=label,n=size,rank=rank(size),A_ns=left,B_ns=right,passed=ok))
    cpu={}
    roles=[]
    for tag,stats in zip("AB",(a,b),strict=True):
        need(stats["combined"]==reference["cpu_ticks_by_arm"][tag]==registration["cpu_ticks"][tag],"combined")
        for j,(role,record) in enumerate(stats["by_role"].items()):
            name=f"member_slot_{j-1}" if j else "generator"
            need(record["combined"]==registration["cpu_by_process"][tag][name],"role CPU disagreement")
            roles.append(dict(attempt=key,arm=tag,role=role,**record))
        cpu.update({tag+"_"+field:stats[field] for field in ("combined","drain","window")})
    gate=cpu_limit(a["combined"],b["combined"])
    need(gate==registration["gates"]["marker_effect"]["cpu_within_20_percent"],"CPU decision")
    summary=dict(attempt=key,policy=policy.upper(),generator=group,order=order,
                 p99_pass=sum(r["passed"] for r in gates),cpu_pass=gate,**cpu,real_admission=False,
                 missing="raw three-member TSV and separate CPU close observations")
    return dict(blocks=rows,roles=roles,metrics=gates,controls=[summary],
                sources=[dict(attempt=key,archive=raw.digest(payload),analysis=raw.digest(report),
                              manifest=raw.digest(files["evidence/manifest.json"]))])

def replay(dest):
    dest.mkdir()
    pinned=json.loads((DOC/"od7-local-161/observations.json").read_bytes())["rows"]
    positions=[r for r in pinned if "-both-" in r["attempt"] and r["attempt"].endswith("-p")]
    need(len(positions)==10 and len(set(v["attempt"] for v in positions))==10,"P roster")
    owners=route()
    total=Counter()
    with raw.open_part(4) as archive:
        for record in positions:
            print(record["attempt"],flush=True)
            data=check_position(archive,record,owners)
            raw.write(dest/(record["attempt"]+".json"),data)
            for name,batch in data.items():
                with (dest/(name+".csv")).open("a",encoding="utf8",newline="") as out:
                    writer=csv.DictWriter(out,fieldnames=list(batch[0]),lineterminator="\n")
                    if not out.tell():
                        writer.writeheader()
                    writer.writerows(batch)
            total.update(positions=1,metrics=len(data["metrics"]),p99_pass=data["controls"][0]["p99_pass"],
                         cpu_pass=int(data["controls"][0]["cpu_pass"]))
            for b in data["blocks"]:
                if b["stage"]=="measurement":
                    total.update(gets=b["gets"],drain=b["drain_ticks"],window=b["window_ticks"],
                                 combined=b["combined_ticks"],active_at_window=b["active_at_end"])
                else:
                    total.update(warmups=b["gets"])
    need(total["metrics"]==60 and total["gets"]==1179648 and total["warmups"]==81920
         and total["combined"]==total["drain"]+total["window"],"P archive coverage")
    raw.write(dest/"summary.json",dict(total,source="archived_section_161",issued=0,
                                      new_p_admissions=0,qualification=False))
    print(total)


if __name__=="__main__":
    replay(Path(sys.argv[1]))

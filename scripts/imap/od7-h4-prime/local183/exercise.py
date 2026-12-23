"""Persist the negative paths of both pre-issue controllers without issuing any requests."""
from copy import deepcopy
from pathlib import Path
import csv
import json
import sys

from binding import FLOOR,OLD,bind_binaries,builds,encode,equal,emit,launch,need,read,verify_run
from journal import Boundary,verify_journal
from readback import inputs,simulated_checks
from local_measures import cpu_limit,within,rank


def test_edges():
    # 5*(B+32) == 6*(A-32) for A=392 and B=400.
    need(cpu_limit(392,400) and not cpu_limit(392,401) and not cpu_limit(32,0),"CPU tick bound")
    need(within(1000000,1050000) and within(1000000,950000) and
         not within(1000000,1050001) and not within(1000000,949999),"integer latency boundary")
    need([rank(x) for x in (1,99,100,101,49152,65536)]==[1,99,99,100,48661,64881],"rank")


def inject(kind,ref,folder,first,case,want,change=None,point=None,fault=None):
    out=folder/case
    out.mkdir()
    stop=out/"STOP"
    proc=Boundary(out,ref,0,stop)
    sim=dict(observed=deepcopy(launch(ref,0)),run=deepcopy(first),checks=deepcopy(simulated_checks(proc.spec)))
    if change:
        path,value=change
        target=sim
        for key in path[:-1]:
            target=target[key]
        target[path[-1]]=value
    emit(out/"input.json",sim)
    disk=read(out/"input.json")
    entered=[]

    def stop_here(i,edge,marker):
        if i==0 and point==edge:
            if fault=="directory":
                marker.mkdir()
            else:
                marker.write_bytes(b"stop")

    def count(i,arm,phase):
        entered.append([i,arm,phase])
        n=proc.spec["warmup" if phase=="warmup" else "measured"]
        if fault=="last_id" and phase=="measurement":
            return n-1
        if fault=="late" and phase=="measurement":
            raise ValueError("late writer fault")
        return n

    result=proc.verify(disk["observed"],disk["run"],disk["checks"],count,hook=stop_here)
    equal(verify_journal(proc.root),result,"journal readback")
    equal(result["state"],"local_complete" if want=="complete" else "stopped",case)
    equal(result["issued_gets"],0,"issued")
    if want!="complete":
        equal(result["checkpoint"],want,case+" checkpoint")
        need(result["measurements_verified"]==0 and
             result["warmups_verified"]==int(want in ("000/after_gate","000/first_measurement_id","000/drain_complete")),
             case+" partial acceptance")
        if point and not point.startswith("drain"):
            need(all(v[-1]=="warmup" for v in entered),"measurement accepted after stop")
    try:
        Boundary(out,ref,0,stop)
    except FileExistsError:
        pass
    else:
        raise AssertionError("existing journal allowed restart")
    try:
        proc.verify(disk["observed"],disk["run"],disk["checks"],count)
    except ValueError:
        pass
    else:
        raise AssertionError("same controller allowed restart")
    emit(out/"observed.json",dict(entered=entered,retry_rejected=True,receipt=result))
    return dict(kind=kind,case=case,checkpoint=result["checkpoint"],state=result["state"],
                events=result["events"],verified_ids=result["input_ids_accounted"],
                retry_rejected=True,issued=0)


def exercise(root,p_source,c_source):
    root.mkdir()
    refs=builds()
    test_edges()
    evidence=[]
    changes={
        "profile":(["binding","profile"],"release"),
        "registration":(["binding","registration_sha256"],"0"*64),
        "assembly":(["binding","assembly_sha256"],"1"*64),
        "source":(["binding","source_sha256"],"2"*64),
        "map_hash":(["binding","map_sha256"],"a"*64),
        "false_authority":(["execution_authorized"],True),
        "real_data_claim":(["test_data"],False),
        "position":(["position"],"other"),
        "sequence":(["order"],"BAAB"),
        "generation":(["generations",2],75002),
        "leader":(["leader_slot"],1),
        "term":(["term"],2),
        "reactor":(["reactors",1],1),
        "background":(["background",0],4),
        "timer":(["reserved_pacer"],0),
        "frequency":(["clk_tck",1],99),
        "primary":(["primary",0],2),
        "network_direction":(["routes",5,2],99967),
        "nominal_rtt":(["rtt_setting_ns"],200001),
        "network_mode":(["net_mode"],"other"),
        "connections":(["slot_connections"],2),
        "clock_boolean":(["term"],True),
        "value_size":(["value_bytes"],256),
        "seed":(["seed"],75008),
        "model_position_request":(["issued_gets"],1),
    }
    for kind,ref in refs.items():
        first=inputs(ref,0,p_source if kind=="P" else c_source)
        target=root/kind
        target.mkdir()
        def add(*args,**kw):
            evidence.append(inject(kind,ref,target,first,*args,**kw))
        add("exact_floor","complete")
        for label,(path,value) in changes.items():
            add(label,"registration",change=(["observed",*path],value))
        for name,value in (("quickack_variant","X"),("clk_tck",None),("operations_per_block",1023)):
            add("run-"+name,"registration",change=(["run",name],value))
        for name in ref["binaries"]:
            add("binary-"+name,"registration",change=(["observed","binding","binaries",name],"a"*64))
        for edge in ("before_warmup","first_warmup_id","warmup_complete","after_gate","first_measurement_id"):
            add("stop-"+edge,"000/"+edge,point=edge)
        add("invalid_marker","000/after_gate",point="after_gate",fault="directory")
        add("missing_drain_id","000/drain_complete",fault="last_id")
        add("late_fault","000/drain_complete",fault="late")
        for field,value in (("free_bytes",FLOOR-1),("leader",1),("generations",[75001,75004,75003]),
                            ("time_ns",4000),("term",2),("position","next")):
            add("edge-"+field,"000/first_measurement_id",change=(["checks",4,field],value))
        source=OLD/kind.lower()/("native-03" if kind=="P" else "build-04")
        try:
            bind_binaries(kind,source,dict(zip(ref["binaries"],reversed(list(ref["binaries"].values())))))
        except ValueError:
            pass
        else:
            raise AssertionError("swapped ELF accepted")
    with (root/"cases.csv").open("x",encoding="utf8",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=list(evidence[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(evidence)
    summary=dict(cases=len(evidence),refused=sum(r["state"]=="stopped" for r in evidence),
             local_complete=sum(r["state"]=="local_complete" for r in evidence),
             offline_only=True,issued_gets=0,retry_rejected=sum(r["retry_rejected"] for r in evidence),
             swapped_elf_checks=2,cpu_threshold=[392,400,401],nanoseconds_checked=[949999,950000,1050000,1050001])
    emit(root/"summary.json",summary)
    print(summary)


if __name__=="__main__":
    exercise(*map(Path,sys.argv[1:]))

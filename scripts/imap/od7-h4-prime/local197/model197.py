"""Synthetic CPU counters on a separate time line. No replay of server requests."""
import argparse
import json
from pathlib import Path

from anchors197 import digest, extract, require, write
from edges197 import FIELDS, export_pair, receipt, signature

MS=1_000_000


def model_context(anchors,index):
    source=anchors["blocks"][index-1]
    require(source["index"]==index, "block index")
    p=anchors["placement"]
    roster={"client":dict(pid=p["controller_pid"],start_ticks=p["controller_start_ticks"],
                          main_cpu=p["controller_cpu"],grid=[])}
    for m in p["members"]:
        roster["member-"+str(m["slot"])]=dict(pid=m["pid"],start_ticks=m["pid_start_ticks"],
                   main_cpu=p["controller_cpu"],grid=[dict(tid=x["tid"],start_ticks=x["start_ticks"])
                                                    for x in m["grid_group"]])
    # New identities and a separate epoch. Only the duration, lead, workload counts and roster
    # shape come from §195. Modeled sweep limits are test inputs, not release thresholds.
    bind=dict(kind="synthetic",position="aa",index=index,leader=2,term=1,
              registration_sha256=signature(["synthetic",p["registration_sha256"]]),
              boot_sha256=signature(["synthetic",anchors["boot_sha256"]]),
              fixture_sha256=signature("model"),plan_sha256=signature("model-plan"),
              map_sha256=p["map_sha256"],clock="CLOCK_MONOTONIC",time_namespace="time:[197]",
              roster=roster)
    t=index*100_000*MS+500_000*MS
    start=t+source["lead_ns"]
    drain=start+source["drain_ns"]-source["start_ns"]
    return dict(binding=bind,source_series=anchors["source_series"],bridge_ns=t,start_ns=start,
                connected_ns=t-15*MS,drain_ns=drain,gate_ns=drain+15*MS,after_ns=drain+20*MS,
                max_sweep_ns=10*MS,max_extra_ns=40*MS,
                **{k:source[k] for k in ("issued","scored","warm","drained")})


def sample(ctx,side):
    b=ctx["binding"]
    post=side=="after"
    t=ctx["drain_ns"]+MS if post else ctx["bridge_ns"]-6*MS
    procs={}
    for i,(role,p) in enumerate(b["roster"].items()):
        start=t+i*MS
        tasks=[]
        main=dict(tid=p["pid"],start_ticks=p["start_ticks"])
        for j,r in enumerate([main,*p["grid"]]):
            begin=start+100_000+j*200_000
            fields=(500_000_000,20_000_000,700,34,16,600,100)
            counters={name:k*(2*b["index"]+int(post)) for name,k in zip(FIELDS,fields,strict=True)}
            tasks.append(dict(**r,started_ns=begin,finished_ns=begin+100_000,
                              name="hydracache-grid" if j else "model-main",
                              allowed_cpus=[int(role[-1])+2] if j else p["main_cpu"],**counters))
        procs[role]=dict(pid=p["pid"],start_ticks=p["start_ticks"],started_ns=start,
                         finished_ns=start+900_000,tasks=tasks)
    return receipt(b,side,dict(schema_version=1,clock=b["clock"],time_namespace=b["time_namespace"],
                   boot_sha256=b["boot_sha256"],started_ns=t,finished_ns=t+5*MS,
                   ticks_per_second=100,sched_schedstats=0,processes=procs))


def self_checks(root):
    result=[]
    for name in ("passive-02","passive-03"):
        data=json.loads((root/name/"self.json").read_bytes())
        for script,h in data["files"].items():
            require(digest(Path(__file__).with_name(script).read_bytes())==h,"probe version")
        x,y=data["before"],data["after"]
        require(all(x[k]==y[k] for k in ("clock","boot_sha256","time_namespace","ticks_per_second",
                                          "sched_schedstats")) and x["finished_ns"]<y["started_ns"],"source clock")
        a,z=[p["processes"]["self"]["tasks"][0] for p in (x,y)]
        require(all(a[k]==z[k] for k in ("tid","name","start_ticks","allowed_cpus")), "self identity")
        delta={k:z[k]-a[k] for k in FIELDS}
        require(all(v>=0 for v in delta.values()),"self regression")
        result.append(dict(scope=data["scope"],sched_schedstats=x["sched_schedstats"],
                           ticks_per_second=x["ticks_per_second"],boot_sha256=x["boot_sha256"],
                           delta=delta,sweep_ns=[s["finished_ns"]-s["started_ns"] for s in (x,y)]))
    return result


def generate(folder,source):
    anchors=extract()
    require(anchors==json.loads((source/"anchors.json").read_bytes())
            ==json.loads((source/"coordinator/passive-03/anchors.json").read_bytes()),"archive export")
    folder.mkdir()
    runs=[]
    for index in range(1,9):
        ctx=model_context(anchors,index)
        before,after=(sample(ctx,side) for side in ("before","after"))
        pin,report=export_pair(folder/f"model-{index:02}",ctx,before,after)
        require(report["all_groups_usable"] and report["kind"]=="synthetic","model coverage")
        runs.append(dict(index=index,manifest_sha256=pin,report=report))
    return write(folder/"summary.json",dict(release_eligible=False,new_load_admitted=False,
            self_observation=self_checks(source/"coordinator"),models=runs))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out",type=Path)
    parser.add_argument("--source",type=Path,default=Path("target/od7-pipeline-075/section-197"))
    args=parser.parse_args()
    print("model SHA256",generate(args.out,args.source))

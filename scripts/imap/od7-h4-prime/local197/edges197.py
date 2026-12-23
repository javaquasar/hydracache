"""C1 OFF boundary receipts. No launcher, no polling and no qualification path."""
from collections import defaultdict
import json
import re

from anchors197 import digest, require, write
from snapshot197 import snapshot

FIELDS = ("cpu_ns", "runqueue_wait_ns", "timeslices", "user_ticks", "system_ticks",
          "voluntary_ctxt_switches", "nonvoluntary_ctxt_switches")
ROLES = {"client", "member-0", "member-1", "member-2"}
FILES = {"before.json", "after.json", "context.json"}


def signature(data):
    return digest(json.dumps(data, sort_keys=True, separators=(",", ":"),allow_nan=False).encode())


def positive(n):
    return type(n) is int and n>0


def require_key(key):
    require(isinstance(key,str) and re.fullmatch("[a-f0-9]{64}",key), "invalid digest")


def process_map(binding):
    return {role:p["pid"] for role,p in binding["roster"].items()}


def capture(binding, side):
    """Called only by an external boundary handshake. No file I/O in the measured window."""
    require(side in ("before","after"), "side")
    return receipt(binding,side,snapshot(process_map(binding)))


def receipt(binding,side,raw):
    return dict(schema_version=1,binding_sha256=signature(binding),side=side,snapshot=raw)


def validate_context(ctx):
    b = ctx["binding"]
    require(b["kind"] in ("synthetic","diagnostic") and b["position"]=="aa" and
            b["leader"]==2 and b["term"]==1 and positive(b["index"]) and b["index"]<=8, "position")
    for key in ("registration_sha256","boot_sha256","map_sha256","plan_sha256","fixture_sha256"):
        require_key(b[key])
    require(b["clock"]=="CLOCK_MONOTONIC" and re.fullmatch(r"time:\[[1-9][0-9]*\]",b["time_namespace"]),
            "clock")
    pids = process_map(b)
    require(set(pids)==ROLES and len(set(pids.values()))==4 and all(map(positive,pids.values())), "roster")
    for key in ("issued","scored","warm","drained","connected_ns","bridge_ns","start_ns","drain_ns",
                "gate_ns","after_ns","max_sweep_ns","max_extra_ns"):
        require(positive(ctx[key]), "not positive: "+key)
    require(ctx["issued"]==ctx["warm"]+ctx["scored"]+ctx["drained"] and ctx["drained"]==1
            and ctx["issued"]<=100000, "issued")
    require(ctx["connected_ns"]<ctx["bridge_ns"]<ctx["start_ns"]
            and ctx["start_ns"]+32_000_000_000<=ctx["drain_ns"]<ctx["gate_ns"]<=ctx["after_ns"],
            "invalid interval")
    return b


def check_snapshot(ctx,side,item):
    b=ctx["binding"]
    require(item["schema_version"]==1 and item["side"]==side
            and item["binding_sha256"]==signature(b),"foreign block or side")
    s=item["snapshot"]
    require(s["schema_version"]==1 and all(s[k]==b[k] for k in ("boot_sha256","clock","time_namespace"))
            and positive(s["ticks_per_second"]), "clock or boot")
    require(s["sched_schedstats"] in (None,0,1), "configuration")
    start,end=s["started_ns"],s["finished_ns"]
    require(positive(start) and positive(end) and 0<end-start<=ctx["max_sweep_ns"],"sweep length")
    lo,hi=(ctx["connected_ns"],ctx["bridge_ns"]) if side=="before" else (ctx["drain_ns"],ctx["gate_ns"])
    require(lo<=start<end<=hi,"wrong side of fence")
    require((ctx["start_ns"]-start if side=="before" else end-ctx["drain_ns"])<=ctx["max_extra_ns"],
            "excess boundary gap")
    require(set(s["processes"])==ROLES,"missing process")
    tasks={}
    spans=[]
    for role,process in s["processes"].items():
        expected=b["roster"][role]
        pid=process["pid"]
        require(pid==expected["pid"] and positive(process["start_ticks"])
                and process["start_ticks"]==expected["start_ticks"], "process identity")
        a,z=process["started_ns"],process["finished_ns"]
        require(start<=a<z<=end,"process span")
        spans.append((a,z))
        last=a
        grid={x["tid"]:x["start_ticks"] for x in expected["grid"]}
        require(len(grid)==len(expected["grid"]) and (not grid if role=="client" else bool(grid)), "grid set")
        found=set()
        for row in process["tasks"]:
            tid=row["tid"]
            require(positive(tid) and positive(row["start_ticks"]) and tid not in tasks,"duplicate TID")
            require(last<=row["started_ns"]<row["finished_ns"]<=z, "task span")
            last=row["finished_ns"]
            mask=row["allowed_cpus"]
            require(mask and mask==sorted(set(mask)) and all(type(v) is int and v>=0 for v in mask), "CPU mask")
            if tid==pid:
                require(row["start_ticks"]==expected["start_ticks"] and mask==expected["main_cpu"], "main task")
            if tid in grid or row["name"]=="hydracache-grid":
                require(role!="client" and grid.get(tid)==row["start_ticks"]
                        and row["name"]=="hydracache-grid" and mask==[2+int(role[-1])], "grid task")
                found.add(tid)
                group=role+"/grid"
            else:
                group="client" if role=="client" else role+"/other"
            for field in FIELDS:
                value=row[field]
                require(value is None or type(value) is int and value>=0,"invalid counter")
            tasks[tid]=(role,group,row)
        require(pid in tasks and tasks[pid][0]==role and found==set(grid),"incomplete task group")
    spans.sort()
    require(all(x[1]<=y[0] for x,y in zip(spans,spans[1:])),"overlapping process spans")
    return tasks


def evaluate(ctx,before,after):
    b=validate_context(ctx)
    first,last=[check_snapshot(ctx,k,v) for k,v in (("before",before),("after",after))]
    require(first.keys()==last.keys(), "task roster changed")
    x,y=before["snapshot"],after["snapshot"]
    require(all(x[k]==y[k] for k in ("ticks_per_second","sched_schedstats")), "configuration changed")
    low=y["started_ns"]-x["finished_ns"]
    high=y["finished_ns"]-x["started_ns"]
    mid=(low+high)/2
    groups=defaultdict(list)
    for tid,(role,group,a) in first.items():
        other,kind,z=last[tid]
        require(role==other and kind==group and all(a[k]==z[k] for k in ("start_ticks","name","allowed_cpus")),
                "task identity or affinity")
        diff={}
        for field in FIELDS:
            v,w=a[field],z[field]
            if v is None or w is None:
                diff[field]=None
            else:
                require(w>=v, "counter reset: "+field)
                diff[field]=w-v
        groups[group].append(dict(tid=tid,delta=diff))
    result={}
    for group,rows in groups.items():
        metrics={}
        for field in FIELDS:
            values=[r["delta"][field] for r in rows]
            complete=None not in values
            total=sum(values) if complete else None
            # A zero on one idle task is allowed. All-zero wait is never a measured absence.
            usable=complete and (total>0 or field not in ("runqueue_wait_ns","timeslices","cpu_ns"))
            metrics[field]=dict(observed_delta=total,available=len(values)-values.count(None),
                                increasing=sum(v is not None and v>0 for v in values),
                                per_second=total*1e9/mid if usable else None,
                                per_get=total/ctx["issued"] if usable else None)
        viable=all(metrics[k]["per_get"] is not None for k in FIELDS)
        result[group]=dict(threads=rows,metrics=metrics,complete_and_moving=viable)
    return dict(schema_version=1,release_eligible=False,new_load_admitted=False,kind=b["kind"],
                index=b["index"],context_sha256=signature(ctx),issued=ctx["issued"],scored=ctx["scored"],
                sweep_ns=[s["finished_ns"]-s["started_ns"] for s in (x,y)],
                span_ns=dict(lower=low,midpoint=mid,upper=high),
                extra_ns=dict(before=ctx["start_ns"]-x["started_ns"],after=y["finished_ns"]-ctx["drain_ns"]),
                groups=result,all_groups_usable=all(g["complete_and_moving"] for g in result.values()))


def unique(pairs):
    result={}
    for name,value in pairs:
        require(name not in result, "duplicate JSON key")
        result[name]=value
    return result


def import_pair(folder,manifest_pin,expected_ctx):
    """External pins for the manifest and expected block context are both mandatory."""
    require_key(manifest_pin)
    require_key(expected_ctx)
    require({p.name for p in folder.iterdir()}==FILES|{"manifest.json"} and
            all(p.is_file() and not p.is_symlink() for p in folder.iterdir()),"inventory")
    raw=(folder/"manifest.json").read_bytes()
    require(digest(raw)==manifest_pin,"manifest digest")
    manifest=json.loads(raw,object_pairs_hook=unique)
    require(set(manifest)==FILES, "missing receipt")
    payload={}
    for name in FILES:
        raw=(folder/name).read_bytes()
        require(digest(raw)==manifest[name], "receipt hash")
        payload[name]=json.loads(raw,object_pairs_hook=unique)
    ctx=payload["context.json"]
    require(signature(ctx)==expected_ctx,"foreign context")
    return evaluate(ctx,payload["before.json"],payload["after.json"])


def export_pair(folder,ctx,before,after):
    """Keep the original receipts even on failure. Never overwrite an earlier export."""
    folder.mkdir()
    manifest={name:write(folder/name,v) for name,v in
              (("context.json",ctx),("before.json",before),("after.json",after))}
    pin=write(folder/"manifest.json",manifest)
    return pin,import_pair(folder,pin,signature(ctx))

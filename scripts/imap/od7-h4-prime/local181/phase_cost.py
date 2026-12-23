"""§181. Match the six complete E/Linux P attempts in §161 to CPU, placement and events."""
from collections import Counter, defaultdict
from pathlib import Path
import json
import sys

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/"local180"))
import controls as old

DOC=old.ROOT/"docs/testing/imap/0.75"
SENSORS=("sdk","server","both")
PROCESSES=old.PROCESSES
ROLES=("F0","F1","L2")
STAGES=("hc2_dispatch","h2_get_read_index_context","hc2_read_quorum",
        "hc2_dispatch_done","hc2_reply_grpc_poll")
METRICS=("schedule","sdk","to_sdk","release_lag")
require=old.need


def quantile(xs):
    if not xs:
        return None
    return sorted(xs)[(99*len(xs)+99)//100-1]


def verify_thread(window, role, proc, lane):
    samples=[(window["boundaries"][edge]["timer"] if role=="generator" else
              window["boundaries"][edge]["reactors"][lane-1])["Ok"]
             for edge in ("before","window_end","after")]
    begin,mid,finish=samples
    require(all(row["affinity"]==str(lane) and row["processor"]==lane and row["pid"]==proc["pid"]
                and row["start_ticks"]==begin["start_ticks"] and row["tid"]==begin["tid"]
                for row in samples),"role placement")
    require(all(a["read_end_mono_ns"]<=b["read_begin_mono_ns"] and
                a["nr_migrations"]<=b["nr_migrations"] and
                all(a["schedstat"][k]<=b["schedstat"][k] for k in ("delay_ns","runtime_ns","intervals"))
                for a,b in zip(samples,samples[1:])), "scheduler counters")
    times={k:finish["schedstat"][k]-begin["schedstat"][k] for k in ("delay_ns","runtime_ns","intervals")}
    return dict(thread=begin["tid"],thread_start=begin["start_ticks"],pin=lane,migrations=finish["nr_migrations"]-begin["nr_migrations"],
                scheduler_wait_ns=times["delay_ns"],on_cpu_ns=times["runtime_ns"],slices=times["intervals"])


def joined(block,attempts,previous,events):
    marks=block["server_marks"]
    mc=block["measurement"]
    exported=Counter()
    counts=Counter()
    # Restrict order checks to the stages of one request on one process.
    # Recorded timestamps are taken before acquiring a cross-thread lock.
    stages=defaultdict(dict)
    index=defaultdict(list)
    owner={}
    for row in marks["rows"]:
        slot,kind,fields=row["slot"],row["event"],row["fields"]
        require(type(slot) is int and slot in range(3),"event slot")
        counts[slot]+=1
        exported[slot,kind]+=1
        events[kind]+=1
        if kind in STAGES:
            identity=slot,int(fields[0]),int(fields[1])
            require(kind not in stages[identity],"duplicated request stage")
            stages[identity][kind]=row
        elif kind=="index_done":
            index[slot,row["context"]].append(row)
        elif kind=="owner_read":
            require((slot,row["context"]) not in owner,"duplicate owner_read")
            owner[slot,row["context"]]=row
        else:
            require(kind in ("send_started","send_finished","send_cancelled"),"unknown retained class")
    require(marks["scope"]=="process_relative_monotonic_ns" and not marks["errors"] and
            len(marks["receipts"])==3,"recording receipt")
    volume={}
    for slot,receipt in enumerate(marks["receipts"]):
        raw=receipt["written"]
        inc=receipt["total_file_bytes"]-previous[slot]
        require(raw>=counts[slot]>0 and receipt["dropped"]==0 and inc>0, "counter or cumulative bytes")
        volume[slot]=dict(epoch=marks["epoch"],written=raw,exported=counts[slot],
            omitted=raw-counts[slot],bytes_delta=inc,dropped=receipt["dropped"],
            sends=sum(v for (s,k),v in exported.items() if s==slot and k.startswith("send_")))
        previous[slot]=receipt["total_file_bytes"]
    native=mc["transport"] if mc["transport"] else mc["request_identities"]
    result={}
    for tag in native["rows"]:
        ident=tag["id"]
        slot=attempts[ident]["owner_slot"]
        key=slot,tag["generation"],tag["correlation"]
        require(tag["generation"]==75001+slot and ident not in result and key in stages,"missing GET or generation")
        entry=stages.pop(key)
        require(set(entry)==set(STAGES),"partial event chain")
        stamp=[entry[k]["server_mono_ns"] for k in STAGES]
        require(stamp==sorted(stamp),"request timeline reversed")
        ctx=entry["h2_get_read_index_context"]["fields"][2]
        linked=owner.pop((slot,ctx),None)
        require(linked and len(index[slot,ctx])==1 and linked["fields"][0]=="true", "ReadIndex context")
        result[ident]=dict(generation=key[1],correlation=key[2],
            dispatch_to_poll_ns=stamp[4]-stamp[0],dispatch_to_quorum_ns=stamp[2]-stamp[0],
            quorum_to_done_ns=stamp[3]-stamp[2],done_to_poll_ns=stamp[4]-stamp[3],
            quorum_field_ns=int(entry["hc2_read_quorum"]["fields"][2]),
            index_elapsed_ns=int(index[slot,ctx][0]["fields"][0]))
    require(not stages and not owner and set(result)==set(attempts),"incomplete request roster")
    return volume,result


def clocks(r):
    a=r["primary"]
    end=a["reply_ns"]
    require(0<=r["scheduled_ns"]<=r["released_ns"]<=a["start_ns"]<end<=r["done_ns"]
            and not r["issue"] and not a["issue"] and r["owner_slot"]==r["endpoint_slot"],
            "GET ordering, owner or outcome")
    return dict(schedule=end-r["scheduled_ns"],sdk=end-a["start_ns"],
                to_sdk=a["start_ns"]-r["scheduled_ns"],release_lag=r["released_ns"]-r["scheduled_ns"])


def process_windows(shared,run,source,document,block,history,table,volume):
    i=block["index"]
    for phase in ("warmup","measurement"):
        phase_data=block[phase]
        cp=source(f"evidence/cpu-block-{i:03d}-{phase}.json")
        require(cp["map_sha256"]==old.MAP and cp["phase"]==phase and cp["passed"] is True and
                cp["clock"]==phase_data["clock"] and cp["elapsed_ns"]==phase_data["phase"]["elapsed_ns"]
                and cp["window_end_ns"]==phase_data["window_end_ns"],"CPU receipt")
        views=phase_data["resources"]
        require(all(len(views[n])==4 for n in ("before","window_end","after")),"missing CPU")
        for j,(role,proc) in enumerate(zip(PROCESSES,run["processes"],strict=True)):
            samples=[views[s][j] for s in ("before","window_end","after")]
            require(all(r["process"]==proc and r["read_begin_mono_ns"]<=r["read_end_mono_ns"] for r in samples) and
                    all(r["read_end_mono_ns"]<=s["read_begin_mono_ns"] for r,s in zip(samples,samples[1:])) and
                    all(r["affinity"]["Ok"]=="0,5-7" for r in (samples[0],samples[-1])),
                    "wrong process or general CPU mask")
            a,b,c=[r["usage"]["Ok"] for r in samples]
            require(a["start_ticks"]==b["start_ticks"]==c["start_ticks"] and
                    all(0<=a[f]<=b[f]<=c[f] for f in ("system_ticks","user_ticks")),"counter decrease")
            t=verify_thread(cp,role,proc,j or 4)
            # The pacer thread is phase-scoped. The generator process and member reactors persist.
            identity=(proc["pid"],a["start_ticks"],(t["thread"],t["thread_start"]) if j else None)
            if role in history:
                last,stamp,prior=history[role]
                require(last==identity and stamp<=samples[0]["read_begin_mono_ns"] and
                        all(prior[f]<=a[f] for f in ("system_ticks","user_ticks")), "phase continuity")
            history[role]=(identity,samples[-1]["read_end_mono_ns"],c)
            row={**shared,"phase":phase,"role":role,"pid":proc["pid"],**t,
                 "user":c["user_ticks"]-a["user_ticks"],"system":c["system_ticks"]-a["system_ticks"],
                 "ticks":sum(c[f]-a[f] for f in ("user_ticks","system_ticks")),
                 "drain_ticks":sum(c[f]-b[f] for f in ("user_ticks","system_ticks"))}
            if phase=="measurement":
                check=document["blocks"][i][phase]["cpu"]["combined"][j]
                require(check["process"]==proc and check["cpu_clock_ticks_per_sec"]==100 and
                        row["user"]==check["user_ticks"] and row["system"]==check["system_ticks"],
                        "ticks disagree with control")
            row.update(dict(epoch=None,written=None,exported=None,omitted=None,bytes_delta=None,
                            dropped=None,sends=None))
            if phase=="measurement" and j and volume:
                row.update(volume[j-1])
            table.append(row)


def validate_placement(run, block, previous):
    before, after = (block["placement"][s]["Ok"] for s in ("before", "after"))
    members = run["members"]
    roster = [(x["role"], x["slot"]) for x in run["processes"]]
    require(tuple(roster) == old.ROLES and len({p["pid"] for p in run["processes"]}) == 4,
            "CPU role roster")
    require(len(members) == 3 and all(
        m["slot"] == slot and m["connection_generation"] == 75001 + slot
        and m["pid"] == run["processes"][slot+1]["pid"] for slot, m in enumerate(members)),
        "member identity")
    require(before == after and (previous is None or previous == before)
            and before["leader"]["node_id"] == members[2]["node_id"]
            and {x["node_id"] for x in before["members"]} == {x["node_id"] for x in members}
            and len(before["primary"]) == 271 and set(before["primary"]) == set(range(3)),
            "changed leader, term or placement")
    return before


def positions(archive, attempt, registered, saved, out, meta):
    prefix="rplain-01-p/attempts/"+attempt+"/"
    payload=archive.read(prefix+"archive/evidence.tar.gz")
    report=archive.read(prefix+"analysis.json")
    require(old.digest(payload)==registered["archive_sha256"] and
            old.digest(report)==registered["analysis_sha256"],"input fingerprints")
    files=old.raw_files(payload)
    document=json.loads(report)
    def source(name):
        return json.loads(files[name])
    run=source("evidence/run.json")
    receipt=source("attempt-receipt.json")["attempt"]
    sensor=receipt["sensors"]
    rev=receipt["replicate"]
    require(receipt["attempt_id"]==attempt==f"plain-e-linux-{sensor}-{rev}-p" and
            run["observation_sensors"]==sensor and sensor in SENSORS and
            run["order"]==("ABBABAAB","BAABABBA")[rev-1] and run["map_sha256"]==old.MAP
            and run["processes"][0]["role"]=="generator" and run["quickack_variant"]=="E"
            and run["clk_tck"]==100 and run["payload_bytes"]==128,"registered inputs")
    previous=[0,0,0]
    history={}
    seen=set()
    event=Counter()
    points=defaultdict(list)
    ownmap=None
    placement=None
    shared=dict(attempt=attempt,sensors=sensor,traversal=rev)
    for i,arm in enumerate(run["order"]):
        block=source(f"evidence/block-{i:03}.json")
        phase=block["measurement"]
        require(block["passed"] and block["placement_stable"] and block["index"]==i and
                block["arm"]==arm and block["marked"] is (arm=="B") and block["write_counters_unchanged"]
                and block["warmup"]["passed"] and phase["passed"], "block check")
        placement=validate_placement(run,block,placement)
        attempts={r["id"]:r for r in phase["phase"]["attempts"]}
        require(len(attempts)==len(phase["phase"]["attempts"])==12288 and
                set(attempts)==set(range(12288)),"GET roster")
        fp=old.digest(bytes(attempts[i]["owner_slot"] for i in range(len(attempts))))
        if ownmap is None:
            ownmap=fp
        require(ownmap==fp,"placement changed")
        tracing=arm=="B" and sensor in ("server","both")
        require(tracing==(block["server_marks"] is not None),"server sensor state")
        require((arm=="B" and sensor!="server")==bool(phase["transport"]),"SDK sensor state")
        volume,links={},{}
        if tracing:
            marks=block["server_marks"]
            require(type(marks["epoch"]) is int and marks["epoch"]>max(seen,default=0),"epoch replay")
            seen.add(marks["epoch"])
            volume,links=joined(block,attempts,previous,event)
        keys=dict(shared,block=i,arm=arm,term=placement["leader"]["term"])
        process_windows(keys,run,source,document,block,history,out["process"],volume)
        subset=defaultdict(list)
        for op,item in attempts.items():
            role=ROLES[item["owner_slot"]]
            row=dict(block=i,id=op,**clocks(item))
            row.update(links.get(op,{}))
            for group in (role,"all"):
                subset[group].append(row)
                points[arm,group].append(row)
        for role,samples in subset.items():
            q=dict(keys,role=role,n=len(samples))
            q.update({k+"_p99_ns":quantile([v[k] for v in samples]) for k in METRICS})
            for name in ("dispatch_to_poll_ns","dispatch_to_quorum_ns","quorum_to_done_ns",
                         "done_to_poll_ns","quorum_field_ns","index_elapsed_ns"):
                q["p99_"+name]=quantile([v[name] for v in samples]) if tracing else None
            out["blocks"].append(q)
    if saved is not None:
        require(event==Counter(saved["events"]) and
                sum(r["written"] for r in out["process"] if r["attempt"]==attempt and r["written"])==
                    saved["written"],"prior event count")
    meta.append(dict(shared,archive_sha256=old.digest(payload),analysis_sha256=old.digest(report),
                     owners_by_id_sha256=ownmap,events_retained=sum(event.values()),
                     cumulative_bytes=sum(previous),epochs=len(seen)))
    for role in (*ROLES,"all"):
        pids=[v for v in out["process"] if v["attempt"]==attempt and v["phase"]=="measurement" and
              v["role"]==role]
        for metric,ref in zip(("schedule","sdk"),old.CLOCKS,strict=True):
            left=points["A",role]
            right=points["B",role]
            require(len(left)==len(right)>0,"length")
            n=len(left)
            a,b=(quantile([r[metric] for r in side]) for side in (left,right))
            if role!="L2":
                expected=registered["p99"][{"F0":old.SCOPES[1],"F1":old.SCOPES[2],"all":"all"}[role]][ref]
                require((expected["a_p99_ns"],expected["b_p99_ns"],expected["count_per_arm"],
                         expected["within_5_percent"])==(a,b,n,old.exact(a,b)), "raw p99")
            out["gates"].append(dict(shared,role=role,clock=metric,n=n,rank=(99*n+99)//100,
                a_ns=a,b_ns=b,delta_ns=b-a,change_pct=round(100*(b-a)/a,5),
                gate=old.exact(a,b) if role!="L2" else "descriptive"))
            if role not in ("F0","F1"):
                continue
            for arm,source_rows in (("A",left),("B",right)):
                ordered=sorted(source_rows,key=lambda v:(v[metric],v["block"],v["id"]))
                pos=(99*n+99)//100
                for rank,v in enumerate(ordered[pos-1:],pos):
                    counter,=[p for p in pids if p["block"]==v["block"]]
                    row=dict(shared,role=role,clock=metric,arm=arm,rank=rank,p99_boundary=rank==pos,
                             at_boundary_latency=ordered[pos-1][metric]==v[metric],
                             block=v["block"],id=v["id"],pin=counter["pin"],process_ticks=counter["ticks"],
                             reactor_wait_ns=counter["scheduler_wait_ns"],reactor_run_ns=counter["on_cpu_ns"],
                             recorded=counter["written"],exported=counter["exported"])
                    for name in (*METRICS,"generation","correlation","dispatch_to_poll_ns",
                                 "dispatch_to_quorum_ns","quorum_to_done_ns","done_to_poll_ns",
                                 "quorum_field_ns","index_elapsed_ns"):
                        row[name]=v.get(name)
                    out["tail"].append(row)
        if role=="all":
            continue
        for arm in "AB":
            cases=[r for r in pids if r["arm"]==arm]
            require(len(cases)==4 and len({r["thread"] for r in cases})==1,"reactor identity")
            sums={key:sum(r[key] or 0 for r in cases) for key in
                  ("ticks","drain_ticks","scheduler_wait_ns","on_cpu_ns","slices","migrations","written",
                   "exported","omitted","bytes_delta","dropped")}
            out["cost"].append(dict(shared,role=role,arm=arm,pin=cases[0]["pin"],**sums))


def audit(dest):
    dest.mkdir()
    source=DOC/"od7-local-161"
    control={r["attempt"]:r for r in json.loads((source/"observations.json").read_bytes())["rows"]}
    volume={r["attempt"]:r for r in json.loads((source/"event-volume.json").read_bytes())["rows"]}
    out=defaultdict(list)
    lineage=[]
    with old.open_part(4) as archive:
        for sensor in SENSORS:
            for rev in (1,2):
                key=f"plain-e-linux-{sensor}-{rev}-p"
                print(key,flush=True)
                positions(archive,key,control[key],volume.get(key),out,lineage)
    require(len({x["owners_by_id_sha256"] for x in lineage})==1,"owner ID map")
    require(len(out["process"])==384 and len(out["blocks"])==192,"block or process coverage")
    for group,records in out.items():
        old.table(dest/(group+".csv"),records)
    old.table(dest/"lineage.csv",lineage)
    totals={k:sum(r[k] for r in out["cost"]) for k in ("written","exported","omitted","dropped","bytes_delta")}
    require(totals["written"]==totals["exported"]+totals["omitted"] and totals["dropped"]==0 and
            totals["bytes_delta"]==sum(r["cumulative_bytes"] for r in lineage),"accounting")
    summary=dict(scope="archived plain E/Linux, 128 B",positions=6,blocks=48,measurements=48*12288,
        marked_server_gets=16*12288,server_epochs=sum(x["epochs"] for x in lineage),phase_processes=len(out["process"]),
        input_ownership=lineage[0]["owners_by_id_sha256"],totals=totals,source="retained rows only",
        registered_checks=36,passed=sum(v["gate"] is True for v in out["gates"]),
        admission=False,execution_authorized=False,qualification=False)
    old.write(dest/"summary.json",summary)
    print(summary)


if __name__=="__main__":
    audit(Path(sys.argv[1]))

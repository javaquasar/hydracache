"""§180. Read-only stopwatch, pause and counter reconstruction from sealed §161 ZIPs."""
from collections import Counter
import csv
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[4]
ARCHIVE = ROOT.parent/"od7-diagnostics-preserved/diagnostic-section-161-h4-repeat-20261217"
SEAL = "4e5b160e98a4f2d56862afb7792454d0f16f441c3ac6c661d075e46edfc0664a"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
ROLES = (("generator",None), ("member",0), ("member",1), ("member",2))
PROCESSES = ("generator","F0","F1","L2")
SCOPES = ("all","follower_slot_0","follower_slot_1")
CLOCKS = ("reply_from_schedule","reply_from_sdk")
STATS = ("attempts","successes","failures","unbound","skipped")


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(blob):
    return sha256(blob).hexdigest()


def write(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value,f,ensure_ascii=False,indent=2,sort_keys=True)
        f.write("\n")


def table(path, rows):
    with path.open("x", encoding="utf-8", newline="") as f:
        writer=csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def open_part(number):
    from hashlib import file_digest
    index=(ARCHIVE/"SHA256SUMS").read_bytes()
    need(digest(index)==SEAL,"§161 SHA256SUMS mismatch")
    entry,=[line for line in index.decode().splitlines() if line[66:].startswith(f"{number:02d}-")]
    source=ARCHIVE/entry[66:]
    with source.open("rb") as f:
        need(file_digest(f,"sha256").hexdigest()==entry[:64],"§161 ZIP mismatch")
    return zipfile.ZipFile(source)


def raw_files(blob, include_ledger=False):
    """Stream through the original TAR once, no archive paths written to disk."""
    items={}
    hashes={}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r|gz",bufsize=2**20) as tar:
        for record in tar:
            q=record.name
            if (not record.isfile() or not (q.startswith("evidence/") or
                    q.startswith("diag/window-") or q=="attempt-receipt.json" or
                    (include_ledger and (q=="diag/ports.json" or
                                         q.startswith("diag/h5-") and q.endswith(".jsonl"))))):
                continue
            need(q not in hashes and record.size<128*2**20,"duplicate or oversized entry")
            data=tar.extractfile(record).read()
            hashes[q]=digest(data)
            if (q=="attempt-receipt.json" or q.startswith(("diag/","evidence/quickack-block-","evidence/cpu-block-")) or
                    q in ("evidence/run.json","evidence/manifest.json") or
                    (q.startswith("evidence/block-") and q.endswith(".json"))):
                items[q]=data
    manifest=json.loads(items["evidence/manifest.json"])["files"]
    need(all(hashes.get("evidence/"+q)==value for q,value in manifest.items()),"evidence manifest")
    need(all(q[9:] in manifest for q in items if q.startswith("evidence/") and q!="evidence/manifest.json"),
         "unsealed evidence")
    return items


def rank(values):
    need(values and min(values)>0,"positive latencies")
    return sorted(values)[(99*len(values)+99)//100-1]


def exact(base, new):
    need(type(base) is int and type(new) is int and min(base,new)>0, "positive integer p99")
    return 20*abs(new-base)<=base


def cpu_gate(a,b):
    need(type(a) is int and type(b) is int and min(a,b)>=0,"integer ticks")
    return a>32 and 5*(b+32)<=6*(a-32)


def ticks(run, measurement, receipt, block, window):
    need(type(run.get("clk_tck")) is int and run["clk_tck"]==100,"required 100 Hz")
    need(tuple((p["role"],p["slot"]) for p in run["processes"])==ROLES and
         len({p["pid"] for p in run["processes"]})==4,"process roster")
    need(window["block_index"]==block and window["phase"]=="measurement" and
         window["clock"]==measurement["clock"] and
         window["elapsed_ns"]==measurement["phase"]["elapsed_ns"] and
         window["window_end_ns"]==measurement["window_end_ns"],"measurement window source")
    boundaries=("before","window_end","after")
    start=window["clock"]["bridge_before_ns"]
    if "boundaries" in window:
        # P records the reactor snapshots at all three boundaries but no H5 trace.
        markers=window["boundaries"]
        need(window["passed"] is True and window["map_sha256"]==MAP and
             window["reference_sha256"]==run["reference_sha256"] and
             window["quickack_variant"]==run["quickack_variant"] and
             set(markers)==set(boundaries),"plain CPU markers")
        cutoff=markers["window_end"]["read_begin_mono_ns"]
        drained=markers["after"]["read_end_mono_ns"]
        need(markers["before"]["read_end_mono_ns"]<=start and
             markers["window_end"]["read_end_mono_ns"]<=markers["after"]["read_begin_mono_ns"],
             "bracketed CPU snapshots")
    else:
        need(all(window["resources"][k]==v for k,v in measurement["resources"].items()),
             "instrumented CPU snapshot differs")
        cutoff=window["window_end_observed_mono_ns"]
        drained=window["drain_completed_observed_mono_ns"]
    need(start<=cutoff<=drained and window["window_end_ns"]<=window["elapsed_ns"],"phase monotonic")
    sources=measurement["resources"]
    need(set(sources)==set(boundaries) and all(len(sources[k])==4 for k in boundaries),"complete CPU phases")
    result=[]
    need(len(receipt)==4,"short CPU roster")
    for j,(proc,old) in enumerate(zip(run["processes"],receipt,strict=True)):
        before,middle,after=[sources[k][j] for k in boundaries]
        need(all(src["process"]==proc and src["read_begin_mono_ns"]<=src["read_end_mono_ns"]
                 for src in (before,middle,after)) and
             before["read_end_mono_ns"]<=start<=cutoff<=middle["read_begin_mono_ns"] and
             middle["read_end_mono_ns"]<=drained<=after["read_begin_mono_ns"],"drain boundaries")
        x,y,z=[s["usage"]["Ok"] for s in (before,middle,after)]
        need(x["start_ticks"]==y["start_ticks"]==z["start_ticks"]==old["process_start_ticks"]
             and old["process"]==proc and old["cpu_clock_ticks_per_sec"]==100 and
             old["cpu_censored"] is False,"CPU process changed")
        row={"block":block, "role":PROCESSES[j], "clk_tck":run["clk_tck"]}
        for field in ("user_ticks","system_ticks"):
            need(all(type(src[field]) is int for src in (x,y,z)) and
                 0<=x[field]<=y[field]<=z[field] and z[field]-x[field]==old[field],"combined ticks")
            for key,src in zip(boundaries,(x,y,z),strict=True):
                row[key+"_"+field]=src[field]
        row.update(through_window=sum(y[k]-x[k] for k in ("user_ticks","system_ticks")),
                   combined=sum(z[k]-x[k] for k in ("user_ticks","system_ticks")))
        row["drain_extra"]=row["combined"]-row["through_window"]
        result.append(row)
    return result


def counter_rows(run,i,arm,receipt,owners):
    variant=run["quickack_variant"]
    need(receipt["map_sha256"]==MAP and receipt["reference_sha256"]==run["reference_sha256"]
         and receipt["passed"] is True and receipt["quickack_variant"]==variant and
         receipt["window"]==f"block-{i:03d}-measurement" and
         receipt["planned"]==sum(owners.values()) and len(receipt["slots"])==3,"counter receipt")
    out=[]
    for slot,item in enumerate(sorted(receipt["slots"],key=lambda x:x["slot"])):
        need(item["slot"]==slot and item["variant"]==variant and item["passed"] is True and
             item["expected_values"]==owners[slot], "counter slot")
        result=dict(block=i,arm=arm,slot=slot,gets=owners[slot])
        for kind in ("window_update","value"):
            before,after=(item[key][kind] for key in ("before","after"))
            need(set(before)==set(after)==set(STATS),"counter fields")
            for name in STATS:
                need(type(before[name]) is int and type(after[name]) is int and
                     after[name]>=before[name]>=0, "nonnegative counters")
                result[f"{kind}_{name}"]=after[name]-before[name]
            need(result[kind+"_attempts"]==result[kind+"_successes"] and
                 result[kind+"_failures"]==result[kind+"_unbound"]==0,"QUICKACK failed")
        need(result["value_attempts"]+result["value_skipped"]==owners[slot] and
             result["value_attempts"]==(owners[slot] if variant=="E" else 0),"Value calls")
        if variant=="B":
            need(result["window_update_attempts"]==0,"disabled window call")
        out.append(result)
    return out


def measure(part, name, rows, baseline, data):
    decode=lambda q:json.loads(data[q])
    run=decode("evidence/run.json")
    spec=decode("attempt-receipt.json")["attempt"]
    need(spec["attempt_id"]==name==baseline["attempt_id"] and
         spec["map_sha256"]==run["map_sha256"]==MAP and run["payload_bytes"]==128 and
         spec["quickack_variant"]==run["quickack_variant"] and spec["order"]==run["order"] and
         spec["operations_per_block"]==run["operations_per_block"],"attempt roster")
    n=run["operations_per_block"]
    short=n==1024
    order=run["order"]
    need((short and order=="ABBA") or (not short and order in ("ABBABAAB","BAABABBA")),"order")
    values={a:{s:{c:[] for c in CLOCKS} for s in SCOPES} for a in "AB"}
    cpu=[]
    calls=[]
    pauses=[]
    for i,arm in enumerate(order):
        block=decode(f"evidence/block-{i:03}.json")
        need(block["index"]==i and block["arm"]==arm and block["passed"] is True and
             block["marked"] is (arm=="B"),"block identity")
        m=block["measurement"]
        attempts=m["phase"]["attempts"]
        need(m["passed"] is True and len(attempts)==n and
             {r["id"] for r in attempts}==set(range(n)), "complete measurement")
        w=decode(("diag/window-" if name.endswith("-i") else "evidence/cpu-block-")
                 +f"{i:03}-measurement.json")
        old=baseline["blocks"][i]["measurement"]["cpu"]["combined"]
        cpu.extend(dict(attempt=name,arm=arm,**e) for e in ticks(run,m,old,i,w))
        owners=Counter()
        for row in attempts:
            slot=row["owner_slot"]
            owners[slot]+=1
            reply=row["primary"]["reply_ns"]
            sdk=reply-row["primary"]["start_ns"]
            scheduled=reply-row["scheduled_ns"]
            need(type(row["id"]) is int and slot==row["endpoint_slot"] and slot in range(3)
                 and row["issue"] is None and row["primary"]["issue"] is None and
                 scheduled>=sdk>0 and reply<=row["done_ns"],"primary outcome")
            for scope in (("all",SCOPES[slot+1]) if slot<2 else ("all",)):
                values[arm][scope][CLOCKS[0]].append(scheduled)
                values[arm][scope][CLOCKS[1]].append(sdk)
            if "-c1-" in name and sdk>=25_000_000:
                pauses.append(dict(attempt=name,arm=arm,block=i,slot=slot,id=row["id"],
                                   sdk_ns=sdk,ge40=sdk>=40_000_000,ack_link="unproven"))
        q=decode(f"evidence/quickack-block-{i:03}-measurement.json")
        calls.extend(dict(attempt=name,**x) for x in counter_rows(run,i,arm,q,owners))
    arms={}
    for arm in "AB":
        full=sum(e["combined"] for e in cpu if e["arm"]==arm)
        partial=sum(e["through_window"] for e in cpu if e["arm"]==arm)
        need(full==baseline["cpu_ticks_by_arm"][arm],"combined differs from reference")
        metrics={}
        for scope in SCOPES:
            for clock in CLOCKS:
                v=values[arm][scope][clock]
                p=rank(v)
                old=baseline["six_p99"][scope][clock]
                need(old["count_per_arm"]==len(v) and old[arm.lower()+"_p99_ns"]==p,"p99 changed")
                metrics[scope+"/"+clock]=(p,len(v))
        arms[arm]=dict(ticks=full,window=partial,n=len(values[arm]["all"][CLOCKS[0]]),p99=metrics)
    for label,seq in (("cpu",cpu),("counters",calls),("pauses",pauses)):
        rows[label].extend(seq)
    tag=spec["quickack_variant"]
    for arm in "AB":
        c=[r for r in calls if r["arm"]==arm]
        p=[r for r in pauses if r["arm"]==arm]
        rows["arms"].append(dict(part=part,attempt=name,arm=arm,variant=tag,per_arm=arms[arm]["n"],
            combined=arms[arm]["ticks"],through_window=arms[arm]["window"],
            window_calls=sum(x["window_update_attempts"] for x in c),
            window_skips=sum(x["window_update_skipped"] for x in c),
            sdk_ge25=len(p) if "-c1-" in name else None,
            sdk_ge40=sum(x["ge40"] for x in p) if "-c1-" in name else None))
    return arms


def compare(rows,kind,left,a,right,b):
    need(a["n"]==b["n"] and a["n"] in (49152,65536) and len(a["p99"])==len(b["p99"])==6,
         "full matching denominators")
    count=0
    for metric,(p,n) in a["p99"].items():
        q,n2=b["p99"][metric]
        need(n==n2,"p99 denominator")
        count+=int(exact(p,q))
        rows["quantiles"].append(dict(kind=kind,baseline=left,candidate=right,
            metric=metric,n=n,base_ns=p,test_ns=q,within_5pct=exact(p,q)))
    rows["gates"].append(dict(kind=kind,baseline=left,candidate=right,n=a["n"],
        a_ticks=a["ticks"],b_ticks=b["ticks"],a_to_cutoff=a["window"],b_to_cutoff=b["window"],
        admitted_cpu=cpu_gate(a["ticks"],b["ticks"]),cutoff_counterfactual=cpu_gate(a["window"],b["window"]),
        passed_p99=count))


def audit(out):
    rows={key:[] for key in ("cpu","counters","pauses","arms","quantiles","gates","indexed")}
    out.mkdir()
    arms={}
    for part in (5,4,6,7):
        with open_part(part) as z:
            for q in sorted(s for s in z.namelist() if s.endswith("/archive/evidence.tar.gz")):
                name=q.split("/")[-3]
                if part==5 and "-d-c1-" not in name:
                    continue
                print(part,name,flush=True)
                payload=z.read(q)
                if part==6 and name=="pair-d-c1-both-1-p":
                    with tarfile.open(fileobj=io.BytesIO(payload),mode="r:gz") as stop:
                        receipt=json.load(stop.extractfile("attempt-receipt.json"))
                        verdict=json.load(stop.extractfile("evidence/verdict.json"))
                        need(receipt["exit_code"]==101 and receipt["status"]=="failed" and
                             verdict["passed"] is False and verdict["attempted_blocks"]==0 and
                             verdict["error"].startswith("different leader slot: expected 2, observed 0") and
                             not any(n.startswith("evidence/block-") for n in stop.getnames()),
                             "unexpected D/C1 stop")
                        write(out/"placement-stop.json",dict(attempt=name,archive_sha256=digest(payload),
                              expected=2,observed=0,attempted_blocks=0,exit_code=101,admissible=False))
                    continue
                reference=z.read(q.removesuffix("archive/evidence.tar.gz")+"analysis.json")
                rows["indexed"].append(dict(part=part,attempt=name,raw_sha256=digest(payload),
                                            analysis_sha256=digest(reference)))
                snap=measure(part,name,rows,json.loads(reference),raw_files(payload))
                arms[name]=snap
                if part!=5:
                    compare(rows,"mark",name+"/A",snap["A"],name+"/B",snap["B"])
    for t in (1,2):
        stem=f"pair-b-linux-both-{t}-"
        for label in "AB":
            compare(rows,"P/I",stem+"p/"+label,arms[stem+"p"][label],
                    stem+"i/"+label,arms[stem+"i"][label])
    need(len(arms)==19 and len(rows["cpu"])==592 and len(rows["gates"])==22,"missing positions")
    for group,records in rows.items():
        table(out/(group+".csv"),records)
    pairs=[s for s in rows["gates"] if s["kind"]=="P/I"]
    result=dict(source="§161 measurement phases only",attempts=len(arms),process_windows=len(rows["cpu"]),
        total_gets=sum(x["per_arm"] for x in rows["arms"]),cpu_pass=sum(x["admitted_cpu"] for x in rows["gates"]),
        cpu_tests=len(rows["gates"]),additional_ticks=sum(x["drain_extra"] for x in rows["cpu"]),
        positive_drain_windows=sum(x["drain_extra"]>0 for x in rows["cpu"]),
        changed_if_cut_short=sum(x["admitted_cpu"]!=x["cutoff_counterfactual"] for x in rows["gates"]),
        pi_pass_p99=sum(x["passed_p99"] for x in pairs),pi_cpu_pass=sum(x["admitted_cpu"] for x in pairs),
        frequency_hz=100,window="before-to-after",qualification=False,live_attempts=0)
    write(out/"result.json",result)
    print(result)


if __name__=="__main__":
    audit(Path(sys.argv[1]))

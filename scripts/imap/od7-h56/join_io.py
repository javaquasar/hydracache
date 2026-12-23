"""Conservative association of an owner HTTP proof with private stream observations.

Each retained candidate is unique over *all* inbound streams of the owner
during the entire possible send-to-handler interval. This is a timing and
byte-count witness, not a decoded proof at the socket. No nearest-neighbour
fallback. Keep every rejection, including duplicate claims on one read.
"""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
import argparse
import gzip
import json
import math


def require(ok, text):
    if not ok:
        raise ValueError(text)


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as f:
        import hashlib
        return hashlib.file_digest(f,"sha256").hexdigest()


def origin(path, expected):
    lo, hi = 0, 1 << 64
    with path.open(encoding="utf-8") as f:
        header=next(f).rstrip().split("\t")
        require(header[0]=="od7-h6-v1" and header[3:]==[expected["boot_id"],expected["time_namespace"]],
                "incompatible process clock identity")
        for line in f:
            if "\tclock_" not in line:
                continue
            t,epoch,kind,_,_,lower,upper=line.rstrip().split("\t")
            require(kind in ("clock_origin","clock_begin","clock_end"),"unknown clock")
            lo=max(lo,int(lower)-int(t))
            hi=min(hi,int(upper)-int(t))
            require(lo<=hi,f"contradictory clock brackets in {path.name} at epoch {epoch}: {line!r}")
    require(lo>0,"missing process clock")
    return lo,hi


def intervals(data, ports):
    """Stream-local cumulative TCP offsets from the original client SYN."""
    packets=defaultdict(list)
    seq0={}
    broken=set()
    with (data/"tcp.tsv").open(encoding="ascii") as f:
        require(next(f).split()==["mono_lo_ns","mono_hi_ns","sport","dport","seq","ack","length","flags"],"TCP header")
        for line in f:
            l,r,sp,dp,seq,ack,n,fl=line.split()
            dp=int(dp)
            if dp not in ports:
                continue
            sp,n=int(sp),int(n)
            flow=(dp,sp)
            if "S" in fl:
                if flow in seq0:
                    broken.add(flow)
                seq0[flow]=(int(seq)+1) % (1<<32)
            if not n:
                continue
            if flow not in seq0:
                broken.add(flow)
                continue
            pos=(int(seq)-seq0[flow]) % (1<<32)
            if pos!=0 and (not packets[flow] or packets[flow][-1][0]!=pos):
                broken.add(flow)
            if pos==0 and packets[flow]:
                broken.add(flow)
            packets[flow].append((pos+n,pos,int(l),int(r)))
    return packets,broken


def reads(path, ports, packets, broken):
    last, seen, offset, flow_ids = {},set(),Counter(),{}
    skipped=Counter()
    positive=[]
    with path.open(encoding="ascii") as f:
        require(next(f).split()==["ordinal","stream","local","remote","event","mono_ns","parent_ns","bytes"],"I/O header")
        for number,line in enumerate(f,1):
            order,key,loc,peer,kind,ts,prior,n=line.split()
            require(int(order)==number and int(loc) in ports,"I/O ordinal gap or wrong local port")
            flow=(int(loc),int(peer))
            if flow_ids.setdefault(flow,key)!=key:
                broken.add(flow)
            at,parent,count=int(ts),int(prior),int(n)
            require(0<parent<=at,"invalid poll/event timestamps")
            if kind=="readable":
                last[key]=[parent,at,None]
            elif kind=="waker":
                if key in last and last[key][1]==parent and last[key][2] is None:
                    last[key][2]=at
                else:
                    last.pop(key,None)
            elif kind=="read":
                bounds=last.pop(key,None)
                before=offset[flow]
                offset[flow]+=count
                pos=bisect_left(packets[flow],(offset[flow],))
                pkt=packets[flow][pos] if pos<len(packets[flow]) else None
                if pkt is None or pkt[:2]!=(offset[flow],before):
                    skipped["packet_boundary"]+=1
                    pkt=None
                positive.append((at,parent,flow,number,key,bounds,pkt,before,count))
            elif kind in ("pending","eof","error"):
                last.pop(key,None)
            else:
                raise ValueError("unexpected stream event")
    return sorted(positive),dict(skipped)


def candidate(row, clocks, streams, broken):
    owner,leader=row["owner_pid"],row["leader_pid"]
    pair=[x for x in row["causal_path"] if x["event"] in ("http_send_submit","http_envelope_received")
          and x["fields"][0]=="MsgReadIndexResp"]
    if len(pair)!=2:
        return {"reason":"missing_or_duplicate_proof_path"}
    tx,rx=pair
    require(tx["pid"]==leader and rx["pid"]==owner and tx["fields"][:5]==rx["fields"][:5]
            and tx["context"]==rx["context"]==row["context"],"mismatched proof context")
    start,end=clocks[leader],clocks[owner]
    sent=[tx["ns"]+v for v in start]
    received=[rx["ns"]+v for v in end]
    obs={"send":sent,"received":received}
    values=streams[owner]
    lo=bisect_left(values,(sent[0],))
    hi=bisect_right(values,(received[1]+1,))
    obs["reads_in_possible_interval"]=hi-lo
    if hi-lo!=1:
        return obs|{"reason":"multiple_or_no_reads"}
    done,poll,flow,line,key,wake,packet,offset,n=values[lo]
    obs.update(local_port=flow[0],peer_port=flow[1],io_ordinal=line,stream=key,read=[poll,done],byte_range=[offset,offset+n])
    if flow in broken or not packet:
        return obs|{"reason":"unresolved_byte_range"}
    obs["loopback"]=[packet[2],packet[3]]
    if not wake or wake[2] is None:
        return obs|{"reason":"no_single_readiness_wake"}
    ep,ready,waker=wake
    obs.update(epoll_return=ep,readable=ready,waker=waker)
    if not sent[1]<=packet[2]<=packet[3]<=ep<=ready<=waker<=poll<=done<=received[0]:
        return obs|{"reason":"order_not_proved"}
    obs["intervals_ns"]={"submit_to_loopback":[packet[2]-sent[1],packet[3]-sent[0]],
        "loopback_to_epoll":[ep-packet[3],ep-packet[2]],"epoll_to_waker":[waker-ep]*2,
        "waker_to_poll":[poll-waker]*2,"positive_poll":[done-poll]*2,
        "read_to_envelope":[received[0]-done,received[1]-done]}
    return obs|{"reason":"unique_candidate"}


def percentiles(items):
    values=sorted(items)
    return {f"p{k}":values[math.ceil(k*len(values)/100)-1] for k in (50,95,99)} if values else {}


def run(data,h6,output):
    output.mkdir()
    summary=read(h6/"summary.json")
    require(summary["fixture_run_sha256"]==digest(data/"evidence/run.json"),"H6 input from another run")
    tcp=read(data/"tcp.json")
    require(tcp["valid"] is True and tcp["dropped"]==0 and not tcp["clock_rejected"],"incomplete TCP evidence")
    diag=data/"diag"
    ports=set(read(diag/"ports.json")["member"])
    packets,broken=intervals(data,ports)
    streams,clocks,skipped,hashes={},{},{},{}
    for file in sorted(diag.glob("io-*.tsv")):
        pid=int(file.stem.split("-")[1])
        process=diag/f"h6-{pid}.tsv"
        require(summary["raw_sha256"][process.name]==digest(process),"H6 raw trace mismatch")
        clocks[pid]=origin(process,tcp["clock_identity"])
        streams[pid],skipped[pid]=reads(file,ports,packets,broken)
        hashes[file.name]=digest(file)
    require(len(streams)==3,"not three IO logs")
    del packets
    records=[]
    epochs=Counter()
    keys=set()
    file=h6/"requests.jsonl"
    if not file.exists():
        file=h6/"requests.jsonl.gz"
    opener=gzip.open if file.suffix==".gz" else open
    with opener(file,"rt",encoding="utf-8") as rows:
        for line in rows:
            row=json.loads(line)
            identity=(row["block"],row["id"])
            require(identity not in keys,"duplicate GET")
            keys.add(identity)
            record={k:row.get(k) for k in ("block","id","slot","context","term","generation","correlation",
                    "owner_pid","leader_pid","role","schedule_to_reply_ns")}
            if row.get("role")=="follower" and row.get("causal_path"):
                record.update(candidate(row,clocks,streams,broken))
                if record.get("io_ordinal"):
                    epochs[(row["owner_pid"],record["io_ordinal"])]+=1
            else:
                record["reason"]="leader" if row.get("role")=="leader" else "path_unresolved"
            records.append(record)
    cut=percentiles([r["schedule_to_reply_ns"] for r in records])["p99"]
    reasons=defaultdict(Counter)
    samples=defaultdict(lambda:defaultdict(list))
    with gzip.open(output/"links.jsonl.gz","xt",encoding="utf-8",compresslevel=3) as out:
        for row in records:
            if row.get("io_ordinal") and epochs[row["owner_pid"],row["io_ordinal"]]>1:
                row["reason"]="shared_read"
            for group in ["all"]+(["above_p99"] if row["schedule_to_reply_ns"]>cut else []):
                reasons[group][row["reason"]]+=1
                if row["reason"]=="unique_candidate":
                    for k,v in row["intervals_ns"].items():
                        samples[group][k].append(v)
            out.write(json.dumps(row,separators=(",",":"))+"\n")
    estimate={g:{name:[percentiles(lo),percentiles(hi)] for name,obs in parts.items()
                 for lo,hi in [zip(*obs)]} for g,parts in samples.items()}
    result={"run":summary["fixture_run_sha256"],"io_sha256":hashes,"tcp_sha256":digest(data/"tcp.tsv"),
           "source_sha256":digest(file),"schedule_p99_ns":cut,"GETs":len(records),"reasons":reasons,
           "duration_ns_lower_upper":estimate,"broken_flows":sorted(broken),"packet_alignment":skipped,
           "claim":"Unique byte-compatible timing witness only. Kernel queue arrival and exact proof payload are unobserved."}
    (output/"summary.json").write_text(json.dumps(result,indent=2,sort_keys=True)+"\n")
    print(len(records),dict(reasons))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("data","h6","output"):
        p.add_argument("--"+name,type=Path,required=True)
    a=p.parse_args()
    run(a.data,a.h6,a.output)

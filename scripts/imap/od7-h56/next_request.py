"""Does the covering ACK of preceding bytes travel with the next HC/2 request?"""
from collections import Counter,defaultdict
import argparse
import gzip
import json
import math
from pathlib import Path


def check(ok,why):
    if not ok:
        raise ValueError(why)


def quantiles(xs):
    if not xs:
        return None
    data=sorted(xs)
    return {f"p{q}":data[math.ceil(q*len(data)/100)-1] for q in (50,95,99)}


def endpoint(s):
    check(s.startswith("127.0.0.1:"),"not the private peer")
    return int(s.rsplit(":",1)[1])


def run(data,ledger,tail,output):
    output.mkdir()
    t=json.loads((data/"tcp.json").read_bytes())
    check(t["valid"] and t["dropped"]==t["clock_rejected"]==0,"invalid or incomplete time base")
    with gzip.open(tail,"rt",encoding="utf-8") as f:
        rows=[json.loads(line) for line in f if '"schedule_to_reply"' in line]
    rows=[r for r in rows if r["ranked_by"]=="schedule_to_reply"]
    selected={(r["block"],r["id"]) for r in rows}
    check(len(selected)==len(rows) and Counter(r["arm"] for r in rows)=={"A":491,"B":491},"not both complete tails")
    following={(r["block"],r["next_poll_id"]) for r in rows if r["next_poll_id"] is not None}
    requested=selected|following
    items={}
    with gzip.open(ledger,"rt",encoding="utf-8") as f:
        for line in f:
            entry=json.loads(line)
            key=entry["block"],entry["id"]
            if key in requested:
                check(key not in items,"duplicate ledger item")
                items[key]=entry
    check(items.keys()==requested,"missing ledger ID or successor")
    refs=defaultdict(list)
    refs_by_time=set()
    results=[]
    for r in rows:
        key=r["block"],r["id"]
        e=items[key]
        check((e["generation"],e["correlation"])==(r["generation"],r["correlation"]) and
              e["stages_ns"]==r["stages_ns"] and e["outstanding"]["class"]==r["outstanding_class"],
              "tail and transport disagree")
        status=r["outstanding_class"]
        result={k:r[k] for k in ("block","id","arm","generation","correlation","outstanding_class","prior_ack_order")}
        results.append(result)
        result["latency_ns"]=r["fixture_latency_ns"]["schedule_to_reply"]
        result["reason"]="no_proven_prior_record"
        if status not in ("previous_reply_data","standalone_window_update"):
            continue
        ack=e["outstanding"].get("ack_covering_prior_hi")
        reply=e["reply"]
        if e["status"]!="resolved" or not ack or not reply.get("write") or not reply.get("first_tx_covering_ns"):
            result["reason"]="unresolved_target"
            continue
        lo,hi=ack["clock_ns"]
        write_end=reply["write"][-1]["mono_ns"]
        result["write_to_prior_ack_ns"]=[lo-write_end,hi-write_end]
        result["ack_to_reply_tx_ns"]=[reply["first_tx_covering_ns"][0]-hi,reply["first_tx_covering_ns"][1]-lo]
        result["write_ack_tx_order"]=write_end<lo and hi<reply["first_tx_covering_ns"][0]
        if e["next_poll"] is None:
            result["reason"]="terminal"
            continue
        poll,identity,ids=e["next_poll"]
        check(identity==[r["block"],r["next_poll_id"]],"actual same-block next poll differs")
        nxt=items[tuple(identity)]
        check([nxt["generation"],nxt["correlation"]]==ids and nxt["generation"]==e["generation"]
              and nxt["stages_ns"]["client_poll"]==poll,"next poll identity")
        result["next_id"]=identity[1]
        request=nxt["request"]
        if request.get("status")!="resolved":
            result["reason"]="unresolved_successor"
            continue
        check((request["local"],request["peer"])==(reply["peer"],reply["local"]),"foreign flow")
        if ack["carried_bytes"]<=0 or request["first_tx_covering_ns"]!=[lo,hi]:
            result["reason"]="separate_packet"
            continue
        require_flow=(lo,hi,endpoint(request["local"]),endpoint(request["peer"]))
        refs[require_flow].append((result,ack["carried_bytes"],request["ciphertext"],ack["hi"]))
        refs_by_time.add(lo)
        result["next_poll_to_packet_ns"]=[lo-poll,hi-poll]
        result["reason"]="unverified_packet"
    times=Counter()
    payloads={}
    origins={}
    flows={flow[2:] for flow in refs}
    flows.update([pair[::-1] for pair in flows])
    mask=(1<<32)-1
    with (data/"tcp.tsv").open(encoding="ascii") as f:
        next(f)
        for i,line in enumerate(f,2):
            cols=line.split()
            if "S" in cols[7]:
                pair=tuple(map(int,cols[2:4]))
                if pair in flows:
                    init=(int(cols[4])+1)&mask
                    check(int(cols[4])>=0 and origins.setdefault(pair,init)==init,"inconsistent TCP sequence origin")
            if int(cols[0]) not in refs_by_time:
                continue
            key=tuple(map(int,cols[:4]))
            if key in refs:
                times[key]+=1
                payloads[key]=(i,int(cols[6]),int(cols[5]),int(cols[4]))
    for key,values in refs.items():
        pair=key[2:]
        check(pair in origins and pair[::-1] in origins,"missing TCP sequence origin")
        for item,size,(start,stop),ack_hi in values:
            if times[key]!=1:
                continue
            line,amount,ack,seq=payloads[key]
            if amount!=size or ack<0 or seq<0:
                continue
            carrier=(seq-origins[pair])&mask
            check(((ack-origins[pair[::-1]])&mask)==ack_hi,"ACK number differs")
            check(carrier<stop<=carrier+amount,"terminal byte not on the acknowledged packet")
            item.update(tcp_line=line,carrier=[carrier,carrier+amount],successor=[start,stop])
            item["reason"]="same_packet" if carrier<=start else "partial_packet"
    summary={}
    with gzip.open(output/"observations.jsonl.gz","xt",encoding="utf-8") as out:
        for r in results:
            out.write(json.dumps(r,separators=(",",":"))+"\n")
    for arm in "AB":
        sample=[r for r in results if r["arm"]==arm]
        stats={}
        for name in sorted({r["outstanding_class"] for r in sample}):
            subset=[r for r in sample if r["outstanding_class"]==name]
            ordered=[r for r in subset if r.get("write_ack_tx_order")]
            linked=[r for r in ordered if r["reason"]=="same_packet" and r["next_poll_to_packet_ns"][0]>0]
            stats[name]={"n":len(subset),"association":dict(Counter(r["reason"] for r in subset)),
                         "positive_write_before_prior_ack_before_reply_tx":len(ordered),
                         "ordered_with_next_poll_payload":len(linked),
                         "ordered_write_to_ack_lower_ns":quantiles([r["write_to_prior_ack_ns"][0] for r in ordered]),
                         "ordered_ack_to_tx_upper_ns":quantiles([r["ack_to_reply_tx_ns"][1] for r in ordered]),
                         "ordered_wait_gt_half_total":sum(2*r["write_to_prior_ack_ns"][0]>r["latency_ns"] for r in ordered)}
        summary[arm]=stats
    with (output/"summary.json").open("x",encoding="utf-8") as f:
        json.dump(summary,f,indent=2,sort_keys=True)
    print({k:{cls:(v["n"],v["ordered_with_next_poll_payload"]) for cls,v in g.items()} for k,g in summary.items()})


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("data","ledger","tail","output"):
        p.add_argument("--"+name,type=Path,required=True)
    a=p.parse_args()
    run(a.data,a.ledger,a.tail,a.output)

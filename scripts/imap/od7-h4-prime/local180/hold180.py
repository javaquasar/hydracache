"""Join the two §161 B/Linux tails. Quantify only observed event separations."""
from collections import Counter
import json
from pathlib import Path
import sys
from controls import need, table, write


def delta(early,late):
    need(len(early)==len(late)==2 and early[0]<=early[1]<late[0]<=late[1],"unordered interval")
    return late[0]-early[1], late[1]-early[0]


def rows(path):
    with path.open("rb") as source:
        for line in source:
            yield json.loads(line)


def one(path,way):
    full=list(rows(path/"tail-full.jsonl"))
    labels=list(rows(path/"classification.jsonl"))
    key=lambda r:(r["block"],r["id"])
    wanted={key(r) for r in full}
    ops={}
    for op in rows(path/"gets-full.jsonl"):
        if key(op) in wanted:
            need(key(op) not in ops and op["arm"]=="B","duplicate or unmarked ID")
            ops[key(op)]=op
    need(len(wanted)==len(ops)==len(full)==len(labels)==491 and
         {r["rank"] for r in full}==set(range(48662,49153)), "tail coverage")
    for x,label in zip(full,labels,strict=True):
        need(key(x)==key(label) and label["rank"]==x["rank"],"tail join")
        op=ops[key(x)]
        next_id=x["successor_id"]
        actual=None if op["k"] is None else op["id"]+op["k"]
        linked=label["section179"]=="strict"
        entry=dict(traversal=way,rank=x["rank"],block=x["block"],id=x["id"],slot=x["slot"],
                   generation=x["generation"],planned_successor=actual,observed_successor=next_id,
                   differs=actual!=next_id,historical=label["historical"],checked=label["section179"],
                   reasons="|".join(label["reasons"]),schedule_ns=op["reply"]-op["scheduled"],
                   sdk_ns=op["reply"]-op["sdk_start"])
        early=late=decode=front=(None,None)
        carrier=None
        if linked:
            ack=x["prior_covering_ack"]
            successor=x["successor_request"]
            carrier=ack["packet_row"]
            need(op["generation"]==x["generation"]==x["successor_generation"] and
                 x["slot"]==op["slot"] and next_id==op["native_successor_id"] and
                 carrier==successor["tx"]["prefix_packet_row"] and
                 ack["clock_ns"]==successor["tx"]["prefix_clock_ns"] and
                 ack["carrier_range"][0]<=successor["range"][0]<successor["range"][1]<=ack["carrier_range"][1]
                 and ack["ack_range"][1]>=x["outstanding_range"][1],"packet or byte disagreement")
            early=delta(x["reply"]["final_write_ns"],ack["clock_ns"])
            late=delta(ack["clock_ns"],x["reply"]["tx"]["prefix_clock_ns"])
            decode=delta(x["reply"]["tx"]["prefix_clock_ns"],[x["decode_ns"]]*2)
            sdk_start=[v-(op["reply"]-op["sdk_start"]) for v in op["reply_clock_ns"]]
            front=delta(sdk_start,x["reply"]["final_write_ns"])
            need(early[1]+late[1]<entry["schedule_ns"],"event times outside observed operation")
        entry.update(packet_row=carrier,write_ack_lo_ns=early[0],write_ack_hi_ns=early[1],
                     ack_tx_lo_ns=late[0],ack_tx_hi_ns=late[1],
                     sdk_write_lo_ns=front[0],sdk_write_hi_ns=front[1],
                     tx_decode_lo_ns=decode[0],tx_decode_hi_ns=decode[1])
        yield entry


def stats(group):
    strict=[r for r in group if r["checked"]=="strict"]
    summary=dict(n=len(group),classes=dict(Counter(r["checked"] for r in group)),
                 successor_disagrees=sum(r["differs"] for r in group),
                 lower_bound_write_ack_over_half_sdk=sum(
                     2*r["write_ack_lo_ns"]>r["sdk_ns"] for r in strict))
    for prefix in ("sdk_write","write_ack","ack_tx","tx_decode"):
        for pct in (50,99):
            rank=(len(strict)*pct+99)//100
            summary[f"{prefix}_p{pct}_range_ns"]=[
                sorted(r[f"{prefix}_{edge}_ns"] for r in strict)[rank-1] for edge in ("lo","hi")]
    return summary


def pause_check(path,out):
    import csv
    def load(filename):
        with (path/filename).open(encoding="utf-8",newline="") as src:
            return list(csv.DictReader(src))
    def key(r):
        return r["attempt"],int(r["block"]),int(r["slot"])
    pa=Counter(key(row) for row in load("pauses.csv") if row["ge40"]=="True")
    entries=[]
    sums={}
    for variant in "BDE":
        data=[]
        for r in load("counters.csv"):
            if not r["attempt"].startswith("plain-"+variant.lower()+"-c1-"):
                continue
            who,idx,slot=key(r)
            data.append(dict(policy=variant,traversal=int(who[-3]),block=idx,slot=slot,arm=r["arm"],
                             attempts=int(r["window_update_attempts"]),skips=int(r["window_update_skipped"]),
                             ge40=pa[who,idx,slot],ack_link="unproven"))
        need(len(data)==48,"plain C1 positions")
        sums[variant]=dict(block_slots=len(data),attempts=sum(r["attempts"] for r in data),
            skips=sum(r["skips"] for r in data),sdk_ge40=sum(r["ge40"] for r in data),
            equal_skips_and_pauses=sum(r["skips"]==r["ge40"] for r in data) if variant=="B" else None)
        entries.extend(data)
    table(out/"c1-block-slot.csv",entries)
    return sums


def audit(base,out):
    out.mkdir()
    data=[]
    summary={}
    for way in ("forward","mirror"):
        group=list(one(base/"ack"/(way+"-final"),way))
        data.extend(group)
        summary[way]=stats(group)
    table(out/"ack-ids.csv",data)
    summary["plain_c1"]=pause_check(base/"controls-03",out)
    write(out/"times.json",summary)
    print(summary)


if __name__=="__main__":
    audit(Path(sys.argv[1]),Path(sys.argv[2]))

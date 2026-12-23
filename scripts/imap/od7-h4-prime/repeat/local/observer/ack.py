"""Audit the ingress and actual step, including contexts outside the measured SDK roster."""
from collections import Counter, defaultdict
from pathlib import Path
import argparse
import csv
import json
import tarfile
from details import ROW, MEMBER_FILE, Event, one, pick, check
from routes import digest


def classify(events, roster):
    tickets, produced = defaultdict(list),defaultdict(list)
    for slot,e in events:
        tickets[slot,e.ticket].append(e)
        if e.kind in (28,29):
            produced[e.context].append((slot,e))
    rows = Counter()
    seen, acks=set(),set()
    for slot,e in events:
        if e.kind != 1:
            continue
        key = e.first,e.second
        sdk = key in roster
        if sdk:
            check(key not in seen and e.context.hex()==roster[key]["context"] and
                  slot==int(roster[key]["slot"]), "wrong context or duplicate")
            seen.add(key)
        else:
            check(key==(0,0),"unknown generation")
        q = pick(produced[e.context])
        check(q and q[0]==2 and q[1].kind==(29 if slot==2 else 28), "absent or ambiguous emission")
        out = q[1]
        a = one(tickets[2,out.ticket],27)
        check(a and a.term==out.term and a.second, "missing ACK or ingress")
        incoming = tickets[2,a.second]
        env,step = one(incoming,25),one(incoming,26)
        check(env and step and all((v.first,v.term,v.source,v.target,v.index,v.context)==
              (a.first,a.term,a.source,a.target,a.index,a.context) for v in (env,step)), "wrong ACK header")
        check(0 < e.third <= env.ns <= a.ns <= step.ns <= out.ns, "invalid AckStep order")
        if sdk:
            check(out.ticket==int(roster[key]["ack_ticket"]) and a.ns==int(roster[key]["ack"]) and
                  out.ns==int(roster[key]["emission"]), "proof row changed")
            acks.add(out.ticket)
        population = "sdk" if sdk else "zero_identity"
        rows[population] += 1
        rows[population+"_foreign_ack_context"] += int(e.context!=a.context)
        if not sdk:
            rows["zero_identity_slot_"+str(slot)] += 1
    check(seen==set(roster),"missing SDK identity")
    rows["sdk_distinct_decisive_ack_tickets"]=len(acks)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive",required=True,type=Path)
    parser.add_argument("--details",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    a = parser.parse_args()
    control = json.loads((a.details/"calibration.json").read_bytes())
    check(not a.output.exists() and digest(a.archive)==control["sha256"] and
          digest(a.details/"proofs.csv")==control["proofs_sha256"],"different calibration")
    with (a.details/"proofs.csv").open(encoding="utf-8") as f:
        ids = list(csv.DictReader(f))
    out = {}
    with tarfile.open(a.archive) as tar:
        for i in [1,2]:
            events=[]
            for record in tar:
                m = MEMBER_FILE.fullmatch(record.name)
                if m and m[3]=="bin" and int(m[2])==i+1:
                    events.extend((int(m[1]),Event(*values)) for values in ROW.iter_unpack(tar.extractfile(record).read()))
            bound = {(int(row["generation"]),int(row["correlation"])):row for row in ids if int(row["block"])==i}
            check(len(bound)==1024,"short SDK roster")
            out[i]=classify(events,bound)
    with a.output.open("x",encoding="utf-8",newline="\n") as f:
        json.dump(out,f,sort_keys=True,indent=2)
        f.write("\n")
    print(out)


if __name__=="__main__":
    main()

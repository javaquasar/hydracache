"""Count observable links in §170 calibration. Never issue an OFF/ON performance verdict."""
import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
from pathlib import Path
import sys
import tarfile

sys.path.insert(0,str(Path(__file__).resolve().parent/"verify"))
from check_trace import Event, ROW, MEMBER_FILE, KINDS, audit, check, aggregate

def pick(rows):
    return rows[0] if len(rows) == 1 else None


def one(events, name):
    return pick([e for e in events if e.kind == name])


def wake_pairs(seq):
    starts = defaultdict(list)
    wakes = defaultdict(list)
    pending = defaultdict(list)
    for e in seq:
        if e.kind in (16,17,23,30):
            starts[e.first].append(e)
        if e.kind == 18:
            pending[e.first].append(e)
        if e.kind == 19:
            wakes[e.first].append(e)
    for i, marks in pending.items():
        first, end, mark, wake = pick(starts[i]),pick(starts[i+1]),pick(marks),pick(wakes[i])
        if not mark or not first or not end:
            yield "missing_or_duplicate_boundary",None
        elif len(wakes[i]) > 1:
            yield "multiple_wakes",None
        elif not wake:
            yield "no_wake",None
        elif not first.ns <= mark.ns <= wake.ns <= end.ns:
            yield "unordered",None
        else:
            yield "ordered",end.ns-wake.ns


def selected(seq):
    marks = [e for e in seq if e.kind == 34]
    stage = lambda i: pick([e for e in marks if e.first == i])
    enter,choice,send,reply = map(stage,(1,7,8,9))
    branches = [e for e in marks if e.first in (3,4,5,6)]
    if not (enter and choice and send and reply and len(branches)==1):
        return None
    branch = branches[0]
    if not (enter.ns <= branch.ns <= choice.ns <= send.ns <= reply.ns and
            choice.second == send.second == reply.second != 0 and
            (branch.first not in (3,4) or branch.second == choice.second)):
        return None
    return (enter,branch,choice,send,reply)


def signature(e):
    return e.source,e.target,e.term,e.index,e.context,e.first


def http_links(outbound, inbound):
    for key in sorted(set(outbound)|set(inbound)):
        x, y = pick(outbound[key]), pick(inbound[key])
        if x and y and x[0] != y[0] and x[1].ns <= y[1].ns:
            yield x,y
        else:
            yield None,None


def inspect(group, block, ledger):
    # Raw ticket IDs are unique only within a process. No operation uses wall clock time.
    counts, windows, paths = Counter(),defaultdict(list),[]
    emitted, owner, end, release, sent, resume = [defaultdict(list) for _ in range(6)]
    outgoing,incoming = defaultdict(list),defaultdict(list)
    def interval(name,x,y):
        if x and y and 0 < x.ns <= y.ns:
            windows[name].append(y.ns-x.ns)
        else:
            counts[name+".unresolved"] += 1
    for (slot,ticket),seq in group.items():
        check(ticket!=0,"unbound ticket")
        sub = one(seq,22)
        channel = "batch" if one(seq,13) else "peer" if one(seq,14) else "http" if sub else "proof" if one(seq,30) else "other"
        for code,delay in wake_pairs(seq):
            counts["wake."+channel+"."+code] += 1
            if delay is not None:
                windows[channel+".proxy_to_poll"].append(delay)
        for event in seq:
            key = slot,event.context
            if event.kind == 1:
                owner[event.first,event.second].append((slot,event))
            if event.kind == 2:
                end[slot,ticket].append(event)
            if event.kind in (28,29) and slot == 2:
                emitted[event.context].append(event)
            if event.kind == 31:
                release[key].append(event)
            if event.kind == 32:
                sent[slot,ticket].append(event)
            if event.kind == 33:
                resume[key].append(event)
            if event.kind in (22,25):
                (outgoing if event.kind == 22 else incoming)[signature(event)].append((slot,event))
            if event.kind == 10:
                counts["dispatch_batches"] += 1
                counts["dispatch_entries"] += event.first
                interval("enqueue_to_dequeue",event,one(seq,12))
            if event.kind == 12:
                counts["deepest_observed_queue_after_pop"] = max(event.second,counts["deepest_observed_queue_after_pop"])
            if event.kind == 6:
                lock = "incoming" if one(seq,25) else "read"
                interval(lock+".lock_acquire",event,one(seq,7))
                interval(lock+".lock_inside",one(seq,7),one(seq,36))
            if event.kind == 8:
                interval("reserve",event,one(seq,9))
            if event.kind in (13,14):
                lane = "queued_batch" if event.kind == 13 else "queued_peer" if event.first else "direct_peer"
                interval(lane+".spawn_to_first_poll",event,one(seq,16))
            if event.kind == 14:
                members = sorted(v.second for v in seq if v.kind==15)
                counts["peer_tasks"] += 1
                counts["peer_messages"] += event.third
                counts["peer_composition_incomplete"] += int(members != list(range(event.third)))
        if sub:
            key = "type_"+str(sub.first)
            counts[key+".submissions"] += 1
            pool = selected(seq)
            if not pool:
                counts[key+".unresolved_selection"] += 1
            else:
                start,branch,choice,send,reply = pool
                interval(key+".selected",start,choice)
                interval(key+".send_to_headers",send,reply)
                counts[key+".branch_"+str(branch.first)] += 1
                counts[key+".h2"] += int(bool(choice.third & 2))
                counts[key+".reused"] += choice.third & 1
                counts[key+".other_started"] += int(branch.first==3 and branch.third!=0)
            interval(key+".submit_to_return",sub,one(seq,24))
    for src,dst in http_links(outgoing,incoming):
        if not src:
            counts["headers_missing_repeated_or_unordered"] += 1
            continue
        slot, sub = src
        target, env = dst
        key = "type_"+str(sub.first)
        interval(key+".submit_to_envelope",sub,env)
        interval(key+".envelope_to_step",env,one(group[target,env.ticket],26))
        raw = group[slot,sub.ticket]
        pool = selected(raw)
        if pool and pool[3].ns <= env.ns:
            interval(key+".send_to_envelope",pool[3],env)
        ready = one(raw,24)
        if ready and env.ns <= ready.ns:
            counts[key+".envelope_before_return"] += 1

    for row in ledger["recorded"]:
        g,c = row["generation"],row["correlation"]
        s,b = pick(owner[g,c]) or (None,None)
        check(b is not None and g == 75001+s, "owner identity")
        key = s,b.context
        result,q,r,w = pick(end[s,b.ticket]),pick(emitted[b.context]),pick(release[key]),pick(resume[key])
        a = one(group[2,q.ticket],27) if q else None
        m = one(group.get((2,a.second),[]),25) if a and a.second else None
        delivery = pick(sent[s,r.ticket]) if r else None
        out = dict(block=block,id=row["id"],slot=s,generation=g,correlation=c,context=b.context.hex(),
                   begin=b.third,returned=result.ns if result else None,ack_ticket=a.ticket if a else None,
                   ack_context=a.context.hex() if a else None,ack=a.ns if a else None,
                   emission=q.ns if q else None,release=r.ns if r else None,resume=w.ns if w else None,
                   status="incomplete")
        paths.append(out)
        if not (result and q and r and w and a and delivery and delivery.first==1 and
                q.kind==(29 if s==2 else 28) and a.term==q.term==r.third and q.index==r.first<=r.second and
                result.first==1 and result.context==b.context and w.first==1 and
                0 < b.third <= b.ns <= result.ns and b.third<=a.ns<=q.ns<=r.ns<=w.ns<=result.ns and
                delivery.ns >= r.ns and delivery.context == b.context):
            counts["incomplete_proof"] += 1
            continue
        if not (m and m.first==a.first and m.context==a.context and m.term==a.term and m.source==a.source
                and m.target==a.target and m.index==a.index and m.ns <= a.ns):
            counts["ack_ingress_unresolved"] += 1
            out["status"]="local_proof_only"
        else:
            out["status"]="bound"
        counts["same_ack_context" if b.context == a.context else "other_ack_context"] += 1
        counts["valid_proof"] += 1
        counts["continued_before_release_result"] += int(w.ns<delivery.ns)
        lane = "leader" if s==2 else "follower"
        windows[lane+".owner_invocation"].append(result.ns-b.third)
        interval(lane+".ack_to_emission",a,q)
        interval(lane+".emission_to_release",q,r)
        interval(lane+".release_to_resume",r,w)
    return dict(block=block, counts=counts, intervals={k:aggregate(v) for k,v in windows.items()}),paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs",type=Path,required=True)
    parser.add_argument("--tag",required=True)
    parser.add_argument("--out",type=Path,required=True)
    args = parser.parse_args()
    control = audit(args.runs,args.tag,"calibration")
    check(control["status"]=="complete" and len(control["windows"])==4, "incomplete calibration")
    archive = args.runs/(args.tag+".tar.gz")
    report = dict(sha256=control["sha256"], calibration_only=True, performance_eligible=False,
                  windows=[], record_bytes=ROW.size, kinds=Counter(), events=0, dropped=0)
    all_rows = []
    with tarfile.open(archive) as tar:
        for window in control["windows"]:
            block = window["index"]
            gate = json.load(tar.extractfile(f"observer/block-{block:03}.json"))
            close = gate["close"]
            entry = dict(block=block,on=window["on"],arm=window["arm"],
                         close_handshake_ns=close["confirmed_ns"]-close["requested_ns"],
                         raw_bytes=sum(x["written"] for x in window["members"])*ROW.size)
            report["windows"].append(entry)
            report["dropped"] += sum(x["dropped"] for x in window["members"])
            if not window["on"]:
                check(entry["raw_bytes"]==0, "rows in OFF")
                continue
            ledger = json.load(tar.extractfile(f"observer/identities-{block:03}.json"))
            group = defaultdict(list)
            for record in tar:
                match = MEMBER_FILE.fullmatch(record.name)
                if match and match[3]=="bin" and int(match[2])==block+1:
                    slot = int(match[1])
                    for values in ROW.iter_unpack(tar.extractfile(record).read()):
                        e = Event(*values)
                        report["kinds"][KINDS[e.kind]] += 1
                        report["events"] += 1
                        group[slot,e.ticket].append(e)
            detail,paths = inspect(group,block,ledger)
            entry.update(detail)
            check(len(paths)==1024 and len({p["id"] for p in paths})==1024, "short roster differs")
            all_rows.extend(paths)
    check(report["events"]*ROW.size==sum(x["raw_bytes"] for x in report["windows"]), "row count")
    args.out.mkdir(exist_ok=False)
    with (args.out/"proofs.csv").open("x",encoding="utf-8",newline="") as f:
        writer=csv.DictWriter(f, fieldnames=all_rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(all_rows,key=lambda p:(p["block"],p["id"])))
    report["proofs_sha256"]=hashlib.sha256((args.out/"proofs.csv").read_bytes()).hexdigest()
    with (args.out/"calibration.json").open("x",encoding="utf-8",newline="\n") as f:
        json.dump(report,f,indent=2,sort_keys=True)
        f.write("\n")
    print("events", report["events"],"lost",report["dropped"],"IDs",len(all_rows),
          "proofs",Counter(p["status"] for p in all_rows))


if __name__=="__main__":
    main()

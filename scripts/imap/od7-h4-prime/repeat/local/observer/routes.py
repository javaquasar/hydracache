"""Audit local composition, missing headers and the coverage of request-specific message chains."""
import argparse
import hashlib
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import tarfile

from details import Event, MEMBER_FILE, ROW, one, pick, selected, signature, check


def digest(file):
    with file.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def routes(block, events, owners):
    # Only contextual traffic is decoded. One task need not have an identified message.
    hist = Counter()
    types = defaultdict(Counter)
    unbound = Counter()
    index, groups = defaultdict(list), defaultdict(list)
    by_context = defaultdict(list)
    for slot,e in events:
        groups[slot,e.ticket].append(e)
        if e.kind in (4,11,15,22,25):
            index[e.kind,signature(e)].append((slot,e))
        if e.kind in (1,28,29):
            by_context[e.kind,e.context].append((slot,e))
    for (s,key),group in groups.items():
        owner = one(group,1)
        if owner and (owner.first,owner.second) not in owners:
            unbound[str(owner.first)] += 1
        peer = one(group,14)
        if peer:
            members = [x for x in group if x.kind==15]
            hist["peer_tasks"] += 1
            if len(members)!=peer.third:
                hist["peer_without_full_contextual_membership"] += 1
            if peer.first:
                batch = groups.get((s,peer.first),[])
                parent = one(batch,13)
                first = one(batch,16)
                if parent and first and parent.ns<=first.ns<=peer.ns:
                    hist["queued_peer_tasks_with_parent"] += 1
                    dispatches = [x for x in batch if x.kind==11 and x.target==peer.second]
                    if (len(members)==len(dispatches)==peer.third and
                        [signature(e) for e in sorted(members,key=lambda u:u.second)]==
                        [signature(e) for e in sorted(dispatches,key=lambda u:u.second)]):
                        hist["queued_peer_order_match"] += 1
                else:
                    hist["queued_no_parent_poll"] += 1
            else:
                hist["direct_peer_tasks"] += 1
    qualified = defaultdict(list)
    for (kind,key),instances in list(index.items()):
        if kind != 22:
            continue
        for slot,submit in instances:
            person = types[str(submit.first)]
            person["submit"] += 1
            task = groups[slot,submit.ticket]
            seq = groups.get((slot,submit.second),[])
            spawn,first = one(seq,14),one(seq,16)
            member = pick([e for e in seq if e.kind==15 and signature(e)==key])
            local = bool(spawn and first and member and member.ns<=spawn.ns<=first.ns<=submit.ns)
            person["local_composition"] += int(local)
            r = one(task,24)
            cancel = one(task,21)
            person["returned"] += int(r is not None)
            person["cancelled"] += int(cancel is not None)
            person["no_terminal"] += int(r is None and cancel is None)
            pool = selected(task)
            person["selected_through_headers"] += int(pool is not None)
            if not pool:
                person["selection_incomplete_cancel"] += int(cancel is not None)
                person["selection_incomplete_no_cancel"] += int(cancel is None)
            choice,send = [pick([m for m in task if m.kind==34 and m.first==j]) for j in (7,8)]
            if choice and send and choice.second==send.second!=0 and choice.ns<=send.ns:
                person["selected_through_send"] += 1
            start = pick(index.get((4,key),[]))
            ready = bool(start and start[0]==slot and start[1].ns<=submit.ns)
            person["one_prior_ready"] += int(ready)
            env = pick(index.get((25,key),[]))
            if len(instances)!=1 or not env or slot==env[0] or submit.ns>env[1].ns:
                person["header_unresolved"] += 1
                continue
            dst,arrive = env
            person["one_envelope"] += 1
            if cancel:
                person["envelope_despite_cancellation"] += 1
                if arrive.ns>cancel.ns:
                    person["envelope_after_cancellation"] += 1
            step = one(groups[dst,arrive.ticket],26)
            if step and arrive.ns<=step.ns:
                person["one_step"] += 1
            if not (step and pool and local and ready and start[1].ns<=member.ns
                    and submit.ns<=pool[0].ns<=pool[3].ns<=arrive.ns<=step.ns):
                continue
            person["ready_peer_selected_envelope_step"] += 1
            qualified[submit.context,submit.first].append((slot,dst,submit,arrive,step,start[1]))
    for identity in owners:
        slot,e = owners[identity]
        if slot==2:
            hist["measured_leader"] += 1
            continue
        hist["measured_follower"] += 1
        a = pick(qualified[e.context,15])
        b = pick(qualified[e.context,16])
        q = pick(by_context[28,e.context])
        hist["forward_observed"] += int(bool(a and a[:2]==(slot,2)))
        hist["response_observed"] += int(bool(b and b[:2]==(2,slot)))
        if not (q and a and b and a[:2]==(slot,2) and b[:2]==(2,slot)
                and e.third<=a[5].ns<=a[4].ns<=q[1].ns<=b[5].ns):
            continue
        hist["two_directions_with_quorum"] += 1
        ack = one(groups[2,q[1].ticket],27)
        if ack:
            target = one(groups.get((2,ack.second),[]),25)
            pairs = qualified[ack.context,9]
            inbound = pick([ev for ev in pairs if target and ev[1]==2 and ev[3].ticket==target.ticket])
            # AckStep::begin is marked before the generic Step immediately preceding raw_node.step.
            if inbound and inbound[3].ns<=ack.ns<=inbound[4].ns<=q[1].ns:
                hist["two_directions_plus_ack"] += 1
                hb = pick([ev for ev in qualified[ack.context,8] if ev[:2]==(2,inbound[0])])
                if hb and hb[4].ns<=inbound[5].ns:
                    hist["two_directions_plus_ack_and_heartbeat"] += 1
    return dict(block=block, measured=len(owners), other_owner_generations=unbound,
                by_wire_type=types,census=hist)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive",required=True,type=Path)
    parser.add_argument("--details",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    a = parser.parse_args()
    control=json.loads((a.details/"calibration.json").read_bytes())
    check(not a.output.exists() and control["sha256"]==digest(a.archive) and
          digest(a.details/"proofs.csv")==control["proofs_sha256"],"different calibration")
    with (a.details/"proofs.csv").open(encoding="utf-8") as f:
        ids = list(csv.DictReader(f))
    out = []
    with tarfile.open(a.archive) as tar:
        for i in [1,2]:
            events=[]
            for record in tar:
                m = MEMBER_FILE.fullmatch(record.name)
                if m and m[3]=="bin" and int(m[2])==i+1:
                    events.extend((int(m[1]),Event(*values)) for values in ROW.iter_unpack(tar.extractfile(record).read()))
            raw = defaultdict(list)
            for s,e in events:
                if e.kind==1:
                    raw[e.first,e.second].append((s,e))
            owners={}
            for row in ids:
                if int(row["block"])!=i:
                    continue
                key = int(row["generation"]),int(row["correlation"])
                item = pick(raw[key])
                check(item and item[0]==int(row["slot"]) and item[1].context.hex()==row["context"] and
                      row["status"]=="bound" and key not in owners, "owner mismatch")
                owners[key]=item
            check(len(owners)==1024,"short roster")
            out.append(routes(i,events,owners))
    with a.output.open("x",encoding="utf-8",newline="\n") as f:
        json.dump(out,f,sort_keys=True,indent=2)
        f.write("\n")
    for entry in out:
        print(entry["block"],entry["other_owner_generations"],dict(entry["census"]))


if __name__=="__main__":
    main()

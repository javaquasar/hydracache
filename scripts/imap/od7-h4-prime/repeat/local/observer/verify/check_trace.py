"""Audit §170 observer process receipts and binary events without replaying workload."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import struct
import tarfile

from check_controls import BLOCK, MAP, RATE, check, digest, load_archive, read, rank

ROW = struct.Struct("<8Q16s4Q")
GATE = re.compile(r"observer/block-([0-9]{3})\.json")
IDENTITIES = re.compile(r"observer/identities-([0-9]{3})\.json")
MEMBER_FILE = re.compile(r"observer/member-([0-2])/progress-([1-9][0-9]*)\.(receipt|bin)")
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
NAMESPACE = re.compile(r"time:\[[1-9]\d*\]")
NAMES = ("owner_begin", "owner_return", "read_begin", "ready", "ready_state", "lock_try",
         "lock_held", "reserve_try", "reserve_result", "enqueue", "dispatch_member", "dequeue",
         "batch_spawn", "peer_spawn", "peer_message", "first_poll", "poll", "pending", "wake",
         "future_ready", "cancel", "http_submit", "http_poll", "http_return", "http_envelope",
         "step", "ack_step", "quorum_response", "quorum_read_state", "proof_poll", "proof_release",
         "proof_release_result", "proof_resume", "http_pool", "ready_end", "lock_end")
KINDS = {i:name for i,name in enumerate(NAMES,1)}


@dataclass(slots=True)
class Event:
    ns: int
    kind: int
    ticket: int
    tid: int
    source: int
    target: int
    term: int
    index: int
    context: bytes
    first: int
    second: int
    third: int
    fourth: int


def receipt(body):
    fields = body.decode("ascii").split("\t")
    check(len(fields) == 11 and fields[0] == "od7-progress-v1", "unknown receipt")
    values = fields[1:9]
    check(all(value.isdecimal() for value in values), "invalid receipt integers")
    pid, epoch, mode, opened, closed, attempted, written, dropped = map(int,values)
    check(pid > 1 and epoch > 0 and mode in (0,1) and 0 < opened <= closed and
          attempted == written+dropped, "wrong receipt identity, time or counts")
    boot, namespace = fields[9:]
    check(namespace.endswith("\n") and UUID.fullmatch(boot) and
          NAMESPACE.fullmatch(namespace.rstrip("\n")), "invalid receipt clock identity")
    return dict(pid=pid,epoch=epoch,mode=mode,opened=opened,closed=closed,attempted=attempted,
                written=written,dropped=dropped,identity=(boot,namespace.rstrip("\n")))


def acknowledgements(data, members):
    times = {}
    for edge in ("open","close"):
        entry = data[edge]
        start, end = entry["requested_ns"],entry["confirmed_ns"]
        marks = entry["acknowledgements"]
        check(entry.get("issue") is None and len(marks) == 3 and
              {(m["slot"],m["pid"]) for m in marks} == members and
              all(0 < start <= m["received_ns"] <= end for m in marks), "gate lacks synchronous receipt")
        times[edge] = (start,{m["slot"]:m["received_ns"] for m in marks},end)
    check(times["open"][2] <= times["close"][0], "gate overlap")
    return times


def observer_arm(order, mode, i):
    check(mode in ("baseline","off_off","off_on","calibration"), "unknown mode")
    return mode in ("off_on","calibration") and order[i] == "B"


def check_receipt(r, pid, epoch, on, timing, slot):
    check((r["pid"],r["epoch"],r["mode"]) == (pid,epoch,int(on)) and
          timing["open"][0] <= r["opened"] <= timing["open"][1][slot] and
          timing["close"][0] <= r["closed"] <= timing["close"][1][slot] and
          r["dropped"] == 0, "observer bracket, PID, mode or losses")


def read_entries(archive, hashes):
    # Stream metadata first so no block of binary events survives to another block.
    gates, receipts, present, ledgers = {}, {}, set(), {}
    with tarfile.open(archive, "r|gz") as pkg:
        for record in pkg:
            gate, member = GATE.fullmatch(record.name), MEMBER_FILE.fullmatch(record.name)
            ledger = IDENTITIES.fullmatch(record.name)
            if member and member[3] == "bin":
                check(record.size <= 16*524288*ROW.size, "observer file size")
                present.add((int(member[1]), int(member[2])))
            elif gate or member or ledger:
                check(record.size <= (4*1024**2 if ledger else 64*1024), "observer metadata too large")
                body = pkg.extractfile(record).read()
                check(hashlib.sha256(body).hexdigest() == hashes[record.name], "trace member changed")
                if gate:
                    gates[int(gate[1])] = json.loads(body)
                elif ledger:
                    ledgers[int(ledger[1])] = json.loads(body)
                else:
                    slot, epoch = int(member[1]), int(member[2])
                    receipts[slot,epoch] = receipt(body)
            elif record.name.startswith("observer/") and record.name.endswith("progress.error"):
                raise ValueError(f"observer controller error: {record.name}")
    return gates, receipts, present, ledgers


def binary_summaries(archive, hashes, receipts, present):
    summaries = {}
    with tarfile.open(archive, "r|gz") as pkg:
        for item in pkg:
            match = MEMBER_FILE.fullmatch(item.name)
            if not match or match[3] != "bin":
                continue
            key = int(match[1]), int(match[2])
            if key not in present:
                continue
            body = pkg.extractfile(item).read()
            check(hashlib.sha256(body).hexdigest() == hashes[item.name], "trace member changed")
            groups, counts, endpoints = calculate_member(body,receipts[key])
            durations, coverage = calculate_local(groups)
            owners = owner_results(groups)
            proof = [event for rows in groups.values() for event in rows
                     if event.kind in (28,29,31,33)]
            summaries[key] = (counts,endpoints,durations,coverage,owners,proof)
            del groups,body
    return summaries


def aggregate(values):
    return dict(count=len(values),median_ns=sorted(values)[(len(values)-1)//2] if values else None,
                p99_ns=rank(values) if values else None,max_ns=max(values) if values else None)


def calculate_member(raw, record):
    size = record["written"]*ROW.size
    check((record["mode"] == 0 and size == 0 and raw is None) or
          (record["mode"] == 1 and raw is not None and size > 0 and len(raw) == size),
          "OFF has rows, ON is empty or bytes disagree")
    if raw is None:
        return {}, Counter(), []
    groups, counts = defaultdict(list), Counter()
    witnesses = []
    for row in ROW.iter_unpack(raw):
        event = Event(*row)
        check(event.kind in KINDS and event.tid > 1 and record["opened"] <= event.ns <= record["closed"],
              "event outside gate or wrong kind")
        groups[event.ticket].append(event)
        counts[KINDS[event.kind]] += 1
        if KINDS[event.kind] in ("http_submit","http_envelope"):
            witnesses.append(event)
    return groups, counts, witnesses


def definite(one, two):
    # Scheduler marks can share a timestamp. This check stays conservative.
    return len(one) == 1 and len(two) == 1 and one[0].ns <= two[0].ns


def calculate_local(groups):
    summaries, coverage = defaultdict(list), Counter()
    for ticket, events in groups.items():
        e = defaultdict(list)
        for v in events:
            e[KINDS[v.kind]].append(v)
        coverage["unknown_ticket_rows"] += len(events) if ticket == 0 else 0
        if ticket == 0:
            continue
        for first,last in (("enqueue","dequeue"),("batch_spawn","first_poll"),("peer_spawn","first_poll"),
                           ("http_submit","http_poll"),("http_poll","http_return")):
            if definite(e[first],e[last]):
                summaries[first+"."+last].append(e[last][0].ns-e[first][0].ns)
        for kind in ("quorum_response","quorum_read_state"):
            ack, proofs = e["ack_step"],e[kind]
            if proofs:
                check(len(ack) == 1 and all(ack[0].ns <= q.ns and ack[0].term == q.term for q in proofs),
                      "quorum proof lacks decisive ACK ticket")
                coverage[kind+"_other_context"] += sum(ack[0].context != q.context for q in proofs)
        if e["pending"] or e["poll"] or e["first_poll"] or e["http_poll"] or e["proof_poll"]:
            starts = defaultdict(list)
            for x in e["poll"]+e["first_poll"]+e["http_poll"]+e["proof_poll"]:
                starts[x.first].append(x)
            pending, wake = defaultdict(list), defaultdict(list)
            for x in e["pending"]:
                pending[x.first].append(x)
            for x in e["wake"]:
                wake[x.first].append(x)
            for gen, earlier in pending.items():
                coverage["pending_generations"] += 1
                following = starts[gen+1]
                clocks = wake[gen]
                if (len(earlier) == len(clocks) == len(following) == len(starts[gen]) == 1
                        and starts[gen][0].ns <= earlier[0].ns <= clocks[0].ns <= following[0].ns):
                    summaries["pending_waker_marker.next_poll"].append(following[0].ns-clocks[0].ns)
                else:
                    coverage["pending_waker_unresolved"] += 1
        # The local observation lives inside the selected request's poll.
        selected = defaultdict(list)
        started = defaultdict(list)
        for x in e["http_pool"]:
            if x.first in (7,8,9):
                selected[x.second].append(x)
            if x.first == 1:
                started[x.second].append(x)
            coverage[f"http_pool_marker_{x.first}"] += 1
        begin = started[0]
        all_selected = [x for values in selected.values() for x in values if x.first == 7]
        if len(begin) == len(all_selected) == 1 and definite(begin,all_selected):
            summaries["pool_check.selected_connection"].append(all_selected[0].ns - begin[0].ns)
    return {k:aggregate(v) for k,v in sorted(summaries.items())}, coverage


def owner_results(groups):
    found = {}
    for ticket, events in groups.items():
        begin = [e for e in events if e.kind == 1]
        if not begin:
            continue
        end = [e for e in events if e.kind == 2]
        check(ticket > 0 and len(begin) == 1 and len(end) <= 1, "duplicate owner wait")
        wait = begin[0]
        if end:
            check(wait.ns <= end[0].ns and wait.context == end[0].context, "owner return order or identity")
        key = wait.first, wait.second
        if key == (0,0):
            continue
        check(key not in found,"duplicate owner invocation identity")
        found[key] = (wait.context,end[0].first if end else None,wait.ns,end[0].ns if end else None)
    return found


def match_proofs(owners, proof, leader, begin, end):
    observed, emissions, missing = defaultdict(list), defaultdict(list), Counter()
    for (slot,e) in proof:
        if e.kind in (28,29) and slot == leader:
            emissions[e.context].append(e)
        if e.kind in (31,33):
            observed[slot,e.context,e.kind].append(e)
    successful = Counter()
    for slot, owner in owners.items():
        for (generation,correlation),(ctx,code,started,finished) in owner.items():
            if not (generation == 75001+slot and correlation > 0 and code == 1 and begin <= started <= end):
                continue
            available = emissions[ctx]
            release, resume = observed[slot,ctx,31],observed[slot,ctx,33]
            if not (len(available) == len(release) == len(resume) == 1):
                missing[slot] += 1
                continue
            q, r, w = available[0],release[0],resume[0]
            if (q.kind == (29 if slot == leader else 28) and q.index == r.first
                    and q.term == r.third and r.first <= r.second and w.first == 1
                    and q.ns <= r.ns <= w.ns <= finished):
                successful[slot] += 1
            else:
                missing[slot] += 1
    return successful,missing


def bind_ids(ledger, measurement, owners, index):
    successful = {op["id"]:op["owner_slot"] for op in measurement["phase"]["attempts"]
                  if op["issue"] is None and op["primary"]["issue"] is None}
    if ledger is None:
        return dict(matched_ids=0,expected=len(successful),complete=False)
    check((ledger["index"],ledger["epoch"],ledger["phase"],ledger["expected"]) ==
          (index,index+1,"measurement",measurement["phase"]["planned"]), "SDK identity ledger")
    raw = ledger["recorded"]
    keys, ids = set(),{}
    for row in raw:
        key, ident = (row["generation"],row["correlation"]),row["id"]
        check(type(ident) is int and 0 <= ident < ledger["expected"] and ident not in ids and
              key not in keys and key[0] in (75001,75002,75003) and key[1] > 0, "unusable raw SDK identity")
        keys.add(key)
        ids[ident] = key
    if ledger["identities"] is not None:
        check(ledger["identities"] == {"rows":raw,"repeated_stages":0} and
              len(ids) == ledger["expected"], "normalized SDK identities disagree")
    match, missing = 0, []
    for ident,slot in successful.items():
        key = ids.get(ident)
        owner = owners[slot].get(key)
        if owner is None or key[0] != 75001+slot or owner[1] != 1:
            missing.append(ident)
        else:
            match += 1
    return dict(matched_ids=match,expected=len(successful),complete=not missing and ledger["identities"] is not None,
                missing_first_50=missing[:50])


def candidates(witnesses):
    indexed = defaultdict(lambda: defaultdict(list))
    for slot, x in witnesses:
        indexed[x.context,x.source,x.target,x.term,x.index,x.first][x.kind].append((slot,x))
    intervals, coverage = [], Counter()
    for row in indexed.values():
        sending, inbound = row[22], row[25]
        if len(sending) != 1 or len(inbound) != 1:
            coverage["missing_or_repeated_header"] += 1
            continue
        a, b = sending[0], inbound[0]
        if a[0] == b[0] or a[1].ns > b[1].ns:
            coverage["wrong_direction_or_order"] += 1
            continue
        intervals.append(b[1].ns-a[1].ns)
    return aggregate(intervals),coverage

def audit(runs, tag, mode, archive=None):
    archive = load_archive(runs,tag) if archive is None else archive
    check(archive is not None, "trace archive missing")
    pin,docs,hashes,raw = archive
    path = runs/(tag+".tar.gz")
    gates, receipts, data, ledgers = read_entries(path,hashes)
    stamp = docs["receipt.json"]
    order = stamp["order"]
    if mode == "calibration":
        pinfile = runs.parent/f"registration-{tag}.json"
        registration = read(pinfile)
        case, = registration["cases"]
        check(stamp["registration_sha256"] == digest(pinfile) and
              stamp["runner_sha256"] == registration["runner_sha256"] == hashes["runner.py.txt"]
              and stamp["observer"] == case["mode"] == "smoke_on"
              and stamp["scope"] == registration["scope"] == "local_loopback"
              and stamp["qualification"] is registration["qualification"] is False
              and order == case["order"] == "ABBA" and stamp["tag"] == case["tag"] == tag
              and all(stamp[k] == case[k] for k in ("server_sha256","harness_sha256","overlay_sha256","build")),
              "calibration scope, binary or registration")
    if mode == "baseline":
        check(not gates and not receipts and not data and not ledgers, "baseline contains observer records")
        return {"tag":tag, "mode":mode, "sha256":pin, "verified_baseline_absence":True, "windows":[]}
    run = docs.get("evidence/run.json")
    blocks = {int(m[1]):doc for key,doc in docs.items() if (m := BLOCK.fullmatch(key))}
    if stamp["exit_code"] == 0:
        check(run is not None and set(gates) == set(blocks) == set(range(len(order))), "missing full gate")
    check(set(gates).issubset(set(range(len(order)))), "unexpected observer block")
    if run is None:
        check(not gates and not receipts and not data and not ledgers, "observer gates without runtime roster")
        return {"tag":tag, "mode":mode, "sha256":pin, "status":"startup_stop","windows":[]}
    if mode == "calibration":
        check(run["map_sha256"] == MAP and run["rate"] == RATE and run["clk_tck"] == 100
              and run["warmup_operations"] == 271 and run["operations_per_block"] == 1024
              and run["order"] == order and run["qualification"] is False and
              run["network_kind"] == "local_loopback" and run["observation_sensors"] == "off",
              "calibration scope or profile")
    members = {(x["slot"],x["pid"]) for x in run["members"]}
    check({s for s,p in members} == {0,1,2}, "three members")
    expect_receipts, expect_bins = set(),set()
    windows, invalid_reasons = [], []
    identities = set()
    analyzed = binary_summaries(path,hashes,receipts,
        {k for k in data & receipts.keys() if k[1]-1 in gates})
    for i, gate in sorted(gates.items()):
        on, epoch = observer_arm(order,mode,i), i+1
        check(gate["schema_version"] == 1 and gate["phase"] == "measurement" and
              gate["epoch"] == epoch and gate["index"] == i and gate["arm"] == order[i] and
              gate["on"] is on and {(m["slot"],m["pid"]) for m in gate["members"]} == members and
              len(gate["members"]) == 3, "gate does not bind planned epoch")
        timing = acknowledgements(gate,members)
        block = blocks.get(i,{})
        measurement = block.get("measurement")
        if measurement:
            begin = measurement["clock"]["start_mono_ns"]
            end = begin+measurement["window_end_ns"]
            check(timing["open"][2] <= begin <= end <= timing["close"][0], "gate does not cover issue period")
        elif stamp["exit_code"] == 0:
            raise ValueError("complete block has no measurement")
        observations, witnesses, owners, proofs = [], [], {}, []
        for slot,pid in sorted(members):
            key = slot,epoch
            expect_receipts.add(key)
            if on:
                expect_bins.add(key)
            r = receipts[key]
            identities.add(r["identity"])
            check_receipt(r,pid,epoch,on,timing,slot)
            if on:
                counts,endpoints,durations,coverage,owner,proof = analyzed.pop(key)
                owners[slot] = owner
                proofs.extend((slot,x) for x in proof)
            else:
                check(key not in data and r["attempted"] == r["written"] == 0, "OFF elided recording")
                counts,endpoints,durations,coverage = {},[],{},{}
            witnesses.extend((slot,x) for x in endpoints)
            observations.append(dict(slot=slot,events=counts,coverage=coverage,intervals=durations,
                                     attempted=r["attempted"],written=r["written"],dropped=r["dropped"]))
        crosses, rejects = candidates(witnesses)
        coverage = {}
        if on and measurement:
            begin = measurement["clock"]["start_mono_ns"]
            stop = begin+max([e["reaped_ns"] for e in measurement["reaps"]] or [0])
            success = Counter(x["owner_slot"] for x in measurement["phase"]["attempts"]
                              if x["issue"] is None and x["primary"]["issue"] is None)
            seen = Counter({s:sum(g == 75001+s and code == 1 and begin <= ns <= stop
                                for (g,c),(_,code,ns,_) in owners[s].items()) for s in owners})
            witnessed, missing = match_proofs(owners,proofs,2,begin,stop)
            bound = bind_ids(ledgers.get(i),measurement,owners,i)
            coverage = dict(successes_by_slot=success,successful_contexts_seen_by_slot=seen,
                            count_match=all(seen[s] == success[s] for s,_ in members),
                            decisive_proofs=witnessed,missing_or_ambiguous_proofs=missing,
                            id_binding=bound)
            if stamp["exit_code"] == 0 and not (coverage["count_match"] and bound["complete"]):
                invalid_reasons.append(dict(block=i,reason="incomplete SDK binding of successful owner contexts"))
        if not on:
            check(i not in ledgers, "OFF enabled SDK identity capture")
        windows.append(dict(index=i,epoch=epoch,arm=order[i],on=on,members=observations,
                            socket_unverified_http_candidates=crosses,http_candidate_rejections=rejects,
                            measurement_present=bool(measurement),owner_coverage=coverage))
    covered = {(i,s["slot"]) for i,b in blocks.items() for s in run["members"] if b.get("measurement")}
    verified = {(w["index"],slot) for w in windows for slot in (0,1,2) if w["measurement_present"]}
    if stamp["exit_code"] != 0:
        unverified = sorted(covered-verified)
        partial = sorted((set(receipts)-expect_receipts)|(set(data)-expect_bins))
    else:
        check(covered == verified and set(receipts) == expect_receipts and set(data) == expect_bins,
              "observer coverage missing or unexpected files")
        check(set(ledgers) == {w["index"] for w in windows if w["on"]}, "missing or unexpected SDK identity ledgers")
        unverified, partial = [],[]
    check(len(identities) == int(bool(windows)), "observer clock bootstrap identities differ")
    status = "invalid" if invalid_reasons else ("complete" if stamp["exit_code"] == 0 else "technical_stop")
    return dict(tag=tag,mode=mode,sha256=pin,status=status,reasons=invalid_reasons,
                windows=windows,unverified_block_slot=unverified,unsealed_slot_epoch=partial)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs",type=Path,required=True)
    parser.add_argument("--tag",required=True)
    parser.add_argument("--mode",required=True,choices=["baseline","off_off","off_on","calibration"])
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    check(not args.output.exists(), "overwrite forbidden")
    result = audit(args.runs,args.tag,args.mode)
    with args.output.open("x", encoding="utf-8",newline="\n") as output:
        json.dump(result,output,sort_keys=True,indent=2)
        output.write("\n")


if __name__ == "__main__":
    main()

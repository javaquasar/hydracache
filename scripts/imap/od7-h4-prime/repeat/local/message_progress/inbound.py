"""Rebuild both inbound HTTP directions from sealed H6 logs. No sockets or process launches."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile

from common import checked, emit, identity, inputs, need, rank, save, stats, stream

STEPS = ("submit_to_loopback", "loopback_to_epoll", "epoll_to_waker", "waker_to_poll",
         "positive_poll", "read_to_envelope")
KEYS = ("block", "id", "slot", "context", "term", "generation", "correlation", "owner_pid",
        "leader_pid", "role", "schedule_to_reply_ns")


def unpack(meta, folder):
    fixture = None
    with tarfile.open(checked(meta["raw"]), "r|gz") as source:
        for member in source:
            if member.name == "evidence/run.json":
                need(not fixture and member.isfile(), "fixture identity")
                fixture = hashlib.file_digest(source.extractfile(member), "sha256").hexdigest()
            if re.fullmatch(r"tcp\.(tsv|json)|diag/(ports\.json|(?:io|h6)-[0-9]+\.tsv)", member.name):
                need(member.isfile(), "not a regular diagnostic")
                with (folder / Path(member.name).name).open("xb") as target:
                    shutil.copyfileobj(source.extractfile(member), target)
    need(fixture == meta["fixture"], "fixture swapped")


def read_raw(folder, meta, api):
    tcp = api.read(folder / "tcp.json")
    valid = tcp["valid"]
    need(valid == (meta["tcp_rejects"] == 0) and tcp["clock_rejected"] == meta["tcp_rejects"]
         and tcp["dropped"] == 0, "TCP status changed")
    ports = api.read(folder / "ports.json")["member"]
    need(len(set(ports)) == 3, "missing inbound port")
    packets, broken = api.intervals(folder, set(ports)) if valid else (defaultdict(list), set())
    clocks, streams, events = {}, {}, Counter()
    acks, returns = defaultdict(list), defaultdict(list)
    for io in sorted(folder.glob("io-*.tsv")):
        pid = int(io.stem.split("-")[1])
        h6 = folder / f"h6-{pid}.tsv"
        clocks[pid] = api.origin(h6, tcp["clock_identity"])
        streams[pid], _ = api.reads(io, set(ports), packets, broken)
        with h6.open(encoding="utf-8") as file:
            next(file)
            for record in file:
                ns, ep, kind, ctx, tid, *fields = record.rstrip("\n").split("\t")
                events[kind] += 1
                if kind == "heartbeat_ack_step":
                    acks[pid, int(ep), ctx].append((int(fields[0]), int(ns), fields[1]))
                if kind == "http_send_return":
                    returns[pid, int(ep), ctx, fields[0]].append((int(ns), fields[1:]))
    need(len(streams) == 3, "not three receivers")
    return valid, clocks, streams, broken, ports, events, acks, returns


def candidate(tx, rx, clocks, streams, broken, valid, ports, slot):
    need(tx["fields"][:5] == rx["fields"][:5] and tx["context"] == rx["context"]
         and tx["pid"] != rx["pid"], "crossed direction")
    pid = rx["pid"]
    sent = [tx["ns"] + t for t in clocks[tx["pid"]]]
    received = [rx["ns"] + t for t in clocks[pid]]
    values = streams[pid]
    left = bisect_left(values, (sent[0],))
    right = bisect_right(values, (received[1] + 1,))
    rec = dict(send=sent, received=received, reads_in_possible_interval=right-left)
    if right-left != 1:
        return rec | {"reason": "multiple_or_no_reads"}
    done, poll, flow, line, key, wake, packet, start, size = values[left]
    need(flow[0] == ports[slot], "wrong receiver port")
    rec.update(local_port=flow[0], peer_port=flow[1], io_ordinal=line, stream=key,
               read=[poll, done], byte_range=[start, start+size])
    if flow in broken or (valid and not packet):
        return rec | {"reason": "unresolved_byte_range"}
    if valid:
        rec["loopback"] = [packet[2], packet[3]]
    if not wake or wake[2] is None:
        return rec | {"reason": "no_single_readiness_wake"}
    ep, ready, waker = wake
    rec.update(epoll_return=ep, readable=ready, waker=waker)
    if not (sent[1] <= ep <= ready <= waker <= poll <= done <= received[0]) or (
            valid and not sent[1] <= packet[2] <= packet[3] <= ep):
        return rec | {"reason": "order_not_proved"}
    # Even on TCP clock stops the private I/O observer and H6 brackets use CLOCK_MONOTONIC.
    # No packet fields or inferred packet times are used on these runs.
    intervals = {"epoll_to_waker": [waker-ep]*2, "waker_to_poll": [poll-waker]*2,
                 "positive_poll": [done-poll]*2, "read_to_envelope": [received[0]-done, received[1]-done]}
    if valid:
        intervals.update(submit_to_loopback=[packet[2]-sent[1], packet[3]-sent[0]],
                         loopback_to_epoll=[ep-packet[3], ep-packet[2]])
    rec.update(intervals_ns=intervals, reason="unique_candidate" if valid else "mono_only")
    return rec


def extra(row, clocks, acks, returns, counters):
    p, leader = row["causal_path"], row["leader_pid"]
    key = leader, row["epoch"], row["context"]
    hits = acks.get(key, [])
    actual = acks[leader, row["epoch"], row["decisive_ack"]["context"]]
    decisive = row["decisive_ack"]["id"]
    pos = [i for i, x in enumerate(actual) if x[0] == decisive]
    need(len(pos) == 1, "decisive ACK")
    counters["same_ctx_ack_rows_" + str(len(hits))] += 1
    counters["repeat_sender_observations"] += len(hits)-len({a[2] for a in hits})
    counters["decisive_not_first_for_trigger"] += int(bool(pos[0]))
    counters["trigger_differs"] += int(not row["decisive_ack"]["same_context"])
    if row["role"] != "follower":
        return
    for direction, tx, label in (("forward", p[3], "MsgReadIndex"), ("response", p[9], "MsgReadIndexResp")):
        observed = returns.get((tx["pid"], row["epoch"], row["context"], label), [])
        prefix = direction + "_return_"
        if len(observed) != 1:
            counters[prefix + ("absent" if not observed else "duplicate")] += 1
            continue
        ns, fields = observed[0]
        need(ns >= tx["ns"] and fields[:4] == tx["fields"][1:5], "HTTP return mismatch")
        counters[prefix + fields[-1]] += 1
        for index in (13, 15):
            end = p[index]
            delta = ns-end["ns"]
            lo, hi = (delta, delta) if end["pid"] == tx["pid"] else (
                delta+clocks[tx["pid"]][0]-clocks[end["pid"]][1],
                delta+clocks[tx["pid"]][1]-clocks[end["pid"]][0])
            counters[prefix + end["event"] + ("_later" if lo > 0 else "_earlier" if hi < 0 else "_overlap")] += 1

def one(meta, api, dest):
    tag = meta["label"]
    with tempfile.TemporaryDirectory(dir=dest) as scratch:
        folder = Path(scratch)
        unpack(meta, folder)
        valid, clocks, streams, broken, ports, events, acks, returns = read_raw(folder, meta, api)
    ledger = checked(meta["ledger"])
    legacy = iter(stream(checked(meta["links"]))) if meta["links"] else None
    slots, records, times, counts = {}, [], [], Counter()
    begins, ends, uses = defaultdict(list), defaultdict(list), Counter()
    for row in stream(ledger):
        pid = row["owner_pid"]
        need(slots.setdefault(pid, row["slot"]) == row["slot"], "changed owner slot")
        times.append(row["schedule_to_reply_ns"])
        older = next(legacy) if legacy else None
        if older:
            need(identity(older) == identity(row), "old link order or identity")
        extra(row, clocks, acks, returns, counts)
        if row["role"] == "leader":
            need(not older or older["reason"] == "leader", "old leader")
            continue
        p = row["causal_path"]
        for direction, tx, rx in (("forward", p[3], p[4]), ("response", p[9], p[10])):
            receiver = rx["pid"]
            slot = ports.index(streams[receiver][0][2][0])
            rec = candidate(tx, rx, clocks, streams, broken, valid, ports, slot)
            need(slots.setdefault(receiver, slot) == slot, "wrong slot for PID")
            begins[receiver].append(rec["send"][0])
            ends[receiver].append(rec["received"][1]+1)
            if "io_ordinal" in rec:
                uses[receiver, rec["io_ordinal"]] += 1
            keep = {key: row[key] for key in ("block", "id", "slot", "schedule_to_reply_ns")}
            records.append((keep, direction, receiver, rec, older if direction == "response" else None))
    need(len(times) == meta["number"] and (legacy is None or next(legacy, None) is None), "lost GET")
    for group in (begins, ends):
        for v in group.values():
            v.sort()
    cut = rank(times, 99)
    coverage, data = defaultdict(Counter), defaultdict(list)
    def rows():
        for key, direction, pid, rec, prior in records:
            if "io_ordinal" in rec and uses[pid, rec["io_ordinal"]] > 1:
                rec["reason"] = "shared_read"
            if prior:
                need(rec == {k: v for k, v in prior.items() if k not in KEYS}, "legacy link disagrees")
            tail = key["schedule_to_reply_ns"] > cut
            strata = [direction+"."+s for s in ("all", "tail" if tail else "other")]
            out = dict(**key, direction=direction, reason=rec["reason"], reads=rec["reads_in_possible_interval"],
                       ordinal=rec.get("io_ordinal"), claims=None)
            for s in strata:
                coverage[s][rec["reason"]] += 1
            if rec["reason"] in ("unique_candidate", "mono_only"):
                t = rec["read"][1]
                claims = bisect_right(begins[pid], t)-bisect_right(ends[pid], t)
                need(claims > 0, "orphan read")
                out["claims"] = claims
                rec["intervals_ns"]["submit_to_epoll"] = [rec["epoll_return"]-v for v in rec["send"][::-1]]
                rec["intervals_ns"]["http"] = [rec["received"][i]-rec["send"][1-i] for i in (0, 1)]
                if claims == 1:
                    strata += [s+".exclusive" for s in strata]
                for s in strata:
                    intervals = rec["intervals_ns"]
                    for stage, pair in intervals.items():
                        for j, side in enumerate(("lo", "hi")):
                            data[s, stage, side].append(pair[j])
                    for stage in ("waker_to_poll", "submit_to_epoll", "read_to_envelope"):
                        data[s, stage, "majority"].append(int(intervals[stage][0]*2 > intervals["http"][1]))
            for stage in STEPS+("submit_to_epoll", "http"):
                for j, side in enumerate(("lo", "hi")):
                    ok = rec["reason"] in ("unique_candidate", "mono_only")
                    out[stage+"_"+side] = rec["intervals_ns"].get(stage, [None]*2)[j] if ok else None
            yield out
    emit(dest/(tag+".csv.gz"), rows())
    save(dest/(tag+".json"), dict(events=events, per_request=counts, tcp=valid, rejects=meta["tcp_rejects"],
         p99_ns=cut, legacy_rows=len(times) if legacy else 0, coverage=coverage))
    print(tag, counts["trigger_differs"], coverage["response.tail"], coverage["forward.tail"], flush=True)
    return [dict(run=tag, subset=s, stage=name, side=edge, **stats(v))
            for (s, name, edge), v in sorted(data.items())]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    opt = parser.parse_args()
    opt.out.mkdir()
    config = inputs()
    spec = importlib.util.spec_from_file_location("frozen", checked(config["io_reader"]))
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    emit(opt.out/"io.csv", (line for meta in config["runs"] for line in one(meta, api, opt.out)))


if __name__ == "__main__":
    main()

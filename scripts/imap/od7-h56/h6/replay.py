#!/usr/bin/env python3
"""Replay §156 H6 by block, physical slot, HC/2 identity and exact Raft context."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import gzip
import hashlib
from itertools import groupby
import json
from pathlib import Path
import sys

from capture import Bounds, Event, InvalidCapture, read_trace, require


READY_MESSAGES = {"ready_message", "ready_persisted_message", "light_ready_message"}
NATIVE_STAGES = {"h2_get_read_index_context", "hc2_dispatch",
                 "hc2_dispatch_done", "hc2_reply_grpc_poll"}
UNOBSERVED = ["proof_socket_byte_ready", "returning_epoll_wait", "io_waker",
              "first_io_poll", "successful_socket_read", "request_frame_ready", "proof_oneshot_wake"]
HEALTH_TTL_NS = 3_000_000_000


def read_json(path):
    return json.loads(path.read_bytes())


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def raft_node_id(node):
    # grid_host::raft_node_id uses stable_nonzero_hash (FNV-1a).
    value = 0xcbf29ce484222325
    for byte in node.encode():
        value = (value ^ byte) * 0x100000001b3 % (1 << 64)
    return max(1, value)


def one(events, stage, scope, predicate=None):
    rows = [event for event in events
            if (event.kind in stage if isinstance(stage, set) else event.kind == stage)
            and (predicate is None or predicate(event))]
    require(len(rows) == 1, "missing or ambiguous H6 stage", stage=sorted(stage) if isinstance(stage, set) else stage,
            scope=scope, matches=[row.witness() for row in rows])
    return rows[0]


def index_rows(rows, fields):
    result = {}
    for row in rows:
        key = tuple(row[field] for field in fields)
        require(key not in result, "duplicate fixture identity", fields=fields, key=key)
        result[key] = row
    return result


def native_requests(rows):
    result = defaultdict(dict)
    for row in rows:
        kind = row["event"]
        if kind in NATIVE_STAGES:
            generation, correlation, *_ = row["fields"]
            key = row["slot"], int(generation), int(correlation)
            require(kind not in result[key], "duplicate native stage", key=key, stage=kind)
            result[key][kind] = row
    return result


def transport(kind, source, target, term, index):
    return kind, str(source), str(target), str(term), str(index)


@dataclass(frozen=True)
class Probe:
    ident: int
    start: int
    end: int | None
    observed: int | None
    returned: int | None
    epoch: int | None
    reason: str | None


class Health:
    def __init__(self, rows):
        probes = {}
        for row in rows:
            if row.kind in {"health_publish", "health_baseline"}:
                ident, start, end, observed, returned, epoch = map(int, row.fields[:6])
                probe = Probe(ident, start, end, observed, returned, epoch, row.fields[6])
                require(0 < ident and start <= end <= observed <= returned
                        and row.ns == observed, "invalid health publication", event=row.witness())
            elif row.kind == "health_start":
                ident = int(row.fields[0])
                probe = Probe(ident, row.ns, None, None, None, None, None)
            else:
                continue
            previous = probes.get(probe.ident)
            if previous is not None:
                require(previous.start == probe.start and (previous.end is None or previous == probe),
                        "conflicting health probe", event=row.witness())
            probes[probe.ident] = probe
        ordered = sorted(probes.values(), key=lambda p: p.start)
        require(all(a.returned is not None and a.returned <= b.start for a, b in zip(ordered, ordered[1:])),
                "overlapping or missing same-process publication")
        self.probes = ordered
        self.published = [probe for probe in ordered if probe.observed is not None]
        self.published_ns = [probe.observed for probe in self.published]
        self.starts = [probe.start for probe in ordered]

    def at(self, ns, epoch):
        i = bisect_right(self.published_ns, ns)
        if i == 0:
            return {"status": "unobserved"}
        sample = self.published[i - 1]
        if ns < sample.returned:
            return {"status": "publication_in_progress", "probe": sample.ident}
        age = ns - sample.observed
        return {"status": "sample_observed", "probe": sample.ident, "age_ns": age,
                "same_epoch": epoch == sample.epoch, "within_3s": age <= HEALTH_TTL_NS,
                "sample_epoch": sample.epoch, "sample_reason": sample.reason}

    def overlap(self, lo, hi):
        start = max(0, bisect_right(self.starts, lo) - 1)
        end = bisect_right(self.starts, hi)
        result = []
        for probe in self.probes[start:end]:
            if probe.end is not None and probe.end <= lo or probe.start >= hi:
                continue
            duration = None if probe.end is None else min(hi, probe.end) - max(lo, probe.start)
            result.append({"probe": probe.ident, "overlap_ns": duration})
        return result


def arrival_health(health, owner, leader, start, end, bounds):
    result = {"owner": health[owner].overlap(start.ns, end.ns)}
    if leader != owner:
        lead = bounds[leader]
        owned = bounds[owner]
        possible = health[leader].overlap(start.ns + owned.lo - lead.hi,
                                           end.ns + owned.hi - lead.lo)
        definite_start, definite_end = start.ns + owned.hi - lead.lo, end.ns + owned.lo - lead.hi
        definite = health[leader].overlap(definite_start, definite_end) if definite_start < definite_end else []
        lower = {entry["probe"]: entry["overlap_ns"] for entry in definite}
        result["leader"] = [{"probe": entry["probe"],
                             "lo_ns": lower.get(entry["probe"], 0),
                             "hi_ns": entry["overlap_ns"]} for entry in possible]
    return result

def replay_request(key, context, native, events, ack_by_id, processes, bounds, health,
                   owner, leader, partition, block_index, generator=None):
    if set(native) != NATIVE_STAGES:
        require(False, "missing native request stage", key=key, present=sorted(native))
    rows = events[context]
    owners = [row for row in rows if row.pid == owner]
    leaders = [row for row in rows if row.pid == leader]
    request = one(owners, "owner_wait_invocation", key)
    begin = one(owners, "raft_read_begin", key)
    owner_node, leader_node, term, epoch = map(int, begin.fields)
    require((owner_node, leader_node) == (processes[owner].node, processes[leader].node)
            and request.fields == tuple(map(str, key[1:]))
            and native["h2_get_read_index_context"]["fields"][2] == context and term > 0 and epoch > 0,
            "owner, leader or invocation identity disagrees", key=key, issued=begin.witness())
    wait = one(owners, "proof_wait_start", key)
    released = one(owners, "proof_release", key)
    proof = one(owners, "proof_wait_resumed", key)
    returned = one(owners, "owner_wait_return", key)
    read = one(owners, "owner_proof_received", key)
    start_prefix = one(owners, "value_prefix_start", key)
    end_prefix = one(owners, "value_prefix_finish", key)
    lookup = one(owners, "lookup_start", key)
    lookup_done = one(owners, "lookup_finish", key)
    finished = one(owners, "owner_read_finish", key)
    state = one(owners, "ready_read_state", key)
    state_node, state_term, index = map(int, state.fields)
    local_term, local_index, local_applied = map(int, released.fields[:3])
    require((state_node, state_term, local_term, local_index) == (owner_node, term, term, index)
            and 0 < index <= local_applied and released.fields[3] == "true"
            and proof.fields == ("true",) and returned.fields == ("index_done",)
            and tuple(map(int, read.fields[:2])) == (partition, epoch)
            and tuple(map(int, start_prefix.fields)) == (index,)
            and len(end_prefix.fields) == 4 and end_prefix.fields[0] == "ok"
            and int(end_prefix.fields[1]) == epoch
            and int(end_prefix.fields[2]) >= int(end_prefix.fields[3])
            and lookup_done.fields == finished.fields == ("true",),
            "proof, prefix or lookup identity disagrees", key=key, proof=released.witness())

    def difference(a, b):
        return bounds[a.pid].difference(a, b, bounds[b.pid])

    def native_event(mark):
        return Event(owner, mark["server_mono_ns"], request.block,
                     mark["event"], context, 0, tuple(mark["fields"]), 0)

    dispatch = native_event(native["hc2_dispatch"])
    dispatch_done = native_event(native["hc2_dispatch_done"])
    response = native_event(native["hc2_reply_grpc_poll"])
    difference(dispatch, request)
    difference(begin, wait)
    difference(state, released)
    difference(wait, proof)
    difference(released, proof)
    difference(finished, dispatch_done)
    difference(finished, response)
    path = [request, begin]
    result = {"epoch": request.block, "block": block_index, "slot": key[0],
              "generation": key[1], "correlation": key[2], "context": context,
              "owner_pid": owner, "leader_pid": leader,
              "role": "leader" if owner == leader else "follower",
              "partition": partition, "term": term, "quorum_index": index,
              "unobserved": UNOBSERVED}
    if owner == leader:
        generated = one(leaders, "quorum_read_state_generated", key)
        ack_id, source_node, ack_term, ack_index = map(int, generated.fields[:4])
        require((source_node, ack_term, ack_index) == (leader_node, term, index),
                "leader ReadState identity disagrees", event=generated.witness())
        ack_context = generated.fields[4]
        path.extend((generated, state))
    else:
        forward = transport("MsgReadIndex", owner_node, leader_node, 0, 0)
        reply = transport("MsgReadIndexResp", leader_node, owner_node, term, index)
        forward_ready = one(owners, READY_MESSAGES, key, lambda row: row.fields == forward + (str(term),))
        forwarded = one(owners, "http_send_submit", key, lambda row: row.fields[:5] == forward)
        arrived = one(leaders, "http_envelope_received", key, lambda row: row.fields[:5] == forward)
        accepted = one(leaders, "raft_read_step", key, lambda row: row.fields == forward + (str(term),))
        generated = one(leaders, "quorum_response_generated", key)
        ack_id, source_node, target_node, ack_term, ack_index = map(int, generated.fields[:5])
        require((source_node, target_node, ack_term, ack_index) == (leader_node, owner_node, term, index),
                "leader response identity disagrees", event=generated.witness())
        ready = one(leaders, READY_MESSAGES, key, lambda row: row.fields == reply + (str(term),))
        sent = one(leaders, "http_send_submit", key, lambda row: row.fields[:5] == reply)
        received = one(owners, "http_envelope_received", key, lambda row: row.fields[:5] == reply)
        stepped = one(owners, "raft_read_step", key, lambda row: row.fields == reply + (str(term),))
        returns = [row for row in leaders if row.kind == "http_send_return" and row.fields[:5] == reply]
        require(len(returns) <= 1, "ambiguous HTTP proof send result", key=key)
        if returns:
            [send_return] = returns
            difference(sent, send_return)
        result["http_proof_send_return"] = returns[0].witness() if returns else None
        ack_context = generated.fields[5]
        path.extend((forward_ready, forwarded, arrived, accepted, generated, ready, sent, received, stepped, state))
    ack = ack_by_id.get((leader, ack_id))
    require(ack is not None, "decisive Raft ACK missing", generated=generated.witness())
    _, ack_source, ack_target, received_term = map(int, ack.fields)
    require(ack.context == ack_context and ack_target == leader_node and received_term == term
            and ack_source != leader_node and ack_source in {proc.node for proc in processes.values()},
            "decisive Raft ACK identity disagrees", ack=ack.witness(), generated=generated.witness())
    path.insert(path.index(generated), ack)
    path.extend((released, proof, returned, read, start_prefix, end_prefix, lookup, lookup_done, finished))
    def endpoint(event):
        role = "owner" if event.pid == owner else "leader"
        return f"{role}.{event.kind}"

    result["intervals"] = {f"{endpoint(a)}:{endpoint(b)}": difference(a, b) for a, b in zip(path, path[1:])}
    result["owner_wait"] = difference(request, returned)
    result["proof_wait_start"] = wait.witness()
    result["decisive_ack"] = {"id": ack_id, "context": ack_context, "same_context": ack_context == context,
                              "source_node": ack_source, "term": term}
    result["causal_path"] = [node.witness() for node in path]
    result["readiness_at_owner_wait"] = health[owner].at(request.ns, epoch)
    result["readiness_at_owner_proof"] = health[owner].at(read.ns, epoch)
    result["readiness_at_leader_ack"] = health[leader].at(ack.ns, epoch)
    result["health_probe_overlap_with_wait"] = arrival_health(health, owner, leader, request, returned, bounds)
    if generator:
        client, delta = generator
        poll = client["grpc_request_stream_poll_ns"]
        decode = client["grpc_decoded_response_ns"]
        result["client_to_dispatch"] = [dispatch.ns + delta.lo - poll, dispatch.ns + delta.hi - poll]
        result["response_poll_to_decode"] = [decode - response.ns - delta.hi, decode - response.ns - delta.lo]
    return result

def generator_clock(diag, index, processes, identity):
    window = read_json(diag / f"window-{index:03}-measurement.json")
    require(window["block_index"] == index and window["marked"] is True
            and window["clock_identity"] == identity,
            "incompatible generator clock identity", generator=window["clock_identity"],
            daemon_clocks={str(pid): process.clock_identity for pid, process in processes.items()})
    clock = window["clock"]
    before, after, lead = (clock[field] for field in ("bridge_before_ns", "bridge_after_ns", "start_lead_ns"))
    require(0 <= before <= after and 0 <= lead, "invalid generator clock bracket", clock=clock)
    return before + lead, after + lead


def clock_pairs(rows, processes, bounds, gen_lo, gen_hi):
    constraints = {pid: [(bound.lo - gen_hi, bound.hi - gen_lo,
                          {"pid": pid, "daemon_lower": bound.lower, "daemon_upper": bound.upper,
                           "generator_origin": [gen_lo, gen_hi]})] for pid, bound in bounds.items()}
    for key, pid, client, native in rows:
        if set(native) != NATIVE_STAGES:
            continue
        poll = client["grpc_request_stream_poll_ns"]
        decode = client["grpc_decoded_response_ns"]
        dispatch = native["hc2_dispatch"]["server_mono_ns"]
        response = native["hc2_reply_grpc_poll"]["server_mono_ns"]
        witness = {"pid": pid, "slot_generation_correlation": key,
                   "client_poll_decode": [poll, decode], "daemon_dispatch_reply": [dispatch, response]}
        require(0 <= poll <= decode and 0 <= dispatch <= response, "reordered native stages", **witness)
        constraints[pid].append((poll - dispatch, decode - response, witness))
    return {pid: Bounds.intersect(candidates) for pid, candidates in constraints.items()}


def same_session(rows):
    by_session = defaultdict(list)
    for key, _, client, native in rows:
        if set(native) == NATIVE_STAGES:
            by_session[key[:2]].append((key, client, native))
    neighbors = {}
    def poll(entry):
        return entry[1]["grpc_request_stream_poll_ns"]

    for session in by_session.values():
        groups = [list(group) for _, group in groupby(sorted(session, key=poll), key=poll)]
        for i, group in enumerate(groups):
            earlier = groups[i - 1] if i else []
            later = groups[i + 1] if i + 1 < len(groups) else []
            for entry in group:
                previous = earlier[0] if len(group) == len(earlier) == 1 else None
                successor = later[0] if len(group) == len(later) == 1 else None
                neighbors[entry[0]] = {
                    "previous": {"id": previous[1]["id"], "dispatch_done_ns": previous[2]["hc2_dispatch_done"]["server_mono_ns"],
                                 "request_poll_gap_ns": poll(entry) - poll(previous)} if previous else None,
                    "next": {"id": successor[1]["id"], "request_poll_gap_ns": poll(successor) - poll(entry)} if successor else None,
                    "poll_order_ambiguous": len(group) > 1 or len(earlier) > 1 or len(later) > 1,
                }
    return neighbors


def replay_block(block, plan, roster, processes, diag, leader_pid, emit):
    index = block["index"]
    marks = block["server_marks"]
    require(not marks["errors"], "H4 server mark capture reported errors", index=index, errors=marks["errors"])
    epoch = marks["epoch"] - 1
    gate = read_json(diag / f"h4-gate-{epoch:03}.json")
    off = read_json(diag / f"h4-gate-{epoch + 1:03}.json")
    require(gate["epoch"] == epoch and gate["enabled"] is True and gate["issue"] is None
            and off["epoch"] == epoch + 1 and off["enabled"] is False and off["issue"] is None
            and all(epoch in process.events and process.receipts[epoch]["end_epoch"] == off["epoch"]
                    for process in processes.values()), "fixture and H6 gate receipts disagree", index=index, epoch=epoch)
    bounds = {pid: process.bounds[epoch] for pid, process in processes.items()}
    first, *others = processes.values()
    require(all(process.clock_identity == first.clock_identity for process in others),
            "incompatible daemon clock identities", clocks={str(pid): p.clock_identity for pid, p in processes.items()})
    gen_lo, gen_hi = generator_clock(diag, index, processes, first.clock_identity)
    events, ack_by_id = defaultdict(list), {}
    health = {}
    for pid, process in processes.items():
        health[pid] = Health(process.events[epoch])
        for row in process.events[epoch]:
            if row.kind == "heartbeat_ack_step":
                key = pid, int(row.fields[0])
                require(key not in ack_by_id, "duplicate ACK sequence", event=row.witness())
                ack_by_id[key] = row
            elif row.context != "-":
                events[row.context].append(row)
    trace = block["measurement"]["transport"]
    require(trace["repeated_stages"] == 0, "client duplicate stage", index=index)
    clients = index_rows(trace["rows"], ("id",))
    attempts = index_rows(block["measurement"]["phase"]["attempts"], ("id",))
    planned = index_rows(plan["slots"], ("id",))
    require(clients.keys() == attempts.keys() == planned.keys(), "incomplete fixture GET IDs",
            index=index, client_ids=len(clients), attempts=len(attempts), plan=len(planned))
    natives = native_requests(marks["rows"])
    rows, seen = [], set()
    for ident, client in sorted(clients.items()):
        slot = planned[ident]["owner"]
        attempt = attempts[ident]
        key = slot, client["generation"], client["correlation"]
        require(attempt["owner_slot"] == attempt["endpoint_slot"] == slot
                and attempt["issue"] is None and attempt["primary"]["issue"] is None
                and key[1] == roster[slot]["connection_generation"], "fixture route or GET outcome differs", key=key)
        require(key not in seen, "duplicate HC/2 request identity", key=key)
        seen.add(key)
        rows.append((key, roster[slot]["pid"], client, natives.pop(key, {})))
    require(not natives, "unjoined native request identities", index=index, count=len(natives))
    pairs = clock_pairs(rows, processes, bounds, gen_lo, gen_hi)
    neighbors = same_session(rows)
    coverage, used_contexts = Counter(), set()
    for key, pid, client, native in rows:
        ident = (client["id"],)
        context = native.get("h2_get_read_index_context", {}).get("fields", [None] * 3)[2]
        if context:
            require(context not in used_contexts, "duplicate GET ReadIndex context", context=context, index=index)
            used_contexts.add(context)
        try:
            [partition] = planned[ident]["partitions"]
            row = replay_request(key, context, native, events, ack_by_id, processes, bounds, health,
                                 pid, leader_pid, partition, index, (client, pairs[pid]))
        except InvalidCapture as error:
            coverage["unresolved"] += 1
            emit({"id": ident[0], "block": index, "arm": block["arm"], "slot": key[0],
                  "generation": key[1], "correlation": key[2], "context": context,
                  "issue": str(error), "witnesses": error.witnesses})
            continue
        coverage[row["role"]] += 1
        attempt = attempts[ident]
        predecessor = neighbors[key]["previous"]
        if predecessor:
            done = predecessor["dispatch_done_ns"]
            delta = pairs[pid]
            poll = client["grpc_request_stream_poll_ns"]
            predecessor["request_poll_minus_dispatch_done_ns"] = [poll - done - delta.hi,
                                                                  poll - done - delta.lo]
        emit({"id": ident[0], "arm": block["arm"],
              "schedule_to_reply_ns": attempt["primary"]["reply_ns"] - attempt["scheduled_ns"],
              "schedule_to_done_ns": attempt["done_ns"] - attempt["scheduled_ns"],
              "same_session": neighbors[key], **row})
    return {"index": index, "arm": block["arm"], "on_epoch": epoch, "coverage": dict(coverage),
            "clock_pairs": {str(pid): vars(pair) for pid, pair in pairs.items()},
            "receipts": {str(pid): process.receipts[epoch] for pid, process in processes.items()}}


def analyze(fixture, diag, emit):
    run, plan = (read_json(fixture / f"{name}.json") for name in ("run", "plan"))
    run_digest = sha256(fixture / "run.json")
    roster = {row["slot"]: row for row in run["members"]}
    require(len(run["members"]) == 3 and set(roster) == {0, 1, 2}, "invalid physical slot roster")
    expected_names = {f"h6-{row['pid']}.tsv" for row in roster.values()}
    actual_names = {path.name for path in diag.glob("h6-*.tsv")}
    require(expected_names == actual_names, "H6 file roster disagrees with fixture",
            missing=sorted(expected_names - actual_names), unexpected=sorted(actual_names - expected_names))
    processes = {}
    for member in roster.values():
        pid = member["pid"]
        process = read_trace(diag / f"h6-{pid}.tsv")
        require(pid not in processes and process.node == raft_node_id(member["node_id"]),
                "process roster mismatch", member=member, observed_node=process.node)
        processes[pid] = process
    leader = plan["placement"]["leader"]["node_id"]
    [leader_pid] = [row["pid"] for row in roster.values() if row["node_id"] == leader]
    blocks = []
    for path in sorted(fixture.glob("block-*.json")):
        block = read_json(path)
        if block["marked"] and block["server_marks"] is not None:
            blocks.append(replay_block(block, plan, roster, processes, diag, leader_pid,
                                       lambda row: emit({"fixture_run_sha256": run_digest, **row})))
    require(bool(blocks), "no observed H6 block")
    expected = {block["on_epoch"] for block in blocks}
    require(all(set(process.events) == expected for process in processes.values()),
            "unexpected H6 marked blocks", expected=sorted(expected))
    return {"schema_version": 1, "fixture_run_sha256": run_digest,
            "blocks": blocks, "unobserved": UNOBSERVED,
            "raw_sha256": {f"h6-{pid}.tsv": sha256(diag / f"h6-{pid}.tsv") for pid in processes}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, type=Path, help="directory with run/plan/block JSON")
    parser.add_argument("--diag", required=True, type=Path, help="directory with diag files from the same run")
    parser.add_argument("--out", required=True, type=Path, help="fresh result directory")
    parser.add_argument("--gzip", action="store_true", help="gzip the per-ID JSONL")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    report = args.out / "summary.json"
    try:
        path = args.out / ("requests.jsonl.gz" if args.gzip else "requests.jsonl")
        stream = gzip.open(path, "xt", encoding="utf-8", newline="\n", compresslevel=3) if args.gzip else path.open(
            "x", encoding="utf-8", newline="\n",
        )
        with stream as result:
            summary = analyze(args.fixture, args.diag,
                              lambda row: result.write(json.dumps(row, separators=(",", ":")) + "\n"))
    except (OSError, KeyError, TypeError, ValueError) as error:
        summary = {"schema_version": 1, "issue": str(error),
                   "witnesses": getattr(error, "witnesses", {})}
    report.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if "issue" in summary:
        print(summary["issue"], file=sys.stderr)
        return 2
    return int(any(block["coverage"].get("unresolved", 0) for block in summary["blocks"]))


if __name__ == "__main__":
    sys.exit(main())

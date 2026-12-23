#!/usr/bin/env python3
"""Replay the three coarse ReadIndex intervals on the sealed H4 observation arms."""

import argparse
from collections import Counter
from contextlib import nullcontext
import gzip
import json
from pathlib import Path
import sys

import od7_h5_h6 as h


ROOT = Path(__file__).resolve().parents[2] / h.H4_ROOT
INTERVALS = ("owner_before_forward_ns", "leader_first_heartbeat_to_reply_ns", "combined_remainder_ns")


def read_index_path(done, elapsed, marks, owner, leader):
    """Measure durations in their local process clock before subtracting them."""
    counts, coverage = h.message_summary(marks, owner)
    starts = {kind: [] for kind in h.KINDS}
    for event, kind, source, target, time, *_ in marks:
        if event == "send_started":
            starts[kind].append((time, source, target))
    heartbeats = starts["MsgHeartbeat"]
    responses = starts["MsgHeartbeatResponse"]
    forward = starts["MsgReadIndex"]
    reply = starts["MsgReadIndexResp"]
    h.require(all(source == leader and target != leader for _, source, target in heartbeats)
              and all(source != leader and target == leader for _, source, target in responses),
              "heartbeat direction differs from the attested leader")
    start = done - elapsed
    h.require(0 <= start < done, "invalid owner ReadIndex duration")
    heartbeat_targets = Counter(target for _, _, target in heartbeats)
    heartbeat_response_sources = Counter(source for _, source, _ in responses)
    result = {
        "read_index_ns": elapsed, "owner_read_index_start": start, "owner_read_index_done": done,
        "heartbeat_starts_by_target": dict(heartbeat_targets),
        "heartbeat_response_starts_by_source": dict(heartbeat_response_sources),
        "repeated_heartbeat_starts": sum(n - 1 for n in heartbeat_targets.values()),
        "send_event_counts": counts, "unpaired_send_multiplicity": coverage,
    }
    if owner == leader:
        h.require(not forward and not reply, "leader-owned GET unexpectedly forwarded ReadIndex")
        return result
    h.require(len(forward) == len(reply) == 1 and heartbeats,
              "follower GET requires one forward, one reply and at least one heartbeat")
    forward_at, forward_source, forward_target = forward[0]
    reply_at, reply_source, reply_target = reply[0]
    h.require((forward_source, forward_target, reply_source, reply_target) == (owner, leader, leader, owner),
              "forward/reply direction differs from the attested owner and leader")
    heartbeat_at = min(time for time, _, _ in heartbeats)
    before_forward = forward_at - start
    leader_span = reply_at - heartbeat_at
    remainder = done - forward_at - leader_span
    h.require(min(before_forward, leader_span, remainder) > 0
              and before_forward + leader_span + remainder == elapsed,
              "three ReadIndex intervals must be positive and sum to the owner duration")
    result.update(dict(zip(INTERVALS, (before_forward, leader_span, remainder))))
    result.update(owner_forward_send_started=forward_at, leader_first_heartbeat_send_started=heartbeat_at,
                  leader_reply_send_started=reply_at)
    return result


def inspect_block(raw, plan, roster, value_sha):
    index = raw["index"]
    measurement = raw["measurement"]
    attempts = h.by_id(measurement["phase"]["attempts"], h.N, "GET")
    transport = measurement["transport"]
    h.require(transport["repeated_stages"] == 0 and transport["tcp_wire"] is None,
              "unexpected client transport capture")
    traces = h.by_id(transport["rows"], h.N, "client trace")
    requests, proofs, messages = h.server_index(raw["server_marks"]["rows"], roster)
    leader = next(r["slot"] for r in roster if r["role"] == "leader")
    contexts = {}
    samples = []
    for i, operation in enumerate(plan["slots"]):
        a, t = attempts[i], traces[i]
        slot = operation["owner"]
        h.require(operation["id"] == i and a["owner_slot"] == a["endpoint_slot"] == slot
                  and a["primary"]["issue"] is a["issue"] is None and a["observed_value_sha256"] == value_sha,
                  f"ID {i}: route, plan identity or GET result differs")
        key = slot, t["generation"], t["correlation"]
        try:
            request = requests.pop(key)
            context = request["h2_get_read_index_context"][1][2]
            h.require(context not in contexts, "ReadIndex context reused")
            contexts[context] = slot
            proof = proofs[slot, context]
            sample = h.joined_sample(index, a, t, request, proof)
            done, fields = proof["index_done"]
            path = read_index_path(done, h.uint_string(fields[0]), messages[context], slot, leader)
        except (ValueError, KeyError) as error:
            raise ValueError(f"ID {i} on slot {slot}: {error}") from error
        samples.append({"block": index, "id": i, "slot": slot, "role": roster[slot]["role"],
                        "generation": t["generation"], "correlation": t["correlation"],
                        "context": context, "schedule_to_reply_ns": sample.reply, **path})
    h.require(len(samples) == h.N and not requests, "unexpected requests or incomplete joins")
    h.require(all(context not in contexts or slot == contexts[context] for slot, context in proofs),
              "joined context has a proof on a different physical slot")
    return samples


def plan_cycle(slots, period):
    h.require(0 < period <= len(slots) and all(row["id"] == i and len(row["partitions"]) == 1
                                              for i, row in enumerate(slots)),
              "invalid plan period, order or partition identity")
    keys = [(row["owner"], row["partitions"][0]) for row in slots]
    next_id = {}
    distances = [None] * len(keys)
    for i in range(len(keys) - 1, -1, -1):
        owner, _ = keys[i]
        if owner in next_id:
            distances[i] = next_id[owner] - i
        next_id[owner] = i
    assignments = sum(a != b for a, b in zip(keys, keys[period:]))
    comparable_distances = [(a, b) for a, b in zip(distances, distances[period:]) if b is not None]
    distance_mismatches = sum(a != b for a, b in comparable_distances)
    return distances, {
        "period_ids": period, "assignment_comparisons": len(keys) - period,
        "owner_partition_assignment_mismatches": assignments,
        "first_period_distinct_partitions": len({partition for _, partition in keys[:period]}),
        "nonterminal_distance_comparisons": len(comparable_distances),
        "nonterminal_distance_mismatches": distance_mismatches,
    }


def plan_tail(rows, slots, distances):
    counts = Counter((row["slot"], slots[row["id"]]["partitions"][0], distances[row["id"]])
                     for row in rows)
    return [
        {"slot": slot, "partition": partition, "next_planned_same_owner_id_delta": delta, "ids": count}
        for (slot, partition, delta), count in sorted(
            counts.items(), key=lambda entry: (entry[0][0], entry[0][1], entry[0][2] or 0))
    ]


def describe(rows):
    sends = Counter()
    for row in rows:
        sends.update(row["send_event_counts"])
    followers = [row for row in rows if row["role"] == "follower"]
    repeat_counts = Counter(row["repeated_heartbeat_starts"] for row in rows)
    target_counts = Counter(len(row["heartbeat_starts_by_target"]) for row in rows)
    response_counts = Counter(len(row["heartbeat_response_starts_by_source"]) for row in rows)
    return {
        "ids": len(rows),
        "read_index": h.quantiles(row["read_index_ns"] for row in rows),
        "follower_intervals": {name: h.quantiles(row[name] for row in followers) for name in INTERVALS},
        "send_event_counts": sends,
        "unpaired_send_multiplicity": sum(row["unpaired_send_multiplicity"] for row in rows),
        "get_counts_by_repeated_heartbeat_starts": repeat_counts,
        "get_counts_by_distinct_heartbeat_targets": target_counts,
        "get_counts_by_distinct_heartbeat_response_sources": response_counts,
    }


def replay_mode(root, summary, ledger, mode, details):
    evidence, manifest, plan, expected, frozen, roster, value_sha, config = h.load_attempt(
        root, summary, ledger, mode)
    samples = []
    previous = 0, [0, 0, 0]
    for index in range(len(h.ORDER)):
        name = f"block-{index:03d}.json"
        try:
            block = h.read_json(evidence / name, manifest[name])
            receipt = frozen["blocks"][index]
            h.check_block(block, receipt, plan, roster, index, mode, h.N, manifest["plan.json"])
            previous = h.receipt_boundary(block, receipt, previous, h.N)
            if index in h.BLOCKS:
                samples.extend(inspect_block(block, plan, roster, value_sha))
        except (ValueError, KeyError, TypeError, IndexError) as error:
            raise ValueError(f"{mode}/{name}: {error}") from error
        del block
    ordered = sorted(samples, key=lambda row: (row["schedule_to_reply_ns"], row["block"], row["id"]))
    pivot = h.rank(len(samples), 99)
    h.require(len(ordered) == 49_152 and pivot == 48_661
              and ordered[pivot - 1]["schedule_to_reply_ns"] ==
              expected["p99_ns"]["all"]["reply_from_schedule"]["b_p99_ns"],
              f"{mode}: tail denominator or schedule-to-reply rank differs from §154")
    tail = ordered[pivot:]
    distances, cycle = plan_cycle(plan["slots"], config["partition_count"])
    cohorts = {}
    for name, rows in (("all_marked", samples), ("schedule_to_reply_p99_tail", tail)):
        cohorts[name] = {
            "all": describe(rows),
            "by_role": {role: describe([row for row in rows if row["role"] == role])
                        for role in ("leader", "follower")},
            "by_slot": {slot: describe([row for row in rows if row["slot"] == slot])
                        for slot in range(3)},
        }
    if details is not None:
        keys = {(row["block"], row["id"]) for row in tail}
        for row in samples:
            detail = {"mode": mode, "schedule_to_reply_p99_tail": (row["block"], row["id"]) in keys, **row}
            details.write(json.dumps(detail, sort_keys=True, separators=(",", ":")) + "\n")
    return {"source": config, "block_sha256": {i: manifest[f"block-{i:03d}.json"] for i in h.BLOCKS},
            "p99_rank": pivot, "p99_schedule_to_reply_ns": ordered[pivot - 1]["schedule_to_reply_ns"],
            "cohorts": cohorts, "plan_cycle": cycle, "schedule_to_reply_p99_tail_plan": plan_tail(
                tail, plan["slots"], distances)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--h4-root", type=Path, default=ROOT)
    parser.add_argument("--details", type=Path, help="write new per-ID gzip JSONL file")
    args = parser.parse_args(argv)
    try:
        root = args.h4_root
        summary = h.read_json(root / "coordinator-02/summary-data.json", h.SUMMARY_SHA)
        ledger = h.read_json(root / "controller-01/campaign-source-06/controller.json", summary["controller_sha256"])
        h.require(summary["qualification"] is False and ledger["scope"] == "ax42-source-06",
                  "unexpected source campaign")
        output = {"schema": 1, "summary_sha256": h.SUMMARY_SHA, "ledger_sha256": summary["controller_sha256"],
                  "plan_definition": "next larger planned ID on the same physical owner within the same block; "
                                     "contains no observed poll times or order",
                  "definitions": dict(zip(INTERVALS, (
                      "A: owner forward send_started minus estimated owner ReadIndex start",
                      "B: leader response send_started minus first leader heartbeat send_started",
                      "C: owner index_done minus owner forward send_started minus B; combined remainder",
                  )))}
        manager = gzip.open(args.details, "xt", encoding="utf-8", newline="\n", compresslevel=3) if args.details else nullcontext()
        with manager as details:
            output["modes"] = {mode: replay_mode(root, summary, ledger, mode, details) for mode in h.MODES}
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(output, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

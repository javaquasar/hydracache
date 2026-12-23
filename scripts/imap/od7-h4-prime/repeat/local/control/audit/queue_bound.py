"""Replay the server-only stop without reconstructing individual client IDs."""
import argparse
from bisect import bisect_right
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "audit"))
from local_audit import check, members, raw_rows, read, server_window, verify_ids


DISPATCH = "hc2_dispatch"
POLL = "hc2_reply_grpc_poll"
T12_SHA256 = "78784bde980fcb7e345988564d1a5d0a5ba80851dfe08c842ddfde76cae39b36"


def intervals(events, slot):
    events_by_key = {}
    for entry in events:
        event = entry["event"]
        if event not in (DISPATCH, POLL):
            continue
        generation, correlation = map(int, entry["fields"][:2])
        check(entry["slot"] == slot and generation == 75001 + slot and correlation > 0,
              "server key or slot disagrees")
        paired = events_by_key.setdefault((generation, correlation), {})
        check(event not in paired, "duplicate server boundary")
        paired[event] = entry["server_mono_ns"]
    check(all(set(pair) == {DISPATCH, POLL} and pair[DISPATCH] <= pair[POLL]
              for pair in events_by_key.values()), "missing or inverted server boundary")
    return {key: (pair[DISPATCH], pair[POLL]) for key, pair in events_by_key.items()}


def peak_closed(pairs):
    # Starts sort before ends at equal nanoseconds to upper-bound concurrency.
    active = peak = 0
    for _, delta in sorted((token, direction) for a, b in pairs
                           for token, direction in ((a, -1), (b, 1))):
        active -= delta
        peak = max(peak, active)
    check(active == 0, "unfinished server span")
    return peak


def offset_bounds(client, server, cutoff, tolerance=0):
    check(len(client) == len(server) > 0 and tolerance >= 0, "unequal successful totals")
    starts, replies = (sorted(row[i] for row in client) for i in (0, 1))
    dispatch, poll = (sorted(row[i] for row in server) for i in (0, 1))
    lower = max(b-a for a, b in zip(replies, poll, strict=True)) - tolerance
    upper = min(b-a for a, b in zip(starts, dispatch, strict=True)) + tolerance
    check(lower <= upper, "empty clock-offset bound")
    # Sorted order constrains a possible correspondence. It never pairs individual requests.
    d_min, d_max = [bisect_right(dispatch, cutoff + shift) for shift in (lower, upper)]
    p_min, p_max = [bisect_right(poll, cutoff + shift) for shift in (lower, upper)]
    start, reply = [bisect_right(ts, cutoff) for ts in (starts, replies)]
    check(tolerance or start >= d_max and p_min >= reply, "causal count order violated")
    # Evaluate the joint count at each boundary inside the possible cutoff range.
    # Combining independent extrema of dispatch and poll can overstate that range.
    low, high = cutoff + lower, cutoff + upper
    boundary = {low, high} | {t for t in dispatch+poll if low <= t <= high}
    handler = [bisect_right(dispatch,t)-bisect_right(poll,t) for t in boundary]
    return dict(boundary_tolerance_ns=tolerance, offset_server_minus_client_ns=[lower, upper],
                before_dispatch=[start-d_max, start-d_min],
                dispatch_to_poll=[min(handler), max(handler)],
                after_server_poll=[p_min-reply, p_max-reply])


def reconcile(path):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    check(digest == T12_SHA256, "archive differs from §162 checks.json")
    data, files = members(path)
    receipt = read(data, "receipt.json")
    verdict = read(data, "evidence/verdict.json")
    check(receipt["tag"] == "t12-server-legacy" and receipt["mask"] == "server"
          and receipt["exit_code"] != 0 and verdict["attempted_blocks"] == 7
          and not verdict["passed"], "wrong stopped attempt")
    raw = [data[f"raw/member-{slot}/od7-read-trace.tsv"] for slot in range(3)]
    before, epoch, seen = [0]*3, 0, set()
    for i in range(7):
        block = read(data, f"evidence/block-{i:03}.json")
        window = block["measurement"]
        ops = {op["id"]: op for op in window["phase"]["attempts"]
               if op["issue"] is None and op["primary"]["issue"] is None
               and op["primary"]["reply_ns"] is not None}
        bridges = {}
        if block["marked"] and block["passed"]:
            bridges = verify_ids(window, ops, "server", seen, None)
        elif i == 6:
            check(not block["passed"] and block["marked"] and window.get("request_identities") is None,
                  "expected failed block without a client identity list")
            marks = block["server_marks"]
            for slot in range(3):
                events = [row for row in marks["rows"] if row["slot"] == slot]
                end = marks["receipts"][slot]["total_file_bytes"]
                rows, _ = raw_rows(raw[slot][before[slot]:end], slot)
                keys = intervals(events, slot)
                check(keys == intervals(rows, slot), "raw and native server spans differ")
                check(len(keys) == sum(op["owner_slot"] == slot for op in ops.values()),
                      "unequal server and SDK totals by slot")
                for generation, correlation in keys:
                    check((generation, correlation) not in seen, "invocation was already observed")
                    bridges[len(bridges)] = dict(generation=generation, correlation=correlation)
        epoch, before, raw_events, count, sends = server_window(block, block["marked"], bridges, epoch, before, raw)
    check(before == list(map(len, raw)) and count == len(ops)
          and not sends["unmatched_starts"] and not sends["unmatched_terminals"],
          "raw census or send balance differs")
    failure = window["phase"]["first_failure_id"]
    tail = next(x for x in window["phase"]["attempts"] if x["id"] == failure)
    stop = next(x for x in window["releases"] if x["id"] == failure)
    check(tail["issue"] == {"kind": "in_flight_limit", "limit": 1024} and tail["permit_ns"] is None,
          "expected original limit rejection")
    cutoff = stop["ticket_receive_ns"]
    check(cutoff <= window["window_end_ns"], "stop after issuing ended")
    reaps = {x["id"]: x for x in window["reaps"]}
    releases = {x["id"]: x for x in window["releases"]}
    check(len(reaps) == len(window["reaps"]) == len(ops) and set(reaps) == set(ops)
          and len(releases) == len(window["releases"]) == len(ops)+1, "wrong release/reap census")
    outstanding = [op for ident, op in ops.items()
                   if releases[ident]["sequence"] < stop["sequence"] < reaps[ident]["sequence"]]
    check(len(outstanding) == window["active_at_window_end"] == 1024, "queue census differs")
    stats = []
    for slot in range(3):
        work = [op["primary"] for op in ops.values() if op["owner_slot"] == slot]
        pending = [op["primary"] for op in outstanding if op["owner_slot"] == slot]
        client = [(op["start_ns"], op["reply_ns"]) for op in work]
        before_sdk = sum(op["start_ns"] > cutoff for op in pending)
        after_sdk = sum(op["reply_ns"] <= cutoff for op in pending)
        waiting = len(pending)-before_sdk-after_sdk
        server = list(intervals([row for row in marks["rows"] if row["slot"] == slot], slot).values())
        durations = sorted(b-a for a,b in server)
        peak = peak_closed(server)
        exact = offset_bounds(client, server, cutoff)
        stats.append(dict(slot=slot, successful=len(client), occupied=len(pending),
                          before_sdk=before_sdk, awaiting_sdk_reply=waiting, reaped_after_reply=after_sdk,
                          server_handler_peak_upper=peak, outside_handler_lower=max(0,waiting-peak),
                          dispatch_to_poll_ns={str(p):durations[(p*len(durations)+99)//100-1]
                                              for p in (50,99,100)},
                          conditional_clock_model=exact,
                          clock_bound_sensitivity=[offset_bounds(client, server, cutoff, tolerance)
                                                   for tolerance in (1,1000,10000,100000)]))
    return dict(scope="local_loopback", qualification=False, archive_sha256=digest, archive_files_checked=files,
                attempt=receipt["tag"], block=i, first_refused_id=failure, cutoff_ns=cutoff,
                window_end_ns=window["window_end_ns"], successful=len(ops), occupied=len(outstanding),
                raw_events=raw_events, slots=stats,
                clock_model="Independent process origins at a common monotonic rate and a bijection on each slot. Ordered marginals constrain the offsets and do not assign an ID. The tolerance only relaxes each inequality.",
                lower_bound_assumption="Complete server chains for the population and common slot routing. Closed-interval per-slot maxima upper-bound simultaneous server activity without comparing absolute clock origins.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    result = reconcile(args.archive)
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")
    print(result["attempt"], result["occupied"], sum(row["outside_handler_lower"] for row in result["slots"]))

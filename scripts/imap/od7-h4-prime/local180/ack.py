"""Reconstruct B/Linux tail GET, TLS range and ACK evidence from §161."""

import argparse
from collections import Counter, defaultdict
import gzip
from hashlib import file_digest
from pathlib import Path
import sys

from ack_packets import packet_directions
from ack_replay import ATTEMPTS, arguments, load, paths, private_observer, require, sha, write
from ack_stream import json_rows, streams


GET_COLUMNS = ("block", "id", "arm", "slot", "generation", "correlation", "k",
               "scheduled", "sdk_start", "reply", "done", "scheduled_clock_ns",
               "reply_clock_ns", "submit_ns", "poll_ns", "decode_ns", "native_poll_ns", "native_successor_id",
               "value_sha256", "outcome")
LINK_COLUMNS = ("rank", "block", "id", "historical", "slot", "generation", "correlation", "poll_ns",
                "successor_status", "successor_id", "successor_generation", "successor_correlation",
                "successor_poll_ns", "successor_request", "request", "reply", "decode_ns", "outstanding",
                "outstanding_range", "outstanding_reason", "possible_outstanding_starts",
                "candidate_prior_range_end", "candidate_prior_covering_ack", "previous_reply",
                "prior_frames", "prior_prefix_tx", "prior_covering_ack", "carrier_relation", "status", "reasons")
TAIL_START = 48_661
TAIL_SIZE = 491


def key(row):
    return row["block"], row["id"]


def window_ns(origin, relative):
    return [t + relative for t in origin]


def normalized(data, observed, check):
    evidence = data / "evidence"
    preload_path = evidence / "preload.json"
    check(preload_path)
    value = load(preload_path)["value_sha256"]
    plan = load(evidence / "plan.json")["slots"]
    require(len(plan) == 12_288 and [row["id"] for row in plan] == list(range(len(plan))),
            "fixture plan denominator or ID order differs")
    by_slot = defaultdict(list)
    for row in plan:
        require(row["operation"] == "get" and row["owner"] == row["endpoint"], "unexpected plan operation or route")
        by_slot[row["endpoint"]].append(row["id"])
    planned_k = {left: right - left for ids in by_slot.values() for left, right in zip(ids, ids[1:])}
    run = load(evidence / "run.json")
    require(run["payload_bytes"] == 128 and run["operations_per_block"] == len(plan)
            and run["order"] in {"ABBABAAB", "BAABABBA"}, "unexpected historical workload")
    for index, arm in enumerate(run["order"]):
        marked = arm == "B"
        block = load(evidence / f"block-{index:03}.json")
        native = {}
        if marked:
            path = evidence / f"owners-block-{index:03}-measurement-poll-successors.json"
            check(path)
            native = {row["id"]: row for row in load(path)["rows"]}
            require(len(native) == len(plan), "native poll population differs")
        measurement = block["measurement"]
        rows = {row["id"]: row for row in measurement["phase"]["attempts"]}
        require(block["index"] == index and block["arm"] == arm and block["passed"]
                and block["marked"] == marked and measurement["passed"]
                and measurement["phase"]["planned"] == len(rows) == len(plan)
                and len(measurement["phase"]["attempts"]) == len(rows), "fixture measured population differs")
        clock = measurement["clock"]
        origin = [clock[f"bridge_{side}_ns"] + clock["start_lead_ns"] for side in ("before", "after")]
        for request in plan:
            ident, slot = request["id"], request["endpoint"]
            row, joined = rows[ident], observed[index, ident]
            times = row["primary"]
            scheduled, started, reply, done = row["scheduled_ns"], times["start_ns"], times["reply_ns"], row["done_ns"]
            require(not times["issue"] and not row["issue"] and row["observed_value_sha256"] == value
                    and row["owner_slot"] == row["endpoint_slot"] == joined["endpoint_slot"] == slot
                    and scheduled <= started <= reply <= done and joined["outcome"] == "completed"
                    and joined["fixture_latency_ns"]["schedule_to_reply"] == reply - scheduled
                    and joined["fixture_clock_bounds_ns"]["sdk_reply"] == window_ns(origin, reply),
                    f"failed outcome, value, route or clock for {index}/{ident}")
            poll = native.get(ident, {})
            stages = joined.get("stages_ns") or {}
            generation, correlation = joined.get("generation"), joined.get("correlation")
            if marked:
                require(generation == poll["generation"] == 75_001 + slot
                        and correlation == poll["correlation"] and slot == poll["endpoint"],
                        f"missing or changed measured generation for {index}/{ident}")
            else:
                require(generation is None and not stages, "unmarked GET acquired transport tags")
            yield dict(block=index, id=ident, arm=arm, slot=slot, generation=generation,
                       correlation=correlation, k=planned_k.get(ident), scheduled=scheduled,
                       sdk_start=started, reply=reply, done=done, scheduled_clock_ns=window_ns(origin, scheduled),
                       reply_clock_ns=window_ns(origin, reply), submit_ns=joined.get("submit_ns"),
                       poll_ns=stages.get("client_poll"), decode_ns=stages.get("client_decode"),
                       native_poll_ns=poll.get("poll_ns"), native_successor_id=poll.get("successor_id"),
                       value_sha256=value, outcome=joined["outcome"])


def successors(rows):
    groups = defaultdict(list)
    sessions = {}
    seen = set()
    result = {}
    for row in rows:
        if row["arm"] != "B":
            continue
        conn = row["block"], row["slot"]
        require(row["generation"] is not None, "missing measured generation")
        generation = sessions.setdefault(conn, row["generation"])
        require(generation == row["generation"], "connection generation changed in measured block")
        require(key(row) not in seen and row["poll_ns"] is not None, "lost or duplicate measured poll")
        seen.add(key(row))
        groups[conn + (generation,)].append(row)
    for stream in groups.values():
        stream.sort(key=lambda row: row["poll_ns"])
        counts = Counter(row["poll_ns"] for row in stream)
        for index, row in enumerate(stream):
            after = stream[index + 1] if index + 1 < len(stream) else None
            if counts[row["poll_ns"]] > 1:
                result[key(row)] = ("tied_poll", None)
            elif after and counts[after["poll_ns"]] > 1:
                result[key(row)] = ("tied_next_poll", None)
            else:
                result[key(row)] = ("bound", after) if after else ("terminal", None)
    return result


def rank(rows):
    marked = [row for row in rows if row["arm"] == "B"]
    require(len(marked) == len({key(row) for row in marked}) == TAIL_START + TAIL_SIZE,
            "marked GET denominator differs")
    ranked = sorted(marked, key=lambda row: (latency(row), *key(row)))
    return ranked[TAIL_START:], ranked[TAIL_START - 1]


def latency(row):
    return row["reply"] - row["scheduled"]


def transfer(witness, direction, boundary, check_ack):
    if not witness:
        return None
    bounds = witness.get("ciphertext")
    evidence = {"range": bounds, "status": witness["status"], "reasons": witness.get("reasons", []),
                "final_write_ns": boundary(witness.get("write")), "tx": None, "covering_ack": None}
    if bounds is not None and direction is not None:
        tx = direction.tx(bounds[1])
        ack = direction.covering_ack(bounds[1])
        require((tx or {}).get("terminal_clock_ns") == witness.get("first_tx_covering_ns")
                and (tx or {}).get("prefix_clock_ns") == witness.get("tx_prefix_completed_ns"),
                "packet replay disagrees with TLS TX boundary")
        check_ack(ack, witness.get("first_covering_ack"))
        if tx is not None:
            tx["range_start_ns"] = direction.range_start(*bounds)
        evidence.update(tx=tx, covering_ack=ack)
    return evidence


def check_ack(actual, historical):
    if actual is None or historical is None:
        require(actual is historical, "missing or different first covering ACK")
        return
    require(actual["clock_ns"] == historical["clock_ns"]
            and actual["ack_range"] == [historical["lo"], historical["hi"]]
            and ("carrier_range" not in historical or actual["carrier_range"] == historical["carrier_range"]),
            "first covering TCP ACK differs from historical event")


def ordered(left, right):
    return left is not None and right is not None and left[1] < right[0]


def bracket(stamp):
    return [stamp, stamp] if stamp is not None else None


def carrier_relation(ack, request):
    if not ack:
        return "missing_ack"
    carrier = ack["carrier_range"]
    if carrier is None:
        return "pure_ack"
    if not request or not request.get("ciphertext"):
        return "no_bound_measured_successor"
    start, stop = carrier
    low, high = request["ciphertext"]
    if start >= high or stop <= low:
        return "disjoint_from_successor_request"
    if request["status"] != "resolved":
        return "ambiguous_successor_request_range"
    if start <= low and stop >= high:
        return "contains_successor_request_range"
    if start < high <= stop:
        return "contains_successor_request_terminal_byte"
    return "overlaps_successor_without_terminal_byte"


def evaluate(link):
    if link["successor_status"] == "terminal":
        return "excluded", ["terminal_in_marked_connection_block"]
    if link["successor_status"] != "bound":
        return "unknown", [link["successor_status"]]
    if link["generation"] != link["successor_generation"]:
        return "unknown", ["generation_break"]
    if link["outstanding"] == "no_outstanding_bytes":
        return "excluded", ["no_outstanding_bytes"]
    if link["outstanding"] not in {"previous_reply_data", "standalone_window_update"}:
        return "unknown", [link["outstanding_reason"] or "unresolved_prior_bytes"]
    if link["carrier_relation"] in {"pure_ack", "disjoint_from_successor_request",
                                   "contains_successor_request_terminal_byte", "overlaps_successor_without_terminal_byte"}:
        return "excluded", [link["carrier_relation"]]
    successor = link["successor_request"] or {}
    if successor.get("status") != "resolved":
        return "unknown", successor.get("reasons") or ["unresolved_successor_range"]
    if link["status"] != "resolved":
        return "unknown", link["reasons"] or ["unresolved_reply_range"]
    reply = link["reply"] or {}
    attempt_ack = link["prior_covering_ack"] or {}
    ack = attempt_ack.get("clock_ns")
    successor_wire = successor.get("tx") or {}
    successor_prefix = successor_wire.get("prefix_clock_ns")
    write_ns = reply.get("final_write_ns")
    prior_prefix = (link["prior_prefix_tx"] or {}).get("prefix_clock_ns")
    reply_wire = reply.get("tx") or {}
    reply_start = reply_wire.get("range_start_ns")
    reply_prefix = reply_wire.get("prefix_clock_ns")
    decode = bracket(link["decode_ns"])
    poll = bracket(link["successor_poll_ns"])
    same_packet = (successor_wire.get("prefix_packet_row") is not None
                   and successor_wire["prefix_packet_row"] == attempt_ack.get("packet_row")
                   and successor_prefix == ack)
    failures = []
    ranges = attempt_ack.get("carrier_range"), successor.get("range")
    if not all(ranges) or not ranges[0][0] <= ranges[1][0] < ranges[1][1] <= ranges[0][1]:
        failures.append("no_full_successor_range_in_covering_ack")
    prior = link["outstanding_range"]
    ack_range = attempt_ack.get("ack_range")
    if not prior or not ack_range or not 0 <= prior[0] < prior[1] <= ack_range[1]:
        failures.append("ack_does_not_cover_prior_prefix")
    for earlier, later, problem in (
            (write_ns, ack, "reply_write_before_ack_unproved"),
            (prior_prefix, ack, "prior_prefix_before_ack_unproved"),
            (poll, successor_prefix, "successor_poll_before_prefix_tx_unproved"),
            (ack, reply_start, "ack_before_reply_tx_unproved"),
            (reply_prefix, decode, "reply_prefix_before_decode_unproved")):
        if not ordered(earlier, later):
            failures.append(problem)
    if any(clock is None or not 0 <= clock[1] - clock[0] <= 10_000
           for clock in (ack, prior_prefix, successor_prefix, reply_start, reply_prefix)):
        failures.append("missing_or_wide_tcp_clock")
    if not (ordered(successor_prefix, ack) or same_packet):
        failures.append("successor_prefix_before_or_same_ack_event_unproved")
    return ("unknown", failures) if failures else ("strict", [])


def reply_frame_users(joined):
    users = defaultdict(list)
    for row in joined.values():
        reply = row.get("reply")
        if not reply or "message_frames" not in reply:
            continue
        start, end = reply["message_frames"]
        for number in range(start, end + 1):
            users[reply["sender_pid"], reply["socket"], number].append(list(key(row)))
    return users


def describe_prior(prior, reply, users):
    frames = [{"ordinal": frame["frame"], "type": frame["ty"], "range": [frame["lo"], frame["hi"]],
               "get_ids": users.get((reply["sender_pid"], reply["socket"], frame["frame"]), [])}
              for frame in prior.get("frames", ())]
    reason = prior.get("reason")
    if reason is None and prior["class"] == "unresolved":
        ids = {tuple(ident) for frame in frames for ident in frame["get_ids"]}
        reason = "multiple_prior_get_replies" if len(ids) > 1 else "unresolved_prior_frame_identity"
    return frames, reason


def attested_link(position, row, successor, joined, historical, directions, observer, users):
    status, following = successor
    label = key(row)
    source = joined[label]
    old = historical[label]
    reply = source.get("reply")
    response_pair = observer.delivery.at_pair(reply)
    response_wire = directions.get(response_pair)
    if status == "bound":
        require(old["native_successor_id"] == following["id"] and source["next_poll"] ==
                [following["poll_ns"], list(key(following)), [following["generation"], following["correlation"]]],
                f"independent poll order differs from native or historical order for {label}")
        request = joined[key(following)].get("request")
    else:
        require(not source.get("next_poll"), f"unexpected historical successor for {label}")
        request = None
    request_pair = observer.delivery.at_pair(request)
    if request_pair is not None and response_pair is not None:
        require(request_pair == response_pair[::-1] and request["sender_pid"] == source["generator_pid"],
                f"successor request on different connection for {label}")
    prior = source["outstanding"]
    bounds = prior.get("range")
    end = bounds[1] if bounds and bounds[0] < bounds[1] else None
    ack = response_wire.covering_ack(end) if response_wire and end is not None else None
    check_ack(ack, old["first_covering_prior_ack"])
    relation = carrier_relation(ack, request)
    if end is not None:
        require(relation == old["carrier_relation"], f"raw ACK carrier relation differs for {label}")
    # When the watermark interval crosses the first write, the cap of
    # the candidate prefix is observable even though its start is unknown.
    candidate_end = None
    if prior.get("reason") == "ack_order_indeterminate" and reply and reply.get("write"):
        candidate_end = min(reply["ciphertext"][0], reply["write"][0]["lo"])
    candidate_ack = response_wire.covering_ack(candidate_end) if candidate_end is not None else None
    previous = source.get("previous_reply")
    frames, reason = describe_prior(prior, reply, users)
    current_request = source.get("request")
    return dict(
        rank=position, block=label[0], id=label[1], historical=old["strict_class"],
        slot=row["slot"], generation=row["generation"], correlation=row["correlation"], poll_ns=row["poll_ns"],
        successor_status=status, successor_id=following["id"] if following else None,
        successor_generation=following["generation"] if following else None,
        successor_correlation=following["correlation"] if following else None,
        successor_poll_ns=following["poll_ns"] if following else None,
        successor_request=transfer(request, directions.get(request_pair), observer.delivery.io_boundary, check_ack),
        request=transfer(current_request, directions.get(observer.delivery.at_pair(current_request)),
                         observer.delivery.io_boundary, check_ack),
        reply=transfer(reply, response_wire, observer.delivery.io_boundary, check_ack),
        decode_ns=row["decode_ns"], outstanding=prior["class"], outstanding_range=bounds,
        outstanding_reason=reason, possible_outstanding_starts=prior.get("possible_hi"),
        candidate_prior_range_end=candidate_end, candidate_prior_covering_ack=candidate_ack,
        previous_reply=previous, prior_frames=frames, prior_prefix_tx=response_wire.tx(end) if ack else None,
        prior_covering_ack=ack, carrier_relation=relation,
        status=old["status"], reasons=old["reasons"],
    )


def reconstruct(work, replay_dir, side, out):
    out.mkdir(parents=True)
    try:
        observer = private_observer()
        provenance = load(replay_dir / "inputs.json")
        args = arguments(work, side, provenance["manifest_sha256"])
        _, check = observer.bind_archive(args)
        attempt_dir, data = paths(work, side)
        for stem in ("gets", "ack", "tail-491"):
            member = f"{stem}.jsonl.gz"
            with gzip.open(replay_dir / member, "rb") as fresh, gzip.open(
                    attempt_dir / "observer-replay" / member, "rb") as source:
                require(file_digest(fresh, "sha256").digest() == file_digest(source, "sha256").digest(),
                        f"replay {stem} changed after archival verification")
        receipt_files = ("tcp.tsv", "tcp-raw.tsv", "tcp.json", "tcp-clock.tsv",
                         "tcp-clock-all.tsv", "diag/ports.json", "evidence/plan.json", "evidence/run.json")
        inputs = {name: check(data / name) for name in receipt_files}
        for path in sorted((data / "diag").glob("window-*.json")) + sorted((data / "evidence").glob("block-*.json")) + [
                data / "evidence" / "preload.json", *sorted((data / "evidence").glob("*-poll-successors.json"))]:
            inputs[path.relative_to(data).as_posix()] = check(path)
        sys.path.insert(0, str(Path(observer.HERE).parent / "od7-h56"))
        from verify_clock import verify
        clocks = verify(data)
        require(clocks["complete"] and clocks["five_brackets"], "unverified packet row correspondence")
        write(out / "clock.json", clocks)
        write(out / "inputs.json", {"inputs_sha256": inputs, "verified_replay_inputs_sha256": sha(replay_dir / "inputs.json")})
        observed = observer.load_join(replay_dir / "gets.jsonl.gz")
        identity = {"attempt": args.attempt, "export_sha256": args.export_sha256, "phase": "measurement",
                    "packet_id": "one-based data row in tcp.tsv and tcp-raw.tsv (excluding header)"}
        normalized_rows, get_manifest = streams(out, "gets", GET_COLUMNS, normalized(data, observed, check), identity)
        require(len(normalized_rows) == len(observed) == 98_304, "lost normalized GET")
        rows, cutoff = rank(normalized_rows)
        following = successors(normalized_rows)
        for row in normalized_rows:
            if row["arm"] == "B":
                status, successor = following[key(row)]
                require(status in {"bound", "terminal"} and
                        row["native_successor_id"] == (successor["id"] if successor else None),
                        f"independent poll order differs from native graph for {key(row)}")
        historic_rows = list(json_rows(replay_dir / "tail-491.jsonl.gz"))
        require([key(row) for row in rows] == [key(row) for row in historic_rows], "independent tail order differs")
        historical = {key(row): row for row in historic_rows}
        pairs = {observer.delivery.at_pair(row.get(name)) for row in observed.values() if row["marked"]
                 for name in ("request", "reply")} - {None}
        require(len(pairs) == 6 and {pair[::-1] for pair in pairs} == pairs, "expected three observed TCP connections")
        directions = packet_directions(args.tcp, pairs, observer.h5.ByteCoverage)
        users = reply_frame_users(observed)
        links, link_manifest = streams(out, "tail", LINK_COLUMNS, (
            attested_link(position, row, following[key(row)], observed, historical, directions, observer, users)
            for position, row in enumerate(rows, TAIL_START + 1)
        ), identity)
        categories = Counter()
        reasons = Counter()
        same_event_strict = 0
        with (out / "classification.jsonl").open("x", encoding="utf-8", newline="\n") as result:
            for link in links:
                current, why = evaluate(link)
                categories[current] += 1
                reasons.update(why)
                if current == "strict":
                    same_event_strict += (link["successor_request"]["tx"]["prefix_packet_row"]
                                          == link["prior_covering_ack"]["packet_row"])
                observer.write_row(result, {"block": link["block"], "id": link["id"], "rank": link["rank"],
                                            "historical": link["historical"], "section179": current, "reasons": why})
        boundary_ties = [key(row) for row in normalized_rows
                         if row["arm"] == "B" and latency(row) == latency(cutoff)]
        summary = {
            "section179": dict(categories), "section179_reasons": dict(reasons),
            "section179_strict_with_same_packet": same_event_strict,
            "historical": dict(Counter(row["historical"] for row in links)),
            "marked_gets": len(following), "tail": len(links), "rank_boundary": TAIL_START,
            "boundary_latency_ns": latency(cutoff), "boundary_ids": sorted(boundary_ties),
            "ties_across_cutoff": latency(cutoff) == latency(rows[0]),
            "successor_status": dict(Counter(row[0] for row in following.values())),
            "tail_successor_status": dict(Counter(row["successor_status"] for row in links)),
            "actual_differs_from_planned_tail": sum(historical[key(row)]["next_planned_id"]
                                                   != following[key(row)][1]["id"]
                                                   for row in rows if following[key(row)][1] is not None),
            "gets_bytes": {name: get_manifest[name] for name in ("full_bytes", "compact_bytes")},
            "tail_bytes": {name: link_manifest[name] for name in ("full_bytes", "compact_bytes")},
            "capture_clock": clocks, "qualification": False,
        }
        write(out / "result.json", summary)
        return summary
    except Exception as error:
        write(out / "failure.json", {"error": type(error).__name__, "reason": str(error)})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("replay", type=Path)
    parser.add_argument("side", choices=ATTEMPTS)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    result = reconstruct(args.work.resolve(), args.replay, args.side, args.out)
    print(result["historical"], result["section179"], result["section179_reasons"])


if __name__ == "__main__":
    main()

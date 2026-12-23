#!/usr/bin/env python3
"""Replay process-clock bounds for the marked owner GETs in §154."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
import gzip
import hashlib
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
H4 = Path("target/od7-pipeline-075/h4-ax42")
ATTEMPTS = Path("controller-01/campaign-source-06/attempts")
# SHA-256 from the §154 independent recheck and verified transfer receipts.
FROZEN = {
    "c1": (15, "ea47ea81d3cbdb95a24fea2e92810f166b57029260ba1f8733cddbd032424cc3",
           "e9a862a7f5c172a354c77e601b7704941a171e3c798a623f55a25a01ad5f6029"),
    "tokio": (20, "4bd2cb8fc477cfe60753e7dc93e0da73e755434147e34bc7ff83f6227e1665a8",
              "af3c713035b3adfa14901df698a5009de9524bd38fa2ca5477e86e580d6e025a"),
    "linux": (25, "75133166bd2084fddfd647fb8a5380450196c1d10131f621c5acae515f4df4ce",
              "16c7b73e3b8f426a6dca705e5686ffffd341deeb93e6001610518bf5f38b018b"),
}
BLOCKS = (1, 2, 4, 7)
BLOCK_SIZE = 12_288
LIMITS = (877_000, 888_000)
NEAR = (100_000, 200_000, 350_000)
SERVER_STAGES = {"hc2_dispatch", "hc2_dispatch_done", "hc2_reply_grpc_poll",
                 "h2_get_read_index_context", "hc2_read_quorum"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class Get:
    block: int
    slot: int
    generation: int
    id: int
    correlation: int
    scheduled: int
    sdk: int
    poll: int
    decode: int
    reply: int
    done: int
    dispatch: int
    dispatch_done: int
    reply_poll: int
    read_index: int
    quorum: int

    @property
    def key(self):
        return (self.block, self.id)


def read_verified(path, sha256, size=None):
    data = path.read_bytes()
    require((size is None or len(data) == size) and hashlib.sha256(data).hexdigest() == sha256,
            f"frozen input mismatch: {path}")
    return json.loads(data)


def parse_block(block, number, mode):
    label = f"{mode}, block {number}"
    require((block["index"], block["arm"], block["generator"], block["marked"], block["passed"])
            == (number, "B", mode, True, True), f"{label}: not the passing marked B arm")
    measurement = block["measurement"]
    transport = measurement["transport"]
    server = block["server_marks"]
    require(measurement["passed"] and transport["repeated_stages"] == 0
            and transport["tcp_wire"] is None and not server["errors"]
            and server["scope"] == "process_relative_monotonic_ns"
            and len(server["receipts"]) == 3 and all(r["dropped"] == 0 for r in server["receipts"]),
            f"{label}: incomplete or unexpected clock capture")
    attempts = measurement["phase"]["attempts"]
    client = {r["id"]: r for r in transport["rows"]}
    require(len(attempts) == len(client) == len(transport["rows"]) == BLOCK_SIZE
            and set(client) == set(range(BLOCK_SIZE)), f"{label}: incomplete or duplicate client IDs")
    invocations = defaultdict(dict)
    proofs = {}
    for row in server["rows"]:
        event, slot, fields = row["event"], row["slot"], row["fields"]
        if event == "index_done":
            key = slot, row["context"]
            require(key not in proofs, f"{label}: duplicate index_done {key}")
            proofs[key] = row
        elif event in SERVER_STAGES:
            generation, correlation = map(int, fields[:2])
            indexed = invocations[slot, generation, correlation]
            require(event not in indexed, f"{label}: duplicate {event} {slot}/{generation}/{correlation}")
            indexed[event] = row
    used_proofs = set()
    joined = []
    for i, attempt in enumerate(attempts):
        trace = client[i]
        slot = attempt["endpoint_slot"]
        key = slot, trace["generation"], trace["correlation"]
        require(attempt["id"] == i and slot in range(3) and attempt["owner_slot"] == slot
                and trace["generation"] == 75_001 + slot and trace["correlation"] > 0
                and attempt["issue"] is None and attempt["primary"]["issue"] is None,
                f"{label}, ID {i}: invalid request identity or outcome")
        stages = invocations.pop(key)
        dispatch, dispatch_done, reply_poll, bind, quorum_mark = (
            stages[event]["server_mono_ns"] for event in (
                "hc2_dispatch", "hc2_dispatch_done", "hc2_reply_grpc_poll",
                "h2_get_read_index_context", "hc2_read_quorum"))
        proof_key = slot, stages["h2_get_read_index_context"]["fields"][2]
        require(proof_key not in used_proofs, f"{label}, ID {i}: reused ReadIndex context")
        used_proofs.add(proof_key)
        proof = proofs[proof_key]
        read_index = int(proof["fields"][0])
        quorum = int(stages["hc2_read_quorum"]["fields"][2])
        primary = attempt["primary"]
        scheduled, sdk, submit, poll, decode, returned, reply, done = (
            attempt["scheduled_ns"], primary["start_ns"], trace["invoke_submit_ns"],
            trace["grpc_request_stream_poll_ns"], trace["grpc_decoded_response_ns"],
            trace["invoke_done_ns"], primary["reply_ns"], attempt["done_ns"])
        clocks = (
            [scheduled, sdk, submit, poll, decode, returned, reply, done],
            [dispatch, proof["server_mono_ns"], bind, quorum_mark, dispatch_done, reply_poll],
        )
        require(all(all(type(t) is int and t >= 0 for t in clock) and sorted(clock) == clock
                    for clock in clocks) and 0 <= read_index <= quorum <= dispatch_done - dispatch,
                f"{label}, ID {i}: invalid client/server clock order or ReadIndex duration")
        joined.append(Get(number, slot, trace["generation"], i, trace["correlation"],
                          scheduled, sdk, poll, decode, reply, done, dispatch, dispatch_done,
                          reply_poll, read_index, quorum))
    require(not invocations, f"{label}: unjoined invocation marks on the measured streams")
    return joined


def load_mode(h4_root, mode):
    slot, archive_sha, export_sha = FROZEN[mode]
    attempt = f"get-{mode}-observation-1"
    archive = h4_root / ATTEMPTS / attempt / "archive"
    with (archive / "evidence.tar.gz").open("rb") as f:
        require(hashlib.file_digest(f, "sha256").hexdigest() == archive_sha,
                f"frozen archive mismatch: {attempt}")
    data = archive / "data"
    export = read_verified(data / "export-receipt.json", export_sha)
    require(export["key"] == attempt and export["scope"] == "ax42-source-06",
            f"unexpected export receipt: {attempt}")
    files = export["files"]
    evidence = data / "evidence"

    def read_evidence(name):
        claim = files[f"evidence/{name}"]
        return read_verified(evidence / name, claim["sha256"], claim["bytes"])

    manifest = read_evidence("manifest.json")
    run = read_evidence("run.json")
    require(run["kind"] == "owner_get" and run["stage"] == "observation"
            and run["order"] == "ABBABAAB" and run["operations_per_block"] == BLOCK_SIZE
            and run["arm_b"] == {"generator": mode, "marked": True}
            and [m["connection_generation"] for m in run["members"]] == [75001, 75002, 75003],
            f"unexpected run configuration: {attempt}")
    source = {"campaign_slot": slot, "attempt": attempt, "archive_sha256": archive_sha,
              "export_receipt_sha256": export_sha,
              "evidence_manifest_sha256": files["evidence/manifest.json"]["sha256"],
              "slot_pids": {m["slot"]: m["pid"] for m in run["members"]}, "blocks": {}}
    all_rows = []
    for number in BLOCKS:
        name = f"block-{number:03d}.json"
        sha = files[f"evidence/{name}"]["sha256"]
        require(sha == manifest["files"][name], f"manifest disagreement: {attempt}/{name}")
        source["blocks"][number] = sha
        all_rows.extend(parse_block(read_evidence(name), number, mode))
    require(len({(r.generation, r.correlation) for r in all_rows}) == len(all_rows),
            f"reused session invocation identity: {attempt}")
    return all_rows, source


def offset(rows):
    lower = max(rows, key=lambda row: row.poll - row.dispatch)
    upper = min(rows, key=lambda row: row.decode - row.reply_poll)
    lo, hi = lower.poll - lower.dispatch, upper.decode - upper.reply_poll
    return lo, hi, {
        "lower": lo, "upper": hi, "width": hi - lo,
        "lower_witness": {"id": lower.id, "correlation": lower.correlation,
                          "poll": lower.poll, "dispatch": lower.dispatch},
        "upper_witness": {"id": upper.id, "correlation": upper.correlation,
                          "decode": upper.decode, "reply_poll": upper.reply_poll},
    }


def service_union(rows):
    """Union of half-open dispatch-to-done intervals on one server stream."""
    starts, ends = [], []
    for row in rows:
        if row.dispatch == row.dispatch_done:
            continue
        if ends and ends[-1] == row.dispatch:
            ends[-1] = row.dispatch_done
        else:
            starts.append(row.dispatch)
            ends.append(row.dispatch_done)
    return starts, ends


def next_poll(row, polls, poll_stamps, lo, hi):
    possible = bisect_right(poll_stamps, row.reply_poll + lo)
    definite = bisect_right(poll_stamps, row.reply_poll + hi)
    result = {
        "next_poll_ambiguous_count": definite - possible,
        "next_poll_first_possible_id": polls[possible].id if possible < len(polls) else None,
        "next_poll_no_definite": definite == len(polls),
        "next_poll_no_possible": possible == len(polls),
        "definite_later_polls_through_decode": max(0, bisect_right(poll_stamps, row.decode) - definite),
    }
    if definite < len(polls):
        later = polls[definite]
        result.update(
            next_poll_first_definite_id=later.id,
            decode_minus_next_poll=row.decode - later.poll,
            reply_poll_to_next_poll=[later.poll - row.reply_poll - hi,
                                     later.poll - row.reply_poll - lo],
        )
    return result


def analyze_session(rows):
    dispatch_order = sorted(rows, key=lambda row: row.dispatch)
    polls = sorted(rows, key=lambda row: row.poll)
    poll_stamps = [row.poll for row in polls]
    dispatch_stamps = [row.dispatch for row in dispatch_order]
    end_stamps = [row.dispatch_done for row in dispatch_order]
    lo, hi, calibration = offset(rows)
    valid_serialization = all(a.dispatch_done <= b.dispatch for a, b in zip(dispatch_order, dispatch_order[1:]))
    audit = {
        "offset": calibration, "ids": len(rows),
        "dispatch_adjacent_id_inversions": sum(a.id > b.id for a, b in zip(dispatch_order, dispatch_order[1:])),
        "dispatch_adjacent_poll_inversions": sum(a.poll > b.poll for a, b in zip(dispatch_order, dispatch_order[1:])),
        "dispatch_adjacent_correlation_inversions": sum(
            a.correlation > b.correlation for a, b in zip(dispatch_order, dispatch_order[1:])),
        "poll_timestamp_ties": sum(a == b for a, b in zip(poll_stamps, poll_stamps[1:])),
        "dispatch_timestamp_ties": sum(a == b for a, b in zip(dispatch_stamps, dispatch_stamps[1:])),
        "serialized_dispatch": valid_serialization,
    }
    if lo > hi:
        audit["status"] = "empty_offset_bounds"
        return audit, {}
    if not valid_serialization:
        audit["status"] = "overlapping_dispatch"
        audit["overlap_witness"] = next(
            {"previous_id": a.id, "previous_done": a.dispatch_done,
             "next_id": b.id, "next_dispatch": b.dispatch}
            for a, b in zip(dispatch_order, dispatch_order[1:]) if a.dispatch_done > b.dispatch
        )
        return audit, {}
    audit["status"] = "ok"
    service_starts, service_ends = service_union(dispatch_order)
    results = {}
    for rank, row in enumerate(dispatch_order):
        p, d, s, r = row.poll, row.decode, row.dispatch, row.reply_poll
        pre = [s + lo - p, s + hi - p]
        post = [d - r - hi, d - r - lo]
        service = r - s
        earliest, latest = p - hi, p - lo
        predecessor = dispatch_order[rank - 1] if rank else None
        until_previous_done = [max(0, predecessor.dispatch_done - instant)
                               if predecessor else 0 for instant in (latest, earliest)]
        # Exclude this request using the dispatch index, even at a timestamp tie.
        interval = bisect_right(service_ends, earliest)
        active = [interval < len(service_starts) and s > latest
                  and service_starts[interval] <= earliest and latest < service_ends[interval],
                  earliest < s and interval < len(service_starts) and service_starts[interval] < s
                  and service_starts[interval] <= latest]
        # A known prior poll is a separate observation from server-side readiness.
        already_polled = []
        not_started = []
        for instant in (latest, earliest):
            unfinished = bisect_right(end_stamps, instant, 0, rank)
            waiting = bisect_right(dispatch_stamps, instant, unfinished, rank)
            already_polled.append(sum(other.poll < p for other in dispatch_order[unfinished:rank]))
            not_started.append(sum(other.poll < p for other in dispatch_order[waiting:rank]))
        dominates = post[0] > max(s + hi - p, service, row.sdk - row.scheduled,
                                  p - row.sdk, row.reply - d, row.done - row.reply)
        results[row.key] = {
            "pre_dispatch": pre, "post_reply_poll": post, "service_dispatch_to_reply_poll": service,
            "previous_dispatch_id": predecessor.id if predecessor else None,
            "poll_to_previous_dispatch_done": until_previous_done,
            "other_dispatch_active_at_poll": active,
            "prior_polled_unfinished_at_poll": already_polled,
            "prior_polled_not_started_at_poll": not_started,
            "post_lower_strictly_dominates": dominates,
            **next_poll(row, polls, poll_stamps, lo, hi),
        }
    return audit, results


def quantiles(values):
    values = sorted(values)
    if not values:
        return None
    return {f"p{centile}": values[(centile * len(values) + 99) // 100 - 1]
            for centile in (50, 90, 99, 100)}


def time_bounds(rows, field):
    bounds = [row[field] for row in rows]
    return {"lower": quantiles(x[0] for x in bounds), "upper": quantiles(x[1] for x in bounds)}


def fraction(count, total):
    return count / total if total else None


def threshold_counts(rows):
    endpoints = {}
    for stop in ("reply", "done"):
        for start in ("scheduled", "sdk"):
            spans = [(row[stop] - row[start], row) for row in rows]
            endpoints[f"{start}_to_{stop}"] = {}
            for limit in LIMITS:
                late = [(span, row) for span, row in spans if span > limit]
                after_post = [row for span, row in late if span - row["post_reply_poll"][1] > limit]
                endpoints[f"{start}_to_{stop}"][limit] = {
                    "exceeds": len(late),
                    "exceeds_with_positive_known_wait": sum(
                        row["poll_to_previous_dispatch_done"][0] > 0 for _, row in late),
                    "exceeds_with_possible_wait": sum(
                        row["poll_to_previous_dispatch_done"][1] > 0 for _, row in late),
                    "remaining_after_zero_previous_dispatch_wait_lower_bound": sum(
                        span - row["poll_to_previous_dispatch_done"][1] > limit for span, row in late),
                    "remaining_after_zero_post_reply_poll_lower_bound": len(after_post),
                    "remaining_after_zero_post_with_positive_known_wait": sum(
                        row["poll_to_previous_dispatch_done"][0] > 0 for row in after_post),
                    "remaining_after_zero_read_index": sum(span - row["read_index"] > limit for span, row in late),
                }
    return endpoints


def describe(rows):
    n = len(rows)
    active = [sum(row["other_dispatch_active_at_poll"][k] for row in rows) for k in (0, 1)]
    wait = [sum(row["poll_to_previous_dispatch_done"][k] > 0 for row in rows) for k in (0, 1)]
    # Candidates can be guaranteed later, with an earlier candidate still ambiguous.
    before_decode = [row for row in rows if row.get("decode_minus_next_poll", -1) >= 0]
    first_unambiguous = [row for row in before_decode if row["next_poll_ambiguous_count"] == 0]
    near = {}
    for limit in NEAR:
        definite = [r for r in before_decode if r["decode_minus_next_poll"] <= limit]
        unique = [r for r in first_unambiguous if r["decode_minus_next_poll"] <= limit]
        near[limit] = {
            "definite_later_poll_in_window": len(definite),
            "unambiguous_first_later_poll_in_window": len(unique),
            "unambiguous_first_later_poll_fraction": fraction(len(unique), n),
            "with_multiple_later_polls_through_decode": sum(
                row["definite_later_polls_through_decode"] >= 2 for row in definite),
            "in_shared_decode_group": sum(row[f"shared_decode_group_{limit}"] >= 2 for row in unique),
        }
    return {
        "ids": n,
        "pre_dispatch": time_bounds(rows, "pre_dispatch"),
        "post_reply_poll": time_bounds(rows, "post_reply_poll"),
        "dispatch_to_reply_poll": quantiles(row["service_dispatch_to_reply_poll"] for row in rows),
        "read_index": quantiles(row["read_index"] for row in rows),
        "owner_quorum": quantiles(row["quorum"] for row in rows),
        "post_lower_strictly_dominates": sum(row["post_lower_strictly_dominates"] for row in rows),
        "other_dispatch_active_at_poll_count": active,
        "other_dispatch_active_at_poll_fraction": [fraction(count, n) for count in active],
        "positive_poll_to_previous_dispatch_done_count": wait,
        "positive_poll_to_previous_dispatch_done_fraction": [fraction(count, n) for count in wait],
        "positive_wait_bounds": {
            name: quantiles(row["poll_to_previous_dispatch_done"][k] for row in rows
                            if row["poll_to_previous_dispatch_done"][k] > 0)
            for k, name in enumerate(("lower", "upper"))
        },
        "prior_polled_unfinished_at_poll_max": [
            max((row["prior_polled_unfinished_at_poll"][k] for row in rows), default=0) for k in (0, 1)],
        "prior_polled_not_started_at_poll_max": [
            max((row["prior_polled_not_started_at_poll"][k] for row in rows), default=0) for k in (0, 1)],
        "prior_polled_not_started_at_poll_positive": [
            sum(row["prior_polled_not_started_at_poll"][k] > 0 for row in rows) for k in (0, 1)],
        "last_marked_poll_in_generation": sum(row["last_marked_poll_in_generation"] for row in rows),
        "schedule_reply_p99_tail_ids": sum(row["schedule_reply_p99_tail"] for row in rows),
        "dispatch_to_reply_poll_plus_known_wait_exceeds": {
            limit: sum(row["service_dispatch_to_reply_poll"] + row["poll_to_previous_dispatch_done"][0] > limit
                       for row in rows) for limit in LIMITS},
        "next_poll": {
            "possibly_earlier_candidate": sum(row["next_poll_ambiguous_count"] > 0 for row in rows),
            "no_definite_later_poll": sum(row["next_poll_no_definite"] for row in rows),
            "no_possible_later_poll": sum(row["next_poll_no_possible"] for row in rows),
            "definite_later_poll_before_or_at_decode": len(before_decode),
            "unambiguous_first_later_poll_before_or_at_decode": len(first_unambiguous),
            "decode_minus_first_later_poll": quantiles(row["decode_minus_next_poll"] for row in first_unambiguous),
            "reply_poll_to_first_later_poll": time_bounds(first_unambiguous, "reply_poll_to_next_poll"),
            "within_decode_of_ns": near,
        },
        "thresholds": threshold_counts(rows),
    }


def breakdown(rows):
    return {
        "all": describe(rows),
        "schedule_reply_p99_tail": describe([row for row in rows if row["schedule_reply_p99_tail"]]),
        "post_lower_gt_30ms": describe([row for row in rows if row["post_reply_poll"][0] > 30_000_000]),
        "post_upper_gt_30ms": describe([row for row in rows if row["post_reply_poll"][1] > 30_000_000]),
    }


def analyze_mode(rows, mode, detail_file=None):
    by_session = defaultdict(list)
    for row in rows:
        by_session[row.block, row.slot, row.generation].append(row)
    audits, metrics = {}, {}
    last_observed = set()
    for generation in {row.generation for row in rows}:
        last = max((row for row in rows if row.generation == generation),
                   key=lambda row: (row.block, row.poll))
        last_observed.add(last.key)
    for (number, slot, generation), session in sorted(by_session.items()):
        audit, computed = analyze_session(session)
        audits.setdefault(number, {})[slot] = {"generation": generation, **audit}
        metrics.update(computed)
    # §154 ranks schedule-to-primary.reply across the four marked blocks.
    ordered = sorted(rows, key=lambda row: (row.reply - row.scheduled, row.block, row.id))
    rank = (99 * len(ordered) + 99) // 100
    tail_keys = {row.key for row in ordered[rank:]}
    enriched = [{"mode": mode, **vars(row), **metrics[row.key],
                 "last_marked_poll_in_generation": row.key in last_observed,
                 "schedule_reply_p99_tail": row.key in tail_keys}
                for row in rows if row.key in metrics]
    for limit in NEAR:
        candidates = Counter((row["block"], row.get("next_poll_first_definite_id"))
                             for row in enriched if row["next_poll_ambiguous_count"] == 0
                             and 0 <= row.get("decode_minus_next_poll", -1) <= limit)
        for row in enriched:
            row[f"shared_decode_group_{limit}"] = (
                candidates[row["block"], row["next_poll_first_definite_id"]]
                if row["next_poll_ambiguous_count"] == 0
                and 0 <= row.get("decode_minus_next_poll", -1) <= limit else 0
            )
    by_block_slot = {}
    for number, slot, _ in sorted(by_session):
        population = [row for row in enriched if row["block"] == number and row["slot"] == slot]
        if population:
            by_block_slot.setdefault(number, {})[slot] = breakdown(population)
    complete = len(enriched) == len(rows)
    result = {
        "complete": complete, "offsets_by_block_slot": audits,
        "marked_ids": len(rows), "valid_bounds_ids": len(enriched),
        "p99_allowance": len(rows) - rank,
        "p99_rank": rank, "p99_tied_ids": sum(
            row.reply - row.scheduled == ordered[rank - 1].reply - ordered[rank - 1].scheduled
            for row in rows),
        "by_block_slot": by_block_slot,
        "last_marked_poll_by_generation": [
            {key: row.get(key) for key in ("block", "slot", "generation", "id", "poll", "decode",
                                          "post_reply_poll", "schedule_reply_p99_tail")}
            for row in enriched if row["last_marked_poll_in_generation"]
        ],
    }
    if complete:
        result.update(
            aggregate=breakdown(enriched),
            by_block={number: breakdown([row for row in enriched if row["block"] == number])
                      for number in BLOCKS},
            by_slot={slot: breakdown([row for row in enriched if row["slot"] == slot]) for slot in range(3)},
        )
    if detail_file is not None:
        for row in enriched:
            detail_file.write(json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--h4-root", type=Path, default=ROOT / H4)
    cli.add_argument("--details", type=Path, help="write new per-ID gzip JSONL file")
    args = cli.parse_args(argv)
    output = {"schema": 1, "units": "nanoseconds", "modes": {}, "notes": {
        "clock_assumption": "shared monotonic rate, constant delta per block and server process",
        "bounds_order": ["lower/guaranteed", "upper/possible"],
        "tail": "beyond nearest rank 99 of schedule to primary reply; ties ordered by block then ID",
        "wait": "elapsed poll to previous dispatch_done, clipped at zero; arrival bytes and ready queue unobserved",
        "service": "dispatch to reply stream poll, includes dispatch completion to response stream poll",
        "read_index": "index_done duration on the joined request context; owner_quorum includes outer marks",
        "next_poll": "within the same marked block and connection generation; strict after reply+hi; "
                     "a poll in (reply+lo, reply+hi] may precede the definite candidate",
        "last_marked_poll": "last observed in the marked blocks; later unmarked requests are outside scope",
        "decode_groups": "within the post hoc window, at least two decodes share one unambiguous next poll",
        "dominance": "post lower strictly above pre upper, dispatch to reply poll, schedule to SDK, "
                     "SDK to request poll, decode to primary reply, and primary reply to done",
        "thresholds": "historical cuts; individual removal on fixed trace; remaining counts are lower "
                      "bounds when an upper duration bound is subtracted; p99-style allowance is floor(N/100)",
    }}
    try:
        manager = gzip.open(args.details, "xt", encoding="utf-8", newline="\n", compresslevel=3) if args.details else nullcontext()
        with manager as details:
            for mode in FROZEN:
                rows, source = load_mode(args.h4_root, mode)
                output["modes"][mode] = {"source": source, **analyze_mode(rows, mode, details)}
    except (OSError, ValueError, KeyError, TypeError) as error:
        cli.error(str(error))
    print(json.dumps(output, separators=(",", ":"), sort_keys=True))
    return 0 if all(value["complete"] for value in output["modes"].values()) else 2


if __name__ == "__main__":
    sys.exit(main())

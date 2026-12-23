"""Summarize measured H5 GETs and nearest-rank tails by arm from the joined ledger."""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import gzip
from hashlib import file_digest
import json
from pathlib import Path


METRICS = ("schedule_to_reply", "sdk_to_reply", "schedule_to_done", "sdk_to_done")
CUTS_NS = (877_000, 888_000, 7_000_000)


def delta(early, late):
    return None if early is None or late is None else late - early


def separation(earlier, later):
    if earlier is None or later is None:
        return None
    return [later[0] - earlier[1], later[1] - earlier[0]]


def quantiles(values):
    values = sorted(value for value in values if value is not None)
    if not values:
        return {"count": 0}
    count = len(values)
    return {"count": count, "min": values[0], "p50": values[(count * 50 + 99) // 100 - 1],
            "p99": values[(count * 99 + 99) // 100 - 1], "max": values[-1]}


def io_boundary(windows):
    if not windows:
        return None
    terminal = windows[1]
    return [terminal["began_ns"], terminal["mono_ns"]]


def ack_boundary(ack):
    return ack.get("clock_ns") if ack else None


def describe(row):
    stages = row.get("stages_ns", {})
    ready = stages.get("server_ready")
    current = stages.get("server_dispatch")
    previous = row.get("previous_dispatch") or {}
    prev_done = previous.get("done_ns")
    reply_poll, decoded = stages.get("server_reply_poll"), stages.get("client_decode")
    nxt, prev = row.get("next_poll"), row.get("previous_poll")
    next_ns = nxt[0] if nxt else None
    out = row["outstanding"]
    request, reply = row.get("request", {}), row.get("reply", {})
    request_read = io_boundary(request.get("read"))
    reply_read = io_boundary(reply.get("read"))
    reply_write = io_boundary(reply.get("write"))
    reply_tx = reply.get("first_tx_covering_ns")
    reply_ack = ack_boundary(reply.get("first_covering_ack"))
    prev_poll_id = prev[1][1] if prev else None
    next_poll_id = nxt[1][1] if nxt else None
    if ready is None or current is None:
        ready_class = "unresolved"
    elif current < ready:
        ready_class = "incompatible_order"
    elif prev_done is None:
        ready_class = "no_previous_measured_dispatch"
    elif current < prev_done:
        ready_class = "incompatible_order"
    elif ready < prev_done:
        ready_class = "ready_before_previous_done"
    elif ready > prev_done:
        ready_class = "ready_after_previous_done"
    else:
        ready_class = "same_clock_tick_as_previous_done"
    next_to_decode = delta(next_ns, decoded)
    return {
        "block": row["block"], "id": row["id"], "arm": row["arm"],
        "generation": row.get("generation"), "correlation": row.get("correlation"),
        "owner_slot": row["owner_slot"], "owner_role": row["owner_role"], "partitions": row["partitions"],
        "outcome": row["outcome"], "status": row["status"], "reasons": row["reasons"],
        "fixture_latency_ns": row.get("fixture_latency_ns"),
        "outstanding_class": out["class"], "prior_ack_order": out.get("prior_ack_order"),
        "server_readiness": ready_class, "previous_dispatch_done_ns": prev_done,
        "stages_ns": stages, "ready_to_dispatch_ns": delta(ready, current),
        "ready_to_previous_done_ns": delta(ready, prev_done),
        "reply_poll_to_write_began_ns": delta(reply_poll, reply_write[0] if reply_write else None),
        "reply_poll_to_decode_ns": delta(reply_poll, decoded),
        "reply_terminal_write_ns": reply_write, "request_terminal_read_ns": request_read,
        "reply_terminal_read_ns": reply_read, "reply_terminal_tx_ns": reply_tx,
        "request_covering_ack_ns": ack_boundary(request.get("first_covering_ack")),
        "reply_covering_ack_ns": reply_ack, "prior_covering_ack_ns": ack_boundary(out.get("ack_covering_prior_hi")),
        "reply_write_to_tcp_ns": separation(reply_write, reply_tx),
        "reply_tcp_to_read_ns": separation(reply_tx, reply_read),
        "reply_tcp_to_ack_ns": separation(reply_tx, reply_ack),
        "previous_poll_id": prev_poll_id, "next_poll_id": next_poll_id,
        "previous_planned_id": row["previous_planned_id"], "next_planned_id": row["next_planned_id"],
        "prev_poll_to_poll_ns": delta(prev[0] if prev else None, stages.get("client_poll")),
        "poll_to_next_poll_ns": delta(stages.get("client_poll"), next_ns),
        "next_poll_to_decode_ns": next_to_decode,
        "next_poll_within_200us_before_decode_after_reply_poll": (
            next_to_decode is not None and 0 < next_to_decode <= 200_000
            and reply_poll is not None and next_ns > reply_poll),
    }


def cohort(rows):
    near = [row for row in rows if row["next_poll_within_200us_before_decode_after_reply_poll"]]
    return {
        "rows": len(rows), "outcomes": Counter(row["outcome"] for row in rows),
        "joins": Counter(row["status"] for row in rows),
        "unresolved_reasons": Counter(reason for row in rows for reason in row["reasons"]),
        "owner_roles": Counter(row["owner_role"] for row in rows),
        "owner_slots": Counter(row["owner_slot"] for row in rows),
        "generation": Counter(str(row["generation"]) for row in rows),
        "outstanding": Counter(row["outstanding_class"] for row in rows),
        "prior_ack_order": Counter(row["prior_ack_order"] or "unavailable" for row in rows),
        "server_readiness": Counter(row["server_readiness"] for row in rows),
        "readiness_ns": {"ready_to_dispatch_ns": quantiles(row["ready_to_dispatch_ns"] for row in rows),
                         "ready_to_previous_done_ns": quantiles(row["ready_to_previous_done_ns"] for row in rows)},
        "post_reply_poll_ns": quantiles(row["reply_poll_to_decode_ns"] for row in rows),
        "reply_poll_to_write_began_ns": quantiles(row["reply_poll_to_write_began_ns"] for row in rows),
        "reply_write_to_tcp_ns": interval_quantiles(rows, "reply_write_to_tcp_ns"),
        "reply_tcp_to_read_ns": interval_quantiles(rows, "reply_tcp_to_read_ns"),
        "reply_tcp_to_ack_ns": interval_quantiles(rows, "reply_tcp_to_ack_ns"),
        "actual_poll_gap_ns": quantiles(row["poll_to_next_poll_ns"] for row in rows),
        "next_poll_missing_in_block": sum(row["next_poll_id"] is None for row in rows),
        "no_next_poll_post_reply_poll_ns": quantiles(row["reply_poll_to_decode_ns"] for row in rows
                                                     if row["next_poll_id"] is None),
        "actual_next_poll_matches_plan": sum(row["next_poll_id"] is not None
                                            and row["next_poll_id"] == row["next_planned_id"] for row in rows),
        "next_poll_within_200us_before_decode_after_reply_poll": len(near),
        "near_next_poll_matches_plan": sum(row["next_poll_id"] == row["next_planned_id"] for row in near),
        "near_actual_next_id_steps": Counter(row["next_poll_id"] - row["id"] for row in near),
        "near_planned_next_id_steps": Counter(row["next_planned_id"] - row["id"] for row in near
                                              if row["next_planned_id"] is not None),
    }


def interval_quantiles(rows, field):
    values = [row[field] for row in rows if row[field] is not None]
    return {"lo": quantiles(interval[0] for interval in values),
            "hi": quantiles(interval[1] for interval in values)}


def tail(rows, metric):
    values = [row for row in rows if row["fixture_latency_ns"] is not None]
    values.sort(key=lambda row: (row["fixture_latency_ns"][metric], row["block"], row["id"]))
    rank = (len(values) * 99 + 99) // 100
    return values, rank, values[rank:]


def cuts(rows, metric):
    result = {}
    for threshold in CUTS_NS:
        eligible = [row for row in rows if row["fixture_latency_ns"][metric] > threshold]
        result[threshold] = {"rows": len(eligible),
                             "outstanding": Counter(row["outstanding_class"] for row in eligible),
                             "joins": Counter(row["status"] for row in eligible),
                             "server_readiness": Counter(row["server_readiness"] for row in eligible),
                             "next_poll_near": sum(row["next_poll_within_200us_before_decode_after_reply_poll"] for row in eligible)}
    return result


def summarize(ledger, tail_output, unconfirmed_output):
    arms = defaultdict(list)
    with (gzip.open(ledger, "rt", encoding="utf-8") if ledger.suffix == ".gz" else ledger.open(encoding="utf-8")) as file:
        for line in file:
            row = describe(json.loads(line))
            arms[row["arm"]].append(row)
            if (row["outcome"] != "completed" or row["status"] != "resolved"
                    or row["outstanding_class"] in {"unresolved", "mixed_frames"}):
                unconfirmed_output.write(json.dumps(row, separators=(",", ":")) + "\n")
    if not arms:
        raise ValueError("empty H5 joined ledger")
    report = {}
    for arm, rows in sorted(arms.items()):
        entry = {"population": cohort(rows), "full_population_confirmed": all(row["outcome"] == "completed" for row in rows),
                 "by_role": {role: cohort([row for row in rows if row["owner_role"] == role])
                             for role in sorted({row["owner_role"] for row in rows})},
                 "unconfirmed": [{field: row[field] for field in ("block", "id", "outcome", "status", "reasons")}
                                 for row in rows if row["outcome"] != "completed"], "metrics": {}}
        for metric in METRICS:
            values, rank, ranked_tail = tail(rows, metric)
            cuts_by_threshold = cuts(values, metric)
            entry["metrics"][metric] = {
                "value_count": len(values), "nearest_rank": rank,
                "p99_ns": values[rank - 1]["fixture_latency_ns"][metric] if rank else None,
                "strict_rank_tail": cohort(ranked_tail),
                "post_reply_poll_majority_in_tail": sum(
                    row["reply_poll_to_decode_ns"] is not None
                    and row["reply_poll_to_decode_ns"] * 2 > row["fixture_latency_ns"][metric] for row in ranked_tail),
                "exceeds_ns": {threshold: details["rows"] for threshold, details in cuts_by_threshold.items()},
                "exceedance_cohorts_ns": cuts_by_threshold,
            }
            for row in ranked_tail:
                tail_output.write(json.dumps({"ranked_by": metric, **row}, separators=(",", ":")) + "\n")
        report[arm] = entry
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir()
    with ExitStack() as stack:
        raw = stack.enter_context(gzip.open(args.out / "tail.jsonl.gz", "xt", encoding="utf-8", compresslevel=3))
        missing = stack.enter_context(gzip.open(args.out / "unconfirmed.jsonl.gz", "xt", encoding="utf-8", compresslevel=3))
        with args.ledger.open("rb") as file:
            digest = file_digest(file, "sha256").hexdigest()
        arms = summarize(args.ledger, raw, missing)
    (args.out / "tail-summary.json").write_text(json.dumps({"schema": 1, "ledger_sha256": digest,
        "arms": arms}, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

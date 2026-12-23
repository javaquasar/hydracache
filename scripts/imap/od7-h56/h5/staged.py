"""Replay fixture and application-stage measurements without a TCP timebase."""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import gzip
import json
from pathlib import Path

from analyze import (causal_order, compatible, digest, identity, load, load_fixture, poll_neighbors,
                     previous_dispatches, put_unique, read_process)
from report import CUTS_NS, METRICS, delta, quantiles, tail


STAGES = ("client_poll", "server_ready", "server_dispatch", "server_dispatch_done",
          "server_reply_poll", "client_decode")


def load_stages(diag, evidence, outcome_path):
    outcome = load(outcome_path)
    if outcome.get("native_integrity") != "verified":
        raise ValueError("H4 fixture output has no verified native integrity receipt")
    windows = sorted(diag.glob("window-*-measurement.json"))
    if not windows:
        raise ValueError("no measured H4 window clock evidence")
    clock = load(windows[0]).get("clock_identity")
    if not compatible(clock, clock):
        raise ValueError("missing or invalid H4 window clock identity")
    run, blocks, expected, artifacts = load_fixture(evidence, diag, clock)
    generator, = (p["pid"] for p in run["processes"] if p["role"] == "generator")
    members = {p["slot"]: p["pid"] for p in run["processes"] if p["role"] == "member"}
    pids = {generator, *members.values()}
    submitted = {}
    correlations = {}
    registered_stages = defaultdict(list)
    ready_blocks = {index for index, block in blocks.items() if block["measurement"]}
    for pid in (generator, *sorted(pids - {generator})):
        path = diag / f"h5-{pid}.jsonl"
        artifacts.append(path)
        _, rows, checkpoints = read_process(path, clock)
        if not ready_blocks.issubset(checkpoints):
            raise ValueError(f"PID {pid} is missing measured block checkpoints: {ready_blocks - checkpoints.keys()}")
        for row in rows:
            if row["event"] == "submit":
                key = row["block"], row["id"]
                tag = identity(row)
                if (pid != generator or key not in expected or tag[0] != 75_001 + expected[key]["endpoint_slot"]
                        or not tag[1]):
                    raise ValueError(f"unbound GET submit at PID {pid}: {key}/{tag}")
                put_unique(submitted, key, row, "GET submit ID")
                put_unique(correlations, tag, key, "GET correlation")
        for row in rows:
            if row["event"] == "stage" and row["stage"] in STAGES:
                tag = identity(row)
                key = correlations.get(tag)
                if key is not None:
                    owner_pid = members[expected[key]["endpoint_slot"]]
                    expected_pid = generator if row["stage"].startswith("client") else owner_pid
                    if pid != expected_pid:
                        raise ValueError(f"unexpected PID {pid} for GET stage {key}/{row['stage']}")
                    registered_stages[pid, row["stage"], tag].append(row["mono_ns"])
        del rows
    stages = {}
    for key, times in registered_stages.items():
        if len(times) != 1:
            raise ValueError(f"duplicate application stage: {key}: {times}")
        stages[key] = times[0]
    artifacts.append(outcome_path)
    return outcome, clock, blocks, expected, generator, members, submitted, stages, artifacts


def readiness(ready, previous_done, dispatch):
    ready_to_dispatch = delta(ready, dispatch)
    previous_to_ready = delta(previous_done, ready)
    if ready_to_dispatch is None:
        label = "unresolved"
    elif ready_to_dispatch < 0 or (previous_done is not None and previous_done > dispatch):
        label = "incompatible_order"
    elif previous_done is None:
        label = "without_measured_predecessor"
    elif ready < previous_done:
        label = "ready_before_previous_done"
    elif ready == previous_done:
        label = "same_clock_tick_as_previous_done"
    else:
        label = "ready_after_previous_done"
    if label in {"ready_before_previous_done", "same_clock_tick_as_previous_done", "ready_after_previous_done"}:
        before_previous_done = max(previous_done - ready, 0)
        after_both = dispatch - max(ready, previous_done)
    else:
        before_previous_done = after_both = None
    return {"class": label, "ready_to_dispatch_ns": ready_to_dispatch, "previous_done_to_ready_ns": previous_to_ready,
            "ready_wait_before_previous_done_ns": before_previous_done,
            "dispatch_after_ready_and_previous_done_ns": after_both}


def make_attempt(key, registered, block, submit, stages, generator, member, previous, following, prev_dispatch):
    row = {"block": key[0], "id": key[1], "arm": block["arm"], "generator": block["generator"],
           "marked": block["marked"], **registered}
    tag = identity(submit) if submit else None
    marks = {name: stages.get((generator if name.startswith("client") else member, name, tag))
             for name in STAGES}
    previous_done = prev_dispatch["done_ns"] if prev_dispatch else None
    timing = readiness(marks["server_ready"], previous_done, marks["server_dispatch"])
    submit_ns = submit["mono_ns"] if submit else None
    violations = causal_order([("submit", submit_ns), *marks.items()])
    if bounds := registered["fixture_clock_bounds_ns"]:
        violations.extend(causal_order([
            ("sdk_start_lo", bounds["sdk_start"][0]), ("submit", submit_ns),
            ("client_decode", marks["client_decode"]), ("sdk_reply_hi", bounds["sdk_reply"][1]),
        ]))
    unresolved = [f"missing_{name}" for name, value in marks.items() if value is None]
    if submit is None:
        unresolved.append("missing_submit")
    if violations or timing["class"] == "incompatible_order":
        unresolved.append("incompatible_stage_clocks")
    prev_poll, next_poll = (previous[0] if previous else None), (following[0] if following else None)
    poll = marks["client_poll"]
    next_to_decode = delta(next_poll, marks["client_decode"])
    near_next = (next_to_decode is not None and 0 < next_to_decode <= 200_000
                 and marks["server_reply_poll"] is not None and next_poll > marks["server_reply_poll"])
    row.update(status="unresolved" if unresolved else "stage_joined", reasons=unresolved,
               causal_violations=violations, generation=tag[0] if tag else None, correlation=tag[1] if tag else None,
               member_pid=member, submit_ns=submit_ns, stages_ns=marks, previous_dispatch=prev_dispatch,
               readiness=timing, previous_poll=previous, next_poll=following,
               previous_poll_to_poll_ns=delta(prev_poll, poll), poll_to_next_poll_ns=delta(poll, next_poll),
               next_poll_to_decode_ns=next_to_decode, next_poll_near=near_next,
               reply_poll_to_decode_ns=delta(marks["server_reply_poll"], marks["client_decode"]),
               client_poll_to_ready_ns=delta(poll, marks["server_ready"]))
    return row


def neighboring_ids(rows, side):
    actual_step = Counter()
    planned_step = Counter()
    matched = 0
    no_actual = 0
    for row in rows:
        actual = row[f"{side}_poll"]
        planned = row[f"{side}_planned_id"]
        if actual is None:
            no_actual += 1
        else:
            actual_id = actual[1][1]
            actual_step[actual_id - row["id"]] += 1
            matched += actual_id == planned
        if planned is not None:
            planned_step[planned - row["id"]] += 1
    return {"matching_ids": matched, "no_actual_in_block": no_actual,
            "actual_signed_id_steps": actual_step, "planned_signed_id_steps": planned_step}


def cohort(rows):
    resolved = [row for row in rows if row["status"] == "stage_joined"]
    near = [row for row in resolved if row["next_poll_near"]]
    timing = ("ready_to_dispatch_ns", "previous_done_to_ready_ns", "ready_wait_before_previous_done_ns",
              "dispatch_after_ready_and_previous_done_ns")
    return {"rows": len(rows), "confirmed_fixture_gets": sum(row["outcome"] == "completed" for row in rows),
            "stage_joined": len(resolved), "unresolved_reasons": Counter(reason for row in rows for reason in row["reasons"]),
            "owner_roles": Counter(row["owner_role"] for row in rows),
            "generation": Counter(str(row["generation"]) for row in rows),
            "readiness": Counter(row["readiness"]["class"] for row in resolved),
            "readiness_intervals_ns": {field: quantiles(row["readiness"][field] for row in resolved) for field in timing},
            "client_poll_to_ready_ns": quantiles(row["client_poll_to_ready_ns"] for row in resolved),
            "reply_poll_to_decode_ns": quantiles(row["reply_poll_to_decode_ns"] for row in resolved),
            "previous_poll_to_poll_ns": quantiles(row["previous_poll_to_poll_ns"] for row in resolved),
            "poll_to_next_poll_ns": quantiles(row["poll_to_next_poll_ns"] for row in resolved),
            "previous_by_actual_poll_order": neighboring_ids(resolved, "previous"),
            "next_by_actual_poll_order": neighboring_ids(resolved, "next"),
            "next_poll_within_200us_before_decode_after_reply_poll": len(near),
            "near_next_poll_by_actual_order": neighboring_ids(near, "next")}


def post_share(rows, metric):
    same_id = [(row["fixture_latency_ns"][metric], row["reply_poll_to_decode_ns"]) for row in rows
               if row["status"] == "stage_joined" and row["fixture_latency_ns"][metric] > 0]
    return {"joined": len(same_id), "post_majority": sum(post * 2 > total for total, post in same_id),
            "post_fraction_ppm": quantiles(post * 1_000_000 // total for total, post in same_id),
            "description": "server reply poll to client decode / same-ID fixture latency"}


def summarize_rows(rows, write_tail):
    metrics = {}
    for metric in METRICS:
        ordered, rank, worst = tail(rows, metric)
        cuts = {}
        for threshold in CUTS_NS:
            exceeds = [row for row in ordered if row["fixture_latency_ns"][metric] > threshold]
            cuts[threshold] = {"rows": len(exceeds), "stage_joined": sum(row["status"] == "stage_joined" for row in exceeds),
                               "readiness": Counter(row["readiness"]["class"] for row in exceeds if row["status"] == "stage_joined"),
                               "next_poll_near": sum(row["next_poll_near"] for row in exceeds if row["status"] == "stage_joined"),
                               "post": post_share(exceeds, metric)}
        metrics[metric] = {"value_count": len(ordered), "nearest_rank": rank,
                           "p99_ns": ordered[rank - 1]["fixture_latency_ns"][metric] if rank else None,
                           "population_post": post_share(ordered, metric), "exceeds_ns": cuts,
                           "strict_rank_tail": cohort(worst), "strict_rank_tail_post": post_share(worst, metric)}
        for row in worst:
            write_tail({"ranked_by": metric, **row})
    return {"population": cohort(rows), "all_registered_gets_confirmed_and_joined": all(
        row["outcome"] == "completed" and row["status"] == "stage_joined" for row in rows), "metrics": metrics}


def process(diag, evidence, outcome_path, write_row, write_tail, write_unconfirmed):
    outcome, clock, blocks, expected, generator, members, submitted, stages, artifacts = load_stages(
        diag, evidence, outcome_path)
    neighbors = poll_neighbors(submitted, stages, generator)
    earlier_dispatches = previous_dispatches(submitted, stages, expected, members)
    arms = defaultdict(list)
    for key, registered in sorted(expected.items()):
        block = blocks[key[0]]
        previous, following = neighbors.get(key, (None, None))
        row = make_attempt(key, registered, block, submitted.get(key), stages, generator,
                           members[registered["endpoint_slot"]], previous, following, earlier_dispatches.get(key))
        write_row(row)
        if row["status"] != "stage_joined" or row["outcome"] != "completed":
            write_unconfirmed(row)
        arms[row["arm"]].append(row)
    outputs = {arm: summarize_rows(rows, write_tail) for arm, rows in sorted(arms.items())}
    return {"schema": 1, "measurement_scope": "application_stages_only", "tcp_delivery_attribution": False,
            "attempt_id": outcome["attempt_id"], "native_integrity": outcome["native_integrity"],
            "attempt_status": outcome["status"], "clock_identity": clock, "expected_gets": len(expected),
            "submitted_gets": len(submitted), "blocks": blocks, "arms": outputs,
            "inputs_sha256": {str(path): digest(path) for path in artifacts}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("diag", "evidence", "outcome", "out"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir()
    try:
        with ExitStack() as stack:
            rows, tail_rows, unconfirmed = (stack.enter_context(gzip.open(args.out / file, "xt", encoding="utf-8",
                                                                         compresslevel=3))
                                           for file in ("gets.jsonl.gz", "tail.jsonl.gz", "unconfirmed.jsonl.gz"))

            def writer(stream):
                return lambda row: stream.write(json.dumps(row, separators=(",", ":")) + "\n")

            summary = process(args.diag, args.evidence, args.outcome, writer(rows), writer(tail_rows), writer(unconfirmed))
    except (ValueError, KeyError, OSError) as exc:
        (args.out / "failure.json").write_text(json.dumps({"error": str(exc)}) + "\n", encoding="utf-8")
        raise SystemExit(f"H5 application-stage replay failed: {exc}") from exc
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

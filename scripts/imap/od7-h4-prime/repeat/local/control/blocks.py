"""Reconstruct local GET phases from sealed OD-7 run archives."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile


TAG = re.compile(r"[a-z0-9][a-z0-9-]*")
BLOCK = re.compile(r"evidence/block-([0-9]{3})\.json")
QUICKACK = re.compile(r"evidence/quickack-block-([0-9]{3})-(warmup|measurement)\.json")
BIN_NS = 50_000_000
LIMIT = 1024
PHASES = ("warmup", "measurement")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def unique(rows, key):
    by_id = {row[key]: row for row in rows}
    require(len(by_id) == len(rows), f"duplicate {key}")
    return by_id


def archive(runs, tag):
    require(TAG.fullmatch(tag), "invalid tag")
    receipt = json.loads((runs / (tag + ".json")).read_bytes())
    path = runs / (tag + ".tar.gz")
    with path.open("rb") as file:
        checksum = hashlib.file_digest(file, "sha256").hexdigest()
    require(checksum == receipt["sha256"] and path.stat().st_size == receipt["bytes"],
            "outer archive checksum or length")
    verified, parsed, folded = {}, {}, set()
    with tarfile.open(path, "r|gz") as tar:
        for item in tar:
            name = PurePosixPath(item.name)
            require(item.isfile() and item.size <= 256 * 1024**2
                    and name.parts and name.as_posix() == item.name and not name.is_absolute()
                    and ".." not in name.parts and "\\" not in item.name and ":" not in item.name
                    and item.name.casefold() not in folded, "invalid archive entry")
            folded.add(item.name.casefold())
            with tar.extractfile(item) as file:
                body = file.read()
            require(len(body) == item.size, "truncated archive entry")
            verified[item.name] = hashlib.sha256(body).hexdigest()
            if item.name in ("SHA256SUMS", "receipt.json", "evidence/verdict.json"):
                parsed[item.name] = body if item.name == "SHA256SUMS" else json.loads(body)
            elif BLOCK.fullmatch(item.name) or QUICKACK.fullmatch(item.name):
                parsed[item.name] = json.loads(body)
    declared = {}
    for line in parsed.pop("SHA256SUMS").decode().splitlines():
        digest, name = line.split("  ", 1)
        require(re.fullmatch(r"[a-f0-9]{64}", digest) and name not in declared,
                "invalid internal checksum entry")
        declared[name] = digest
    require(len(verified) == receipt["files"] and verified.pop("SHA256SUMS") and verified == declared,
            "internal checksum or membership")
    inside = parsed.pop("receipt.json")
    require(inside == receipt["receipt"] and inside["tag"] == tag and
            inside["scope"] == "local_loopback" and inside["qualification"] is False,
            "receipt mismatch")
    return checksum, inside, parsed


def rank(rows, field, percentile=99):
    if not rows:
        return None
    ordered = sorted(rows, key=lambda row: (row[field], row["id"]))
    index = (percentile * len(ordered) + 99) // 100
    return ordered[index - 1]


def queue_events(attempts, releases, reaps, window_end, active_native, peak_native):
    """Reconstruct JoinSet occupancy using coordinator sequence and permit evidence."""
    events = []
    for ident, row in attempts.items():
        release = releases[ident]
        permit, reap = row["permit_ns"], reaps.get(ident)
        require((permit is None) == (reap is None), "admission/reap mismatch")
        events.append((release["sequence"], permit if permit is not None else row["released_ns"],
                       "admit" if permit is not None else "refuse", ident))
        if reap is not None:
            events.append((reap["sequence"], reap["reaped_ns"], "reap", ident))
    events.sort()
    require([e[0] for e in events] == list(range(len(events))), "coordinator sequence gap")
    active, depths, depth_points, refusal = set(), {}, [(0, 0)], {}
    highest, previous = 0, 0
    for _, stamp, event, ident in events:
        require(stamp >= previous, "nonmonotonic coordinator")
        previous = stamp
        if event == "admit":
            active.add(ident)
            depths[ident] = len(active)
        elif event == "reap":
            require(ident in active, "reap before permit")
            active.remove(ident)
        elif attempts[ident]["issue"]["kind"] == "in_flight_limit":
            require(len(active) == attempts[ident]["issue"]["limit"] == LIMIT, "queue limit mismatch")
            refusal[ident] = (stamp, sorted(active))
        highest = max(highest, len(active))
        depth_points.append((stamp, len(active)))
    lower = [depth for t, depth in depth_points if t < window_end]
    upper = [depth for t, depth in depth_points if t == window_end]
    candidates = lower[-1:] + upper
    require(not active and highest == peak_native and active_native in candidates,
            "coordinator queue fails reconciliation")
    return depths, depth_points, refusal


def clock_bridge(clock, releases):
    """Bound the *same* origin displacement for the entire phase, without retiming GETs."""
    start = clock["start_mono_ns"]
    left = clock["bridge_before_ns"] + clock["start_lead_ns"] - start
    right = clock["bridge_after_ns"] + clock["start_lead_ns"] - start
    require(left <= 0 <= right and left + right in (0, 1), "invalid clock bracket")
    residuals = []
    for ident, release in releases.items():
        emit, recv = release["producer_release_ns"], release["ticket_receive_ns"]
        require(type(emit) is int and type(recv) is int and min(emit, recv) >= 0 and
                release["producer_release_mono_ns"] == start + emit, "producer clock")
        # elapsed(Instant) has its origin inside the bracketing monotonic reads.
        require(recv + right >= emit, "ticket predates every possible release")
        if recv < emit:
            residuals.append(dict(id=ident, receipt_minus_emit_ns=recv-emit))
    return dict(origin_left_ns=left, origin_right_ns=right, negative_ticket_residuals=residuals)


def operation(row, release, reap, depth, mark):
    primary = row["primary"]
    if row["issue"] is not None or primary["issue"] is not None:
        return None
    times = (row["scheduled_ns"], release["producer_release_ns"], release["ticket_receive_ns"],
             row["released_ns"], row["permit_ns"], row["worker_start_ns"], primary["start_ns"],
             primary["reply_ns"], row["done_ns"], reap["reaped_ns"])
    require(all(type(t) is int for t in times) and times[0] <= times[1] and
            times[0] <= times[2] and times[2:] == tuple(sorted(times[2:])),
            "operation timeline fails reconciliation")
    due, emit, receive, released, permit, worker, start, reply, done, reaped = times
    require(row["owner_slot"] == row["endpoint_slot"] and row["owner_slot"] in (0, 1, 2),
            "owner slot mismatch")
    result = dict(id=row["id"], slot=row["owner_slot"], scheduled_ns=due,
                decision_ns=release["decision_ns"], wake_kind=release["wake_kind"],
                producer_release_ns=emit, ticket_receive_ns=receive, released_ns=released,
                permit_ns=permit, worker_start_ns=worker, start_ns=start, reply_ns=reply, done_ns=done,
                reap_ns=reaped, producer_lag_ns=emit - due, ticket_wait_ns=receive - emit,
                receipt_to_release_ns=released - receive, release_to_permit_ns=permit - released,
                permit_to_worker_ns=worker - permit, worker_to_sdk_ns=start - worker,
                before_sdk_ns=start - due, sdk_ns=reply - start, reply_to_done_ns=done - reply,
                done_to_reap_ns=reaped - done, total_ns=reply - due, depth_after_permit=depth)
    if mark is not None:
        submit, poll, decode, finish = (mark[key] for key in
            ("invoke_submit_ns", "grpc_request_stream_poll_ns", "grpc_decoded_response_ns",
             "invoke_done_ns"))
        require(start <= submit <= poll <= decode <= finish <= reply, "SDK witness outside call")
        result.update(poll_ns=poll, decode_ns=decode, sdk_start_to_poll_ns=poll-start,
                      sdk_poll_to_decode_ns=decode-poll, sdk_decode_to_reply_ns=reply-decode)
    return result


def summarize_rows(rows, include_ids=False):
    if not rows:
        return dict(count=0, p99=None)
    p99 = rank(rows, "total_ns")
    index = (99 * len(rows) + 99) // 100
    tail = sorted(rows, key=lambda r: (r["total_ns"], r["id"]))[index:]
    result = dict(count=len(rows), p99=p99, p99_rank=index, slowest=rank(rows, "total_ns", 100),
                  sdk_p99_ns=rank(rows, "sdk_ns")["sdk_ns"], above_rank_count=len(tail),
                  above_rank_sdk_majority=sum(2*r["sdk_ns"] > r["total_ns"] for r in tail),
                  above_rank_before_sdk_majority=sum(2*r["before_sdk_ns"] > r["total_ns"] for r in tail),
                  above_rank_by_slot=[sum(r["slot"] == slot for r in tail) for slot in range(3)])
    marked = [r for r in tail if "sdk_poll_to_decode_ns" in r]
    if marked:
        result.update(above_rank_sdk_witnesses=len(marked),
                      above_rank_poll_to_decode_majority=sum(
                          2*r["sdk_poll_to_decode_ns"] > r["total_ns"] for r in marked))
    if include_ids:
        result["above_rank_ids"] = [r["id"] for r in tail]
    return result


def activity_bins(attempts, released, reaped, rows, depths, elapsed_ns):
    require(0 <= elapsed_ns <= 240_000_000_000, "unbounded measurement time")
    bins = [dict(begin_ns=i * BIN_NS, released=0, admitted=0, sdk_starts=0, replies=0,
                 reaped=0, active_at_end=0, active_peak=0,
                 successful_admissions_by_slot=[0, 0, 0],
                 successful_reaps_by_slot=[0, 0, 0],
                 replies_by_slot=[0, 0, 0]) for i in range(elapsed_ns // BIN_NS + 1)]
    for ident, row in attempts.items():
        bins[row["released_ns"] // BIN_NS]["released"] += 1
        if row["permit_ns"] is not None:
            bins[row["permit_ns"] // BIN_NS]["admitted"] += 1
    for stamp in reaped:
        bins[stamp // BIN_NS]["reaped"] += 1
    for row in rows:
        bins[row["permit_ns"] // BIN_NS]["successful_admissions_by_slot"][row["slot"]] += 1
        bins[row["reap_ns"] // BIN_NS]["successful_reaps_by_slot"][row["slot"]] += 1
        bins[row["start_ns"] // BIN_NS]["sdk_starts"] += 1
        bucket = bins[row["reply_ns"] // BIN_NS]
        bucket["replies"] += 1
        bucket["replies_by_slot"][row["slot"]] += 1
    active = cursor = 0
    active_by_slot = [0, 0, 0]
    for bucket in bins:
        largest = active
        end = bucket["begin_ns"] + BIN_NS
        while cursor < len(depths) and depths[cursor][0] < end:
            active = depths[cursor][1]
            largest = max(largest, active)
            cursor += 1
        active_by_slot = [a + p - q for a,p,q in zip(active_by_slot,
                          bucket["successful_admissions_by_slot"], bucket["successful_reaps_by_slot"],
                          strict=True)]
        require(all(value >= 0 for value in active_by_slot) and sum(active_by_slot) <= active,
                "per-owner queue exceeds reconciled occupancy")
        bucket.update(active_at_end=active, active_peak=largest,
                      ultimately_successful_active_by_slot_at_end=active_by_slot)
    require(sum(bucket["released"] for bucket in bins) == len(released), "missing release coverage")
    return bins


def max_reply_gap(rows, window_end):
    """Bound the longest period without successful responses during issuance."""
    eligible = sorted((row["reply_ns"], row["id"]) for row in rows if row["reply_ns"] <= window_end)
    points = [(0, None)] + eligible + [(window_end, None)]
    left, right = max(zip(points, points[1:]), key=lambda pair: pair[1][0] - pair[0][0])
    entered = [row for row in rows if left[0] < row["permit_ns"] <= right[0]]
    return dict(begin_ns=left[0], end_ns=right[0], elapsed_ns=right[0]-left[0],
                left_reply_id=left[1], right_reply_id=right[1],
                admissions_by_slot=[sum(row["slot"] == slot for row in entered) for slot in range(3)])


def pending_snapshot(active, stamp, operations):
    stages, ages = Counter(), []
    stages_by_slot = [Counter() for _ in range(3)]
    sdk_by_slot = [Counter() for _ in range(3)]
    slots = [0, 0, 0]
    boundaries = (("before_worker", "worker_start_ns"), ("before_sdk", "start_ns"),
                  ("sdk_pending", "reply_ns"), ("reply_to_done", "done_ns"),
                  ("done_to_reap", "reap_ns"))
    for ident in active:
        row = operations.get(ident)
        if row is None:
            stages["operation_failed_or_incomplete"] += 1
            continue
        slots[row["slot"]] += 1
        stage = next((name for name, key in boundaries if stamp < row[key]), "at_reap_boundary")
        stages[stage] += 1
        stages_by_slot[row["slot"]][stage] += 1
        if stage == "sdk_pending":
            sdk_stage = "missing_witness"
            if "poll_ns" in row:
                if stamp < row["poll_ns"]:
                    sdk_stage = "before_grpc_request_poll"
                elif stamp < row["decode_ns"]:
                    sdk_stage = "grpc_poll_to_response_decode"
                else:
                    sdk_stage = "response_decode_to_sdk_reply"
            sdk_by_slot[row["slot"]][sdk_stage] += 1
        ages.append(stamp - row["permit_ns"])
    return dict(at_ns=stamp, occupants=len(active), occupant_ids=active, active_by_slot=slots,
                stages=dict(stages), stages_by_slot=[dict(v) for v in stages_by_slot],
                sdk_pending_by_slot=[dict(v) for v in sdk_by_slot],
                age_min_ns=min(ages, default=None), age_max_ns=max(ages, default=None))


def stop_details(active, stamp, operations, depths, window_end, elapsed_ns, reaps, native_active):
    crossings = {}
    before_stop = [(t, value) for t, value in depths if t <= stamp]
    for threshold in (32, 64, 128, LIMIT // 4, LIMIT // 2, LIMIT * 3 // 4, LIMIT):
        reached = [t for t, value in before_stop if value >= threshold]
        if not reached:
            continue
        last_below = max(i for i, (_, value) in enumerate(before_stop) if value < threshold)
        crossings[str(threshold)] = dict(first_ns=reached[0],
                                         last_before_stop_ns=reached[-1],
                                         sustained_since_ns=before_stop[last_below + 1][0])
    remaining = [ident for ident in active if reaps[ident]["reaped_ns"] > window_end]
    tied = [ident for ident in active if reaps[ident]["reaped_ns"] == window_end]
    require(len(remaining) <= native_active <= len(remaining)+len(tied),
            "last issue membership disagrees with window boundary")
    if native_active == len(remaining)+len(tied):
        remaining += tied
    snapshot = None
    # Equal timestamps can obscure membership if the native counter splits a group.
    if native_active == len(remaining):
        snapshot = pending_snapshot(sorted(remaining), window_end, operations)
    return dict(pending_snapshot(active, stamp, operations), thresholds=crossings,
                window_end_snapshot=snapshot,
                window_end_ambiguous_reap_ids=tied if snapshot is None else [],
                drain_from_window_end_ns=elapsed_ns-window_end)


def analyze_phase(window):
    phase = window["phase"]
    attempts = unique(phase["attempts"], "id")
    releases = unique(window["releases"], "id")
    reaps = unique(window["reaps"], "id")
    require(attempts.keys() == releases.keys() and reaps.keys() <= releases.keys() and
            sorted(attempts) == list(range(len(attempts))), "missing or reordered ID")
    bridge = clock_bridge(window["clock"], releases)
    elapsed, end = phase["elapsed_ns"], window["window_end_ns"]
    require(0 <= end <= elapsed, "invalid issue window")
    depth, points, refusal = queue_events(attempts, releases, reaps, end,
                                         window["active_at_window_end"], phase["peak_active"])
    transport = window.get("transport")
    marks = unique(transport["rows"], "id") if transport is not None else {}
    require(marks.keys() <= attempts.keys(), "unbound SDK witness")
    rows = {}
    failed = []
    for ident, attempt in attempts.items():
        row = operation(attempt, releases[ident], reaps.get(ident), depth.get(ident), marks.get(ident))
        if row is not None:
            rows[ident] = row
            continue
        issue = attempt["issue"] or attempt["primary"]["issue"]
        record = dict(id=ident, kind=issue["kind"], admitted=attempt["permit_ns"] is not None)
        failed.append(record)
    successes = list(rows.values())
    groups = {str(slot): summarize_rows([r for r in successes if r["slot"] == slot]) for slot in range(3)}
    for item in failed:
        ident = item["id"]
        if ident in refusal:
            stamp, active = refusal[ident]
            queue = stop_details(active, stamp, rows, points, end, elapsed, reaps,
                                 window["active_at_window_end"])
            queue["responses_after_stop_by_slot"] = [
                sum(r["slot"] == slot and r["reply_ns"] > stamp for r in successes)
                for slot in range(3)
            ]
            item.update(limit=attempts[ident]["issue"]["limit"], queue=queue)
    latest_reply = max((r["reply_ns"] for r in successes), default=None)
    timer = window["timer"]
    return dict(planned=phase["planned"], released=len(releases), admitted=len(reaps), reaped=len(reaps),
                clock_start_mono_ns=window["clock"]["start_mono_ns"], clock_bridge=bridge,
                window_end_ns=end, drain_end_ns=elapsed, active_at_window_end=window["active_at_window_end"],
                peak_active=phase["peak_active"], native_passed=window["passed"], failure_id=phase["first_failure_id"],
                failures=failed, producer_terminal=timer["producer_terminal"], successful=len(successes),
                last_reply_ns=latest_reply, reply_gap_during_issuing=max_reply_gap(successes, end),
                groups=groups, all=summarize_rows(successes, include_ids=True),
                bins=activity_bins(attempts, releases, [r["reaped_ns"] for r in reaps.values()],
                                   successes, points, elapsed),
                sdk_witness_rows=len(transport["rows"]) if transport is not None else None,
                client_identity_list=window.get("request_identities") is not None,
                missing_metrics=["runqueue_wait_by_id", "server_dispatch_and_response_timestamps_for_off",
                                 "socket_or_kernel_wait_by_id", "cgroups_or_whole_host_preemption_timeline"])


def validate_value(receipt, group):
    counts = [group["groups"][str(slot)]["count"] for slot in range(3)]
    require([r["slot"] for r in receipt["slots"]] == list(range(3)), "QUICKACK slot order")
    actual, expected = [], []
    for row in receipt["slots"]:
        actual.append({k: row["after"]["value"][k] - v for k,v in row["before"]["value"].items()})
        expected.append(row["expected_values"])
    match = all(row["attempts"] == row["successes"] == count and
                row["skipped"] == row["failures"] == row["unbound"] == 0
                for row, count in zip(actual, counts, strict=True))
    return dict(native_passed=receipt["passed"], planned_by_slot=expected, observed_by_slot=counts,
                value_delta_by_slot=actual, value_matches_observed=match)


def issue_class(issue):
    if issue is None:
        return None
    return {"incomplete poll capture or repeated request stages": "incomplete_poll_capture",
            "QUICKACK did not reconcile with fixed owner GETs and variant": "planned_quickack_mismatch"
            }.get(issue, "other")


def audit_run(runs, tag):
    checksum, receipt, documents = archive(runs, tag)
    verdict = documents.get("evidence/verdict.json")
    blocks = []
    for name in sorted(documents):
        match = BLOCK.fullmatch(name)
        if not match:
            continue
        block = documents[name]
        index = int(match[1])
        require(index == block["index"] == len(blocks), "block index gap")
        phases = {}
        for period in PHASES:
            window = block[period]
            if not isinstance(window, dict) or not window.get("phase"):
                continue
            phases[period] = analyze_phase(window)
            ack = documents.get(f"evidence/quickack-block-{index:03d}-{period}.json")
            if ack is not None:
                phases[period]["quickack"] = validate_value(ack, phases[period])
        blocks.append(dict(index=index, arm=block["arm"], native_passed=block["passed"],
                           native_issue_class=issue_class(block["issue"]),
                           phases=phases))
    if verdict is not None:
        require(len(blocks) == verdict["attempted_blocks"], "block count fails reconciliation")
    return dict(tag=tag, archive_sha256=checksum, order=receipt["order"], mask=receipt["mask"],
                native_exit=receipt.get("native_exit"), exit=receipt["exit_code"],
                blocks=blocks, qualification=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path)
    parser.add_argument("tags", nargs="+")
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    require(len(set(args.tags)) == len(args.tags), "duplicate run tag")
    result = dict(schema_version=1, descriptive_only=True, qualification=False,
                  bin_ns=BIN_NS, queue_limit=LIMIT, runs=[audit_run(args.runs, tag) for tag in args.tags])
    with args.result.open("x", encoding="utf-8", newline="\n") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    print(f"verified {len(result['runs'])} archives and "
          f"{sum(len(run['blocks']) for run in result['runs'])} blocks")


if __name__ == "__main__":
    main()

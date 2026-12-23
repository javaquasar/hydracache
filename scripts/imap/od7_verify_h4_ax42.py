"""Independently replay the AX42 H4 diagnostic and its dependent gates."""

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile
from typing import NamedTuple

# Keep isolated Python usable from a portable copy of the checker.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from od7_verify_fixture import digest, file_bytes, integer, output_json, read_json, require, strict_object, verify_ledger
from od7_verify_h32 import PARTITIONS, fixture_partition, fnv1a64, verify_plan
from od7_verify_h4 import (LIMITS, NOOP_COUNT, PAYLOAD, RATE, SEED, manifest_sources, paced_offset,
                          phase_clock, verify_dispatch_sequence, verify_run)


MAIN_ORDERS = ("ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB")
READ_CLOCKS = ("reply_from_schedule", "reply_from_sdk")
DIAGNOSTIC_LIMITS = (877_000, 888_000)
LINUX_TICKET_CAPACITY = 8
PROTOCOL_SHA256 = "baefed0a50f405a193eeecb21cca4c2dd8d1bfe5153e3ee6307afa917049d771"
SHA256 = re.compile(r"[0-9a-f]{64}")
BUILD_NAMES = {"hydracache-server", "hc2_daemon_process"}
CHECKER_FILES = {"od7_verify_h4_ax42.py", "od7_verify_h4.py", "od7_verify_fixture.py", "od7_verify_h32.py", "od7_verify_h33.py"}
HARNESS_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
HARNESS_TOOLS = {"ip", "tc", "ss", "findmnt", "sudo", "bash", "getconf", "grep", "head"}
AX42_PSCHED = (0x03E8, 0x0040, 0x0F4240)
AX42_NETEM_READBACK_NS = 99_968


class ReadSample(NamedTuple):
    reply_from_schedule: int
    reply_from_sdk: int
    done_from_schedule: int
    done_from_sdk: int


def nearest_rank(samples, quantile, denominator=100):
    """Use integer nearest rank; the raw nanosecond value is the result."""
    if not samples:
        return None
    rank = (len(samples) * quantile + denominator - 1) // denominator
    return sorted(samples)[rank - 1]


def quantiles(samples):
    return {"count": len(samples), "p50_ns": nearest_rank(samples, 50),
            "p99_ns": nearest_rank(samples, 99), "p999_ns": nearest_rank(samples, 999, 1000)}


def registered_order(kind, replicate):
    require(kind in {"noop", "owner_get"} and integer(replicate) and 1 <= replicate <= len(MAIN_ORDERS),
            "invalid workload or replicate")
    order = MAIN_ORDERS[replicate - 1]
    return order[:4] if kind == "noop" else order


def read_scopes(placement):
    members = placement["members"]
    names = [member["node_id"] for member in members]
    leader = placement["leader"]["node_id"]
    require(len(names) == len(set(names)) == 3 and leader in names, "invalid leader and follower identities")
    return {slot: f"follower_slot_{slot}" for slot, name in enumerate(names) if name != leader}


def read_samples(rows, placement):
    scopes = read_scopes(placement)
    result = {"all": [], **{scope: [] for scope in scopes.values()}}
    for row in rows:
        scheduled, done = row["scheduled_ns"], row["done_ns"]
        start, reply = row["primary"]["start_ns"], row["primary"]["reply_ns"]
        require(integer(row["owner_slot"]) and row["owner_slot"] in range(3), "invalid GET owner slot")
        phase_clock([scheduled, start, reply, done], f"GET ID {row['id']}")
        sample = ReadSample(reply - scheduled, reply - start, done - scheduled, done - start)
        result["all"].append(sample)
        scope = scopes.get(row["owner_slot"])
        if scope is not None:
            result[scope].append(sample)
    return result


def threshold_counts(samples, limit_ns, boundary):
    require(integer(limit_ns) and limit_ns > 0 and boundary in {"reply", "done"}, "invalid registered limit")
    count = len(samples)
    scheduled_clock = f"{boundary}_from_schedule"
    sdk_clock = f"{boundary}_from_sdk"
    late = potentially_recoverable = 0
    for row in samples:
        if getattr(row, scheduled_clock) > limit_ns:
            late += 1
            potentially_recoverable += getattr(row, sdk_clock) <= limit_ns
    remaining = late - potentially_recoverable
    allowance = count - (99 * count + 99) // 100
    return {"offered": count, "misses_from_schedule": late,
            "misses_within_limit_from_sdk": potentially_recoverable,
            "remaining_excesses": remaining, "p99_allowed_excesses": allowance,
            "remaining_exceeds_allowance": remaining > allowance if count else None}


def read_breakdown(samples, limits):
    require(all(integer(limit) and limit > 0 for limit in limits) and list(limits) == sorted(set(limits)),
            "registered latency thresholds must be increasing positive integer nanoseconds")
    return {scope: {
        "clocks": {clock: quantiles([getattr(row, clock) for row in rows]) for clock in ReadSample._fields},
        "thresholds": [{"limit_ns": limit, **{boundary: threshold_counts(rows, limit, boundary)
                                               for boundary in ("reply", "done")}}
                       for limit in limits],
    } for scope, rows in samples.items()}


def equivalence(a, b):
    if a is None or b is None:
        outcome = "missing_samples"
    elif a == 0:
        outcome = "zero_reference"
    else:
        outcome = "within_5_percent" if 20 * abs(b - a) <= a else "outside_5_percent"
    return {"a_p99_ns": a, "b_p99_ns": b, "b_minus_a_ns": None if a is None or b is None else b - a,
            "outcome": outcome}


def compare_read_arms(a, b, limits, gate=True):
    require(set(a) == set(b) and "all" in a and len(a) == 3, "incomparable physical GET groups")
    arms = {"A": read_breakdown(a, limits), "B": read_breakdown(b, limits)}
    metrics = {}
    for scope in a:
        metrics[scope] = {}
        for clock in READ_CLOCKS:
            a_summary = arms["A"][scope]["clocks"][clock]
            b_summary = arms["B"][scope]["clocks"][clock]
            require(a_summary["count"] == b_summary["count"], f"{scope}: incomparable arm denominator")
            measure = equivalence(a_summary["p99_ns"], b_summary["p99_ns"])
            metrics[scope][clock] = {"count_per_arm": a_summary["count"], **measure}
    findings = [(scope, clock, check["outcome"]) for scope, clocks in metrics.items()
                for clock, check in clocks.items()
                if check["outcome"] != "within_5_percent" and (gate or check["outcome"] != "outside_5_percent")]
    status = "verified"
    if findings:
        status = "incomparable" if any(outcome != "outside_5_percent" for _, _, outcome in findings) else "not_admitted"
    return {"arms": arms, "p99": metrics, "equivalence_required": gate,
            "status": status, "findings": findings}


def compare_noop_arms(a, b, gate=True):
    require(len(a) == len(b), "incomparable no-op arm denominator")
    a_stats, b_stats = quantiles(a), quantiles(b)
    metric = equivalence(a_stats["p99_ns"], b_stats["p99_ns"])
    outcome = metric["outcome"]
    findings = [outcome] if outcome != "within_5_percent" and (gate or outcome != "outside_5_percent") else []
    status = "verified" if not findings else "not_admitted" if outcome == "outside_5_percent" else "incomparable"
    return {"arms": {"A": a_stats, "B": b_stats}, "p99": metric, "equivalence_required": gate,
            "status": status, "findings": findings}


def verify_shared_get_plan(raw, count):
    plan = read_json(raw)
    require((plan["family"], plan["route"], plan["payload_bytes"], plan["seed"])
            == ("read", "owner", PAYLOAD, SEED), "wrong owner GET plan profile")
    result = verify_plan(raw, count)
    require(result["partitions_used"] == min(count, PARTITIONS), "wrong partition denominator")
    seed = SEED.to_bytes(8, "big")
    order = sorted(range(PARTITIONS), key=lambda part: (fnv1a64(part.to_bytes(4, "big") + seed), part))
    for i, row in enumerate(plan["slots"]):
        require(row["partitions"] == [order[i % PARTITIONS]], f"plan/ID {i}: changed partition order")
    keys, missing = [None] * PARTITIONS, PARTITIONS
    prefix = f"od7-h32-{SEED}-read-owner-{PAYLOAD}-{plan['phase']}"
    for candidate in range(400_000):
        key = f"{prefix}-{candidate}"
        partition = fixture_partition(key)
        if keys[partition] is None:
            keys[partition] = [key]
            missing -= 1
            if missing == 0:
                break
    require(plan["keys"] == keys, "seed-derived GET keys changed")
    placement = plan["placement"]
    require(all(integer(member["generation"]) and member["generation"] > 0
                for member in placement["members"]), "invalid member generation")
    read_scopes(placement)
    require(all(integer(placement["leader"][key]) and placement["leader"][key] > 0 for key in ("term", "epoch")),
            "invalid leader term or epoch")
    return plan, result


def verify_release_clocks(block, generator, label):
    """Verify release decisions on their own clocks and return JoinSet marks."""
    clock = block["clock"]
    start, before, after, lead = (clock[key] for key in (
        "start_mono_ns", "bridge_before_ns", "bridge_after_ns", "start_lead_ns",
    ))
    phase_clock([0, before, after], f"{label}/clock bridge")
    require(integer(lead) and lead == (0 if generator == "c1" else 5_000_000) and integer(start)
            and start == before + (after - before) // 2 + lead, f"{label}: wrong bridge origin")
    rows, releases = block["phase"]["attempts"], block["releases"]
    require(len(rows) == len(releases), f"{label}: release rows do not cover attempts")
    if generator == "linux":
        timer = block["timer"]
        require(integer(timer["ticket_capacity"]) and timer["ticket_capacity"] == LINUX_TICKET_CAPACITY,
                f"{label}: wrong bounded ticket capacity")
        require(timer["producer_terminal"] in ("completed", "receiver_closed", "error", "panic"),
                f"{label}: missing terminal pacing outcome")
    joins, gaps, burst_sizes, wake_lag, release_lag, ticket_lower, ticket_upper = ([] for _ in range(7))
    wake_counts = Counter()
    previous_done = previous_release = previous_ticket = previous_produced = None
    current_burst = 0
    require(generator in {"c1", "tokio", "linux"}, f"{label}: unknown generator")
    for i, (row, release) in enumerate(zip(rows, releases)):
        at = f"{label}/ID {i}"
        require(all(integer(x) and x == i for x in (row["id"], release["id"])),
                f"{at}: missing, duplicate or reordered release ID")
        scheduled, released = row["scheduled_ns"], row["released_ns"]
        decision, wake, kind = (release[key] for key in ("decision_ns", "wake_ns", "wake_kind"))
        phase_clock([scheduled, released], at)
        release_lag.append(released - scheduled)
        wake_counts[kind] += 1
        if i:
            phase_clock([previous_release, released], f"{at}/dispatcher release order")
            gap = released - previous_release
            gaps.append(gap)
            if gap < 100_000:
                current_burst += 1
            else:
                burst_sizes.append(current_burst)
                current_burst = 1
        else:
            current_burst = 1
        if generator == "c1":
            require(kind == "closed" and wake is None, f"{at}: timer in C1")
            require(scheduled == (previous_done if i else 0), f"{at}: wrong C1 settlement schedule")
            phase_clock([scheduled, decision, released], at)
        else:
            require(scheduled == paced_offset(i), f"{at}: wrong exact paced offset")
            require(kind in ("slept", "already_due"), f"{at}: missing paced wake state")
            if kind == "slept":
                require(integer(wake) and scheduled <= wake, f"{at}: wake before the deadline")
                if generator == "tokio":
                    require(wake <= released, f"{at}: wake after the dispatcher release")
                wake_lag.append(wake - scheduled)
            else:
                require(wake is None, f"{at}: already-due ticket has a wake")

        if generator == "linux":
            deadline, decided, woke, produced = (release[key] for key in (
                "deadline_mono_ns", "decision_mono_ns", "wake_mono_ns", "producer_release_mono_ns",
            ))
            require(integer(deadline) and deadline == start + scheduled, f"{at}: wrong Linux absolute deadline")
            phase_clock([0, decided, produced], f"{at}/producer")
            if kind == "slept":
                phase_clock([deadline, woke, produced], f"{at}/absolute wake")
                require(decided < deadline and wake == max(0, woke - start), f"{at}: inconsistent absolute sleep")
            else:
                require(woke is None and decided >= deadline, f"{at}: invalid absolute already-due branch")
            produced_relative = release["producer_release_ns"]
            require(decision == max(0, decided - start) and produced_relative == max(0, produced - start),
                    f"{at}: inconsistent producer clock conversion")
            received = release["ticket_receive_ns"]
            phase_clock([0, received, released], f"{at}/receipt")
            # The bridge brackets the common-clock origin for dispatcher stamps.
            require(produced <= after + lead + received, f"{at}: ticket received before it could be produced")
            ticket_lower.append(max(0, before + lead + received - produced))
            ticket_upper.append(after + lead + received - produced)
            if i:
                phase_clock([previous_produced, produced], f"{at}/producer order")
                phase_clock([previous_ticket, received], f"{at}/ticket order")
            previous_ticket, previous_produced = received, produced
            joins.append({**release, "decision_ns": received})
        else:
            require(all(release.get(key) is None for key in (
                "producer_release_ns", "ticket_receive_ns", "deadline_mono_ns", "decision_mono_ns",
                "wake_mono_ns", "producer_release_mono_ns",
            )), f"{at}: unexpected Linux ticket evidence")
            if kind == "slept":
                require(integer(decision) and (decision < scheduled or decision == scheduled == 0) and decision <= wake,
                        f"{at}: inconsistent Tokio decision clock")
            elif kind == "already_due":
                phase_clock([scheduled, decision, released], at)
            joins.append(release)
        previous_done, previous_release = row["done_ns"], released
    if current_burst:
        burst_sizes.append(current_burst)
    return joins, {"successive_release_intervals": quantiles(gaps), "slept_wake_lag": quantiles(wake_lag),
                   "scheduled_to_release": quantiles(release_lag), "wake_kinds": dict(sorted(wake_counts.items())),
                   "linux_ticket_delivery_bounds": {"lower": quantiles(ticket_lower), "upper": quantiles(ticket_upper)}
                   if generator == "linux" else None,
                   "release_intervals_under_100us": sum(gap < 100_000 for gap in gaps),
                   "bursts_under_100us": {"bursts": len(burst_sizes), "max_ids": max(burst_sizes, default=0),
                                          "multi_id_bursts": sum(size > 1 for size in burst_sizes)}}


def operation_issue(row, label):
    require(row["restore"] is None and all(row.get(key) is None for key in (
        "mutation_method", "mutation_key_sha256", "key_return_ns", "batch_items",
    )), f"{label}: mutation inside a measured block")
    failures = [issue for issue in (row["issue"], row["primary"]["issue"]) if issue is not None]
    require(len(failures) <= 1, f"{label}: contradictory terminal issues")
    if not failures:
        return None
    issue, = failures
    require(isinstance(issue["kind"], str) and issue["kind"], f"{label}: invalid operation issue")
    return issue


def verify_failed_dispatch(rows, releases, reaps, window_end, elapsed, limit, peak, at_boundary, first, issues, label):
    admitted = {i for i, row in enumerate(rows) if row["permit_ns"] is not None}
    require(set(reap["id"] for reap in reaps) == admitted and len(reaps) == len(admitted),
            f"{label}: failed block lost admitted reaps")
    events = []
    for action, observations in (("release", releases), ("reap", reaps)):
        previous = -1
        for event in observations:
            sequence, operation_id = event["sequence"], event["id"]
            require(integer(operation_id) and operation_id < len(rows) and integer(sequence) and sequence > previous,
                    f"{label}: reordered or invalid {action} journal")
            events.append((sequence, action, operation_id, event))
            previous = sequence
    active = set()
    previous_stamp = maximum = 0
    first_observed = None
    boundary_candidates = set()
    for expected, (sequence, action, i, event) in enumerate(sorted(events, key=lambda event: event[0])):
        require(sequence == expected, f"{label}: missing dispatch event sequence {expected}")
        row = rows[i]
        if action == "release":
            require(first_observed is None, f"{label}: issued after first terminal failure")
            phase_clock([previous_stamp, event["decision_ns"], row["released_ns"], window_end], f"{label}/release {i}")
            if i in admitted:
                require(len(active) < limit, f"{label}: in-flight limit exceeded")
                phase_clock([row["released_ns"], row["permit_ns"], window_end], f"{label}/permit {i}")
                active.add(i)
                maximum = max(maximum, len(active))
                previous_stamp = row["permit_ns"]
            else:
                require(len(active) == limit and issues[i] == {"kind": "in_flight_limit", "limit": limit},
                        f"{label}: unadmitted ID {i} has no matching capacity refusal")
                first_observed = i
                previous_stamp = row["released_ns"]
                boundary_candidates.add(len(active))
        else:
            require(i in active, f"{label}: reap has no matching admitted worker")
            stamp = event["reaped_ns"]
            phase_clock([max(previous_stamp, row["done_ns"] or 0), stamp, elapsed], f"{label}/reap {i}")
            if previous_stamp <= window_end <= stamp:
                boundary_candidates.add(len(active))
            active.remove(i)
            if first_observed is None and issues[i] is not None:
                first_observed = i
            previous_stamp = stamp
    if previous_stamp <= window_end:
        boundary_candidates.add(0)
    require(not active and maximum == peak and at_boundary in boundary_candidates,
            f"{label}: inconsistent failed-block drain or active counts")
    require(first_observed == first, f"{label}: first failure ID does not match dispatcher order")


def verify_block_ledger(block, generator, count, label, plan=None):
    trace, intervals = verify_release_clocks(block, generator, label)
    phase = block["phase"]
    rows = phase["attempts"]
    require(integer(phase["planned"]) and phase["planned"] == count and len(rows) <= count,
            f"{label}: wrong planned denominator")
    elapsed, window_end = phase["elapsed_ns"], block["window_end_ns"]
    phase_clock([0, window_end, elapsed], f"{label}/finish")
    limit = LIMITS["c1" if generator == "c1" else "paced"]
    peak, at_boundary = phase["peak_active"], block["active_at_window_end"]
    require(integer(peak) and peak <= limit and integer(at_boundary) and at_boundary <= peak,
            f"{label}: invalid admission high water mark")
    issues, classifications = [], Counter()
    between = {key: [] for key in ("release_to_permit", "permit_to_worker", "worker_to_done", "worker_to_key_ready",
                                    "key_ready_to_sdk_start", "sdk_start_to_reply", "reply_to_done")}
    completed_in_window = completed_in_drain = 0
    expect_value = digest(SEED.to_bytes(8, "big") + bytes(PAYLOAD - 8))
    for row in rows:
        at = f"{label}/ID {row['id']}"
        issue = operation_issue(row, at)
        issues.append(issue)
        permit, worker, ready, done = (row[key] for key in ("permit_ns", "worker_start_ns", "key_ready_ns", "done_ns"))
        sdk_start, reply = row["primary"]["start_ns"], row["primary"]["reply_ns"]
        if plan is None:
            require(row["primary"] == {"start_ns": None, "reply_ns": None, "issue": None} and
                    all(row.get(key) is None for key in ("owner_slot", "endpoint_slot", "key_ready_ns", "observed_value_sha256")),
                    f"{at}: no-op contains SDK or key evidence")
        elif permit is not None and (worker is not None or issue is None):
            expected = plan["slots"][row["id"]]
            require(row["owner_slot"] == expected["owner"] and row["endpoint_slot"] == expected["endpoint"],
                    f"{at}: wrong owner or endpoint")
        if issue is None:
            needed = [permit, worker, done] if plan is None else [permit, worker, ready, sdk_start, reply, done]
            phase_clock([row["released_ns"], *needed, elapsed], at)
            completed_in_window += done <= window_end
            completed_in_drain += done > window_end
            between["release_to_permit"].append(permit - row["released_ns"])
            between["permit_to_worker"].append(worker - permit)
            between["worker_to_done"].append(done - worker)
            if plan is not None:
                require(row["observed_value_sha256"] == expect_value, f"{at}: wrong read value hash")
                between["worker_to_key_ready"].append(ready - worker)
                between["key_ready_to_sdk_start"].append(sdk_start - ready)
                between["sdk_start_to_reply"].append(reply - sdk_start)
                between["reply_to_done"].append(done - reply)
        else:
            chain = [permit, worker, ready, sdk_start, reply, done]
            phase_clock([row["released_ns"], *(stamp for stamp in chain if stamp is not None), elapsed], at)
            require(permit is not None or all(stamp is None for stamp in chain), f"{at}: work after refused admission")
            classifications[issue.get("code", issue["kind"])] += 1
    first = phase["first_failure_id"]
    reaps = block["reaps"]
    stop = block.get("stop_reason")
    require(stop is None or stop in {"external_disk_stop", "absolute_timer_ended_before_release"},
            f"{label}: unknown external stop")
    require(stop != "absolute_timer_ended_before_release" or generator == "linux",
            f"{label}: absolute-only stop on a different generator")
    if first is None and stop is None:
        require(not classifications and len(rows) == count, f"{label}: missing IDs or first failure")
        exact_peak, exact_at_boundary = verify_dispatch_sequence(rows, trace, reaps, window_end, elapsed, limit, label)
        require((peak, at_boundary) == (exact_peak, exact_at_boundary), f"{label}: dispatcher totals disagree")
        if plan is not None:
            mode = {"kind": "closed"} if generator == "c1" else {"kind": "paced", "rate": RATE}
            verify_ledger(plan, phase, mode, limit, label)
        if generator == "linux":
            require(block["timer"]["producer_terminal"] == "completed", f"{label}: producer did not finish releasing")
    else:
        if first is not None:
            require(integer(first) and first < len(rows) and issues[first] is not None, f"{label}: missing first failure row")
        if stop is not None:
            require(len(rows) < count, f"{label}: unapplied external stop on a full release sequence")
        verify_failed_dispatch(rows, trace, reaps, window_end, elapsed, limit, peak, at_boundary, first, issues, label)
    return {"status": "verified" if first is None and stop is None else "not_admitted", "first_failure_id": first,
            "external_stop": stop,
            "planned": count, "released": len(rows), "unissued": count - len(rows),
            "issued": sum(row["permit_ns"] is not None for row in rows), "reaped": len(reaps),
            "completed_in_window": completed_in_window, "completed_in_drain": completed_in_drain,
            "terminal_failures": sum(classifications.values()), "issues_by_code": dict(sorted(classifications.items())),
            "window_ns": window_end, "drain_ns": elapsed - window_end, "peak_admitted": peak,
            "active_at_window_end": at_boundary,
            "completion_intervals": {stage: quantiles(values) for stage, values in between.items()}, **intervals}


def resource_counter(receipt, label):
    require(set(receipt) == {"Ok"}, f"{label}: process CPU counters unavailable")
    result = receipt["Ok"]
    require(set(result) == {"start_ticks", "user_ticks", "system_ticks"} and
            all(integer(value) for value in result.values()), f"{label}: invalid CPU counters")
    return result


def thread_switches(sample, label):
    threads = sample["threads"]
    if threads is None or set(threads) == {"Err"}:
        return None
    require(set(threads) == {"Ok"}, f"{label}: invalid thread observation result")
    by_identity, seen = {}, set()
    for row in threads["Ok"]:
        tid = row["tid"]
        require(integer(tid) and tid > 0 and tid not in seen, f"{label}: invalid or duplicate TID")
        seen.add(tid)
        phase_clock([sample["read_end_mono_ns"], row["read_begin_mono_ns"], row["read_end_mono_ns"]],
                    f"{label}/TID {tid}")
        entries = [row[key] for key in ("counters", "voluntary", "involuntary")]
        require(all(set(entry) in ({"Ok"}, {"Err"}) for entry in entries), f"{label}: invalid thread counter result")
        if all("Ok" in entry for entry in entries):
            state = resource_counter(entries[0], f"{label}/TID {tid}")
            switches = [entry["Ok"] for entry in entries[1:]]
            require(all(integer(value) for value in switches), f"{label}: invalid context switch counters")
            by_identity[tid, state["start_ticks"]] = switches
    return by_identity, len(seen) - len(by_identity)


def cpu_phase(start, finish, hz, duration_ns, count, label):
    require(start["process"] == finish["process"], f"{label}: process identity changed")
    before = resource_counter(start["usage"], label)
    after = resource_counter(finish["usage"], label)
    require(before["start_ticks"] == after["start_ticks"], f"{label}: process incarnation changed")
    earliest = finish["read_begin_mono_ns"] - start["read_end_mono_ns"]
    latest = finish["read_end_mono_ns"] - start["read_begin_mono_ns"]
    require(latest >= 0 and earliest <= latest, f"{label}: reversed CPU snapshot intervals")
    overlap = earliest < 0
    user = after["user_ticks"] - before["user_ticks"]
    system = after["system_ticks"] - before["system_ticks"]
    require(overlap or min(user, system) >= 0, f"{label}: process CPU counters moved backwards")
    first_threads = thread_switches(start, label)
    last_threads = thread_switches(finish, label)
    switches = None
    if first_threads is not None and last_threads is not None and not overlap:
        first_rows, missing_first = first_threads
        last_rows, missing_last = last_threads
        matched = first_rows.keys() & last_rows.keys()
        voluntary = involuntary = 0
        for key in matched:
            a, b = [last - first for first, last in zip(first_rows[key], last_rows[key])]
            require(min(a, b) >= 0, f"{label}: context switches moved backwards for TID {key[0]}")
            voluntary += a
            involuntary += b
        switches = {"voluntary": voluntary, "involuntary": involuntary, "matched_threads": len(matched),
                    "unmatched_before": len(first_rows) - len(matched), "unmatched_after": len(last_rows) - len(matched),
                    "unreadable_before": missing_first, "unreadable_after": missing_last}
    quantum = 10**9 / hz
    censored = duration_ns is None or duration_ns < quantum or earliest <= 0
    return {"process": start["process"], "process_start_ticks": before["start_ticks"],
            "user_ticks": user if not overlap else None, "system_ticks": system if not overlap else None,
            "cpu_clock_ticks_per_sec": hz,
            "tick_quantum_ns": quantum, "count": count, "phase_duration_ns": duration_ns,
            "snapshot_interval_bounds_ns": [max(0, earliest), latest], "snapshot_intervals_overlap": overlap,
            "user_cpu_seconds": user / hz if not overlap else None,
            "system_cpu_seconds": system / hz if not overlap else None,
            "cpu_ns_per_completion": (user + system) * quantum / count if count and not censored else None,
            "cpu_censored": censored, "context_switches": switches}


def verify_block_cpu(resources, processes, hz, durations, counts, label):
    keys = ("before", "window_end", "after")
    require(integer(hz) and hz > 0, f"{label}: missing CLK_TCK")
    for key in keys:
        snapshot = resources[key]
        require([row["process"] for row in snapshot] == processes, f"{label}: wrong {key} process roster")
        for row in snapshot:
            phase_clock([0, row["read_begin_mono_ns"], row["read_end_mono_ns"]], f"{label}/{key}")
    pairs = {"combined": ("before", "after"), "window": ("before", "window_end"),
             "drain": ("window_end", "after")}
    result = {}
    for phase, duration in durations.items():
        start, finish = pairs[phase]
        result[phase] = [cpu_phase(first, last, hz, duration, counts[phase], f"{label}/{phase}")
                         for first, last in zip(resources[start], resources[finish])]
    return result


def verify_transport(phase, marked, successful, session_ids, label):
    transport = phase["transport"]
    if not marked:
        require(transport is None, f"{label}: transport marks in an unmarked phase")
        return None
    require(transport["tcp_wire"] is None, f"{label}: unobserved TCP wire was asserted")
    repeated = transport["repeated_stages"]
    require(integer(repeated), f"{label}: invalid transport loss count")
    rows = phase["phase"]["attempts"]
    observed, polling = set(), []
    partial = 0
    for event in transport["rows"]:
        i, generation, correlation = (event[key] for key in ("id", "generation", "correlation"))
        require(integer(i) and i < len(rows) and i not in observed, f"{label}: invalid or repeated transport ID")
        observed.add(i)
        row = rows[i]
        require(integer(generation) and integer(row["endpoint_slot"]) and generation == 75_001 + row["endpoint_slot"] and
                integer(correlation) and correlation > 0 and (generation, correlation) not in session_ids,
                f"{label}/ID {i}: invalid or reused request correlation")
        session_ids.add((generation, correlation))
        primary = row["primary"]
        submit, poll, decoded, returned = (event[key] for key in (
            "invoke_submit_ns", "grpc_request_stream_poll_ns", "grpc_decoded_response_ns", "invoke_done_ns",
        ))
        require(integer(submit) and integer(primary["start_ns"]), f"{label}/ID {i}: missing SDK submission clock")
        chain = [primary["start_ns"], submit, poll, decoded, returned, primary["reply_ns"]]
        phase_clock([stamp for stamp in chain if stamp is not None], f"{label}/ID {i}/transport")
        if any(stamp is None for stamp in chain):
            partial += 1
        elif row["done_ns"] is not None:
            polling.append(ReadSample(primary["reply_ns"] - row["scheduled_ns"], primary["reply_ns"] - poll,
                                      row["done_ns"] - row["scheduled_ns"], row["done_ns"] - poll))
    full = len(polling) == len(rows) and repeated == 0 and not partial and bool(rows)
    require(not successful or full, f"{label}: incomplete or repeated transport stages on a passing marked block")
    thresholds = []
    for limit in DIAGNOSTIC_LIMITS:
        row = {"limit_ns": limit}
        for boundary in ("reply", "done"):
            stats = threshold_counts(polling, limit, boundary)
            stats["misses_within_limit_from_grpc_poll"] = stats.pop("misses_within_limit_from_sdk")
            row[boundary] = stats
        thresholds.append(row)
    return {"scope": "observed SDK request stream poll", "planned": phase["phase"]["planned"],
            "observed_ids": len(observed), "complete_poll_joins": len(polling), "partial_joins": partial,
            "repeated_stages": repeated, "complete": full, "tcp_wire": None, "thresholds": thresholds}


def verify_server_marks(raw, measurement, marked, epochs, label):
    if not marked:
        require(raw is None, f"{label}: server marks on an unmarked block")
        return None
    if raw is None or measurement is None:
        return {"complete": False, "joined": 0, "expected": None, "error": "server or client marks are absent"}
    require(raw["scope"] == "process_relative_monotonic_ns" and integer(raw["epoch"]) and raw["epoch"] > 0 and
            raw["epoch"] not in epochs, f"{label}: invalid or reused server marker epoch")
    epochs.add(raw["epoch"])
    invokes, proofs = {}, {}
    invocation_events = {"hc2_dispatch", "hc2_dispatch_done", "hc2_reply_grpc_poll", "h2_get_read_index_context",
                         "hc2_read_quorum"}
    read_events = {"index_done", "owner_read", "index_unavailable", "index_timeout"}
    for row in raw["rows"]:
        slot, stamp, event, context, fields = (row[key] for key in ("slot", "server_mono_ns", "event", "context", "fields"))
        require(integer(slot) and slot < 3 and integer(stamp) and re.fullmatch(r"[0-9a-f]{32}", context) is not None and
                all(re.fullmatch(r"[A-Za-z0-9_-]*", field) is not None for field in fields),
                f"{label}: invalid server marker fields")
        if event in invocation_events:
            require(len(fields) >= 2 and all(re.fullmatch(r"[0-9]+", value) for value in fields[:2]),
                    f"{label}: missing server invocation identity")
            key = slot, int(fields[0]), int(fields[1])
            indexed = invokes.setdefault(key, {})
        elif event in read_events:
            indexed = proofs.setdefault((slot, context), {})
        else:
            require(event in {"send_started", "send_finished", "send_cancelled"}, f"{label}: unknown server marker kind")
            continue
        require(event not in indexed, f"{label}: duplicate server marker {event}")
        indexed[event] = row
    ids, joined, unfinished = set(), [], 0
    stages = ("total", "routing", "quorum", "lane", "prefix", "lookup")
    for trace in measurement["transport"]["rows"]:
        generation, correlation = trace["generation"], trace["correlation"]
        slot = generation - 75_001
        request = invokes.get((slot, generation, correlation), {})
        bind = request.get("h2_get_read_index_context")
        dispatch = request.get("hc2_dispatch")
        if bind is None or dispatch is None:
            unfinished += 1
            continue
        require(len(bind["fields"]) == 3 and re.fullmatch(r"[0-9a-f]{32}", bind["fields"][2]) is not None,
                f"{label}: invalid ReadIndex context binding")
        key = slot, bind["fields"][2]
        require(key not in ids, f"{label}: ReadIndex context shared by different GET IDs")
        ids.add(key)
        proof = proofs.get(key, {})
        read = proof.get("owner_read")
        if "index_done" not in proof or read is None or read["fields"][0] != "true":
            unfinished += 1
            continue
        require("index_unavailable" not in proof and "index_timeout" not in proof,
                f"{label}: successful ReadIndex context also has a terminal failure")
        expected = [dispatch, proof["index_done"], bind, read]
        expected.extend(request[event] for event in ("hc2_dispatch_done", "hc2_reply_grpc_poll") if event in request)
        phase_clock([row["server_mono_ns"] for row in expected], f"{label}/joined server clock")
        fields = read["fields"][1:]
        require(len(fields) == len(stages) and all(re.fullmatch(r"[0-9]+", value) for value in fields),
                f"{label}: invalid server service stage durations")
        values = tuple(map(int, fields))
        require(sum(values[1:]) <= values[0], f"{label}: overlapping server service durations")
        joined.append(values)
    expected = len(measurement["phase"]["attempts"])
    return {"complete": bool(expected) and len(joined) == expected and not unfinished and not raw["errors"],
            "joined": len(joined), "expected": expected, "missing_joins": unfinished,
            "scope": raw["scope"], "collector_errors": raw["errors"],
            "durations": {stage: quantiles([row[i] for row in joined]) for i, stage in enumerate(stages)}}


def server_mark_boundary(block, last_epoch, before, require_receipts, is_get, label):
    raw, off = block["server_marks"], block.get("server_off")
    if not is_get:
        require(raw is None and off is None, f"{label}: server sensor on a no-op")
        return last_epoch, before, None
    if block["marked"]:
        require(off is None, f"{label}: off-only receipt on a marked block")
        if raw is None:
            return last_epoch, before, None
        require(raw["epoch"] == last_epoch + 2, f"{label}: bad marker enable/disable epoch")
        if not require_receipts and "receipts" not in raw:
            return raw["epoch"], before, None
        observed = Counter(row["slot"] for row in raw["rows"])
        require(len(raw["receipts"]) == 3, f"{label}: missing marked server receipt")
        sizes = []
        for i, row in enumerate(raw["receipts"]):
            require(row is not None and all(integer(row[key]) for key in ("written", "dropped", "total_file_bytes")) and
                    row["dropped"] == 0 and row["written"] >= observed[i] and row["total_file_bytes"] >= before[i]
                    and (not row["written"] or row["total_file_bytes"] > before[i]),
                    f"{label}: dropped or contradictory marker receipt on member {i}")
            sizes.append(row["total_file_bytes"])
        return raw["epoch"], sizes, {"written": [row["written"] for row in raw["receipts"]], "total_file_bytes": sizes}

    require(raw is None, f"{label}: active server marker evidence while observation is off")
    require(off is not None, f"{label}: missing server off-only boundary receipt")
    if set(off) == {"Err"}:
        require(isinstance(off["Err"], str) and off["Err"], f"{label}: invalid off-only failure receipt")
        return last_epoch, before, {"error": off["Err"]}
    require(set(off) == {"Ok"}, f"{label}: invalid off-only boundary")
    data = off["Ok"]
    require(data["epoch"] == last_epoch + 1 and data["unchanged"] is True and
            data["expected_total_file_bytes"] == before and len(data["receipts"]) == 3,
            f"{label}: server off-only receipt does not match the previous boundary")
    require(all(row == {"written": 0, "dropped": 0, "total_file_bytes": size} and
                all(integer(value) for value in row.values()) for row, size in zip(data["receipts"], before)),
            f"{label}: server marker output changed with observation disabled")
    return data["epoch"], before, {"written": [0, 0, 0], "total_file_bytes": before}


def placement_result(block, plan, label):
    if plan is None:
        require(all(block[key] == {"before": None, "after": None} for key in ("placement", "write_counters")) and
                block["readiness"] == {"before": None, "at_window": None, "after": None},
                f"{label}: cluster evidence on a no-op")
        require(block["placement_stable"] is True and block["write_counters_unchanged"] is True,
                f"{label}: unexpected no-op cluster flags")
        return [], None, None
    findings = []
    placement = plan["placement"]
    positions = [block["placement"][period] for period in ("before", "after")]
    stable = all(position.get("Ok") == placement for position in positions)
    require(block["placement_stable"] is stable, f"{label}: placement summary disagrees with raw observations")
    if not stable:
        findings.append("placement or leader changed")
    counters = [block["write_counters"][period].get("Ok") for period in ("before", "after")]
    for snapshot in counters:
        if snapshot is not None:
            require(len(snapshot) == 3 and all(set(row) == {"ack_count", "ack_failed"} and
                    all(integer(value) for value in row.values()) for row in snapshot),
                    f"{label}: invalid write counter observation")
    unchanged = counters[0] is not None and counters[0] == counters[1]
    require(block["write_counters_unchanged"] is unchanged, f"{label}: write counter summary disagrees")
    if not unchanged:
        findings.append("write counters changed or unavailable")
    valid_ready = {}
    for period in ("before", "at_window", "after"):
        snapshot = block["readiness"][period].get("Ok")
        if snapshot is None:
            findings.append(f"readiness observation missing {period}")
            valid_ready[period] = None
            continue
        require([row["slot"] for row in snapshot] == [0, 1, 2], f"{label}: invalid readiness roster")
        last = 0
        for row in snapshot:
            phase_clock([last, row["requested_mono_ns"], row["received_mono_ns"], row["consensus_requested_mono_ns"],
                         row["consensus_received_mono_ns"]], f"{label}/readiness {period}")
            last = row["consensus_received_mono_ns"]
            consensus = row["consensus"]
            leader = placement["leader"]
            if not (row["status"] == 200 and row["imap"]["ready"] is True and row["imap"]["reason"] == "ready"
                    and row["imap"]["epoch"] == leader["epoch"] and consensus == snapshot[0]["consensus"]
                    and (consensus["leader"], consensus["term"], consensus["epoch"]) ==
                    (leader["node_id"], leader["term"], leader["epoch"]) and consensus["quorum_ok"] is True
                    and consensus["source"] == "live"
                    and consensus["members"] == consensus["voters"] == 3
                    and len(set(consensus["member_ids"])) == len(set(consensus["voter_ids"])) == 3
                    and set(consensus["member_ids"]) == {item["node_id"] for item in placement["members"]}
                    and all(integer(voter) and voter > 0 for voter in consensus["voter_ids"])):
                findings.append(f"member slot {row['slot']} not ready {period}")
        valid_ready[period] = snapshot
    return findings, counters, valid_ready


def timer_lifecycle(raw, generator, isolated, label, *, prepared=False):
    timer = raw["timer"]
    if generator != "linux":
        require(timer is None, f"{label}: absolute timer on a different generator")
        return None
    outcome, thread = timer["producer_terminal"], timer["thread"]
    if thread is None:
        require(outcome in {"error", "panic"}, f"{label}: missing mature timer thread evidence")
        return {"producer_terminal": outcome, "error": timer["error"], "thread": None}
    require(outcome in {"completed", "receiver_closed"} and timer["error"] is None and
            integer(thread["tid"]) and thread["tid"] > 0, f"{label}: inconsistent timer terminal state")
    affinity = thread["affinity"]
    require(affinity and affinity == sorted(set(affinity)) and all(integer(cpu) for cpu in affinity) and
            (not isolated or affinity == [4]), f"{label}: wrong timer thread CPU affinity")
    entered, stopped = thread["entered_mono_ns"], thread["stopped_mono_ns"]
    bridge = raw["clock"]["bridge_after_ns"]
    if prepared:
        # External schema 2 checks the waiting timer TID before capturing the clock.
        # stopped marks producer completion. A later /proc observation covers the drain.
        require(isolated, f"{label}: prepared timer outside isolated measurement")
        phase_clock([entered, raw["clock"]["bridge_before_ns"], bridge, stopped], f"{label}/prepared timer")
        for ticket in raw["releases"]:
            phase_clock([bridge, ticket["decision_mono_ns"]], f"{label}/early timer decision")
    else:
        phase_clock([bridge, entered, stopped], f"{label}/timer lifetime")
    for row in raw["releases"]:
        phase_clock([entered, row["decision_mono_ns"], row["producer_release_mono_ns"], stopped], f"{label}/timer ticket")
    before, after = thread["status_before"], thread["status_after"]
    switches = None
    for sample in (before, after):
        require(sample is None or (len(sample) == 2 and all(integer(value) for value in sample)),
                f"{label}: invalid timer switch counters")
    if before is not None and after is not None:
        voluntary, involuntary = [last - first for first, last in zip(before, after)]
        require(min(voluntary, involuntary) >= 0, f"{label}: timer switch counters moved backwards")
        switches = {"voluntary": voluntary, "involuntary": involuntary}
    return {"producer_terminal": outcome, "tid": thread["tid"], "affinity": affinity,
            "lifetime_ns": stopped - entered, "context_switches": switches}


def measured_phase(raw, generator, count, plan, run, marked, session_ids, label):
    actual_plan = {**plan, "slots": plan["slots"][:count]} if plan is not None else None
    result = verify_block_ledger(raw, generator, count, label, actual_plan)
    transport = verify_transport(raw, marked, raw["passed"] is True, session_ids, label)
    drained = result["completed_in_drain"]
    in_window = result["completed_in_window"]
    end = raw["phase"]["elapsed_ns"]
    clock = raw["clock"]
    origin_lower = clock["bridge_before_ns"] + clock["start_lead_ns"]
    for row in raw["resources"]["before"]:
        require(row["read_end_mono_ns"] <= clock["bridge_before_ns"], f"{label}: pre-phase CPU sample started late")
    for seam, time in (("window_end", result["window_ns"]), ("after", end)):
        for row in raw["resources"][seam]:
            require(row["read_begin_mono_ns"] >= origin_lower + time, f"{label}: {seam} CPU snapshot too early")
    cpu = verify_block_cpu(raw["resources"], run["processes"], run["clk_tck"],
                           {"combined": end, "window": result["window_ns"], "drain": result["drain_ns"]},
                           {"combined": in_window + drained, "window": in_window, "drain": drained}, label)
    passed = result["status"] == "verified" and (transport is None or transport["complete"])
    require(raw["passed"] is passed, f"{label}: phase verdict disagrees with raw evidence")
    result.update(passed=passed, transport=transport, cpu=cpu,
                  timer=timer_lifecycle(raw, generator, run["network_kind"] == "private_netns", label,
                                        prepared=run.get("schema_version") == 2 and run["network_kind"] == "private_netns"),
                  cpu_accounting_boundary="bracketed proc samples at the recorded issuance boundary")
    return result


def verify_members(run, plan, label, check_listeners=True):
    expected = [("generator", None)] + ([("member", i) for i in range(3)] if plan is not None else [])
    processes = run["processes"]
    require([(process["role"], process["slot"]) for process in processes] == expected,
            f"{label}: wrong process roster")
    pids = [process["pid"] for process in processes]
    require(all(integer(pid) and pid > 0 for pid in pids) and len(set(pids)) == len(pids),
            f"{label}: invalid or reused process identity")
    if plan is None:
        require(run["members"] is None and run["replication_factor"] is None, f"{label}: fake no-op member")
        return
    require(run["replication_factor"] == 2 and len(run["members"]) == 3, f"{label}: wrong fixture topology")
    members = plan["placement"]["members"]
    for slot, member in enumerate(run["members"]):
        require(member["slot"] == slot and member["pid"] == pids[slot + 1] and member["node_id"] == members[slot]["node_id"]
                and member["connection_generation"] == 75_001 + slot and member["loopback"] is True,
                f"{label}/member {slot}: observed member identity differs")
        if check_listeners:
            require(member["listeners"] == {"member_slot": slot, "native_client_slot": 3 + slot,
                                           "admin_slot": 6 + slot, "hc2_slot": 9 + slot},
                    f"{label}/member {slot}: listener slots differ")


def grid_attestations(raw, label):
    require(raw["schema_version"] == 1 and raw["method"] == "executed_async_grid_drive" and raw["accepted"] is True and
            integer(raw["harness_pid"]) and raw["harness_pid"] > 0, f"{label}: invalid grid-drive attestation envelope")
    selected, observed = [], []
    for i, row in enumerate(raw["members"]):
        require(integer(row["slot"]) and row["slot"] == i and integer(row["pid"]) and row["pid"] > 0 and
                all(set(row[key]) == {"Ok"} for key in ("witness", "tasks", "selected")),
                f"{label}: incomplete live grid observation for slot {i}")
        witness = row["witness"]["Ok"]
        witnessed_at, sampled = witness["observed_monotonic_ns"], row["sampled_mono_ns"]
        require(witness["schema_version"] == 1 and witness["event"] == "grid_drive_completed" and
                witness["pid"] == row["pid"] and integer(witness["tid"]) and witness["tid"] > 1 and
                integer(witness["start_ticks"]) and witness["start_ticks"] > 0 and witness["comm"] == "hydracache-grid",
                f"{label}: invalid daemon grid-drive witness")
        phase_clock([1, witnessed_at, sampled], f"{label}/slot {i}/witness")
        tasks = row["tasks"]["Ok"]
        tids = [task["tid"] for task in tasks]
        require(tids == sorted(set(tids)) and all(integer(tid) and tid > 0 for tid in tids),
                f"{label}: duplicate or noncanonical live TID roster")
        exact = [task for task in tasks if task["tid"] == witness["tid"]]
        require(len(exact) == 1 and exact[0]["comm"] == {"Ok": witness["comm"]} and
                exact[0]["start_ticks"] == {"Ok": witness["start_ticks"]},
                f"{label}: attested grid thread does not match the live incarnation")
        identity = {"slot": i, "pid": row["pid"], "grid_tid": witness["tid"], "grid_start_ticks": witness["start_ticks"],
                    "grid_attested_mono_ns": witnessed_at}
        require(row["selected"]["Ok"] == identity, f"{label}: selected grid thread differs from the execution witness")
        observed.append(sampled)
        selected.append(identity)
    require(len(selected) == len({row["grid_tid"] for row in selected}) == len({row["pid"] for row in selected}) == 3,
            f"{label}: expected three distinct attested fixture threads")
    return {"harness_pid": raw["harness_pid"], "members": selected, "sampled_mono_ns": observed}


def placement_roster(get, run, label, attestations=None, closing=True):
    if run["network_kind"] == "local_loopback":
        require(get("placement-admission.json") is None and get("placement-after.json") is None,
                f"{label}: expected local calibration without AX42 CPU placement receipt")
        return None
    requests = []
    filenames = ("placement-admission.json", "placement-after.json") if closing else ("placement-admission.json",)
    for name in filenames:
        receipt = get(name)
        request = receipt["request"]
        raw_request = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        require(receipt["accepted"] is True and receipt["request_sha256"] == digest(raw_request) and
                request["schema_version"] == 1 and request["harness_pid"] == run["processes"][0]["pid"],
                f"{label}: grid CPU handshake does not match the harness")
        expected = [(i, member["pid"]) for i, member in enumerate(run["members"])]
        rows = request["members"]
        tids = [row["grid_tid"] for row in rows]
        require([(row["slot"], row["pid"]) for row in rows] == expected and len(set(tids)) == 3 and
                all(integer(tid) and tid > 0 for tid in tids), f"{label}: grid threads do not match member processes")
        require(attestations is not None and request["harness_pid"] == attestations["harness_pid"] and
                rows == attestations["members"], f"{label}: controller request selects different grid witnesses")
        requests.append({"request_sha256": receipt["request_sha256"], "request": request})
    require(not closing or requests[0] == requests[1], f"{label}: addressed grid workers changed within the pair")
    return requests[0]


def verify_sampled_grid_threads(phase, attestation, isolated, label):
    samples = {"before": [], "after": []}
    for boundary in ("before", "after"):
        rows = phase["resources"][boundary]
        for member in attestation["members"]:
            slot, tid = member["slot"], member["grid_tid"]
            snapshot = rows[slot + 1]
            require(snapshot["process"]["pid"] == member["pid"] and snapshot["process"]["slot"] == slot and
                    set(snapshot["threads"]) == {"Ok"}, f"{label}: process snapshot lost the attested member")
            tasks = [task for task in snapshot["threads"]["Ok"] if task["tid"] == tid]
            require(len(tasks) == 1 and tasks[0]["name"] == {"Ok": "hydracache-grid"},
                    f"{label}: CPU sample is missing the attested grid thread incarnation")
            mark = tasks[0]
            counters = resource_counter(mark["counters"], label)
            require(counters["start_ticks"] == member["grid_start_ticks"],
                    f"{label}: CPU sample changed the attested grid thread incarnation")
            if isolated:
                require(mark["affinity"] == {"Ok": str(slot + 1)}, f"{label}: grid CPU changed within the measured pair")
            samples[boundary].append((counters, mark))
    result = []
    for member, (initial, before), (closing, after) in zip(attestation["members"], samples["before"], samples["after"]):
        phase_clock([before["read_end_mono_ns"], after["read_begin_mono_ns"]], f"{label}/grid CPU snapshots")
        user, system = [closing[field] - initial[field] for field in ("user_ticks", "system_ticks")]
        require(min(user, system) >= 0, f"{label}: selected grid TID CPU counter moved backwards")
        result.append({**member, "assigned_cpu": member["slot"] + 1 if isolated else None,
                       "user_ticks": user, "system_ticks": system, "cpu_ticks_observed": user + system > 0,
                       "affinity_before": before["affinity"], "affinity_after": after["affinity"],
                       "last_processor_before": before.get("processor"), "last_processor_after": after.get("processor"),
                       "scope": "attested TID counters bracket measured work"})
    return result


def tcp_info_rows(raw, ports, pids, label):
    receipt = raw.get("Ok", raw)
    phase_clock([0, receipt["read_begin_mono_ns"], receipt["read_end_mono_ns"]], label)
    srtts = {}
    for row in receipt["rows"]:
        source, target = row["source_slot"], row["target_slot"]
        require(integer(source) and integer(target) and source < 3 and target < 3 and source != target,
                f"{label}: expected two different member slots")
        require((row["source_pid"], row["target_pid"], row["target_port"]) == (pids[source], pids[target], ports[target]) and
                integer(row["source_port"]) and 0 < row["source_port"] < 65_536,
                f"{label}: TCP_INFO is not from the intended member connection")
        support = row["reciprocal"]
        require((support["pid"], support["local_port"], support["peer_port"]) ==
                (pids[target], ports[target], row["source_port"]), f"{label}: reciprocal tuple disagrees")
        key = source, target, row["source_port"], row["target_port"]
        require(key not in srtts, f"{label}: duplicated TCP_INFO member tuple")
        srtt, variance = row["srtt_us"], row["rttvar_us"]
        require(type(srtt) in (float, int) and math.isfinite(srtt) and srtt > 0 and
                type(variance) in (float, int) and math.isfinite(variance) and variance >= 0,
                f"{label}: invalid kernel RTT observation")
        srtts[key] = srtt
    require(bool(srtts), f"{label}: no member TCP_INFO observations")
    return receipt, srtts


def psched_tick_ns(raw, label):
    fields = raw.split()
    require(len(fields) == 4 and all(re.fullmatch(r"[0-9a-fA-F]{8}", word) is not None for word in fields),
            f"{label}: invalid raw psched profile")
    t2us, us2t, clock_resolution = (int(word, 16) for word in fields[:3])
    require((t2us, us2t, clock_resolution) == AX42_PSCHED, f"{label}: unregistered psched profile")
    tick, excess = divmod(1_000_000_000 * us2t, t2us * clock_resolution)
    require(tick == 64 and excess == 0, f"{label}: psched tick differs from the measured AX42 profile")
    return tick


def netem_readback(snapshot, label, tick=None):
    qdiscs = snapshot["qdisc"]
    if "qdisc_json_text" in snapshot:
        raw = snapshot["qdisc_json_text"]
        require(read_json(raw) == qdiscs, f"{label}: native and structured qdisc JSON disagree")
        qdiscs = json.loads(raw, parse_float=Decimal, object_pairs_hook=strict_object)
    root = [row for row in qdiscs if row["kind"] == "prio" and row.get("handle") == "1:"]
    shaped = [row for row in qdiscs if row["kind"] == "netem" and row.get("handle") == "40:"]
    require(len(qdiscs) == 2 and len(root) == len(shaped) == 1 and shaped[0]["parent"] == "1:4" and
            root[0]["root"] is True and root[0]["options"]["bands"] == 4, f"{label}: wrong netem discipline")
    settings = shaped[0]["options"]["delay"]
    require(set(settings) == {"delay", "jitter", "correlation"} and
            all(type(value) in (Decimal, float, int) and math.isfinite(value) for value in settings.values()) and
            settings["jitter"] == settings["correlation"] == 0, f"{label}: unexpected netem jitter or correlation")
    expected = AX42_NETEM_READBACK_NS if tick is None else 100_000 // tick * tick
    actual_ns = Decimal(str(settings["delay"])) * 10**9
    require(actual_ns == expected, f"{label}: numeric netem readback {actual_ns} ns differs from {expected} ns")
    text = re.findall(r"^qdisc netem 40:\s+([^\n]+)$", snapshot["qdisc_text"], re.MULTILINE)
    require(len(text) == 1 and re.search(r"\bdelay\s+99us\s*$", text[0]) is not None,
            f"{label}: netem text does not show the expected 99us display")
    return {"reported_ns": int(actual_ns), "text_delay": "99us", "jitter": 0, "correlation": 0,
            "psched_tick_ns": tick}


def verify_netem_filters(snapshot, ports, label):
    expected = {(port << 16, 0xffff0000) for port in ports} | {(port, 0x0000ffff) for port in ports}
    textual = [line.strip() for line in snapshot["filter_text"].splitlines() if line.strip().startswith("match ")]
    require(len(textual) == len(expected) and set(textual) == {f"match {key:08x}/{mask:08x} at 20" for key, mask in expected},
            f"{label}: netem filter text port or direction differs")
    matching = []
    for row in snapshot["filters"]:
        require(row["protocol"] == "ip" and row["kind"] == "u32", f"{label}: unregistered netem filter type")
        options = row.get("options", {})
        match = options.get("match")
        if match is None:
            require("flowid" not in options, f"{label}: netem filter redirects without checking a port")
            continue
        require(options["flowid"] == "1:4" and match["off"] == 20 and match["offmask"] == "" and
                all(re.fullmatch(r"[0-9a-f]{1,8}", match[field]) is not None for field in ("value", "mask")),
                f"{label}: qdisc JSON filter flowid or match offset differs")
        matching.append(tuple(int(match[field], 16) for field in ("value", "mask")))
    require(len(matching) == len(expected) and set(matching) == expected, f"{label}: qdisc JSON filter port or direction differs")


def verify_network_evidence(get, run, label):
    probe = get("rtt-probe.json")
    require(probe["kind"] == "fixture_to_member_https_capabilities" and
            probe["member_to_member"] is False and probe["request_body_bytes"] == 0,
            f"{label}: capability RTT scope misstated")
    capability = {}
    for condition in ("baseline", "active"):
        require(set(probe[condition]) == {"Ok"}, f"{label}: failed fixture-to-member capability probe")
        rows = probe[condition]["Ok"]
        require([(row["endpoint"], row["id"]) for row in rows] == [(i % 3, i) for i in range(48)],
                f"{label}: incomplete fixture capability probe")
        require(all(row["condition"] == condition and row["request_bytes"] == 0 and integer(row["response_bytes"])
                    and row["response_bytes"] > 0 and integer(row["elapsed_ns"]) and row["elapsed_ns"] > 0
                    for row in rows), f"{label}: invalid capability intervals")
        values = [row["elapsed_ns"] for row in rows]
        capability[condition] = {"attempts": len(rows), "successful_intervals": quantiles(values)}
    if run["network_kind"] == "local_loopback":
        return {"scope": "local calibration", "fixture_to_member": capability, "member_tcp_info": None}
    before = get("network-before.json")
    active = get("network-active.json")
    after = get("network-after.json")
    tick = psched_tick_ns(before["psched"], f"{label}/measurement psched")
    ports = before["ports"]
    require(len(ports) == len(set(ports)) == 3 and all(integer(port) and 0 < port < 65_536 for port in ports) and
            before["directions"] == ["source", "destination"] and before["device"] == "lo" and
            before["delay_us_each_way"] == probe["configured_one_way_us"] == 100,
            f"{label}: wrong registered isolated netem path")
    require([member["node_id"] for member in run["members"]] == [f"member-127-0-0-1-{port}" for port in ports],
            f"{label}: netem ports are not the fixture member listeners")
    require(integer(before["namespace_inode"]) and integer(before["host_namespace_inode"]) and
            0 < before["namespace_inode"] != before["host_namespace_inode"] > 0, f"{label}: not an isolated namespace")
    phase_clock([before["before"]["sample_mono_ns"], active["sample_mono_ns"],
                 after["active"]["sample_mono_ns"], after["cleared"]["sample_mono_ns"]], f"{label}/netem")
    for snapshot in (before["before"], active, after["active"], after["cleared"]):
        require(snapshot["psched"].split() == before["psched"].split() and
                read_json(snapshot["qdisc_json_text"]) == snapshot["qdisc"],
                f"{label}: qdisc capture changed psched or disagrees with native JSON")
    for snapshot in (before["before"], after["cleared"]):
        require([row["kind"] for row in snapshot["qdisc"]] == ["noqueue"] and not snapshot["filters"],
                f"{label}: noqueue setup or cleanup proof failed")
    packets = []
    readbacks = []
    for snapshot in (active, after["active"]):
        verify_netem_filters(snapshot, ports, label)
        readbacks.append(netem_readback(snapshot, label, tick))
        delay_lines = re.findall(r"^qdisc netem 40:\s+([^\n]+)\n\s*Sent [0-9]+ bytes ([0-9]+) pkt\b",
                                 snapshot["qdisc_text"], re.MULTILINE)
        require(len(delay_lines) == 1, f"{label}: packet count missing from the raw qdisc")
        packet_count = int(delay_lines[0][1])
        require(snapshot["netem_packets"] == packet_count, f"{label}: netem packet count differs from raw qdisc")
        packets.append(packet_count)
    require(packets[1] > packets[0], f"{label}: no traffic observed in the configured netem class")
    tcp = get("tcp-rtt.json")
    pids = [member["pid"] for member in run["members"]]
    clean, baseline = tcp_info_rows(tcp["baseline"], ports, pids, f"{label}/baseline TCP_INFO")
    shaped, delayed = tcp_info_rows(tcp["active"], ports, pids, f"{label}/active TCP_INFO")
    phase_clock([clean["read_end_mono_ns"], before["before"]["sample_mono_ns"], active["sample_mono_ns"],
                 shaped["read_begin_mono_ns"], shaped["read_end_mono_ns"], after["active"]["sample_mono_ns"]],
                f"{label}/RTT conditions")
    shared = baseline.keys() & delayed.keys()
    require(bool(shared), f"{label}: no matching member TCP tuple before and after shaping")
    return {"scope": "private netns", "private_inode": before["namespace_inode"], "host_inode": before["host_namespace_inode"],
            "configured_one_way_us": 100, "netem_readbacks": readbacks,
            "effective_emulated_round_trip_ns": 2 * readbacks[0]["reported_ns"],
            "member_ports": ports, "netem_packets_before_after": packets,
            "fixture_to_member": capability, "member_tcp_info": {"scope": "kernel smoothed RTT, microseconds",
                "matched_connections": len(shared), "p50_baseline_us": nearest_rank([baseline[key] for key in shared], 50),
                "p50_active_us": nearest_rank([delayed[key] for key in shared], 50)}}


def compact_sha(value):
    return digest(json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode())


def verify_fixed_stamp(record, stamp, label):
    require(all(record.get(key) == value for key, value in stamp.items()),
            f"{label}: fixed owner registration or QUICKACK variant mismatch")


def fixed_pair_reference(get, run, verdict, spec, raw, anchor, label):
    require(anchor is not None and raw is not None, f"{label}: fixed pair needs external reference and manifest digest")
    reference = read_json(raw)
    variant = spec.get("quickack_variant")
    require(spec.get("schema_version") == run["schema_version"] == reference["schema_version"] == 2 and
            variant in {"A", "B", "C", "D", "E"} and
            variant == reference["quickack_variant"] and spec["kind"] == "owner_get" and
            spec["stage"] in {"aa", "observation", "policy_comparison", "calibration", "comparison"},
            f"{label}: invalid registered fixed pair variant or stage")
    short = spec["stage"] == "calibration"
    expected_counts = (1024, PARTITIONS) if short else (12_288, 1024)
    require((spec["operations_per_block"], spec["warmup_operations"]) == expected_counts and
            spec["order"] in (("ABBA", "BAAB") if short else ("ABBABAAB", "BAABABBA")) and
            (short or run["network_kind"] == "private_netns"),
            f"{label}: invalid fixed pair order, denominator or network")
    a, b = spec["arm_a"], spec["arm_b"]
    for arm in (a, b):
        require(set(arm) == {"generator", "marked"} and arm["generator"] in {"c1", "tokio", "linux"} and
                type(arm["marked"]) is bool, f"{label}: invalid fixed arm")
    if run["stage"] == "policy_comparison":
        require(a == b and a["generator"] in {"c1", "linux"} and a["marked"] is False,
                f"{label}: policy comparison requires one unmarked generator per run")
    elif run["stage"] == "aa":
        require(a == b and a["marked"] is False, f"{label}: fixed same-policy A/A arms differ")
    elif run["stage"] == "observation":
        require(a["generator"] == b["generator"] and not a["marked"] and b["marked"],
                f"{label}: invalid fixed observation arms")
    elif run["stage"] == "comparison":
        require({a["generator"], b["generator"]} == {"linux", "tokio"} and not any((a["marked"], b["marked"])),
                f"{label}: invalid fixed generator comparison")
    require(spec["network"]["kind"] == run["network_kind"], f"{label}: mismatched registered network")
    require(set(reference) == {"schema_version", "quickack_variant", "roster", "owners", "leader_slot",
                               "map_sha256", "blocks", "plans", "cpu", "build"} and
            set(reference["build"]) == {"harness_sha256", "daemon_sha256"} and
            all(isinstance(value, str) and SHA256.fullmatch(value) for value in reference["build"].values()),
            f"{label}: malformed reference build or fields")
    ports, names = (reference["roster"][key] for key in ("ports", "identities"))
    require(len(ports) == len(set(ports)) == 12 and all(integer(p) and 0 < p <= 65535 for p in ports) and
            names == [f"member-127-0-0-1-{p}" for p in ports[:3]], f"{label}: invalid fixed roster")
    leader = min(range(3), key=lambda slot: max(1, fnv1a64(names[slot].encode())))
    pairs = []
    for partition in range(PARTITIONS):
        prefix = f"partition-{partition}".encode() + b"\xff"
        first, second, _ = sorted(range(3), reverse=True,
                                  key=lambda slot: (fnv1a64(prefix + names[slot].encode()), names[slot]))
        pairs.append({"primary": first, "backup": second})
    map_sha = compact_sha(["od7-fixed-owners-v1", {"ports": ports, "identities": names}, leader, pairs])
    require(reference["owners"] == pairs and reference["leader_slot"] == leader and
            reference["map_sha256"] == map_sha, f"{label}: registered rendezvous map differs")
    stamp = {"schema_version": 2, "quickack_variant": variant, "reference_sha256": digest(raw),
             "map_sha256": map_sha}
    for record in (run, verdict):
        verify_fixed_stamp(record, stamp, label)
    require(get("owners-reference.json") == {"sha256": digest(raw), "reference": reference},
            f"{label}: fixture consumed a different registration")
    return reference, stamp


def fixed_plan_contract(spec, run, reference, plan):
    label = spec["attempt_id"]
    roster, owners = reference["roster"], reference["owners"]
    placement = plan["placement"]
    require(placement["leader"]["node_id"] == roster["identities"][reference["leader_slot"]] and
            [member["node_id"] for member in placement["members"]] == roster["identities"] and
            placement["primary"] == [pair["primary"] for pair in owners],
            f"{label}: GET plan routes against a different owner map")
    grid = ["1", "2", "3"] if run["network_kind"] == "private_netns" else None
    require(reference["cpu"]["grid"] == grid, f"{label}: registered grid CPU mask mismatch")
    blocks, contracts = [], {}
    for i, arm_label in enumerate(spec["order"]):
        arm = spec[f"arm_{arm_label.lower()}"]
        closed = arm["generator"] == "c1"
        for phase in ("warmup", "measurement"):
            count = spec["warmup_operations" if phase == "warmup" else "operations_per_block"]
            name = f"block-{i:03}-{phase}"
            dispatch = dict(arm={key: arm[key] for key in ("generator", "marked")}, kind=spec["kind"],
                            stage=spec["stage"], label=arm_label,
                            sdk_request_stages_observed=arm["marked"] and phase == "measurement",
                            mode="closed" if closed else "paced", limit=1 if closed else LIMITS["paced"],
                            rate=None if closed else RATE, pacer_cpu=spec.get("control", {}).get("pacer_cpu"),
                            grid_cpus=grid, namespace_isolated=grid is not None)
            block = dict(name=name, phase="h4-ax42", count=count, prefix=phase == "warmup",
                         dispatch=dict(sorted(dispatch.items())))
            blocks.append(block)
            keys, endpoints, ids = [], [], ([], [], [])
            for slot in plan["slots"][:count]:
                keys.append(plan["keys"][slot["partitions"][0]][0])
                endpoints.append(f"127.0.0.1:{roster['ports'][9 + slot['endpoint']]}")
                ids[slot["endpoint"]].append(slot["id"])
            require(all(ids), f"{label}/{name}: missing endpoint terminal")
            columns = ("id", "owner", "endpoint", "partitions", "operation", "use_index", "predecessors")
            rows = [{key: slot[key] for key in columns} for slot in plan["slots"][:count]]
            contracts[name] = {
                "ordered_keys_sha256": compact_sha(keys), "ordered_endpoints_sha256": compact_sha(endpoints),
                "schedule_sha256": compact_sha([block, rows]),
                "k_histogram_by_endpoint": [
                    dict(Counter(str(b - a) for a, b in zip(group, group[1:]))) for group in ids],
                "terminal_ids_by_endpoint": [group[-1] for group in ids],
            }
    require(reference["blocks"] == blocks and reference["plans"] == contracts,
            f"{label}: registered keys, endpoints, k, terminal IDs or schedule digest differs")
    return contracts


def fixed_quickack(receipt, stamp, planned_slots, name, previous, label):
    verify_fixed_stamp(receipt, stamp, label)
    require(receipt["window"] == name, f"{label}: QUICKACK receipt belongs to a different window")
    variant = stamp["quickack_variant"]
    expected = Counter(row["endpoint"] for row in planned_slots)
    fields = {"attempts", "successes", "failures", "unbound", "skipped"}
    slots = receipt["slots"]
    require(receipt["planned"] == len(planned_slots) and [row["slot"] for row in slots] == [0, 1, 2],
            f"{label}: mismatched QUICKACK window or slot roster")
    calls = {}
    for slot, row in enumerate(slots):
        n = expected[slot]
        require(row["variant"] == variant and row["expected_values"] == n,
                f"{label}: mismatched QUICKACK adapter or GET denominator")
        require(set(row["before"]) == set(row["after"]) == {"value", "window_update"},
                f"{label}: missing or extra QUICKACK trigger")
        observed = {}
        for trigger in ("value", "window_update"):
            before, after = row["before"][trigger], row["after"][trigger]
            require(set(before) == set(after) == fields and
                    all(integer(b) and integer(a) and b <= a for b, a in
                        ((before[key], after[key]) for key in fields)), f"{label}: invalid or decreasing QUICKACK snapshot")
            preceding = previous.get((slot, trigger))
            if preceding is not None:
                continuous = (before == preceding if trigger == "value" else
                              all(before[key] >= preceding[key] for key in fields))
                require(continuous, f"{label}: QUICKACK snapshots are discontinuous across windows")
            previous[(slot, trigger)] = after
            delta = {key: after[key] - before[key] for key in fields}
            require(all(s["attempts"] == s["successes"] and s["failures"] == s["unbound"] == 0
                        for s in (before, after)), f"{label}: QUICKACK snapshot unsettled, failed or unbound")
            if variant == "A":
                require(not any(after.values()), f"{label}: standard transport had QUICKACK activity")
            elif trigger == "value":
                active = variant in ("C", "E")
                require(delta["attempts"] == (n if active else 0) and
                        delta["skipped"] == (0 if active else n) and (active or before["attempts"] == 0),
                        f"{label}: wrong QUICKACK Value count")
            elif variant in ("B", "C"):
                require(after["attempts"] == 0, f"{label}: inactive WINDOW_UPDATE called")
            observed[trigger] = delta
        require(row["passed"] is True, f"{label}: slot QUICKACK verdict disagrees")
        calls[str(slot)] = observed
    require(receipt["passed"] is True, f"{label}: window QUICKACK verdict disagrees")
    return calls


def fixed_successors(raw, phase, label):
    require(raw["schema_version"] == 1 and raw["phase"] == "h4-ax42" and raw["passed"] is True and
            raw["issues"] == [] and raw["repeated_stages"] == 0 and
            raw["planned"] == phase["phase"]["planned"], f"{label}: invalid successor receipt")
    attempts = phase["phase"]["attempts"]
    marks = {row["id"]: row for row in phase["transport"]["rows"]}
    streams = {}
    require(len(raw["rows"]) == len(attempts) == len(marks) == raw["planned"],
            f"{label}: incomplete or duplicate observed successors")
    for i, row in enumerate(raw["rows"]):
        mark = marks[i]
        require((row["id"], row["endpoint"], row["generation"], row["correlation"]) ==
                (i, attempts[i]["endpoint_slot"], mark["generation"], mark["correlation"]) and
                [row[key] for key in ("submit_ns", "poll_ns", "decoded_ns", "done_ns")] ==
                [mark[key] for key in ("invoke_submit_ns", "grpc_request_stream_poll_ns",
                                       "grpc_decoded_response_ns", "invoke_done_ns")],
                f"{label}: successor receipt SDK stage differs")
        require(integer(row["poll_ns"]), f"{label}: missing request poll")
        streams.setdefault((row["endpoint"], row["generation"]), []).append(row)
    summary = {}
    for (slot, _), rows in streams.items():
        rows.sort(key=lambda row: row["poll_ns"])
        histogram = Counter()
        for row, later in zip(rows, rows[1:]):
            delta = later["id"] - row["id"]
            require(row["poll_ns"] < later["poll_ns"] and
                    row["successor_id"] == later["id"] and row["successor_id_delta"] == delta,
                    f"{label}: incorrect or tied SDK successor")
            histogram[delta] += 1
        require(rows[-1]["successor_id"] is rows[-1]["successor_id_delta"] is None,
                f"{label}: invalid SDK terminal")
        summary[str(slot)] = {"terminal_id": rows[-1]["id"], "k_histogram": dict(sorted(histogram.items()))}
    return summary


def fixed_pair_evidence(get, run, spec, plan, reference, stamp, attempted):
    label = spec["attempt_id"]
    contracts = fixed_plan_contract(spec, run, reference, plan)
    members = [member["pid"] for member in run["members"]]
    harness = run["processes"][0]["pid"]
    boundaries = {"initial": [], "stable": [], "before-preload": list(contracts)}
    for i in range(attempted):
        subset = [f"block-{i:03}-{phase}" for phase in ("warmup", "measurement")]
        boundaries[f"block-{i:03}-before"] = subset
        boundaries[f"block-{i:03}-before-issue"] = subset[1:]
        boundaries[f"block-{i:03}-after"] = subset
    boundaries["final"] = list(contracts)
    files = {"owners-reference.json"}
    sequences = [0, 0, 0]
    for where, names in boundaries.items():
        name = f"owners-{where}.json"
        value = get(name)
        files.add(name)
        verify_fixed_stamp(value, stamp, f"{label}/{where}")
        require(value["boundary"] == where and value["passed"] is True and value["error"] is None and
                value["adapter_variants"] == [stamp["quickack_variant"]] * 3 and
                value["member_pids"] == members and value["harness_pid"] == harness and
                value["runtime"] == {"Ok": reference["cpu"]} and
                value["plans"] == {p: {"Ok": contracts[p]} for p in names},
                f"{label}/{where}: invalid fixed boundary, CPU, adapter or plan")
        observation = value["observation"]["Ok"]
        pages = observation["pages"]
        require(observation["placement"] == plan["placement"] and observation["owners"] == reference["owners"] and
                observation["leader_slot"] == reference["leader_slot"] and len(pages) == 3,
                f"{label}/{where}: live authority or role map drift")
        for slot, page in enumerate(pages):
            ages = page["page_ages_ms"]
            require(integer(page["sequence"]) and page["sequence"] > 0 and page["sequence"] >= sequences[slot] and
                    integer(page["conflicts"]) and page["conflicts"] < 8 and
                    (PARTITIONS + 63) // 64 <= len(ages) <= PARTITIONS and
                    all(integer(age) and age <= 3000 for age in ages) and
                    all(page[role] == [i for i, p in enumerate(reference["owners"]) if p[role] == slot]
                        for role in ("primary", "backup")), f"{label}/{where}: stale or foreign owner pages")
            sequences[slot] = page["sequence"]
    windows, previous = {}, {}
    for i in range(attempted):
        block = get(f"block-{i:03}.json")
        arm = spec[f"arm_{spec['order'][i].lower()}"]
        for phase in ("warmup", "measurement"):
            if block[phase] is None:
                continue
            name = f"block-{i:03}-{phase}"
            q = f"quickack-{name}.json"
            count = spec["warmup_operations" if phase == "warmup" else "operations_per_block"]
            windows[name] = {"quickack": fixed_quickack(
                get(q), stamp, plan["slots"][:count], name, previous, f"{label}/{name}",
            )}
            files.add(q)
            if arm["marked"] and phase == "measurement":
                p = f"owners-{name}-poll-successors.json"
                windows[name]["observed"] = fixed_successors(get(p), block[phase], f"{label}/{name}")
                files.add(p)
    return files, {**stamp, "registered_build": reference["build"], "plans": contracts, "windows": windows}


def fixed_cpu_files(get, run, stamp, attempted, label):
    """Check process-local scheduler brackets only on external fixed-owner runs."""
    name = "cpu-admission.json"
    files = {name}
    admission = get(name)
    verify_fixed_stamp(admission, stamp, label)
    require(admission["passed"] is True and admission["issue"] is None, f"{label}: CPU admission failed")
    grid = grid_attestations(get("placement-threads-admission.json"), label)["members"]
    expected = [(m["pid"], m["grid_tid"], m["grid_start_ticks"]) for m in grid]
    require(len(expected) == 3, f"{label}: CPU roster mismatch")
    previous = {}
    last_end = 0

    def check(boundary, timer):
        nonlocal last_end
        begin, end = boundary["read_begin_mono_ns"], boundary["read_end_mono_ns"]
        phase_clock([last_end, begin, end], f"{label}: CPU witness order")
        last_end = end
        samples = boundary["reactors"]
        require(len(samples) == 3 and (boundary["timer"] is None) == (timer is None),
                f"{label}: incomplete scheduler evidence")
        if timer is not None:
            samples = [*samples, boundary["timer"]]
        for cpu, raw in enumerate(samples, 1):
            require(isinstance(raw, dict) and set(raw) == {"Ok"}, f"{label}: scheduler sample failed")
            row = raw["Ok"]
            ids = (row["pid"], row["tid"], row["start_ticks"])
            require(all(integer(x) and x > 0 for x in ids) and
                    (ids == expected[cpu-1] if cpu <= 3 else ids[:2] == timer),
                    f"{label}: scheduler identity")
            require(row["processor"] == cpu and row["affinity"] == str(cpu) and
                    integer(row["nr_migrations"]), f"{label}: CPU placement")
            phase_clock([begin, row["read_begin_mono_ns"], row["read_end_mono_ns"], end],
                        f"{label}: scheduler sample bracket")
            values = tuple(row["schedstat"][field] for field in ("runtime_ns", "delay_ns", "intervals"))
            require(all(integer(x) for x in values), f"{label}: invalid schedstat")
            if cpu in previous:
                identity, migrations, counts = previous[cpu]
                require(identity == ids and migrations == row["nr_migrations"] and
                        all(x <= y for x, y in zip(counts, values)), f"{label}: migration or counter reset")
            previous[cpu] = (ids, row["nr_migrations"], values)

    check(admission["boundary"], None)
    for i in range(attempted):
        block = get(f"block-{i:03}.json")
        for phase in ("warmup", "measurement"):
            name = f"cpu-block-{i:03}-{phase}.json"
            files.add(name)
            item = get(name)
            verify_fixed_stamp(item, stamp, label)
            native = block[phase]
            require(item["passed"] is True and item["issue"] is None and
                    integer(item["block_index"]) and item["block_index"] == i and item["phase"] == phase and
                    item["generator"] == block["generator"] and item["clock"] == native["clock"] and
                    item["window_end_ns"] == native["window_end_ns"] and item["elapsed_ns"] == native["phase"]["elapsed_ns"],
                    f"{label}: CPU witness belongs to another window")
            timer = ((run["processes"][0]["pid"], native["timer"]["thread"]["tid"])
                     if block["generator"] == "linux" else None)
            boundaries = item["boundaries"]
            require(set(boundaries) == {"before", "window_end", "after"}, f"{label}: CPU boundaries")
            bridge = native["clock"]["bridge_before_ns"]
            entry = native["timer"]["thread"]["entered_mono_ns"] if timer else 0
            phase_clock([entry, boundaries["before"]["read_begin_mono_ns"],
                         boundaries["before"]["read_end_mono_ns"], bridge], f"{label}: admission before clock")
            for key, elapsed in (("window_end", item["window_end_ns"]), ("after", item["elapsed_ns"])):
                phase_clock([bridge + native["clock"]["start_lead_ns"] + elapsed,
                             boundaries[key]["read_begin_mono_ns"]], f"{label}: CPU window boundary")
            for boundary in ("before", "window_end", "after"):
                check(boundaries[boundary], timer)
            previous.pop(4, None)
    return files


def verify_pair(directory, spec, anchor, allow_local_calibration=False, fixed_reference_raw=None):
    get, files, manifest_sha = manifest_sources(directory, anchor)
    label = spec["attempt_id"]
    run = get("run.json")
    fields = ("kind", "stage", "order", "arm_a", "arm_b", "operations_per_block", "warmup_operations")
    fixed = run["schema_version"] == 2
    require(type(run["schema_version"]) is int and run["schema_version"] in {1, 2} and
            fixed == (fixed_reference_raw is not None) and
            (fixed or spec.get("quickack_variant") is None) and
            all(run[key] == spec[key] for key in fields),
            f"{label}: raw run differs from preregistered block profile or lacks fixed owner proof")
    require((run["seed"], run["partitions"], run["payload_bytes"], run["rate"], run["paced_in_flight_limit"])
            == (SEED, PARTITIONS, PAYLOAD, RATE, LIMITS["paced"]) and run["tcp_wire"] is None,
            f"{label}: changed fixture parameters or unsupported wire claim")
    isolated = run["network_kind"] == "private_netns"
    require(isolated or (allow_local_calibration and run["network_kind"] == "local_loopback" and
                         spec["stage"] == "calibration"), f"{label}: absence of private AX42 network")
    order, count, warm_count = (spec[key] for key in ("order", "operations_per_block", "warmup_operations"))
    raw_verdict = get("verdict.json")
    attempted = raw_verdict["attempted_blocks"]
    require(type(raw_verdict["passed"]) is bool and raw_verdict["kind"] == spec["kind"] and
            raw_verdict["stage"] == spec["stage"] and raw_verdict["schema_version"] == run["schema_version"] and
            raw_verdict["planned_blocks"] == len(order) and integer(attempted) and attempted <= len(order),
            f"{label}: invalid Rust verdict envelope")
    require((raw_verdict.get("private_roots_retained") is True) if isolated else
            raw_verdict.get("private_roots_retained") in (None, False),
            f"{label}: fixture storage retention receipt is absent or mismatched")
    if fixed:
        reference, stamp = fixed_pair_reference(get, run, raw_verdict, spec, fixed_reference_raw, anchor, label)
    if not raw_verdict["passed"] and attempted == 0:
        require(not fixed, f"{label}: fixed pair stopped before any complete block: {raw_verdict['error']}")
        return verify_unmeasured_stop(get, files, manifest_sha, run, spec, raw_verdict["error"])
    plan = plan_proof = preload = None
    expected_files = {"run.json", "verdict.json"} | {f"block-{i:03}.json" for i in range(attempted)}
    if spec["kind"] == "owner_get":
        expected_files.update({"plan.json", "preload.json", "placement-admission.json", "placement-after.json", "rtt-probe.json"})
        if isolated:
            expected_files.update({"network-before.json", "network-active.json", "network-after.json", "tcp-rtt.json"})
        thread_files = {"placement-threads-admission.json", "placement-threads-after.json"}
        if isolated or set(files) & thread_files:
            expected_files.update(thread_files)
        plan, plan_proof = verify_shared_get_plan(get("plan.json", raw=True), count)
        require(plan["phase"] == "h4-ax42", f"{label}: GET plan belongs to another panel")
        preload = get("preload.json")
        require(preload["operations"] == PARTITIONS and preload["outside_window"] is True and preload["issue"] is None
                and preload["plan_sha256"] == plan_proof["sha256"] and
                preload["value_sha256"] == digest(SEED.to_bytes(8, "big") + bytes(PAYLOAD - 8)),
                f"{label}: invalid GET preload binding")
        phase_clock([0, preload["started_mono_ns"], preload["finished_mono_ns"]], f"{label}/preload")
        if not raw_verdict["passed"] and "retained-server-marks.json" in files:
            expected_files.add("retained-server-marks.json")
            get("retained-server-marks.json")
    verify_members(run, plan, label)
    fixed_evidence = None
    if fixed:
        fixed_files, fixed_evidence = fixed_pair_evidence(get, run, spec, plan, reference, stamp, attempted)
        expected_files.update(fixed_files)
        if isolated:
            expected_files.update(fixed_cpu_files(get, run, stamp, attempted, label))
    require(set(files) == expected_files, f"{label}: missing or extra raw files: {sorted(set(files) ^ expected_files)}")
    attestation = None
    if plan is not None and "placement-threads-admission.json" in expected_files:
        first = grid_attestations(get("placement-threads-admission.json"), f"{label}/initial grid threads")
        final = grid_attestations(get("placement-threads-after.json"), f"{label}/final grid threads")
        require(first["harness_pid"] == final["harness_pid"] == run["processes"][0]["pid"] and
                first["members"] == final["members"] and
                [(row["slot"], row["pid"]) for row in first["members"]] ==
                [(row["slot"], row["pid"]) for row in run["members"]],
                f"{label}: grid witness changed or belongs to a different process")
        phase_clock([max(first["sampled_mono_ns"]), min(final["sampled_mono_ns"])], f"{label}/grid witnesses")
        require(max(first["sampled_mono_ns"]) <= preload["started_mono_ns"], f"{label}: grid admitted after preload")
        attestation = {**first, "final_sampled_mono_ns": final["sampled_mono_ns"]}
    grid = placement_roster(get, run, label, attestation) if plan is not None else None
    result = verify_pair_blocks(get, manifest_sha, run, spec, plan, plan_proof, preload, raw_verdict, attestation)
    result["grid_request"] = grid
    result["grid_thread_attestation"] = attestation
    result["scope"] = "AX42 pair diagnostic" if isolated else "local calibration"
    result["requires_gates"] = spec["requires_gates"]
    if fixed_evidence is not None:
        result["fixed_owners"] = fixed_evidence
    return result


def verify_unmeasured_stop(get, files, manifest_sha, run, spec, reason):
    label = spec["attempt_id"]
    require(spec["kind"] == "owner_get", f"{label}: no measured or warmup evidence")
    expected = {"run.json", "verdict.json", "plan.json", "preload.json", "placement-admission.json", "rtt-probe.json"}
    optional = {"retained-server-marks.json", "network-before.json", "network-active.json", "network-cleanup.json"}
    require(expected <= set(files) <= expected | optional, f"{label}: incomplete early-stop export")
    plan, proof = verify_shared_get_plan(get("plan.json", raw=True), spec["operations_per_block"])
    preload = get("preload.json")
    require(preload["operations"] == PARTITIONS and preload["outside_window"] is True and preload["issue"] is None and
            preload["plan_sha256"] == proof["sha256"], f"{label}: early stop lacks the completed preload")
    verify_members(run, plan, label, check_listeners=False)
    probe = get("rtt-probe.json")
    failures = {name: probe[name]["Err"] for name in ("baseline", "active") if set(probe[name]) == {"Err"}}
    require(reason == "member capabilities RTT probe failed" and failures and
            all(isinstance(issue, str) and issue for issue in failures.values()),
            f"{label}: early nonadmission has no matching raw capability error")
    for name in set(files) & (optional | {"placement-admission.json"}):
        get(name)
    return {"status": "technical_stop", "attempt_id": label, "error": reason, "capability_errors": failures,
            "blocks": [], "plan": proof, "manifest_sha256": manifest_sha, "network": None,
            "grid_request": None, "process_identities": None, "qualification": False,
            "scope": "local calibration" if run["network_kind"] == "local_loopback" else "AX42 pair diagnostic"}


def verify_pair_blocks(get, manifest_sha, run, spec, plan, plan_proof, preload, raw_verdict, attestation):
    label = spec["attempt_id"]
    blocks, samples, identities, correlations, marker_epochs = [], {"A": {}, "B": {}}, set(), set(), set()
    last_counter = None
    last_end = preload["finished_mono_ns"] if preload else 0
    failed = False
    marker_epoch, marker_sizes = 0, [0, 0, 0]
    network = None
    if plan is not None:
        network = verify_network_evidence(get, run, label)
    for i, arm in enumerate(spec["order"][:raw_verdict["attempted_blocks"]]):
        at = f"{label}/block {i}"
        block = get(f"block-{i:03}.json")
        dimensions = spec[f"arm_{arm.lower()}"]
        generator, marked = dimensions["generator"], dimensions["marked"]
        require(not failed, f"{at}: block issued after a technical stop")
        require(block["schema_version"] == 1 and block["index"] == i and block["arm"] == arm and
                block["generator"] == generator and block["marked"] is marked and
                block["warmup_count"] == spec["warmup_operations"], f"{at}: mismatched block or arm identity")
        require(block["plan_sha256"] == (plan_proof["sha256"] if plan_proof else None), f"{at}: wrong registered GET plan")
        remaining = (len(spec["order"]) - i) * (spec["operations_per_block"] + spec["warmup_operations"])
        required_root = (64 if plan is None else 68) * 1024**2
        required_evidence = remaining * 4_096 + 8 * 1024**2
        require(integer(block["free_root_bytes"]) and block["free_root_bytes"] >= required_root and
                integer(block["free_evidence_bytes"]) and block["free_evidence_bytes"] >= required_evidence,
                f"{at}: required storage floor was not retained")
        findings, writes, ready = placement_result(block, plan, at)
        if block["issue"] is not None:
            require(isinstance(block["issue"], str) and block["issue"], f"{at}: invalid technical issue")
            findings.append(block["issue"])
        if writes and writes[0] is not None:
            if last_counter is None:
                owners = Counter(plan["placement"]["primary"])
                require(all(counts["ack_count"] >= owners[slot] for slot, counts in enumerate(writes[0])),
                        f"{at}: write acknowledgement counters omit the preload")
            elif last_counter != writes[0]:
                findings.append("writes between measured blocks")
            last_counter = writes[1]
        parts = {}
        for name, count, observed in (("warmup", spec["warmup_operations"], False),
                                      ("measurement", spec["operations_per_block"], marked)):
            readiness = ready and ready["before" if name == "warmup" else "at_window"]
            if readiness:
                require(last_end <= readiness[0]["requested_mono_ns"], f"{at}: readiness probe precedes the preceding work")
                last_end = readiness[-1]["consensus_received_mono_ns"]
            phase = block[name]
            if phase is None:
                require(bool(findings), f"{at}/{name}: phase missing without a technical outcome")
                parts[name] = None
                continue
            require(name == "warmup" or (parts["warmup"] is not None and parts["warmup"]["passed"]),
                    f"{at}: measurement issued after unsuccessful warmup")
            origin = phase["clock"]["bridge_before_ns"]
            require(last_end <= origin, f"{at}/{name}: overlapping or reordered measured intervals")
            last_end = origin + phase["clock"]["start_lead_ns"] + phase["phase"]["elapsed_ns"]
            measurement = measured_phase(phase, generator, count, plan, run, observed, correlations, f"{at}/{name}")
            if attestation is not None:
                measurement["grid_tid_cpu"] = verify_sampled_grid_threads(
                    phase, attestation, run["network_kind"] == "private_netns", f"{at}/{name}",
                )
            parts[name] = measurement
            physical = tuple((item["process"]["pid"], item["process_start_ticks"])
                             for item in measurement["cpu"]["combined"])
            identities.add(physical)
            require(len(identities) == 1, f"{at}: process incarnation changed within a pair")
            if not measurement["passed"]:
                findings.append(f"{name} had a terminal error or incomplete marks")
        if ready and ready["after"]:
            require(last_end <= ready["after"][0]["requested_mono_ns"], f"{at}: closing readiness was inside a measured phase")
            last_end = ready["after"][-1]["consensus_received_mono_ns"]
        server = verify_server_marks(block["server_marks"], block["measurement"], marked, marker_epochs, at)
        if server is not None and not server["complete"]:
            findings.append("server marks do not cover all measured GETs")
        marker_epoch, marker_sizes, boundary = server_mark_boundary(
            block, marker_epoch, marker_sizes, "private_roots_retained" in raw_verdict, plan is not None, at,
        )
        if boundary is not None and "error" in boundary:
            findings.append(boundary["error"])
        passed = not findings and parts["measurement"] is not None and parts["measurement"]["passed"]
        require(block["passed"] is passed, f"{at}: block verdict disagrees with raw evidence ({', '.join(findings)})")
        blocks.append({"block": i, "arm": arm, "generator": generator, "findings": findings, "server_marks": server,
                       "server_marker_boundary": boundary, **parts})
        if not passed:
            failed = True
            continue
        rows = block["measurement"]["phase"]["attempts"]
        sample = (read_samples(rows, plan["placement"]) if plan is not None else
                  {"all": [row["done_ns"] - row["scheduled_ns"] for row in rows]})
        for scope, values in sample.items():
            samples[arm].setdefault(scope, []).extend(values)
    require(not raw_verdict["passed"] or (len(blocks) == len(spec["order"]) and not failed and raw_verdict["error"] is None),
            f"{label}: raw verdict omits a failed or absent block")
    if attestation is not None:
        require(last_end <= min(attestation["final_sampled_mono_ns"]), f"{label}: closing grid attestation predates measured work")
    results = {"attempt_id": label, "manifest_sha256": manifest_sha, "network": network, "blocks": blocks,
               "process_identities": next(iter(identities), None), "plan": plan_proof, "qualification": False,
               "tcp_wire": None}
    if not raw_verdict["passed"]:
        require(isinstance(raw_verdict["error"], str) and raw_verdict["error"], f"{label}: missing reason for technical stop")
        results.update(status="technical_stop", error=raw_verdict["error"])
        return results
    gate = spec["stage"] == "aa" and spec["group"] != "noop-c1-control"
    comparison = (compare_read_arms(samples["A"], samples["B"], DIAGNOSTIC_LIMITS, gate) if plan is not None else
                  compare_noop_arms(samples["A"]["all"], samples["B"]["all"], gate))
    results.update(status=comparison["status"], comparison=comparison)
    return results


def registered_roster(noop_calibration=False):
    rows = []

    def add(kind, stage, group, replicate, generators, order, marked=(False, False), gates=()):
        calibration = stage == "calibration"
        rows.append({"slot": len(rows), "attempt_id": f"{group}-{replicate}", "kind": kind,
                     "stage": stage, "group": group, "replicate": replicate, "order": order,
                     "arm_a": {"generator": generators[0], "marked": marked[0]},
                     "arm_b": {"generator": generators[1], "marked": marked[1]},
                     "operations_per_block": 1_024 if calibration else NOOP_COUNT,
                     "warmup_operations": PARTITIONS if calibration else 1_024, "requires_gates": list(gates)})

    if noop_calibration:
        add("noop", "calibration", "cal-noop", 1, ("tokio", "linux"), "ABBA")
    add("owner_get", "calibration", "cal-get-paced", 1, ("tokio", "linux"), "ABBA", (True, True))
    add("owner_get", "calibration", "cal-get-c1", 1, ("c1", "c1"), "ABBA")
    add("noop", "aa", "noop-c1-control", 1, ("c1", "c1"), "ABBA")
    for mode in ("tokio", "linux"):
        for i in range(1, 5):
            add("noop", "aa", f"noop-{mode}-aa", i, (mode, mode), registered_order("noop", i))
    for i in range(1, 5):
        add("noop", "comparison", "noop-paced-ab", i, ("tokio", "linux"), registered_order("noop", i),
            gates=("noop-tokio-aa", "noop-linux-aa"))
    for mode in ("c1", "tokio", "linux"):
        add("owner_get", "observation", f"get-{mode}-observation", 1, (mode, mode), MAIN_ORDERS[0], (False, True))
        for i in range(1, 5):
            add("owner_get", "aa", f"get-{mode}-aa", i, (mode, mode), registered_order("owner_get", i))
    for i in range(1, 5):
        add("owner_get", "comparison", "get-paced-ab", i, ("tokio", "linux"), registered_order("owner_get", i),
            gates=("get-tokio-aa", "get-linux-aa"))
    return rows


def verify_registration(raw, protocol):
    require(digest(protocol) == PROTOCOL_SHA256, "protocol SHA-256 does not match the preregistered method")
    registration = read_json(raw)
    rows = registration["attempts"]
    expected = registered_roster(bool(rows and rows[0]["attempt_id"] == "cal-noop-1"))
    header = {"schema_version": 1, "plan_id": "h4-ax42-protocol-01", "protocol_sha256": PROTOCOL_SHA256,
              "limits": {"diagnostic_threshold_ns": list(DIAGNOSTIC_LIMITS)}, "attempts": expected}
    require(registration == header and type(registration["schema_version"]) is int and all(
        all(integer(row[key]) for key in ("slot", "replicate", "operations_per_block", "warmup_operations"))
        and all(type(row[arm]["marked"]) is bool for arm in ("arm_a", "arm_b")) for row in rows),
        "registration diverges from the fixed roster, arm profiles, ordering or thresholds")
    return registration


def verify_gate_progress(rows, results):
    """Replay gates in registered order. Statistical misses retain all four A/A attempts."""
    require(len(rows) == len(results), "missing attempt status in the full registered denominator")
    history, first_technical, first_statistical, first_pending = {}, None, None, None
    gate_groups = {row["group"] for row in rows if row["stage"] == "aa" and row["group"] != "noop-c1-control"}
    for row, result in zip(rows, results):
        attempt = row["attempt_id"]
        require(result["attempt_id"] == attempt, "attempt accounting differs from registration")
        status = result["status"]
        require(status in {"verified", "not_admitted", "incomparable", "technical_stop", "evidence_invalid", "unissued", "pending"},
                f"{attempt}: invalid attempt outcome")
        gates_passed = all(history.get(group) == ["verified"] * 4 for group in row["requires_gates"])
        if status == "pending":
            first_pending = first_pending or attempt
        elif status != "unissued":
            require(gates_passed, f"{attempt}: dependent A/B issued without both four-cluster gates")
            require(first_technical is None, f"{attempt}: issued after a technical stop")
            require(first_pending is None, f"{attempt}: issued out of registered order")
        else:
            require(not gates_passed or first_technical is not None,
                    f"{attempt}: missing registered attempt without a prior stop")
        if status in {"incomparable", "technical_stop", "evidence_invalid"}:
            first_technical = attempt
        if status == "not_admitted":
            require(row["group"] in gate_groups, f"{attempt}: statistical gate used outside paired A/A")
            first_statistical = first_statistical or attempt
        if row["group"] in gate_groups:
            history.setdefault(row["group"], []).append(status)
    gates = {group: {"attempts": states, "admitted": states == ["verified"] * 4}
             for group, states in sorted(history.items())}
    status = "verified"
    if first_pending is not None:
        status = "in_progress"
    elif first_statistical is not None:
        status = "not_admitted"
    if first_technical is not None:
        status = "evidence_invalid" if any(result["status"] == "evidence_invalid" for result in results) else "technical_stop"
    return {"gates": gates, "first_statistical_nonadmission": first_statistical,
            "first_technical_stop": first_technical, "first_pending": first_pending, "status": status}


def safe_member(root, name):
    location = PurePosixPath(name)
    require(not location.is_absolute() and location.as_posix() == name and location.parts and
            all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) is not None and part not in {".", ".."}
                for part in location.parts), f"unsafe archived member {name!r}")
    target = root
    for part in location.parts:
        target /= part
        require(not target.is_symlink(), f"symlink in archived member {name!r}")
    require(target.is_file(), f"missing archived member {name!r}")
    return target


def stream_sha(handle):
    state = hashlib.sha256()
    for data in iter(lambda: handle.read(1024 * 1024), b""):
        state.update(data)
    return state.hexdigest()


def file_sha(path):
    with path.open("rb") as handle:
        return stream_sha(handle)


def checked_transfer(stage, session, attempt):
    archive = stage / "archive"
    transfer = read_json(file_bytes(archive, "verified-transfer.json"))
    directory = archive / "data"
    raw = file_bytes(directory, "export-receipt.json")
    export = read_json(raw)
    require(({key: export[key] for key in ("area", "key", "session")} ==
             {"area": "attempts", "key": attempt, "session": session}) and
            all(transfer[key] == export[key] for key in ("area", "key", "session")) and
            export["schema_version"] == 1 and transfer["manifest_sha256"] == digest(raw),
            f"{attempt}: export receipt belongs to a different attempt")
    archive_file = safe_member(archive, "evidence.tar.gz")
    require(file_sha(archive_file) == transfer["archive_sha256"], f"{attempt}: compressed archive SHA-256 differs")
    paths = list(directory.rglob("*"))
    require(all(not path.is_symlink() and (path.is_dir() or path.is_file()) for path in paths),
            f"{attempt}: invalid expanded archive entry")
    names = {path.relative_to(directory).as_posix() for path in paths if path.is_file()}
    files = export["files"]
    require(names == set(files) | {"export-receipt.json"} and transfer["files_checked"] == len(files),
            f"{attempt}: export listing differs")
    for name, row in files.items():
        path = safe_member(directory, name)
        require(integer(row["bytes"]) and path.stat().st_size == row["bytes"] and file_sha(path) == row["sha256"],
                f"{attempt}: exported bytes differ for {name}")
    claims = {**files, "export-receipt.json": {"bytes": len(raw), "sha256": digest(raw)}}
    seen = set()
    try:
        with tarfile.open(archive_file, "r|gz") as archive_input:
            for entry in archive_input:
                require(entry.isfile() and entry.name in claims and entry.name not in seen,
                        f"{attempt}: unrecognized or duplicate compressed archive entry")
                seen.add(entry.name)
                claim = claims[entry.name]
                require(entry.size == claim["bytes"] and stream_sha(archive_input.extractfile(entry)) == claim["sha256"],
                        f"{attempt}: compressed and expanded bytes differ for {entry.name}")
    except tarfile.TarError as error:
        raise ValueError(f"{attempt}: invalid compressed archive: {error}") from error
    require(seen == set(claims), f"{attempt}: compressed archive omitted claimed entries")
    return directory, files, digest(raw)


def utc_stamp(text):
    parsed = datetime.fromisoformat(text)
    require(parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0, "expected UTC receipt timestamp")
    return parsed


def verify_build(directory):
    build_raw = file_bytes(directory, "build-receipt.json")
    source_raw = file_bytes(directory, "source-lock.json")
    command_raw = file_bytes(directory, "build-command.json")
    build, source, command = map(read_json, (build_raw, source_raw, command_raw))
    require(build["schema_version"] == 1 and build["purpose"] == source["purpose"] == command["kind"] == "final" and
            build["exit_code"] == 0 and build["binaries"].keys() == BUILD_NAMES and source["overlays"] and
            source["base"] == "885302834d581280b0369402110bcd20e64b230f" and
            build["source_lock_sha256"] == digest(source_raw) and build["build_command_sha256"] == digest(command_raw) and
            build["archive_sha256"] == source["archive_sha256"] and build["source_files_checked"] == len(source["files"]),
            "build, source lock and release command disagree")
    argv = command["argv"]
    require(all(flag in argv for flag in ("+1.94.0", "test", "--offline", "--locked", "--release", "od7-read-trace", "--no-run")),
            "build did not use the fixed release configuration")
    for entry in build["binaries"].values():
        require(entry["path"].startswith("target/release/") and SHA256.fullmatch(entry["sha256"]),
                "invalid released executable identity")
    return build, source, digest(build_raw)


def verify_passport(raw, build, build_sha, registration_sha, recorded_checker=None):
    passport = read_json(raw)
    require(passport["schema_version"] == 1 and passport["protocol_sha256"] == PROTOCOL_SHA256 and
            passport["registration_sha256"] == registration_sha and passport["build_receipt_sha256"] == build_sha and
            passport["build"] == build, "frozen passport differs from the checked campaign inputs")
    directory = recorded_checker or Path(__file__).resolve().parent
    require(passport["checker_files"].keys() == CHECKER_FILES and all(
        file_sha(safe_member(directory, name)) == expected
        for name, expected in passport["checker_files"].items()), "current checker bytes differ from the frozen passport")
    return digest(raw)


def empty_netem_trial(trial, ports, hook, tick, label):
    require(trial["apply"]["argv"] == [hook, "apply", "100", ",".join(map(str, ports))] and
            trial["clear"]["argv"] == [hook, "clear"] and
            all(type(trial[key]["exit_code"]) is int and trial[key]["exit_code"] == 0 for key in ("apply", "clear")),
            f"{label}: launcher preflight did not exercise the registered netem hook and cleanup")
    require(all([row["kind"] for row in trial[key]["qdisc"]] == ["noqueue"] and not trial[key]["filters"]
                for key in ("before", "cleared")), f"{label}: launcher preflight qdisc setup or cleanup differs")
    active = trial["active"]
    verify_netem_filters(active, ports, label)
    readback = netem_readback(active, label, tick)
    packet_rows = [row for row in active["qdisc"] if row["kind"] == "netem"]
    require(all(integer(row["packets"]) and row["packets"] == 0 for row in packet_rows),
            f"{label}: traffic encountered on the empty preflight qdisc")
    if tick is not None:
        require(active["netem_packets"] == 0 and trial["kernel_delay_ns"] == readback["reported_ns"] and
                trial["delay_ok"] is True and trial["filters_ok"] is True,
                f"{label}: preflight qdisc summary disagrees with raw counters or delay")
    return readback


def verify_launcher_preflight(raw, build, source, build_sha, passport=None, allow_observed_stop=False):
    receipt = read_json(raw)
    observed = receipt["launcher_probe"]
    scope = receipt["scope"]
    require(receipt["schema_version"] == 1 and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", scope) is not None and
            receipt["session"] == build["session"] and receipt["build_receipt_sha256"] == build_sha and
            receipt["host_loopback_qdisc_unchanged"] is True and receipt["host_qdisc_before"] == receipt["host_qdisc_after"] and
            receipt["host_netns_inode"] == observed["host_netns_inode"] and
            observed["host_netns_inode"] != observed["private_netns_inode"] and receipt["host_allowed_cpus"] == [0, 5, 6, 7] and
            observed["interfaces"] == ["lo"] and observed["default_routes"] == [] and
            integer(observed["uid"]) and observed["uid"] > 0 and integer(observed["sockets_opened"]) and observed["sockets_opened"] == 0,
            "launcher preflight is not from the intended isolated, unloaded namespace")
    environment = observed["environment"]
    require(environment["PATH"] == HARNESS_PATH and set(environment) == {"PATH", "LANG", "HOME", "TMPDIR",
            "HYDRACACHE_RUN_DAEMON_PROCESS_E2E", "HYDRACACHE_OD7_H4_AX42_CONFIG"} and
            environment["HYDRACACHE_RUN_DAEMON_PROCESS_E2E"] == "1", "preflight ran with a different harness environment")
    require(set(observed["tools"]) == HARNESS_TOOLS, "launcher preflight omitted a required helper")
    for name, tool in observed["tools"].items():
        path = PurePosixPath(tool["executable"])
        option = "CLK_TCK" if name == "getconf" else "-V" if name in {"ip", "tc", "ss", "sudo"} else "--version"
        require(path.is_absolute() and path.name == name and str(path.parent) in HARNESS_PATH.split(":") and
                tool["argv"] == [name, option] and type(tool["exit_code"]) is int and tool["exit_code"] == 0 and
                isinstance(tool["stdout"], str) and isinstance(tool["stderr"], str) and
                bool(tool["stdout"].strip() or tool["stderr"].strip()), f"launcher helper {name} has no successful tool execution")
    require(receipt["fs"]["scratch"]["type"] == "tmpfs" and receipt["fs"]["persistent"]["type"] == "ext4" and
            observed["delay_us_each_way"] == 100 and type(observed["verified"]) is bool,
            "launcher preflight storage or fixed delay differs")
    hz = observed["tools"]["getconf"]["stdout"].strip()
    require(hz.isascii() and hz.isdecimal() and int(hz) > 0 and
            receipt["namespace_command"][:10] == ["sudo", "-n", "unshare", "--net", "--", "/usr/bin/python3", "-I", "-B", "-u", "-c"],
            "launcher preflight command or CPU clock frequency differs")
    hook = f"/dev/shm/{build['session']}/source-{build['source_lock_sha256']}/scripts/imap/od7-netem.sh"
    ports = observed["ports"]
    require(observed["hook_sha256"] == source["files"]["scripts/imap/od7-netem.sh"]["sha256"] and
            ports == [48101, 48102, 48103], "launcher preflight changed the registered hook or probe ports")
    tick = None
    native_psched = None
    if "psched_read" in observed:
        command = observed["psched_read"]
        require(command["argv"] == ["cat", "/proc/net/psched"] and type(command["exit_code"]) is int and
                command["exit_code"] == 0 and command["stderr"] == "", "psched profile was not read under the launcher")
        native_psched = command["stdout"]
        tick = psched_tick_ns(native_psched, "launcher preflight")
        trials = observed["repetitions"]
        require(len(trials) == 2 and observed["tick_ns"] == tick and
                all(trials[0][key] == observed[key] for key in ("before", "active", "cleared", "apply", "clear")),
                "launcher preflight did not retain both repetitions or consistent psched witnesses")
    else:
        trials = [observed]
    readbacks = [empty_netem_trial(trial, ports, hook, tick, f"launcher repetition {i}") for i, trial in enumerate(trials, 1)]
    require(all(readback == readbacks[0] for readback in readbacks) and
            (tick is None or observed["kernel_delay_ns"] == readbacks[0]["reported_ns"]),
            "launcher preflight repetitions disagree on the effective delay")
    readback = readbacks[0]
    qualified_launcher = observed["verified"] and tick is not None
    require(qualified_launcher or (allow_observed_stop and not observed["verified"]),
            "launcher preflight did not verify the raw psched profile and effective delay")
    sha = digest(raw)
    if passport is not None:
        require(passport["preflight_sha256"] == sha and passport["scope"] == scope and
                passport["harness_environment"]["PATH"] == HARNESS_PATH, "launcher preflight is not bound to the approved passport")
    return {"scope": scope, "preflight_sha256": sha, "path": HARNESS_PATH, "tools_verified": sorted(HARNESS_TOOLS),
            "host_namespace_inode": receipt["host_netns_inode"], "host_qdisc": receipt["host_qdisc_before"],
            "preflight_namespace_inode": observed["private_netns_inode"], "host_uid": observed["uid"],
            "configured_one_way_us": observed["delay_us_each_way"], "sockets_opened": 0,
            "recorded_verified": observed["verified"], "launcher_verified": qualified_launcher,
            "netem_readback": readback, "effective_emulated_round_trip_ns": 2 * readback["reported_ns"] if tick is not None else None,
            "repetitions": len(trials), "psched": native_psched, "clk_tck": int(hz), "utc": receipt["utc"]}


def verify_placement_transfer(directory, proof, namespace, label, closing=True):
    if proof is None:
        return None
    observed = []
    for mode in (("placement", "placement_post") if closing else ("placement",)):
        request = safe_member(directory, f"control/{mode}_request.json").read_bytes()
        response = read_json(safe_member(directory, f"control/{mode}_ready.json").read_bytes())
        require(read_json(request) == proof["request"] and
                response["request_sha256"] == digest(request) == proof["request_sha256"] and
                response["schema_version"] == 1 and response["ok"] is True, f"{label}: CPU placement receipt differs")
        members, after = proof["request"]["members"], response["after"]
        require(len(after) == len(response["before"]) == len(members) == 3, f"{label}: incomplete CPU readback")
        identities = []
        for i, (member, first, held) in enumerate(zip(members, response["before"], after)):
            cpu = i + 1
            ids = (member["pid"], member["grid_tid"], held["start_ticks"])
            require(member["grid_start_ticks"] == held["start_ticks"], f"{label}: live CPU receipt changed the witnessed TID incarnation")
            phase_clock([1, member["grid_attested_mono_ns"], response["request_read_monotonic_ns"], response["monotonic_ns"]],
                        f"{label}/member {i}/controller witness readback")
            start_mask = [0, 5, 6, 7] if mode == "placement" else [cpu]
            for row, mask in ((first, start_mask), (held, [cpu])):
                require((row["pid"], row["tid"], row["start_ticks"]) == ids and row["mask"] == mask and
                        row["uid"] == namespace["uid"] and row["netns_inode"] == namespace["private_inode"],
                        f"{label}: grid CPU readback differs at member {i}")
            if mode == "placement_post":
                require(held["processor"] == cpu, f"{label}: grid thread was not observed on its dedicated CPU")
            identities.append(ids)
        observed.append(identities)
    require(not closing or observed[0] == observed[1], f"{label}: grid thread incarnation changed")
    return observed[0]


def verify_bootstrap_refusal(get, files, manifest_sha, spec, receipt, stdout, stderr):
    label = spec["attempt_id"]
    at_admission = "run.json" in files
    require(spec["kind"] == "owner_get" and receipt["attempt"] == spec and
            receipt["status"] == "failed" and receipt["exit_code"] == 101 and
            receipt["placement_before"] is at_admission and receipt["placement_after"] is False and
            isinstance(receipt["stop_reason"], str) and receipt["stop_reason"],
            f"{label}: {'run.json is absent' if not at_admission else 'measurement is absent'} without a corroborating bootstrap refusal")
    base = {"verdict.json", "retained-server-marks.json"}
    mandatory = base | ({"run.json", "placement-admission.json", "placement-threads-admission.json"} if at_admission else set())
    optional = ({"plan.json", "preload.json"} if at_admission else {"placement-threads-admission.json"})
    require(mandatory <= set(files) <= mandatory | optional and not ("preload.json" in files and "plan.json" not in files),
            f"{label}: unexpected measurement evidence in a bootstrap refusal")
    verdict = get("verdict.json")
    reason = verdict["error"]
    require(verdict["schema_version"] == 1 and verdict["kind"] == spec["kind"] and verdict["stage"] == spec["stage"] and
            integer(verdict["attempted_blocks"]) and verdict["attempted_blocks"] == 0 and
            verdict["planned_blocks"] == len(spec["order"]) and verdict["passed"] is False and
            verdict["private_roots_retained"] is True and isinstance(reason, str) and reason,
            f"{label}: sealed Rust verdict does not establish a zero-block refusal")
    marks = get("retained-server-marks.json")
    require(marks == {"epoch": 0, "errors": [], "receipts": [None, None, None], "rows": [],
                      "scope": "process_relative_monotonic_ns"}, f"{label}: marker start without a placement handshake")
    diagnostic = "H4 AX42 pair did not complete: " + json.dumps(reason, ensure_ascii=False)
    require(stdout.count("test result: FAILED. 0 passed; 1 failed") == 1 and
            re.search(r"^\s+od7_h4_ax42_pair\s*$", stdout, re.MULTILINE) is not None and
            stderr.splitlines().count(diagnostic) == 1,
            f"{label}: harness transcript does not substantiate {'grid' if not at_admission else 'premeasurement'} refusal")
    grid = attestation = proof = preload_count = None
    if at_admission:
        run = get("run.json")
        require(run["schema_version"] == 1 and run["network_kind"] == "private_netns" and
                all(run[key] == spec[key] for key in ("kind", "stage", "arm_a", "arm_b", "order", "operations_per_block", "warmup_operations")),
                f"{label}: reached run header disagrees with the registered attempt")
        attestation = grid_attestations(get("placement-threads-admission.json"), f"{label}/initial grid threads")
        require([(row["slot"], row["pid"]) for row in attestation["members"]] ==
                [(row["slot"], row["pid"]) for row in run["members"]], f"{label}: initial grid belongs to another process")
        grid = placement_roster(get, run, label, attestation, closing=False)
        if "plan.json" in files:
            plan, proof = verify_shared_get_plan(get("plan.json", raw=True), spec["operations_per_block"])
            require(plan["phase"] == "h4-ax42", f"{label}: premeasurement GET plan belongs to another run")
            verify_members(run, plan, label)
        if "preload.json" in files:
            preload = get("preload.json")
            phase_clock([max(attestation["sampled_mono_ns"]), preload["started_mono_ns"], preload["finished_mono_ns"]],
                        f"{label}/premeasurement preload")
            require(preload["outside_window"] is True and preload["plan_sha256"] == proof["sha256"] and
                    preload["value_sha256"] == digest(SEED.to_bytes(8, "big") + bytes(PAYLOAD - 8)) and
                    ((preload["operations"] == PARTITIONS and preload["issue"] is None) or
                     (preload["operations"] is None and preload["issue"] is not None)),
                    f"{label}: premeasurement preload evidence is inconsistent")
            preload_count = preload["operations"]
    elif "placement-threads-admission.json" in files:
        rejected = get("placement-threads-admission.json")
        require(rejected["accepted"] is False and len(rejected["members"]) == 3 and
                any(set(member["selected"]) == {"Err"} for member in rejected["members"]),
                f"{label}: apparent successful native placement before bootstrap refusal")
    return {"status": "technical_stop", "attempt_id": label, "scope": "AX42 bootstrap", "error": reason,
            "controller_stop_reason": receipt["stop_reason"], "manifest_sha256": manifest_sha,
            "qualification": False, "tcp_wire": None, "network": None, "grid_request": grid,
            "grid_thread_attestation": attestation, "preloaded_operations": preload_count, "plan": proof,
            "reached": "after_placement" if at_admission else "before_placement",
            "process_identities": None, "blocks": [], "planned_blocks": verdict["planned_blocks"],
            "issued_blocks": 0, "issued_ids": 0, "observed_terminal_ids": 0, "admission_gate_evaluated": False}


def verify_storage(directory, passport, receipt, label):
    budget = passport["budget"]
    peak, drain, local = (budget[key] for key in ("ext4_peak_bytes", "drain_reserve_bytes", "local_peak_bytes"))
    require(all(integer(value) and value > 0 for value in (peak, drain, local)) and
            integer(passport["local_free_bytes"]) and passport["local_free_bytes"] >= local,
            f"{label}: invalid authorized storage budget")
    samples = [read_json(line) for line in file_bytes(directory, "resources.jsonl").splitlines()]
    require(bool(samples), f"{label}: no monitored storage counters")
    final = read_json(file_bytes(directory, "storage-final.json"))
    all_samples = [*samples, final]
    phase_clock([sample["monotonic_ns"] for sample in all_samples], f"{label}/storage")
    baseline = samples[0]["ext4_start_free_bytes"]
    floor = 64 * 1024**2
    require(integer(baseline) and baseline >= floor + peak + drain, f"{label}: storage admission below the reserved margin")
    ext4_free, tmpfs_free, used, margin = [], [], [], []
    for row in all_samples:
        require(integer(row["ext4_free_bytes"]) and integer(row["tmpfs_free_bytes"]) and
                row["ext4_start_free_bytes"] == baseline and set(row["pressure"]) == {"cpu", "memory", "io"},
                f"{label}: inconsistent monitored storage identity")
        consumed = max(0, baseline - row["ext4_free_bytes"])
        remaining = max(0, peak - consumed) + drain
        require((row["ext4_used_since_start"], row["ext4_remaining_forecast"], row["ext4_minimum_free"]) ==
                (consumed, remaining, floor + remaining), f"{label}: reported disk forecast does not match the authorized budget")
        ext4_free.append(row["ext4_free_bytes"])
        tmpfs_free.append(row["tmpfs_free_bytes"])
        used.append(consumed)
        margin.append(row["ext4_free_bytes"] - (floor + remaining))
    require(min(ext4_free) >= floor, f"{label}: persistent protected reserve breached")
    if receipt["status"] == "completed":
        require(min(tmpfs_free) >= 512 * 1024**2 and min(margin) >= 0 and max(used) <= peak,
                f"{label}: completed attempt exceeded the registered storage guard")
    return {"samples": len(all_samples), "minimum_ext4_free_bytes": min(ext4_free), "maximum_ext4_consumed_bytes": max(used),
            "minimum_reserve_plus_forecast_margin_bytes": min(margin), "minimum_tmpfs_free_bytes": min(tmpfs_free),
            "retained_ext4_allocated_bytes": final["retained_ext4_allocated_bytes"],
            "retained_tmpfs_allocated_bytes": final["retained_tmpfs_allocated_bytes"]}


def verify_exported_pair(stage, spec, build, source, build_sha, registration_sha, summary, launcher=None):
    label = spec["attempt_id"]
    passport_raw = file_bytes(stage, "passport.json")
    passport = read_json(passport_raw)
    stage_receipt = read_json(file_bytes(stage, "attempt-receipt.json"))
    require(passport["attempt"] == spec and passport["attempt_id"] == label and
            passport["protocol_sha256"] == PROTOCOL_SHA256 and
            stage_receipt["attempt"] == spec and all(stage_receipt[key] == summary[key] for key in (
                "status", "exit_code", "started_utc", "finished_utc",
            )) and all(receipt["registration_sha256"] == registration_sha and receipt["build_receipt_sha256"] == build_sha
                      for receipt in (passport, stage_receipt)), f"{label}: controller launch bindings disagree")
    begun, finished = (utc_stamp(stage_receipt[field]) for field in ("started_utc", "finished_utc"))
    require(utc_stamp(build["finished_utc"]) <= utc_stamp(passport["utc"]) <= begun <= finished,
            f"{label}: launch ledger is out of chronological order")
    directory, files, export_sha = checked_transfer(stage, build["session"], label)
    require(read_json(file_bytes(directory, "attempt-receipt.json")) == stage_receipt,
            f"{label}: exported attempt identity differs")
    configuration = read_json(file_bytes(directory, "config.json"))
    namespace = read_json(file_bytes(directory, "namespace.json"))
    ending = read_json(file_bytes(directory, "namespace-final.json"))
    method = read_json(file_bytes(directory, "harness-command.json"))
    argv = method["argv"]
    harness = f"/dev/shm/{build['session']}/{build['binaries']['hc2_daemon_process']['path']}"
    require(argv[-6:] == [harness, "--ignored", "--exact", "od7_h4_ax42_pair", "--nocapture", "--test-threads=1"]
            and all(configuration[key] == spec[key] for key in (
                "kind", "stage", "arm_a", "arm_b", "order", "operations_per_block", "warmup_operations",
            )), f"{label}: executed release harness or configuration differs")
    env_index = argv.index("env")
    variables = [field.split("=", 1) for field in argv[env_index + 2:-6]]
    launcher_env = dict(variables)
    require(argv[env_index + 1] == "-i" and len(variables) == len(launcher_env) == 6 and
            set(launcher_env) == {"PATH", "LANG", "HOME", "TMPDIR", "HYDRACACHE_RUN_DAEMON_PROCESS_E2E",
                                  "HYDRACACHE_OD7_H4_AX42_CONFIG"} and launcher_env["HYDRACACHE_RUN_DAEMON_PROCESS_E2E"] == "1",
            f"{label}: executed harness has a different environment")
    scope = stage_receipt.get("scope")
    require(passport.get("scope") == scope, f"{label}: attempt passport belongs to a different execution scope")
    if scope is not None:
        require(launcher is not None and launcher["scope"] == scope and launcher_env["PATH"] == launcher["path"] and
                utc_stamp(launcher["utc"]) <= begun and namespace["uid"] == launcher["host_uid"] and
                namespace["host_inode"] == launcher["host_namespace_inode"] and
                stage_receipt["host_qdisc_before"] == launcher["host_qdisc"] and
                read_json(file_bytes(directory, "export-receipt.json"))["scope"] == scope and
                read_json(file_bytes(stage / "archive", "verified-transfer.json"))["scope"] == scope,
                f"{label}: executing launcher differs from the checked preflight scope, environment or host")
    require(namespace["interfaces"] == ["lo"] and namespace["private_inode"] == stage_receipt["netns_inode"] and
            namespace["private_inode"] != namespace["host_inode"] and namespace["uid"] == stage_receipt["uid"] and
            namespace["netem_hook_sha256"] == source["files"]["scripts/imap/od7-netem.sh"]["sha256"] and
            stage_receipt["host_qdisc_before"] == stage_receipt["host_qdisc_after"] and
            stage_receipt["host_qdisc_unchanged"] is True and
            [row["kind"] for row in ending["qdisc"]] == ["noqueue"], f"{label}: isolation, hook or host qdisc proof differs")
    storage = verify_storage(directory, passport, stage_receipt, label)
    evidence = directory / "evidence"
    anchor = files["evidence/manifest.json"]["sha256"]
    get, raw_files, raw_sha = manifest_sources(evidence, anchor)
    native = get("verdict.json")
    if launcher is not None and "run.json" in raw_files:
        require(get("run.json")["clk_tck"] == launcher["clk_tck"], f"{label}: process clock granularity differs from launcher preflight")
    early = native["attempted_blocks"] == 0 and native["passed"] is False and "network-before.json" not in raw_files
    if not early:
        result = verify_pair(evidence, spec, anchor)
    else:
        control_files = {name for name in files if name.startswith("control/")}
        permitted = {"control/placement_ready.json", "control/placement_request.json"} if "run.json" in raw_files else set()
        require(control_files == permitted, f"{label}: inconsistent recorded placement progress at bootstrap")
        result = verify_bootstrap_refusal(get, raw_files, raw_sha, spec, stage_receipt,
                                         file_bytes(directory, "harness.stdout.log").decode("utf-8"),
                                         file_bytes(directory, "harness.stderr.log").decode("utf-8"))
    if result["network"] is not None:
        require(result["network"]["private_inode"] == namespace["private_inode"] and
                result["network"]["host_inode"] == namespace["host_inode"], f"{label}: Rust and controller namespace disagree")
    grid = verify_placement_transfer(directory, result["grid_request"], namespace, label, closing=not early)
    if stage_receipt["status"] == "completed":
        stdout = file_bytes(directory, "harness.stdout.log").decode("utf-8")
        require(stage_receipt["exit_code"] == 0 and result["status"] != "technical_stop" and
                stdout.count("test result: ok. 1 passed; 0 failed") == 1,
                f"{label}: controller success contradicts the exact test outcome")
    else:
        require(stage_receipt["status"] == "failed" and result["status"] == "technical_stop",
                f"{label}: controller stop lacks a matching technical outcome")
    result.update(export_manifest_sha256=export_sha, minimum_ext4_free_bytes=storage["minimum_ext4_free_bytes"],
                  storage=storage, grid_workers=grid,
                  grid_cpu_execution_verified=grid is not None and not early,
                  grid_cpu_assignment_verified=grid is not None,
                  launcher_environment_path=launcher_env["PATH"], execution_scope=scope,
                  private_netns_inode=namespace["private_inode"], started_utc=stage_receipt["started_utc"],
                  finished_utc=stage_receipt["finished_utc"])
    return result


def verify_campaign(directory, registration_raw, protocol, build_directory, passport_raw=None, recorded_checker=None,
                    launcher_raw=None):
    registration = verify_registration(registration_raw, protocol)
    registration_sha = digest(registration_raw)
    build, source, build_sha = verify_build(build_directory)
    controller = read_json(file_bytes(directory, "controller.json"))
    require(controller["schema_version"] == 1 and controller["protocol_sha256"] == PROTOCOL_SHA256 and
            controller["registration_sha256"] == registration_sha and controller["build_receipt_sha256"] == build_sha,
            "campaign ledger is not bound to the exact registration and release build")
    passport_sha = None
    if passport_raw is not None:
        passport_sha = verify_passport(passport_raw, build, build_sha, registration_sha, recorded_checker)
        require(controller["passport_sha256"] == passport_sha, "controller refers to a different campaign passport")
    launcher = (verify_launcher_preflight(launcher_raw, build, source, build_sha, read_json(passport_raw))
                if launcher_raw is not None else None)
    require((launcher["scope"] if launcher else None) == controller.get("scope"),
            "campaign is missing the checked launcher for its approved execution scope")
    rows = registration["attempts"]
    reported = controller["attempts"]
    require([entry["attempt"] for entry in reported] == rows, "campaign ledger does not cover every preregistered attempt")
    attempts = directory / "attempts"
    require({path.name for path in attempts.iterdir()} <= {row["attempt_id"] for row in rows},
            "extra attempt outside the registered roster")
    results = []
    exported_manifests, process_rosters = set(), set()
    previous_finish = utc_stamp(build["finished_utc"])
    for spec, entry in zip(rows, reported):
        name = spec["attempt_id"]
        status = entry["status"]
        stage = attempts / name
        if status == "unissued":
            require(entry["evidence"] is None and entry["started_utc"] is None and entry["finished_utc"] is None and
                    entry["exit_code"] is None and not stage.exists(), f"{name}: hidden evidence in an unissued slot")
            reason = entry.get("unissued_reason")
            require(reason is None or (isinstance(reason, str) and reason), f"{name}: invalid unissued decision")
            result = {"attempt_id": name, "status": "unissued" if reason else "pending", "reason": reason}
        else:
            require(status in {"completed", "failed"}, f"{name}: unknown controller outcome")
            try:
                require(entry["evidence"] == f"attempts/{name}/archive/data/evidence", f"{name}: missing controller export path")
                result = verify_exported_pair(stage, spec, build, source, build_sha, registration_sha, entry, launcher)
                if "analysis" in entry:
                    stored = entry["analysis"]
                    raw = file_bytes(stage, "analysis.json")
                    analysis = read_json(raw)
                    require(stored["path"] == f"attempts/{name}/analysis.json" and stored["sha256"] == digest(raw) and
                            stored["status"] == analysis["status"],
                            f"{name}: earlier controller gate differs from independent replay")
                    if recorded_checker is not None and result["scope"] == "AX42 bootstrap" and analysis in (
                        {"error": "required evidence missing from manifest: run.json", "qualification": False,
                         "status": "evidence_invalid"},
                        {"error": f"{name}: incomplete early-stop export", "qualification": False,
                         "status": "evidence_invalid"},
                    ):
                        result["historical_analysis"] = analysis
                    else:
                        require(analysis["status"] == result["status"] and analysis["manifest_sha256"] == result["manifest_sha256"],
                                f"{name}: earlier controller gate differs from independent replay")
                manifest = result["export_manifest_sha256"]
                identities = result["process_identities"]
                require(manifest not in exported_manifests and identities not in process_rosters,
                        f"{name}: reused export or complete process incarnation roster")
                exported_manifests.add(manifest)
                if identities is not None:
                    process_rosters.add(identities)
                start = utc_stamp(result["started_utc"])
                require(previous_finish <= start, f"{name}: duplicated or overlapping attempt execution interval")
                previous_finish = utc_stamp(result["finished_utc"])
            except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                result = {"attempt_id": name, "status": "evidence_invalid", "error": str(error)}
        results.append(result)
    try:
        summary = verify_gate_progress(rows, results)
    except ValueError as error:
        summary = {"status": "evidence_invalid", "error": str(error)}
    return {**summary, "qualification": False, "tcp_wire": None, "scope": "AX42 H4 diagnostic",
            "protocol_sha256": PROTOCOL_SHA256, "registration_sha256": registration_sha,
            "build_receipt_sha256": build_sha, "recorded_release_artifacts": build["binaries"],
            "checked_passport_sha256": passport_sha, "launcher_preflight": launcher,
            "attempt_counts": dict(sorted(Counter(result["status"] for result in results).items())), "attempts": results}


def verify_section153(noop, owner_get):
    runs = {kind: verify_run(path, kind) for kind, path in (("noop", noop), ("owner_get", owner_get))}
    report = {}
    get, _, _ = manifest_sources(owner_get, runs["owner_get"]["manifest_sha256"])
    for mode in ("c1", "paced"):
        raw = get(f"{mode}-plan.json", raw=True)
        plan, expected = verify_shared_get_plan(raw, 1_024)
        rows = get(f"{mode}.json")["phase"]["attempts"]
        measured = read_breakdown(read_samples(rows, plan["placement"]), ())
        require(measured["all"]["clocks"]["reply_from_schedule"]["count"] == expected["slots"],
                "section 153: independent GET denominator differs")
        report[mode] = {
            "noop": runs["noop"]["phases"][mode]["completed"], "owner_get": expected["slots"],
            "roles": {str(slot): name for slot, name in read_scopes(plan["placement"]).items()},
            "get_clocks": measured,
        }
    return {"status": "baseline_verified", "scope": "section_153_loopback", "qualification": False,
            "wire_observation": None, "diagnostic_gate_evaluated": False, "phases": report,
            "manifest_sha256": {kind: result["manifest_sha256"] for kind, result in runs.items()}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--section153-noop", type=Path, help="archived §153 no-op evidence")
    parser.add_argument("--section153-get", type=Path, help="archived §153 owner GET evidence")
    parser.add_argument("--pair", type=Path, help="sealed AX42 pair evidence")
    parser.add_argument("--campaign", type=Path, help="AX42 controller ledger and exported attempts")
    parser.add_argument("--attempt-directory", type=Path, help="controller attempt and checked transfer root")
    parser.add_argument("--build-directory", type=Path, help="exact recorded release build evidence")
    parser.add_argument("--passport", type=Path, help="frozen campaign passport for independent binding")
    parser.add_argument("--recorded-checker-directory", type=Path,
                        help="verify the archived analyzer named by an older passport during replay")
    parser.add_argument("--launcher-preflight", type=Path, help="sealed no-load launcher environment and tool probe")
    parser.add_argument("--protocol", type=Path, help="fixed protocol-01.json before measurement")
    parser.add_argument("--registration", type=Path, help="fixed attempt roster")
    parser.add_argument("--attempt-id", help="registered identity of the pair")
    parser.add_argument("--manifest-sha256", help="SHA-256 of the transferred pair manifest")
    parser.add_argument("--allow-local-calibration", action="store_true", help="allow explicit local calibration proof")
    parser.add_argument("--fixed-reference", type=Path, help="external schema v2 owner registration for --pair")
    parser.add_argument("--fixed-config", type=Path, help="preregistered schema v2 fixture configuration for --pair")
    parser.add_argument("--out", type=Path, help="new JSON report path")
    args = parser.parse_args(argv)
    if args.recorded_checker_directory and not args.passport:
        parser.error("--recorded-checker-directory requires the historical --passport")
    if args.launcher_preflight and not args.build_directory:
        parser.error("--launcher-preflight requires --build-directory")
    try:
        if args.fixed_reference or args.fixed_config:
            if not (args.pair and args.fixed_reference and args.fixed_config and args.attempt_id and
                    args.manifest_sha256) or any((args.campaign, args.protocol, args.registration,
                    args.section153_noop, args.section153_get, args.attempt_directory, args.build_directory,
                    args.passport, args.launcher_preflight)):
                parser.error("fixed replay requires --pair, --fixed-reference, --fixed-config, --attempt-id and --manifest-sha256")
            configured = read_json(args.fixed_config.read_bytes())
            spec = {**configured, "attempt_id": args.attempt_id, "group": "fixed-policy", "requires_gates": []}
            result = verify_pair(args.pair, spec, args.manifest_sha256, args.allow_local_calibration,
                                 fixed_reference_raw=args.fixed_reference.read_bytes())
        elif args.campaign:
            if not (args.protocol and args.registration and args.build_directory) or (args.section153_noop or
                args.section153_get or args.pair or args.attempt_id or args.manifest_sha256 or args.allow_local_calibration
                or args.attempt_directory
            ):
                parser.error("--campaign requires --protocol, --registration and --build-directory")
            if args.launcher_preflight and not args.passport:
                parser.error("a scoped campaign launcher probe requires --passport")
            result = verify_campaign(args.campaign, args.registration.read_bytes(), args.protocol.read_bytes(),
                                     args.build_directory, args.passport.read_bytes() if args.passport else None,
                                     args.recorded_checker_directory,
                                     args.launcher_preflight.read_bytes() if args.launcher_preflight else None)
        elif args.pair:
            if not (args.protocol and args.registration and args.attempt_id and args.manifest_sha256) or (
                args.section153_noop or args.section153_get
            ):
                parser.error("--pair requires --protocol, --registration, --attempt-id and --manifest-sha256")
            registration_raw = args.registration.read_bytes()
            register = verify_registration(registration_raw, args.protocol.read_bytes())
            attempts = {attempt["attempt_id"]: attempt for attempt in register["attempts"]}
            require(args.attempt_id in attempts, "pair is not preregistered")
            spec = attempts[args.attempt_id]
            if args.attempt_directory or args.build_directory:
                if not (args.attempt_directory and args.build_directory) or args.allow_local_calibration:
                    parser.error("checked transfer replay requires --attempt-directory and --build-directory")
                require(args.pair.resolve() == (args.attempt_directory / "archive/data/evidence").resolve(),
                        "pair evidence is outside the specified controller transfer")
                build, source, build_sha = verify_build(args.build_directory)
                summary = read_json(file_bytes(args.attempt_directory, "attempt-receipt.json"))
                passport_raw = args.passport.read_bytes() if args.passport else None
                if args.launcher_preflight and passport_raw is None:
                    parser.error("a scoped pair launcher probe requires --passport")
                launcher = (verify_launcher_preflight(args.launcher_preflight.read_bytes(), build, source, build_sha,
                                                      read_json(passport_raw)) if args.launcher_preflight else None)
                result = verify_exported_pair(args.attempt_directory, spec, build, source, build_sha,
                                              digest(registration_raw), summary, launcher)
                require(result["manifest_sha256"] == args.manifest_sha256, "pair manifest SHA-256 disagrees with transfer")
                if passport_raw is not None:
                    result["checked_passport_sha256"] = verify_passport(passport_raw, build, build_sha,
                                                                      digest(registration_raw), args.recorded_checker_directory)
                result["launcher_preflight"] = launcher
            else:
                require(args.passport is None, "a frozen passport requires checked-transfer input")
                result = verify_pair(args.pair, spec, args.manifest_sha256, args.allow_local_calibration)
            result.update(registration_sha256=digest(registration_raw), protocol_sha256=PROTOCOL_SHA256)
        elif args.launcher_preflight and not (args.section153_noop or args.section153_get):
            require(args.passport is None, "use a scoped pair or campaign to verify a launcher with an approved passport")
            build, source, build_sha = verify_build(args.build_directory)
            launcher = verify_launcher_preflight(args.launcher_preflight.read_bytes(), build, source, build_sha,
                                                 allow_observed_stop=True)
            result = {"status": "launcher_preflight_verified" if launcher["launcher_verified"] else "technical_stop",
                      "scope": "AX42 isolated no-load launcher",
                      "qualification": False, "issued_ids": 0, "checked_build_receipt_sha256": build_sha,
                      "launcher_preflight": launcher}
        else:
            if args.section153_noop is None or args.section153_get is None:
                parser.error("pass a sealed --pair or both §153 evidence directories")
            result = verify_section153(args.section153_noop, args.section153_get)
        if args.recorded_checker_directory:
            result["historical_authorization_replayed"] = True
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        result = {"status": "evidence_invalid", "qualification": False, "error": str(error)}
    try:
        if args.out:
            output_json(args.out, result)
        else:
            print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    except OSError as error:
        print(f"cannot save result: {error}", file=sys.stderr)
        return 2
    return 2 if result["status"] == "evidence_invalid" else 0


if __name__ == "__main__":
    raise SystemExit(main())

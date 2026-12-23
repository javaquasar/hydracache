"""Recount synthetic §217 GET events without importing the issuer or receipt adapter."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path


SECOND = 1_000_000_000
HORIZON = 32 * SECOND
MAX_ATTEMPTS = 100_000
WINDOWS = ("warmup_start_ns", "scored_start_ns", "release_end_ns", "drain_end_ns")
TIMES = ("scheduled_ns", "release_ns", "permit_ns", "sdk_start_ns", "reply_ns", "done_ns")
ROW_FIELDS = {"id", "slot", "owner_slot", "connection_generation", "outcome", *TIMES}
PHASE_FIELDS = {"key", "rate", "ladder_origin_ns", "windows", "observed_windows", "attempts",
                "stop_reason", "first_stop_ns", "issued", "expected_count"}
FAILURES = {"read_refusal", "timeout", "connection_error", "wrong_value", "missing_value"}
STOPS = FAILURES | {"release_missed", "active_limit", "attempt_limit", "drain_timeout",
                    "worker_failed", "external_stop", "clock_wait_error", "invalid_clock", "invalid_route",
                    "sample_count"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def uint(value):
    return type(value) is int and 0 <= value < 2**64


def exact_fields(value, fields, reason):
    require(type(value) is dict and value.keys() == fields, reason)


def boundaries(phase):
    planned, observed = phase["windows"], phase["observed_windows"]
    for window in (planned, observed):
        exact_fields(window, set(WINDOWS), "windows_schema")
    start = planned[WINDOWS[0]]
    require(observed[WINDOWS[0]] == start, "unobserved_start")
    require(uint(start) and start + HORIZON < 2**64, "invalid_window_start")
    times = (start, start + 2 * SECOND, start + HORIZON)
    last_observed = start
    missing = False
    for field, cut in zip(WINDOWS[:3], times):
        actual = observed[field]
        if actual is None:
            require(planned[field] is None, "unobserved_boundary")
            missing = True
        else:
            require(not missing and uint(actual) and uint(planned[field]) and planned[field] == cut and
                    actual >= max(cut, last_observed), "boundary_order")
            last_observed = actual
    drain = observed[WINDOWS[3]]
    require(planned[WINDOWS[3]] == drain, "drain_boundary_mismatch")
    if drain is not None:
        require(uint(drain) and uint(planned[WINDOWS[3]]) and drain >= last_observed,
                "drain_boundary_order")
    if phase["stop_reason"] in (None, "sample_count"):
        require(not missing and drain is not None, "missing_boundary")
        require(observed[WINDOWS[0]] == start and observed[WINDOWS[1]] < times[2],
                "late_boundary_observation")
    require(uint(phase["ladder_origin_ns"]) and phase["ladder_origin_ns"] <= start,
            "ladder_origin")
    return *times, drain


def pace(rate):
    exact_fields(rate, {"numerator", "denominator"}, "rate_schema")
    count_per_second, denominator = (rate[name] for name in ("numerator", "denominator"))
    require(all(uint(value) and value > 0 for value in (count_per_second, denominator)), "rate")
    period_num = SECOND * denominator
    period_den = count_per_second
    # round(i * period) < horizon iff i * period < horizon - 1/2.
    rounded_count = -(-((2 * HORIZON - 1) * period_den) // (2 * period_num))
    nominal_count = -(-(HORIZON * period_den) // period_num)

    def offset(ordinal):
        whole, remainder = divmod(ordinal * period_num, period_den)
        return whole + (2 * remainder >= period_den)

    return offset, rounded_count, nominal_count


def timing(row, cutoff, drain, stopped):
    stamps = [row[name] for name in TIMES]
    required = stamps[:3]
    require(all(uint(value) for value in required), "start_times")
    observed = [value for value in stamps if value is not None]
    require(all(uint(value) for value in observed) and
            observed == sorted(observed), "attempt_time_order")
    scheduled, release, permit, sdk, reply, done = stamps
    require(scheduled < cutoff and permit < cutoff, "attempt_at_or_after_cutoff")
    require(sdk is None or sdk < cutoff, "sdk_at_or_after_cutoff")
    if drain is not None:
        require(observed[-1] <= drain, "attempt_after_drain")
    outcome = row["outcome"]
    if done is None:
        require(outcome is None and (reply is None or sdk is not None), "unresolved_outcome")
    elif outcome is None:
        require(stopped and sdk is None and reply is None, "terminal_outcome_missing")
    else:
        require(sdk is not None and reply is not None and permit < reply, "terminal_time_missing")
        require(type(outcome) is str and (outcome == "ok" or outcome in FAILURES),
                "terminal_outcome")
    return scheduled, permit, reply, done


def audit(phase, *, generations, expected_key=None, expected_rate=None, ladder_origin=None,
          round_robin_slots=False):
    exact_fields(phase, PHASE_FIELDS, "phase_schema")
    key = phase["key"]
    keys = {f"{size}-{mode}" for size in (128, 4096)
            for mode in ("inflight_1", "util_50", "util_80")}
    require(type(key) is str and key in keys, "key")
    require(expected_key is None or key == expected_key, "key_mismatch")
    require(len(generations) == 3 and all(uint(value) and value > 0 for value in generations),
            "expected_generations")
    stop = phase["stop_reason"]
    require(stop is None or (type(stop) is str and stop in STOPS), "stop_reason")
    first_stop = phase["first_stop_ns"]
    require((first_stop is None if stop is None else uint(first_stop)), "first_stop_time")
    start, scored_start, cutoff, drain = boundaries(phase)
    if ladder_origin is not None:
        require(phase["ladder_origin_ns"] == ladder_origin, "ladder_origin_mismatch")

    rate = phase["rate"]
    closed_loop = key.endswith("-inflight_1")
    if closed_loop:
        require(rate is None and expected_rate is None, "c1_rate")
    else:
        offset, rounded_count, nominal_count = pace(rate)
        if expected_rate is not None:
            require((rate["numerator"], rate["denominator"]) == tuple(expected_rate),
                    "rate_mismatch")

    rows = phase["attempts"]
    require(type(rows) is list and len(rows) <= MAX_ATTEMPTS, "attempt_limit")
    require(uint(phase["issued"]) and phase["issued"] == len(rows), "issued_count")
    declared = phase["expected_count"]
    require(uint(declared), "expected_count")
    by_id = {}
    terminal_order = []
    unresolved = set()
    outcomes = Counter()
    depths = Counter()
    for row in rows:
        exact_fields(row, ROW_FIELDS, "attempt_schema")
        request_id = row["id"]
        require(uint(request_id) and request_id < MAX_ATTEMPTS and request_id not in by_id,
                "attempt_id")
        slot = row["slot"]
        require(uint(slot) and slot < len(generations) and uint(row["owner_slot"]) and
                slot == row["owner_slot"], "attempt_owner")
        if round_robin_slots:
            require(slot == request_id % len(generations), "fixture_owner_order")
        generation = row["connection_generation"]
        require(uint(generation) and generation == generations[slot], "attempt_generation")
        _, permit, _, done = timing(row, cutoff, drain, stop is not None)
        if row["release_ns"] >= scored_start:
            observed_score = phase["observed_windows"]["scored_start_ns"]
            require(uint(observed_score) and observed_score <= row["release_ns"],
                    "unobserved_scored_release")
        by_id[request_id] = row
        depths[permit] += 1
        if done is None:
            require(drain is None, "unresolved_at_drain")
            unresolved.add(request_id)
        else:
            require(not unresolved, "terminal_after_unresolved_suffix")
            terminal_order.append(request_id)
            outcomes[row["outcome"] or "not_started"] += 1
            depths[done] -= 1
    require(by_id.keys() == set(range(len(rows))), "id_gap")

    previous_due = start
    previous_permit = start
    warmup = 0
    scored = 0
    drain_replies = 0
    latencies = []
    for request_id in range(len(rows)):
        row = by_id[request_id]
        due = previous_due if closed_loop else start + offset(request_id)
        permit, reply, done = (row[name] for name in ("permit_ns", "reply_ns", "done_ns"))
        require(due == row["scheduled_ns"] and permit >= previous_permit, "schedule")
        if not closed_loop:
            require(permit < start + offset(request_id + 1), "missed_release")
        if due < scored_start:
            warmup += 1
        else:
            scored += 1
            if row["outcome"] == "ok":
                latencies.append(reply - due)
                drain_replies += reply >= cutoff
        previous_permit = permit
        previous_due = done
        if closed_loop and request_id + 1 < len(rows):
            require(row["outcome"] == "ok", "c1_started_after_failed_or_missing_terminal")

    if closed_loop:
        if stop in (None, "sample_count"):
            require(previous_due is not None and previous_due >= cutoff, "c1_missing_last_start")
            require(declared == len(rows), "c1_expected_count")
        else:
            require(len(rows) <= declared <= len(rows) + 1, "c1_expected_count")
            if declared > len(rows):
                require(previous_due is not None and previous_due < cutoff, "c1_overstated_due_count")
    else:
        require(declared == rounded_count and len(rows) <= rounded_count, "r8_expected_count")
        if nominal_count > MAX_ATTEMPTS or rounded_count > MAX_ATTEMPTS:
            require(stop == "attempt_limit" and not rows, "r8_attempt_limit")
        if stop in (None, "sample_count"):
            require(len(rows) == rounded_count, "r8_missing_last_start")

    depth = peak = 0
    for stamp in sorted(depths):
        depth += depths[stamp]
        peak = max(peak, depth)
    require(depth == len(unresolved) and peak <= (1 if closed_loop else 1_024), "active_depth")
    failures = [row for row in rows
                if row["done_ns"] is not None and row["outcome"] in FAILURES]
    if stop is None:
        require(not failures and not unresolved, "unreported_stop")
        require(warmup > 0 and scored >= 10_000, "sample_count")
    else:
        # Either completion order or reply order can differ from terminal timestamp order.
        # Binding the stop to the earliest failed done also bounds admission and SDK starts.
        require(all(first_stop <= row["done_ns"] for row in failures), "stop_after_failed_terminal")
        require(not rows or previous_permit <= first_stop, "permit_after_stop")
        require(all(row["sdk_start_ns"] is None or row["sdk_start_ns"] <= first_stop
                    for row in rows), "sdk_start_after_stop")
    if stop in FAILURES:
        matching = [row for row in failures if row["outcome"] == stop]
        require(matching, "missing_failure_outcome")
        require(any(row["reply_ns"] <= first_stop <= row["done_ns"] for row in matching),
                "stop_outside_failure_interval")
    if stop == "sample_count":
        require(drain is not None and not failures and not unresolved and
                outcomes["ok"] == len(rows) and (warmup == 0 or scored < 10_000),
                "sample_count_stop_mismatch")
    rank = scored - scored // 100 if stop is None else None
    if rank is not None:
        latencies.sort()
    return {
        "status": "complete" if stop is None else "stopped",
        "key": key,
        "issued": len(rows),
        "completed": len(terminal_order),
        "unresolved": len(unresolved),
        "expected_count": declared,
        "warmup_starts": warmup,
        "scored_starts": scored,
        "rank": rank,
        "diagnostic_p99_ns": latencies[rank - 1] if rank is not None else None,
        "scored_replies_in_drain": drain_replies,
        "peak_active": peak,
        "reordered_completions": terminal_order != sorted(terminal_order),
        "outcomes": dict(outcomes),
        "stop_reason": stop,
        "first_stop_ns": first_stop,
    }


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_field")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("nonfinite_json_number")


def decode(raw):
    return json.loads(raw, object_pairs_hook=_unique_pairs,
                      parse_constant=_invalid_constant)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", type=Path)
    parser.add_argument("--generations", type=int, nargs=3, required=True)
    parser.add_argument("--key")
    parser.add_argument("--rate", type=int, nargs=2)
    parser.add_argument("--ladder-origin-ns", type=int)
    parser.add_argument("--round-robin-slots", action="store_true")
    parser.add_argument("--expect-stop", choices=sorted(STOPS))
    args = parser.parse_args()
    try:
        raw = args.phase.read_bytes()
        result = audit(decode(raw), generations=args.generations, expected_key=args.key,
                       expected_rate=args.rate, ladder_origin=args.ladder_origin_ns,
                       round_robin_slots=args.round_robin_slots)
        require(result["stop_reason"] == args.expect_stop, "unexpected_stop_state")
        result["phase_sha256"] = sha256(raw).hexdigest()
    except (OSError, ValueError, UnicodeError, RecursionError) as error:
        print(json.dumps({"status": "refused", "reason": str(error)}))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

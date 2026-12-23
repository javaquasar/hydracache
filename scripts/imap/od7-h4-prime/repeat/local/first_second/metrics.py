"""Offline §6.1.3е metrics for the fixed, full-rate Linux GET schedule.

SDK events use the phase Instant clock; producer inputs use producer offsets from
the monotonic schedule origin. Cross-clock durations have bounds, in nanoseconds.
The archive and its planned slot assignments are verified by the caller.
"""

from collections import Counter
from fractions import Fraction


HALF_SECOND = 500_000_000
SECOND = 2 * HALF_SECOND
FIRST_IDS = 1024
NATIVE_IN_FLIGHT_LIMIT = 1024
FULL_RATE = 1745.185762579507
SLOTS = (0, 1, 2)
LEADER = 2  # Registered owner map of §§163–165
FOLLOWERS = (0, 1)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def deadline(ident):
    # Rust Duration::from_secs_f64 rounds the f64 seconds to nanoseconds.
    return round(Fraction.from_float(ident / FULL_RATE) * SECOND)


def by_id(rows):
    indexed = {}
    for row in rows:
        ident = row["id"]
        require(type(ident) is int and ident >= 0 and ident not in indexed,
                "invalid or duplicate ID")
        indexed[ident] = row
    return indexed


def ordered_times(*times):
    return all(type(t) is int and t >= 0 for t in times) and times == tuple(sorted(times))


def clock_bounds(clock):
    origin = clock["start_mono_ns"]
    left = clock["bridge_before_ns"] + clock["start_lead_ns"] - origin
    right = clock["bridge_after_ns"] + clock["start_lead_ns"] - origin
    require(left <= 0 <= right and left + right in (0, 1), "invalid clock bracket")
    return left, right


def reconcile_queue(rows, end, window):
    """Check the native permit/reap queue separately from SDK occupancy."""
    events = []
    for row in rows:
        permit, reap = row["permit_ns"], row["reap_ns"]
        time = row["released_ns"] if permit is None else permit
        events.append((row["release_sequence"], time, row, False))
        if reap is not None:
            events.append((row["reap_sequence"], reap, row, True))
    require(all(type(event[0]) is int for event in events), "invalid coordinator sequence")
    events.sort(key=lambda event: event[0])
    active, peak, previous = set(), 0, 0
    boundary_depths = {0}
    for sequence, (actual, time, row, reaping) in enumerate(events):
        require(actual == sequence and time >= previous, "invalid coordinator sequence or time")
        previous = time
        ident = row["id"]
        if reaping:
            require(ident in active, "reap before permit")
            active.remove(ident)
        elif row["permit_ns"] is not None:
            active.add(ident)
            row["queue_depth_after_permit"] = len(active)
        elif row["issue_kind"] == "in_flight_limit":
            require(row["limit"] == len(active) == NATIVE_IN_FLIGHT_LIMIT, "refusal at wrong queue depth")
        peak = max(peak, len(active))
        if time < end:
            boundary_depths = {len(active)}
        elif time == end:
            boundary_depths.add(len(active))
    require(not active and peak == window["phase"]["peak_active"] and
            window["active_at_window_end"] in boundary_depths, "coordinator queue imbalance")


def operation(attempt, release, reap, clock, bounds, end, elapsed):
    ident = attempt["id"]
    due = attempt["scheduled_ns"]
    emit, receive = release["producer_release_ns"], release["ticket_receive_ns"]
    origin = clock["start_mono_ns"]
    released, permit, worker, done = (attempt[k] for k in
                                      ("released_ns", "permit_ns", "worker_start_ns", "done_ns"))
    primary = attempt["primary"]
    start, reply = primary["start_ns"], primary["reply_ns"]
    issue = attempt["issue"] or primary["issue"]
    slot = attempt["owner_slot"]
    left, right = bounds
    require(type(release["sequence"]) is int, f"invalid release sequence for ID {ident}")
    require(type(due) is int and due == deadline(ident) and
            release["deadline_mono_ns"] == origin + due, f"invalid deadline for ID {ident}")
    require(ordered_times(due, emit) and ordered_times(due, receive, released, end) and
            release["producer_release_mono_ns"] == origin + emit and receive + right >= emit,
            f"invalid producer timeline for ID {ident}")
    reaped, reap_sequence = (None, None) if reap is None else (reap["reaped_ns"], reap["sequence"])
    if permit is None:
        require(issue and slot is None and reap is None and
                all(value is None for value in (worker, start, reply, done)),
                f"missing admission or unexpected SDK event for ID {ident}")
    else:
        require(ordered_times(released, permit, end) and
                ordered_times(permit, done, reaped, elapsed),
                f"invalid permit or completion for ID {ident}")
        require(slot in SLOTS and type(slot) is int and slot == attempt.get("endpoint_slot"),
                f"invalid slot for ID {ident}")
        observed = [value for value in (worker, start, reply) if value is not None]
        require(ordered_times(permit, *observed, done) and
                (start is None or worker is not None) and (reply is None or start is not None)
                and (issue or None not in (worker, start, reply)),
                f"invalid SDK timeline for ID {ident}")
    return dict(id=ident, slot=slot, scheduled_ns=due,
                producer_release_ns=emit, producer_release_mono_ns=origin + emit,
                ticket_receive_ns=receive, released_ns=released, permit_ns=permit,
                worker_start_ns=worker, start_ns=start, reply_ns=reply, done_ns=done,
                reap_ns=reaped, release_sequence=release["sequence"], reap_sequence=reap_sequence,
                issue_kind=issue["kind"] if issue else None, limit=issue.get("limit") if issue else None,
                connection_lane=attempt.get("connection_lane"),
                producer_lag_ns=emit - due,
                producer_to_ticket_min_ns=max(0, receive - emit + left),
                producer_to_ticket_max_ns=receive - emit + right,
                total_ns=reply - due if reply is not None else None,
                sdk_ns=reply - start if reply is not None else None,
                before_sdk_ns=start - due if start is not None else None)


def phase_rows(window):
    phase, clock = window["phase"], window["clock"]
    planned, end, elapsed = phase["planned"], window["window_end_ns"], phase["elapsed_ns"]
    require(type(planned) is int and planned > 0 and ordered_times(end, elapsed),
            "invalid phase extent")
    attempts = by_id(phase["attempts"])
    releases = by_id(window["releases"])
    reaps = by_id(window["reaps"])
    require(attempts.keys() == releases.keys() and reaps.keys() <= attempts.keys() and
            sorted(attempts) == list(range(len(attempts))) and len(attempts) <= planned,
            "attempts and releases must share the contiguous planned ID prefix")
    bounds = clock_bounds(clock)
    rows = [operation(attempts[i], releases[i], reaps.get(i), clock, bounds, end, elapsed)
            for i in range(len(attempts))]
    for previous, current in zip(rows, rows[1:]):
        require(previous["producer_release_ns"] <= current["producer_release_ns"] and
                previous["release_sequence"] < current["release_sequence"],
                "producer releases out of ID order")
    require(all(row["issue_kind"] != "in_flight_limit" for row in rows[:-1]),
            "in-flight refusal did not end issuance")
    failed = {r["id"] for r in rows if r["issue_kind"] is not None}
    failure_id = phase["first_failure_id"]
    terminal = window["timer"]["producer_terminal"]
    require((failure_id in failed) if failed else failure_id is None,
            "phase failure ID disagrees with attempted outcomes")
    require(not window["passed"] or
            (len(rows) == planned and not failed and terminal == "completed"), "incomplete passing phase")
    require(len(rows) == planned or failed or terminal != "completed" or window["stop_reason"],
            "unexplained cutoff")
    reconcile_queue(rows, end, window)
    return rows, bounds


def nearest_rank(rows, field):
    rank = (99 * len(rows) + 99) // 100
    return (rank, sorted(rows, key=lambda row: (row[field], row["id"]))[rank - 1]) if rank else (0, None)


def p99_operation(row, phase_rows):
    if row is None:
        return None
    start, reply = row["start_ns"], row["reply_ns"]
    # The earlier calls are phase-wide and selected by SDK start time, not by ID.
    overlapping = [r for r in phase_rows if r["slot"] == row["slot"] and
                   r["start_ns"] is not None and r["start_ns"] < start and
                   (r["reply_ns"] is None or r["reply_ns"] > start)]
    ends = [min(reply, r["reply_ns"] if r["reply_ns"] is not None else reply)
            for r in overlapping]
    visible = {key: value for key, value in row.items()
               if key not in ("release_sequence", "reap_sequence", "limit", "issue_kind")}
    visible.update(
        ticket_to_release_ns=row["released_ns"] - row["ticket_receive_ns"],
        release_to_permit_ns=row["permit_ns"] - row["released_ns"],
        permit_to_worker_ns=row["worker_start_ns"] - row["permit_ns"],
        worker_to_sdk_ns=start - row["worker_start_ns"],
        reply_to_done_ns=row["done_ns"] - reply,
        done_to_reap_ns=row["reap_ns"] - row["done_ns"],
        earlier_sdk_overlap=dict(
            ids=sorted(r["id"] for r in overlapping),
            count=len(overlapping),
            union_ns=max(ends, default=start) - start,
            sum_ns=sum(end - start for end in ends),
            unresolved=sum(r["reply_ns"] is None for r in overlapping),
        ),
    )
    return visible


def summarize_cohort(rows, expected, phase_rows):
    good = [r for r in rows if r["issue_kind"] is None]
    rank, p99 = nearest_rank(good, "total_ns")
    _, sdk = nearest_rank(good, "sdk_ns")
    _, before = nearest_rank(good, "before_sdk_ns")
    _, producer = nearest_rank(rows, "producer_lag_ns")
    return dict(expected=expected, observed=len(rows), successful=len(good),
                unavailable=expected - len(rows) if expected is not None else None,
                complete=expected == len(good) if expected is not None else None,
                failures=dict(Counter(r["issue_kind"] for r in rows if r["issue_kind"] is not None)),
                after_1s=sum(r["reply_ns"] is not None and r["reply_ns"] > SECOND for r in rows),
                successful_after_1s=sum(r["reply_ns"] > SECOND for r in good),
                p99_rank=rank, p99_total_ns=p99["total_ns"] if p99 else None,
                p99_sdk_ns=sdk["sdk_ns"] if sdk else None,
                p99_before_sdk_ns=before["before_sdk_ns"] if before else None,
                p99_producer_lag_ns=producer["producer_lag_ns"] if producer else None,
                p99_operation=p99_operation(p99, phase_rows))


def cohort(rows, expected, phase_rows):
    result = summarize_cohort(rows, expected, phase_rows)
    # The raw trace never assigns a slot to requests refused before admission or
    # to the unattempted suffix. Their counts remain in the aggregate.
    slots_complete = expected == len(rows) and all(r["slot"] is not None for r in rows)
    result["by_slot"] = {}
    for slot in SLOTS:
        group = [r for r in rows if r["slot"] == slot]
        result["by_slot"][str(slot)] = summarize_cohort(
            group, len(group) if slots_complete else None, phase_rows)
    return result


def event_window(rows, begin, end):
    """Use end-inclusive event cuts and half-open SDK lifetimes [start, reply)."""
    def in_window(time):
        return time is not None and (time > begin or time == begin == 0) and time <= end

    inputs = starts = replies = pending_begin = 0
    oldest_start = None
    deltas = Counter()
    for row in rows:
        emit, start, reply = row["producer_release_ns"], row["start_ns"], row["reply_ns"]
        inputs += in_window(emit)
        if start is None:
            continue
        if begin and start <= begin and (reply is None or reply > begin):
            pending_begin += 1
        if start <= end and (reply is None or reply > end):
            oldest_start = start if oldest_start is None else min(oldest_start, start)
        if in_window(start):
            starts += 1
            deltas[start] += 1
        if in_window(reply):
            replies += 1
            deltas[reply] -= 1
    pending = peak = pending_begin
    for time in sorted(deltas):
        pending += deltas[time]
        require(pending >= 0, "negative SDK occupancy")
        peak = max(peak, pending)
    require(pending == pending_begin + starts - replies and
            (pending > 0) == (oldest_start is not None), "SDK occupancy imbalance")
    return dict(producer_inputs=inputs, starts=starts, replies=replies,
                pending_at_begin=pending_begin, pending=pending,
                pending_oldest_age_ns=end - oldest_start if oldest_start is not None else None,
                peak_pending=peak, deficit=starts - replies)


def event_series(rows, observed_end):
    groups = {str(slot): [r for r in rows if r["slot"] == slot] for slot in SLOTS}
    windows = []
    first_second = []
    for begin in range(0, max(SECOND, observed_end), HALF_SECOND):
        end = begin + HALF_SECOND
        bound = min(end, observed_end)
        available = begin < observed_end or begin == observed_end == 0
        all_events = event_window(rows, begin, bound) if available else None
        by_slot = {slot: event_window(items, begin, bound) for slot, items in groups.items()} if available else None
        record = dict(begin_ns=begin, end_ns=end, observed_end_ns=bound if available else None,
                      complete=available and bound == end, all=all_events, by_slot=by_slot)
        if available:
            unassigned = all_events["producer_inputs"] - sum(
                item["producer_inputs"] for item in by_slot.values())
            all_events["producer_inputs_without_slot"] = unassigned
            windows.append(record)
            for key in ("starts", "replies", "pending_at_begin", "pending", "deficit"):
                require(sum(g[key] for g in by_slot.values()) == all_events[key], f"{key} slot imbalance")
            if len(windows) > 1:
                previous = windows[-2]
                for left, right in [(previous["all"], all_events)] + [
                    (previous["by_slot"][slot], by_slot[slot]) for slot in groups
                ]:
                    require(left["pending"] == right["pending_at_begin"], "SDK boundary imbalance")
        if end <= SECOND:
            first_second.append(record)
    return first_second, windows


def accumulation(windows):
    full = [w for w in windows if w["complete"]]
    groups = ("all", *map(str, SLOTS))
    periods = {group: [] for group in groups}
    first_sustained = {group: None for group in groups}
    first_joint = dict(with_leader_growth=None, without_leader_growth=None)
    previous = {group: 0 for group in groups}
    for w in full:
        begin, end = w["begin_ns"], w["end_ns"]
        deficits = {group: values["deficit"] for group, values in
                    [("all", w["all"]), *w["by_slot"].items()]}
        for group, deficit in deficits.items():
            state = "growth" if deficit > 0 else "decline" if deficit < 0 else "steady"
            episodes = periods[group]
            if episodes and episodes[-1]["state"] == state:
                episodes[-1]["end_ns"] = end
            else:
                episodes.append(dict(state=state, begin_ns=begin, end_ns=end))
            if first_sustained[group] is None and deficit > 0 and previous[group] > 0:
                first_sustained[group] = dict(begin_ns=begin - HALF_SECOND, confirmed_at_ns=end)
        if all(deficits[str(slot)] > 0 for slot in FOLLOWERS):
            leader = deficits[str(LEADER)]
            key = "with_leader_growth" if leader > 0 else "without_leader_growth"
            if first_joint[key] is None:
                first_joint[key] = dict(begin_ns=begin, end_ns=end, leader_deficit=leader,
                                        leader_replies=w["by_slot"][str(LEADER)]["replies"])
        previous = deficits
    sustained_slots = [(event["confirmed_at_ns"], int(slot), event) for slot, event
                       in first_sustained.items() if slot != "all" and event is not None]
    first = None
    if sustained_slots:
        _, slot, event = min(sustained_slots)
        first = dict(slot=slot, **event)
    return dict(full_windows=len(full), leader_slot=LEADER, follower_slots=list(FOLLOWERS),
                first_sustained=first, first_sustained_by_group=first_sustained,
                episodes_by_group=periods, first_joint_follower_growth=first_joint)


def calculate_phase(window, warmup):
    rows, (left, right) = phase_rows(window)
    phase, end = window["phase"], window["window_end_ns"]
    elapsed, planned = phase["elapsed_ns"], phase["planned"]
    if warmup:
        cohorts = {"all": cohort(rows, planned, rows)}
    else:
        expected_before_1s = 0
        expected_before_half = 0
        for ident in range(planned):
            due = deadline(ident)
            if due >= SECOND:
                break
            expected_before_1s += 1
            expected_before_half += due < HALF_SECOND
        first_count = min(planned, FIRST_IDS)
        cohorts = dict(
            first_1024=cohort(rows[:first_count], first_count, rows),
            scheduled_lt_1s=cohort([r for r in rows if r["scheduled_ns"] < SECOND],
                                  expected_before_1s, rows),
            scheduled_0_500ms=cohort([r for r in rows if r["scheduled_ns"] < HALF_SECOND],
                                    expected_before_half, rows),
            scheduled_500ms_1s=cohort([r for r in rows if HALF_SECOND <= r["scheduled_ns"] < SECOND],
                                    expected_before_1s - expected_before_half, rows),
        )
    first_second, series = event_series(rows, end)
    replies = [r["reply_ns"] for r in rows if r["reply_ns"] is not None]
    last_reply = max(replies, default=None)
    first_emit = min((r["producer_release_mono_ns"] for r in rows), default=None)
    drain_inputs = sum(r["producer_release_ns"] > end for r in rows)
    drain_starts = sum(r["start_ns"] is not None and r["start_ns"] > end for r in rows)
    drain_replies = sum(t > end for t in replies)
    for key, expected in (
        ("producer_inputs", len(rows) - drain_inputs),
        ("starts", sum(r["start_ns"] is not None for r in rows) - drain_starts),
        ("replies", len(replies) - drain_replies),
    ):
        require(sum(w["all"][key] for w in series) == expected, f"{key} issuance coverage")
    failures = [dict(id=r["id"], kind=r["issue_kind"], slot=r["slot"], limit=r["limit"])
                for r in rows if r["issue_kind"] is not None]
    return dict(planned=planned, observed_attempts=len(rows), window_end_ns=end, elapsed_ns=elapsed,
                drain_ns=elapsed-end,
                producer_inputs_after_window_end=drain_inputs, sdk_starts_after_window_end=drain_starts,
                sdk_replies_after_window_end=drain_replies,
                cutoff=dict(unavailable=planned-len(rows), first_unavailable_id=len(rows) if len(rows) < planned else None,
                            failure_id=phase["first_failure_id"], failures=failures,
                            producer_terminal=window["timer"]["producer_terminal"],
                            stop_reason=window["stop_reason"]),
                native_passed=window["passed"], clock_start_mono_ns=window["clock"]["start_mono_ns"],
                clock_bridge=dict(origin_left_ns=left, origin_right_ns=right),
                first_producer_release_mono_ns=first_emit, last_reply_ns=last_reply,
                cohorts=cohorts, first_second_windows=first_second, half_second_windows=series,
                accumulation=accumulation(series))


def phase_gap(warmup, measurement):
    if warmup is None or measurement is None or warmup["last_reply_ns"] is None:
        return None
    left, right = (warmup["clock_bridge"][k] for k in ("origin_left_ns", "origin_right_ns"))
    last = warmup["clock_start_mono_ns"] + warmup["last_reply_ns"]

    def gap(target):
        return None if target is None else dict(min_ns=target - last - right, max_ns=target - last - left)

    return dict(planned_gap_ns=gap(measurement["clock_start_mono_ns"]),
                actual_gap_ns=gap(measurement["first_producer_release_mono_ns"]))


def calculate(block: dict) -> dict:
    """Calculate descriptive metrics from one evidence/block-NNN.json object."""
    phases = {}
    for name in ("warmup", "measurement"):
        window = block[name]
        phases[name] = calculate_phase(window, name == "warmup") if window is not None else None
    return dict(index=block["index"], arm=block["arm"], native_passed=block["passed"],
                **phases, warmup_to_measurement=phase_gap(phases["warmup"], phases["measurement"]))

"""OD-7 §212 full diagnostic cycle on virtual monotonic clocks."""

from bisect import bisect_left, bisect_right
from copy import deepcopy
from fractions import Fraction
from hashlib import sha256
import json
import re
import struct


SECOND = 1_000_000_000
STEP = 2_500_000
ROUND = 6 * STEP
FIRST = 2_500_000_000
RPC = 100_000_000
WARM = 2 * SECOND
WINDOW = 30 * SECOND
LADDER_WINDOW = 40 * SECOND
MIN_SAMPLES = 10_000
LIMIT = 32
SLOTS = 100_000
ACTIVE_LIMIT = 1024
RESERVE = 64 * 1024 * 1024
R11_OWNERS = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
EDGES = ((0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1))
STAGES = {"preflight": 6, "warmup": 12, "measurement": 6 * 1667}
KEYS = tuple(f"{size}-{point}" for size in (128, 4096)
             for point in ("inflight_1", "util_50", "util_80"))
CANONICAL = "write-128-util_50"
LABELS = ("idle", CANONICAL, *("read-" + key for key in KEYS))
IDENTITY = ("registration_sha256", "executable_sha256", "machine_id_sha256", "boot_id_sha256")
GET_FIELDS = ("id", "scheduled_ns", "permit_ns", "reply_ns", "done_ns", "outcome")
PROBE_FIELDS = ("id", "from", "to", "planned_ns", "sent_ns", "received_ns",
                "request_hex", "response_hex", "issue")


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def uint(value):
    return type(value) is int and value >= 0


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return sha256(encode(value)).hexdigest()


def same(actual, expected):
    return encode(actual) == encode(expected)


def tagged(name):
    return sha256(("od7-vclock-212/" + name).encode()).hexdigest()


def is_hash(value):
    return type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def example_registration(**overrides):
    result = {
        **{key: tagged(key) for key in IDENTITY},
        "scope": "pilot", "clock": "virtual_monotonic_ns", "attempt": 1,
        "valid_from_ns": SECOND, "expires_ns": 900 * SECOND,
        "rtt_us": 200, "route": "owner", "sdk": "E",
        "seed": 75007, "max_read_wait_ms": 500, "readiness_ms": 750,
        "roster": [
            {"slot": i, "node_id": 41 + i, "generation": 1, "pid": 2100 + i,
             "birth": 6000 + i, "certificate_sha256": tagged(f"certificate-{i}")}
            for i in range(3)
        ],
        "r11": {"leader": 43, "term": 1, "epoch": 3, "connections": [41, 42, 43],
                "owners_sha256": R11_OWNERS},
        **overrides,
    }
    if "registration_sha256" not in overrides:
        cohort = [result[k] for k in ("scope", "rtt_us", "route", "attempt", "valid_from_ns")]
        if cohort != ["pilot", 200, "owner", 1, SECOND]:
            result["registration_sha256"] = tagged(str(cohort))
    return result


def verify_observation(snapshot):
    need(type(snapshot) is dict and snapshot.keys() == {"roster", "r11"}, "r11_boundary_receipt")
    roster, r11 = snapshot["roster"], snapshot["r11"]
    need(type(roster) is list and len(roster) == 3, "r11_roster")
    for slot, member in enumerate(roster):
        need(member.keys() == {"slot", "node_id", "generation", "pid", "birth", "certificate_sha256"}
             and same(member["slot"], slot)
             and all(uint(member[k]) and member[k] > 0 for k in ("node_id", "generation", "pid", "birth"))
             and is_hash(member["certificate_sha256"]), "r11_member")
    for field in ("node_id", "pid", "certificate_sha256"):
        need(len({member[field] for member in roster}) == 3, "r11_duplicate_member")
    need(r11.keys() == {"leader", "term", "epoch", "connections", "owners_sha256"}
         and all(uint(r11[k]) and r11[k] > 0 for k in ("leader", "term", "epoch"))
         and is_hash(r11["owners_sha256"]) and type(r11["connections"]) is list
         and all(uint(node) and node > 0 for node in r11["connections"]), "r11_boundary_receipt")


def validate_registration(registration):
    need(all(is_hash(registration[k]) for k in IDENTITY), "registration_identity")
    need(same([registration["clock"], registration["sdk"], registration["seed"],
               registration["max_read_wait_ms"], registration["readiness_ms"]],
              ["virtual_monotonic_ns", "E", 75007, 500, 750]), "registration_profile")
    need(registration["scope"] in ("pilot", "expanded"), "separate_cost_registration")
    need(type(registration["rtt_us"]) is int and registration["rtt_us"] in (200, 500, 1000)
         and registration["route"] in ("owner", "non_owner"), "registration_network")
    if registration["scope"] == "pilot":
        need((registration["rtt_us"], registration["route"]) == (200, "owner"), "pilot_profile")
    start, expire, attempt = (registration[k] for k in ("valid_from_ns", "expires_ns", "attempt"))
    need(all(map(uint, (start, expire, attempt))) and start < expire and attempt > 0,
         "registration_lifetime")
    verify_observation({k: registration[k] for k in ("roster", "r11")})
    r11 = registration["r11"]
    nodes = [member["node_id"] for member in registration["roster"]]
    need(same(r11, dict(leader=nodes[2], term=1, epoch=3, connections=nodes, owners_sha256=R11_OWNERS)),
         "r11_topology")


def reservation(windows, incomplete_stages=0):
    """Reserve each issued phase for all six directions, even a stopped prefix."""
    need(uint(windows) and uint(incomplete_stages) and incomplete_stages < 3, "capacity_shape")
    return dict(per_direction=[3 * windows + incomplete_stages] * len(EDGES), limit=LIMIT)


def cost_reservation(modes):
    """Plan a separate cost registration. U and A issue no phases."""
    need(all(mode in ("U", "A", "P") for mode in modes), "cost_mode")
    return reservation(modes.count("P"))


def rank(values, percent=99):
    return sorted(values)[(len(values) * percent + 99) // 100 - 1]


def offset(index, rate):
    value = Fraction(index * SECOND, rate)
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def slot_counts(rate, duration=WARM + WINDOW):
    """Count both the conservative ceiling and slots after nanosecond rounding."""
    count = -(-(rate * duration) // SECOND)
    rounded = count
    while rounded and offset(rounded - 1, rate) >= duration:
        rounded -= 1
    while offset(rounded, rate) < duration:
        rounded += 1
    return count, rounded


def wire(run, ordinal, loaded, reply):
    return struct.pack(">8sQQBBBB36x", b"OD7RTTv1", run, ordinal, *EDGES[ordinal % 6],
                       loaded, reply).hex()


def make_probes(stage, run, start, loaded, fault):
    probes = []
    sent = start
    for ordinal in range(STAGES[stage]):
        planned = start + FIRST + ordinal * STEP if stage == "measurement" else start
        if stage == "measurement":
            sent = planned
            if fault == "late" and ordinal == 1:
                sent += 1
            if fault == "missed_round" and ordinal == 1:
                return probes, [ordinal, planned + ROUND, "missed_round"]
            if fault == "direction_busy" and ordinal == 6:
                return probes, [ordinal, planned, "direction_busy"]
        # Chosen model reply times are independent of the configured network parameter.
        delay = 1 if fault == "below_idle_floor" else 1_200_000
        if fault == "direction_busy" and ordinal == 0:
            delay = ROUND + 1
        issue = None
        response = wire(run, ordinal, loaded, True)
        if ordinal == STAGES[stage] - 1:
            if fault == "rpc_timeout":
                delay, issue, response = RPC, fault, ""
            if fault == "wrong_reply":
                issue, response = fault, response[:-2] + "ff"
        received = sent + delay
        probes.append([ordinal, *EDGES[ordinal % 6], planned, sent, received,
                       wire(run, ordinal, loaded, False), response, issue])
        sent = received
    if stage == "measurement" and fault == "disabled_after_last":
        return probes, [len(probes), start + WINDOW - 1, "disabled"]
    return probes, None


def read_probes(body, stage, run, start, end, loaded, rtt_us):
    need(type(body["probes"]) is list and same(body["run"], run)
         and same(body["loaded"], loaded) and same(body["wire_version"], 1)
         and body["source"] == "model_authenticated_r9_v1", "r9_scope")
    previous = [start] * len(EDGES)
    durations = [[] for _ in EDGES]
    from_plan = []
    first, last, last_sent = end, start, start
    latest = 0
    terminal_stop = None
    for ordinal, row in enumerate(body["probes"]):
        actual_id, sender, receiver, planned, sent, received, req, resp, issue = row
        edge = ordinal % 6
        due = start + FIRST + ordinal * STEP if stage == "measurement" else start
        need(all(map(uint, (actual_id, sender, receiver, planned, sent, received))) and
             ordinal < STAGES[stage] and (actual_id, sender, receiver) == (ordinal, *EDGES[edge]),
             "r9_id_direction")
        need(planned == due and planned <= sent < received <= min(end, sent + RPC) and
             last_sent <= sent, "r9_time")
        if stage == "measurement":
            need(previous[edge] <= due and sent - due < ROUND, "r9_release")
        else:
            need(max(previous) <= sent, "r9_excluded_order")
        need(req == wire(run, ordinal, loaded, False), "r9_request")
        expected = wire(run, ordinal, loaded, True)
        if issue is None:
            need(resp == expected, "r9_response")
        elif issue == "rpc_timeout":
            need(received == sent + RPC and resp == "", "r9_timeout_evidence")
        elif issue == "wrong_reply":
            need(type(resp) is str and re.fullmatch(r"(?:[a-f0-9]{2}){0,64}", resp) is not None
                 and resp != expected, "r9_wrong_reply_evidence")
        else:
            raise ValueError("r9_issue")
        if issue:
            terminal_stop = min((received, issue), terminal_stop or (received, issue))
        durations[edge].append(received - sent)
        from_plan.append(received - due)
        first, last, last_sent = min(first, sent), max(last, received), sent
        latest = max(latest, sent - due)
        previous[edge] = received
    if body["refusal"] is not None:
        next_id, observed, reason = body["refusal"]
        need(terminal_stop is None and uint(next_id) and uint(observed)
             and next_id == len(body["probes"]) <= STAGES[stage], "r9_refusal_scope")
        if reason == "background_stopped":
            need(start <= observed < end and (not body["probes"] or last_sent < observed),
                 "r9_background_stop_evidence")
            return None, reason
        need(stage == "measurement", "r9_refusal_stage")
        if reason == "disabled":
            need(last <= observed < end and
                 (next_id == STAGES[stage] or observed <= start + FIRST + next_id * STEP),
                 "r9_disabled_evidence")
            return None, reason
        due = start + FIRST + next_id * STEP
        need(next_id < STAGES[stage] and due <= observed < end and last_sent <= observed,
             "r9_refusal_time")
        if reason == "direction_busy":
            need(previous[next_id % 6] > due, "r9_busy_evidence")
        else:
            need(reason == "missed_round" and previous[next_id % 6] <= due
                 and observed >= due + ROUND, "r9_missed_round_evidence")
        return None, reason
    if terminal_stop:
        need(last_sent < terminal_stop[0], "r9_release_after_stop")
        return None, terminal_stop[1]
    need(len(body["probes"]) == STAGES[stage], "r9_missing_probes")
    if stage != "measurement":
        return None, None
    pooled = [value for edge in durations for value in edge]
    need(2 * (last - first) >= WINDOW and all(len(edge) == 1667 for edge in durations),
         "r9_overlap_directions")
    if not loaded and rank(pooled, 50) < rtt_us * 900:
        return None, "r9_idle_floor"
    return dict(p99_ns=rank(pooled), p50_ns=rank(pooled, 50), first_ns=first, last_ns=last,
                direction_counts=[len(edge) for edge in durations],
                direction_p99_ns=[rank(edge) for edge in durations],
                planned_to_reply_p99_ns=rank(from_plan),
                lateness_max_ns=latest), None


def ladder_later(read_size):
    return {"read-128": 1200, "read-4096": 1000, "write-128": 1000}[read_size]


def make_ladder(label, start, fault):
    rate = ladder_later(label)
    if fault == "background_capacity":
        rate = 10_000
    rungs = [[level, start + a * SECOND, start + b * SECOND, rate * 10, 0, "ok"]
             for level, a, b in ((1, 0, 20), (2, 20, 30), (4, 30, 40))]
    if fault == "ladder_refusal":
        rungs[-1][-2:] = [1, "read_refusal"]
    if fault == "ladder_first":
        rungs = [[1, start, start + 20 * SECOND, 0, 1, "read_refusal"]]
    return rungs


def read_ladder(rows, start, end):
    need(type(rows) is list and 1 <= len(rows) <= 6, "ladder_prefix")
    previous = None
    boundary = start
    for i, row in enumerate(rows):
        level, begin, finish, completed, failed, outcome = row
        need(all(map(uint, (level, begin, finish, completed, failed))) and level == 2**i
             and begin == boundary and begin < finish <= end,
             "ladder_clock")
        boundary = finish
        last = i == len(rows) - 1
        if outcome != "ok":
            need(last and failed > 0 and outcome in ("read_refusal", "technical_error"),
                 "ladder_failure_receipt")
            return None, "ladder_failure"
        need(failed == 0 and completed >= MIN_SAMPLES, "ladder_integrity")
        rate = Fraction(completed * SECOND, finish - begin)
        plateau = previous is not None and rate * 100 < previous * 105
        if plateau or level == 32:
            need(last, "ladder_continued_after_stop")
            return (previous if plateau else rate), None
        previous = rate
    raise ValueError("ladder_ended_early")


def drain_ack(end, last, fault):
    return {
        "result": None if fault == "lost_drain" else
                  (-9 if fault == "killed" else 0),
        "observed_ns": max(end, last) + 1,
        "verified_terminal": last if fault not in ("lost_drain", "killed") else None,
    }


def read_drain(ack, end, last):
    need(type(ack) is dict and ack.keys() == {"result", "observed_ns", "verified_terminal"}
         and uint(ack["observed_ns"]) and ack["observed_ns"] >= max(last, end), "drain_clock")
    result = ack["result"]
    if result is None or same(result, -9):
        need(ack["verified_terminal"] is None, "drain_failure_receipt")
        return "missing_drain" if result is None else "killed_with_data"
    need(same(result, 0) and same(ack["verified_terminal"], last), "drain_outcomes")
    return None


def make_load(start, rate, closed, fault, stop_at=None):
    rows = []
    end = start + WARM + WINDOW
    if stop_at is not None:
        end = min(end, stop_at)
    scheduled = start
    while scheduled < end:
        ordinal = len(rows)
        if fault == "r8_late" and ordinal == 1 and not closed:
            return rows, [ordinal, scheduled + offset(2, rate) - offset(1, rate), "r8_late"]
        permit = scheduled if closed else scheduled + 1
        if permit >= end:
            break
        reply = permit + 100_000
        done = permit + (2_000_000 if closed else 200_000)
        outcome = "read_refusal" if fault == "get_refusal" and ordinal == 12 else "ok"
        rows.append([ordinal, scheduled, permit, reply, done, outcome])
        if outcome != "ok":
            break
        scheduled = done if closed else start + offset(len(rows), rate)
    if fault in ("get_reply_at_boundary", "get_reply_during_drain"):
        late_by = SECOND if fault == "get_reply_during_drain" else 0
        rows[-1][3:5] = [end + late_by, end + late_by + 200_000]
    return rows, None


def slice_load(times, start, end, rate, minimum):
    permits, dones = times
    x, y = bisect_left(permits, start), bisect_left(permits, end)
    u, v = bisect_left(dones, start), bisect_left(dones, end)
    completed = v - u
    left, right = x - u, y - v
    need(left >= 0 and right >= 0 and left + y - x == completed + right, "background_balance")
    expected = rate * (end - start) if rate is not None else None
    within = expected is None or abs(completed * SECOND - expected) * 10 <= expected
    return dict(admitted=y - x, completed=completed, active_start=left, active_end=right), (
        completed >= minimum and within)


def read_load(body, start, rate, closed, profile, route, probe, control_rate=None, stop_at=None,
              scored=False):
    timer = "after_previous_done" if closed else "absolute_monotonic_R8"
    need(body["profile"] == profile and body["route"] == route
         and body["sdk"] == "E" and body["timer"] == timer,
         "get_source_profile")
    finish = start + WARM + WINDOW
    if stop_at is not None:
        finish = min(finish, stop_at)
    permits, dones, latencies = [], [], []
    last_done = start
    failure = None
    rows = body["attempts"]
    need(type(rows) is list and len(rows) <= SLOTS, "background_slot_rows")
    for ordinal, row in enumerate(rows):
        ident, planned, permit, reply, done, outcome = row
        due = last_done if closed else start + offset(ordinal, rate)
        need(all(map(uint, (ident, planned, permit, reply, done))) and ident == ordinal
             and due == planned and planned <= permit < finish and permit < reply <= done
             and (not permits or permit >= permits[-1]) and failure is None, "get_id_clock")
        if not closed:
            need(permit < start + offset(ordinal + 1, rate), "r8_release_missed")
        permits.append(permit)
        dones.append(done)
        last_done = done
        # A standalone GET admitted before the end remains in the latency rank
        # once its terminal outcome is verified. Background counts stay windowed.
        if outcome == "ok" and start + WARM <= planned < finish and (scored or reply < finish):
            latencies.append(reply - planned)
        if outcome != "ok":
            need(outcome == "read_refusal", "get_outcome")
            failure = outcome
    dones.sort()
    need(all(i + 1 - bisect_right(dones, admitted) <= (1 if closed else ACTIVE_LIMIT)
             for i, admitted in enumerate(permits)), "background_active_limit")
    if body["refusal"] is not None:
        ident, observed, reason = body["refusal"]
        need(failure is None and not closed and same(ident, len(rows)) and uint(observed)
             and start + offset(ident, rate) < finish
             and start + offset(ident + 1, rate) <= observed <= finish
             and reason == "r8_late", "r8_refusal_evidence")
        failure = reason
    drain = read_drain(body["drain"], finish, max(dones, default=start))
    if drain or failure:
        return None, drain or failure
    if stop_at is not None:
        planned = last_done if closed else start + offset(len(rows), rate)
        need(planned + (0 if closed else 1) >= finish, "background_prefix_missing")
        return None, None
    if closed:
        need(rows and last_done >= finish, "c1_unissued_tail")
    else:
        need(len(rows) == slot_counts(rate)[1], "background_unissued_tail")
    times = (permits, dones)
    warm, warmed = slice_load(times, start, start + WARM, None, 4)
    full, valid = slice_load(times, start + WARM, finish, control_rate if closed else rate, 20)
    if not warmed or not valid or full["active_end"] - full["active_start"] > 4:
        return None, "background_window"
    drain_count = len(dones) - bisect_left(dones, finish)
    need(drain_count == full["active_end"], "background_drain_balance")
    slices = []
    if probe:
        first, last = probe["first_ns"], probe["last_ns"]
        edges = [first + (last - first) * i // 5 for i in range(6)]
        for a, b in [(first, last), *zip(edges, edges[1:])]:
            section, valid = slice_load(times, a, b, control_rate if closed else rate, 1)
            if not valid or section["active_end"] - section["active_start"] > 4:
                return None, "background_overlap"
            slices.append(section)
        need(sum(section["completed"] for section in slices[1:]) == slices[0]["completed"],
             "background_slices")
    if profile.startswith("read-") and len(latencies) < MIN_SAMPLES:
        return None, "get_sample_floor"
    return dict(clock_start_ns=start + WARM, p99_ns=rank(latencies), successful=len(latencies),
                drained_elapsed_ns=body["drain"]["observed_ns"] - (start + WARM),
                warmup=warm, full=full, overlap=slices, drain_count=drain_count), None


JOURNAL = dict(persistent=True, free_bytes=108_068_864, file_scope="separate_in_journal_directory",
               records=10_000, record_bytes=4096, method="sync_data", sequential=True)
FAULTS = {
    "journal": {"journal_reserve", "journal_lost"},
    "ladder": {"background_capacity", "ladder_refusal", "ladder_first"},
    "r9": {"late", "missed_round", "direction_busy", "rpc_timeout", "wrong_reply",
           "lost_drain", "killed", "disabled_after_last", "below_idle_floor"},
    "get": {"lost_drain", "killed", "get_refusal", "r8_late", "get_reply_at_boundary",
            "get_reply_during_drain", "get_drain_at_expiry"},
}
BOUNDARY_FAULTS = {"r11_before", "r11_after", "generation_change", "expired"}


class StopCycle(Exception):
    """A verifiable operational stop, with a retained prefix."""


class Cycle:
    def __init__(self, registration, recorded, faults):
        self.registration = registration
        self.pin = digest(registration)
        self.recorded = iter(recorded) if recorded is not None else None
        self.faults = dict(faults or {})
        self.events = []
        self.now = registration["valid_from_ns"]
        self.slots = 0
        self.cells = {}
        self.canonical = None
        self.snapshot = {k: registration[k] for k in ("roster", "r11")}

    def expect(self, label, duration, kind, generate):
        start, end = self.now, self.now + duration
        expires = self.registration["expires_ns"]
        if end >= expires:
            raise StopCycle("registration_expired")
        if self.recorded is None:
            fault = self.faults.pop(label, None)
            need(fault is None or fault in BOUNDARY_FAULTS or fault in FAULTS[kind], "unknown_fault")
            before, after = deepcopy(self.snapshot), deepcopy(self.snapshot)
            if fault == "r11_before":
                before["r11"]["term"] += 1
            if fault == "r11_after":
                after["r11"]["epoch"] += 1
            if fault == "generation_change":
                after["roster"][0]["generation"] += 1
            body = None if fault == "r11_before" else generate(start, end, fault)
            observed = expires if fault == "expired" else end
            if kind == "get" and body is not None:
                observed = max(observed, body["drain"]["observed_ns"])
            event = dict(label=label, binding_sha256=self.pin, start_ns=start, end_ns=end,
                         before=before, after=after, observed_ns=observed, body=body)
        else:
            event = next(self.recorded, None)
            need(type(event) is dict and event.keys() == {
                "label", "binding_sha256", "start_ns", "end_ns", "before", "after",
                "observed_ns", "body",
            }, "cycle_missing_receipt")
        need(same([event["label"], event["binding_sha256"], event["start_ns"], event["end_ns"]],
                  [label, self.pin, start, end]), "cycle_receipt_binding")
        for side in ("before", "after"):
            verify_observation(event[side])
        need(uint(event["observed_ns"]) and event["observed_ns"] >= end, "cycle_observed_clock")
        self.events.append(event)
        if not same(event["before"], self.snapshot):
            need(event["body"] is None, "issue_after_r11_stop")
            raise StopCycle("r11_before")
        need(event["body"] is not None, "cycle_missing_body")
        if kind == "r9":
            self.slots += 1
            need(self.slots <= LIMIT, "r9_capacity")
        # Primary records are checked by the caller before accepting the end boundary.
        self.now = event["observed_ns"]
        return event["body"], start, end

    def finish(self, failure=None):
        if self.now >= self.registration["expires_ns"]:
            raise StopCycle("registration_expired")
        if not same(self.events[-1]["after"], self.snapshot):
            raise StopCycle("r11_after")
        if failure:
            raise StopCycle(failure)

    def journal(self):
        def example(_start, _end, fault):
            row = dict(JOURNAL, usable=True)
            if fault == "journal_reserve":
                row["free_bytes"] = RESERVE - 1
            if fault == "journal_lost":
                row["usable"] = False
            return row

        body, _, _ = self.expect("journal", SECOND, "journal", example)
        need(type(body["usable"]) is bool and type(body["persistent"]) is bool
             and type(body["sequential"]) is bool and
             all(uint(body[k]) for k in ("free_bytes", "records", "record_bytes")), "journal_receipt")
        valid = (body["usable"] and body["persistent"] and body["sequential"]
                 and body["free_bytes"] >= RESERVE + 10_000 * 4096
                 and body["records"] >= 10_000 and body["record_bytes"] == 4096
                 and body["file_scope"] == JOURNAL["file_scope"] and body["method"] == "sync_data")
        self.finish(None if valid else "journal_evidence")

    def ladder(self, label):
        body, start, end = self.expect("ladder/" + label, LADDER_WINDOW, "ladder",
                                       lambda a, _b, fault: make_ladder(label, a, fault))
        rate, failure = read_ladder(body, start, end)
        self.finish(failure)
        return rate

    def window(self, label, background_cutoff=None):
        loaded = label != "idle"
        result = None
        drained = self.now
        for stage in STAGES:
            run = self.slots + 1

            def generate(start, end, fault):
                probes, refusal = make_probes(stage, run, start, loaded, fault)
                if background_cutoff is not None and start <= background_cutoff < end:
                    need(refusal is None and fault is None, "combined_r9_background_stop")
                    probes = [row for row in probes if row[4] < background_cutoff]
                    refusal = [len(probes), background_cutoff, "background_stopped"]
                drain = drain_ack(end, max((row[5] for row in probes), default=start), fault)
                drain["observed_ns"] = end
                return dict(run=run, loaded=loaded, wire_version=1, source="model_authenticated_r9_v1",
                            endpoint="/cluster/diagnostics/rtt/v1", peers=peer_fingerprints,
                            probes=probes, refusal=refusal, drain=drain)

            peer_fingerprints = [member["certificate_sha256"] for member in self.registration["roster"]]
            body, start, end = self.expect(
                label + "/" + stage, WINDOW if stage == "measurement" else SECOND - 1, "r9", generate)
            need(body["endpoint"] == "/cluster/diagnostics/rtt/v1"
                 and same(body["peers"], peer_fingerprints), "r9_authenticated_members")
            result, reason = read_probes(body, stage, run, start, end, loaded, self.registration["rtt_us"])
            last = max((row[5] for row in body["probes"]), default=start)
            issue = read_drain(body["drain"], end, last)
            if issue is None:
                need(body["drain"]["observed_ns"] == end, "r9_drain_barrier")
            drained = body["drain"]["observed_ns"]
            self.finish(issue or reason)
            if stage != "measurement" or not loaded:
                # The next command is published after this drain and before its start.
                self.now += 1
        result.update(clock_start_ns=start, drained_ns=drained)
        return result

    def load(self, label, profile, target, closed=False, probe=None, control=None, start=None):
        if not closed and max(slot_counts(target)) > SLOTS:
            raise StopCycle("background_capacity")
        if start is None:
            start = self.now
        window_end = start + WARM + WINDOW
        timer = "after_previous_done" if closed else "absolute_monotonic_R8"
        route = "owner" if profile == CANONICAL else self.registration["route"]

        def generate(_a, _b, fault):
            rows, refusal = make_load(start, target, closed, fault)
            drain = drain_ack(window_end, max((row[4] for row in rows), default=start), fault)
            if fault == "get_drain_at_expiry":
                drain["observed_ns"] = self.registration["expires_ns"]
            return dict(profile=profile, route=route, sdk="E", timer=timer, attempts=rows, refusal=refusal,
                        drain=drain)

        # For a coincident workload the primary GET/PUT receipts are imported
        # at the common drain boundary after the three R9 phases.
        duration = 1 if probe is not None else WARM + WINDOW + 1
        body, _, _ = self.expect(label, duration, "get", generate)
        need(body["drain"]["observed_ns"] <= self.now, "get_drain_barrier")
        result, failure = read_load(body, start, target, closed, profile, route, probe, control,
                                    scored=label.endswith("/get"))
        need(probe is None or failure not in ("r8_late", "read_refusal"), "background_stop_missing")
        self.finish(failure)
        return result

    def loaded_window(self, label, target, closed=False, control=None):
        if not closed and max(slot_counts(target)) > SLOTS:
            raise StopCycle("background_capacity")
        start = self.now
        offset = len(self.events)
        fault_key = label + "/background"
        fault = self.faults.get(fault_key)
        cutoff = None
        if fault in ("get_refusal", "r8_late"):
            self.faults.pop(fault_key)
            rows, refusal = make_load(start, target, closed, fault)
            need(refusal is not None or rows[-1][-1] == "read_refusal", "background_fault_incompatible")
            cutoff = refusal[1] if refusal is not None else rows[-1][3]
        try:
            result = self.window(label, cutoff)
        except StopCycle as stopped:
            if len(self.events) > offset:
                self.keep_background_prefix(label, target, closed, start, str(stopped), fault if cutoff else None)
            raise
        result["background"] = self.load(label + "/background", label, target, closed, result, control, start)
        return result

    def keep_background_prefix(self, label, target, closed, start, reason, fault):
        phase = self.events[-1]
        body = phase["body"]
        if body is None:
            cutoff = phase["start_ns"]
        elif body["refusal"] is not None:
            cutoff = body["refusal"][1]
        elif any(row[-1] is not None for row in body["probes"]):
            cutoff = min(row[5] for row in body["probes"] if row[-1] is not None)
        else:
            cutoff = min(start + WARM + WINDOW, phase["observed_ns"])
        if cutoff == start:
            return
        marker = dict(label=label + "/background_prefix", binding_sha256=self.pin,
                      start_ns=start, end_ns=cutoff, before=phase["before"], after=phase["after"])
        route = "owner" if label == CANONICAL else self.registration["route"]
        if self.recorded is None:
            rows, refusal = make_load(start, target, closed, fault, cutoff)
            drain_fault = ("killed" if reason == "killed_with_data" else
                           "lost_drain" if reason in ("missing_drain", "registration_expired") else None)
            drain = drain_ack(cutoff, max((row[4] for row in rows), default=start), drain_fault)
            evidence = dict(profile=label, route=route, sdk="E",
                            timer="after_previous_done" if closed else "absolute_monotonic_R8",
                            attempts=rows, refusal=refusal, drain=drain)
            event = dict(marker, body=evidence, observed_ns=drain["observed_ns"])
        else:
            event = next(self.recorded, None)
            need(type(event) is dict and event.keys() == {*marker, "body", "observed_ns"}
                 and same({key: event[key] for key in marker}, marker), "background_prefix_receipt")
        need(same(event["observed_ns"], event["body"]["drain"]["observed_ns"]), "background_prefix_clock")
        _, failure = read_load(event["body"], start, target, closed, label, route, None, stop_at=cutoff)
        if reason == "background_stopped":
            need(failure in ("r8_late", "read_refusal"), "background_stop_evidence")
            evidence = event["body"]
            observed = evidence["refusal"][1] if failure == "r8_late" else evidence["attempts"][-1][3]
            need(observed == cutoff, "background_stop_clock")
        else:
            need(failure is None or failure in ("missing_drain", "killed_with_data"), "background_prefix_outcome")
        self.events.append(event)

    def run(self):
        # The window reservations and both C1 controls must fit before issue.
        base = SECOND + 3 * LADDER_WINDOW + (len(LABELS) + len(KEYS) + 2) * (WARM + WINDOW)
        if self.now + base + len(LABELS) + len(KEYS) + 2 >= self.registration["expires_ns"]:
            raise StopCycle("registration_too_short")
        self.journal()
        rates = {label: self.ladder(label) for label in ("read-128", "read-4096", "write-128")}
        target = Fraction(rates["write-128"], 2)
        largest_offered = max(target, *(rates[label] * Fraction(4, 5)
                                        for label in ("read-128", "read-4096")))
        if max(slot_counts(largest_offered)) > SLOTS:
            raise StopCycle("background_capacity")
        idle = self.window("idle")
        self.canonical = self.loaded_window(CANONICAL, target)
        for key in KEYS:
            label = "read-" + key
            size, point = key.split("-", 1)
            closed = point == "inflight_1"
            fraction = {"inflight_1": 0, "util_50": Fraction(1, 2), "util_80": Fraction(4, 5)}[point]
            target = rates["read-" + size] * fraction
            get = self.load(label + "/get", label, target, closed)
            control = None
            if closed:
                off = self.load(label + "/c1_control", label, target, True)
                control = Fraction(off["full"]["completed"], WINDOW // SECOND)
            loaded = self.loaded_window(label, target, closed, control)
            self.cells[key] = dict(get=get, r9_idle=dict(idle), r9_loaded=loaded,
                                   start_ns=get["clock_start_ns"],
                                   end_ns=get["clock_start_ns"] + WINDOW,
                                   drained_ns=get["clock_start_ns"] + get["drained_elapsed_ns"],
                                   p99_ns=get["p99_ns"], samples=get["successful"],
                                   r9_idle_ns=idle["p99_ns"], r9_loaded_ns=loaded["p99_ns"])
        need(self.slots == 24 and self.slots <= LIMIT, "r9_expected_capacity")


def _process(registration, recorded=None, faults=None):
    validate_registration(registration)
    cycle = Cycle(registration, recorded, faults)
    reason = None
    try:
        cycle.run()
    except StopCycle as stopped:
        reason = str(stopped)
    if cycle.recorded is not None:
        end = object()
        need(next(cycle.recorded, end) is end, "cycle_receipts_after_stop")
    need(not cycle.faults, "unused_fault")
    counts = dict(per_direction=[cycle.slots] * len(EDGES), limit=LIMIT)
    return cycle.events, dict(
        kind="model_diagnostic", publishable=False, release_eligible=False,
        status="complete" if reason is None else "stopped", reason=reason, interruption=reason,
        **{key: registration[key] for key in (*IDENTITY, "scope", "rtt_us", "route")},
        registration_binding_sha256=cycle.pin, capacity=counts, cells=cycle.cells,
        r9_canonical=cycle.canonical, valid_from_ns=registration["valid_from_ns"],
        expires_ns=registration["expires_ns"])


def model(registration, faults=None):
    """Generate a primary model receipt. Faults map step labels to stimulus names."""
    events, result = _process(registration, faults=faults)
    return dict(schema="od7-virtual-cycle-212-v1", registration=deepcopy(registration),
                events=events, status=result["status"], reason=result["reason"])


def verify(receipt, registration):
    """Recount the steps and return complete cells from a validated diagnostic prefix."""
    try:
        need(type(receipt) is dict and receipt.keys() == {
            "schema", "registration", "events", "status", "reason",
        } and receipt["schema"] == "od7-virtual-cycle-212-v1", "cycle_schema")
        need(same(receipt["registration"], registration) and type(receipt["events"]) is list,
             "cycle_registration")
        _, result = _process(registration, receipt["events"])
        need(same([receipt["status"], receipt["reason"]], [result["status"], result["reason"]]),
             "cycle_stop_claim")
        return result
    except (AttributeError, IndexError, KeyError, TypeError) as malformed:
        raise ValueError("cycle_shape") from malformed

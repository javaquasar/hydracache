"""Read the native I5 plan, attempt ledger, and Linux timer tickets."""

import math
from fractions import Fraction
from functools import lru_cache

from i5_common import (
    ACTIVE_LIMIT, PARTITIONS, SECOND, SEED, SLOT_LIMIT, need, rank,
    ratio_json, same_fields, uint,
)


def fnv(data):
    value = 0xcbf29ce484222325
    for byte in data:
        value = ((value ^ byte) * 0x100000001b3) & 0xffffffffffffffff
    return value


ORDER = sorted(range(PARTITIONS), key=lambda p: (fnv(p.to_bytes(4, "big") + SEED.to_bytes(8, "big")), p))


@lru_cache(maxsize=32)
def keys_for(size, label):
    canonical = b"HCRK075\0\0\0\x00\x04w10i\0\0\x00\x03hc2" + (1).to_bytes(8, "big")
    prefix = f"od7-h32-{SEED}-read-owner-{size}-{label}-"
    keys = [None] * PARTITIONS
    remaining = PARTITIONS
    for candidate in range(400_000):
        key = f"{prefix}{candidate}"
        raw = key.encode()
        partition = fnv(canonical + len(raw).to_bytes(4, "big") + raw) % PARTITIONS
        if keys[partition] is None:
            keys[partition] = [key]
            remaining -= 1
            if remaining == 0:
                return keys
    raise AssertionError("deterministic key discovery exhausted")


def plan_slots(primary, count):
    uses = [0] * PARTITIONS
    for ident in range(count):
        partition = ORDER[ident % PARTITIONS]
        owner = primary[partition]
        yield dict(id=ident, owner=owner, endpoint=owner, partitions=[partition],
                   operation="get", use_index=uses[partition], predecessors=[])
        uses[partition] += 1


def profile_for(registration, size):
    return dict(run_id=registration["registration_id"], seed=SEED, payload_bytes=size,
                placement=registration["placement"])


def _clock(measurement):
    clock = measurement["clock"]
    origin, before, after, lead = (uint(clock[k], f"clock {k}") for k in (
        "start_mono_ns", "bridge_before_ns", "bridge_after_ns", "start_lead_ns"))
    need(before <= after and origin == before + (after - before) // 2 + lead,
         "invalid monotonic clock bridge")
    return origin


def _backend(measurement, paced, native_control):
    timer = measurement["timer"]
    if not paced:
        need(timer is None and measurement["clock"]["start_lead_ns"] == 0, "C1/ladder used a pacer")
        return None
    same_fields(timer, {"producer_terminal": "completed", "error": None}, "Linux producer")
    thread = timer["thread"]
    need(uint(timer["ticket_capacity"], "timer capacity") > 0
         and uint(thread["tid"], "timer tid") > 0
         and bool(thread["affinity"])
         and len(set(thread["affinity"])) == len(thread["affinity"])
         and all(type(cpu) is int and cpu >= 0 for cpu in thread["affinity"])
         and (native_control or len(thread["affinity"]) == 1)
         and uint(thread["entered_mono_ns"], "timer thread entry")
         < uint(thread["stopped_mono_ns"], "timer thread stop"), "invalid timer thread receipt")
    need(measurement["clock"]["start_lead_ns"] == 20_000_000, "Linux pacer start lead mismatch")
    return thread


def _ticket(release, row, origin, thread, rate, bridge_width):
    ident = row["id"]
    backend_offset = round(Fraction.from_float(ident / rate) * SECOND)
    deadline = origin + backend_offset
    same_fields(release, {"deadline_mono_ns": deadline}, "absolute ticket")
    same_fields(row, {"scheduled_ns": backend_offset}, "paced plan")
    decision, producer, start, received = (uint(release[k], f"ticket {k}") for k in (
        "decision_mono_ns", "producer_release_mono_ns", "producer_release_ns", "ticket_receive_ns"))
    need(thread["entered_mono_ns"] <= decision <= producer <= thread["stopped_mono_ns"]
         and deadline <= producer and start == producer - origin
         and start <= received + bridge_width and received <= row["released_ns"],
         "absolute ticket/actual release timestamps")
    same_fields(release, {"decision_ns": max(0, decision - origin)}, "absolute decision")
    wake = release["wake_mono_ns"]
    if wake is None:
        same_fields(release, {"wake_kind": "already_due", "wake_ns": None}, "absolute overdue")
        need(decision >= deadline, "premature overdue ticket")
        return False
    need(decision < deadline <= uint(wake, "wake") <= producer, "invalid absolute wake")
    same_fields(release, {"wake_kind": "slept", "wake_ns": wake - origin}, "absolute wake")
    return True


def _event_depth(dispatch, attempts, elapsed, window_end, limit):
    events = []
    reaped = set()
    for release in dispatch["releases"]:
        ident = release["id"]
        events.append((uint(release["sequence"], "release sequence"), attempts[ident]["released_ns"],
                       ident, True))
    for reap in dispatch["reaps"]:
        ident = uint(reap["id"], "reap ID")
        at = uint(reap["reaped_ns"], "reap time")
        need(ident < len(attempts) and ident not in reaped
             and attempts[ident]["done_ns"] <= at <= elapsed, "invalid/duplicate reap ID or time")
        reaped.add(ident)
        events.append((uint(reap["sequence"], "reap sequence"), at, ident, False))
    peak = 0
    active = set()
    previous = 0
    for sequence, (actual, time, ident, start) in enumerate(sorted(events)):
        need(actual == sequence and time >= previous, "duplicate/missing/out-of-order dispatch event")
        if start:
            active.add(ident)
            peak = max(peak, len(active))
        else:
            need(ident in active, "reap before release")
            active.remove(ident)
        previous = time
    need(not active and peak <= limit, "dispatch balance or in-flight limit")
    earliest_active = sum(event_time < window_end for _, event_time, _, start in events if start)
    earliest_active -= sum(event_time < window_end for _, event_time, _, start in events if not start)
    # Equal timestamps can straddle the sampled window boundary. Releases are
    # always within the issue window, while a tied reap may fall on either side.
    tied_starts = sum(event_time == window_end for _, event_time, _, start in events if start)
    tied_reaps = sum(event_time == window_end for _, event_time, _, start in events if not start)
    claimed = uint(dispatch["active_at_window_end"], "active at window end")
    need(max(0, earliest_active + tied_starts - tied_reaps) <= claimed <= earliest_active + tied_starts,
         "dispatch window depth mismatch")
    return peak


def _observations(phase, plan, limit, exact_rate, native_control):
    measurement = phase["measurement"]
    ledger = measurement["ledger"]
    dispatch = measurement["dispatch"]
    count = uint(ledger["planned"], "planned count")
    rows, releases, reaps = ledger["attempts"], dispatch["releases"], dispatch["reaps"]
    need(len(plan["slots"]) == len(rows) == len(releases) == len(reaps) == count,
         f"incomplete ID coverage: planned={count}, attempts={len(rows)}, "
         f"releases={len(releases)}, reaps={len(reaps)}, stop={measurement['stop_reason']}, "
         f"first_failure_id={ledger['first_failure_id']}")
    need(measurement["stop_reason"] is None and ledger["first_failure_id"] is None,
         f"stopped phase: {measurement['stop_reason']}, first_failure_id={ledger['first_failure_id']}")
    elapsed = uint(ledger["elapsed_ns"], "elapsed")
    window_end = uint(dispatch["window_end_ns"], "issue window end")
    need(0 < window_end <= elapsed, "invalid issue window or phase elapsed")
    origin = _clock(measurement)
    clock = measurement["clock"]
    bridge_width = clock["bridge_after_ns"] - clock["bridge_before_ns"]
    offered = phase["offered_ops_per_sec"]
    paced = exact_rate is not None
    if paced:
        need(type(offered) in (float, int) and math.isfinite(offered) and offered > 0
             and math.isclose(offered, float(exact_rate), rel_tol=2e-15, abs_tol=0),
             "paced rate differs from fraction of fresh saturation")
        offered = float(offered)
    else:
        need(offered is None, "closed loop has a paced rate")
    thread = _backend(measurement, paced, native_control)
    saw_wake = False
    durations, lag, sdk_lag, completions = [], [], [], []
    previous_done = None
    for ident, (slot, row, release) in enumerate(zip(plan["slots"], rows, releases)):
        same_fields(row, {"id": ident, "owner_slot": slot["owner"], "endpoint_slot": slot["endpoint"],
                          "issue": None, "restore": None}, "GET Id/owner/endpoint/failure")
        same_fields(release, {"id": ident}, "release ID")
        same_fields(row["primary"], {"issue": None}, "primary outcome")
        need(row.get("batch_items") is None and row.get("mutation_method") is None, "GET emitted mutation")
        scheduled, released, permit, done = (uint(row[k], f"GET {k}") for k in
            ("scheduled_ns", "released_ns", "permit_ns", "done_ns"))
        sdk, reply = (uint(row["primary"][k], f"RPC {k}") for k in ("start_ns", "reply_ns"))
        need(scheduled <= released <= permit <= sdk <= reply <= done <= elapsed
             and released <= window_end, "GET timestamp order")
        if paced:
            saw_wake |= _ticket(release, row, origin, thread, offered, bridge_width)
            need(abs(scheduled - round(ident * SECOND / exact_rate)) <= 1,
                 "paced schedule differs from exact rational schedule")
        else:
            same_fields(release, {"wake_kind": "closed", "wake_ns": None}, "closed release")
            need(not any(k in release for k in ("producer_release_ns", "deadline_mono_ns",
                     "producer_release_mono_ns", "decision_mono_ns", "ticket_receive_ns", "wake_mono_ns"))
                 and uint(release["decision_ns"], "closed decision") <= released,
                 "unexpected C1/ladder timer ticket")
            if limit == 1 and previous_done is not None:
                need(scheduled == previous_done, "C1 schedule does not follow previous completion")
        durations.append(reply - scheduled)
        lag.append(released - scheduled)
        sdk_lag.append(sdk - released)
        completions.append(done)
        previous_done = done
    need(not paced or saw_wake, "no Linux absolute wake in paced phase")
    peak = _event_depth(dispatch, rows, elapsed, window_end, limit)
    same_fields(ledger, {"peak_active": peak}, "peak in-flight")
    p99_rank, p99 = rank(durations)
    completed = sum(at < window_end for at in completions)
    return {
        "planned": count, "released": count, "admitted": count, "terminal": count,
        "successful": count, "release_window_ns": window_end, "drained_elapsed_ns": elapsed,
        "completed_in_release_window": completed, "completed_in_drain": count - completed,
        "terminal_ops_per_sec": ratio_json(Fraction(count * SECOND, elapsed)),
        "in_window_completion_ops_per_sec": ratio_json(Fraction(completed * SECOND, window_end)),
        "rank": p99_rank, "p99_ns": p99, "release_lag_p99_ns": rank(lag)[1],
        "release_lag_max_ns": max(lag), "release_to_sdk_p99_ns": rank(sdk_lag)[1],
        "peak_active": peak, "active_at_release_window_end": dispatch["active_at_window_end"],
        "linux_absolute_wake_observed": saw_wake, "clock_start_ns": origin,
        "offered_ops_per_sec": None if not paced else ratio_json(exact_rate),
    }


def phase_report(evidence, profile, label, count, limit, exact_rate=None, native_control=False):
    size = profile["payload_bytes"]
    prefix = f"i5-native/{size}-{label}"
    plan, plan_digest = evidence.read(f"{prefix}/plan.json", with_hash=True)
    primary = profile["placement"]["primary"]
    same_fields(plan, {"family": "read", "route": "owner", "payload_bytes": size,
                       "seed": SEED, "phase": label, "placement": profile["placement"],
                       "keys": keys_for(size, label)}, "H3.2 plan")
    slots = plan["slots"]
    need(type(count) is int and 0 < count <= SLOT_LIMIT and len(slots) == count, "registered plan count")
    for slot, expected in zip(slots, plan_slots(primary, count)):
        same_fields(slot, expected, "H3.2 slot")
    admission = evidence.read(f"{prefix}/admission.json")
    if native_control:
        same_fields(admission, {"local_control": True}, "local timer control")
    same_fields(admission,
                {"profile": profile, "plan_sha256": plan_digest, "placement": profile["placement"],
                 "preload_operations": 0 if native_control else min(count, PARTITIONS)}, "admission")
    need(evidence.read(f"{prefix}/placement-after.json") == profile["placement"],
         "post-phase R11 placement changed")
    phase = evidence.read(f"{prefix}/phase.json")
    same_fields(phase, {"schema_version": 1, "profile": profile, "plan_sha256": plan_digest,
                        "mode": "closed" if exact_rate is None else "linux_absolute",
                        "in_flight_limit": limit}, "phase registration")
    report = _observations(phase, plan, limit, exact_rate, native_control)
    same_fields(report, {"planned": count}, "registered ID count")
    return report


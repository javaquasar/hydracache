"""Measure SDK backlog and overlapping GETs on independently registered connections."""

from itertools import groupby
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rate"))
from flow import SLICE_NS, SLOTS, SdkEvents, group_ranges


def check(condition, message):
    if not condition:
        raise ValueError(message)


def _keys(width):
    check(type(width) is int and width in (1, 2), "unsupported connection count")
    return [(slot, lane) for slot in SLOTS for lane in range(width)]


def _phase(rows, width, check_slot_census):
    keys = _keys(width)
    slots = {slot: [] for slot in SLOTS}
    lanes = {key: [] for key in keys}
    values = []
    block = rows[0]["block"] if rows else None
    for ident, raw in enumerate(rows):
        check(raw["id"] == ident and raw["block"] == block, "not one contiguous successful prefix")
        slot = raw["slot"]
        check(type(slot) is int and slot in slots, "unexpected owner slot")
        lane = len(slots[slot]) % width
        if "connection_lane" in raw:
            check(type(raw["connection_lane"]) is int and raw["connection_lane"] == lane,
                  "executed lane differs from planned lane")
        row = dict(raw, lane=lane)
        stamps = [row[field] for field in ("scheduled_ns", "sdk_start_ns", "sdk_reply_ns")]
        check(all(type(t) is int for t in stamps) and 0 <= stamps[0] <= stamps[1] < stamps[2],
              "invalid successful GET clock")
        check(stamps[1] - stamps[0] == row["pre_sdk_ns"] and
              stamps[2] - stamps[0] == row["reply_from_schedule"] and
              stamps[2] - stamps[1] == row["reply_from_sdk"], "latency does not match SDK clocks")
        slots[slot].append(row)
        lanes[slot, lane].append(row)
        values.append(row)
    result = dict(all=values, slots=slots, lanes=lanes)
    events = dict(
        all=SdkEvents(_event_rows(values)),
        slots={key: SdkEvents(_event_rows(group)) for key, group in slots.items()},
        lanes={key: SdkEvents(_event_rows(group)) for key, group in lanes.items()},
    )
    for basis, groups in (("slot", slots), ("lane", lanes)):
        if basis == "slot":
            counters = events["slots"]
        else:
            counters = events["lanes"]
        for key, group in groups.items():
            _overlap(group, counters[key], basis, check_slot_census)
    return result, events


def _event_rows(rows):
    return [dict(start_ns=r["sdk_start_ns"], reply_ns=r["sdk_reply_ns"]) for r in rows]


def _overlap(group, events, scope, check_slot_census):
    # Latest reply from strictly earlier starts measures continuous overlap after this start.
    # Calls starting at the same timestamp do not count as earlier.
    latest = 0
    by_start = lambda row: row["sdk_start_ns"]
    for stamp, bundle in groupby(sorted(group, key=by_start), key=by_start):
        same = list(bundle)
        older = events.older_at_start(stamp)
        for row in same:
            end = row["sdk_reply_ns"]
            duration = max(0, min(end, latest) - stamp)
            remaining = end - stamp - duration
            check((duration > 0) == (older > 0), "overlap does not match outstanding count")
            check(row["pre_sdk_ns"] + duration + remaining == row["reply_from_schedule"],
                  "GET latency decomposition")
            if scope == "slot" and check_slot_census:
                check(older == row["older_unanswered"] and len(same) - 1 == row["coincident_starts"],
                      "successful prefix differs from primary slot census")
            row.update({
                f"{scope}_older": older,
                f"{scope}_ties": len(same) - 1,
                f"{scope}_overlap_ns": duration,
                f"{scope}_remaining_ns": remaining,
            })
        latest = max(latest, max(row["sdk_reply_ns"] for row in same))


def _rank(rows, field):
    ordered = sorted(rows, key=lambda row: (row[field], row["block"], row["id"]))
    index = (99 * len(ordered) - 1) // 100
    return (ordered[index], ordered[index + 1:]) if ordered else (None, [])


def _summary(rows):
    rank, tail = _rank(rows, "reply_from_schedule")
    sdk_rank, _ = _rank(rows, "reply_from_sdk")
    witness_fields = ("block", "id", "slot", "lane", "reply_from_schedule", "pre_sdk_ns",
                      "slot_older", "slot_overlap_ns", "slot_remaining_ns",
                      "lane_older", "lane_overlap_ns", "lane_remaining_ns")
    return dict(n=len(rows), p99=dict(reply_from_schedule=rank, reply_from_sdk=sdk_rank),
                tail=dict(n=len(tail),
                          earlier_on_slot=sum(r["slot_older"] > 0 for r in tail),
                          earlier_on_lane=sum(r["lane_older"] > 0 for r in tail),
                          slot_ties=sum(r["slot_ties"] > 0 for r in tail),
                          lane_ties=sum(r["lane_ties"] > 0 for r in tail),
                          pre_dominant=sum(2*r["pre_sdk_ns"] > r["reply_from_schedule"] for r in tail),
                          sdk_dominant=sum(2*r["reply_from_sdk"] > r["reply_from_schedule"] for r in tail),
                          slot_overlap_dominant=sum(
                              2*r["slot_overlap_ns"] > r["reply_from_schedule"] for r in tail),
                          lane_overlap_dominant=sum(
                              2*r["lane_overlap_ns"] > r["reply_from_schedule"] for r in tail),
                          by_slot=[sum(r["slot"] == slot for r in tail) for slot in SLOTS],
                          witnesses=[{field: r[field] for field in witness_fields} for r in tail]))


def _apply(groups, fn):
    return dict(all=fn("all", None, groups["all"]),
                slots=[dict(slot=k, **fn("slots", k, g)) for k, g in groups["slots"].items()],
                lanes=[dict(slot=k[0], lane=k[1], **fn("lanes", k, g)) for k, g in groups["lanes"].items()])


def _counter(events, scope, key):
    return events[scope] if scope == "all" else events[scope][key]


def _summary_phase(groups, events, end_ns):
    def summary(scope, key, group):
        ev = _counter(events, scope, key)
        return dict(_summary(group), peak_pending=ev.interval(0, end_ns)["peak_pending"],
                    peak_pending_all=max(ev.depths))
    return _apply(groups, summary)


def _interval(groups, events, left, right):
    def interval(scope, key, group):
        sdk = _counter(events, scope, key).interval(left, right)
        windows = []
        unfinished = []
        for row in group:
            start, end = row["sdk_start_ns"], row["sdk_reply_ns"]
            if start < right and end > left:
                windows.append(min(end, right) - start)
            if start <= right < end:
                unfinished.append(right - start)
        check(len(unfinished) == sdk["pending_end"], "pending end census")
        return dict(sdk, max_pending_age_ns=max(windows, default=None),
                    oldest_pending_end_ns=max(unfinished, default=None))

    fields = _apply(groups, interval)
    for scope in ("slots", "lanes"):
        for name in ("starts", "replies", "pending_start", "pending_end", "surplus"):
            check(sum(r[name] for r in fields[scope]) == fields["all"][name], "unbalanced group total")
    return dict(begin_ns=left, end_ns=right, **fields,
                all_slots_deficit=all(x["surplus"] > 0 for x in fields["slots"]),
                all_lanes_deficit=all(x["surplus"] > 0 for x in fields["lanes"]))


def describe(rows, width, end_ns, *, check_slot_census=True):
    """Summarize one successful ID prefix with issuance cut off at end_ns."""
    check(type(end_ns) is int and end_ns >= 0, "invalid issue cutoff")
    groups, events = _phase(rows, width, check_slot_census)
    intervals = [_interval(groups, events, left, right) for left, right in group_ranges(end_ns)]
    full = [w for w in intervals if w["end_ns"] - w["begin_ns"] == SLICE_NS]
    return dict(width=width, end_ns=end_ns, **_summary_phase(groups, events, end_ns),
                intervals=intervals,
                last_500ms=_interval(groups, events, end_ns - SLICE_NS, end_ns)
                if end_ns >= SLICE_NS else None,
                deficit=dict(full_windows=len(full), all_slots=sum(w["all_slots_deficit"] for w in full),
                             all_lanes=sum(w["all_lanes_deficit"] for w in full)))


def arm(blocks, width):
    """Compute full-arm ranks after independently resetting routes and clocks in each phase."""
    check(len(blocks) == 4 and all(len(b) == 12_288 for b in blocks), "not a complete arm")
    keys = _keys(width)
    combined = dict(all=[], slots={slot: [] for slot in SLOTS}, lanes={key: [] for key in keys})
    phases = []
    maxima = {}
    prior = -1
    for rows in blocks:
        block = rows[0]["block"]
        check(block > prior, "arm blocks must be unique and ordered")
        groups, events = _phase(rows, width, True)
        phase = _summary_phase(groups, events, max(r["sdk_reply_ns"] for r in rows))
        phases.append(dict(block=block, **phase))
        combined["all"].extend(groups["all"])
        for scope in ("slots", "lanes"):
            for key, group in groups[scope].items():
                combined[scope][key].extend(group)
        for scope, key in [("all", None)] + [("slots", s) for s in SLOTS] + [("lanes", k) for k in keys]:
            value = max(_counter(events, scope, key).depths)
            maxima[scope, key] = max(maxima.get((scope, key), 0), value)
        prior = block

    def summary(scope, key, group):
        peak = maxima[scope, key]
        return dict(_summary(group), peak_pending=peak, peak_pending_all=peak)

    return dict(width=width, **_apply(combined, summary), blocks=phases)

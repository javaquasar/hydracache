"""Reconstruct lane selection and within-lane concurrency from primary GETs."""
from bisect import bisect_right
from collections import Counter


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def expected_routes(schedule, connections):
    check(type(connections) is int and connections in (1, 2), "unknown connections per slot")
    seen = [0, 0, 0]
    routes = []
    for ident, row in enumerate(schedule):
        owner = row["owner"]
        check(row["id"] == ident and type(owner) is int and 0 <= owner < 3 and row["endpoint"] == owner,
              "noncontiguous ID or changed slot in route plan")
        routes.append((owner, seen[owner] % connections))
        seen[owner] += 1
    return routes


def lane_summary(window, routes, connections, admitted_lane):
    attempts = sorted(window["phase"]["attempts"], key=lambda row: row["id"])
    lane_count = len(routes)
    check(len(attempts) <= lane_count and all(row["id"] == i for i, row in enumerate(attempts)),
          "unexpected route attempt prefix")
    groups = {(slot, lane): [] for slot in range(3) for lane in range(connections)}
    admitted = Counter()
    for attempt in attempts:
        ident = attempt["id"]
        slot, lane = routes[ident]
        if attempt["permit_ns"] is None:
            continue
        check(attempt["owner_slot"] == attempt["endpoint_slot"] == slot, "GET used a different slot")
        check(admitted_lane(attempt) == lane, "GET used a different registered connection lane")
        admitted[slot, lane] += 1
        primary = attempt["primary"]
        if attempt["issue"] is None and primary["issue"] is None:
            start, end = primary["start_ns"], primary["reply_ns"]
            check(type(start) is int and type(end) is int and end > start, "invalid SDK bounds")
            groups[slot, lane].append((start, end))
    result = []
    for (slot, lane), calls in groups.items():
        edges = sorted([(start, 1) for start, _ in calls] + [(end, -1) for _, end in calls])
        pending = peak = 0
        for _, delta in edges:
            pending += delta
            peak = max(peak, pending)
            check(pending >= 0, "negative connection backlog")
        starts = sorted(s for s, _ in calls)
        replies = sorted(e for _, e in calls)
        earlier = 0
        for i, start in enumerate(starts):
            if i and start == starts[i-1]:
                has_older = previous_has_older
            else:
                has_older = i > bisect_right(replies, start)
                previous_has_older = has_older
            earlier += has_older
        result.append(dict(slot=slot, lane=lane, admitted=admitted[slot,lane], successful=len(calls),
                           peak_successful_only=peak, starts_with_earlier_successful=earlier))
    return result

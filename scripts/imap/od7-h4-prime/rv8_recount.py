"""Independent RV8 V3 archive recount. Offline only, all intervals in ns."""
from collections import Counter
import hashlib
import json
from pathlib import Path
from statistics import median
import tarfile
import sys

PIN = "ca425e3da2f3a731e0f47b5d1fb791e4f9eac3a6f4c5f1e29f28807203199b8c"


def require(ok):
    if not ok:
        raise ValueError("V3 archive or replay invariant failed")


def p99(times):
    return sorted(times)[(99 * len(times) - 1) // 100]


def replay(rows, policy, cost=100):
    # Times at the server shifted by the fixed return-path cost.
    replies = []
    active = []
    last = -1
    pair_open = False
    serial_until = -1
    dispatched = -1
    for arrival, scheduled, service, part, actual in rows:
        # A buffered frame cannot be dispatched before its predecessor.
        t = max(arrival, dispatched)
        active = [(finish, key) for finish, key in active if finish > t]
        if t >= last:
            pair_open = False
        if policy.startswith("slide"):
            width = int(policy[-1])
            if len(active) >= width:
                t = active[0][0]
            t = max([t] + [end for end, key in active if key == part])
        elif policy == "serial" or pair_open or any(key == part for _, key in active):
            # The old turn was spent even when A had already left before C arrived.
            force_single = policy == "old" and pair_open
            t = max(t, last)
            pair_open = False
        else:
            t = max(t, serial_until)
            pair_open = t < last
            force_single = False
        require(t >= dispatched)
        dispatched = t
        active = [(end, key) for end, key in active if end > t]
        require(not any(key == part for _, key in active))
        duration = service * cost / 100 if active else service
        last = max(last, t + duration)
        if policy == "old" and force_single:
            serial_until = last
        if policy == "serial":
            require(last == actual)
        active.append((last, part))
        replies.append(last - scheduled)
    return replies


def measure(phase, plan):
    rows = phase["measurement"]["ledger"]["attempts"]
    require(len(rows) == len(plan["slots"]) == 10000)
    slots = [[], [], []]
    before, idle, measured = [], [], []
    for i, (row, slot) in enumerate(zip(rows, plan["slots"])):
        owner = row["owner_slot"]
        require(row["id"] == slot["id"] == i and owner == slot["owner"] == row["endpoint_slot"])
        start, end = (row["primary"][k] for k in ("start_ns", "reply_ns"))
        scheduled = row["scheduled_ns"]
        require(scheduled <= start < end and not row["issue"] and not row["primary"]["issue"])
        before.append(start - scheduled)
        measured.append(end - scheduled)
        slots[owner].append((start, end, scheduled, slot["partitions"][0]))
    streams = []
    overhead = []
    for slot in slots:
        free, busy = [], []
        previous = -1
        for start, end, scheduled, _ in slot:
            if start >= previous:
                free.append(end - start)
                idle.append(end - scheduled)
            else:
                busy.append(end - previous)
            previous = end
        extra = median(free) - median(busy) if busy else 0
        overhead.append(extra)
        stream = []
        previous = -1
        for start, end, scheduled, part in slot:
            duration = end - max(start + extra, previous)
            require(duration > 0 and (not stream or start + extra >= stream[-1][0]))
            stream.append((start + extra, scheduled, duration, part, end))
            previous = end
        streams.append(stream)
    result = dict(n=len(rows), p99=p99(measured), pre_sdk=p99(before), idle_n=len(idle),
                  idle_p99=p99(idle), slot_p99=[p99([b - c for _, b, c, _ in s]) for s in slots],
                  overhead=overhead)
    if phase["mode"] != "closed":
        result["model"] = {f"{policy}_{cost}": p99([r for seq in streams for r in replay(seq, policy, cost)])
                           for cost in (100, 120) for policy in ("serial", "old", "pairs", "slide2", "slide4")}
    return result


def recount(archive):
    with archive.open("rb") as f:
        require(hashlib.file_digest(f, "sha256").hexdigest() == PIN)
    sizes, parts, pins = {}, {}, {}
    labels = ("inflight_1", "util_50", "util_80")
    with tarfile.open(archive, "r|gz") as tar:
        for entry in tar:
            if not entry.isfile():
                continue
            name = entry.name.removeprefix("./")
            require(name not in sizes)
            raw = tar.extractfile(entry).read()
            sizes[name] = len(raw)
            pins[name] = hashlib.sha256(raw).hexdigest()
            if name == "scout/watch.jsonl":
                free = [min(json.loads(line)["free"]) for line in raw.splitlines()]
            if name == "one-scout-claim.json":
                initial = json.loads(raw)["free_before"]
            for label in labels:
                for kind in ("phase", "plan"):
                    if name == f"export/i5-native/128-{label}/{kind}.json":
                        parts[label, kind] = json.loads(raw)
    for name in pins:
        if name.startswith("export/"):
            require(all(pins[prefix + name[7:]] == pins[name] for prefix in ("scout/public/", "scout/run/")))
    results = {}
    for label in labels:
        phase, plan = parts[label, "phase"], parts[label, "plan"]
        require(pins[f"export/i5-native/128-{label}/plan.json"] == phase["plan_sha256"])
        data = measure(phase, plan)
        if label.startswith("util"):
            slots = plan["slots"]
            for i in range(len(slots), 50000):
                slots.append(dict(slots[i % 271], id=i, use_index=i // 271))
            data["plan50k"] = hashlib.sha256(json.dumps(plan, separators=(",", ":")).encode()).hexdigest()
        results[label] = data
    size = Counter()
    for name, length in sizes.items():
        size["files_bytes"] += length
        if name.startswith("export/"):
            size["one_export_bytes"] += length
        if "/i5-native/128-util_" in name:
            size["paced_bytes"] += length
        if "/i5-native/128-saturation" in name:
            size["ladder_bytes"] += length
    size.update(files=len(sizes), claim_free=initial, first_free=free[0], last_free=free[-1],
                consumed=initial-free[-1], peak_consumed=initial-min(free), events=sizes["scout/events.jsonl"])
    # Keep all non-ladder bytes once, multiply both paced cells by five and
    # scale the event log from 80k to 110k. Charge the whole unexplained gap.
    size["projection"] = (size["files_bytes"] - size["ladder_bytes"] + 4 * size["paced_bytes"]
                          + (3 * size["events"] + 7) // 8
                          + max(0, size["peak_consumed"] - size["files_bytes"]))
    return dict(archive_sha256=PIN, clock="ns", storage=dict(size), cells=results)


if __name__ == "__main__":
    print(json.dumps(recount(Path(sys.argv[1])), indent=2))

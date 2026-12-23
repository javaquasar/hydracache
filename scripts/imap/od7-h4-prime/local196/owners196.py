"""Replay C1 owner history and matched latency from the §195 OFF blocks."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
from statistics import median
from typing import NamedTuple

LOWER = 2_000_000_000
UPPER = 32_000_000_000
SLOTS = range(3)


class Sample(NamedTuple):
    slot: int
    previous: int
    run_length: int
    pre: int
    sdk: int
    total: int


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_block(phase, plan):
    require(phase["mode"] == "closed" and phase["in_flight_limit"] == 1, "C1 required")
    planned = plan["slots"]
    entries = phase["measurement"]["ledger"]["attempts"]
    previous, sequence, last = -1, 0, 0
    samples = {}
    drain = 0
    for index, row in enumerate(entries):
        step, call = planned[index], row["primary"]
        owner = row["owner_slot"]
        due, permit = row["scheduled_ns"], row["permit_ns"]
        begin, reply, done = call["start_ns"], call["reply_ns"], row["done_ns"]
        require(index == row["id"] == step["id"] and owner in SLOTS
                and owner == step["owner"] == step["endpoint"] == row["endpoint_slot"],
                "owner or issued sequence drift")
        require(row["issue"] is None and call["issue"] is None and row["restore"] is None
                and last == due <= permit <= begin <= reply <= done and permit < UPPER,
                "invalid call or clock")
        sequence = sequence + 1 if owner == previous else 1
        if LOWER <= done < UPPER:
            samples[index] = Sample(owner, previous, sequence, begin - due, reply - begin, reply - due)
        if done >= UPPER:
            drain += 1
        previous, last = owner, done
    require(drain == 1 and samples, "incomplete C1 window")
    return samples


def quantile(values, pct):
    values = sorted(values)
    return values[(len(values) * pct + 99) // 100 - 1] if values else None


def summary(samples, tail_ns):
    return {
        "n": len(samples),
        **{f"p{pct}_{part}_ns": quantile((getattr(row, part) for row in samples), pct)
           for pct, part in ((50, "total"), (99, "total"), (99, "pre"), (99, "sdk"))},
        "above_first_p99": sum(row.total > tail_ns for row in samples),
        "above_5_ms": sum(row.total > 5_000_000 for row in samples),
    }


def category(row):
    return row.slot, row.previous, min(row.run_length, 3)


def weighted_p99(samples, target):
    """Use a fixed joint slot/transition/run mix to standardize arm p99."""
    observed = Counter(map(category, samples))
    require(observed.keys() == target.keys(), "transition category support differs")
    values = sorted((row.total, target[category(row)] / observed[category(row)]) for row in samples)
    threshold = sum(target.values()) * .99
    total = 0
    for value, weight in values:
        total += weight
        if total >= threshold:
            return value
    raise ValueError("unreachable weighted rank")


def compare(first, second, leader):
    common = sorted(first.keys() & second.keys())
    require(common and all(first[k][:3] == second[k][:3] for k in common),
            "owner history differs for common IDs")
    a, b = [list(arm.values()) for arm in (first, second)]
    base = quantile((row.total for row in a), 99)

    def pair(x, y):
        return [summary(x, base), summary(y, base)]

    def cohort(predicate):
        ids = [k for k in common if predicate(first[k])]
        x, y = [[arm[k] for k in ids] for arm in (first, second)]
        out = pair(x, y)
        if ids:
            deltas = [r.total - l.total for l, r in zip(x, y)]
            return {"arms": out, "median_paired_delta_ns": median(deltas),
                    "second_higher": sum(delta > 0 for delta in deltas),
                    "second_equal": sum(delta == 0 for delta in deltas)}
        return {"arms": out}

    common_stats = cohort(lambda _: True)
    mix = Counter(map(category, (first[k] for k in common)))
    return {
        "full": pair(a, b),
        "common": common_stats,
        "role": {role: cohort(lambda row: (row.slot == leader) == (role == "leader"))
                 for role in ("leader", "follower")},
        "slot": {str(slot): cohort(lambda row: row.slot == slot) for slot in SLOTS},
        "transition": {f"{prior}->{slot}": cohort(lambda row: row.previous == prior and row.slot == slot)
                       for prior in SLOTS for slot in SLOTS},
        "run_by_role": {f"{role}:{length}": cohort(
            lambda row: (row.slot == leader) == (role == "leader")
            and min(row.run_length, 3) == length)
            for role in ("leader", "follower") for length in (1, 2, 3)},
        "fixed_transition_mix_p99_ns": [weighted_p99(samples, mix) for samples in (a, b)],
        "full_transition_counts": [
            {"|".join(map(str, key)): n for key, n in sorted(Counter(map(category, arms)).items())}
            for arms in (a, b)],
    }


def replay(root):
    blocks = []
    hashes = {}
    expected_plan = None
    for index in range(1, 9):
        block = root / f"block-{index:03}/c1-off"
        paths = [block / f"{name}.json" for name in ("plan", "phase")]
        blobs = [path.read_bytes() for path in paths]
        digests = [hashlib.sha256(blob).hexdigest() for blob in blobs]
        hashes.update(zip((path.relative_to(root).as_posix() for path in paths), digests))
        if expected_plan is None:
            expected_plan = digests[0]
        require(expected_plan == digests[0], "plan differs across blocks")
        plan, phase = map(json.loads, blobs)
        members = plan["placement"]["members"]
        leader_id = plan["placement"]["leader"]["node_id"]
        leader = next(i for i, member in enumerate(members) if member["node_id"] == leader_id)
        require(leader == 2, "leader 2 required for historical C")
        blocks.append(parse_block(phase, plan))
    pairs = [dict(first=i + 1, second=i + 2, **compare(*blocks[i:i+2], leader))
             for i in range(0, 8, 2)]
    return {"leader": leader, "input_files": hashes, "pairs": pairs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = replay(args.root)
    with args.output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result, out, indent=2)
        out.write("\n")


if __name__ == "__main__":
    main()

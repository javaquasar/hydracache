"""Offline ordinal proposal for a separate experiment. Never emits a runnable fixture."""
import argparse
from collections import Counter
import csv
import hashlib
from itertools import groupby
import json
from pathlib import Path
import tarfile

DIGEST = "b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec"


def need(ok, reason):
    if not ok:
        raise ValueError(reason)


def ordinal_map(owners, rounds, bound=2):
    # A state retains the next unread input window in order, and the previous owner/run.
    # All starts have the same planned slot spacing. Only input ordinals can move.
    n = len(owners)
    need(n == len(rounds) and n > 0, "input sizes")
    start = ((), -1, 0)
    layer = {start: (0, 0)}
    back = []
    for i in range(n):
        best, previous = {}, {}
        # Complete plans minimize moved positions, then total absolute displacement.
        for state, cost in sorted(layer.items()):
            left, last, streak = state
            options = left + tuple(range(i + len(left), min(n, i + bound + 1)))
            seen = set()
            for j in options:
                owner = owners[j]
                if owner in seen or rounds[i] != rounds[j]:
                    continue
                seen.add(owner)
                run = streak + 1 if owner == last else 1
                if owner < 2 and run > 4:
                    continue
                waiting = tuple(v for v in options if v != j)
                if waiting and waiting[0] < i + 1 - bound:
                    continue
                key = (waiting, owner, run)
                score = (cost[0] + (j != i), cost[1] + abs(i-j))
                if key not in best or score < best[key]:
                    best[key], previous[key] = score, (state, j)
        need(best, f"no feasible proposal at {i}")
        back.append(previous)
        layer = best
    state = min(layer, key=lambda x: (layer[x], x))
    sequence = []
    for previous in reversed(back):
        state, j = previous[state]
        sequence.append(j)
    return list(reversed(sequence))


def verify(ops, sequence, bound=2):
    n = len(ops)
    need(sorted(sequence) == list(range(n)), "not a permutation")
    need(all(abs(i-j) <= bound for i,j in enumerate(sequence)), "displacement")
    need(all(ops[i]["use_index"] == ops[j]["use_index"] for i,j in enumerate(sequence)), "round changed")
    for slot in range(3):
        need([j for j in sequence if ops[j]["owner"] == slot] ==
             [j for j in range(n) if ops[j]["owner"] == slot], "owner FIFO changed")
    for owner, run in groupby(sequence, key=lambda j: ops[j]["owner"]):
        need(owner == 2 or len(list(run)) <= 4, "long follower streak")


def exposures(ops, seq):
    counts = Counter()
    for owner, run in groupby(seq, key=lambda j: ops[j]["owner"]):
        for level, _ in enumerate(run, 1):
            counts[f"slot{owner}_position{min(level,5)}"] += 1
    return dict(sorted(counts.items()))


def propose(source, dest):
    with tarfile.open(source, "r:gz") as archive:
        raw = archive.extractfile("evidence/plan.json").read()
    need(hashlib.sha256(raw).hexdigest() == DIGEST, "wrong source plan")
    slots = json.loads(raw)["slots"]
    owners = [s["owner"] for s in slots]
    rounds = [s["use_index"] for s in slots]
    need(len(slots) == 12288 and all(s["operation"] == "get" and s["id"] == i and not s["predecessors"]
         and s["owner"] == s["endpoint"] and s["use_index"] == i // 271
         and len(s["partitions"]) == 1 for i, s in enumerate(slots)), "unexpected GET plan")
    need(len(set((s["partitions"][0], s["use_index"]) for s in slots)) == len(slots), "duplicate use")
    seq = ordinal_map(owners, rounds)
    verify(slots, seq)
    dest.mkdir()
    with (dest / "order.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["proposed_ordinal", "original_id", "owner", "partition", "use_index"])
        for i,j in enumerate(seq):
            writer.writerow([i, j, owners[j], slots[j]["partitions"][0], rounds[j]])
    shift = Counter(abs(i-j) for i,j in enumerate(seq))
    result = dict(offline_only=True, execution_authorized=False, qualification=False, source_plan_sha256=DIGEST,
                  operations=len(slots), owner_counts=dict(Counter(owners)), max_displacement=max(shift),
                  displacement=dict(shift), same_owner_order=True, same_use_round=True,
                  original=exposures(slots, range(len(slots))), proposed=exposures(slots, seq),
                  ordinal_sha256=hashlib.sha256((dest / "order.csv").read_bytes()).hexdigest())
    with (dest / "order.json").open("x", encoding="utf-8", newline="") as stream:
        json.dump(result, stream, indent=2, sort_keys=True)
        stream.write("\n")
    print(result)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("dest", type=Path)
    args = cli.parse_args()
    propose(args.archive, args.dest)

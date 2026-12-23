"""Freeze a non-executable comparison design from the §176a Rust plan export."""

import argparse
import csv
import json
from collections import Counter
from fractions import Fraction
from pathlib import Path

from install import ORDER_SHA, digest

N = 12288
ORIGINAL = "b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec"
CAP4 = "85fbbe0bded011fcd72d9f839f6abf874f3816fb3e12c0e383f11fad7b208a9c"
WARMUP = "467fae66e70b0e989944561a40d8e16924f3e1cd82e49319b58d92fcb5512494"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
RATE = 1745.185762579507
ORDERS = ("ABBABAAB", "BAABABBA")
VARIANTS = ("original", "cap4")
METRICS = tuple(f"{pop}/{clock}" for pop in ("all", "F0", "F1") for clock in ("schedule", "sdk"))


def need(ok, message):
    if not ok:
        raise ValueError(message)


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def check_plan(path, expected):
    # The Rust writer exports its compact digest input verbatim.
    need(digest(path) == expected, f"plan changed: {path.name}")
    return json.loads(path.read_bytes())


def read_plans(folder, csv_path):
    need(digest(csv_path) == ORDER_SHA, "unknown ordinal csv")
    source = check_plan(folder / "plan-original.json", ORIGINAL)
    changed = check_plan(folder / "plan-cap4.json", CAP4)
    warm = check_plan(folder / "warmup.json", WARMUP)
    original, cap4 = source["slots"], changed["slots"]
    need(warm["slots"] == original[:1024] and warm["keys"] == source["keys"], "warmup")
    need(changed["keys"] == source["keys"] and len(original) == len(cap4) == N, "shape")
    with csv_path.open(encoding="utf-8", newline="") as stream:
        perm = [int(x["original_id"]) for x in csv.DictReader(stream)]
    need(sorted(perm) == list(range(N)), "permutation")
    inverse = [None] * N
    for new_id, old_id in enumerate(perm):
        inverse[old_id] = new_id
        need(cap4[new_id] == dict(original[old_id], id=new_id), f"operation at {new_id}")
        need(cap4[new_id]["use_index"] == original[new_id]["use_index"], f"round at {new_id}")
    for owner in range(3):
        owners = [i for i in perm if original[i]["owner"] == owner]
        need(owners == sorted(owners), f"owner FIFO {owner}")
    need(set(perm[:1024]) == set(range(1024)), "calibration measured prefix")
    # Match Rust Duration::from_secs_f64. Round the binary quotient only once.
    times = [round(Fraction.from_float(i / RATE) * 10**9) for i in range(N)]
    exported = json.loads((folder / "order.json").read_bytes())
    expected = dict(source_plan_sha256=ORIGINAL, cap4_plan_sha256=CAP4,
                    warmup_plan_sha256=WARMUP, ordinal_csv_sha256=ORDER_SHA,
                    original_by_ordinal=perm, ordinal_by_original=inverse, scheduled_ns=times)
    for name, value in expected.items():
        need(encode(exported[name]) == encode(value), f"mapping or schedule: {name}")
    return original, cap4, perm, inverse, times


def streaks(slots):
    last, run = None, 0
    for row in slots:
        run = run + 1 if last == row["owner"] else 1
        last = row["owner"]
        yield run


def cohorts(original, cap4, perm, inverse, times):
    old, new = list(streaks(original)), list(streaks(cap4))
    need(all(r <= 4 or s["owner"] == 2 for r, s in zip(new, cap4)), "follower cap")
    for i, j in enumerate(inverse):
        op = original[i]
        deep = op["owner"] != 2 and old[i] >= 5
        neighbors = ((perm[j - 1] if j else -1) != i - 1
                     or (perm[j + 1] if j + 1 < N else N) != i + 1)
        if deep:
            group = "old_follower_5_plus"
        elif i != j:
            group = "other_moved"
        elif neighbors:
            group = "other_neighbor_changed"
        elif old[i] != new[j]:
            group = "other_streak_changed"
        else:
            group = "reference"
        yield dict(original_id=i, cap4_ordinal=j, owner=op["owner"], partition=op["partitions"][0],
                   use_index=op["use_index"], original_position=old[i], cap4_position=new[j],
                   slot_change=j - i, release_shift_ns=times[j] - times[i],
                   adjacent_id_changed=int(neighbors), cohort=group)


def matrix():
    def position(phase, traversal, variant, order):
        short = phase == "calibration"
        return dict(position=f"{phase}-{traversal}-{variant}", phase=phase, traversal=traversal,
                    variant=variant, block_order=order, warmup=271 if short else 1024,
                    measured=1024 if short else N, policy="E", generator="linux", sensors="off")

    for name in VARIANTS:
        yield position("calibration", 1, name, "ABBA")
    for i, order in enumerate((ORDERS[0], ORDERS[1], ORDERS[1], ORDERS[0]), 1):
        for name in (VARIANTS if i in (1, 4) else VARIANTS[::-1]):
            yield position("aa", i, name, order)
    for i, order in enumerate(ORDERS, 1):
        for name in (VARIANTS if i == 1 else VARIANTS[::-1]):
            yield position("comparison", i, name, order)


def repeatability(arms):
    """Integer ±5% test for one *internal* A/A. No issuance or release decision."""
    need(set(arms) == {"A", "B"}, "arms")
    for arm in arms.values():
        need(set(arm) == set(METRICS), "metric coverage")
        need(all(type(v) is int and v > 0 for v in arm.values()), "invalid p99")
    return {key: 20 * abs(arms["B"][key] - a) <= a for key, a in arms["A"].items()}


def write_csv(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def freeze(folder, csv_path, protocol, dest):
    plans = read_plans(folder, csv_path)
    rows = list(cohorts(*plans))
    counts = Counter(row["cohort"] for row in rows)
    need(counts == {"old_follower_5_plus": 181, "other_moved": 181,
                    "other_neighbor_changed": 272, "other_streak_changed": 90,
                    "reference": 11564}, "cohort counts")
    positions = list(matrix())
    totals = {}
    for stage in ("calibration", "aa", "comparison"):
        group = [p for p in positions if p["phase"] == stage]
        totals[stage] = dict(positions=len(group), blocks=sum(len(p["block_order"]) for p in group),
                             **{col: sum(len(p["block_order"]) * p[col] for p in group)
                                for col in ("warmup", "measured")})
    receipt = dict(schema="od7-176a-design-v1", diagnostic_only=True, execution_authorized=False,
                   qualification=False, registration=None, seed=75007, leader_slot=2, term=1, map_sha256=MAP,
                   source_plan_sha256=ORIGINAL, cap4_plan_sha256=CAP4, warmup_plan_sha256=WARMUP,
                   ordinal_csv_sha256=ORDER_SHA, timing="absolute_linux", rate=RATE, payload_bytes=128,
                   groups=counts, totals=totals, aa_metrics=METRICS, aa_pairs_per_order=4,
                   protocol_sha256=digest(protocol), per_block_counts=[4125, 4081, 4082],
                   sdk_threshold_ns=1200000, release_qualification=False)
    dest.mkdir()
    write_csv(dest / "cohorts.csv", rows)
    write_csv(dest / "matrix.csv", positions)
    for name in ("cohorts", "matrix"):
        receipt[name + "_sha256"] = digest(dest / (name + ".csv"))
    with (dest / "design.json").open("x", encoding="utf-8", newline="\n") as f:
        json.dump(receipt, f, ensure_ascii=False, sort_keys=True, indent=2)
        f.write("\n")
    print("Cohorts", dict(counts))
    print("Planned only", totals)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("export", "order_csv", "protocol", "out"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    freeze(args.export, args.order_csv, args.protocol, args.out)

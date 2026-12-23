"""Recalculate the §201 block-boundary thread counters for §202."""

import argparse
from collections import Counter, defaultdict
import csv
import json
from math import isclose
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
sys.path.insert(0, str(HERE.parent / "local201"))
from loaded201 import MAX_POST_NS, check_context, check_continuity, check_helper, check_sweep
from audit199 import tick_comparison
from edges197 import FIELDS
from import198 import pinned, roster_for
from anchors197 import digest, require, write

PUBLISHED = REPO / "docs/testing/imap/0.75/od7-local-201"
SOURCE = "9357b1a4dc37a96037077717a59a6ab32ed2b8454a29de09dacfc17e28c51b93"
BLOCKS = range(1, 9)
GROUP_COUNTS = {"client": 6, **{
    f"member-{slot}/{kind}": count
    for slot in range(3) for kind, count in (("grid", 2), ("other", 19))
}}
RARE_MAX_BLOCKS = 2


def thread_kind(role, group, task, process, grid_drive):
    if group.endswith("/grid"):
        return "grid-drive" if task["tid"] == grid_drive[role] else "grid-peer"
    if task["tid"] == process["pid"]:
        return "process-main"
    name = task["name"]
    if name.startswith("sled-io-"):
        return "storage-io"
    return {
        "tokio-rt-worker": "runtime-worker",
        "log flusher": "storage-log-flush",
        "od7-read-observ": "read-observer",
        "imap_od7::i5::l": "client-fixture",
    }.get(name, "other")


def load_blocks(attempt):
    inventory = pinned(attempt / "source.json", SOURCE)["files"]["evidence"]

    def evidence(name):
        size, pin = inventory[name]
        path = attempt / "evidence" / name
        data = pinned(path, pin)
        require(path.stat().st_size == size, f"invalid evidence size: {name}")
        return data

    placement = evidence("placement.json")
    roster = roster_for(placement, evidence("grid.json"))
    drive = {}
    for member in placement["members"]:
        role = f"member-{member['slot']}"
        witness = member["grid_witness"]
        require(witness["event"] == "grid_drive_completed" and witness["pid"] == roster[role]["pid"]
                and {k: witness[k] for k in ("tid", "start_ticks")} in roster[role]["grid"],
                f"grid drive identity: {role}")
        drive[role] = witness["tid"]
    series = evidence("series201.json")
    require(series["position"] == "cpu201" and len(series["blocks"]) == len(BLOCKS), "§201 series")

    blocks, previous, ticks = {}, None, []
    for index, result in zip(BLOCKS, series["blocks"], strict=True):
        require(result["index"] == index and result["marked"] is False, f"expected OFF block {index}")
        folder = f"cpu-198/{index:03}/pair"
        context = evidence(f"{folder}/context.json")
        binding = context["binding"]
        check_context(context)
        require(binding["index"] == index and binding["roster"] == roster
                and binding["registration_sha256"] == series["run_id"], f"foreign roster or block {index}")
        boundaries = []
        for side in ("before", "after"):
            item = evidence(f"{folder}/{side}.json")
            tasks = check_sweep(context, side, item)
            raw = item["snapshot"]
            check_helper(raw)
            require(raw["ticks_per_second"] == 100 and raw["helper"]["pid"] == series["helper_pid"],
                    f"unexpected tick rate or helper: {index}/{side}")
            require(Counter(group for _, group, _ in tasks.values()) == GROUP_COUNTS,
                    f"unexpected group census: {index}/{side}")
            current = (raw, tasks)
            if previous is not None:
                previous_raw, previous_tasks = previous
                check_continuity(previous_raw, raw, previous_tasks, tasks)
            previous = current
            boundaries.append(current)

        (before, left), (after, right) = boundaries
        require(after["finished_ns"] - context["drain_ns"] <= MAX_POST_NS, f"post-drain gap: {index}")
        lower = after["started_ns"] - before["finished_ns"]
        upper = after["finished_ns"] - before["started_ns"]
        require(0 < lower <= upper, f"invalid observation span: {index}")
        meta = dict(block=index, issued=context["issued"], scored=context["scored"], p99_ns=result["p99_ns"],
                    span_lower_ns=lower, span_midpoint_ns=(lower + upper) / 2, span_upper_ns=upper,
                    ticks_per_second=before["ticks_per_second"], sched_schedstats=before["sched_schedstats"])
        rows = []
        for tid, (role, group, old) in sorted(left.items()):
            new = right[tid][2]
            row = dict(tid=tid, role=role, group=group, comm=old["name"], start_ticks=old["start_ticks"],
                       allowed_cpus=",".join(map(str, old["allowed_cpus"])),
                       kind=thread_kind(role, group, old, before["processes"][role], drive))
            row.update({field: new[field] - old[field] for field in FIELDS})
            rows.append(row)
        blocks[index] = (meta, rows)

        for role, comparison in sorted(tick_comparison(before, after).items()):
            for field, count in comparison["process_delta"].items():
                ticks.append(dict(block=index, role=role, field=field, process=count,
                                  threads=comparison["observed_thread_delta"][field],
                                  difference=comparison["process_minus_threads"][field],
                                  before_skew_ns=comparison["before_sample_skew_ns"],
                                  after_skew_ns=comparison["after_sample_skew_ns"]))
    return blocks, ticks


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def normalized(rows, meta, field):
    total = sum(row[field] for row in rows)
    return total, total / meta["issued"], total * 1e9 / meta["span_midpoint_ns"]


def thread_table(blocks):
    for meta, rows in blocks.values():
        for row in rows:
            result = dict(block=meta["block"], issued=meta["issued"], span_midpoint_ns=meta["span_midpoint_ns"],
                          **row, cpu_ns_per_timeslice=ratio(row["cpu_ns"], row["timeslices"]))
            for field in FIELDS:
                _, per_get, per_second = normalized([row], meta, field)
                result.update({f"{field}_per_get": per_get, f"{field}_per_second": per_second})
            yield result


def activity_table(blocks):
    by_tid = defaultdict(list)
    for meta, rows in blocks.values():
        for row in rows:
            by_tid[row["tid"]].append((meta["block"], row))
    for tid, samples in sorted(by_tid.items()):
        row = samples[0][1]
        for field in FIELDS:
            positive = [block for block, sample in samples if sample[field] > 0]
            zeros = [block for block, sample in samples if sample[field] == 0]
            if not positive:
                activity = "all_zero"
            elif len(positive) <= RARE_MAX_BLOCKS:
                activity = "rare_positive"
            else:
                activity = "regular_positive"
            yield dict(tid=tid, role=row["role"], group=row["group"], comm=row["comm"], kind=row["kind"],
                       allowed_cpus=row["allowed_cpus"], metric=field, activity=activity,
                       positive_blocks=len(positive), zero_blocks=len(zeros),
                       positive_in=",".join(map(str, positive)), zero_in=",".join(map(str, zeros)))


def partition(rows, *keys):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[key] for key in keys)].append(row)
    return groups


def groups_table(blocks):
    for meta, rows in blocks.values():
        for (group,), members in sorted(partition(rows, "group").items()):
            for field in FIELDS:
                total, per_get, per_second = normalized(members, meta, field)
                leader = max(members, key=lambda row: (row[field], -row["tid"]))
                yield dict(block=meta["block"], group=group, metric=field, observed_delta=total,
                           available=len(members), stationary=sum(row[field] == 0 for row in members),
                           unavailable=0, disappeared=0, per_get=per_get, per_second=per_second,
                           leading_tid=leader["tid"] if total else None,
                           leading_kind=leader["kind"] if total else None,
                           leading_delta=leader[field], leading_share=ratio(leader[field], total))


def percent_change(first, second):
    return 100 * (second - first) / first if first and second is not None else None


def direction(first, second, p99_pct):
    if first is None or second is None or not p99_pct:
        return "undefined"
    if first == second:
        return "flat"
    return "same" if (second > first) == (p99_pct > 0) else "opposite"


def comparisons(left, right, first, second, field):
    left_values = normalized(left, first, field)
    right_values = normalized(right, second, field)
    result = {}
    p99_pct = percent_change(first["p99_ns"], second["p99_ns"])
    for label, a, b in zip(("delta", "per_get", "per_second"), left_values, right_values, strict=True):
        result.update({f"first_{label}": a, f"second_{label}": b, f"{label}_pct": percent_change(a, b),
                       f"{label}_direction": direction(a, b, p99_pct)})
    return result


def slice_comparison(field, left, right, p99_pct):
    a = b = None
    if field == "cpu_ns":
        a = ratio(sum(row["cpu_ns"] for row in left), sum(row["timeslices"] for row in left))
        b = ratio(sum(row["cpu_ns"] for row in right), sum(row["timeslices"] for row in right))
    return dict(first_cpu_ns_per_timeslice=a, second_cpu_ns_per_timeslice=b,
                cpu_ns_per_timeslice_pct=percent_change(a, b),
                cpu_ns_per_timeslice_direction=direction(a, b, p99_pct) if field == "cpu_ns" else None)


def dominant_tid(left, right):
    costs = {row["tid"]: row["cpu_ns"] for row in left}
    for row in right:
        costs[row["tid"]] += row["cpu_ns"]
    return max(costs, key=lambda tid: (costs[tid], -tid))


def paired_groups(blocks, *keys):
    for index in range(1, len(BLOCKS), 2):
        first, left = blocks[index]
        second, right = blocks[index + 1]
        left_groups = partition(left, *keys)
        right_groups = partition(right, *keys)
        for key in sorted(left_groups):
            base = dict(pair=f"{index}-{index + 1}", first_block=index, second_block=index + 1,
                        p99_pct=percent_change(first["p99_ns"], second["p99_ns"]))
            base.update(zip(keys, key, strict=True))
            yield base, first, second, left_groups[key], right_groups[key]


def sensitivity_table(blocks):
    for base, first, second, left, right in paired_groups(blocks, "group"):
        tid = dominant_tid(left, right)
        removed_left = next(row for row in left if row["tid"] == tid)
        removed_right = next(row for row in right if row["tid"] == tid)
        remaining_left = [row for row in left if row["tid"] != tid]
        remaining_right = [row for row in right if row["tid"] != tid]
        for field in FIELDS:
            full = comparisons(left, right, first, second, field)
            remaining = comparisons(remaining_left, remaining_right, first, second, field)
            full.update(slice_comparison(field, left, right, base["p99_pct"]))
            remaining.update(slice_comparison(field, remaining_left, remaining_right, base["p99_pct"]))
            yield dict(
                **base, metric=field, threads=len(left), excluded_tid=tid, excluded_comm=removed_left["comm"],
                excluded_kind=removed_left["kind"], excluded_allowed_cpus=removed_left["allowed_cpus"],
                first_excluded_delta=removed_left[field], second_excluded_delta=removed_right[field],
                first_excluded_share=ratio(removed_left[field], full["first_delta"]),
                second_excluded_share=ratio(removed_right[field], full["second_delta"]),
                **full, **{f"remaining_{key}": val for key, val in remaining.items()},
            )


def work_table(blocks):
    for base, first, second, left, right in paired_groups(blocks, "group", "kind"):
        for field in FIELDS:
            yield dict(**base, metric=field, threads=len(left), **comparisons(left, right, first, second, field))


def csv_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def compare_published(name, keys, actual):
    reference = {}
    for row in csv_rows(PUBLISHED / name):
        key = tuple(row[k] for k in keys)
        require(key not in reference, f"duplicate row in published {name}: {key}")
        reference[key] = row
    require(len(reference) == len(actual), f"published {name} row count")
    for row in actual:
        key = tuple(str(row[k]) for k in keys)
        require(key in reference, f"missing row in published {name}: {key}")
        for field, expected in reference.pop(key).items():
            observed = row[field]
            if isinstance(observed, float):
                matches = isclose(observed, float(expected), rel_tol=1e-12)
            else:
                matches = ("" if observed is None else str(observed)) == expected
            require(matches, f"published {name} mismatch: {key}/{field}")
    return len(actual)


def write_table(out, name, rows):
    with (out / name).open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def analyze(attempt: Path, out: Path) -> dict:
    """Recalculate from the archived §201 attempt into an existing empty directory."""
    require(out.is_dir() and not out.is_symlink() and not any(out.iterdir()), "output must be an empty directory")
    blocks, ticks = load_blocks(attempt)
    threads = list(thread_table(blocks))
    activity = list(activity_table(blocks))
    groups = list(groups_table(blocks))
    sensitivity = list(sensitivity_table(blocks))
    work = list(work_table(blocks))
    directions = [
        {key: row[key] for key in ("pair", "group", "metric", "p99_pct", "per_get_pct", "per_second_pct")}
        for row in sensitivity
    ]
    checks = {
        "cpu.csv": compare_published("cpu.csv", ("block", "group", "metric"), groups),
        "ticks.csv": compare_published("ticks.csv", ("block", "role", "field"), ticks),
        "directions.csv": compare_published("directions.csv", ("pair", "group", "metric"), directions),
    }

    tables = {"threads.csv": threads, "thread-activity.csv": activity, "thread-groups.csv": groups,
              "thread-process-ticks.csv": ticks, "thread-sensitivity.csv": sensitivity, "thread-work.csv": work}
    cpu_sensitivity = [
        {key: row[key] for key in ("pair", "group", "excluded_tid", "excluded_kind", "p99_pct",
                                    "first_excluded_share", "second_excluded_share",
                                    "per_get_pct", "remaining_per_get_pct", "remaining_per_get_direction",
                                    "per_second_pct", "remaining_per_second_pct", "remaining_per_second_direction",
                                    "cpu_ns_per_timeslice_pct", "remaining_cpu_ns_per_timeslice_pct")}
        for row in sensitivity if row["metric"] == "cpu_ns"
    ]
    summary = dict(
        schema_version=1, source_sha256=SOURCE, threads=sum(GROUP_COUNTS.values()), groups=GROUP_COUNTS,
        boundary_snapshots=2 * len(blocks), blocks=[meta for meta, _ in blocks.values()],
        normalization=dict(per_get="all issued GETs in the block, including warmup and drain",
                           per_second="time between the midpoints of the two boundary sweeps",
                           cpu_ns_per_timeslice="ratio of summed CPU nanoseconds to summed timeslices"),
        coverage=dict(cpu_mask="allowed logical CPUs recorded at both boundaries",
                      duration="whole block boundary deltas, including the surrounding sampling gaps",
                      kinds="placement witness for grid-drive; process identity and observed comm for other kinds",
                      rare_positive=f"positive in 1 to {RARE_MAX_BLOCKS} of 8 blocks",
                      all_zero="observed delta of zero in all eight blocks",
                      empty_fields="undefined ratios with zero denominators or fields outside the row metric",
                      ctxt_switches="nonvoluntary switches count observed scheduler preemptions",
                      shares="fractions of the group total in each block"),
        exclusion="For each pair and group, remove the TID with largest combined raw CPU ns in the two blocks; "
                  "break equal totals by lowest TID. Remove that TID from both sides with fixed denominators.",
        published_rows_matched=checks, rows={name: len(rows) for name, rows in tables.items()},
        counter_activity={
            field: dict(Counter(row["activity"] for row in activity if row["metric"] == field))
            for field in FIELDS
        },
        cpu_sensitivity=cpu_sensitivity,
    )
    for name, rows in tables.items():
        write_table(out, name, rows)
    write(out / "thread-summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path)
    parser.add_argument("out", type=Path, help="existing empty output directory")
    args = parser.parse_args()
    report = analyze(args.attempt, args.out)
    print(f"{report['threads']} threads across {len(report['blocks'])} blocks, "
          f"{sum(report['published_rows_matched'].values())} published rows matched.")

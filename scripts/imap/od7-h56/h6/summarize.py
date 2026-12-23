#!/usr/bin/env python3
"""Describe H6 replay cohorts with the historical §155 sensitivity cuts."""

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
import gzip
from itertools import chain
import json
from pathlib import Path
from statistics import median


CUTS_NS = (877_000, 888_000)
PERCENTILES = (50, 90, 99)
MARGIN_NS = 50_000


def rank_index(count, percentile):
    return (count * percentile + 99) // 100


def rank(values, percentile):
    values = sorted(values)
    return values[rank_index(len(values), percentile) - 1] if values else None


def stage(name):
    for endpoint in ("owner", "leader"):
        name = name.replace(f"{endpoint}.ready_persisted_message", f"{endpoint}.ready_message")
        name = name.replace(f"{endpoint}.light_ready_message", f"{endpoint}.ready_message")
    return name


def duration(lo, hi):
    return {"lo_ns": lo, "hi_ns": hi}


def rows_from(directory):
    plain = directory / "requests.jsonl"
    source = plain.open(encoding="utf-8") if plain.exists() else gzip.open(
        directory / "requests.jsonl.gz", "rt", encoding="utf-8",
    )
    with source:
        for line in source:
            row = json.loads(line)
            if "issue" not in row:
                intervals = {stage(name): duration(value["lo_ns"], value["hi_ns"])
                             for name, value in row["intervals"].items()}
                intervals["owner_read_index"] = row["owner_wait"]
                intervals["client_request_poll_to_dispatch"] = duration(*row["client_to_dispatch"])
                intervals["server_response_poll_to_client_decode"] = duration(*row["response_poll_to_decode"])
                previous = row["same_session"]["previous"]
                yield {
                    "id": row["id"], "block": row["block"], "arm": row["arm"], "slot": row["slot"], "role": row["role"],
                    "context": row["context"], "reply": row["schedule_to_reply_ns"], "done": row["schedule_to_done_ns"],
                    "intervals": intervals, "batched_ack": not row["decisive_ack"]["same_context"],
                    "owner_health": row["readiness_at_owner_wait"],
                    "owner_proof_health": row["readiness_at_owner_proof"],
                    "leader_health": row["readiness_at_leader_ack"],
                    "probe_overlap": row["health_probe_overlap_with_wait"],
                    "poll_minus_previous_dispatch_done_ns":
                        previous["request_poll_minus_dispatch_done_ns"] if previous else None,
                    "no_later_poll_in_complete_session": row["same_session"]["next"] is None
                        and not row["same_session"]["poll_order_ambiguous"],
                }


def describe_intervals(rows):
    by_interval = defaultdict(list)
    for row in rows:
        for name, interval in row["intervals"].items():
            by_interval[name].append(interval)
    result = {}
    for name, intervals in sorted(by_interval.items()):
        result[name] = {"count": len(intervals), **{
            f"p{p}": duration(rank((row["lo_ns"] for row in intervals), p),
                              rank((row["hi_ns"] for row in intervals), p)) for p in PERCENTILES
        }}
    return result


def describe(rows):
    ages = {}
    for role, key in (("owner_at_wait", "owner_health"), ("owner_at_proof", "owner_proof_health"),
                      ("leader_at_ack", "leader_health")):
        readings = [row[key] for row in rows]
        fresh = [value["age_ns"] for value in readings if value["status"] == "sample_observed"
                 and value["same_epoch"] and value["within_3s"]]
        ages[role] = {"status": dict(Counter(value["status"] for value in readings)),
                      "fresh_same_epoch": len(fresh),
                      **{f"age_p{p}_ns": rank(fresh, p) for p in PERCENTILES}}
    shares = (row["intervals"]["owner_read_index"]["lo_ns"] / row["reply"] for row in rows)
    owner_overlap = [any((p["overlap_ns"] or 0) > 0 for p in row["probe_overlap"]["owner"]) for row in rows]
    leader_overlap = [any((p["lo_ns"] or 0) > 0 for p in row["probe_overlap"].get("leader", [])) for row in rows]
    return {
        "count": len(rows),
        "batched_ack": sum(row["batched_ack"] for row in rows),
        "owner_health_overlap": sum(owner_overlap),
        "owner_probe_end_unobserved": sum(any(p["overlap_ns"] is None
                                              for p in row["probe_overlap"]["owner"]) for row in rows),
        "leader_health_overlap_possible": sum(any((p["hi_ns"] or 0) > 0
                                                   for p in row["probe_overlap"].get("leader", [])) for row in rows),
        "leader_health_overlap_definite": sum(leader_overlap),
        "owner_or_remote_leader_overlap_definite": sum(a or b for a, b in zip(owner_overlap, leader_overlap)),
        "owner_and_remote_leader_overlap_definite": sum(a and b for a, b in zip(owner_overlap, leader_overlap)),
        "leader_probe_end_unobserved": sum(any(p["hi_ns"] is None
                                               for p in row["probe_overlap"].get("leader", [])) for row in rows),
        "owner_previous_dispatch_definitely_later_than_request_poll": sum(
            row["poll_minus_previous_dispatch_done_ns"] is not None
            and row["poll_minus_previous_dispatch_done_ns"][1] < 0 for row in rows
        ),
        "no_later_poll_in_complete_session": sum(row["no_later_poll_in_complete_session"] for row in rows),
        "read_index_share_of_scheduled_reply_p50": rank(shares, 50),
        "age": ages,
        "intervals": describe_intervals(rows),
    }


def controls_by_owner(middle):
    controls = defaultdict(list)
    for row in middle:
        controls[row["block"], row["slot"]].append(row)
    for candidates in controls.values():
        candidates.sort(key=lambda row: row["id"])
    return controls


def middle_window(ranked):
    if not ranked:
        return []
    return ranked[rank_index(len(ranked), 40) - 1: rank_index(len(ranked), 60)]


def closest_controls(row, controls):
    nearest = controls.get((row["block"], row["slot"]), [])
    position = bisect_left(nearest, row["id"], key=lambda control: control["id"])
    candidates = nearest[max(0, position - 5): position + 5]
    return sorted(candidates, key=lambda c: (abs(row["id"] - c["id"]), c["id"]))[:5]


def tail_comparison(tail, donors, ledger):
    excess = defaultdict(list)
    for row in tail:
        controls = donors[row["block"], row["id"]]
        for name, observed in row["intervals"].items():
            comparable = [control["intervals"][name] for control in controls if name in control["intervals"]]
            if comparable:
                delta = duration(
                    observed["lo_ns"] - median(sample["hi_ns"] for sample in comparable),
                    observed["hi_ns"] - median(sample["lo_ns"] for sample in comparable),
                )
                excess[row["slot"], row["block"], name].append(delta)
                excess[row["slot"], "all", name].append(delta)
        ledger({"selection": "tail", "block": row["block"], "id": row["id"], "slot": row["slot"],
                "role": row["role"], "context": row["context"], "reply_ns": row["reply"],
                "donor_window": "local_block_owner_p40_p60", "controls": [control["id"] for control in controls]})
    return [{"slot": slot, "block": block, "stage": name, "matched_ids": len(values),
             "excess_p50": duration(median(row["lo_ns"] for row in values),
                                    median(row["hi_ns"] for row in values)),
             "positive_excess_definite": sum(row["lo_ns"] > 0 for row in values),
             "positive_excess_possible": sum(row["hi_ns"] > 0 for row in values)}
            for (slot, block, name), values in sorted(excess.items(), key=lambda entry: str(entry[0]))]

def sensitivity(rows, donors, ledger):
    names = sorted(set(chain.from_iterable(row["intervals"] for row in rows)))
    outputs = {}
    allowance = len(rows) - rank_index(len(rows), 99)
    for cut in CUTS_NS:
        target = [row for row in rows if row["reply"] >= cut - MARGIN_NS or row["done"] >= cut - MARGIN_NS]
        baseline = {measure: sum(row[measure] > cut for row in rows) for measure in ("reply", "done")}
        bands = {measure: {
            "below_window": sum(row[measure] < cut - MARGIN_NS for row in rows),
            "lower_half": sum(cut - MARGIN_NS <= row[measure] <= cut for row in rows),
            "upper_half": sum(cut < row[measure] <= cut + MARGIN_NS for row in rows),
            "above_window": sum(row[measure] > cut + MARGIN_NS for row in rows),
        } for measure in baseline}
        results = {}
        staged = []
        for row in target:
            controls = donors[row["block"], row["id"]]
            staged.append((row, controls))
            ledger({"selection": "sensitivity", "cut_ns": cut, "block": row["block"], "id": row["id"],
                    "slot": row["slot"], "role": row["role"], "context": row["context"],
                    "reply_ns": row["reply"], "done_ns": row["done"],
                    "donor_window": "global_arm_p40_p60", "controls": [control["id"] for control in controls]})
        for name in names:
            counts = {measure: [baseline[measure], baseline[measure]] for measure in baseline}
            covered = Counter()
            for row, controls in staged:
                if name not in row["intervals"]:
                    continue
                comparables = [control["intervals"][name] for control in controls if name in control["intervals"]]
                if not comparables:
                    continue
                covered[row["slot"]] += 1
                measured = row["intervals"][name]
                new_lo = median(value["lo_ns"] for value in comparables)
                new_hi = median(value["hi_ns"] for value in comparables)
                for measure, (low_count, high_count) in counts.items():
                    original = row[measure]
                    counts[measure] = [
                        low_count - (original > cut) + (original - measured["hi_ns"] + new_lo > cut),
                        high_count - (original > cut) + (original - measured["lo_ns"] + new_hi > cut),
                    ]
            results[name] = {"targets_with_controls": sum(covered.values()), "targets_by_slot": dict(covered),
                             "reply_exceedances": counts["reply"], "done_exceedances": counts["done"]}
        outputs[str(cut)] = {"denominator": len(rows), "historical_exceedance_allowance": allowance,
                             "observed_exceedances": baseline, "bands_with_50us_margin": bands,
                             "target_count": len(target), "one_interval_replacements": results}
    return outputs


def native_owner_p99(fixture, slots, expected):
    plan = json.loads((fixture / "plan.json").read_bytes())["slots"]
    owners = {item["id"]: item["owner"] for item in plan}
    clocks = defaultdict(list)
    arms = Counter()
    marked = defaultdict(set)
    for path in sorted(fixture.glob("block-*.json")):
        block = json.loads(path.read_bytes())
        attempts = block["measurement"]["phase"]["attempts"]
        if len(owners) != len(plan) or sorted(item["id"] for item in attempts) != sorted(owners):
            raise ValueError(f"{path}: incomplete or duplicate native GET IDs")
        arms[block["arm"]] += len(attempts)
        marked[block["arm"]].add(block["marked"])
        for item in attempts:
            slot = item["owner_slot"]
            primary = item["primary"]
            if slot != owners[item["id"]] or item["endpoint_slot"] != slot or item["issue"] or primary["issue"]:
                raise ValueError(f"{path}: changed owner or unsuccessful native GET {item['id']}")
            schedule, started, reply, done = (item["scheduled_ns"], primary["start_ns"],
                                              primary["reply_ns"], item["done_ns"])
            if not 0 <= schedule <= started <= reply <= done:
                raise ValueError(f"{path}: invalid native GET timestamps for ID {item['id']}")
            clocks[block["arm"], slot].append((reply - schedule, reply - started, done - schedule, done - started))
    if arms != {"A": expected, "B": expected} or marked != {"A": {False}, "B": {True}}:
        raise ValueError(f"{fixture}: expected complete observer-off A and observer-on B arms")
    metrics = ("reply_from_schedule", "reply_from_sdk", "done_from_schedule", "done_from_sdk")
    result = {}
    for slot, role in sorted(slots.items()):
        a = clocks["A", slot]
        b = clocks["B", slot]
        if len(a) != len(b) or not a:
            raise ValueError(f"{fixture}: unequal sample count at physical slot {slot}")
        ranks = {metric: {"A_ns": rank(values_a, 99), "B_ns": rank(values_b, 99)}
                 for metric, values_a, values_b in zip(metrics, zip(*a), zip(*b))}
        for value in ranks.values():
            value["B_minus_A_percent"] = 100 * (value["B_ns"] - value["A_ns"]) / value["A_ns"]
        result[str(slot)] = {"role": role, "count_per_arm": len(a), "p99": ranks}
    return result


def summarize(directory, arm, expected_requests, ledger):
    replay = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    rows = [row for row in rows_from(directory) if row["arm"] == arm]
    expected = sum(sum(block["coverage"].values()) for block in replay["blocks"] if block["arm"] == arm)
    if len(rows) != expected or not rows or (expected_requests is not None and len(rows) != expected_requests):
        raise ValueError(f"{directory}: complete marked-ID coverage required for cohort analysis "
                         f"({len(rows)} rows, {expected} declared, {expected_requests} expected)")
    ranked = sorted(rows, key=lambda row: (row["reply"], row["block"], row["id"]))
    boundary = rank_index(len(ranked), 99)
    tail = ranked[boundary:]
    middle = middle_window(ranked)
    controls = controls_by_owner(middle)
    donors = {(row["block"], row["id"]): closest_controls(row, controls) for row in rows}
    owner_blocks = defaultdict(list)
    for row in ranked:
        owner_blocks[row["block"], row["slot"]].append(row)
    local_middle = list(chain.from_iterable(middle_window(group) for group in owner_blocks.values()))
    local_controls = controls_by_owner(local_middle)
    local_donors = {(row["block"], row["id"]): closest_controls(row, local_controls) for row in tail}
    scopes = {"all": ranked, "middle": middle, "owner_block_middle": local_middle, "tail_after_p99": tail}
    slots = {row["slot"]: row["role"] for row in rows}
    return {"schema_version": 1, "fixture_run_sha256": replay["fixture_run_sha256"],
            "arm": arm, "marked_requests": len(rows), "tail_count": len(tail),
            "scheduled_reply_p99_ns": ranked[boundary - 1]["reply"],
            "scheduled_done_p99_ns": rank((row["done"] for row in rows), 99),
            "roles": {name: {role: describe([row for row in selected if row["role"] == role])
                              for role in ("leader", "follower")} for name, selected in scopes.items()},
            "physical_slots": {str(slot): {"role": role, "cohorts": {
                name: describe([row for row in selected if row["slot"] == slot])
                for name, selected in scopes.items()}} for slot, role in sorted(slots.items())},
            "marked_blocks": {str(block): describe([row for row in rows if row["block"] == block])
                              for block in sorted({row["block"] for row in rows})},
            "tail_same_block_owner_excess": tail_comparison(tail, local_donors, ledger),
            "historical_sensitivity_ns": sensitivity(rows, donors, ledger)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--arm", default="B")
    parser.add_argument("--expected-requests", type=int)
    parser.add_argument("--fixture", type=Path, help="include observer-off and observer-on native p99 by physical owner")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    with gzip.open(args.out / "cohort-ids.jsonl.gz", "xt", encoding="utf-8") as file:
        summary = summarize(args.replay, args.arm, args.expected_requests,
                            lambda row: file.write(json.dumps(row, separators=(",", ":")) + "\n"))
    if args.fixture:
        slots = {int(slot): value["role"] for slot, value in summary["physical_slots"].items()}
        summary["native_control_by_physical_slot"] = native_owner_p99(args.fixture, slots, summary["marked_requests"])
    with (args.out / "summary.json").open("x", encoding="utf-8", newline="\n") as output:
        json.dump(summary, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    main()

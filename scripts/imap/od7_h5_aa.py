#!/usr/bin/env python3
"""Replay the exploratory client timing proxy on the twelve sealed H4 GET A/A pairs."""

import argparse
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from hashlib import file_digest, sha256
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
H4 = Path("target/od7-pipeline-075/h4-ax42")
CAMPAIGN = Path("controller-01/campaign-source-06")
SCOPE = Path("docs/testing/imap/0.75/od7-h5-h6-155/offline-scope.json")
INVENTORY = Path("docs/testing/imap/0.75/od7-ax42-154/archive-sha256.txt")
OUTPUTS = ("summary.json", "linux-27-discordant.jsonl")
FROZEN = {
    "scope": "200335d03b061cd5d3885dd344488a3d2b4d9aafdfd183c13fd111e032650f26",
    "controller_sha256": "5cae3231f8353d1e0782392d25cc259d0f5b66dc0947f326387df45bf0be49fe",
    "summary_sha256": "55b67be59ccd7eb2411d2377bf6e21fc49b9d78832793b02eb97713c23fe8245",
    "closed_archive_manifest_sha256": "f801a53c34f0fbf4cb18f5d01030df6b04f10cb9136d6db283e7018e1f4f74bf",
}
SLOTS = {
    first + i: (mode, i + 1, order)
    for mode, first in (("c1", 16), ("tokio", 21), ("linux", 26))
    for i, order in enumerate(("ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB"))
}
BLOCK_SIZE = 12_288
PARTITIONS = 271
CLOCKS = ("reply_from_schedule", "reply_from_sdk")
NEAR = (100_000, 200_000, 350_000)
CUT = 7_000_000
MEMBERS = range(3)
RELATIONS = ("same", "other_plus_1", "other_plus_2")
CASES = ("neither", "A_only", "B_only", "both")


def require(condition, label):
    if not condition:
        raise ValueError(label)


def verified_bytes(path, expected, size=None):
    raw = path.read_bytes()
    require((size is None or len(raw) == size) and sha256(raw).hexdigest() == expected,
            f"{path}: SHA-256 or size mismatch")
    return raw


def verified_json(path, expected, size=None):
    return json.loads(verified_bytes(path, expected, size))


@dataclass(frozen=True, slots=True)
class Get:
    block: int
    id: int
    slot: int
    partition: int
    scheduled: int
    start: int
    reply: int

    def latency(self, clock):
        return self.reply - (self.scheduled if clock == CLOCKS[0] else self.start)


def read_plan(plan, leader_slot, run):
    require((plan["family"], plan["route"], plan["payload_bytes"], plan["seed"], plan["phase"])
            == ("read", "owner", 128, 75007, "h4-ax42"), "wrong owner GET plan")
    placement = plan["placement"]
    roster = [row["node_id"] for row in placement["members"]]
    leader = placement["leader"]["node_id"]
    require(len(roster) == len(set(roster)) == len(run["members"]) == 3
            and leader_slot in MEMBERS and roster[leader_slot] == leader, "wrong planned leader")
    for slot, member in enumerate(run["members"]):
        require((member["slot"], member["node_id"], member["connection_generation"], member["loopback"])
                == (slot, roster[slot], 75001 + slot, True), f"wrong endpoint identity at slot {slot}")
    primary = placement["primary"]
    require(len(primary) == PARTITIONS and set(primary) == set(MEMBERS), "wrong primary roster")
    require(len(plan["slots"]) == BLOCK_SIZE, "wrong plan ID count")
    routes = []
    for i, row in enumerate(plan["slots"]):
        require(row["id"] == i and row["operation"] == "get" and not row["predecessors"]
                and len(row["partitions"]) == 1, f"invalid plan ID {i}")
        partition = row["partitions"][0]
        require(type(partition) is int and 0 <= partition < len(primary)
                and row["endpoint"] == row["owner"] == primary[partition], f"wrong plan route for {i}")
        routes.append((row["owner"], partition))
    return routes


def parse_block(raw, index, mode, arm, plan_sha, routes):
    label = f"{mode} block {index}"
    require((raw["index"], raw["arm"], raw["generator"], raw["plan_sha256"])
            == (index, arm, mode, plan_sha) and raw["marked"] is False
            and raw["server_marks"] is None and raw["passed"] is True and raw["issue"] is None,
            f"{label}: wrong block identity, plan, marks or outcome")
    measurement = raw["measurement"]
    phase = measurement["phase"]
    require(measurement["passed"] is True and measurement["transport"] is None
            and measurement["stop_reason"] is None and phase["first_failure_id"] is None
            and phase["planned"] == len(phase["attempts"]) == len(routes), f"{label}: incomplete GET phase")
    ids = set()
    rows = []
    for row in phase["attempts"]:
        i = row["id"]
        require(type(i) is int and 0 <= i < len(routes) and i not in ids,
                f"{label}: invalid or duplicate ID {i}")
        ids.add(i)
        slot, partition = routes[i]
        primary = row["primary"]
        require(row["owner_slot"] == row["endpoint_slot"] == slot and row["issue"] is None
                and primary["issue"] is None and row["restore"] is None,
                f"{label}, ID {i}: route or outcome differs")
        scheduled, start, reply, done = row["scheduled_ns"], primary["start_ns"], primary["reply_ns"], row["done_ns"]
        require(all(type(t) is int for t in (scheduled, start, reply, done))
                and 0 <= scheduled <= start <= reply <= done, f"{label}, ID {i}: invalid client chronology")
        rows.append(Get(index, i, slot, partition, scheduled, start, reply))
    return sorted(rows, key=lambda row: row.id)


class Starts:
    def __init__(self, rows):
        require(rows and all(row.block == rows[0].block for row in rows), "starts must be from one block")
        self.block = rows[0].block
        self.endpoints = [sorted((row.start, row.id) for row in rows if row.slot == slot) for slot in MEMBERS]
        self.times = [[stamp for stamp, _ in entries] for entries in self.endpoints]

    def after(self, row, slot):
        require(row.block == self.block, "GET and start index are from different blocks")
        times = self.times[slot]
        return bisect_right(times, row.start)

    def next(self, row):
        entries = self.endpoints[row.slot]
        index = self.after(row, row.slot)
        if index == len(entries):
            return None, False
        tied = index + 1 < len(entries) and entries[index][0] == entries[index + 1][0]
        return entries[index], tied

    def distances(self, row, slot):
        times = self.times[slot]
        first = self.after(row, slot)
        if first == len(times):
            return "no_later_in_block", None, None
        if times[first] > row.reply:
            return "first_after_reply", None, None
        last = bisect_right(times, row.reply, lo=first) - 1
        return "has_later_by_reply", row.reply - times[first], row.reply - times[last]


def slot_counts(rows):
    counts = Counter(row.slot for row in rows)
    return [counts[slot] for slot in MEMBERS]


def planned_structure(rows, period=PARTITIONS):
    rows = sorted(rows, key=lambda row: row.id)
    require(rows and all(row.block == rows[0].block and row.id == index for index, row in enumerate(rows)),
            "structural calculation needs one complete block plan")
    partitions = [row.partition for row in rows]
    first_cycle = set(partitions[:period])
    matching = sum(a == b for a, b in zip(partitions, partitions[period:]))
    compared = max(0, len(partitions) - period)
    cycles, remainder = divmod(len(partitions), period)
    expected = set(range(period))
    gaps = [None] * len(rows)
    next_id = [None] * len(MEMBERS)
    for row in reversed(rows):
        successor = next_id[row.slot]
        if successor is not None:
            gaps[row.id] = successor - row.id
        next_id[row.slot] = row.id
    return {
        "period_id": period, "compared_ids": compared, "matching_ids": matching,
        "exact_repetition": compared > 0 and matching == compared,
        "first_cycle_unique_partitions": len(first_cycle), "first_cycle_complete": first_cycle == expected,
        "complete_cycles": cycles, "partial_cycle_ids": remainder,
        "complete_cycles_with_all_partitions": sum(
            set(partitions[start:start + period]) == expected for start in range(0, cycles * period, period)
        ),
    }, gaps


def planned_gap_counts(rows, gaps):
    counts = [Counter() for _ in MEMBERS]
    for row in rows:
        counts[row.slot][gaps[row.id]] += 1
    return [{
        "n": sum(count.values()), "no_next_id": count[None],
        "by_id_gap": {gap: n for gap, n in count.items() if gap is not None},
    } for count in counts]


def discordant_partition_gaps(examples, planned_gaps):
    counts = Counter()
    for row in examples:
        id_ = row["id"]
        slow = row.get("slow_next_id")
        fast = row.get("fast_next_id")
        a, b = (slow, fast) if row["side"] == "A_only" else (fast, slow)
        counts[(row["partition"], None if a is None else a - id_,
                None if b is None else b - id_, planned_gaps[id_])] += 1
    fields = ("partition", "actual_next_id_gap_A", "actual_next_id_gap_B", "planned_next_same_owner_id_gap", "count")
    return [dict(zip(fields, (*values, n))) for values, n in sorted(
        counts.items(), key=lambda item: tuple(float("-inf") if value is None else value for value in item[0])
    )]


def proximity(rows, starts):
    sources = [{name: Counter() for name in RELATIONS} for _ in MEMBERS]
    for row in rows:
        for offset, counts in enumerate(sources[row.slot].values()):
            state, first, last = starts[row.block].distances(row, (row.slot + offset) % 3)
            counts[state] += 1
            if first is not None:
                for us in NEAR:
                    counts["first", us] += first <= us
                    counts["last", us] += last <= us
    totals = {name: sum((source[name] for source in sources), Counter()) for name in RELATIONS}

    def compact(counters):
        return {
            name: {
                **{state: counts[state] for state in
                   ("no_later_in_block", "first_after_reply", "has_later_by_reply")},
                **{edge: [counts[edge, us] for us in NEAR] for edge in ("first", "last")},
            }
            for name, counts in counters.items()
        }

    return {
        "n": len(rows), "by_slot": slot_counts(rows), "relations": compact(totals),
        "relations_by_source_slot": [compact(source) for source in sources],
    }


def rank(rows, clock):
    ordered = sorted(rows, key=lambda row: (row.latency(clock), row.block, row.id))
    position = len(ordered) - len(ordered) // 100
    return position, ordered[position - 1], ordered[position:]


def rank_detail(rows, clock):
    position, pivot, tail = rank(rows, clock)
    pivot_ns = pivot.latency(clock)
    return {
        "n": len(rows), "rank": position, "p99_ns": pivot_ns,
        "pivot": [pivot.block, pivot.id, pivot.slot],
        "above_rank_by_slot": slot_counts(tail),
        "strictly_above_pivot_value": sum(row.latency(clock) > pivot_ns for row in tail),
    }, tail


def compare_p99(arms, leader, expected):
    result = {}
    for group, slot in [("all", None), *((f"follower_slot_{s}", s) for s in MEMBERS if s != leader)]:
        sample = {arm: [row for row in rows if slot is None or row.slot == slot] for arm, rows in arms.items()}
        result[group] = {}
        for clock in CLOCKS:
            a, b = (rank_detail(sample[arm], clock)[0] for arm in "AB")
            delta = b["p99_ns"] - a["p99_ns"]
            require(a["n"] == b["n"] and a["p99_ns"] > 0, f"{group}/{clock}: invalid A/A sample")
            gate = {
                "count_per_arm": a["n"], "a_p99_ns": a["p99_ns"], "b_p99_ns": b["p99_ns"],
                "b_minus_a_ns": delta,
                "outcome": "within_5_percent" if 20 * abs(delta) <= a["p99_ns"] else "outside_5_percent",
            }
            require(expected[group][clock] == gate, f"{group}/{clock}: A/A p99 differs from frozen H4")
            result[group][clock] = {"A": a, "B": b, **gate}
    return result


def align(a, b):
    require((a.block ^ 1, a.id, a.slot, a.partition) == (b.block, b.id, b.slot, b.partition),
            "adjacent blocks disagree on ID or route")


def adjacent_pairs(blocks, order, owner):
    result = []
    for index, arm in enumerate(order):
        if arm == "A":
            require(order[index ^ 1] == "B", "adjacent blocks must be opposite arms")
            for a, b in zip(blocks[index], blocks[index ^ 1], strict=True):
                align(a, b)
                if owner is None or a.slot == owner:
                    result.append((a, b))
    return result


def next_start_metrics(slow, fast, starts):
    (slow_next, slow_tied), (fast_next, fast_tied) = (starts[r.block].next(r) for r in (slow, fast))
    if slow_next is None or fast_next is None:
        return {"missing_next": True}
    slow_ns, slow_id = slow_next
    fast_ns, fast_id = fast_next
    same = slow_id == fast_id and not (slow_tied or fast_tied)
    slow_gap, fast_gap = slow_ns - slow.start, fast_ns - fast.start
    slow_delta, fast_delta = slow.reply - slow_ns, fast.reply - fast_ns
    return {
        "slow_next_id": slow_id, "fast_next_id": fast_id,
        "slow_next_gap_ns": slow_gap, "fast_next_gap_ns": fast_gap,
        "slow_reply_minus_next_ns": slow_delta, "fast_reply_minus_next_ns": fast_delta,
        "tied_next": slow_tied or fast_tied, "same_next_id": same,
        "same_next_id_both_gaps_gt_7ms": same and min(slow_gap, fast_gap) > CUT,
        "same_next_id_slow_reply_within_100us_fast_reply_before": same and 0 <= slow_delta <= NEAR[0] and fast_delta < 0,
        "strict_pattern": same and min(slow_gap, fast_gap) > CUT and 0 <= slow_delta <= NEAR[0] and fast_delta < 0,
    }


def paired_slice(pairs, starts, clock, label, selected):
    by_slot = {case: [0, 0, 0] for case in CASES}
    by_pair = {}
    pattern = Counter()
    pattern_by_slot = [0, 0, 0]
    details = []
    slow_rows, fast_rows = [], []
    for a, b in pairs:
        a_selected, b_selected = selected(a), selected(b)
        case = CASES[a_selected + 2 * b_selected]
        by_slot[case][a.slot] += 1
        by_pair.setdefault(str(min(a.block, b.block)), Counter())[case] += 1
        if a_selected == b_selected:
            continue
        slow, fast = (a, b) if a_selected else (b, a)
        require(label == "arm_p99_tail" or slow.latency(clock) > fast.latency(clock),
                "cut did not select the slower arm on its own clock")
        slow_rows.append(slow)
        fast_rows.append(fast)
        timing = next_start_metrics(slow, fast, starts)
        for field, yes in timing.items():
            if yes is True:
                pattern[field] += 1
        pattern_by_slot[slow.slot] += timing.get("strict_pattern", False)
        if label == "over_7ms":
            details.append({
                "id": a.id, "slot": a.slot, "partition": a.partition, "side": case,
                "A": [a.block, a.scheduled, a.start, a.reply], "B": [b.block, b.scheduled, b.start, b.reply],
                **timing,
            })
    return {
        "counts": {case: sum(values) for case, values in by_slot.items()},
        "by_slot": by_slot,
        "by_pair": {pair: {case: values[case] for case in CASES} for pair, values in by_pair.items()},
        "next_start_checks": {field: pattern[field] for field in (
            "missing_next", "tied_next", "same_next_id", "same_next_id_both_gaps_gt_7ms",
            "same_next_id_slow_reply_within_100us_fast_reply_before", "strict_pattern")},
        "strict_pattern_by_slot": pattern_by_slot,
        "selected_proximity": proximity(slow_rows, starts),
        "paired_unselected_proximity": proximity(fast_rows, starts),
    }, details


def failed_slices(slot, blocks, order, starts, arms):
    owner = 0 if slot == 21 else None
    pairs = adjacent_pairs(blocks, order, owner)
    diagnostics = {}
    examples = {}
    for clock in (CLOCKS[1:] if slot == 21 else CLOCKS):
        samples = {arm: [row for row in rows if owner is None or row.slot == owner] for arm, rows in arms.items()}
        ranked = {arm: rank_detail(rows, clock) for arm, rows in samples.items()}
        cohorts = {
            "over_7ms": lambda row: row.latency(clock) > CUT,
        }
        tail_ids = {(row.block, row.id) for _, tail in ranked.values() for row in tail}
        cohorts["arm_p99_tail"] = lambda row: (row.block, row.id) in tail_ids
        if slot == 21:
            for arm, (detail, _) in ranked.items():
                cut = detail["p99_ns"]
                cohorts[f"over_arm_{arm}_p99_ns"] = lambda row, cut=cut: row.latency(clock) > cut
        by_block = []
        for index, block in enumerate(blocks):
            rows = [row for row in block if owner is None or row.slot == owner]
            by_block.append({
                "block": index, "arm": order[index],
                "rank": rank_detail(rows, clock)[0],
                "over_7ms_by_slot": slot_counts(row for row in rows if row.latency(clock) > CUT),
            })
        cut_ranks = {}
        for arm, rows in samples.items():
            above = slot_counts(row for row in rows if row.latency(clock) > CUT)
            at_or_below = len(rows) - sum(above)
            cut_ranks[arm] = {
                "over_7ms_by_slot": above,
                "last_rank_at_or_below_7ms": at_or_below or None,
                "first_rank_over_7ms": at_or_below + 1 if sum(above) else None,
            }
        diagnostics[clock] = {
            "owner_slot": owner, "paired_count": len(pairs),
            "by_block": by_block, "over_7ms_ranks": cut_ranks,
            "by_half": [{arm: rank_detail([row for row in rows if row.block // 4 == half], clock)[0]
                         for arm, rows in samples.items()} for half in (0, 1)],
            "slices": {},
        }
        for label, selection in cohorts.items():
            stats, example_rows = paired_slice(pairs, starts, clock, label, selection)
            diagnostics[clock]["slices"][label] = stats
            if label == "over_7ms":
                examples[clock] = example_rows
    return diagnostics, examples


def load_pair(campaign, summary, controller, slot):
    mode, replicate, order = SLOTS[slot]
    name = f"get-{mode}-aa-{replicate}"
    row = summary["slots"][slot]
    entry = controller["attempts"][slot]
    spec = entry["attempt"]
    label = f"slot {slot} ({name})"
    expected_result = "not_admitted" if slot in (21, 27) else "verified"
    arm = {"generator": mode, "marked": False}
    require((row["slot"], row["id"], row["order"], row["measured_ids"], row["status"], row["result"], row["gate"])
            == (slot, name, order, 8 * BLOCK_SIZE, "completed", expected_result, True)
            and row["arm_a"] == row["arm_b"] == spec["arm_a"] == spec["arm_b"] == arm,
            f"{label}: wrong closed A/A summary")
    require((spec["slot"], spec["attempt_id"], spec["kind"], spec["stage"], spec["order"],
             spec["replicate"], spec["operations_per_block"], spec["warmup_operations"])
            == (slot, name, "owner_get", "aa", order, replicate, BLOCK_SIZE, 1024)
            and (entry["status"], entry["exit_code"], entry["stop_reason"]) == ("completed", 0, None)
            and entry["analysis"] == {"path": f"attempts/{name}/analysis.json",
                                     "sha256": row["analysis_sha256"], "status": expected_result}
            and entry["evidence"] == f"attempts/{name}/archive/data/evidence",
            f"{label}: wrong controller attempt or receipt")
    pair_dir = campaign / "attempts" / name
    with (pair_dir / "archive/evidence.tar.gz").open("rb") as stream:
        require(file_digest(stream, "sha256").hexdigest() == row["archive_sha256"], f"{label}: tar SHA-256 mismatch")
    analysis = verified_json(pair_dir / "analysis.json", row["analysis_sha256"])
    require((analysis["attempt_id"], analysis["status"], analysis["qualification"], analysis["tcp_wire"])
            == (name, expected_result, False, None)
            and analysis["comparison"]["p99"] == row["p99_ns"],
            f"{label}: verified analysis disagrees with closed summary")
    data = pair_dir / "archive/data"
    export = verified_json(data / "export-receipt.json", analysis["export_manifest_sha256"])
    require((export["scope"], export["area"], export["key"]) == ("ax42-source-06", "attempts", name),
            f"{label}: wrong export receipt")
    exported = export["files"]
    native = exported["evidence/manifest.json"]
    require(native["sha256"] == analysis["manifest_sha256"], f"{label}: manifest SHA-256 mismatch")
    evidence = data / "evidence"
    manifest = verified_json(evidence / "manifest.json", native["sha256"], native["bytes"])["files"]
    names = [f"block-{index:03d}.json" for index in range(len(order))]
    require({name for name in manifest if name.startswith("block-")} == set(names),
            f"{label}: unexpected block inventory")

    def checked(filename):
        seal = exported[f"evidence/{filename}"]
        require(seal["sha256"] == manifest[filename], f"{label}/{filename}: two manifests disagree")
        return verified_json(evidence / filename, seal["sha256"], seal["bytes"])

    run = checked("run.json")
    fields = ("kind", "stage", "order", "arm_a", "arm_b", "operations_per_block", "warmup_operations")
    require(all(run[key] == spec[key] for key in fields)
            and (run["payload_bytes"], run["seed"], run["tcp_wire"]) == (128, 75007, None),
            f"{label}: wrong native run parameters")
    verdict = checked("verdict.json")
    require((verdict["passed"], verdict["error"], verdict["attempted_blocks"], verdict["planned_blocks"])
            == (True, None, len(order), len(order)), f"{label}: incomplete native run")
    plan = checked("plan.json")
    require(manifest["plan.json"] == analysis["plan"]["sha256"], f"{label}: analysis plan mismatch")
    routes = read_plan(plan, row["leader_slot"], run)
    blocks = [
        parse_block(checked(filename), index, mode, order[index], manifest["plan.json"], routes)
        for index, filename in enumerate(names)
    ]
    return blocks, row, {
        "analysis_sha256": row["analysis_sha256"], "archive_sha256": row["archive_sha256"],
        "export_receipt_sha256": analysis["export_manifest_sha256"], "manifest_sha256": native["sha256"],
        "plan_sha256": manifest["plan.json"], "block_sha256": [manifest[filename] for filename in names],
    }


def replay(h4, scope_path, archive_manifest):
    scope = verified_json(scope_path, FROZEN["scope"])
    require(scope["exploratory_aa"]["slots"] == list(SLOTS) and scope["input"]["calibrations_excluded"] is True,
            "offline scope disagrees with A/A cohort")
    for key in ("controller_sha256", "summary_sha256", "closed_archive_manifest_sha256"):
        require(scope["input"][key] == FROZEN[key], f"offline scope differs on {key}")
    verified_bytes(archive_manifest, FROZEN["closed_archive_manifest_sha256"])
    summary = verified_json(h4 / "coordinator-02/summary-data.json", FROZEN["summary_sha256"])
    campaign = h4 / CAMPAIGN
    controller = verified_json(campaign / "controller.json", FROZEN["controller_sha256"])
    require(summary["controller_sha256"] == FROZEN["controller_sha256"]
            and len(summary["slots"]) == len(controller["attempts"]) == 34
            and controller["scope"] == "ax42-source-06", "wrong closed source-06 ledger")
    for slot in scope["input"]["unissued"]:
        require(summary["slots"][slot]["status"] == controller["attempts"][slot]["status"] == "unissued",
                f"comparison slot {slot} is no longer unissued")
    pairs = []
    examples = {}
    for slot, (mode, _, order) in SLOTS.items():
        blocks, row, hashes = load_pair(campaign, summary, controller, slot)
        cycle, planned_gaps = planned_structure(blocks[0])
        starts = [Starts(rows) for rows in blocks]
        arms = {arm: [r for i, block in enumerate(blocks) if order[i] == arm for r in block] for arm in "AB"}
        metrics = compare_p99(arms, row["leader_slot"], row["p99_ns"])
        arm_stats = {}
        gap_tails = {}
        for arm, rows in arms.items():
            require(len(rows) == 49_152, f"slot {slot}: incomplete arm {arm}")
            arm_stats[arm] = {"all": proximity(rows, starts)}
            for clock in CLOCKS:
                _, _, tail = rank(rows, clock)
                arm_stats[arm][clock + "_above_p99_rank"] = proximity(tail, starts)
                if clock == CLOCKS[0]:
                    gap_tails[arm] = planned_gap_counts(tail, planned_gaps)
        pair = {
            "slot": slot, "attempt": row["id"], "mode": mode, "order": order, "leader_slot": row["leader_slot"],
            "h4_outcome": row["result"], "hashes": hashes, "p99": metrics, "arms": arm_stats,
            "H4_release_intervals_under_100us": {
                arm: row["measured_arms"][arm]["release_intervals_under_100us"] for arm in "AB"
            },
            "plan_structure": {
                "partition_cycle": cycle,
                "plan_next_same_owner_gap_by_slot": planned_gap_counts(blocks[0], planned_gaps),
                "schedule_p99_tail_plan_next_same_owner_gap_by_slot": gap_tails,
            },
        }
        if slot in (21, 27):
            pair["failed_metric_diagnostics"], differing = failed_slices(slot, blocks, order, starts, arms)
            if slot == 27:
                for clock, rows in differing.items():
                    for example in rows:
                        key = (example["A"][0], example["id"], example["side"])
                        examples.setdefault(key, {**example, "discordant_clocks": []})["discordant_clocks"].append(clock)
                pair["plan_structure"]["discordant_partition_id_gaps"] = discordant_partition_gaps(
                    examples.values(), planned_gaps
                )
        pairs.append(pair)
    failures = [[pair["slot"], group, clock] for pair in pairs
                for group, metrics in pair["p99"].items() for clock, result in metrics.items()
                if result["outcome"] == "outside_5_percent"]
    return {
        "schema_version": 1, "scope": "exploratory timing proxy on closed H4 unmarked GET A/A",
        "windows_ns": NEAR, "descriptive_cut_ns": CUT, "frozen_sha256": FROZEN,
        "measured_gets": sum(arm["all"]["n"] for pair in pairs for arm in pair["arms"].values()),
        "failed_H4_checks": failures, "pairs": pairs,
    }, [examples[key] for key in sorted(examples)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--h4-root", type=Path, default=ROOT / H4)
    parser.add_argument("--scope", type=Path, default=ROOT / SCOPE)
    parser.add_argument("--archive-manifest", type=Path, default=ROOT / INVENTORY)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        paths = [args.output_dir / name for name in OUTPUTS]
        for path in paths:
            require(not (path.exists() or path.is_symlink()), f"output already exists: {path}")
        result, rows = replay(args.h4_root, args.scope, args.archive_manifest)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        for path, records in zip(paths, ([result], rows), strict=True):
            with path.open("x", encoding="utf-8", newline="\n") as output:
                for record in records:
                    output.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"OD7 H5 A/A: {error}", file=sys.stderr)
        return 2
    print(f"{result['measured_gets']} GETs in {len(result['pairs'])} pairs, "
          f"{len(result['failed_H4_checks'])} H4 checks outside threshold, {len(rows)} Linux discordant IDs")
    return 0


if __name__ == "__main__":
    sys.exit(main())

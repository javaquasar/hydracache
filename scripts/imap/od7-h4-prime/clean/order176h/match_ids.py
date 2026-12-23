"""Match the four closed comparison positions by traversal, arm, block, original ID and plan round."""

import argparse
from collections import Counter
import csv
from datetime import datetime
import json
from pathlib import Path

import numpy as np
import pandas as pd

from periods_comparison import MEASURED, POSITIONS, SCOPE, STAGE, fit_forward, need, periods, read, read_position, sha
from timeline import consecutive, gzip_out, timeline

ROOT = Path(__file__).resolve().parents[5]
TABLE = ROOT / "docs/testing/imap/0.75/od7-local-176a/tables/cohorts.csv"
TABLE_SHA = "c9a3299acfb4bd508237bcb8d9f95586a9d76ac3b53288267cc39bd83edc7dd5"
ORDINAL_SHA = "aeb3a8e64997971b769166658bed127286858fe0f2d1b659784200b36a6fd196"
COUNTS = dict(old_follower_5_plus=181, other_moved=181, other_neighbor_changed=272,
              other_streak_changed=90, reference=11564)


def cohorts(original, cap4):
    need(sha(TABLE) == TABLE_SHA, "unknown frozen cohorts")
    with TABLE.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    need(len(rows) == MEASURED, "cohort count")
    old, new = (x["measurement"]["slots"] for x in (original, cap4))
    need(original["measurement"]["keys"] == cap4["measurement"]["keys"]
         and original["warmup"] == cap4["warmup"] and len(old) == len(new) == MEASURED, "plan shape differs")
    omap, cmap = (x["order"]["mapping"] for x in (original, cap4))
    ids = np.arange(MEASURED, dtype=np.int64)
    inverse = np.array(cmap["ordinal_by_original"], dtype=np.int64)
    forward = np.array(cmap["original_by_ordinal"], dtype=np.int64)
    need(omap["original_by_ordinal"] == ids.tolist() == omap["ordinal_by_original"]
         and np.array_equal(np.sort(forward), ids) and np.array_equal(np.sort(inverse), ids)
         and np.array_equal(forward[inverse], ids) and np.array_equal(inverse[forward], ids), "not an inverse permutation")
    need(all(x["order"]["binding"]["ordinal_sha256"] == ORDINAL_SHA for x in (original, cap4))
         and all(omap[key] == cmap[key] and len(omap[key]) == count
                 for key, count in (("scheduled_ns", MEASURED), ("warmup_scheduled_ns", 1024))), "schedule or ordinal digest")
    owner = np.array([s["owner"] for s in old])
    owner_cap = np.array([s["owner"] for s in new])
    old_streak, new_streak = consecutive(owner), consecutive(owner_cap)
    need(np.all(new_streak[owner_cap < 2] <= 4), "cap4 planned streak exceeded")
    times = omap["scheduled_ns"]
    for role in range(3):
        subsequence = forward[owner_cap == role]
        need(np.array_equal(subsequence, ids[owner == role]), "owner FIFO changed")
    for old_id, (slot, row) in enumerate(zip(old, rows, strict=True)):
        new_id = int(inverse[old_id])
        need(slot["id"] == old_id and new[new_id] == (slot | {"id": new_id})
             and slot["operation"] == "get" and slot["owner"] == slot["endpoint"], "measured operation changed")
        prev = int(forward[new_id-1]) if new_id else -1
        following = int(forward[new_id+1]) if new_id+1 < MEASURED else MEASURED
        neighbor_changed = prev != old_id-1 or following != old_id+1
        if owner[old_id] < 2 and old_streak[old_id] >= 5:
            label = "old_follower_5_plus"
        elif old_id != new_id:
            label = "other_moved"
        elif neighbor_changed:
            label = "other_neighbor_changed"
        elif old_streak[old_id] != new_streak[new_id]:
            label = "other_streak_changed"
        else:
            label = "reference"
        expected = dict(original_id=old_id, cap4_ordinal=new_id, owner=slot["owner"], partition=slot["partitions"][0],
                        use_index=slot["use_index"], original_position=old_streak[old_id], cap4_position=new_streak[new_id],
                        slot_change=new_id-old_id, release_shift_ns=times[new_id]-times[old_id],
                        adjacent_id_changed=int(neighbor_changed), cohort=label)
        need({key: str(value) for key, value in expected.items()} == row, f"cohort mismatch at ID {old_id}")
    need(Counter(row["cohort"] for row in rows) == COUNTS
         and sum(row["cohort"] == "old_follower_5_plus" and row["slot_change"] == "0" for row in rows) == 45,
         "cohort priority differs")
    frame = pd.DataFrame(rows)
    for key in frame.columns.drop("cohort"):
        frame[key] = frame[key].astype("int64")
    return frame, inverse


def timing_block(position, index, centers):
    block = position["blocks"][index]
    arms = position["arms"]
    need(arms[index] == block["arm"] and block["index"] == index, "mislabelled block")
    phase = block["measurement"]
    wb, _, wh, _, _, wr, wo = periods.phase_samples(block["warmup"], 1024)
    mb, ml, _, scheduled, start, reply, owners = periods.phase_samples(phase, MEASURED)
    origin = position["blocks"][0]["measurement"]["clock"]["start_mono_ns"]
    need(ml > wh + wr.max(), "ambiguous warmup boundary")
    slots, warmup_slots = position["measurement"]["slots"], position["warmup"]["slots"]
    mapping = position["order"]["mapping"]
    need(np.array_equal(owners, [s["owner"] for s in slots]) and np.array_equal(scheduled, mapping["scheduled_ns"])
         and np.array_equal(wo, [s["owner"] for s in warmup_slots]), "actual order or owner differs from the plan")
    schedule_warmup = [r["scheduled_ns"] for r in sorted(block["warmup"]["phase"]["attempts"], key=lambda r: r["id"])]
    need(schedule_warmup == mapping["warmup_scheduled_ns"], "actual warmup schedule differs from the plan")
    state = timeline(start, reply, owners, [int(wr[wo == slot].max()) + wb - mb for slot in range(3)])
    rows = sorted(phase["phase"]["attempts"], key=lambda row: row["id"])
    released = np.array([r["released_ns"] for r in rows], dtype=np.int64)
    admitted = np.array([r["permit_ns"] for r in rows], dtype=np.int64)
    need(np.all(scheduled <= released) and np.all(released <= admitted) and np.all(admitted <= start)
         and np.all(released[1:] >= released[:-1]) and np.all(admitted[1:] >= admitted[:-1]), "order of timer or admission")
    reverse = periods.sdk_streak_with_reverse_ties(start, owners)
    base = mb-origin
    phase_distance = periods.distance(base + scheduled, centers, 750*periods.MS)
    start_distance = periods.distance(base + start, centers, 750*periods.MS)
    result = pd.DataFrame(dict(scheduled_ns=scheduled, released_ns=released, admitted_ns=admitted, sdk_start_ns=start,
                               reply_ns=reply, block_origin_ns=base, schedule_ns=reply-scheduled, sdk_ns=reply-start,
                               period_inside=np.where(index >= 2, (phase_distance <= 2*periods.MS).astype(int), -1),
                               period_inside_sdk=np.where(index >= 2, (start_distance <= 2*periods.MS).astype(int), -1),
                               sdk_reverse_streak=reverse, value_sha256=[r["observed_value_sha256"] for r in rows], **state))
    bounds = dict(traversal=position["traversal"], variant=position["variant"], block=index, arm=block["arm"],
                  n=len(result), adjacent_sdk_inversions=int(np.count_nonzero(start[1:] < start[:-1])),
                  sdk_tied_rows=int(np.count_nonzero(state["start_ties"])),
                  sdk_rank_displaced_stable=int(np.count_nonzero(state["start_rank"] != np.arange(MEASURED))),
                  longest_follower_sdk_streak=int(max(state["sdk_streak"][owners < 2])),
                  longest_follower_reverse_ties_streak=int(max(reverse[owners < 2])))
    for slot in (0, 1, 2):
        times = start[owners == slot]
        bounds[f"slot_{slot}_adjacent_inversions"] = int(np.count_nonzero(times[1:] < times[:-1]))
    for label, mask in (("first_inversion", start[1:] < start[:-1]), ("first_adjacent_tie", start[1:] == start[:-1])):
        indices = np.flatnonzero(mask)
        bounds[label+"_ordinal"] = int(indices[0]+1) if indices.size else ""
    return result, bounds


def match_block(template, inverse, orig, cap, index, centers):
    first, a = timing_block(orig, index, centers[0])
    second, b = timing_block(cap, index, centers[1])
    second = second.iloc[inverse].reset_index(drop=True)
    need(np.array_equal(first["value_sha256"], second["value_sha256"]), "matched value differs")
    match = template.copy()
    match.insert(0, "block", index)
    match.insert(0, "arm", orig["arms"][index])
    match.insert(0, "traversal", orig["traversal"])
    match = match.join(first.add_prefix("original_")).join(second.add_prefix("cap4_"))
    for clock in ("sdk", "schedule"):
        match["delta_" + clock + "_ns"] = match["cap4_"+clock+"_ns"] - match["original_"+clock+"_ns"]
    return match, [a, b]


def percentile(series, permille):
    values = series.to_numpy(dtype=np.int64)
    rank = (permille * len(values) + 999)//1000
    return int(np.partition(values, rank-1)[rank-1])


def cohort_summary(frame):
    """Keep arm and traversal denominators explicit. All ranks retain every ID in their population."""
    for arm in "AB":
        arm_rows = frame[frame["arm"] == arm]
        need(len(arm_rows) == 49152, "invalid arm denominator")
        for owner in ("all", 0, 1, 2):
            owner_rows = arm_rows if owner == "all" else arm_rows[arm_rows["owner"] == owner]
            need(len(owner_rows) == (49152 if owner == "all" else (16500, 16324, 16328)[owner]), "owner denominator")
            for label in ("all", *COUNTS):
                group = owner_rows if label == "all" else owner_rows[owner_rows["cohort"] == label]
                if group.empty:
                    continue
                row = dict(traversal=int(frame["traversal"].iloc[0]), arm=arm,
                           role="all" if owner == "all" else periods.ROLES[owner], cohort=label, n=len(group))
                for variant in ("original", "cap4"):
                    for clock in ("sdk", "schedule"):
                        values = group[f"{variant}_{clock}_ns"]
                        for label_rank, numerator in (("p50", 500), ("p99", 990), ("p999", 999)):
                            row[f"{variant}_{clock}_{label_rank}_ns"] = percentile(values, numerator)
                    no_same = group[f"{variant}_same"] == 0
                    no_other = group[f"{variant}_other"] == 0
                    row[f"{variant}_no_same_n"] = int(no_same.sum())
                    row[f"{variant}_empty_n"] = int((no_same & no_other).sum())
                    for key in ("same", "other", "start_gap_ns", "reply_gap_ns", "since_same_reply_ns", "since_any_reply_ns"):
                        values = group[f"{variant}_{key}"]
                        if key in ("start_gap_ns", "reply_gap_ns"):
                            values = values[group[f"{variant}_previous_id"] >= 0]
                        row[f"{variant}_{key}_median"] = percentile(values, 500) if len(values) else None
                        row[f"{variant}_{key}_p99"] = percentile(values, 990) if len(values) else None
                        row[f"{variant}_{key}_n"] = len(values)
                    row[variant+"_sdk_ge_1200000_n"] = int((group[variant+"_sdk_ns"] >= periods.FIXED).sum())
                    row[variant+"_sdk_ge_1200000_fraction"] = row[variant+"_sdk_ge_1200000_n"] / len(group)
                for clock in ("sdk", "schedule"):
                    orig = row[f"original_{clock}_p99_ns"]
                    cap = row[f"cap4_{clock}_p99_ns"]
                    row[f"delta_{clock}_p99_ns"] = cap-orig
                    row[f"delta_{clock}_p99_percent"] = 100.0 * (cap-orig) / orig
                row["delta_sdk_ge_1200000_n"] = row["cap4_sdk_ge_1200000_n"] - row["original_sdk_ge_1200000_n"]
                yield row


def observed_centers(section, name, position):
    obs = section / "observations" / name
    doc = read(obs / "summary.json")
    transfer = position["transfer"]
    need(all(doc[key] == transfer[key] for key in ("archive_sha256", "manifest_sha256"))
         and doc["position"] == name and doc["arm_order"] == position["arms"]
         and doc["stage"] == STAGE and doc["traversal"] == position["traversal"]
         and doc["variant"] == position["variant"], "observation does not belong to this position")
    frame, _, _ = periods.observations(position["blocks"], position["arms"])
    forward = fit_forward(frame)
    need(forward == doc["forward_centers_ns"], "saved period centers differ")
    return forward


def run(section, output):
    positions = section / SCOPE / "attempts"
    need({p.name for p in positions.iterdir()} == set(POSITIONS), "expected four closed positions")
    summaries, boundaries, evidence, pairs = [], [], [], []
    identities, children = set(), set()
    previous = None
    common = None
    for traversal in (1, 2):
        pair, centers = {}, {}
        for name, (variant, pass_no, _) in POSITIONS.items():
            if pass_no != traversal:
                continue
            x = read_position(positions / name)
            job, transfer, cleanup, members = (x[key] for key in ("job", "transfer", "cleanup", "members"))
            start = datetime.fromisoformat(job["started_utc"])
            closed = datetime.fromisoformat(cleanup["utc"])
            need(start < closed and (previous is None or previous <= start), "comparison order or cleanup chronology")
            previous = closed
            inc = {(m["pid"], m["start"]) for m in members["members"]}
            need(members["id"] not in identities and len(inc) == 3 and not inc & children, "S2 incarnation repeated")
            identities.add(members["id"])
            children |= inc
            identity = (job["build_receipt_sha256"], job["registration_sha256"], transfer["session"])
            if common is None:
                common = identity
            need(identity == common, "comparison registry or build changed")
            centers[variant] = observed_centers(section, name, x)
            pair[variant] = x
            evidence.append(dict(position=name, **{k:transfer[k] for k in ("archive_sha256", "manifest_sha256")},
                                 forward_period_centers_ns=centers[variant]))
        orig, cap = pair["original"], pair["cap4"]
        need(orig["arms"] == cap["arms"], "crossed arms in a traversal")
        base, inverse = cohorts(orig, cap)
        blocks = []
        for index in range(8):
            matched, measures = match_block(base, inverse, orig, cap, index, (centers["original"], centers["cap4"]))
            blocks.append(matched)
            boundaries.extend(measures)
        whole = pd.concat(blocks, ignore_index=True)
        need(len(whole) == 8*MEASURED and not whole[["arm", "block", "original_id", "use_index"]].duplicated().any(),
             "matched duplicate or missing ID")
        summaries.extend(cohort_summary(whole))
        pairs.append(whole)
    output.mkdir()
    raw = pd.concat(pairs, ignore_index=True)
    need(len(raw) == 16*MEASURED and len(boundaries) == 32, "incomplete comparison")
    gzip_out(raw, output / "matched.csv.gz")
    periods.save_csv(output, "cohorts.csv", summaries)
    periods.save_csv(output, "sdk-order.csv", boundaries)
    drift = drift_rows(summaries)
    periods.save_csv(output, "drift.csv", drift)
    doc = dict(positions=evidence, matched_count=len(raw), counts_per_block=COUNTS, traversal_count=2,
               threshold_ns=periods.FIXED, delta="cap4_minus_original",
               period_unscored_blocks=[0, 1], scope=SCOPE, s2_distinct=True,
               sdk_equal_time_orders=["scheduled_id", "reverse_scheduled_id"],
               files={name:sha(output / name) for name in ("matched.csv.gz", "cohorts.csv", "sdk-order.csv", "drift.csv")})
    with (output / "summary.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(doc, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
    print(len(raw), "matched GET pairs across two traversals", len(summaries), "cohort rows")


def drift_rows(summaries):
    """Keep the per-pass changes side by side and describe their difference."""
    by_pass = {}
    for row in summaries:
        key = (row["arm"], row["role"], row["cohort"])
        by_pass.setdefault(row["traversal"], {})[key] = row
    need(by_pass[1].keys() == by_pass[2].keys(), "different summaries between traversals")
    fields = ("delta_schedule_p99_ns", "delta_sdk_p99_ns", "delta_sdk_ge_1200000_n")
    drift = []
    for (arm, role, cohort), first in by_pass[1].items():
        second = by_pass[2][arm, role, cohort]
        need(first["n"] == second["n"], "different denominators between traversals")
        observed = dict(arm=arm, role=role, cohort=cohort, n=first["n"])
        for field in fields:
            observed[f"traversal_1_{field}"] = first[field]
            observed[f"traversal_2_{field}"] = second[field]
            observed[f"traversal_2_minus_1_{field}"] = second[field] - first[field]
        drift.append(observed)
    return drift


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section", type=Path)
    cli.add_argument("output", type=Path)
    run(**vars(cli.parse_args()))

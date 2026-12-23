"""Reproduce the §176 period controls for one closed, eight-block Linux A/A archive."""

import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tail176"))
from periods import FIXED, MS, distance, fit
from timeline import MAP, consecutive, need, nearest, read, sha, timeline

ARMS = {"ABBABAAB", "BAABABBA"}
NEW = re.compile(r"aa-[1-4]-(original|cap4)")
OLD = re.compile(r"aa-e-linux-[1-4]")
PHASES = {"warmup": 1024, "measurement": 12288}
ROLES = ("F0", "F1", "L2")
LAGS = (745, 750, 755)


def save_csv(output, name, rows):
    with (output / name).open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def loaded_blocks(attempt, historical):
    name = attempt.name
    expected_scope = "s2-175c-aa" if historical else "order176e-176g-aa"
    need((OLD if historical else NEW).fullmatch(name) and attempt.parent.parent.name == expected_scope
         and attempt.parent.name == "attempts", "expected one A/A attempt")
    archive = attempt / "archive"
    receipt = read(archive / "verified-transfer.json")
    journal = attempt / "journal"
    cleanup = read(journal / "journal-disposal.json")
    need(receipt["area"] == "attempts" and receipt["scope"] == cleanup["scope"] == expected_scope
         and receipt["key"] == cleanup["attempt_id"] == name and receipt["session"] == cleanup["session"]
         and cleanup["transfer_manifest_sha256"] == receipt["manifest_sha256"]
         and cleanup["journal_removed"] is True and (journal / "ssh.exit-code").read_text().strip() == "0",
         "cleanup does not close this transfer")
    file = archive / "evidence.tar.gz"
    need(sha(file) == receipt["archive_sha256"], "changed archive")
    items = {"attempt-receipt.json", "config.json", "evidence/run.json"}
    blocks = [f"evidence/block-{index:03}.json" for index in range(8)]
    items.update(blocks)
    parsed = {}
    with tarfile.open(file, "r|gz") as stream:
        first = stream.next()
        need(first and first.isfile() and first.name == "export-receipt.json", "missing export seal")
        raw = stream.extractfile(first).read()
        need(hashlib.sha256(raw).hexdigest() == receipt["manifest_sha256"], "changed export seal")
        seal = json.loads(raw)
        need(all(seal[key] == receipt[key] for key in ("scope", "session", "area", "key"))
             and len(seal["files"]) == receipt["files_checked"], "export seal differs")
        seen = {"export-receipt.json"}
        for member in iter(stream.next, None):
            key = member.name
            need(key not in seen and member.isfile() and key in seal["files"]
                 and member.size == seal["files"][key]["bytes"], "unexpected archive member")
            seen.add(key)
            if key in items:
                raw = stream.extractfile(member).read()
                need(hashlib.sha256(raw).hexdigest() == seal["files"][key]["sha256"], "changed data member")
                if key == "attempt-receipt.json":
                    need(raw == (attempt / key).read_bytes(), "launch receipt differs from export")
                parsed[key] = json.loads(raw)
        need(seen == set(seal["files"]) | {"export-receipt.json"} and set(parsed) == items,
             "incomplete export inventory")
    job = parsed["attempt-receipt.json"]
    run = parsed["evidence/run.json"]
    cfg = parsed["config.json"]
    need(job["status"] == "completed" and job["stop_reason"] is None and job["exit_code"] == 0
         and job["scope"] == expected_scope == job["attempt"]["scope"]
         and job["attempt"]["attempt_id"] == name and job["host_qdisc_unchanged"] is True
         and run["map_sha256"] == job["attempt"]["map_sha256"] == MAP, "attempt did not complete as registered")
    arms = run["order"]
    need(arms in ARMS and all(doc["order"] == arms and doc["stage"] == "aa" and doc["kind"] == "owner_get"
             and doc["quickack_variant"] == "E" and doc["warmup_operations"] == 1024
             and doc["operations_per_block"] == 12288
             and doc["arm_a"] == doc["arm_b"] == {"generator": "linux", "marked": False}
             for doc in (run, cfg, job["attempt"]))
         and cfg["observation_sensors"] == run["observation_sensors"] == job["attempt"]["sensors"] == "off",
         "not an E/Linux A/A")
    return [parsed[key] for key in blocks], arms, receipt


def phase_samples(raw, count):
    clock = raw["clock"]
    before, after = clock["bridge_before_ns"], clock["bridge_after_ns"]
    base = clock["start_mono_ns"]
    need(before <= after and base == (before + after) // 2 + clock["start_lead_ns"], "wrong monotonic bridge")
    phase = raw["phase"]
    rows = sorted(phase["attempts"], key=lambda row: row["id"])
    need(raw["passed"] and raw["stop_reason"] is None and raw["transport"] is None
         and len(rows) == count == phase["planned"] and phase["first_failure_id"] is None, "incomplete phase")
    values = []
    for index, row in enumerate(rows):
        primary = row["primary"]
        owner = row["owner_slot"]
        scheduled, start, reply = row["scheduled_ns"], primary["start_ns"], primary["reply_ns"]
        need(row["id"] == index and owner == row["endpoint_slot"] and owner in (0, 1, 2)
             and row["issue"] is primary["issue"] is row["restore"] is None
             and 0 <= scheduled <= start < reply <= row["done_ns"] <= phase["elapsed_ns"], "invalid phase ID or clocks")
        values.append((scheduled, start, reply, owner))
    planned, starts, replies, owners = np.asarray(values, dtype=np.int64).T
    need(np.all(np.diff(planned) > 0) and set(owners) == {0, 1, 2}, "invalid scheduled IDs or placement")
    return base, before + clock["start_lead_ns"], after + clock["start_lead_ns"], planned, starts, replies, owners


def observations(blocks, arms):
    measurements, warm_events, bridge = [], [], []
    origin = blocks[0]["measurement"]["clock"]["start_mono_ns"]
    previous_end = None
    for index, (arm, block) in enumerate(zip(arms, blocks, strict=True)):
        need(block["index"] == index and block["arm"] == arm and block["generator"] == "linux"
             and block["marked"] is False and block["passed"] and block["issue"] is None
             and block["server_marks"] is None and block["server_off"]["Ok"]["unchanged"], "wrong block")
        wb, wl, wh, _, ws, wr, wo = phase_samples(block["warmup"], PHASES["warmup"])
        mb, ml, mh, plan, start, reply, owners = phase_samples(block["measurement"], PHASES["measurement"])
        if previous_end is not None:
            need(wl > previous_end, "overlapping blocks")
        previous_end = mh + block["measurement"]["phase"]["elapsed_ns"]
        need(ml > wh + wr.max(), "ambiguous warmup boundary")
        bridge.extend((wh - wl, mh - ml))
        warm_last = [wr[wo == slot].max() + wb - mb for slot in range(3)]
        warm_state = timeline(ws, wr, wo, [-1] * 3)
        warm_events.extend(wb + ws[(warm_state["same"] == 0) & (wr - ws >= FIXED)] - origin)
        state = timeline(start, reply, owners, warm_last)
        alternate_streak = sdk_streak_with_reverse_ties(start, owners)
        measurements.append(dict(planned=mb+plan-origin, start=mb+start-origin, sdk=reply-start,
                                 schedule=reply-plan, owner=owners, same=state["same"], other=state["other"],
                                 first=state["first_owner"], sdk_streak=state["sdk_streak"], streak=state["streak"],
                                 sdk_reverse_streak=alternate_streak,
                                 ties=state["start_ties"], block=np.full(len(plan), index), arm=np.full(len(plan), arm)))
    frame = {key: np.concatenate([x[key] for x in measurements]) for key in measurements[0]}
    return frame, np.asarray(warm_events, dtype=np.int64), max(bridge)


def sdk_streak_with_reverse_ties(starts, owners):
    order = np.lexsort((-np.arange(len(starts)), starts))
    result = np.empty_like(order)
    result[order] = consecutive(owners[order])
    return result


def lag_counts(times, slow, lags=LAGS):
    """Keep ordered pairs within a block. First member is slow, both have no earlier active same-owner GET."""
    cumulative = np.r_[0, slow.cumsum()]
    for lag in lags:
        targets = times[slow] + lag * MS
        left = times.searchsorted(targets - 2*MS, side="left")
        right = times.searchsorted(targets + 2*MS, side="right")
        yield dict(lag_ms=lag, pairs=int((right-left).sum()), both_slow=int((cumulative[right]-cumulative[left]).sum()))


def mask_groups(frame, extra):
    eligible = frame["same"] == 0
    arms = {"all": np.ones(len(eligible), dtype=bool), "A": frame["arm"] == "A", "B": frame["arm"] == "B"}
    roles = {"all": arms["all"], **{role: frame["owner"] == i for i, role in enumerate(ROLES)}}
    states = {"all": arms["all"], "no_same": eligible, "same": ~eligible,
              "empty": eligible & (frame["other"] == 0), "first_no_same": eligible & (frame["first"] == 1),
              "sdk_series_first_no_same": eligible & (frame["sdk_streak"] == 1)}
    for arm, amask in arms.items():
        for role, rmask in roles.items():
            base = amask & rmask
            for label, state in states.items():
                yield arm, role, label, base & state
            if extra:
                orders = [("schedule", "streak"), ("sdk", "sdk_streak")]
                if np.any(frame["ties"]):
                    orders.append(("sdk_reverse", "sdk_reverse_streak"))
                for clock, key in orders:
                    yield arm, role, clock+"_streak_1", base & (frame[key] == 1)
                    yield arm, role, clock+"_streak_2_to_4", base & (frame[key] >= 2) & (frame[key] <= 4)
                    yield arm, role, clock+"_streak_5_plus", base & (frame[key] >= 5)


def counts(data, groups, inside, at_start, fixed, sdk_tail, schedule_tail):
    for arm, role, state, use in groups:
        n = int(use.sum())
        h = use & inside
        s = use & at_start
        result = dict(arm=arm, role=role, state=state, n=n, inside=int(h.sum()), sdk_start_inside=int(s.sum()),
                      sdk_tied_starts=int((use & (data["ties"] > 0)).sum()))
        for label, mask in (("fixed", fixed), ("sdk_tail", sdk_tail), ("schedule_tail", schedule_tail)):
            result[label] = int((use & mask).sum())
            result[label + "_inside"] = int((h & mask).sum())
            result[label + "_outside"] = result[label] - result[label + "_inside"]
            result[label + "_at_sdk_start"] = int((s & mask).sum())
        yield result


def compare_windows(frame, warm, bridge_width):
    blocks, schedule, starts = (frame[key] for key in ("block", "planned", "start"))
    fixed = frame["sdk"] >= FIXED
    eligible = frame["same"] == 0
    ranks = {clock: {arm: nearest(frame[clock][frame["arm"] == arm], 99) for arm in "AB"}
             for clock in ("sdk", "schedule")}
    tail = {clock: frame[clock] > np.where(frame["arm"] == "A", rank["A"], rank["B"])
            for clock, rank in ranks.items()}
    models, windows = [], []
    cases = [("forward", -1, p) for p in (50, 250, 749, 750, 751)]
    cases += [("held_block", block, 750) for block in range(8)] + [("warmup", -1, 750)]
    for method, block, period_ms in cases:
        if method == "held_block":
            train, test = blocks != block, blocks == block
        elif method == "forward":
            train, test = blocks < 2, blocks >= 2
        else:
            train = np.zeros(len(blocks), dtype=bool)
            test = ~train
        learned = warm if method == "warmup" else starts[train & eligible & fixed]
        period = period_ms * MS
        centers = fit(learned, period)
        base = dict(method=method, held_block=block, period_ms=period_ms)
        models.append(dict(**base, fit_events=len(learned), centers=len(centers),
                           centers_ns=" ".join(map(str, centers)), bridge_width_ns=bridge_width))
        data = {k: v[test] for k, v in frame.items()}
        settings = [(0, 2)] if period_ms != 750 else [(0, 1), (0, 2), (0, 4), (250, 2), (375, 2), (500, 2)]
        for shift, radius in settings:
            by_schedule = distance(schedule[test] - shift * MS, centers, period) <= radius * MS
            by_start = distance(starts[test] - shift * MS, centers, period) <= radius * MS
            extra = (method, period_ms, shift, radius) == ("forward", 750, 0, 2)
            for row in counts(data, mask_groups(data, extra), by_schedule, by_start,
                              fixed[test], tail["sdk"][test], tail["schedule"][test]):
                windows.append(dict(**base, shift_ms=shift, radius_ms=radius, **row))
    return ranks, models, windows


def run(attempt, output, historical=False):
    blocks, arms, receipt = loaded_blocks(attempt, historical)
    frame, warm, bridge = observations(blocks, arms)
    ranks, centers, windows = compare_windows(frame, warm, bridge)
    lag_rows = []
    for block, arm in enumerate(arms):
        use = (frame["block"] == block) & (frame["same"] == 0)
        for row in lag_counts(frame["planned"][use], frame["sdk"][use] >= FIXED):
            lag_rows.append(dict(block=block, arm=arm, **row))
    main = [dict(x) for x in windows
            if (x["method"], x["period_ms"], x["shift_ms"], x["radius_ms"]) == ("forward", 750, 0, 2)
            and x["arm"] == x["role"] == "all"
            and x["state"] in ("all", "no_same", "first_no_same", "sdk_series_first_no_same")]
    for row in main:
        row["outside"] = row["n"] - row["inside"]
        row["coverage"] = row["inside"] / row["n"] if row["n"] else None
        row["fixed_inside_rate"] = row["fixed_inside"] / row["inside"] if row["inside"] else None
        row["fixed_outside_rate"] = row["fixed_outside"] / row["outside"] if row["outside"] else None
    doc = dict(position=attempt.name, historical=historical, arm_order=arms, measured_gets=len(frame["block"]),
               archive_sha256=receipt["archive_sha256"], manifest_sha256=receipt["manifest_sha256"],
               sdk_threshold_ns=FIXED, arm_p99_ns=ranks, bridge_width_ns=bridge,
               start_tied_rows=int((frame["ties"] > 0).sum()), sdk_streak_equal_time_order="scheduled_id",
               main_forward_windows=main, lag_pairs_held_blocks=[
                   dict(lag_ms=lag, pairs=sum(x["pairs"] for x in lag_rows if x["lag_ms"] == lag and x["block"] >= 2),
                        both_slow=sum(x["both_slow"] for x in lag_rows if x["lag_ms"] == lag and x["block"] >= 2)) for lag in LAGS],
               treatment="descriptive timing analysis")
    output.mkdir()
    save_csv(output, "centers.csv", centers)
    save_csv(output, "windows.csv", windows)
    save_csv(output, "lag-blocks.csv", lag_rows)
    with (output / "summary.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(doc, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
    print(attempt.name, doc["measured_gets"], "GETs,", len(centers), "fits,", len(windows), "window strata")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("attempt", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--historical", action="store_true")
    run(**vars(cli.parse_args()))

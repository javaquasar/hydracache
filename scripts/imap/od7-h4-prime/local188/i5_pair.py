"""Pair D1, journal and R9 evidence with the registered I5 cell."""

import math
from bisect import bisect_left, bisect_right
from fractions import Fraction

from i5_common import (
    ACTIVE_LIMIT, MIN_SAMPLES, RESERVE, SECOND, SLOT_LIMIT, bind, digest,
    need, rank, ratio_json, same_fields, uint,
)

WINDOW = 30 * SECOND
WARMUP = 2 * SECOND


def d1_report(row, registration, size, load):
    bind(row, registration, "D1")
    same_fields(row, {"payload_bytes": size, "load": load, "operation": "get",
                      "backend": "LocalClientDataBackend", "dispatch": "static",
                      "method_release": "0.74", "paired": True}, "D1")
    digest(row["evidence_sha256"], "D1 evidence")
    samples = row["durations_ns"]
    need(len(samples) >= MIN_SAMPLES, "D1 has too few samples")
    p99_rank, p99 = rank([uint(value, "D1 duration") for value in samples])
    need(p99 > 0, "D1 p99 must be positive")
    same_fields(row, {"p99_ns": p99}, "D1 percentile")
    return {"n": len(samples), "rank": p99_rank, "p99_ns": p99,
            "evidence_sha256": row["evidence_sha256"]}


def journal_report(row, registration):
    bind(row, registration, "journal")
    same_fields(row, {"journal": "persistent", "tmpfs": False, "flush": "per_certified_mutation",
                      "mounted_during_all_windows": True, "reserve_observed_all_windows": True},
                "journal controls")
    need(row["filesystem"] not in ("tmpfs", "ramfs") and bool(row["filesystem"]),
         "journal volume may be volatile")
    need(uint(row["free_min_bytes"], "journal free bytes") >= RESERVE, "journal below 64 MiB reserve")
    need(isinstance(row["journal_dir"], str) and row["journal_dir"]
         and isinstance(row["device_id"], str) and row["device_id"], "journal directory/volume identity")
    digest(row["evidence_sha256"], "journal observation")
    probe = row["fsync"]
    same_fields(probe, {"probe_version": 1, "dir": row["journal_dir"], "device_id": row["device_id"],
                        "payload_bytes": 4096, "method": "sequential_write_then_File::sync_data",
                        "separate_probe_file": True, "complete": True}, "fsync probe")
    digest(probe["evidence_sha256"], "fsync evidence")
    count = uint(probe["samples"], "fsync sample count")
    p99 = uint(probe["p99_ns"], "fsync p99")
    need(count >= MIN_SAMPLES and p99 > 0, "fsync incomplete or zero p99")
    return {"device_id": row["device_id"], "free_min_bytes": row["free_min_bytes"],
            "fsync_samples": count, "fsync_p99_ns": p99, "coefficient": 0}


def r9_summary(row, registration, profile):
    for field in ("registration_id", "roster_sha256", "build_sha256", "network_us"):
        same_fields(row, {field: registration[field]}, "R9")
    state = "idle" if profile == "idle" else "under_load"
    same_fields(row, {"state": state, "profile": profile, "complete": True,
                      "n": 10002, "rank": 9902, "scope": "local_control",
                      "member_rtt_qualified": False}, "R9 results")
    need(uint(row["run"], "R9 run") > 0, "R9 run ID zero")
    evidence_hash = digest(row["evidence_sha256"], "R9 evidence")
    directions = row["by_direction_ns"]
    need(len(directions) == 6 and all(uint(value, "R9 per-direction p99") > 0 for value in directions),
         "R9 requires six directional p99 values")
    p99 = uint(row["p99_ns"], "R9 p99")
    need(min(directions) <= p99 <= max(directions), "pooled p99 outside directional range")
    if state == "idle":
        p50 = uint(row["p50_ns"], "R9 idle p50")
        need(180_000 <= p50 <= p99, "R9 idle p50 did not establish the 200 us network condition")
    start, end, first, last = (uint(row[k], f"R9 {k}") for k in (
        "window_start_ns", "window_end_ns", "probe_first_ns", "probe_last_ns"))
    need(end - start == WINDOW and start <= first < last <= end and last - first >= 15 * SECOND,
         "R9 window incomplete or probe exchange coverage below 15 s")
    return {"p99_ns": p99, "directions_p99_ns": directions, "run": row["run"], "n": row["n"],
            "rank": row["rank"], "window": (start, end), "probe_span": (first, last),
            "evidence_sha256": evidence_hash}


def _within_target(completed, elapsed, target):
    return completed > 0 and abs(completed * SECOND - target * elapsed) * 10 <= target * elapsed


def _background_run(row, window, target):
    start, end = window
    need(start >= WARMUP, "background clock omits warmup")
    rows = row["attempts"]
    count = len(rows)
    need(0 < count <= SLOT_LIMIT, "background slot limit")
    warm_start = start - WARMUP
    if target is not None:
        # Count all slots with absolute deadlines strictly before the stop boundary.
        expected = math.ceil((end - warm_start) * target / SECOND)
        need(count == expected, "paced background missing planned slots")
    scheduled, admitted, done = [], [], []
    for ident, attempt in enumerate(rows):
        if len(attempt) != 6:
            raise ValueError("background attempt must be [id, planned, released, admitted, done, outcome]")
        row_id, deadline, released, permit, completion = (
            uint(value, "background time or ID") for value in attempt[:5])
        need(row_id == ident and warm_start <= deadline <= released <= permit < completion
             and released < end and attempt[5] == "ok", "background ID/order/outcome")
        if target is None:
            need(deadline == (done[-1] if done else warm_start),
                 "background C1 has a missing or overlapping completion")
        else:
            need(deadline == warm_start + round(ident * SECOND / target),
                 "background step differs from fresh saturation")
        scheduled.append(deadline)
        admitted.append(permit)
        done.append(completion)
    if target is None:
        need(done[-1] >= end, "background C1 ended before window")
    admitted.sort()
    done.sort()
    need(bisect_left(done, start) >= 4, "background has fewer than 4 warmup completions")
    active = max(index + 1 - bisect_right(done, time) for index, time in enumerate(admitted))
    need(active <= (1 if target is None else ACTIVE_LIMIT), "background active limit")
    return scheduled, admitted, done, active


def _slice(scheduled, admitted, done, boundaries, target):
    start, end = boundaries
    def count(times):
        return bisect_left(times, end) - bisect_left(times, start)
    active_start = bisect_left(admitted, start) - bisect_left(done, start)
    active_end = bisect_left(admitted, end) - bisect_left(done, end)
    terminals = count(done)
    need(_within_target(terminals, end - start, target), "background completion rate outside ±10%")
    need(active_end - active_start <= 4 and active_start + count(admitted) == terminals + active_end,
         "background backlog increase or accounting imbalance")
    return {"planned": count(scheduled), "admitted": count(admitted), "terminal": terminals,
            "active_start": active_start, "active_end": active_end}


def background_report(pair, registration, profile, loaded, target):
    bind(pair, registration, "paired background")
    same_fields(pair, {"profile": profile, "r9_run": loaded["run"],
                       "r9_evidence_sha256": loaded["evidence_sha256"],
                       "state_integrity": True}, "paired background")
    digest(pair["evidence_sha256"], "paired background evidence")
    control = pair["control"]
    with_probe = pair["with_probe"]
    clean_window = tuple(control["window"])
    need(len(clean_window) == 2 and all(type(value) is int for value in clean_window)
         and clean_window[1] - clean_window[0] == WINDOW, "paired no-probe window")
    clock_offset = pair.get("r9_to_background_offset_ns", 0)
    need(type(clock_offset) is int, "invalid R9/background common-clock offset")
    if clock_offset:
        digest(pair["common_clock_evidence_sha256"], "R9/background common-clock evidence")
    loaded_window = tuple(edge + clock_offset for edge in loaded["window"])
    same_fields(with_probe, {"window": list(loaded_window), "probe": True}, "R9 loaded background")
    same_fields(control, {"probe": False}, "R9 no-probe background")
    if target is not None:
        target = Fraction(target)
    control_run = _background_run(control, clean_window, target)
    loaded_run = _background_run(with_probe, loaded_window, target)
    control_completed = bisect_left(control_run[2], clean_window[1]) - bisect_left(
        control_run[2], clean_window[0])
    rate = target if target is not None else Fraction(control_completed * SECOND, WINDOW)
    stats = _slice(*control_run[:3], clean_window, rate)
    measured = _slice(*loaded_run[:3], loaded_window, rate)
    need(stats["terminal"] >= 20 and measured["terminal"] >= 20, "background fewer than 20 terminals")
    first, last = (edge + clock_offset for edge in loaded["probe_span"])
    slices = [(first, last)]
    slices.extend((first + (last - first) * idx // 5, first + (last - first) * (idx + 1) // 5)
                  for idx in range(5))
    overlap = [_slice(*loaded_run[:3], boundaries, rate) for boundaries in slices]
    return {"target_ops_per_sec": ratio_json(rate), "no_probe": stats, "with_probe": measured,
            "no_probe_peak_active": control_run[3], "with_probe_peak_active": loaded_run[3],
            "no_probe_completed_in_drain": len(control_run[2]) - bisect_left(control_run[2], clean_window[1]),
            "with_probe_completed_in_drain": len(loaded_run[2]) - bisect_left(loaded_run[2], loaded_window[1]),
            "probe_overlap": overlap[0], "probe_quintiles": overlap[1:]}

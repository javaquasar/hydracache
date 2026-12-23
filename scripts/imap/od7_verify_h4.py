"""Recompute the local OD-7 H4 dispatcher diagnostic from per-ID evidence."""

import argparse
from collections import Counter
from fractions import Fraction
from pathlib import Path
import json
import re
import sys

# Isolated Python omits the script directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from od7_verify_fixture import digest, file_bytes, integer, output_json, read_json, require, verify_ledger
from od7_verify_h32 import PARTITIONS, fixture_partition, fnv1a64, verify_plan


RATE = 1745.185762579507
NOOP_COUNT = 12_288
GET_COUNT = 1_024
SEED = 75_007
PAYLOAD = 128
NANOSECONDS = 10**9
LIMITS = {"c1": 1, "paced": 1_024}
RESERVE_BYTES = 64 * 1024 * 1024
BASE_FILES = {"run.json", "c1.json", "paced.json", "verdict.json"}
SHA256 = re.compile(r"[0-9a-f]{64}")


def manifest_sources(directory, anchor=None):
    raw = file_bytes(directory, "manifest.json")
    sha = digest(raw)
    if anchor is not None:
        require(SHA256.fullmatch(anchor) is not None and anchor == sha, "manifest SHA-256 mismatch")
    manifest = read_json(raw)
    require(set(manifest) == {"schema_version", "files"} and type(manifest["schema_version"]) is int
            and manifest["schema_version"] == 1, "unsupported manifest schema")
    files = manifest["files"]
    require(isinstance(files, dict) and files, "empty file manifest")
    entries = {entry.name for entry in directory.iterdir()}
    require(entries == set(files) | {"manifest.json"}, "manifest does not match the evidence directory")
    for name, file_sha in files.items():
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name) is not None and name != "manifest.json",
                f"invalid manifest file name {name!r}")
        require(isinstance(file_sha, str) and SHA256.fullmatch(file_sha) is not None,
                f"{name}: invalid SHA-256")

    def get(name, raw=False):
        require(name in files, f"required evidence missing from manifest: {name}")
        data = file_bytes(directory, name)
        require(digest(data) == files[name], f"{name}: file SHA-256 mismatch")
        return data if raw else read_json(data)

    return get, files, sha


def paced_offset(operation_id):
    # Rust converts the binary floating-point seconds to Duration directly.
    seconds = Fraction.from_float(operation_id / RATE)
    return round(seconds * NANOSECONDS)


def schedule_control():
    tick = paced_offset(1)
    differences = [i * tick - paced_offset(i) for i in range(NOOP_COUNT)]
    return {
        "planned": NOOP_COUNT,
        "different_ids": sum(difference != 0 for difference in differences),
        "rounded_period_final_minus_current_ns": differences[-1],
        "current_slot_2500_ns": paced_offset(2_500),
    }


def profile(mode, count):
    paced = mode == "paced"
    return {"name": mode, "mode": "paced" if paced else "closed", "planned": count,
            "limit": LIMITS[mode], "rate": RATE if paced else None}


def verify_profile(raw, mode, count, label):
    require(raw == profile(mode, count) and integer(raw["planned"]) and integer(raw["limit"]),
            f"{label}: wrong schedule or configured in-flight limit")


def verify_processes(processes, kind):
    expected = [("generator", None)]
    if kind == "owner_get":
        expected.extend(("member", i) for i in range(3))
    require([(process["role"], process["slot"]) for process in processes] == expected,
            "wrong generator or member process roster")
    require(all(integer(process["slot"]) for process in processes[1:]), "invalid member process slot")
    pids = [process["pid"] for process in processes]
    require(all(integer(pid) and pid > 0 for pid in pids) and len(set(pids)) == len(pids),
            "expected distinct live process IDs")


def process_sample(row, process, label):
    require({field: row[field] for field in ("role", "pid", "slot")} == process,
            f"{label}: resource receipt belongs to a different process")
    require(set(row["usage"]) == {"Ok"}, f"{label}: process CPU counter missing")
    usage = row["usage"]["Ok"]
    require(all(integer(usage[key]) for key in ("start_ticks", "user_ticks", "system_ticks")),
            f"{label}: invalid process CPU counters")
    threads = usage["threads"]
    require(str(process["pid"]) in threads, f"{label}: missing main-thread context counters")
    switches, unavailable = {}, []
    for tid, result in threads.items():
        require(re.fullmatch(r"[1-9][0-9]*", tid) is not None, f"{label}: invalid TID")
        if set(result) == {"Ok"}:
            counters = result["Ok"]
            require(set(counters) == {"voluntary", "involuntary"} and all(integer(n) for n in counters.values()),
                    f"{label}: invalid context switch counters")
            switches[tid] = counters
        else:
            require(set(result) == {"Err"} and isinstance(result["Err"], str) and result["Err"],
                    f"{label}: malformed missing context switch counters")
            unavailable.append(tid)
    return usage, switches, sorted(unavailable)


def resource_deltas(resources, processes, ticks_per_sec, completed, label):
    snapshots = resources["before"], resources["after"]
    require(all(len(snap) == len(processes) for snap in snapshots), f"{label}: incomplete resource snapshots")
    result, identities = [], []
    for process, before, after in zip(processes, *snapshots):
        at = f"{label}/PID {process['pid']}"
        first, threads_before, missing_before = process_sample(before, process, at + "/before")
        final, threads_after, missing_after = process_sample(after, process, at + "/after")
        start = first["start_ticks"]
        require(start == final["start_ticks"], f"{at}: process start changed")
        user = final["user_ticks"] - first["user_ticks"]
        system = final["system_ticks"] - first["system_ticks"]
        require(min(user, system) >= 0, f"{at}: CPU counters moved backwards")
        shared = threads_before.keys() & threads_after.keys()
        switches = Counter({"voluntary": 0, "involuntary": 0})
        for tid in shared:
            for key, finish in threads_after[tid].items():
                delta = finish - threads_before[tid][key]
                require(delta >= 0, f"{at}: TID {tid} context switch counter moved backwards")
                switches[key] += delta
        result.append({
            **process, "start_ticks": start, "cpu_clock_ticks_per_sec": ticks_per_sec,
            "user_ticks": user, "system_ticks": system, "completion_denominator": completed,
            "user_cpu_seconds": user / ticks_per_sec, "system_cpu_seconds": system / ticks_per_sec,
            "cpu_ns_per_completion": (user + system) * NANOSECONDS / (ticks_per_sec * completed),
            "context_switches_matched_tids": len(shared), **dict(switches),
            "context_switches_unavailable_before": missing_before,
            "context_switches_unavailable_after": missing_after,
            "new_tids": sorted(final["threads"].keys() - first["threads"].keys()),
            "departed_tids": sorted(first["threads"].keys() - final["threads"].keys()),
        })
        identities.append((process["pid"], start))
    return result, identities


def get_plan(raw, mode, label):
    plan = read_json(raw)
    require((plan["family"], plan["route"], plan["payload_bytes"], plan["seed"], plan["phase"])
            == ("read", "owner", PAYLOAD, SEED, mode), f"{label}: wrong GET plan identity")
    independent = verify_plan(raw, GET_COUNT)
    require(independent["partitions_used"] == PARTITIONS, f"{label}: missing planned partitions")
    seed = SEED.to_bytes(8, "big")
    order = sorted(range(PARTITIONS), key=lambda p: (fnv1a64(p.to_bytes(4, "big") + seed), p))
    require(all(slot["partitions"] == [order[i % PARTITIONS]] for i, slot in enumerate(plan["slots"])),
            f"{label}: wrong seed-derived partition order")
    expected_keys = [None] * PARTITIONS
    filled = 0
    for candidate in range(400_000):
        key = f"od7-h32-{SEED}-read-owner-{PAYLOAD}-{mode}-{candidate}"
        partition = fixture_partition(key)
        if expected_keys[partition] is None:
            expected_keys[partition] = [key]
            filled += 1
            if filled == PARTITIONS:
                break
    require(plan["keys"] == expected_keys, f"{label}: wrong seed-derived GET keys")
    placement = plan["placement"]
    members = placement["members"]
    names = {member["node_id"] for member in members}
    require(len(members) == len(names) == 3 and all(isinstance(name, str) and name for name in names),
            f"{label}: expected three distinct node identities")
    require(all(integer(member["generation"]) and member["generation"] > 0 for member in members),
            f"{label}: invalid member generation")
    leader = placement["leader"]
    require(leader["node_id"] in names and all(integer(leader[field]) and leader[field] > 0
                                             for field in ("term", "epoch")),
            f"{label}: invalid observed authority")
    require(set(placement["primary"]) == {0, 1, 2} and all(integer(slot) for slot in placement["primary"]),
            f"{label}: missing physical owner coverage")
    return plan, independent


def get_files():
    return {f"{mode}-{suffix}.json" for mode in LIMITS
            for suffix in ("plan", "preload", "admission", "placement-after")}


def affirmative(value, label):
    require(set(value) == {"Ok"}, f"{label}: required successful observation")
    return value["Ok"]


def verify_get_evidence(get, run, mode, label):
    plan, proof = get_plan(get(f"{mode}-plan.json", raw=True), mode, label)
    plan_sha = proof["sha256"]
    preload = get(f"{mode}-preload.json")
    admission = get(f"{mode}-admission.json")
    after = get(f"{mode}-placement-after.json")
    require(all(row["plan_sha256"] == plan_sha for row in (preload, admission, after)),
            f"{label}: plan SHA-256 does not match receipts")
    require(preload == {"operations": PARTITIONS, "outside_window": True, "plan_sha256": plan_sha}
            and preload["outside_window"] is True and integer(preload["operations"]) and
            integer(admission["preload_operations"]) and admission["preload_operations"] == PARTITIONS,
            f"{label}: wrong preload count or window")
    expected_hash = digest(SEED.to_bytes(8, "big") + bytes(PAYLOAD - 8))
    require(admission["expected_value_sha256"] == expected_hash, f"{label}: invalid seeded value hash")
    before_placement = affirmative(admission["placement"], f"{label}/admission placement")
    after_placement = affirmative(after["placement"], f"{label}/closing placement")
    require(before_placement == plan["placement"] == after_placement and after["placement_stable"] is True,
            f"{label}: placement or leader changed")
    members = run["members"]
    require(len(members) == 3, f"{label}: invalid cluster process roster")
    for slot, member in enumerate(members):
        at = f"{label}/member {slot}"
        require(integer(member["slot"]) and member["slot"] == slot and
                integer(member["pid"]) and member["pid"] == run["processes"][slot + 1]["pid"] and
                member["node_id"] == before_placement["members"][slot]["node_id"],
                f"{at}: process and placement identity disagree")
        require(member["listeners"] == {"cluster_slot": slot, "admin_slot": slot + 6, "hc2_slot": slot + 9}
                and all(integer(value) for value in member["listeners"].values()),
                f"{at}: wrong logical listener slots")
        require(member["loopback_verified"] is True and member["listeners_distinct_verified"] is True,
                f"{at}: missing fixture loopback preflight")
    before_counts = affirmative(admission["write_counters"], f"{label}/admission write counters")
    after_counts = affirmative(after["write_counters"], f"{label}/closing write counters")
    for counts in (before_counts, after_counts):
        require(len(counts) == 3 and all(set(row) == {"ack_count", "ack_failed"} and
                all(integer(value) for value in row.values()) for row in counts),
                f"{label}: invalid per-member write counters")
    require(before_counts == after_counts and after["write_counters_unchanged"] is True,
            f"{label}: write counters changed during GET window")
    owner_preloads = Counter(before_placement["primary"])
    require(all(row["ack_count"] >= owner_preloads[slot] for slot, row in enumerate(before_counts)),
            f"{label}: write counters do not cover the preloaded partitions")
    proof.update({"placement": before_placement, "members": members, "preload_operations": PARTITIONS,
                  "value_sha256": expected_hash, "member_write_counters": after_counts,
                  "loopback_scope": "fixture address preflight and exported logical listener slots"})
    return plan, proof


def phase_clock(values, label):
    require(all(integer(value) for value in values) and values == sorted(values),
            f"{label}: inconsistent monotonic clock")


def distribution(values):
    ordered = sorted(values)
    if not ordered:
        return None
    count = len(ordered)
    return {
        "count": count,
        "min_ns": ordered[0],
        "p50_ns": ordered[(count * 50 + 99) // 100 - 1],
        "p99_ns": ordered[(count * 99 + 99) // 100 - 1],
        "max_ns": ordered[-1],
    }


def verify_release(row, release, mode, previous_done, label):
    scheduled, released = row["scheduled_ns"], row["released_ns"]
    operation_id = row["id"]
    require(integer(release["id"]) and release["id"] == operation_id, f"{label}: release ID")
    kind, wake = release["wake_kind"], release["wake_ns"]
    decision = release["decision_ns"]
    if mode == "c1":
        require(kind == "closed" and wake is None, f"{label}: timer in C1")
        require(operation_id == 0 or scheduled == previous_done, f"{label}: C1 did not follow settlement")
        phase_clock([scheduled, decision, released], f"{label}/C1")
    else:
        require(scheduled == paced_offset(operation_id), f"{label}: paced schedule")
        if kind == "slept":
            phase_clock([decision, scheduled, wake, released], f"{label}/sleep")
            require(decision < scheduled, f"{label}: sleep when already due")
        else:
            require(kind == "already_due" and wake is None, f"{label}: invalid paced wake evidence")
            phase_clock([scheduled, decision, released], f"{label}/already due")
    return kind, wake


def verify_dispatch_sequence(rows, releases, reaps, window_end, elapsed, limit, label):
    count = len(rows)
    require(len(reaps) == count, f"{label}: missing or extra reaps")
    events = []
    for action, observations in (("release", releases), ("reap", reaps)):
        previous = -1
        for observation in observations:
            sequence, operation_id = observation["sequence"], observation["id"]
            require(integer(sequence) and integer(operation_id) and operation_id < count,
                    f"{label}: invalid {action} sequence or ID")
            require(sequence > previous, f"{label}: reordered {action} journal")
            events.append((sequence, action, operation_id, observation))
            previous = sequence
    events.sort(key=lambda event: event[0])
    active = set()
    next_id, previous_stamp, peak = 0, 0, 0
    at_window_end = None
    for position, (sequence, action, operation_id, observation) in enumerate(events):
        at = f"{label}/{action} ID {operation_id}"
        require(sequence == position, f"{at}: missing or duplicate dispatcher sequence")
        row = rows[operation_id]
        if action == "release":
            require(operation_id == next_id, f"{at}: dispatcher release order")
            require(len(active) < limit, f"{at}: admission exceeded limit")
            phase_clock([previous_stamp, observation["decision_ns"], row["released_ns"],
                         row["permit_ns"], window_end], at)
            active.add(operation_id)
            next_id += 1
            previous_stamp = row["permit_ns"]
            peak = max(peak, len(active))
            if next_id == count:
                at_window_end = len(active)
                previous_stamp = window_end
        else:
            require(operation_id in active, f"{at}: duplicate reap or worker not admitted")
            stamp = observation["reaped_ns"]
            phase_clock([max(previous_stamp, row["done_ns"]), stamp, elapsed], at)
            active.remove(operation_id)
            previous_stamp = stamp
    require(next_id == count and not active, f"{label}: incomplete dispatcher drain")
    return peak, at_window_end


def verify_phase(evidence, mode, count, label, plan=None):
    phase = evidence["phase"]
    rows, releases = phase["attempts"], evidence["releases"]
    window_end, elapsed = evidence["window_end_ns"], phase["elapsed_ns"]
    phase_clock([0, window_end, elapsed], f"{label}/phase boundary")
    require(window_end > 0, f"{label}: empty issue window")
    require(integer(phase["planned"]) and phase["planned"] == count, f"{label}: wrong planned denominator")
    first = phase["first_failure_id"]
    if first is not None:
        require(integer(first) and first < count, f"{label}: invalid first failure ID")
        failures = [row for row in rows if row["id"] == first and (
            row["issue"] is not None or row["primary"]["issue"] is not None or
            (row["restore"] is not None and row["restore"]["issue"] is not None)
        )]
        require(len(failures) == 1, f"{label}: first failure ID {first} lacks a failed operation")
        issued = sum(row["permit_ns"] is not None for row in rows)
        completed = sum(row["done_ns"] is not None for row in rows)
        raise ValueError(f"{label}: first failure at ID {first}, planned={count}, released={len(rows)}, "
                         f"issued={issued}, completed={completed}, reaped={len(evidence['reaps'])}")
    require(len(rows) == count and len(releases) == count,
            f"{label}: incomplete ID denominator planned={count}, attempts={len(rows)}, releases={len(releases)}")
    limit = LIMITS[mode]
    peak = phase["peak_active"]
    require(integer(peak) and 1 <= peak <= limit, f"{label}: peak exceeds admission limit")
    require(mode != "c1" or peak == 1, f"{label}: C1 peak")

    intervals = {name: [] for name in (
        "scheduled_to_wake", "wake_to_release", "scheduled_to_release", "release_to_permit",
        "due_schedule_to_decision", "due_decision_to_release", "permit_to_worker", "worker_to_done",
        "scheduled_to_done", "release_gap", "sdk_call_to_reply",
    )}
    wakes = Counter()
    previous_done = previous_release = previous_permit = None
    outstanding = []
    completed_in_window = actual_peak = due_streak = max_due_streak = 0
    for operation_id, (row, release) in enumerate(zip(rows, releases)):
        at = f"{label}/ID {operation_id}"
        require(integer(row["id"]) and row["id"] == operation_id,
                f"{at}: missing, duplicate or reordered attempt ID")
        require(row["issue"] is None and row["primary"]["issue"] is None,
                f"{at}: recorded failure without first failure ID")
        require(row["restore"] is None and all(row.get(field) is None for field in (
            "mutation_method", "mutation_key_sha256", "batch_items", "key_return_ns",
        )), f"{at}: mutation in diagnostic window")
        scheduled, released = row["scheduled_ns"], row["released_ns"]
        permit, worker, done = row["permit_ns"], row["worker_start_ns"], row["done_ns"]
        require(done is not None, f"{at}: unfinished worker")
        phase_clock([scheduled, released, permit, worker, done, elapsed], at)
        require(permit <= window_end, f"{at}: permit after drain began")
        if previous_release is not None:
            phase_clock([previous_release, previous_permit, released, permit], f"{at}/dispatcher order")
            intervals["release_gap"].append(released - previous_release)
        kind, wake = verify_release(row, release, mode, previous_done, at)
        wakes[kind] += 1
        due_streak = due_streak + 1 if kind == "already_due" else 0
        max_due_streak = max(max_due_streak, due_streak)
        if wake is not None:
            intervals["scheduled_to_wake"].append(wake - scheduled)
            intervals["wake_to_release"].append(released - wake)
        if kind == "already_due":
            decision = release["decision_ns"]
            intervals["due_schedule_to_decision"].append(decision - scheduled)
            intervals["due_decision_to_release"].append(released - decision)

        if plan is None:
            require(row["primary"] == {"start_ns": None, "reply_ns": None, "issue": None} and
                    row["owner_slot"] is None and all(row.get(field) is None for field in (
                        "endpoint_slot", "key_ready_ns", "observed_value_sha256",
                    )), f"{at}: SDK or key evidence in no-op")
        else:
            start, reply = row["primary"]["start_ns"], row["primary"]["reply_ns"]
            phase_clock([worker, row["key_ready_ns"], start, reply, done], f"{at}/SDK")
            intervals["sdk_call_to_reply"].append(reply - start)

        intervals["scheduled_to_release"].append(released - scheduled)
        intervals["release_to_permit"].append(permit - released)
        intervals["permit_to_worker"].append(worker - permit)
        intervals["worker_to_done"].append(done - worker)
        intervals["scheduled_to_done"].append(done - scheduled)
        outstanding = [completion for completion in outstanding if completion > permit]
        if done > permit:
            outstanding.append(done)
        actual_peak = max(actual_peak, len(outstanding))
        completed_in_window += done <= window_end
        previous_done, previous_release, previous_permit = done, released, permit

    joined_peak, at_window_end = verify_dispatch_sequence(
        rows, releases, evidence["reaps"], window_end, elapsed, limit, label,
    )
    require(actual_peak <= joined_peak == peak, f"{label}: inconsistent peak admissions")
    require(integer(evidence["active_at_window_end"]) and at_window_end == evidence["active_at_window_end"],
            f"{label}: inconsistent active work at drain boundary")
    result = {
        "planned": count, "released": count, "admitted": count, "completed": count, "reaped": count,
        "unissued": 0, "unfinished": 0, "first_failure_id": None,
        "capacity_refusals": 0, "in_flight_limit": limit, "peak_admitted": joined_peak,
        "peak_permitted_unfinished": actual_peak, "wake_kinds": dict(sorted(wakes.items())),
        "longest_already_due_streak": max_due_streak,
        "release_gaps_below_100us": sum(gap < 100_000 for gap in intervals["release_gap"]),
        "completed_in_window": completed_in_window, "completed_during_drain": count - completed_in_window,
        "active_at_window_end": at_window_end,
        "window_ns": window_end, "drain_ns": elapsed - window_end, "elapsed_ns": elapsed,
        "timing": {name: distribution(values) for name, values in intervals.items()},
    }
    if plan is not None:
        kind = {"kind": "closed"} if mode == "c1" else {"kind": "paced", "rate": RATE}
        result["get"] = verify_ledger(plan, phase, kind, limit, label)
    return result


def verify_run(directory, kind, anchor=None):
    get, files, manifest_sha = manifest_sources(directory, anchor)
    run = get("run.json")
    require(type(run["schema_version"]) is int and run["schema_version"] == 1 and run["kind"] == kind,
            "wrong H4 run schema or kind")
    require(run["qualification"] is False and run["wire_observation"] is None and
            run["clock"] == "tokio_instant_relative_ns", "wrong local scope, wire evidence, or clock")
    require(run["cpu_scope"] == "process snapshots outside the issuance and drain loop" and
            run["cpu_split_at_window_end"] is None, "resource snapshots cannot split CPU at the drain boundary")
    require(integer(run["seed"]) and run["seed"] == SEED, "wrong fixture seed")
    require(isinstance(run["filesystem"], str) and run["filesystem"] not in ("", "tmpfs", "ramfs") and
            integer(run["space_reserve_bytes"]) and run["space_reserve_bytes"] == RESERVE_BYTES,
            "wrong persistent storage or reserve")
    ticks = run["cpu_clock_ticks_per_sec"]
    require(integer(ticks) and ticks > 0, "missing process CPU clock frequency")
    processes = run["processes"]
    verify_processes(processes, kind)
    count = NOOP_COUNT if kind == "noop" else GET_COUNT
    require(len(run["phases"]) == len(LIMITS), "wrong run phase roster")
    for mode, raw in zip(LIMITS, run["phases"]):
        verify_profile(raw, mode, count, f"run/{mode}")
    expected_files = BASE_FILES | ({"paced-reference.json"} if kind == "noop" else get_files())
    require(set(files) == expected_files,
            f"wrong {kind} evidence files, missing={sorted(expected_files - set(files))}, "
            f"extra={sorted(set(files) - expected_files)}")
    if kind == "noop":
        require(run["members"] is None, "no-op started a server cluster")
    identities = []
    results = {}
    verdict_rows = []
    for mode in LIMITS:
        label = f"{kind}/{mode}"
        phase = get(f"{mode}.json")
        require(type(phase["schema_version"]) is int and phase["schema_version"] == 1 and
                phase["kind"] == kind and phase["name"] == mode, f"{label}: wrong phase identity")
        verify_profile(phase["schedule"], mode, count, label)
        plan = plan_evidence = None
        if kind == "owner_get":
            plan, plan_evidence = verify_get_evidence(get, run, mode, label)
        result = verify_phase(phase, mode, count, label, plan)
        require(phase["passed"] is True, f"{label}: phase rejected by harness")
        if plan_evidence is not None:
            result["plan"] = plan_evidence
        resources, identity = resource_deltas(phase["resources"], processes, ticks, result["completed"], label)
        result["process_resources"] = resources
        identities.append(identity)
        results[mode] = result
        verdict_row = {"name": mode, "passed": True, "attempts": count, "first_failure_id": None}
        if plan_evidence is not None:
            verdict_row.update(placement_stable=True, write_counters_unchanged=True,
                               plan_sha256=plan_evidence["sha256"])
        verdict_rows.append(verdict_row)
        if kind == "noop" and mode == "paced":
            references = [{"id": i, "scheduled_ns": phase["phase"]["attempts"][i]["scheduled_ns"]}
                          for i in (2_500, 7_500)]
            require(get("paced-reference.json") == references, "wrong Rust schedule reference IDs or offsets")
    require(identities[0] == identities[1], f"{kind}: process identity changed between phases")
    verdict = get("verdict.json")
    expected_verdict = {"schema_version": 1, "kind": kind, "passed": True, "phases": verdict_rows}
    if kind == "owner_get":
        expected_verdict["error"] = None
        closed, paced = (results[mode]["plan"] for mode in LIMITS)
        require(closed["placement"] == paced["placement"],
                "owner GET: placement or leader changed between phases")
        owner_preloads = Counter(paced["placement"]["primary"])
        for slot, (first, second) in enumerate(zip(closed["member_write_counters"], paced["member_write_counters"])):
            require(second["ack_count"] - first["ack_count"] >= owner_preloads[slot] and
                    second["ack_failed"] >= first["ack_failed"],
                    f"owner GET/member {slot}: counters do not cover preload between phases")
    require(verdict == expected_verdict and verdict["passed"] is True and
            all(row["passed"] is True for row in verdict["phases"]),
            f"{kind}: harness verdict disagrees with raw evidence")
    return {"manifest_sha256": manifest_sha, "file_sha256": files, "phases": results,
            "cpu_scope": run["cpu_scope"], "cpu_split_at_window_end": None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--noop", type=Path, help="directory of the no-op evidence")
    parser.add_argument("--owner-get", type=Path, help="directory of the owner GET smoke evidence")
    parser.add_argument("--noop-manifest-sha256", help="expected SHA-256 from the no-op export")
    parser.add_argument("--owner-get-manifest-sha256", help="expected SHA-256 from the GET export")
    parser.add_argument("--out", type=Path, help="write a new JSON result file")
    args = parser.parse_args(argv)
    if not (args.noop or args.owner_get):
        parser.error("pass --noop, --owner-get, or both")
    if ((args.noop_manifest_sha256 and not args.noop) or
            (args.owner_get_manifest_sha256 and not args.owner_get)):
        parser.error("a manifest SHA-256 requires its evidence directory")
    result = {"scope": "local_dispatcher_diagnostic", "qualification": False,
              "wire_observation": None, "rounded_period_control": schedule_control(), "runs": {}}
    try:
        for kind in ("noop", "owner_get"):
            directory = getattr(args, kind)
            if directory is not None:
                result["runs"][kind] = verify_run(directory, kind, getattr(args, kind + "_manifest_sha256"))
        result["status"] = "verified"
        result["suite_complete"] = len(result["runs"]) == 2
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        result.update(status="not_proven", suite_complete=False, error=str(error))
    if args.out:
        try:
            output_json(args.out, result)
        except OSError as error:
            print(f"cannot save result: {error}", file=sys.stderr)
            return 2
    else:
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0 if result["status"] == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Recompute H3.3 background counts and scripted RTT coverage."""

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path

from od7_verify_h32 import verify_key_assignments

DIRECTIONS = ((0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_scenario(data):
    require(data["transport"] == "scripted" and not data["member_rtt_qualified"],
            "scripted qualification status")
    require(len(data["samples"]) == 2, "need idle and loaded series")
    counts = {}
    for loaded, samples in zip((False, True), data["samples"]):
        require(len(samples) >= 10_000 and len(samples) % 6 == 0, "direction rounds")
        for i, row in enumerate(samples):
            context = row["context"]
            require(context["ordinal"] == i and context["run"] == 75_007
                    and context["loaded"] == loaded, "probe identity")
            require((context["from"], context["to"]) == DIRECTIONS[i % 6], "direction")
            require(row["request_bytes"] == row["response_bytes"] == 64, "body length")
            require(row["elapsed_ns"] == (300_000 if loaded else 200_000), "scripted timing")
        counts["under_load" if loaded else "idle"] = [len(samples) // 6] * 6
    return counts


def diagnostics(rows, count=60):
    require(len(rows) == count, "diagnostic probe count")
    for i, row in enumerate(rows):
        require(row["id"] == i and row["endpoint"] == i % 3, "diagnostic probe identity")
        require(row["request_bytes"] == 0 and row["response_bytes"] == 34, "capabilities body")
    return dict(Counter(row["endpoint"] for row in rows))


def verify_window(data, probe_samples=60):
    options = data["window"]
    start = options["warmup_ns"]
    end = start + options["duration_ns"]
    rate = data["target_ops_per_sec"]
    phase = data["background"]
    rows = phase["attempts"]
    require(phase["first_failure_id"] is None and len(rows) == phase["planned"], "background plan")
    for i, row in enumerate(rows):
        require(row["id"] == i, "background ID")
        require(abs(row["scheduled_ns"] - i * 1e9 / rate) < 1, "background schedule")
        require(row["scheduled_ns"] <= row["released_ns"] <= row["permit_ns"]
                <= row["primary"]["start_ns"] <= row["primary"]["reply_ns"] <= row["done_ns"],
                "write clocks")
        require(row["released_ns"] < end, "release after close")
        require(row["issue"] is None and row["primary"]["issue"] is None
                and row["restore"] is None, "failed background write")
    counts = {
        key: sum(start <= getter(row) < end for row in rows)
        for key, getter in (
            ("scheduled", lambda row: row["scheduled_ns"]),
            ("released", lambda row: row["released_ns"]),
            ("admitted", lambda row: row["permit_ns"]),
            ("sdk_replies", lambda row: row["primary"]["reply_ns"]),
            ("terminal", lambda row: row["done_ns"]),
            ("completed", lambda row: row["done_ns"]),
        )
    }
    counts["warmup_completed"] = sum(row["done_ns"] < start for row in rows)
    for field, t in (("inflight_start", start), ("inflight_end", end)):
        counts[field] = sum(row["permit_ns"] < t <= row["done_ns"] for row in rows)
    require(counts["inflight_start"] + counts["admitted"]
            == counts["terminal"] + counts["inflight_end"], "in-flight balance")
    actual = data["accounting"]
    require(all(actual[k] == v for k, v in counts.items()), "background aggregate mismatch")
    require(counts["warmup_completed"] >= options["minimum_warmup"]
            and counts["completed"] >= options["minimum_completed"], "background minimum")
    require(counts["inflight_end"] <= counts["inflight_start"] + options["max_growth"], "backlog")
    window_rate = counts["completed"] * 1e9 / options["duration_ns"]
    require(math.isclose(actual["actual_ops_per_sec"], window_rate), "window rate")
    require(abs(window_rate / rate - 1) <= options["rate_tolerance"]
            and not actual["problems"] and not actual["issue_rows"], "background admission")
    probe = data["probe"]
    a, b = probe["start_ns"], probe["end_ns"]
    require(start <= a < b <= end and (b - a) * 2 >= end - start, "probe interval")
    endpoints = diagnostics(probe["result"]["Ok"], probe_samples)
    overlap = data["probe_overlap"]
    admitted = sum(a <= row["permit_ns"] < b for row in rows)
    completed = sum(a <= row["done_ns"] < b for row in rows)
    overlap_rate = completed * 1e9 / (b - a)
    require(overlap["admitted"] == admitted and overlap["completed"] == completed
            and math.isclose(overlap["actual_ops_per_sec"], overlap_rate), "probe overlap count")
    require(completed > 0 and abs(overlap_rate / rate - 1) <= options["rate_tolerance"], "overlap rate")
    return {
        "window": counts,
        "window_rate": window_rate,
        "load_probe_duration_ns": b - a,
        "load_probe_completed": completed,
        "load_probe_rate": overlap_rate,
        "loaded_endpoint_counts": endpoints,
        "peak_active": phase["peak_active"],
        "release_lag_p99_us": actual["release_lag_p99_us"],
    }


def verify_reused_keys(plan, data):
    verify_key_assignments(plan["keys"], 1)
    rows = data["background"]["attempts"]
    slots = plan["slots"]
    require(len(rows) == len(slots) == 800, "expected 800 settled background slots")
    require(data["target_ops_per_sec"] == 25 and
            data["window"]["warmup_ns"] == 2_000_000_000 and
            data["window"]["duration_ns"] == 30_000_000_000, "long window registration")
    prev = {}
    wait = {False: [], True: []}
    for i, (row, slot) in enumerate(zip(rows, slots)):
        part, = slot["partitions"]
        method = "put" if i // 271 % 2 else "delete"
        require(row["id"] == slot["id"] == i and row["scheduled_ns"] == i * 40_000_000,
                f"slot {i}: ID or schedule")
        require(row["owner_slot"] == slot["owner"] == slot["endpoint"] ==
                plan["placement"]["primary"][part], f"slot {i}: route")
        require(row["endpoint_slot"] == slot["endpoint"], f"slot {i}: actual endpoint")
        require(row.get("mutation_method") == slot["operation"] == method, f"slot {i}: method")
        require(row.get("mutation_key_sha256") ==
                hashlib.sha256(plan["keys"][part][0].encode()).hexdigest(), f"slot {i}: key")
        before = prev.get(part)
        require(slot["predecessors"] == ([] if before is None else [before]), f"slot {i}: predecessor")
        if before is not None:
            require(rows[before]["mutation_method"] != method, f"slot {i}: mutation alternation")
            require(rows[before]["done_ns"] <= row["key_ready_ns"], f"slot {i}: early key access")
        require(row["permit_ns"] <= row["worker_start_ns"] <= row["key_ready_ns"]
                <= row["primary"]["start_ns"], f"slot {i}: key clock")
        wait[before is not None].append(row["key_ready_ns"] - row["worker_start_ns"])
        prev[part] = i
    require(len(prev) == 271 and len(wait[True]) == 529, "key coverage or dependency count")

    def interval(start, end):
        complete = Counter(row["mutation_method"] for row in rows if start <= row["done_ns"] < end)
        active = lambda t: sum(row["permit_ns"] < t <= row["done_ns"] for row in rows)
        admitted = sum(start <= row["permit_ns"] < end for row in rows)
        terminal = sum(complete.values())
        require(active(start) + admitted == terminal + active(end), "long interval balance")
        return {"put": complete["put"], "delete": complete["delete"], "admitted": admitted,
                "inflight_start": active(start), "inflight_end": active(end),
                "ops_per_sec": terminal * 1e9 / (end - start)}

    window = interval(2_000_000_000, 32_000_000_000)
    span = interval(data["probe"]["start_ns"], data["probe"]["end_ns"])
    for name, result in (("window", window), ("probe", span)):
        require(result["put"] > 0 and result["delete"] > 0, f"{name}: both PUT and DELETE must complete")
        require(22.5 <= result["ops_per_sec"] <= 27.5, f"{name}: completion rate")
    def wait_counts(values):
        return {"count": len(values), "p99_ns": sorted(values)[(len(values) * 99 + 99) // 100 - 1]}
    return {"window": window, "probe": span, "drain": sum(row["done_ns"] >= 32_000_000_000 for row in rows),
            "with_predecessor": wait_counts(wait[True]), "without_predecessor": wait_counts(wait[False])}


def replay(scenario_path, loopback):
    def read(name):
        return json.loads((loopback / name).read_bytes())

    raw_plan = (loopback / "h33-background-plan.json").read_bytes()
    verify_key_assignments(json.loads(raw_plan)["keys"], 1)
    digest = hashlib.sha256(raw_plan).hexdigest()
    require(digest == read("h33-background-plan-sha256.json"), "plan digest")
    plan = json.loads(raw_plan)
    require((plan["family"], plan["route"], plan["payload_bytes"]) == ("write", "owner", 128),
            "background operation profile")
    admission = read("h33-background-admission.json")
    require(admission["placement"] == plan["placement"] == read("h33-background-placement-after.json"),
            "background placement")
    require(admission["probe"] == "fixture_to_member_capabilities"
            and not admission["member_rtt_qualified"], "capabilities classification")
    verdict = read("h33-loopback-verdict.json")
    require(verdict["passed"] and not verdict["member_rtt_qualified"], "loopback verdict")
    window = read("h33-background-window.json")
    require(admission["window"] == window["window"] and
            admission["target_ops_per_sec"] == verdict["target_ops_per_sec"]
            == window["target_ops_per_sec"], "window registration")
    require(len(plan["slots"]) == window["background"]["planned"], "pre-registered slots")
    result = {
        "scripted_directions": verify_scenario(json.loads(scenario_path.read_bytes())),
        "loopback": verify_window(window),
        "idle_endpoint_counts": diagnostics(read("h33-diagnostic-idle.json")),
        "member_rtt_qualified": False,
    }
    if window["window"]["duration_ns"] == 30_000_000_000:
        result["reused_keys"] = verify_reused_keys(plan, window)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", type=Path)
    parser.add_argument("loopback", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(replay(args.scenario, args.loopback), sort_keys=True, indent=2))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"H3.3 evidence: {error}\n")


if __name__ == "__main__":
    main()

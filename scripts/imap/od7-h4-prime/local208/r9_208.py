"""Offline model of the R9 registration and window joins in OD-7 §208."""

import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re


SECOND = 1_000_000_000
BACKGROUND_WARMUP_NS = 2 * SECOND
DIRECTION_STEP_NS = 15_000_000
RPC_DEADLINE_NS = 100_000_000
LIMIT = 32
RTTS = (200, 500, 1000)
ROUTES = ("owner", "non_owner")
SIZES = (128, 4096)
POINTS = ("inflight_1", "util_50", "util_80")
KEYS = tuple(f"{size}-{point}" for size in SIZES for point in POINTS)
STAGES = ("preflight", "warmup", "measurement")
COUNTS = dict(zip(STAGES, (1, 2, 1667), strict=True))
CANONICAL = "write-128-util_50"
REQUIRED = ("idle", CANONICAL, *("read-" + key for key in KEYS))
HEX_FIELDS = ("campaign", "group", "registration", "build", "roster", "host")


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def uint(value):
    return type(value) is int and value >= 0


def same(left, right):
    # JSON comparison rejects bool/number and float/integer substitutions.
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False
    )


def check_binding(binding):
    need(type(binding) is dict and set(binding) == {
        *HEX_FIELDS, "attempt", "generation", "rtt_us", "route"
    }, "r9_binding_fields")
    need(all(type(binding[key]) is str and re.fullmatch(r"[a-f0-9]{64}", binding[key])
             for key in HEX_FIELDS), "r9_binding_hashes")
    need(all(uint(binding[key]) and binding[key] > 0 for key in ("attempt", "generation")),
         "r9_binding_identity")
    need(type(binding["rtt_us"]) is int and binding["rtt_us"] in RTTS
         and binding["route"] in ROUTES, "r9_binding_profile")


def profile(label, binding):
    if label == "idle":
        return "idle", None, None, None, None
    if label == CANONICAL or re.fullmatch(r"cost-[1-9][0-9]*", label):
        return "write", "owner", 128, "util_50", "write-128"
    need(label in REQUIRED, "r9_window_label")
    _, size, point = label.split("-")
    return "read", binding["route"], int(size), point, size


def ladder_recipe(binding, key, start):
    operation = "write" if key == "write-128" else "read"
    size = int(key.removeprefix("write-"))
    rate = 1000 if key == "128" else 600
    levels = []
    for level, measured in zip((1, 2, 4), (rate // 2, rate, rate), strict=True):
        levels.append(dict(level=level, start_ns=start, end_ns=start + SECOND,
                           completed=measured, stopped=None))
        start += SECOND
    route = "owner" if operation == "write" else binding["route"]
    return dict(binding=dict(binding), operation=operation, route=route, size=size,
                levels=levels, end_ns=start, ops_s=rate)


def offered(point, ladder):
    if point in (None, "inflight_1"):
        return None
    rate, remainder = divmod(ladder["ops_s"] * {"util_50": 50, "util_80": 80}[point], 100)
    need(remainder == 0, "r9_model_fractional_rate")
    return rate


def make_window(binding, ladders, label, order, start):
    operation, route, size, point, key = profile(label, binding)
    loaded = operation != "idle"
    ladder = ladders.get(key)
    phases = []
    for offset, stage in enumerate(STAGES):
        end = start + (30 * SECOND if stage == "measurement" else SECOND)
        phase = dict(stage=stage, run=order + offset + 1, loaded=loaded,
                     start_ns=start, end_ns=end, counts=[COUNTS[stage]] * 6, stopped=None)
        if stage == "measurement":
            base = binding["rtt_us"] * 1000
            p99 = base + (order + 2 if loaded else 0)
            phase.update(request_bytes=64, response_bytes=64, per_direction_ns=DIRECTION_STEP_NS,
                         rpc_deadline_ns=RPC_DEADLINE_NS, failures=0, late=0)
            phase["buckets"] = [
                [[base - 10, 1650], [p99 + delta, 1], [p99 + 10, 16]]
                for delta in (-3, 0, 0, 0, 1, 2)
            ]
        phases.append(phase)
        start = end
    first, last = phases[0]["start_ns"], phases[-1]["end_ns"]
    target = offered(point, ladder)
    if loaded:
        completed = target * 32 if target is not None else 10_000
        background = dict(start_ns=first, end_ns=last, planned=completed,
                          completed=completed, failures=0)
    else:
        background = None
    return dict(binding=dict(binding), label=label, operation=operation, route=route, size=size,
                point=point, offered_ops_s=target,
                ladder_end_ns=ladder["end_ns"] if ladder else None,
                start_ns=first, end_ns=last, drained_ns=last + 1, phases=phases,
                background=background)


def append_window(row, label):
    """Append a modeled R9 window after every previously issued phase and drain."""
    windows = row["windows"]
    start = (windows[-1]["drained_ns"] + 1 if windows else
             max(ladder["end_ns"] for ladder in row["ladders"].values()) + 1)
    order = sum(len(window["phases"]) for window in windows)
    windows.append(make_window(row["binding"], row["ladders"], label, order, start))


def make_group(binding):
    check_binding(binding)
    ladders = {key: ladder_recipe(binding, key, (1 + 3 * index) * SECOND)
               for index, key in enumerate(("128", "4096", "write-128"))}
    row = dict(binding=dict(binding), valid_from_ns=0, expires_ns=1000 * SECOND,
               ladders=ladders, windows=[])
    for label in REQUIRED:
        append_window(row, label)
    return row


def issued_slots(windows):
    """Conservative reservation for every issued phase, including partial phases."""
    return sum(len(window["phases"]) for window in windows)


def pctl(buckets, percentile):
    rank = (sum(count for _, count in buckets) * percentile + 99) // 100
    for duration, count in sorted(buckets):
        rank -= count
        if rank <= 0:
            return duration
    raise ValueError("r9_rank")


def measurement(phase, binding, loaded):
    expected = dict(request_bytes=64, response_bytes=64, per_direction_ns=DIRECTION_STEP_NS,
                    rpc_deadline_ns=RPC_DEADLINE_NS, failures=0, late=0)
    need(all(same(phase[key], value) for key, value in expected.items()), "r9_rpc_profile")
    need(phase["end_ns"] - phase["start_ns"] == 30 * SECOND, "r9_measurement_duration")
    pooled = []
    directions = phase["buckets"]
    need(type(directions) is list and len(directions) == 6, "r9_directions")
    for buckets in directions:
        need(type(buckets) is list and all(
            type(bucket) is list and len(bucket) == 2 and
            uint(bucket[0]) and 0 < bucket[0] <= RPC_DEADLINE_NS and
            uint(bucket[1]) and 0 < bucket[1] for bucket in buckets
        ), "r9_buckets")
        need(sum(count for _, count in buckets) == 1667, "r9_direction_count")
        # read_grid.py requires the previous reply by the next planned
        # probe. Only the last probe could take longer than one step.
        # Buckets check feasibility. They cannot establish which ID was last.
        need(sum(count for duration, count in buckets if duration > DIRECTION_STEP_NS) <= 1,
             "r9_direction_busy")
        pooled.extend(buckets)
    if not loaded:
        need(pctl(pooled, 50) >= binding["rtt_us"] * 900, "r9_idle_floor")
    return pctl(pooled, 99)


def verify_ladders(ladders, binding, valid_from, expires):
    need(type(ladders) is dict and set(ladders) == {"128", "4096", "write-128"},
         "r9_ladder_set")
    spans = []
    for key, ladder in ladders.items():
        need(same(ladder["binding"], binding), "r9_ladder_binding")
        operation = "write" if key == "write-128" else "read"
        route = "owner" if operation == "write" else binding["route"]
        need(same([ladder["operation"], ladder["route"], ladder["size"]],
                  [operation, route, int(key.removeprefix("write-"))]), "r9_ladder_profile")
        levels = ladder["levels"]
        need(type(levels) is list and 2 <= len(levels) <= 6, "r9_ladder_length")
        prior = 0
        end = valid_from
        for index, rung in enumerate(levels):
            need(same(rung["level"], 2**index) and rung["stopped"] is None, "r9_ladder_level")
            start, stop, completed = rung["start_ns"], rung["end_ns"], rung["completed"]
            need(all(uint(value) for value in (start, stop, completed)) and
                 end <= start < stop < expires and stop - start == SECOND and completed > 0,
                 "r9_ladder_rung")
            end = stop
            if prior:
                # The modeled search stops at a gain below 5% or at its final allowed level.
                stopped = completed * 100 < prior * 105
                need(stopped == (index == len(levels) - 1) or index == 5, "r9_ladder_stop")
            if index != len(levels) - 1:
                prior = completed
        winner = completed if index == 5 and not stopped else prior
        need(same([ladder["ops_s"], ladder["end_ns"]], [winner, end]), "r9_ladder_winner")
        spans.append((levels[0]["start_ns"], end))
    spans.sort()
    for (_, previous_end), (next_start, _) in zip(spans, spans[1:]):
        need(previous_end <= next_start, "r9_ladder_overlap")
    return max(end for _, end in spans)


def verify_background(window, loaded, target, first, last):
    background = window["background"]
    if not loaded:
        need(background is None, "r9_idle_background")
        return
    need(same([background["start_ns"], background["end_ns"]], [first, last]),
         "r9_background_window")
    need(window["phases"][-1]["start_ns"] == background["start_ns"] + BACKGROUND_WARMUP_NS,
         "r9_background_warmup")
    need(uint(background["planned"]) and background["planned"] > 0 and
         same(background["completed"], background["planned"]) and
         same(background["failures"], 0), "r9_background_outcomes")
    if target is not None:
        need(background["planned"] * SECOND == target * (last - first), "r9_background_rate")


def verify_group(row, binding):
    """Return exact model p99 inputs after binding the complete window ledger."""
    try:
        return _verify(row, binding)
    except (AttributeError, IndexError, KeyError, TypeError) as error:
        raise ValueError("r9_shape") from error


def _verify(row, binding):
    check_binding(binding)
    need(same(row["binding"], binding), "r9_group_binding")
    valid_from, expires = row["valid_from_ns"], row["expires_ns"]
    need(uint(valid_from) and uint(expires) and valid_from < expires, "r9_lifetime")
    ladders = row["ladders"]
    last_ladder = verify_ladders(ladders, binding, valid_from, expires)
    windows = row["windows"]
    need(type(windows) is list, "r9_windows")
    slots = issued_slots(windows)
    need(slots <= LIMIT, "r9_capacity")
    values = {}
    prior_drain = valid_from
    sequence = 0
    cost = 0
    for window in windows:
        need(same(window["binding"], binding), "r9_window_binding")
        label = window["label"]
        need(type(label) is str and label not in values, "r9_duplicate_window")
        operation, route, size, point, key = profile(label, binding)
        loaded = label != "idle"
        cost += label.startswith("cost-")
        need(same([window[n] for n in ("operation", "route", "size", "point")],
                  [operation, route, size, point]), "r9_window_profile")
        ladder = ladders.get(key)
        ladder_end = ladder["end_ns"] if ladder else None
        target = offered(point, ladder)
        need(same([window["offered_ops_s"], window["ladder_end_ns"]], [target, ladder_end]),
             "r9_ladder_link")
        first, last, drain = (window[n] for n in ("start_ns", "end_ns", "drained_ns"))
        need(uint(first) and uint(last) and first < last and valid_from <= first < expires,
             "r9_window_time")
        if label == "idle":
            need(last_ladder <= first, "r9_ladders_before_idle")
        need(uint(drain) and last <= drain, "r9_window_drain")
        need(drain < expires, "r9_expiry")
        need(prior_drain <= first, "r9_prior_drain")
        need(ladder_end is None or ladder_end <= first, "r9_ladder_before_window")
        phases = window["phases"]
        need(type(phases) is list and 1 <= len(phases) <= len(STAGES), "r9_missing_phase")
        finish = first
        for stage, phase in zip(STAGES, phases):
            sequence += 1
            need(same([phase["run"], phase["stage"], phase["loaded"]],
                      [sequence, stage, loaded]), "r9_phase_sequence")
            start, end = phase["start_ns"], phase["end_ns"]
            need(uint(start) and uint(end) and finish <= start < end <= last and end < expires,
                 "r9_phase_time")
            need(phase["stopped"] is None, "r9_phase_stopped")
            need(same(phase["counts"], [COUNTS[stage]] * 6), "r9_phase_counts")
            finish = end
        need(len(phases) == len(STAGES) and phases[0]["start_ns"] == first and finish == last,
             "r9_missing_phase")
        verify_background(window, loaded, target, first, last)
        values[label] = measurement(phases[-1], binding, loaded)
        prior_drain = drain
    required_order = tuple(label for label in values if not label.startswith("cost-"))
    need(set(required_order) == set(REQUIRED), "r9_missing_window")
    need(required_order == REQUIRED, "r9_window_order")
    return dict(idle_ns=values["idle"], slots=slots,
                loaded_ns={key: values["read-" + key] for key in KEYS},
                canonical_ns=values[CANONICAL], cost_slots=cost * 3)


def example_binding(rtt, route):
    def tag(name):
        return sha256(f"od7-208:{name}".encode()).hexdigest()

    return dict(campaign=tag("campaign"), group=tag(f"{rtt}-{route}"), attempt=1,
                registration=tag(f"registration-{rtt}-{route}"), build=tag("build"),
                generation=1, roster=tag(f"roster-{rtt}-{route}"), host=tag("host"),
                route=route, rtt_us=rtt)


def cases():
    cases = {}
    for rtt in RTTS:
        for route in ROUTES:
            row = make_group(example_binding(rtt, route))
            cases[f"{rtt}-{route}"] = row
    good = cases["200-owner"]
    for name, count in (("cost_two", 2), ("cost_three", 3)):
        row = deepcopy(good)
        for index in range(count):
            append_window(row, f"cost-{index + 1}")
        cases[name] = row
    # These maximum counts preserve issued commands even when only a prefix completed.
    row = deepcopy(cases["cost_three"])
    row["windows"][-1]["phases"].pop()
    row["windows"][-1]["phases"][-1]["stopped"] = "direction_busy"
    cases["partial32"] = row
    row = deepcopy(good)
    row["windows"][0] = deepcopy(cases["500-owner"]["windows"][0])
    cases["foreign_idle"] = row
    row = deepcopy(good)
    row["windows"][2]["binding"]["generation"] += 1
    cases["other_generation"] = row
    row = deepcopy(good)
    row["windows"][-1]["drained_ns"] = row["expires_ns"]
    cases["expired"] = row
    row = deepcopy(good)
    row["windows"][1]["drained_ns"] = None
    cases["lost_drain"] = row
    return cases


def capacity_examples():
    planned_windows = {
        "shared_idle_six_reads": list(REQUIRED),
        "idle_per_read": [CANONICAL, *(
            label for key in KEYS for label in (f"idle-{key}", f"read-{key}")
        )],
        "both_routes_one_registration": [
            "idle", CANONICAL, *(f"read-{route}-{key}" for route in ROUTES for key in KEYS)
        ],
    }
    return {
        name: dict(windows=labels, limit=LIMIT, slots=len(labels) * len(STAGES),
                   within_capacity=len(labels) * len(STAGES) <= LIMIT)
        for name, labels in planned_windows.items()
    }


def export(dest):
    inputs = cases()
    results = {}
    for name, row in inputs.items():
        result = dict(issued_slots=issued_slots(row["windows"]), publishable=False,
                      release_eligible=False)
        try:
            result.update(status="complete", inputs=verify_group(row, row["binding"]))
        except ValueError as error:
            result.update(status="withheld", reason=str(error), inputs=None)
        results[name] = result
    for name, data in (("r9-model-inputs.json", inputs), ("r9-model-results.json", results),
                       ("r9-capacity.json", capacity_examples())):
        with (dest / name).open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, sort_keys=True, indent=2, allow_nan=False)
            stream.write("\n")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    export(parser.parse_args().destination)

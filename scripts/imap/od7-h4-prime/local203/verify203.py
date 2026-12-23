"""Verify one native fixed-work receipt before issuing another position."""

import json


CPU = 2
UINT64_MAX = (1 << 64) - 1
SNAPSHOT_COUNTERS = (
    "wall_ns",
    "thread_cpu_ns",
    "user_us",
    "system_us",
    "sched_run_ns",
    "sched_wait_ns",
    "sched_slices",
    "voluntary_csw",
    "involuntary_csw",
)


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        _require(key not in obj, f"duplicate JSON key {key}")
        obj[key] = value
    return obj


def _reject_constant(token):
    raise ValueError(f"invalid JSON constant {token}")


def parse_jsonl(line):
    """Parse exactly one complete UTF-8 object with unique keys."""
    if isinstance(line, bytes):
        line = line.decode("utf-8")
    _require(isinstance(line, str) and line.endswith("\n") and line.count("\n") == 1,
             "incomplete JSONL frame")
    row = json.loads(line, object_pairs_hook=_unique_keys, parse_constant=_reject_constant)
    _require(type(row) is dict, "receipt is not an object")
    return row


def _uint(item, key, *, minimum=0):
    value = item.get(key)
    _require(type(value) is int and minimum <= value <= UINT64_MAX, f"invalid {key}")
    return value


def _fixed(item, key, expected):
    actual = item.get(key)
    _require(type(actual) is type(expected) and actual == expected, f"invalid {key}")


def _cpu_placement(item):
    mask = item.get("cpu_mask")
    _require(type(mask) is list and len(mask) == 1
             and type(mask[0]) is int and mask[0] == CPU, "invalid CPU mask")


def _boundaries(row):
    before, after = row.get("before"), row.get("after")
    _require(type(before) is dict and type(after) is dict, "missing boundary snapshot")
    for snapshot in (before, after):
        _cpu_placement(snapshot)
        _fixed(snapshot, "cpu", CPU)
    for key in SNAPSHOT_COUNTERS:
        _require(_uint(before, key) <= _uint(after, key), f"nonmonotonic {key}")

    start = _uint(row, "work_start_ns", minimum=1)
    stop = _uint(row, "work_finish_ns", minimum=1)
    outer_cpu = _uint(row, "cpu_ns", minimum=1)
    outer_wall = _uint(row, "wall_ns", minimum=1)
    work_cpu = _uint(row, "work_cpu_ns", minimum=1)
    work_cpu_start = _uint(row, "work_cpu_start_ns", minimum=1)
    work_cpu_finish = _uint(row, "work_cpu_finish_ns", minimum=1)
    outer_start = _uint(row, "outer_start_ns", minimum=1)
    outer_finish = _uint(row, "outer_finish_ns", minimum=1)
    outer_cpu_start = _uint(row, "outer_cpu_start_ns", minimum=1)
    outer_cpu_finish = _uint(row, "outer_cpu_finish_ns", minimum=1)
    _require(0 < before["wall_ns"] <= outer_start <= start < stop <= outer_finish
             <= after["wall_ns"], "wall fences")
    _require(0 < before["thread_cpu_ns"] <= outer_cpu_start <= work_cpu_start < work_cpu_finish
             <= outer_cpu_finish <= after["thread_cpu_ns"], "CPU fences")
    _require(outer_wall == outer_finish - outer_start
             and outer_cpu == outer_cpu_finish - outer_cpu_start
             and work_cpu == work_cpu_finish - work_cpu_start, "clock delta mismatch")
    return start, stop, work_cpu


def _group(row, start, stop, work_cpu):
    group = row.get("group")
    if row["arm"] == "A":
        _require("group" in row and group is None, "A group contamination")
        return
    _require(type(group) is dict, "missing B group")
    for key, expected in (("scope", "user"), ("pid", 0), ("cpu", -1),
                          ("type", 0), ("instructions_config", 1), ("cycles_config", 0),
                          ("exclude_user", False), ("exclude_kernel", True), ("exclude_hv", True),
                          ("read_format", 15), ("read_nr", 2), ("read_bytes", 56)):
        _fixed(group, key, expected)
    _require(_uint(group, "instructions_fd") != _uint(group, "cycles_fd"), "duplicate event fd")
    ids = {event: _uint(group, event + "_id", minimum=1) for event in ("instructions", "cycles")}
    _require(len(set(ids.values())) == 2, "duplicate event ID")
    expected_read = {event_id: _uint(group, event, minimum=1) for event, event_id in ids.items()}
    read_ids, values = group.get("read_ids"), group.get("read_values")
    for array in (read_ids, values):
        _require(type(array) is list and len(array) == 2
                 and all(type(value) is int and 0 < value <= UINT64_MAX for value in array),
                 "invalid raw group data")
    _require(dict(zip(read_ids, values, strict=True)) == expected_read, "event ID or value mismatch")
    enabled = _uint(group, "enabled_ns", minimum=1)
    running = _uint(group, "running_ns", minimum=1)
    words = group.get("read_words")
    _require(type(words) is list and all(type(value) is int for value in words)
             and words == [2, enabled, running, values[0], read_ids[0], values[1], read_ids[1]],
             "raw group words mismatch")
    _require(enabled == running, "multiplexed event group")
    enable = _uint(group, "enable_ack_ns", minimum=1)
    disable = _uint(group, "disable_request_ns", minimum=1)
    _require(row["outer_start_ns"] <= enable <= start < stop <= disable
             <= row["outer_finish_ns"], "group fences")
    _require(enabled * 100 >= work_cpu * 98, "insufficient group coverage")


def validate(row, ref, expected, binary, tid, boot):
    """Raise ValueError for every invalid or unsuccessful position."""
    _require(type(row) is dict, "missing receipt")
    _fixed(row, "schema_version", 1)
    if row.get("status") != "ok":
        raise ValueError(f"collector status={row.get('status')!r} "
                         f"stage={row.get('stage')!r} errno={row.get('errno')!r}")
    _require("stage" in row and row["stage"] is None, "invalid success stage")
    _fixed(row, "errno", 0)
    for key in ("index", "repeat", "iterations", "arm"):
        _fixed(row, key, ref[key])
    _require(type(expected) is int and 0 <= expected <= UINT64_MAX, "invalid caller result")
    _fixed(row, "expected", expected)
    _fixed(row, "result", expected)
    _require(type(binary) is str and len(binary) == 64
             and all(char in "0123456789abcdef" for char in binary), "invalid binary SHA-256")
    _fixed(row, "binary_sha256", binary)
    _require(type(tid) is int and tid > 0 and type(boot) is str and bool(boot), "invalid caller identity")
    _fixed(row, "pid", tid)
    _fixed(row, "tid", tid)
    _fixed(row, "boot_id", boot)
    _cpu_placement(row)
    _uint(row, "monotonic_resolution_ns", minimum=1)
    _uint(row, "thread_resolution_ns", minimum=1)
    start, stop, work_cpu = _boundaries(row)
    _group(row, start, stop, work_cpu)

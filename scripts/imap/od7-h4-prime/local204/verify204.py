"""Validate native receipts from the 24-position clock-only control."""

import json
import re


CPU = 2
UINT64_MAX = (1 << 64) - 1
N = 10_000_000
FIRST_HALF = (0, 1, 2, 1, 2, 0, 2, 0, 1, 0, 2, 1)
LENGTHS = FIRST_HALF + FIRST_HALF[::-1]
REFERENCES = {length * N: (pow(3, length * N + 1, 1 << 65) - 1) // 2
              for length in (0, 1, 2)}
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



def schedule():
    """Compute the mirrored order from the protocol independently of the seal."""
    return [dict(index=index, repeat=1 if index <= 12 else 2, iterations=length * N, arm="C")
            for index, length in enumerate(LENGTHS, 1)]


def validate(row, ref, expected, binary, tid, boot):
    """Raise ValueError for every invalid or unsuccessful position."""
    _require(type(row) is dict, "missing receipt")
    _fixed(row, "schema_version", 204)
    if row.get("status") != "ok":
        raise ValueError(f"collector status={row.get('status')!r} "
                         f"stage={row.get('stage')!r} errno={row.get('errno')!r}")
    _require("stage" in row and row["stage"] is None, "invalid success stage")
    _fixed(row, "errno", 0)
    index = _uint(row, "index", minimum=1)
    _require(index <= len(LENGTHS), "position outside schedule")
    planned = schedule()[index - 1]
    _require(type(ref) is dict, "missing reference")
    for key, value in planned.items():
        _fixed(ref, key, value)
        _fixed(row, key, value)
    _require(type(expected) is int and expected == REFERENCES[planned["iterations"]],
             "invalid caller result")
    _fixed(row, "expected", expected)
    _fixed(row, "result", expected)
    _require(type(binary) is str and re.fullmatch(r"[a-f0-9]{64}", binary) is not None,
             "invalid binary SHA-256")
    _fixed(row, "binary_sha256", binary)
    _require(type(tid) is int and tid > 0 and type(boot) is str
             and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", boot) is not None,
             "invalid caller identity")
    _fixed(row, "pid", tid)
    _fixed(row, "tid", tid)
    _fixed(row, "boot_id", boot)
    _cpu_placement(row)
    _require("group" in row and row["group"] is None, "clock-only group contamination")
    _uint(row, "monotonic_resolution_ns", minimum=1)
    _uint(row, "thread_resolution_ns", minimum=1)
    _boundaries(row)

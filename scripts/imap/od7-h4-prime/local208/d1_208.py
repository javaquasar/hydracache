"""Verify synthetic D1 receipts within a predeclared §208 group.

The compact ID spans describe synthetic timings. Interval and allocation
decisions stand in for independently verified .74 inputs.
"""
import argparse
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
from statistics import median

CELLS = {
    "128-inflight_1": 80_000,
    "128-util_50": 90_000,
    "128-util_80": 100_000,
    "4096-inflight_1": 120_000,
    "4096-util_50": 130_000,
    "4096-util_80": 140_000,
}
SHA_FIELDS = ("campaign", "group", "registration", "build", "roster", "host")
COUNT = 25_000
WARMUP = 4_000
PAIR_COUNT = 6
SEED = 75007
SCALE = 1_000_000
B74 = "bcba511f0c1f4b3e965c9e17f81b248deb0ea331"
BOUNDS = {"p99": (970_000, 1_030_000), "cpu": (970_000, 1_030_000),
          "goodput": (980_000, 1_020_000)}
PROFILE = {"schema_version": 2, "model_only": True, "release_eligible": False,
           "operation": "get", "method_release": "0.74", "baseline_commit": B74,
           "backend": "LocalClientDataBackend", "dispatch": "static"}
GATES = ("paired", "aa_admitted", "ab_admitted", "allocation_observed",
         "allocation_admitted", "process_cpu_observed", "same_host", "admitted")


def _need(condition, reason):
    if not condition:
        raise ValueError(reason)


def _digest(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode("utf-8")).hexdigest()


def reseal(row):
    """Hash the input bytes represented by the model's canonical JSON."""
    row["evidence_sha256"] = _digest({key: value for key, value in row.items()
                                     if key != "evidence_sha256"})


def _object(obj, fields, context):
    _need(type(obj) is dict and obj.keys() == set(fields), f"{context} schema")


def _number(value, minimum, maximum, context):
    _need(type(value) is int and minimum <= value <= maximum, context)


def _binding(binding):
    _object(binding, (*SHA_FIELDS, "attempt", "generation", "rtt_us", "route"), "binding")
    for key in SHA_FIELDS:
        value = binding[key]
        _need(type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value) is not None,
              f"binding {key}")
    for key in ("attempt", "generation"):
        _number(binding[key], 1, 2**64 - 1, f"binding {key}")
    _need(type(binding["rtt_us"]) is int and binding["rtt_us"] in (200, 500, 1000), "binding RTT")
    _need(type(binding["route"]) is str and binding["route"] in ("owner", "non_owner"),
          "binding route")


def _cell(key):
    _need(type(key) is str and key in CELLS, "D1 cell")
    size, load = key.split("-", 1)
    return int(size), load


def _source(binding, key):
    return _digest(["section-208-d1-model", binding, key])


def _calibration_id(binding, size, index):
    return _digest(["section-208-d1-b74-calibration", binding, size, index])


def _pair_order(index):
    return ["b", "a"] if (index - 1 + SEED) % 2 else ["a", "b"]


def _rate(load, rates):
    rate = median(rates)
    return {"inflight_1": 0, "util_50": rate * 50 // 100, "util_80": rate * 80 // 100}[load]


def make_d1(binding, key):
    _binding(binding)
    size, load = _cell(key)
    source_id = _source(binding, key)
    local_ns = CELLS[key]
    rates = [1_000_000, 1_020_000, 980_000] if size == 128 else [500_000, 510_000, 490_000]
    pairs = {}
    for stage in ("aa", "ab"):
        pairs[stage] = [
            {"index": i, "order": _pair_order(i),
             "arms": {
                 arm: {"run_id": _digest([source_id, stage, i, arm]),
                       "role": "static" if stage == "ab" and arm == "b" else "b74",
                       "warmup": WARMUP, "outcome": "validated",
                       "spans": [[0, 24_749, local_ns - i],
                                 [24_749, 24_751, local_ns],
                                 [24_751, COUNT, local_ns + i]]}
                 for arm in ("a", "b")}}
            for i in range(1, PAIR_COUNT + 1)
        ]
    row = {
        **PROFILE, "binding": binding.copy(), "cell": key, "payload_bytes": size,
        "load": load, "source_id": source_id, "gates": dict.fromkeys(GATES, True),
        "calibration": {
            "rates": [{"run_id": _calibration_id(binding, size, index), "ops_s": rate}
                      for index, rate in enumerate(rates, 1)],
            "saturation_ops_s": median(rates), "target_ops_s": _rate(load, rates),
        },
        "pairs": pairs, "intervals": {
            stage: {"background_cpu_ppm": 0,
                    **{metric: [SCALE, SCALE] for metric in BOUNDS}} for stage in pairs
        },
        "rank": (99 * COUNT * PAIR_COUNT + 99) // 100, "p99_ns": local_ns,
    }
    reseal(row)
    return row


def _calibration(calibration, binding, size, load):
    _object(calibration, ("rates", "saturation_ops_s", "target_ops_s"), "B74 calibration")
    records = calibration["rates"]
    _need(type(records) is list and len(records) == 3, "B74 calibration count")
    rates = []
    for index, record in enumerate(records, 1):
        _object(record, ("run_id", "ops_s"), "B74 calibration run")
        _need(record["run_id"] == _calibration_id(binding, size, index),
              "B74 calibration ID")
        _number(record["ops_s"], 1, 2**64 - 1, "B74 calibration rate")
        rates.append(record["ops_s"])
    saturation = median(rates)
    _number(calibration["saturation_ops_s"], saturation, saturation, "B74 calibration median")
    offered = _rate(load, rates)
    _number(calibration["target_ops_s"], offered, offered, "D1 target rate")
    _need(load == "inflight_1" or offered > 0, "D1 paced target is zero")


def _check_intervals(intervals):
    _object(intervals, ("aa", "ab"), "D1 intervals")
    for stage, band in intervals.items():
        _object(band, (*BOUNDS, "background_cpu_ppm"), f"D1 {stage} intervals")
        _number(band["background_cpu_ppm"], 0, 200_000, f"D1 {stage} background CPU")
        for metric, (floor, ceiling) in BOUNDS.items():
            values = band[metric]
            _need(type(values) is list and len(values) == 2, f"D1 {stage} {metric} interval")
            lower, upper = values
            lower_bound = floor if stage == "aa" or metric == "goodput" else 1
            upper_bound = ceiling if stage == "aa" or metric != "goodput" else 2**64 - 1
            _number(lower, lower_bound, upper_bound, f"D1 {stage} {metric} lower bound")
            _number(upper, lower, upper_bound, f"D1 {stage} {metric} upper bound")


def _spans(spans):
    _need(type(spans) is list and 0 < len(spans) <= COUNT, "D1 ID spans")
    previous = 0
    counts = Counter()
    for span in spans:
        _need(type(span) is list and len(span) == 3, "D1 ID span schema")
        first, end, ns = span
        _number(first, previous, previous, "D1 ID gap or overlap")
        _number(end, first + 1, COUNT, "D1 ID range")
        _number(ns, 1, 2**64 - 1, "D1 latency")
        counts[ns] += end - first
        previous = end
    _need(previous == COUNT, "D1 missing sample IDs")
    return counts


def _candidate_counts(pairs, source_id):
    _object(pairs, ("aa", "ab"), "D1 pair stages")
    candidate = Counter()
    for stage, sequence in pairs.items():
        _need(type(sequence) is list and len(sequence) == PAIR_COUNT, f"D1 {stage} pair count")
        for index, pair in enumerate(sequence, 1):
            _object(pair, ("index", "order", "arms"), "D1 pair")
            _number(pair["index"], index, index, "D1 pair ID")
            _need(pair["order"] == _pair_order(index), "D1 pair order")
            _object(pair["arms"], ("a", "b"), "D1 paired arms")
            for arm, row in pair["arms"].items():
                _object(row, ("run_id", "role", "warmup", "outcome", "spans"), "D1 paired arm")
                _need(row["run_id"] == _digest([source_id, stage, index, arm]),
                      "D1 run identity")
                is_candidate = stage == "ab" and arm == "b"
                role = "static" if is_candidate else "b74"
                _need(row["role"] == role and row["outcome"] == "validated", "D1 role or outcome")
                _number(row["warmup"], WARMUP, WARMUP, "D1 warmup")
                spans = _spans(row["spans"])
                if is_candidate:
                    candidate.update(spans)
    return candidate


def verify_d1(row, binding, key):
    """Return local p99 in integer nanoseconds or raise ValueError."""
    _binding(binding)
    size, load = _cell(key)
    _object(row, (*PROFILE, "binding", "cell", "payload_bytes", "load", "source_id", "gates",
                  "calibration", "pairs", "intervals", "rank", "p99_ns", "evidence_sha256"),
            "D1 receipt")
    for field, expected in PROFILE.items():
        actual = row[field]
        _need(type(actual) is type(expected) and actual == expected, f"D1 {field}")
    _binding(row["binding"])
    _need(row["binding"] == binding and row["cell"] == key and row["load"] == load,
          "D1 binding or cell differs")
    _number(row["payload_bytes"], size, size, "D1 payload")
    source_id = _source(binding, key)
    _need(row["source_id"] == source_id, "D1 source identity")
    _object(row["gates"], GATES, "D1 admission")
    for gate, admitted in row["gates"].items():
        _need(admitted is True, f"D1 gate {gate}")
    _calibration(row["calibration"], binding, size, load)
    _check_intervals(row["intervals"])
    values = _candidate_counts(row["pairs"], source_id)
    count = sum(values.values())
    _need(count == COUNT * PAIR_COUNT, "D1 pooled IDs")
    rank = (99 * count + 99) // 100
    _number(row["rank"], rank, rank, "D1 nearest rank")
    remaining = rank
    for latency, bucket_count in sorted(values.items()):
        remaining -= bucket_count
        if remaining <= 0:
            break
    _number(row["p99_ns"], latency, latency, "D1 pooled p99")
    try:
        expected_digest = _digest({name: value for name, value in row.items() if name != "evidence_sha256"})
    except (TypeError, OverflowError) as error:
        raise ValueError("D1 receipt serialization") from error
    _need(row["evidence_sha256"] == expected_digest, "D1 evidence hash")
    return latency


def _example_binding():
    return {**{field: _digest(["section-208-example", field]) for field in SHA_FIELDS},
            "attempt": 1, "generation": 1, "rtt_us": 200, "route": "owner"}


def controls(binding):
    """Yield the claim, input and verifier outcome for every worked example."""
    good = {key: make_d1(binding, key) for key in CELLS}
    for key, row in good.items():
        yield {"case": f"valid_{key}", "cell": key, "status": "accepted",
               "local_p99_ns": verify_d1(row, binding, key), "receipt": row}
    key = "128-util_50"
    original = good[key]
    wrong_binding = deepcopy(binding)
    wrong_binding["attempt"] += 1
    receipt_edits = {
        "substitute_common_L": lambda row: row.update(p99_ns=100_000),
        "lost_allocation": lambda row: row["gates"].update(allocation_observed=False),
        "aa_band": lambda row: row["intervals"]["aa"]["p99"].__setitem__(1, 1_030_001),
        "ab_band": lambda row: row["intervals"]["ab"]["goodput"].__setitem__(0, 979_999),
        "changed_method": lambda row: row.update(method_release="0.75"),
        "reversed_pair_order": lambda row: row["pairs"]["ab"][0]["order"].reverse(),
        "missing_ID": lambda row: row["pairs"]["ab"][0]["arms"]["b"]["spans"][0].__setitem__(1, 24_748),
        "overlapping_ID": lambda row: row["pairs"]["ab"][0]["arms"]["b"]["spans"][0].__setitem__(1, 24_750),
        "foreign_run_ID": lambda row: row["pairs"]["ab"][0]["arms"]["b"].update(
            run_id=good["128-util_80"]["pairs"]["ab"][0]["arms"]["b"]["run_id"]),
        "truncated_pair": lambda row: row["pairs"]["ab"].pop(),
        "wrong_rank": lambda row: row.update(rank=148_499),
        "calibration_reused": lambda row: row["calibration"]["rates"][1].update(
            run_id=row["calibration"]["rates"][0]["run_id"]),
    }
    problems = {"other_cell": good["128-util_80"], "other_attempt": make_d1(wrong_binding, key),
                "mismatched_hash": dict(original, evidence_sha256="0" * 64)}
    for name, edit in receipt_edits.items():
        receipt = deepcopy(original)
        edit(receipt)
        reseal(receipt)
        problems[name] = receipt
    for name, receipt in problems.items():
        try:
            verify_d1(receipt, binding, key)
        except ValueError as error:
            yield {"case": name, "cell": key, "status": "rejected",
                   "local_p99_ns": None, "reason": str(error), "receipt": receipt}
        else:
            raise AssertionError(f"D1 control was accepted: {name}")


def export(dest):
    scenarios = list(controls(_example_binding()))
    report = {"scope": "model_only", "publishable": False, "release_eligible": False,
              "accepted_models": sum(case["status"] == "accepted" for case in scenarios),
              "rejected_models": sum(case["status"] == "rejected" for case in scenarios),
              "intervals_and_allocation": "external synthetic inputs",
              "scenarios": scenarios}
    with (dest / "d1-results.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(report, stream, indent=2, sort_keys=True)
        stream.write("\n")
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("dest", type=Path)
    export(cli.parse_args().dest)

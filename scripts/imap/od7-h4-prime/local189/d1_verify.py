#!/usr/bin/env python3
"""Recount local D1 ranks and verify the link to the raw attempts."""

import argparse
import gzip
import hashlib
import json
from pathlib import Path
import random
import statistics

SIZES = (128, 4096)
LOADS = {"inflight_1": 0, "util_50": 50, "util_80": 80}
SECOND = 1_000_000_000


def load(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def check(condition, failure):
    if not condition:
        raise ValueError(failure)


def verified_file(path, digest):
    check(hashlib.sha256(path.read_bytes()).hexdigest() == digest, f"SHA-256 mismatch: {path}")
    return path


def build_receipt(root, plan):
    recorded = Path(plan["build_receipt"])
    sibling = root.parent / recorded.parent.name / recorded.name
    if sibling.is_file():
        return verified_file(sibling, plan["build_receipt_sha256"])
    matches = [path for path in root.parent.glob("*/build.json")
               if hashlib.sha256(path.read_bytes()).hexdigest() == plan["build_receipt_sha256"]]
    if matches:
        check(len(matches) == 1, "ambiguous archived D1 build receipt")
        return matches[0]
    return verified_file(recorded, plan["build_receipt_sha256"])


def duration_rows(primary, size, rate, count, warmup):
    check(primary["payload_bytes"] == size and primary["rate"] == rate and
          primary["samples"] == count and primary["warmup"] == warmup and
          primary["seed"] == 75007 and primary["keys"] == primary["mutations"] == 271,
          "primary workload differs from paired plan")
    check(len(primary["rows"]) == count, "primary row cardinality")
    last = 0
    result = []
    for index, row in enumerate(primary["rows"]):
        check(len(row) == 4 and all(type(value) is int for value in row), "invalid nanoseconds")
        deadline, issued, response, terminal = row
        check(0 <= last <= issued < response <= terminal <= primary["wall_ns"], "invalid clock order")
        if rate:
            steps, remainder = divmod(index * SECOND, rate)
            check(deadline == steps + bool(remainder) <= issued, "pace schedule mismatch")
        else:
            check(deadline == issued, "inflight_1 must time from call start")
        result.append(response - deadline)
        last = terminal
    return result


def order_stat(values, numerator):
    ordered = sorted(values)
    whole, remainder = divmod(len(ordered) * numerator, 100)
    return ordered[whole + bool(remainder) - 1]


def inspect_attempt(path, receipt, size, rate, count, warmup):
    raw = load(verified_file(path / "rows.json", receipt["rows_sha256"]))
    spans = duration_rows(raw, size, rate, count, warmup)
    check(receipt["pid"] == raw["pid"] and receipt["samples"] == count and
          receipt["p99_ns"] == order_stat(spans, 99) and receipt["p95_ns"] == order_stat(spans, 95) and
          receipt["p50_ns"] == order_stat(spans, 50) and receipt["max_ns"] == max(spans),
          "attempt timing summary mismatch")
    check(receipt["goodput_operations_per_second"] == count * SECOND / raw["wall_ns"], "goodput mismatch")
    return spans


def pair_intervals(phase):
    metrics = ("p99_ns", "goodput_operations_per_second", "cpu_ns_per_sample_process_inclusive")
    recomputed = {}
    for metric in metrics:
        observations = [p["arms"]["b"][metric] / p["arms"]["a"][metric] for p in phase["attempts"]]
        rng = random.Random(75007)

        def middle(values):
            return statistics.median([(left + right) * 0.5 for i, left in enumerate(values)
                                      for right in values[i:]])

        resampled = sorted(middle(rng.choices(observations, k=len(observations))) for _ in range(4000))
        recomputed[metric] = {"estimate": middle(observations), "lower": resampled[99], "upper": resampled[3899]}
    check(phase["ratios"] == recomputed, "paired interval mismatch")
    highest = max(a["background_cpu_percent"] for pair in phase["attempts"] for a in pair["arms"].values())
    check(highest == phase["largest_background_cpu_percent"], "background CPU mismatch")
    return recomputed, highest


def verify(root):
    completed = load(root / "completed.json")
    plan = load(verified_file(root / "plan.json", completed["plan_sha256"]))
    build = build_receipt(root, plan)
    binaries = load(build)["binaries"]
    for role, evidence in binaries.items():
        verified_file(build.parent / role, evidence["sha256"])
        verified_file(build.parent / f"{role}-build.jsonl", evidence["cargo_log_sha256"])
    expected_names = {f"{size}-{load_id}.json.gz" for size in SIZES for load_id in LOADS}
    check(set(completed["receipts"]) == expected_names, "campaign does not contain all six D1 cells")
    count, warmup = plan["samples_per_process"], plan["warmup"]
    check(count >= 10000 and warmup > 0 and plan["pairs_per_phase"] >= 5, "undersized D1 campaign")
    summary = {}
    for size in SIZES:
        calibration = []
        for index in range(1, 4):
            directory = root / "calibration" / str(size) / str(index)
            receipt = load(directory / "receipt.json")
            inspect_attempt(directory, receipt, size, 0, 90000, warmup)
            calibration.append(receipt)
        saturation = round(statistics.median(r["goodput_operations_per_second"] for r in calibration))
        for load_id, percent in LOADS.items():
            key = f"{size}-{load_id}"
            filename = f"{key}.json.gz"
            imported = load(verified_file(root / filename, completed["receipts"][filename]))
            primary = root / "primary" / key
            pairs = load(verified_file(primary / "pairs.json", imported["evidence_sha256"]))
            check(pairs["calibration"] == calibration and pairs["saturation_ops_per_sec"] == saturation and
                  completed["plan_sha256"] == pairs["plan_sha256"], "calibration or plan mismatch")
            candidate = []
            seen = set()
            for mode in ("aa", "ab"):
                attempts = pairs[mode]["attempts"]
                check(len(attempts) == plan["pairs_per_phase"], "pair count mismatch")
                for index, paired in enumerate(attempts, start=1):
                    order = ["b", "a"] if (index - 1 + plan["seed"]) % 2 else ["a", "b"]
                    check(paired["index"] == index and paired["order"] == order, "pair order mismatch")
                    for arm in order:
                        receipt = paired["arms"][arm]
                        directory = primary / mode / f"{index:02d}" / arm
                        role = "static" if mode == "ab" and arm == "b" else "b74"
                        expected = {**load(directory / "receipt.json"),
                                    "raw": f"{mode}/{index:02d}/{arm}/rows.json",
                                    "receipt": f"{mode}/{index:02d}/{arm}/receipt.json"}
                        check(expected == receipt and receipt["role"] == role and receipt["pid"] not in seen,
                              "attempt identity mismatch")
                        seen.add(receipt["pid"])
                        spans = inspect_attempt(directory, receipt, size, saturation * percent // 100,
                                                count, warmup)
                        if role == "static":
                            candidate.extend(spans)
            aa, aa_background = pair_intervals(pairs["aa"])
            ab, ab_background = pair_intervals(pairs["ab"])
            goodput = "goodput_operations_per_second"
            cpu = "cpu_ns_per_sample_process_inclusive"
            aa_passed = aa_background <= 20 and all(
                aa[metric]["lower"] >= lower and aa[metric]["upper"] <= upper
                for metric, lower, upper in (("p99_ns", 0.97, 1.03), (cpu, 0.97, 1.03),
                                             (goodput, 0.98, 1.02)))
            check(aa_passed == pairs["aa_passed"], "A/A decision mismatch")
            p99_ns = order_stat(candidate, 99)
            check(imported["durations_ns"] == candidate and imported["p99_ns"] == p99_ns and
                  imported["p99_us"] == p99_ns / 1000 and imported["paired_aa_passed"] == aa_passed and
                  imported["payload_bytes"] == size and imported["load"] == load_id and
                  imported["operation"] == "get" and imported["method_release"] == "0.74" and
                  imported["backend"] == "LocalClientDataBackend" and imported["dispatch"] == "static" and
                  imported["paired"] is True and imported["release_eligible"] is False,
                  "pooled candidate p99 differs from primary evidence")
            check(pairs["allocation_observed"] is False, "unexpected allocation admission claim")
            summary[key] = {"p99_ns": p99_ns, "count": len(candidate), "aa_passed": aa_passed,
                            "ab_observed_bounds_passed": (aa_passed and ab_background <= 20 and
                                                          ab["p99_ns"]["upper"] <= 1.03 and
                                                          ab[cpu]["upper"] <= 1.03 and
                                                          ab[goodput]["lower"] >= 0.98),
                            "admitted": False}
    return summary


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    print(json.dumps(verify(cli.parse_args().root), indent=2))

"""Verify the repeated D1 campaign and identify deadline lag in the measured tail."""

import argparse
from hashlib import file_digest
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local189"))
from d1_verify import check, load, order_stat, pair_intervals, verify, verified_file


LIMITS = {
    "p99_ns": (0.97, 1.03),
    "goodput_operations_per_second": (0.98, 1.02),
    "cpu_ns_per_sample_process_inclusive": (0.97, 1.03),
}
FIXED_PROFILE = (
    "cpu", "seed", "sizes", "loads", "pairs_per_phase", "warmup",
    "samples_per_process", "bootstrap_replicates", "aa_p99_and_cpu_equivalence",
    "aa_goodput_equivalence", "maximum_background_cpu_percent", "rate_source",
)


def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def tail(rows):
    by_duration = sorted(rows, key=lambda row: row[2] - row[0])
    rank_index = (len(rows) * 99 + 99) // 100 - 1
    last_percent = by_duration[rank_index:]
    scheduled, started, replied, _ = by_duration[rank_index]
    return {
        "sample_count": len(rows),
        "rank": rank_index + 1,
        "observed_p99_ns": replied - scheduled,
        "at_rank_issue_lag_ns": started - scheduled,
        "at_rank_dispatch_ns": replied - started,
        "dispatch_p99_ns": order_stat([r[2] - r[1] for r in rows], 99),
        "tail_count": len(last_percent),
        "lag_majority_count": sum(r[1] - r[0] > r[2] - r[1] for r in last_percent),
        "issue_lag_p99_ns": order_stat([r[1] - r[0] for r in rows], 99),
        "max_between_rows_ns": max(
            (next_row[1] - row[3] for row, next_row in zip(rows, rows[1:])), default=0
        ),
    }


def busy(before, after):
    check(len(before) >= 8 and len(after) >= 8, "missing CPU accounting fields")
    delta = [y - x for x, y in zip(before[:8], after[:8])]
    # Linux iowait can decrease in rare cases. Preserve signed evidence and
    # withhold its derived percentage when any counter falls.
    elapsed = sum(delta)
    return 100 * (elapsed - delta[3] - delta[4]) / elapsed if min(delta) >= 0 and elapsed > 0 else None


def cpu_envelope(path, receipt):
    packet = load(path)
    check(packet["cpu"] == receipt["cpu"], "CPU evidence from a different target CPU")
    begin, end = [packet[key] for key in ("before", "after")]
    check(begin["unix_ns"] <= receipt["start_unix_ns"] <= receipt["end_unix_ns"] <= end["unix_ns"]
          and begin["monotonic_ns"] < end["monotonic_ns"], "CPU observations do not bracket arm")
    cpu = f"cpu{packet['cpu']}"
    return {
        "source_sha256": sha(path),
        "elapsed_ns": end["monotonic_ns"] - begin["monotonic_ns"],
        "aggregate_busy_percent": busy(begin["proc_stat"]["cpu"], end["proc_stat"]["cpu"]),
        "target_cpu_busy_percent": busy(begin["proc_stat"][cpu], end["proc_stat"][cpu]),
        "ctx_switch_count": end["proc_stat"]["ctxt"][0] - begin["proc_stat"]["ctxt"][0],
    }


def append_arm(attempts, receipt, plan):
    command = receipt["command"]
    check(receipt["cpu"] == plan["cpu"] and command[:3] == ["taskset", "-c", str(plan["cpu"])]
          and Path(command[3]).name == receipt["role"]
          and command[4:] == ["--ignored", "--exact", "measure_static_embedded_get", "--test-threads=1"],
          "different D1 launch profile")
    attempts.append((receipt["start_unix_ns"], receipt["end_unix_ns"], receipt["pid"]))


def verify_sequential(attempts, earliest, latest):
    previous_end = earliest
    for start, end, _ in sorted(attempts):
        check(previous_end <= start < end <= latest, "arm overlaps or is outside the series")
        previous_end = end


def summarize(root, observations):
    imported = verify(root)
    plan = load(root / "plan.json")
    completion = load(root / "completed.json")
    details = {}
    observed_pids = set()
    attempts = []
    for key, result in imported.items():
        cell = root / "primary" / key
        pair_receipt = load(cell / "pairs.json")
        aa, background = pair_intervals(pair_receipt["aa"])
        failures = [m for m, (low, high) in LIMITS.items()
                    if aa[m]["lower"] < low or aa[m]["upper"] > high]
        if background > 20:
            failures.append("background_cpu_percent")
        check(result["aa_passed"] == (not failures), "A/A failure accounting")
        arms = {}
        second_first = []
        for mode in ("aa", "ab"):
            for pair in pair_receipt[mode]["attempts"]:
                if mode == "aa":
                    first, second = [pair["arms"][arm] for arm in pair["order"]]
                    second_first.append(second["p99_ns"] / first["p99_ns"])
                for arm in pair["order"]:
                    receipt = pair["arms"][arm]
                    path = verified_file(cell / receipt["raw"], receipt["rows_sha256"])
                    summary = tail(load(path)["rows"])
                    check(summary["observed_p99_ns"] == receipt["p99_ns"], "tail p99 disagrees")
                    check(receipt["pid"] not in observed_pids, "duplicate arm process ID")
                    append_arm(attempts, receipt, plan)
                    observed_pids.add(receipt["pid"])
                    summary.update(role=receipt["role"], pid=receipt["pid"],
                                   measurement_start_unix_ns=receipt["start_unix_ns"],
                                   measurement_end_unix_ns=receipt["end_unix_ns"],
                                   pre_arm_global_background_cpu_percent=receipt["background_cpu_percent"])
                    if observations:
                        summary["cpu_envelope"] = cpu_envelope(path.with_name("cpu-envelope.json"), receipt)
                    arms[f"{mode}/{pair['index']:02d}/{arm}"] = summary
        aa_arms = [row for key, row in arms.items() if key.startswith("aa/")]
        details[key] = dict(
            **result, aa_failure_criteria=failures, aa_intervals=aa,
            ab_intervals=pair_receipt["ab"]["ratios"],
            aa_background_max_pct=background,
            saturation_ops_per_sec=pair_receipt["saturation_ops_per_sec"],
            candidate_rank=(result["count"] * 99 + 99) // 100,
            aa_lag_majority_rows=sum(r["lag_majority_count"] for r in aa_arms),
            aa_tail_rows=sum(r["tail_count"] for r in aa_arms),
            aa_p99_bounds_ns=[min(r["observed_p99_ns"] for r in aa_arms),
                              max(r["observed_p99_ns"] for r in aa_arms)],
            aa_dispatch_p99_bounds_ns=[min(r["dispatch_p99_ns"] for r in aa_arms),
                                       max(r["dispatch_p99_ns"] for r in aa_arms)],
            aa_second_first_p99_median=statistics.median(second_first), arms=arms,
        )
    for size in (128, 4096):
        for run in range(1, 4):
            path = root / f"calibration/{size}/{run}/receipt.json"
            receipt = load(path)
            check(receipt["pid"] not in observed_pids, "duplicate calibration process ID")
            append_arm(attempts, receipt, plan)
            observed_pids.add(receipt["pid"])
            if observations:
                cpu_envelope(path.with_name("cpu-envelope.json"), receipt)
    verify_sequential(attempts, plan["start_unix_ns"], completion["end_unix_ns"])
    if observations:
        protocol_path = root.parent / "protocol.json"
        protocol = load(protocol_path)
        end = load(root.parent / "protocol-end.json")
        check(end["protocol_sha256"] == sha(protocol_path) and end["completed"]
              and protocol["release_eligible"] is False
              and protocol["previous_build_manifest_sha256"] == plan["build_receipt_sha256"]
              and protocol["clock_before"]["unix_ns"] <= plan["start_unix_ns"]
              <= completion["end_unix_ns"] <= end["clock_after"]["unix_ns"], "campaign identity")
    return {"plan_sha256": sha(root / "plan.json"), "build_receipt_sha256": plan["build_receipt_sha256"],
            "machine_id_sha256": plan["machine_id_sha256"], "boot_id_sha256": plan["boot_id_sha256"],
            "distinct_processes": len(observed_pids),
            "fixed_profile": {key: plan[key] for key in FIXED_PROFILE}, "cells": details}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repeat", type=Path)
    parser.add_argument("previous", type=Path)
    args = parser.parse_args()
    prior = summarize(args.previous, False)
    repeat = summarize(args.repeat, True)
    check(prior["build_receipt_sha256"] == repeat["build_receipt_sha256"], "repeat used a different build")
    check(prior["fixed_profile"] == repeat["fixed_profile"], "repeat used a different D1 profile")
    result = {
        "schema_version": 1,
        "same_machine": repeat["machine_id_sha256"] == prior["machine_id_sha256"],
        "same_boot": repeat["boot_id_sha256"] == prior["boot_id_sha256"],
        "previous": prior,
        "repeat": repeat,
        "release_eligible": False,
    }
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Recount the §189 evidence behind the nine §210 diagnostic joins."""

import argparse
from copy import deepcopy
from fractions import Fraction
from itertools import combinations_with_replacement
import gzip
import hashlib
import json
import math
from pathlib import Path
import random
from statistics import median

MANIFEST_SHA = {
    "04": "fc9e24a5da3f69c266f3732abebdf2da15dea8fa3e0c4edc1eeed488769dd151",
    "05": "5a7f6fd054ddc36d15486c589806a26efff187c166ca1be13f5bb515d01220c0",
}
LOAD_PERCENT = {"inflight_1": 0, "util_50": 50, "util_80": 80}
SECOND = 1_000_000_000


def require(condition, failure):
    if not condition:
        raise ValueError(failure)


def evidence(base, manifest, label):
    group, relative = label.split("/", 1)
    content = (base[group] / relative).read_bytes()
    require(hashlib.sha256(content).hexdigest() == manifest[label], f"digest mismatch for {label}")
    return content


def strict_object(items):
    result = dict(items)
    require(len(result) == len(items), "duplicate JSON field")
    return result


def load_json(data):
    return json.loads(data, object_pairs_hook=strict_object)


def read(base, manifest, label):
    data = evidence(base, manifest, label)
    return load_json(gzip.decompress(data) if label.endswith(".gz") else data)


def p99(values):
    require(bool(values), "empty sample")
    rank = (99 * len(values) + 99) // 100
    return sorted(values)[rank - 1]


def recount_d1_attempt(base, manifest, folder, size, rate, count, warmup):
    receipt = read(base, manifest, f"{folder}/receipt.json")
    primary = f"{folder}/rows.json"
    rows = read(base, manifest, primary)
    require(receipt["rows_sha256"] == manifest[primary], "D1 raw digest")
    require((rows["payload_bytes"], rows["rate"], rows["seed"], rows["warmup"]) ==
            (size, rate, 75007, warmup), "D1 request shape")
    require(len(rows["rows"]) == rows["samples"] == receipt["samples"] == count, "D1 sample count")
    require(rows["pid"] == receipt["pid"], "D1 process identity")
    values = []
    previous_terminal = 0
    for index, (scheduled, issued, response, terminal) in enumerate(rows["rows"]):
        deadline = (index * SECOND + rate - 1) // rate if rate else issued
        require(scheduled == deadline <= issued and
                previous_terminal <= issued < response <= terminal <= rows["wall_ns"], "D1 clock")
        previous_terminal = terminal
        values.append(response - scheduled)
    require(p99(values) == receipt["p99_ns"] and
            count * SECOND / rows["wall_ns"] == receipt["goodput_operations_per_second"],
            "D1 arm p99 or goodput")
    return receipt, values


def paired_aa_gate(pairs):
    metrics = {
        "p99_ns": (0.97, 1.03),
        "cpu_ns_per_sample_process_inclusive": (0.97, 1.03),
        "goodput_operations_per_second": (0.98, 1.02),
    }

    def walsh_median(sample):
        return median((a + b) / 2 for a, b in combinations_with_replacement(sample, 2))

    checks = []
    for metric, (minimum, maximum) in metrics.items():
        values = [pair["arms"]["b"][metric] / pair["arms"]["a"][metric] for pair in pairs["attempts"]]
        rng = random.Random(75007)
        distribution = sorted(walsh_median(rng.choices(values, k=len(values))) for _ in range(4000))
        low, high = distribution[99], distribution[3899]
        require(pairs["ratios"][metric] == dict(estimate=walsh_median(values), lower=low, upper=high),
                f"independent paired interval disagrees for {metric}")
        checks.append(minimum <= low <= high <= maximum)
    background = max(arm["background_cpu_percent"] for pair in pairs["attempts"]
                     for arm in pair["arms"].values())
    return background <= 20 and all(checks)


def recount_d1(base, manifest):
    plan = read(base, manifest, "d1/plan.json")
    complete = read(base, manifest, "d1/completed.json")
    require(complete["plan_sha256"] == manifest["d1/plan.json"], "D1 plan reference")
    count, warmup, pair_count = (plan[k] for k in ("samples_per_process", "warmup", "pairs_per_phase"))
    require((count, warmup, pair_count, plan["seed"]) == (25000, 4000, 6, 75007), "D1 campaign settings")
    cells = {}
    for size in (128, 4096):
        calibration = [recount_d1_attempt(base, manifest, f"d1/calibration/{size}/{index}",
                      size, 0, 90000, warmup)[0] for index in (1, 2, 3)]
        require(all(arm["role"] == "b74" for arm in calibration), "D1 calibration role")
        saturation = round(median(arm["goodput_operations_per_second"] for arm in calibration))
        for load, percent in LOAD_PERCENT.items():
            key = f"{size}-{load}"
            prefix = f"d1/primary/{key}"
            pair_label = f"{prefix}/pairs.json"
            compact_name = f"{key}.json.gz"
            compact_label = f"d1/{compact_name}"
            pairs = read(base, manifest, pair_label)
            compact = read(base, manifest, compact_label)
            require(compact["evidence_sha256"] == manifest[pair_label] and
                    complete["receipts"][compact_name] == manifest[compact_label] and
                    pairs["plan_sha256"] == complete["plan_sha256"], f"{key} D1 receipt links")
            require(pairs["calibration"] == calibration and pairs["saturation_ops_per_sec"] == saturation,
                    f"{key} D1 calibration")
            values = []
            used = set()
            for mode in ("aa", "ab"):
                require(len(pairs[mode]["attempts"]) == pair_count, f"{key} {mode} coverage")
                for index, pair in enumerate(pairs[mode]["attempts"], 1):
                    order = ["b", "a"] if index % 2 else ["a", "b"]
                    require(pair["index"] == index and pair["order"] == order, f"{key} {mode} pair order")
                    preceding_end = 0
                    for arm in order:
                        folder = f"{mode}/{index:02d}/{arm}"
                        receipt, samples = recount_d1_attempt(base, manifest, f"{prefix}/{folder}",
                                                              size, saturation * percent // 100, count, warmup)
                        expected_role = "static" if (mode, arm) == ("ab", "b") else "b74"
                        require(pair["arms"][arm] == {**receipt, "raw": f"{folder}/rows.json",
                                                     "receipt": f"{folder}/receipt.json"} and
                                receipt["role"] == expected_role and receipt["pid"] not in used and
                                preceding_end <= receipt["start_unix_ns"] < receipt["end_unix_ns"],
                                f"{key} {mode} {index} arm order or provenance")
                        used.add(receipt["pid"])
                        preceding_end = receipt["end_unix_ns"]
                        if expected_role == "static":
                            values.extend(samples)
            require(not paired_aa_gate(pairs["aa"]) and pairs["aa_passed"] is False and
                    pairs["allocation_observed"] is False, f"{key} D1 admission")
            rank = p99(values)
            require(len(values) == 150000 and compact["durations_ns"] == values and compact["p99_ns"] == rank,
                    f"{key} D1 aggregate")
            cells[key] = dict(d1_p99_ns=rank, d1_receipt_sha256=manifest[compact_label],
                              d1_pairs_sha256=manifest[pair_label], d1_completed_sha256=manifest["d1/completed.json"],
                              d1_reference=dict(schema_version=1, cell=key, compact_sha256=manifest[compact_label],
                                  pairs_sha256=manifest[pair_label], completed_sha256=manifest["d1/completed.json"],
                                  plan_sha256=manifest["d1/plan.json"], build_sha256=plan["build_receipt_sha256"],
                                  machine_id_sha256=plan["machine_id_sha256"], boot_id_sha256=plan["boot_id_sha256"]))
    return plan, cells


def recount_get(base, manifest, key, registration):
    prefix = f"process/i5-native/{key}"
    plan = read(base, manifest, f"{prefix}/plan.json")
    phase = read(base, manifest, f"{prefix}/phase.json")
    size, load = key.split("-", 1)
    require(phase["plan_sha256"] == manifest[f"{prefix}/plan.json"] and
            phase["profile"]["run_id"] == registration and phase["profile"]["payload_bytes"] == int(size)
            and plan["payload_bytes"] == int(size) and plan["phase"] == load and plan["route"] == "owner"
            and plan["family"] == "read", f"{key} GET phase identity")
    measurement = phase["measurement"]
    ledger = measurement["ledger"]
    rows = ledger["attempts"]
    require(len(rows) == len(plan["slots"]) == ledger["planned"] == 10000 and
            measurement["stop_reason"] is None and ledger["first_failure_id"] is None, f"{key} GET coverage")
    values = []
    for index, (row, slot) in enumerate(zip(rows, plan["slots"])):
        rpc = row["primary"]
        require(row["id"] == slot["id"] == index and row["owner_slot"] == slot["owner"] and
                row["endpoint_slot"] == slot["endpoint"] and row["issue"] is None and rpc["issue"] is None
                and row["restore"] is None, f"{key} GET ID or outcome")
        require(0 <= row["scheduled_ns"] <= row["released_ns"] <= row["permit_ns"] <= rpc["start_ns"] <=
                rpc["reply_ns"] <= row["done_ns"] <= ledger["elapsed_ns"], f"{key} GET timestamp order")
        values.append(rpc["reply_ns"] - row["scheduled_ns"])
    return dict(get_p99_ns=p99(values), get_phase_sha256=manifest[f"{prefix}/phase.json"],
                get_plan_sha256=manifest[f"{prefix}/plan.json"], get_samples=len(values), get_rank=9900)


def recount_journal(base, manifest, plan):
    receipt = read(base, manifest, "fsync/fsync.json")
    require(receipt["machine_id_sha256"] == plan["machine_id_sha256"] and
            receipt["boot_id_sha256"] == plan["boot_id_sha256"], "journal host and boot")
    rows = evidence(base, manifest, "fsync/samples.csv").decode("ascii").splitlines()
    require(len(rows) == receipt["samples"] == 10000 and receipt["evidence_sha256"] == manifest["fsync/samples.csv"]
            and receipt["payload_bytes"] == 4096 and receipt["complete"] is True, "journal sample count or shape")
    timings = []
    for index, row in enumerate(rows):
        observed_index, elapsed = map(int, row.split(","))
        require(observed_index == index and elapsed > 0, "journal index or duration")
        timings.append(elapsed)
    rank = p99(timings)
    require(rank == receipt["p99_ns"], "journal p99 mismatch")
    return rank


def recount_ladder(base, manifest, size, registration):
    best_rate = None
    best_workers = None
    end = 0
    for workers in (1, 2, 4, 8, 16, 32):
        prefix = f"process/i5-native/{size}-saturation-{workers}"
        phase = read(base, manifest, f"{prefix}/phase.json")
        level = read(base, manifest, f"{prefix}/level.json")
        measurement = phase["measurement"]
        rows = measurement["ledger"]["attempts"]
        elapsed = measurement["ledger"]["elapsed_ns"]
        start = measurement["clock"]["start_mono_ns"]
        require(end <= start and elapsed > 0 and phase["in_flight_limit"] == workers and
                phase["profile"]["run_id"] == registration and phase["profile"]["payload_bytes"] == size and
                phase["plan_sha256"] == manifest[f"{prefix}/plan.json"], f"{size} ladder identity or clock")
        require(len(rows) == measurement["ledger"]["planned"] == level["completed"] == 10000 and
                level["service_elapsed_ns"] == elapsed and measurement["stop_reason"] is None and
                all(row["id"] == index and row["issue"] is None and row["primary"]["issue"] is None
                    for index, row in enumerate(rows)), f"{size} ladder completions")
        end = start + elapsed
        rate = Fraction(len(rows) * SECOND, elapsed)
        require(math.isclose(float(rate), level["ops_per_sec"], rel_tol=2e-15), f"{size} ladder level rate")
        if best_rate is not None and rate < best_rate * Fraction(105, 100):
            require(level["decision"] == "below_gain", f"{size} ladder stop")
            break
        require(level["decision"] == ("last_level" if workers == 32 else "continue"), f"{size} ladder decision")
        best_rate, best_workers = rate, workers
    accepted = read(base, manifest, f"process/i5-native/{size}-saturation.json")
    require(accepted["workers"] == best_workers and accepted["profile"]["run_id"] == registration and
            math.isclose(accepted["ops_per_sec"], float(best_rate), rel_tol=2e-15), f"{size} accepted ladder")
    return dict(ladder_end_ns=end, saturation_ops_per_sec=dict(
        numerator=best_rate.numerator, denominator=best_rate.denominator, approx=float(best_rate)))


def recount_registration(grid):
    members = [dict(node_id=row["node_id"], generation=row["generation"], address=row["cluster_addr"],
                    tls_name=row["tls_name"], leaf_sha256=list(bytes.fromhex(row["tls_leaf_sha256"])))
               for row in grid["members"]]
    registration = dict(id=grid["registration_id"], not_before_unix_ms=grid["not_before_unix_ms"],
                        expires_unix_ms=grid["expires_unix_ms"],
                        build_sha256=list(bytes.fromhex(grid["build_sha256"])), members=members)
    encoded = json.dumps(registration, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    hashed = hashlib.sha256(encoded).hexdigest()
    require(hashed == grid["registration_sha256"], "registration hash from registered input")
    return hashed


def expected_join(section, attempt, d1=None):
    manifest_path = section / f"manifest-{attempt}.json"
    content = manifest_path.read_bytes()
    require(hashlib.sha256(content).hexdigest() == MANIFEST_SHA[attempt], f"{attempt} manifest digest")
    manifest = load_json(content)
    fsync = "fsync-02" if attempt == "04" else "fsync-03"
    base = dict(d1=section / "d1/local-d1-01", process=section / "unpacked" / attempt,
                fsync=section / "d1" / fsync)
    plan, static = recount_d1(base, manifest) if d1 is None else d1
    machine = evidence(base, manifest, "process/machine.txt").decode("ascii").splitlines()
    require([line.split()[0] for line in machine] == [plan[k] for k in ("machine_id_sha256", "boot_id_sha256")],
            f"{attempt} D1 host or boot does not match process evidence")
    grid = read(base, manifest, "process/grid.json")
    registration = recount_registration(grid)
    build = [line.split()[0] for line in evidence(base, manifest, "process/build.txt").decode("ascii").splitlines()]
    require(len(build) == 2 and build[1] == grid["build_sha256"], f"{attempt} daemon build binding")
    require(plan["build_receipt_sha256"] == manifest["build/build.json"], f"{attempt} D1 build binding")
    selected = static if attempt == "04" else {key: value for key, value in static.items() if key.startswith("4096-")}
    if d1 is not None:
        for key in selected:
            require(all(manifest[label] == selected[key][field] for label, field in (
                ("d1/completed.json", "d1_completed_sha256"),
                (f"d1/{key}.json.gz", "d1_receipt_sha256"),
                (f"d1/primary/{key}/pairs.json", "d1_pairs_sha256"),
            )), f"{attempt} {key} references a different D1")
    journal_p99 = recount_journal(base, manifest, plan)
    ladders = {size: recount_ladder(base, manifest, size, registration)
               for size in ((128, 4096) if attempt == "04" else (4096,))}
    rows = {key: {**recount_get(base, manifest, key, registration), **static_ref,
                  **ladders[int(key.split("-")[0])], "d1_rank": 148500, "fsync_p99_ns": journal_p99}
            for key, static_ref in selected.items()}
    return dict(attempt=attempt, manifest_sha256=MANIFEST_SHA[attempt], registration_sha256=registration,
                journal_sha256=manifest["fsync/fsync.json"], grid_sha256=manifest["process/grid.json"],
                binary_sha256=build, cells=rows), (plan, static)


def equal_typed(observed, expected):
    if type(observed) is not type(expected):
        return False
    if isinstance(expected, dict):
        return observed.keys() == expected.keys() and all(equal_typed(observed[k], expected[k]) for k in expected)
    if isinstance(expected, list):
        return len(observed) == len(expected) and all(equal_typed(a, b) for a, b in zip(observed, expected))
    return observed == expected


def validate_join(observed, expected):
    require(equal_typed(observed.get("schema_version"), 2) and observed["scope"] == "archived_local_diagnostic" and
            observed["release_eligible"] is False, "diagnostic scope")
    require(observed["r9_complete"] is False, "archived stopped R9 group was promoted")
    for field in ("attempt", "manifest_sha256", "registration_sha256", "journal_sha256", "grid_sha256", "binary_sha256"):
        require(equal_typed(observed.get(field), expected[field]), f"attempt binding differs at {field}")
    require(set(observed["cells"]) == set(expected["cells"]), "cell key set differs")
    for key, reference in expected["cells"].items():
        cell = observed["cells"][key]
        for field, value in reference.items():
            require(equal_typed(cell.get(field), value), f"{key} rank or origin mismatch at {field}")
        for field in ("local_p99_ns", "budget_ns", "margin_ns", "verdict"):
            require(cell[field] is None, f"{key} publishes {field}")
        require(type(cell["withheld"]) is list and
                {"stopped_group", "allocation_not_observed", "aa_bounds_failed"} <= set(cell["withheld"]),
                f"{key} refusal missing")


def negative_controls(observed_04, observed_05, expected):
    key = "4096-util_80"
    controls = [
        ("cross-registration", lambda data: data.update(registration_sha256=observed_05["registration_sha256"])),
        ("cross-run-GET", lambda data: data["cells"][key].update(observed_05["cells"][key])),
        ("foreign-cell", lambda data: data["cells"][key].update(data["cells"]["4096-util_50"])),
        ("foreign-nested-reference", lambda data: data["cells"][key].update(
            d1_reference=data["cells"]["4096-util_50"]["d1_reference"])),
        ("missing-nested-reference", lambda data: data["cells"][key].pop("d1_reference")),
        ("missing-nested-field", lambda data: data["cells"][key]["d1_reference"].pop("boot_id_sha256")),
        ("extra-nested-field", lambda data: data["cells"][key]["d1_reference"].update(release_eligible=True)),
        ("invalid-nested-schema-type", lambda data: data["cells"][key]["d1_reference"].update(schema_version=True)),
        ("foreign-daemon-build", lambda data: data.update(binary_sha256=["0" * 64] * 2)),
        ("foreign-journal", lambda data: data.update(journal_sha256=observed_05["journal_sha256"])),
        ("foreign-ladder", lambda data: data["cells"][key].update(
            saturation_ops_per_sec=observed_05["cells"][key]["saturation_ops_per_sec"])),
        ("missing-cell", lambda data: data["cells"].pop(key)),
        ("promoted-group", lambda data: data.update(r9_complete=True)),
        ("promoted-L", lambda data: data["cells"][key].update(local_p99_ns=1)),
        ("fake-verdict", lambda data: data["cells"][key].update(verdict="pass")),
    ]
    rejected = {}
    for description, mutate in controls:
        damaged = deepcopy(observed_04)
        mutate(damaged)
        try:
            validate_join(damaged, expected)
        except ValueError as exc:
            rejected[description] = str(exc)
        else:
            raise ValueError(f"negative control passed: {description}")
    return rejected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("section189", type=Path)
    parser.add_argument("joined04", type=Path)
    parser.add_argument("joined05", type=Path)
    args = parser.parse_args()
    expected_04, d1 = expected_join(args.section189, "04")
    expected_05, _ = expected_join(args.section189, "05", d1)
    observed_04 = load_json(args.joined04.read_bytes())
    observed_05 = load_json(args.joined05.read_bytes())
    validate_join(observed_04, expected_04)
    validate_join(observed_05, expected_05)
    rejected = negative_controls(observed_04, observed_05, expected_04)
    ranked = {"04": expected_04["cells"], "05": expected_05["cells"]}
    print(json.dumps({"cells_recounted": ranked, "d1_calibrations_recounted": 6,
                      "d1_arms_recounted": 144, "d1_aa_admitted": 0,
                      "get_cells_recounted": 9, "negative_controls_rejected_by_independent_reader": rejected},
                     sort_keys=True, indent=2))


if __name__ == "__main__":
    main()

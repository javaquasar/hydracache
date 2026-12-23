"""Independently verify the native C1 §181 ledger against the §180 raw plans."""

import argparse
from collections import Counter
import gzip
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local180"))
import c1_contract as prev


ROOT = HERE.parents[3]
REFERENCE = ROOT / "target/od7-pipeline-075/section-180/c1/final-02/full"
MODEL = "local181-c1-native/v1"
METHODS = ("local181_full", "local181_legacy128", "local181_refusals")
RESERVE = 64 * (1 << 20)
SEAL = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
PLACEMENT = "bb1414e33dff5b7bd2c73a5d39fdb3179e98a19210be6ca541b99baa48c58d90"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return prev.read(path)


def exact(actual, expected, message):
    prev.equal(actual, expected, message)


def file(path):
    require(path.is_file() and not path.is_symlink(), "not a regular composed artifact")
    return {"bytes": path.stat().st_size, "sha256": prev.sha(path)}


def checked_manifest(root):
    manifest = read(root / "manifest.json")
    assembly = read(root / "assembly.json")
    receipt = read(root / "build-receipt.json")
    lock, hash_map = assembly["lock_sha256"], assembly["composed_support_file_sha256"]
    require(all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in
                [lock, receipt["test_executable_sha256"], *hash_map.values()]), "invalid build digests")
    exact([assembly["source_sha256"], assembly["placement_sha256"], assembly["network"],
           assembly["issued_gets"]],
          [SEAL, PLACEMENT, False, 0], "sealed copy or scope")
    for name in hash_map:
        if name.endswith(".rs"):
            require(file(root / "composed" / name)["sha256"] == hash_map[name],
                    "different composed support file")
    for name in ("c1_native.rs", "c1_sdk181.rs"):
        require(hash_map[name] == prev.sha(HERE / name), "different composed Rust candidate")
    require(assembly["installer_sha256"] == prev.sha(HERE / "c1_native.py")
            == file(root / "composed/c1_native.py")["sha256"], "different installer")
    executable = file(root / "native-test")
    require(receipt["assembly_sha256"] == prev.sha(root / "assembly.json")
            and manifest["build_sha256"] == prev.sha(root / "build-receipt.json")
            and manifest["test_executable_sha256"] == receipt["test_executable_sha256"]
            and executable["sha256"] == receipt["test_executable_sha256"],
            "different test executable or composed files")
    exact(sorted(receipt["tests"]), sorted(METHODS), "selected tests")
    exact(manifest["outcomes"], dict.fromkeys(METHODS, 0), "failed native tests")
    exact(manifest["issued_gets"], 0, "manifest real issue count")
    for case in METHODS:
        log = (root / f"{case}.log").read_text()
        require(f'{receipt["tests"][case]} ... ok' in log and "1 passed; 0 failed" in log,
                "selected test did not pass")
    require((root / "rust-version.log").read_text().startswith("rustc 1.94.0 "), "Rust toolchain differs")
    output = root / "export"
    expected_names = {"native.json", "legacy128.json", "refusals.json", "refusal.bin"}
    expected_names.update(f"phase-{index:03}.{ext}" for index in range(208) for ext in ("bin", "json"))
    require({path.name for path in output.iterdir()} == expected_names, "unexpected Rust files")
    observed = {path.name: file(path) for path in output.iterdir()}
    exact(manifest["files"], observed, "native artifact manifest")
    require(sum(record["bytes"] for record in observed.values()) + executable["bytes"]
            < 1536 * (1 << 20), "output cap")
    return output, observed, receipt["test_executable_sha256"], manifest["build_sha256"]


def old_phase(reference, index, phase, size):
    reference_file = reference / f"phase-{index:03}.json"
    old = read(reference_file)
    exact(old["phase_contract"], phase, "different §180 phase")
    name = f"phase-{index:03}.bin.gz"
    exact(old["row_file"], name, "different §180 row file")
    path = reference / name
    require(prev.sha(path) == old["compressed_sha256"], "damaged §180 compressed data")
    with gzip.open(path, "rb") as stream:
        rows = stream.read(size + 1)
    require(len(rows) == size, "damaged §180 row count")
    require(sha256(rows).hexdigest() == old["raw_sha256"], "damaged §180 rows")
    return rows


def rank(rows, percent, denominator=100):
    require(bool(rows), "rank without rows")
    return sorted(rows)[(len(rows) * percent + denominator - 1) // denominator - 1]


def check_phase(rows, historical, slots, begin):
    totals, metrics, tail = [0, 0, 0], [[] for _ in range(6)], []
    clock = begin["clock_ns"]
    for id_, (native, old) in enumerate(zip(prev.ROW.iter_unpack(rows), prev.ROW.iter_unpack(historical),
                                          strict=True)):
        slot = slots[id_]
        get_id, part, index, owner, endpoint, generation, outcome, schedule, sdk, reply, done, size, value = native
        route = (slot["id"], slot["partitions"][0], slot["use_index"], slot["owner"], slot["endpoint"])
        require(native[:5] == route == old[:5], "lost, duplicated or rerouted GET")
        require(generation == begin["generations"][owner] == old[5], "row generation drift")
        require(outcome == old[6] == 1 and size == old[11] == 4096
                and value == old[12] == prev.VALUE_DIGEST, "SDK outcome or Value differs")
        require(schedule == clock and schedule <= sdk < reply <= done, "C1 scheduling discontinuity")
        clock = done
        totals[endpoint] += 1
        scheduled_duration, sdk_duration = reply - schedule, reply - sdk
        metrics[0].append(scheduled_duration)
        metrics[1].append(sdk_duration)
        if owner in (0, 1):
            metrics[2 + 2 * owner].append(scheduled_duration)
            metrics[3 + 2 * owner].append(sdk_duration)
        if sdk_duration >= 25_000_000:
            tail.append(id_)
    return totals, {"metrics": metrics, "long_ids": tail}, clock


def check_edge(before, after, prior, ordinal, totals, clock):
    require(before.keys() == after.keys() == {"generations", "counts", "clock_ns", "free"},
            "boundary fields")
    exact(before, prior, "inter-phase counter, generation or time continuity")
    exact(before["generations"], [100 + 3 * ordinal + i for i in range(3)], "wrong phase generation")
    exact(after["generations"], before["generations"], "phase generation drift")
    exact(after["counts"], [old + new for old, new in zip(before["counts"], totals, strict=True)],
          "phase counter drift")
    exact(after["clock_ns"], clock, "phase end clock")
    require(all(type(row["free"]) is int and row["free"] >= RESERVE for row in (before, after)),
            "phase-end reserve")


def controls(output):
    negative = read(output / "refusals.json")
    exact({k: negative[k] for k in ("missing_last_calibration_phase", "reserve_at_end",
          "generation_between_phases", "counter_between_phases", "effect_after_incomplete_aa",
          "aa", "issued_gets", "truncated_calibration_phases")}, {
              "missing_last_calibration_phase":"missing_phase", "reserve_at_end":"reserve",
              "generation_between_phases":"generation_discontinuity",
              "counter_between_phases":"counter_discontinuity", "effect_after_incomplete_aa":False,
              "aa":[4,3], "issued_gets":0, "truncated_calibration_phases":7,
          }, "negative control requirements")
    technical = negative["technical_before_measurement"]
    exact({k: technical[k] for k in ("first_failure", "attempts", "warmup_plan", "measurement_attempted",
                                   "measurement_stop", "measurement_issued")},
          {"first_failure":7,"attempts":8,"warmup_plan":271,"measurement_attempted":True,
           "measurement_stop":"previous_phase_failed","measurement_issued":0}, "native refusal")
    predecessor, _, _, fixed_slots = prev.source()
    raw = (output / "refusal.bin").read_bytes()
    require(len(raw) == 8 * prev.ROW.size, "missing native refused-prefix rows")
    clock = 0
    counts = [0,0,0]
    for index, row in enumerate(prev.ROW.iter_unpack(raw)):
        slot = fixed_slots[index]
        expected = (index,slot["partitions"][0],slot["use_index"],slot["owner"],slot["endpoint"])
        require(row[:5] == expected and row[5] == 100 + slot["owner"], "refused prefix coordinates")
        flags = (1,4096,prev.VALUE_DIGEST) if index < 7 else (2,0,bytes(32))
        require((row[6],row[11],row[12]) == flags, "missing native GET refusal")
        require(row[7] == clock and row[7] <= row[8] < row[9] <= row[10], "refused-prefix time")
        clock = row[10]
        counts[slot["endpoint"]] += 1
    exact(technical["sdk_counts"], counts, "fake SDK count for refusal")
    exact(technical["sdk_counts_after_attempted_transition"], counts, "SDK call after refusal")
    legacy = read(output / "legacy128.json")
    planner = predecessor.frozen_planner()
    placement, ports, _ = planner.reference_placement(planner.REFERENCE)
    slots, endpoints = planner.original_workload(placement, ports)
    plan, _ = planner.plan_for(placement, planner.keys_for(128), slots, endpoints, 128, 271)
    expect_value = sha256((75007).to_bytes(8, "big") + bytes(120)).hexdigest()
    exact(legacy, {"size":128, "rows":271, "native_plan_sha256":plan, "value_sha256":expect_value,
                   "issued_gets":0}, "legacy 128 B")
    return {"refusals": negative, "legacy": legacy}


def replay(root, reference=REFERENCE):
    output, _, exe, build = checked_manifest(root)
    _, roster, phases, slots = prev.source()
    index = 0
    warm = measurement = 0
    position_summaries, checks, pairs, details = [], [], {}, []
    aa = Counter()
    for position in roster:
        name, ordinal = position["position"], position["ordinal"]
        end = {"generations":[100 + 3 * ordinal + i for i in range(3)],"counts":[0,0,0],
               "clock_ns":0,"free":RESERVE}
        metrics = {arm:[[] for _ in range(6)] for arm in "AB"}
        for expected in phases[name]:
            phase = read(output / f"phase-{index:03}.json")
            filename = f"phase-{index:03}.bin"
            exact({key: phase[key] for key in ("schema","exe","build","position","ordinal","index","policy",
                  "part","label","count","plan","map","leader","value_sha256","payload_bytes",
                  "sdk","mode","limit","sensors","marked","file","observed","failure")}, {
                      "schema":MODEL,"exe":exe,"build":build,"position":name,"ordinal":ordinal,"index":index,
                      "policy":position["policy"],"part":expected["part"],"label":expected["label"],
                      "count":expected["get_count"],"plan":expected["plan_sha256"],"map":prev.MAP,
                      "leader":2,"value_sha256":prev.VALUE_DIGEST.hex(),"payload_bytes":4096,
                      "sdk":"offline_get","mode":"closed","limit":1,"sensors":"off","marked":False,
                      "file":filename,"observed":expected["get_count"],"failure":None
                  }, "native fixed phase manifest")
            contract = phase["contract"]
            exact([contract[k] for k in ("ordered_keys_sha256","ordered_endpoints_sha256","schedule_sha256")],
                  [expected[k] for k in ("keys_sha256","endpoints_sha256","schedule_sha256")],
                  "native plan / schedule / route digests")
            size = phase["count"] * prev.ROW.size
            with (output / filename).open("rb") as stream:
                body = stream.read(size + 1)
            require(len(body) == size, "native phase binary size")
            counterpart = old_phase(reference, index, expected, size)
            totals, rows, clock = check_phase(body, counterpart, slots, phase["before"])
            check_edge(phase["before"], phase["after"], end, ordinal, totals, clock)
            end = phase["after"]
            if expected["part"].endswith("-measurement"):
                measurement += phase["count"]
                for values, measured in zip(metrics[expected["label"]], rows["metrics"], strict=True):
                    values.extend(measured)
            else:
                warm += phase["count"]
            details.append({"phase":index,"rows":phase["count"],"time_ns":end["clock_ns"],
                            "sdk_counts":end["counts"],"sdk_ge25_ids":rows["long_ids"]})
            index += 1
        stage, policy = position["stage"], position["policy"]
        ranks = [] if stage == "cal" else [[rank(rows,99) for rows in metrics[arm]] for arm in "AB"]
        position_summaries.append({"position":name,"stage":stage,"ranks":ranks})
        if stage == "aa":
            require([len(rows) for rows in metrics["A"]] == [65536,65536,22020,22020,21768,21768],
                    "wrong A/A denominator")
            flags = [base > 0 and 20 * abs(new-base) <= base for base,new in zip(*ranks, strict=True)]
            require(all(flags), "native A/A admission")
            checks.extend(flags)
            aa[policy] += 1
        if stage == "pair":
            require(aa == {"B":4,"E":4}, "native comparisons before both A/A")
            pairs[position["round"],policy] = ranks
    exact([index,warm,measurement,len(checks),list(aa.values())],
          [208,100472,1581056,48,[4,4]], "native matrix")
    exact(read(output / "native.json"), {
        "schema":MODEL,"test_executable_sha256":exe,"build_sha256":build,"positions":position_summaries,
        "phases":208,"blocks":104,"warmup_rows":warm,"measurement_rows":measurement,"aa_pairs":[4,4],
        "issued_gets":0,"execution_authorized":False,"qualification":False,
    }, "native aggregate differs from primary data")
    contrast = [{"round":cycle,"arm":arm,"metric":metric,"b_ns":b,"e_ns":e,"delta_ns":e-b}
                for cycle in (1,2) for arm,left,right in zip("AB",pairs[cycle,"B"],pairs[cycle,"E"],strict=True)
                for metric,b,e in zip(prev.METRICS,left,right,strict=True)]
    old = read(reference / "result.json")
    exact([old["phases"],old["warmup_rows"],old["measurement_rows"],old["issued_gets"]],
          [index,warm,measurement,0], "comparison scope of the §180 controller")
    exact(old["aa_passes"], dict(aa), "native and §180 A/A admissions disagree")
    exact([(row["order"], row["arm"], row["metric"]) for row in old["contrasts"]],
          [(row["round"], row["arm"], row["metric"]) for row in contrast],
          "native and §180 contrast coordinates disagree")
    return {"phases":index,"positions":14,"blocks":104,"total_native_ids":warm+measurement,
            "warmup":warm,"measurement":measurement,"aa_checks":len(checks),"contrasts":contrast,
            "test_executable_sha256":exe,"build_receipt_sha256":build,"issued_gets":0,
            "comparison_180":{"primary_id_pairs":warm+measurement,"aa_pairs":dict(aa),
                              "contrast_coordinates":len(contrast),"timing_equality_required":False},
            "synthetic_times":True,"separate_native_measurement":False,"details":details,**controls(output)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(replay(args.input),sort_keys=True))
    except (OSError, EOFError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"outcome":"rejected","reason":str(error)}),file=sys.stderr)
        raise SystemExit(1)

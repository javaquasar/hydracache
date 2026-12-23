"""Reconcile available §156 attempts and compare the three registered observations."""

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from od7_verify_fixture import digest, file_bytes, integer, output_json, read_json, require
from od7_verify_h4 import manifest_sources
from od7_verify_h4_ax42 import (DIAGNOSTIC_LIMITS, READ_CLOCKS, compare_read_arms,
                                equivalence, nearest_rank, placement_result, read_samples,
                                verify_block_ledger, verify_shared_get_plan)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from summary_resources import aggregate_resources, block_resources
from verify_native import outcomes, spec_for


REGISTERED_ORDER = (
    ("linux", "calibration", "instrumented"),
    ("c1", "observation", "plain"),
    ("c1", "observation", "instrumented"),
    ("linux", "observation", "instrumented"),
    ("linux", "observation", "plain"),
    ("tokio", "observation", "plain"),
    ("tokio", "observation", "instrumented"),
)


def registration(path):
    source = path.read_bytes()
    protocol = read_json(source)
    require(protocol["schema_version"] == 1 and protocol["plan_id"] == "od7-156-stock-instrumentation-01" and
            protocol["stock_sockets"] is True and protocol["diagnostic_only"] is True and
            (protocol["seed"], protocol["partitions"], protocol["value_bytes"], protocol["target_ops_per_s"])
            == (75007, 271, 128, 1745.185762579507) and
            protocol["order"] == [list(row) for row in REGISTERED_ORDER],
            "wrong §156 protocol profile or registered order")
    attempts = {}
    for slot, (generator, stage, profile) in enumerate(REGISTERED_ORDER):
        name = f"h56-{slot}-{generator}-{profile}"
        spec = spec_for(name, generator, stage, profile)
        require(all(protocol[stage][key] == spec[key]
                    for key in ("order", "warmup_operations", "operations_per_block")),
                f"changed {stage} block profile")
        attempts[name] = {**spec, "slot": slot, "profile": profile, "generator": generator}
    return digest(source), attempts


def read_receipts(directory, spec):
    raw = file_bytes(directory, "attempt-receipt.json")
    receipt = read_json(raw)
    keys = ("attempt_id", "slot", "kind", "stage", "profile", "order", "arm_a", "arm_b",
            "operations_per_block", "warmup_operations")
    required = {key: spec[key] for key in keys}
    require({key: receipt["attempt"][key] for key in keys} == required,
            "launch receipt differs from the registered profile")
    data = directory / "archive" / "data"
    if not data.is_dir():
        return receipt, data, None
    require(file_bytes(data, "attempt-receipt.json") == raw, "exported launch receipt differs from the local receipt")
    seal = file_bytes(data, "export-receipt.json")
    transfer = read_json(seal)
    require((transfer["schema_version"], transfer["area"], transfer["key"], transfer.get("scope"))
            == (1, "attempts", spec["attempt_id"], receipt.get("scope")),
            "export receipt differs from the registered or launched attempt")
    transfer_path = directory / "archive" / "verified-transfer.json"
    if transfer_path.is_file():
        proof = read_json(transfer_path.read_bytes())
        require(proof["manifest_sha256"] == digest(seal) and proof["key"] == transfer["key"],
                "export seal differs from the checked transfer")
    listed = transfer["files"]
    require(digest(raw) == listed["attempt-receipt.json"]["sha256"] and
            len(raw) == listed["attempt-receipt.json"]["bytes"], "exported launch receipt fails its seal")
    return receipt, data, listed


def placement(plan):
    source = plan["placement"]
    members = [member["node_id"] for member in source["members"]]
    leader = members.index(source["leader"]["node_id"])
    followers = [slot for slot in range(3) if slot != leader]
    slots = dict(zip(("leader", "follower1", "follower2"), (leader, *followers)))
    role_of_slot = {slot: role for role, slot in slots.items()}
    return {
        "slots": slots, "members": members, "leader_term": source["leader"]["term"],
        "leader_epoch": source["leader"]["epoch"],
        "partition_roles": [role_of_slot[slot] for slot in source["primary"]],
        "partition_owner_slots": source["primary"],
        "request_partitions_by_id": [row["partitions"][0] for row in plan["slots"]],
        "key_plan_sha256": digest(json.dumps(plan["keys"], separators=(",", ":"), ensure_ascii=True).encode()),
    }


def role_samples(samples, topology):
    return {"all": samples["all"], **{
        role: samples[f"follower_slot_{topology['slots'][role]}"] for role in ("follower1", "follower2")
    }}


def p99(rows):
    return {role: {"confirmed": len(samples), **{
        clock: nearest_rank([getattr(value, clock) for value in samples], 99) for clock in READ_CLOCKS
    }} for role, samples in rows.items()}


def scope_effect(reference, observed):
    return {clock: {**equivalence(reference[clock], observed[clock]),
                    "reference_confirmed": reference["confirmed"], "observed_confirmed": observed["confirmed"]}
            for clock in READ_CLOCKS}


def exact_comparison(reference, observed):
    return {scope: scope_effect(reference[scope], observed[scope])
            for scope in ("all", "follower1", "follower2")}


def within_gate(metrics):
    return all(metric["outcome"] == "within_5_percent" for scope in metrics.values() for metric in scope.values())


def block_outcome(raw, spec, plan, topology):
    idx = raw["index"]
    arm = spec["order"][idx]
    require(raw["schema_version"] == 1 and raw["arm"] == arm and raw["generator"] == spec["generator"] and
            raw["marked"] is (arm == "B"), f"block {idx}: wrong registered block identity")
    findings, _, _ = placement_result(raw, plan, f"block {idx}")
    report = {"index": idx, "arm": arm, "native_passed": raw["passed"],
              "findings": [*findings], "phases": {}, "resources": {}, "p99_ns": None}
    if raw["issue"] is not None:
        report["findings"].append(raw["issue"])
    samples = None
    role_of_slot = {slot: role for role, slot in topology["slots"].items()}
    for name, count in (("warmup", spec["warmup_operations"]), ("measurement", spec["operations_per_block"])):
        phase = raw[name]
        result, confirmed = outcomes(phase, count, f"block {idx}/{name}")
        report["phases"][name] = result
        if phase is None:
            continue
        registered = {**plan, "slots": plan["slots"][:count]}
        verify_block_ledger(phase, spec["generator"], count, f"block {idx}/{name}", registered)
        partitions = Counter(plan["slots"][row["id"]]["partitions"][0] for row in confirmed)
        result["confirmed_by_partition"] = dict(sorted(partitions.items()))
        result["confirmed_by_owner_role"] = dict(Counter(role_of_slot[row["owner_slot"]] for row in confirmed))
        if name == "measurement":
            samples = read_samples(confirmed, plan["placement"])
            report["p99_ns"] = p99(role_samples(samples, topology))
    return report, samples


def inspect_attempt(directory, spec, summary):
    receipt, data, listed = read_receipts(directory, spec)
    summary["launch"] = {key: receipt.get(key) for key in (
        "status", "exit_code", "stop_reason", "started_utc", "finished_utc", "netns_inode",
        "registration_sha256", "build_receipt_sha256", "host_qdisc_unchanged", "scope",
    )}
    launch_valid = (receipt["status"] == "completed" and receipt["exit_code"] == 0 and
                    receipt["host_qdisc_unchanged"] is True and receipt["placement_before"] is True and
                    receipt["placement_after"] is True)
    if not launch_valid:
        summary["findings"].append("launch did not complete with stable placement and host qdisc")
    if listed is None:
        summary["findings"].append("missing verified data export")
        return
    verify_file = directory / "outcome.json"
    if verify_file.is_file():
        outcome = read_json(verify_file.read_bytes())
        require(outcome["attempt_id"] == spec["attempt_id"], "analysis outcome belongs to a different attempt")
        summary["launcher_outcome"] = outcome["status"]
        if "tcp" in outcome:
            summary["tcp_capture"] = {key: outcome["tcp"].get(key) for key in (
                "valid", "rows", "captured", "dropped", "unparsed", "clock_rejected", "clock_ordered",
                "maximum_bridge_width_ns", "failure",
            )}
        if outcome["status"] != "observed":
            summary["findings"].append(outcome.get("error", "launcher did not accept the observation"))
    evidence = data / "evidence"
    get, files, manifest = manifest_sources(evidence, listed["evidence/manifest.json"]["sha256"])
    summary["native_manifest_sha256"] = manifest
    count = spec["operations_per_block"]
    verdict = get("verdict.json")
    planned, attempted = verdict["planned_blocks"], verdict["attempted_blocks"]
    require(integer(attempted) and planned == len(spec["order"]) and attempted <= planned and
            (verdict["kind"], verdict["stage"]) == (spec["kind"], spec["stage"]),
            "native verdict differs from the registered profile")
    require(all((f"block-{index:03}.json" in files) == (index < attempted) for index in range(planned)),
            "measured block roster differs from the native verdict")
    if verdict["passed"] is not True:
        summary["findings"].append(verdict["error"] or "native fixture stopped")
    summary["ledger_complete"] = False
    summary["attempted_blocks"] = attempted
    if "plan.json" not in files:
        require(attempted == 0, "native result omits the plan for attempted blocks")
        summary["findings"].append("native plan unavailable")
        return
    plan, proof = verify_shared_get_plan(get("plan.json", raw=True), count)
    run = get("run.json")
    require(all(run[key] == spec[key] for key in (
        "kind", "stage", "order", "arm_a", "arm_b", "operations_per_block", "warmup_operations"
    )) and run["network_kind"] == "private_netns", "run is outside the registered fixture profile")
    topology = placement(plan)
    summary["topology"] = topology
    summary["plan_sha256"] = proof["sha256"]
    summary["process_roster"] = run["processes"]
    scopes = ("all", *(f"follower_slot_{topology['slots'][role]}" for role in ("follower1", "follower2")))
    arms = {arm: {scope: [] for scope in scopes} for arm in "AB"}
    diag = data / "diag" if spec["profile"] == "instrumented" else None
    require(diag is not None or not any(name.startswith("diag/") for name in listed),
            "plain export carries instrumented diagnostics")
    for index in range(attempted):
        raw = get(f"block-{index:03}.json")
        require(raw["index"] == index and raw["plan_sha256"] == proof["sha256"],
                f"block {index}: reordered block or changed GET plan")
        report, samples = block_outcome(raw, spec, plan, topology)
        try:
            report["resources"] = block_resources(raw, run, diag, listed)
        except (KeyError, OSError, TypeError, ValueError) as error:
            summary["findings"].append(f"block {index}: {error}")
        if samples is not None:
            for scope, rows in samples.items():
                arms[report["arm"]][scope].extend(rows)
        summary["blocks"].append(report)
    summary["arms"] = {arm: {"p99_ns": p99(role_samples(arms[arm], topology)),
                            "resources": aggregate_resources(summary["blocks"], arm, spec["order"])}
                       for arm in "AB"}
    for arm, result in summary["arms"].items():
        phases = [row["phases"]["measurement"] for row in summary["blocks"] if row["arm"] == arm]
        result["measured_confirmed"] = sum(row["confirmed"] for row in phases)
        result["measured_failed"] = sum(row["failed"] for row in phases)
        result["measured_unissued"] = count * spec["order"].count(arm) - sum(row["released"] for row in phases)
    summary["ledger_complete"] = attempted == planned and all(
        block["native_passed"] is True and not block["findings"] and
        all(block["phases"][name]["confirmed"] == spec[field] for name, field in (
            ("warmup", "warmup_operations"), ("measurement", "operations_per_block")
        )) for block in summary["blocks"]
    )
    path = directory / "analysis.json"
    if not path.is_file():
        summary["findings"].append("missing independent native analysis")
        return
    report_bytes = path.read_bytes()
    report = read_json(report_bytes)
    summary["analysis_sha256"] = digest(report_bytes)
    require((report["attempt"], report["profile"], report["generator"], report["stage"], report["manifest_sha256"])
            == (spec["attempt_id"], spec["profile"], spec["generator"], spec["stage"], manifest),
            "independent analysis differs from the registered native data")
    if report["native_integrity"] != "verified" or report["fixture_integrity"] != "verified":
        summary["findings"].append("independent native analysis did not verify the attempt")
    if summary["ledger_complete"] and report["six_p99"] is not None:
        independent = compare_read_arms(arms["A"], arms["B"], DIAGNOSTIC_LIMITS)
        require(independent["p99"] == report["six_p99"]["p99"],
                "recomputed six p99 differ from the original native analysis")
        summary["grid_thread_attestation"] = report["native_details"]["grid_thread_attestation"]
        for block, original in zip(summary["blocks"], report["native_details"]["blocks"], strict=True):
            require(block["index"] == original["block"], "independent CPU block sequence differs")
            block["native_grid_cpu"] = {
                name: original[name].get("grid_tid_cpu") for name in ("warmup", "measurement")
            }
        summary["p99_reconciled"] = True
    else:
        summary["findings"].append("complete six p99 unavailable")
    if (launch_valid and summary["ledger_complete"] and summary["p99_reconciled"] and
            report["native_integrity"] == "verified"):
        summary["native_status"] = "verified"
        summary["native_b_vs_a"] = exact_comparison(summary["arms"]["A"]["p99_ns"],
                                                     summary["arms"]["B"]["p99_ns"])
        summary["native_inside_5_percent_on_all_six"] = within_gate(summary["native_b_vs_a"])
        if not summary["findings"]:
            summary["status"] = "verified"
            summary["b_vs_a"] = summary["native_b_vs_a"]
            summary["inside_5_percent_on_all_six"] = summary["native_inside_5_percent_on_all_six"]


def attempt_report(directory, spec):
    summary = {"attempt": spec["attempt_id"], "generator": spec["generator"], "profile": spec["profile"],
               "source": str(directory), "status": "incomplete", "native_status": "incomplete", "ledger_complete": False,
               "p99_reconciled": False, "findings": [], "blocks": [], "b_vs_a": None,
               "inside_5_percent_on_all_six": None, "native_b_vs_a": None,
               "native_inside_5_percent_on_all_six": None}
    try:
        inspect_attempt(directory, spec, summary)
    except (IndexError, KeyError, OSError, TypeError, ValueError) as error:
        summary["status"] = "incomplete"
        summary["findings"].append(str(error))
    return summary


def placement_change(plain, instrumented):
    roles = plain["slots"]
    count = Counter(zip(plain["partition_roles"], instrumented["partition_roles"]))
    scope_slots = {scope: [roles[scope], instrumented["slots"][scope]] for scope in roles}
    order_equal = plain["request_partitions_by_id"] == instrumented["request_partitions_by_id"]
    return {
        "same_physical_slot_by_role": {scope: a == b for scope, (a, b) in scope_slots.items()},
        "plain_then_instrumented_slots_by_role": scope_slots,
        "plain_then_instrumented_leader_term": [plain["leader_term"], instrumented["leader_term"]],
        "plain_then_instrumented_leader_epoch": [plain["leader_epoch"], instrumented["leader_epoch"]],
        "same_key_plan": plain["key_plan_sha256"] == instrumented["key_plan_sha256"],
        "same_partition_order_by_id": order_equal,
        "changed_physical_owner_partitions": sum(a != b for a, b in zip(
            plain["partition_owner_slots"], instrumented["partition_owner_slots"])),
        "role_transitions_by_partition": {f"{a}->{b}": n for (a, b), n in sorted(count.items())},
        "role_transitions_by_planned_id": dict(sorted(Counter(
            f"{plain['partition_roles'][part]}->{instrumented['partition_roles'][part]}"
            for part in plain["request_partitions_by_id"]
        ).items())) if order_equal else None,
    }


def compare_variants(plain, instrumented):
    if plain is None or instrumented is None:
        return {"status": "missing_attempt", "effects": None}
    result = {"status": "incomplete", "effects": None,
              "plain_attempt": plain["attempt"], "instrumented_attempt": instrumented["attempt"]}
    if "topology" in plain and "topology" in instrumented:
        result["placement"] = placement_change(plain["topology"], instrumented["topology"])
    if plain["native_status"] != "verified" or instrumented["native_status"] != "verified":
        return result
    keys = ("scope", "build_receipt_sha256", "registration_sha256")
    if not all(plain["launch"][key] and plain["launch"][key] == instrumented["launch"][key] for key in keys):
        result["status"] = "different_build_or_execution_scope"
        return result
    if not result["placement"]["same_key_plan"] or not result["placement"]["same_partition_order_by_id"]:
        result["status"] = "different_key_or_partition_plan"
        return result
    result["status"] = ("descriptive" if plain["status"] == instrumented["status"] == "verified"
                        else "native_only")
    result["restart_confounded"] = True
    result["scope"] = {"follower_matching": "ordinal among ascending physical follower slots within each launch",
                       "A": "H5 metadata and diagnostic fixture overhead across independent launches",
                       "B": "H5 metadata, H6 and diagnostic fixture overhead across independent launches"}
    result["effects"] = {arm: exact_comparison(plain["arms"][arm]["p99_ns"],
                                               instrumented["arms"][arm]["p99_ns"]) for arm in "AB"}
    a_slots, b_slots = ({slot: role for role, slot in variant["topology"]["slots"].items() if role != "leader"}
                        for variant in (plain, instrumented))
    result["same_physical_follower_effects"] = {
        slot: {"plain_role": a_slots[slot], "instrumented_role": b_slots[slot],
               "arms": {
                   arm: scope_effect(plain["arms"][arm]["p99_ns"][a_slots[slot]],
                                     instrumented["arms"][arm]["p99_ns"][b_slots[slot]])
                   for arm in "AB"
               }}
        for slot in sorted(a_slots.keys() & b_slots.keys())
    }
    return result


def summarize(directories, protocol):
    protocol_sha, spec = registration(protocol)
    supplied = {}
    for directory in directories:
        name = directory.name
        require(name in spec and name not in supplied, f"unregistered or duplicate attempt directory: {name}")
        supplied[name] = directory
    attempts = {name: attempt_report(supplied[name], item) for name, item in spec.items() if name in supplied}
    required = {name: item for name, item in spec.items() if item["stage"] == "observation"}
    comparisons = {
        generator: compare_variants(*(
            next((attempts.get(name) for name, item in required.items()
                  if (item["generator"], item["profile"]) == (generator, profile)), None)
            for profile in ("plain", "instrumented")
        )) for generator in ("c1", "linux", "tokio")
    }
    launches = [attempts[name]["launch"] for name in required if name in attempts and "launch" in attempts[name]]
    bindings = {key: sorted({row[key] for row in launches if row[key] is not None})
                for key in ("scope", "build_receipt_sha256", "registration_sha256")}
    sequence = None
    if launches and all(item["started_utc"] and item["finished_utc"] for item in launches):
        periods = [(datetime.fromisoformat(item["started_utc"]), datetime.fromisoformat(item["finished_utc"]))
                   for item in launches]
        sequence = (all(start <= finish for start, finish in periods) and
                    all(a[1] <= b[0] for a, b in zip(periods, periods[1:])))
    common_execution = (len(launches) == len(required) and sequence is True and
                        all(len(values) == 1 for values in bindings.values()))
    comparison_status = {compare["status"] for compare in comparisons.values()}
    status = "partial"
    if common_execution and comparison_status == {"descriptive"}:
        status = "all_six_observations_verified"
    elif common_execution and comparison_status <= {"descriptive", "native_only"}:
        status = "all_six_native_verified_with_observation_gaps"
    return {"schema_version": 1, "protocol_sha256": protocol_sha, "qualification": False,
            "downstream_admitted": False, "attempts": attempts, "variant_comparisons": comparisons,
            "execution_bindings": bindings, "observed_launches_in_registered_order": sequence,
            "missing_observations": [name for name in required if name not in supplied],
            "incomplete_observations": [name for name in required if name in attempts and
                                        attempts[name]["status"] != "verified"],
            "status": status}


def compact_report(report):
    attempts = {}
    for name, attempt in report["attempts"].items():
        row = {key: attempt.get(key) for key in ("status", "native_status", "findings", "generator", "profile",
                                                "native_manifest_sha256", "attempted_blocks", "ledger_complete",
                                                "launcher_outcome", "tcp_capture", "p99_reconciled",
                                                "inside_5_percent_on_all_six", "b_vs_a",
                                                "native_inside_5_percent_on_all_six", "native_b_vs_a")}
        row["physical_slots_by_role"] = attempt.get("topology", {}).get("slots")
        row["arms"] = {
            arm: {key: values[key] for key in ("measured_confirmed", "measured_failed", "measured_unissued")}
            for arm, values in attempt.get("arms", {}).items()
        }
        row["blocks"] = [
            {"index": block["index"], "arm": block["arm"], "native_passed": block["native_passed"],
             "measurement_confirmed": block["phases"]["measurement"]["confirmed"],
             "measurement_peer_refusals": block["phases"]["measurement"]["peer_refusals"],
             "p99_ns": block["p99_ns"]} for block in attempt["blocks"]
        ]
        attempts[name] = row
    return {**report, "attempts": attempts}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compact", type=Path)
    parser.add_argument("attempts", type=Path, nargs="+")
    args = parser.parse_args(argv)
    try:
        require(args.compact is None or args.compact.resolve() != args.output.resolve(),
                "full and compact reports require distinct files")
        report = summarize(args.attempts, args.protocol)
        output_json(args.output, report)
        if args.compact is not None:
            output_json(args.compact, compact_report(report))
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

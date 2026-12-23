"""Verify the registered §156 native GET diagnostic and fixture sidecars."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from od7_verify_fixture import file_bytes, integer, output_json, read_json, require
from od7_verify_h4 import manifest_sources
from od7_verify_h4_ax42 import (DIAGNOSTIC_LIMITS, READ_CLOCKS, compare_read_arms,
                                nearest_rank, operation_issue, read_samples, read_scopes,
                                verify_pair)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_sidecars import verify_marker_seal, verify_window


def spec_for(attempt, generator, stage, profile):
    require(stage != "calibration" or (generator, profile) == ("linux", "instrumented"),
            "§156 calibration is registered for instrumented Linux only")
    calibration = stage == "calibration"
    return {
        "attempt_id": attempt, "kind": "owner_get", "stage": stage,
        "order": "ABBA" if calibration else "ABBABAAB",
        "operations_per_block": 1_024 if calibration else 12_288,
        "warmup_operations": 271 if calibration else 1_024,
        "arm_a": {"generator": generator, "marked": False},
        "arm_b": {"generator": generator, "marked": True},
        "requires_gates": [],
    }


def outcomes(phase, count, label):
    result = {"planned": count, "released": 0, "issued": 0, "reaped": 0, "confirmed": 0,
              "failed": 0, "unissued": count, "peer_refusals": {}, "other_issues": {}, "failed_ids": []}
    if phase is None:
        return result, []
    rows = phase["phase"]["attempts"]
    require(all(integer(row["id"]) for row in rows) and
            [row["id"] for row in rows] == list(range(len(rows))) and len(rows) <= count,
            f"{label}: duplicate, missing, or out-of-order attempt ID")
    require([row["id"] for row in phase["releases"]] == list(range(len(rows))),
            f"{label}: release IDs differ from attempts")
    admitted = {row["id"] for row in rows if row["permit_ns"] is not None}
    reaped = [row["id"] for row in phase["reaps"]]
    require(set(reaped) == admitted and len(reaped) == len(admitted),
            f"{label}: reaped IDs differ from admissions")
    good, refusals, other = [], Counter(), Counter()
    for row in rows:
        issue = operation_issue(row, f"{label}/ID {row['id']}")
        if issue is None:
            require(row["id"] in admitted, f"{label}: completion without admission")
            good.append(row)
        elif issue.get("peer_refused") is True and issue.get("mutation_outcome_unproven") is False:
            refusals[issue["code"]] += 1
            result["failed_ids"].append({"id": row["id"], "classified_peer_refusal": True, **issue})
        else:
            other[issue.get("code", issue["kind"])] += 1
            result["failed_ids"].append({"id": row["id"], "classified_peer_refusal": False, **issue})
    result.update(released=len(rows), issued=len(admitted), reaped=len(reaped), confirmed=len(good),
                  failed=len(rows) - len(good), unissued=count - len(rows),
                  peer_refusals=dict(refusals), other_issues=dict(other))
    return result, good


def location_rows(phase, plan, index, arm, count, marks=None):
    """Keep actual poll neighbors independent of planned neighbors."""
    transport = phase["transport"]
    require(transport is not None, "a marked phase lacks transport evidence")
    by_id = {}
    actual = defaultdict(lambda: defaultdict(list))
    planned = defaultdict(list)
    contexts = {}
    if marks is not None:
        for row in marks["rows"]:
            if row["event"] == "h2_get_read_index_context":
                generation, correlation, context = row["fields"]
                key = row["slot"], int(generation), int(correlation)
                require(key not in contexts, "duplicate poll ReadIndex binding")
                contexts[key] = context
    for slot in plan["slots"][:count]:
        planned[slot["owner"]].append(slot["id"])
    for row in transport["rows"]:
        identifier, generation = row["id"], row["generation"]
        require(integer(identifier) and 0 <= identifier < count and identifier not in by_id,
                "duplicate or invalid poll ID")
        require(generation == 75001 + plan["slots"][identifier]["owner"], "wrong poll generation")
        by_id[identifier] = row
        poll = row["grpc_request_stream_poll_ns"]
        if poll is not None:
            require(integer(poll), "invalid poll timestamp")
            actual[generation][poll].append(identifier)
    neighbors = {}
    for groups in actual.values():
        stamps = sorted(groups)
        for i, current in enumerate(stamps):
            adjacent = (stamps[i - 1] if i else None, stamps[i + 1] if i + 1 < len(stamps) else None)
            for identifier in groups[current]:
                neighbors[identifier] = {
                    "same_timestamp_ids": [other for other in groups[current] if other != identifier],
                    **{direction: (None if stamp is None else
                                   {"ids": groups[stamp], "gap_ns": abs(current - stamp)})
                       for direction, stamp in zip(("previous", "next"), adjacent)},
                }
    for ids in planned.values():
        for i, identifier in enumerate(ids):
            slot = plan["slots"][identifier]
            row = by_id.get(identifier)
            generation = 75001 + slot["owner"]
            correlation = row["correlation"] if row is not None else None
            yield {
                "block": index, "arm": arm, "id": identifier, "partition": slot["partitions"][0],
                "owner_slot": slot["owner"], "generation": generation, "correlation": correlation,
                "read_index_context": contexts.get((slot["owner"], generation, correlation)),
                "h4_close_epoch": marks["epoch"] if marks is not None else None,
                "poll_ns": row["grpc_request_stream_poll_ns"] if row is not None else None,
                "planned_previous_gap_ids": identifier - ids[i - 1] if i else None,
                "planned_next_gap_ids": ids[i + 1] - identifier if i + 1 < len(ids) else None,
                "actual": neighbors.get(identifier),
            }


def replay(directory, anchor, spec, profile, diag, poll_ledger):
    require((diag is not None) == (profile == "instrumented"),
            "sidecars are required for an instrumented attempt")
    get, files, manifest_sha = manifest_sources(directory, anchor)
    verdict = get("verdict.json")
    require(verdict["schema_version"] == 1 and verdict["kind"] == spec["kind"] and
            verdict["stage"] == spec["stage"] and verdict["planned_blocks"] == len(spec["order"]) and
            integer(verdict["attempted_blocks"]) and verdict["attempted_blocks"] <= len(spec["order"]) and
            type(verdict["passed"]) is bool, "invalid native verdict")
    complete = verdict["passed"] is True
    native = None
    if "run.json" in files:
        native = verify_pair(directory, spec, anchor)
    else:
        require(not complete and verdict["attempted_blocks"] == 0 and verdict["error"] and
                not any(name.startswith("block-") for name in files), "invalid pre-run fixture stop")
        for name in files:
            get(name)
    run = get("run.json") if "run.json" in files else None
    plan = get("plan.json") if "plan.json" in files else None
    scopes = read_scopes(plan["placement"]) if plan is not None else {}
    arms = {arm: {scope: [] for scope in ("all", *scopes.values())} for arm in "AB"}
    blocks, gates, identity, sidecar_errors = [], [], None, []
    for index, arm in enumerate(spec["order"]):
        block = get(f"block-{index:03}.json") if index < verdict["attempted_blocks"] else None
        if block is not None:
            marked = block["marked"]
            boundary = block["server_marks"] if marked else (block["server_off"] or {}).get("Ok")
            receipt = None if boundary is None else {key: boundary[key] for key in ("epoch", "receipts")}
            gates.append((marked, receipt))
        row = {"index": index, "arm": arm, "attempted": block is not None, "phases": {}}
        for name, count in (("warmup", spec["warmup_operations"]),
                            ("measurement", spec["operations_per_block"])):
            phase = block[name] if block is not None else None
            label = f"{spec['attempt_id']}/{index}/{name}"
            row["phases"][name], good = outcomes(phase, count, label)
            if phase is None:
                continue
            marked = name == "measurement" and arm == "B"
            if diag is not None:
                filename = f"window-{index:03}-{name}.json"
                try:
                    proof = verify_window(read_json(file_bytes(diag, filename)), phase, index, name,
                                          marked, run)
                    require(identity is None or proof["clock_identity"] == identity, "phase clock identity changed")
                    identity = proof["clock_identity"]
                    row["phases"][name]["resources"] = proof["cpu"]
                except (KeyError, OSError, TypeError, ValueError) as error:
                    sidecar_errors.append({"file": filename, "issue": str(error)})
            if name == "measurement":
                for scope, samples in read_samples(good, plan["placement"]).items():
                    arms[arm][scope].extend(samples)
                if marked and poll_ledger is not None:
                    for event in location_rows(phase, plan, index, arm, count, block["server_marks"]):
                        poll_ledger.write(json.dumps({"attempt": spec["attempt_id"], **event},
                                                     sort_keys=True) + "\n")
        blocks.append(row)
    marker_seal, ports = None, None
    if diag is not None:
        try:
            marker_seal = verify_marker_seal(diag, gates, complete)
        except (IndexError, KeyError, OSError, TypeError, ValueError) as error:
            sidecar_errors.append({"file": "h4-native-seal.json", "issue": str(error)})
        try:
            ports = read_json(file_bytes(diag, "ports.json"))
            require(set(ports) == {"member", "public"} and all(
                len(ports[key]) == 3 and all(integer(port) and 0 < port <= 65535 for port in ports[key])
                for key in ("member", "public")
            ) and len(set(ports["member"] + ports["public"])) == 6, "invalid pre-TLS port roster")
            if native is not None and native.get("network") is not None:
                require(ports["member"] == native["network"]["member_ports"],
                        "registered member ports differ from private netem")
        except (KeyError, OSError, TypeError, ValueError) as error:
            sidecar_errors.append({"file": "ports.json", "issue": str(error)})
    six = (compare_read_arms(arms["A"], arms["B"], DIAGNOSTIC_LIMITS) if complete else None)
    partial = None if complete else {
        arm: {scope: {clock: nearest_rank([getattr(row, clock) for row in rows], 99)
                      for clock in READ_CLOCKS} for scope, rows in samples.items()}
        for arm, samples in arms.items()
    }
    return {
        "schema_version": 1, "attempt": spec["attempt_id"], "stage": spec["stage"],
        "generator": spec["arm_a"]["generator"], "profile": profile, "manifest_sha256": manifest_sha,
        "native_integrity": "verified" if complete else "technical_stop", "native_error": verdict["error"],
        "qualification": False, "downstream_admitted": False, "clock_identity": identity,
        "contrasts": ("incremental H4 and H6; transport metadata and TCP timing active in both arms"
                      if profile == "instrumented" else "native H4 markers only"),
        "native_details": native, "marker_seal": marker_seal, "blocks": blocks, "six_p99": six,
        "ports": ports, "sidecar_errors": sidecar_errors,
        "fixture_integrity": ("technical_stop" if not complete or sidecar_errors else "verified"),
        "partial_confirmed_p99_ns": partial,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", required=True, type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--attempt", required=True)
    parser.add_argument("--stage", required=True, choices=("calibration", "observation"))
    parser.add_argument("--generator", required=True, choices=("c1", "linux", "tokio"))
    parser.add_argument("--profile", required=True, choices=("instrumented", "plain"))
    parser.add_argument("--diag", type=Path)
    parser.add_argument("--poll-ledger", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        spec = spec_for(args.attempt, args.generator, args.stage, args.profile)
        if args.poll_ledger is None:
            report = replay(args.native, args.manifest_sha256, spec, args.profile, args.diag, None)
        else:
            with args.poll_ledger.open("x", encoding="utf-8", newline="\n") as ledger:
                report = replay(args.native, args.manifest_sha256, spec, args.profile, args.diag, ledger)
        output_json(args.output, report)
    except (ValueError, KeyError, OSError, TypeError) as error:
        parser.exit(2, f"{error}\n")
    return 2 if report["native_integrity"] == "verified" and report["sidecar_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

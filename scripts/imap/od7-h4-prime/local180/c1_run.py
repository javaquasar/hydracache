"""Generate §180 C1 evidence from a deterministic executor that performs zero real GETs."""

import argparse
from collections import Counter
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sys

import c1_contract as contract


FAULTS = ("between-phases", "request-refusal", "aa", "forecast", "forecast-free", "reserve")


def scenario_latency(position, phase, row_id, owner, fault):
    base = 900_000 if position["policy"] == "B" else 720_000
    duration = base + 15_000 * owner + 100 * (row_id % 77)
    if row_id in (17, 893) and position["policy"] == "B":
        duration += 40_000_000 if row_id == 17 else 25_000_000
    sdk_offset = 100_000
    if fault == "aa" and position["ordinal"] == 2 and phase["label"] == "B" and owner == 1:
        sdk_offset = 5_000
    return duration, sdk_offset


def cpu_evidence(begin, last_reply, done):
    # Monotone model counters. They are never represented as host /proc measurements.
    return {"tick_ns": 10_000_000, "source": "synthetic",
            "processes": {role: [[time, (time * weight) // 10_000_000] for time in
                                 (begin, last_reply, done)] for role, weight in
                          zip(("generator", "F0", "F1", "L2"), (2, 3, 5, 7), strict=True)}}


def export_phase(output, number, phase, position, slots, begin, seal, previous, fault, reserve):
    name = contract.phase_file(number, "bin.gz")
    path = output / name
    raw = bytearray()
    duration_by_role = {role: [] for role in contract.ROLES}
    sdk_by_role = {role: [] for role in contract.ROLES}
    clock = begin
    for slot in slots[:phase["get_count"]]:
        owner, row_id = slot["owner"], slot["id"]
        duration, sdk_offset = scenario_latency(position, phase, row_id, owner, fault)
        scheduled, sdk, reply = clock, clock + sdk_offset, clock + duration
        done = reply + 8_000
        grows = (fault == "forecast" and position["ordinal"] == 1
                 and phase["part"] == "block-003-measurement" and row_id == phase["get_count"] - 1)
        if grows:
            done += 1_000_000_000
        refused = fault == "request-refusal" and number == 1 and row_id == 7
        raw += contract.ROW.pack(row_id, slot["partitions"][0], slot["use_index"], owner,
                                 slot["endpoint"], contract.generation(position, owner),
                                 contract.REFUSED if refused else contract.CONFIRMED,
                                 scheduled, sdk, reply, done, 0 if refused else len(contract.VALUE),
                                 bytes(32) if refused else contract.VALUE_DIGEST)
        clock = done
        if refused:
            break
        duration_by_role[contract.ROLES[owner]].append(duration)
        sdk_by_role[contract.ROLES[owner]].append(reply - sdk)
    # gzip.compress with mtime=0 keeps a deterministic compressed stream on this runtime.
    packed = gzip.compress(raw, compresslevel=3, mtime=0)
    contract.validate_reserve(reserve, len(packed))
    with path.open("xb") as file:
        file.write(packed)
    count = len(raw) // contract.ROW.size
    snapshot = contract.placement(position)
    model_resources = None
    if position["stage"] == "cal":
        model_resources = {"temp": contract.MIB, "persistent": 2 * contract.MIB,
                           "free": 384 * contract.MIB, "mem": 1536 * contract.MIB}
        if fault == "forecast-free" and position["ordinal"] == 1 and phase["part"] == "block-003-measurement":
            model_resources["free"] -= 1
    receipt = {
        "schema": contract.SCHEMA, "registration_sha256": seal, "previous_receipt_sha256": previous,
        "index": number, "phase_contract": phase, "sdk": contract.SDK_MODEL,
        "value_sha256": contract.VALUE_DIGEST.hex(), "payload_bytes": 4096,
        "limit": 1, "marked": False, "sensors": "off", "planned": phase["get_count"],
        "placement": {"before": snapshot, "after": snapshot},
        "started_ns": begin, "last_reply_ns": reply, "ended_ns": done, "drain_ns": done - reply,
        "rows": count, "confirmed": count - int(refused), "refusals": int(refused),
        "unissued": phase["get_count"] - count, "raw_sha256": sha256(raw).hexdigest(),
        "compressed_sha256": sha256(packed).hexdigest(), "raw_bytes": len(raw), "bytes": len(packed),
        "row_file": name, "reserve": reserve, "cpu": cpu_evidence(begin, reply, done),
        "model_resources": model_resources,
    }
    doc = output / contract.phase_file(number, "json")
    contract.write(doc, receipt)
    contract.validate_reserve(reserve, len(packed) + doc.stat().st_size)
    return receipt, contract.sha(doc), duration_by_role, sdk_by_role


def collapse(samples):
    values = {}
    for label, totals in samples.items():
        primary, sdk = totals
        for by_role, scale in ((primary, "schedule"), (sdk, "sdk")):
            by_role["all"] = [value for role in contract.ROLES for value in by_role[role]]
            for role in ("all", "F0", "F1"):
                observations = sorted(by_role[role])
                values[label, f"{role}/{scale}"] = observations[(99 * len(observations) + 99) // 100 - 1]
    return values


def calibration(position, receipts):
    resources = [row["model_resources"] for row in receipts]
    for row in resources:
        contract.require(type(row) is dict and row.keys() == {"temp", "persistent", "free", "mem"}
                         and all(type(value) is int and value > 0 for value in row.values()),
                         "calibration resources")
    return {
        "position": position["position"], "payload_bytes": 4096, "map": contract.MAP, "passed": True,
        "raw": sum(r["raw_bytes"] for r in receipts),
        "temp": max(row["temp"] for row in resources),
        "persistent": max(row["persistent"] for row in resources),
        "free": min(row["free"] for row in resources),
        "mem": min(row["mem"] for row in resources),
        "elapsed_ns": receipts[-1]["ended_ns"], "drain_ns": max(r["drain_ns"] for r in receipts),
    }


def export_stop(output, number, position, phase, previous, clock, seal, reason, storage):
    evidence = {
        "schema": contract.SCHEMA, "kind": reason, "index": number,
        "position": position["position"], "part": phase["part"], "clock_ns": clock,
        "registration_sha256": seal, "previous_receipt_sha256": previous,
        "placement": contract.placement(position),
    }
    if storage is not None:
        evidence["storage"] = storage
    contract.write(output / "stop.json", evidence)


def run(output, settings, fault=None):
    registered = contract.registration(settings)
    prior, positions, phase_map, slots = contract.source()
    output.mkdir()
    registration_path = output / "registration.json"
    contract.write(registration_path, registered)
    seal = contract.sha(registration_path)
    count = 0
    aa_passes, states, blocked, comparison = Counter(), {}, set(), {}
    controls, aa_rows = [], []
    warmup_count = measured_count = refused_count = 0
    reason = prediction = previous = None
    for position in positions:
        name, policy, stage = (position[key] for key in ("position", "policy", "stage"))
        states[name] = "unissued"
        if (reason is not None or (stage == "aa" and policy in blocked)
                or (stage == "pair" and (aa_passes["B"] != 4 or aa_passes["E"] != 4))):
            continue
        clock, receipts = 0, []
        samples = {label: [{role: [] for role in contract.ROLES} for _ in range(2)] for label in "AB"}
        for phase in phase_map[name]:
            actual = contract.storage_snapshot(output)
            injected = fault == "reserve" and count == 1 and contract.reserve_admits(actual)
            evaluated = dict(actual, free_before=contract.FLOOR) if injected else actual
            if not contract.reserve_admits(evaluated):
                storage = {"actual": actual, "evaluated": evaluated, "synthetic": injected}
                reason, states[name] = "reserve", "technical_stop"
                export_stop(output, count, position, phase, previous, clock, seal, reason, storage)
                break
            if fault == "between-phases" and count == 1:
                reason, states[name] = "between-phases", "technical_stop"
                export_stop(output, count, position, phase, previous, clock, seal, reason, None)
                break
            row, previous, primary, sdk = export_phase(
                output, count, phase, position, slots, clock, seal, previous, fault, evaluated)
            receipts.append(row)
            count += 1
            clock = row["ended_ns"]
            if phase["part"].endswith("-measurement"):
                measured_count += row["rows"]
                for dst, src in zip(samples[phase["label"]], (primary, sdk), strict=True):
                    for role in contract.ROLES:
                        dst[role].extend(src[role])
            else:
                warmup_count += row["rows"]
            refused_count += row["refusals"]
            if row["refusals"]:
                reason, states[name] = "request-refusal", "technical_stop"
                break
        if reason is not None:
            continue
        states[name] = "model_complete"
        if stage == "cal":
            controls.append(calibration(position, receipts))
            if len(controls) == 2:
                try:
                    prediction = prior.estimate(controls)
                except ValueError as exc:
                    reason, states[name] = f"forecast: {exc}", "forecast_stop"
        elif stage == "aa":
            metrics = collapse(samples)
            checks = prior.aa({m: metrics["A", m] for m in contract.METRICS},
                              {m: metrics["B", m] for m in contract.METRICS})
            aa_rows.extend({"position": name, "metric": m, "a_ns": metrics["A", m],
                            "b_ns": metrics["B", m], "passed": checks[m]} for m in contract.METRICS)
            if all(checks.values()):
                aa_passes[policy] += 1
            else:
                blocked.add(policy)
                states[name] = "aa_stop"
        else:
            comparison[position["round"], policy] = collapse(samples)
    contrasts = []
    if len(comparison) == 4:
        for order in (1, 2):
            old, new = comparison[order, "B"], comparison[order, "E"]
            for arm in "AB":
                for metric in contract.METRICS:
                    contrasts.append({"order": order, "arm": arm, "metric": metric,
                                      "b_ns": old[arm, metric], "e_ns": new[arm, metric],
                                      "e_minus_b_ns": new[arm, metric] - old[arm, metric]})
    result = {
        "schema": contract.SCHEMA, "registration_sha256": seal, "last_receipt_sha256": previous,
        "execution": contract.MODEL, "issued_gets": 0, "execution_authorized": False,
        "qualification": False, "measured_effect": None, "forecast": prediction, "stop": reason,
        "phases": count, "warmup_rows": warmup_count, "measurement_rows": measured_count,
        "refused_rows": refused_count, "unissued_rows": 1681528 - warmup_count - measured_count,
        "position_states": states, "aa": aa_rows, "aa_passes": {k: aa_passes[k] for k in "BE"},
        "contrasts": contrasts,
    }
    contract.write(output / "result.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--fault", choices=FAULTS)
    options = parser.parse_args(argv)
    try:
        settings = contract.read(options.config) if options.config else contract.config()
        result = run(options.output, settings, options.fault)
    except (OSError, ValueError, KeyError) as error:
        print(json.dumps({"outcome": "rejected", "error": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

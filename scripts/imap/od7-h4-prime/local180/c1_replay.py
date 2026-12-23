"""Reconstruct §180 C1 admissions and statistics by reading primary exports."""

import argparse
from collections import Counter
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sys
import zlib

import c1_contract as c


def integer(value, label, minimum=0):
    c.require(type(value) is int and value >= minimum, label)


def cpu_windows(document, times):
    c.require(document.keys() == {"tick_ns", "source", "processes"}, "CPU fields")
    c.equal([document["source"], document["tick_ns"]], ["synthetic", 10_000_000], "CPU scope")
    processes = document["processes"]
    c.require(processes.keys() == {"generator", "F0", "F1", "L2"}, "CPU roster")
    deltas = {}
    for role, records in processes.items():
        c.require(len(records) == 3 and all(len(row) == 2 for row in records), "CPU windows")
        c.equal([sample[0] for sample in records], times, "CPU phase boundaries")
        ticks = [row[1] for row in records]
        for value in ticks:
            integer(value, "CPU tick type")
        c.require(ticks == sorted(ticks), "CPU counters decrease")
        deltas[role] = {"window_ticks": ticks[1] - ticks[0], "drain_ticks": ticks[2] - ticks[1]}
    return deltas


def read_phase(output, number, phase, position, slots, clock, reg_sha, previous_sha):
    document = output / c.phase_file(number, "json")
    row_file = c.phase_file(number, "bin.gz")
    row_path = output / row_file
    receipt = c.read(document)
    expected = {
        "schema": c.SCHEMA, "registration_sha256": reg_sha, "previous_receipt_sha256": previous_sha,
        "index": number, "phase_contract": phase, "sdk": c.SDK_MODEL, "payload_bytes": 4096,
        "planned": phase["get_count"], "value_sha256": c.VALUE_DIGEST.hex(), "sensors": "off",
        "placement": {"before": c.placement(position), "after": c.placement(position)},
        "marked": False, "limit": 1, "row_file": row_file, "started_ns": clock,
    }
    dynamic = {"rows", "confirmed", "refusals", "unissued", "raw_sha256", "compressed_sha256",
               "raw_bytes", "bytes", "last_reply_ns", "ended_ns", "drain_ns", "reserve", "cpu",
               "model_resources"}
    c.require(receipt.keys() == expected.keys() | dynamic, "phase receipt fields")
    c.equal({key: receipt[key] for key in expected}, expected, "phase binding")
    c.require(row_path.is_file() and not row_path.is_symlink(), "missing binary phase")
    packed_size = row_path.stat().st_size
    c.validate_reserve(receipt["reserve"], packed_size + document.stat().st_size)
    c.equal([receipt["bytes"], receipt["compressed_sha256"]], [packed_size, c.sha(row_path)],
            "compressed export integrity")
    max_bytes = phase["get_count"] * c.ROW.size
    with gzip.open(row_path, "rb") as stream:
        raw = stream.read(max_bytes + 1)
    c.require(0 < len(raw) <= max_bytes and len(raw) % c.ROW.size == 0, "truncated binary phase")
    c.equal([receipt["raw_bytes"], receipt["raw_sha256"]],
            [len(raw), sha256(raw).hexdigest()], "binary export integrity")
    rows = len(raw) // c.ROW.size
    data = {"schedule": {role: [] for role in c.ROLES}, "sdk": {role: [] for role in c.ROLES}}
    pauses, refusals = [], 0
    for n, record in enumerate(c.ROW.iter_unpack(raw)):
        (get_id, part, use_index, owner, endpoint, generation, outcome, scheduled, sdk, reply,
         done, length, digest) = record
        planned = slots[n]
        c.require((get_id, part, use_index, owner, endpoint) ==
                  (planned["id"], planned["partitions"][0], planned["use_index"], planned["owner"],
                   planned["endpoint"]), "lost, duplicated or misplaced GET")
        c.require(generation == c.generation(position, owner), "GET generation drift")
        c.require(scheduled == clock and scheduled <= sdk < reply <= done, "C1 clock or inflight order")
        clock = done
        if outcome == c.REFUSED:
            c.require(n == rows - 1 and length == 0 and digest == bytes(32), "invalid refusal")
            refusals += 1
        else:
            c.require(outcome == c.CONFIRMED and length == 4096 and digest == c.VALUE_DIGEST,
                      "GET outcome or Value differs")
            role = c.ROLES[owner]
            data["schedule"][role].append(reply - scheduled)
            data["sdk"][role].append(reply - sdk)
            if reply - sdk >= 25_000_000:
                pauses.append({"phase": phase["part"], "id": get_id, "role": role, "sdk_ns": reply - sdk})
    c.require(rows == phase["get_count"] or refusals == 1, "incomplete plan without refusal")
    c.equal([receipt[k] for k in ("rows", "confirmed", "refusals", "unissued",
                                "last_reply_ns", "ended_ns", "drain_ns")],
            [rows, rows - refusals, refusals, phase["get_count"] - rows, reply, done, done - reply],
            "phase completion and drain")
    deltas = cpu_windows(receipt["cpu"], [expected["started_ns"], reply, done])
    return receipt, c.sha(document), data, pauses, deltas


def quantile(values, permyriad):
    return sorted(values)[-(-(len(values) * permyriad) // 10_000) - 1]


def rank_summary(sample_groups, pause_groups):
    answer = {}
    for label, series in sample_groups.items():
        by_metric = {}
        for scale, roles in series.items():
            groups = {"all": [v for group in roles.values() for v in group], **roles}
            for role, values in groups.items():
                expected_n = 65536 if role == "all" else c.COUNTS[role]
                c.require(len(values) == expected_n, "full arm population differs")
                by_metric[f"{role}/{scale}"] = {"n": len(values), "p99_ns": quantile(values, 9900)}
                if scale == "sdk":
                    by_metric[f"{role}/{scale}"]["p9999_ns"] = quantile(values, 9999)
        p25 = pause_groups[label]
        p40 = [row for row in p25 if row["sdk_ns"] >= 40_000_000]
        answer[label] = {"metrics": by_metric, "sdk_ge25": len(p25), "sdk_ge40": len(p40),
                         "sdk_pause_denominator": 65536,
                         "sdk_ge25_ids": p25, "sdk_ge40_ids": p40}
    return answer


def projected(calibrations):
    c.require(len(calibrations) == 2, "calibration pair")
    for rows in calibrations:
        c.require(all(entry["refusals"] == 0 for entry in rows), "calibration refusals")
        if rows[-1]["ended_ns"] > 600_000_000_000 // 32 or max(
                row["drain_ns"] for row in rows) > 30_000_000_000 // 32:
            return None, "forecast: time or drain forecast"
    records = [row["model_resources"] for rows in calibrations for row in rows]
    for resources in records:
        c.require(type(resources) is dict and resources.keys() == {"temp", "persistent", "free", "mem"},
                  "calibration resources")
        for value in resources.values():
            integer(value, "calibration resource type", 1)

    def rounded(bytes_count):
        return c.MIB * -(-bytes_count // c.MIB)

    raw = 32 * max(sum(r["raw_bytes"] for r in rows) for rows in calibrations)
    scratch = max(1024 * c.MIB, rounded(40 * max(row["temp"] for row in records)))
    persistent = max(256 * c.MIB, rounded(48 * max(row["persistent"] for row in records)))
    cap = 4096 * c.MIB
    if 3 * raw > cap:
        return None, "forecast: export bound"
    if min(row["free"] for row in records) < persistent + 2 * c.FLOOR:
        return None, "forecast: persistent plus drain and floor"
    if min(row["mem"] for row in records) < scratch + 512 * c.MIB:
        return None, "forecast: scratch reserve"
    return {"raw": raw, "scratch": scratch, "persistent": persistent,
            "local_peak": max(2048 * c.MIB, min(cap, rounded(4 * raw))),
            "protected_bytes": c.FLOOR, "drain_reserved_bytes": c.FLOOR,
            "execution_authorized": False}, None


def saved_stop(output, number, phase, position, clock, reg_sha, previous):
    event = c.read(output / "stop.json")
    reason = event["kind"]
    expected = {
        "schema": c.SCHEMA, "kind": reason, "index": number,
        "position": position["position"], "part": phase["part"], "clock_ns": clock,
        "registration_sha256": reg_sha, "previous_receipt_sha256": previous,
        "placement": c.placement(position),
    }
    if reason == "reserve":
        storage = event["storage"]
        c.require(type(storage["synthetic"]) is bool, "reserve stop origin")
        actual = storage["actual"]
        c.reserve_shape(actual)
        evaluated = dict(actual, free_before=c.FLOOR) if storage["synthetic"] else actual
        c.equal(storage, {"actual": actual, "evaluated": evaluated, "synthetic": storage["synthetic"]},
                "reserve stop proof")
        c.require(not c.reserve_admits(evaluated) and
                  (not storage["synthetic"] or c.reserve_admits(actual)), "reserve stop admission")
        expected["storage"] = storage
    else:
        c.require(reason == "between-phases" and phase["part"].endswith("-measurement"),
                  "transition stop is outside a phase boundary")
    c.equal(event, expected, "transition stop binding")
    return reason


def replay(output):
    path = output / "registration.json"
    registration = c.read(path)
    c.equal(registration, c.registration(registration["configuration"]), "registration binding")
    reg_sha = c.sha(path)
    _, positions, phase_map, slots = c.source()
    files = {"registration.json", "result.json"}
    number, previous = 0, None
    totals = Counter()
    proven, states, blocked, contrasts, checks = Counter(), {}, set(), [], []
    calibrations, profiles, compare, phase_cpus = [], {}, {}, []
    forecast = reason = None
    for position in positions:
        name, policy, stage = (position[k] for k in ("position", "policy", "stage"))
        states[name] = "unissued"
        if reason is not None or (stage == "aa" and policy in blocked):
            continue
        if stage == "pair" and (proven["B"], proven["E"]) != (4, 4):
            continue
        duration = {label: {scale: {role: [] for role in c.ROLES} for scale in ("schedule", "sdk")}
                    for label in "AB"}
        pause = {label: [] for label in "AB"}
        clock, receipts = 0, []
        for phase in phase_map[name]:
            receipt_name = c.phase_file(number, "json")
            if not (output / receipt_name).is_file():
                reason = saved_stop(output, number, phase, position, clock, reg_sha, previous)
                files.add("stop.json")
                states[name] = "technical_stop"
                break
            receipt, previous, series, long_ids, cpu = read_phase(
                output, number, phase, position, slots, clock, reg_sha, previous)
            files.update((receipt_name, receipt["row_file"]))
            number += 1
            receipts.append(receipt)
            clock = receipt["ended_ns"]
            measure = phase["part"].endswith("-measurement")
            totals["measurement" if measure else "warmup"] += receipt["rows"]
            totals["refusals"] += receipt["refusals"]
            phase_cpus.append({"phase_index": receipt["index"], "position": name,
                               "part": phase["part"], "processes": cpu,
                               "started_ns": receipt["started_ns"], "last_reply_ns": receipt["last_reply_ns"],
                               "ended_ns": clock, "drain_ns": receipt["drain_ns"]})
            if receipt["refusals"]:
                states[name], reason = "technical_stop", "request-refusal"
                break
            if measure:
                for scale, roles in series.items():
                    for role, values in roles.items():
                        duration[phase["label"]][scale][role].extend(values)
                pause[phase["label"]].extend(long_ids)
        if reason is not None:
            continue
        states[name] = "model_complete"
        if stage == "cal":
            calibrations.append(receipts)
            if len(calibrations) == 2:
                forecast, reason = projected(calibrations)
                if reason is not None:
                    states[name] = "forecast_stop"
            continue
        profile = rank_summary(duration, pause)
        profiles[name] = profile
        if stage == "aa":
            passed = True
            for metric in c.METRICS:
                left, right = (profile[arm]["metrics"][metric]["p99_ns"] for arm in "AB")
                ok = left > 0 and 20 * abs(right - left) <= left
                passed &= ok
                checks.append({"position": name, "metric": metric, "a_ns": left, "b_ns": right,
                               "passed": ok})
            if passed:
                proven[policy] += 1
            else:
                blocked.add(policy)
                states[name] = "aa_stop"
        else:
            compare[position["round"], policy] = profile
    if len(compare) == 4:
        for order in (1, 2):
            for arm in "AB":
                for metric in c.METRICS:
                    b, e = (compare[order, p][arm]["metrics"][metric]["p99_ns"] for p in "BE")
                    contrasts.append({"order": order, "arm": arm, "metric": metric,
                                      "b_ns": b, "e_ns": e, "e_minus_b_ns": e - b})
    c.require(all(path.is_file() and not path.is_symlink() for path in output.iterdir())
              and {path.name for path in output.iterdir()} == files, "unregistered extra artifacts")
    result = {
        "schema": c.SCHEMA, "registration_sha256": reg_sha, "last_receipt_sha256": previous,
        "execution": c.MODEL, "issued_gets": 0, "execution_authorized": False,
        "qualification": False, "measured_effect": None, "forecast": forecast, "stop": reason,
        "phases": number, "warmup_rows": totals["warmup"], "measurement_rows": totals["measurement"],
        "refused_rows": totals["refusals"], "unissued_rows": 1681528 - totals["warmup"] - totals["measurement"],
        "position_states": states, "aa": checks, "aa_passes": {k: proven[k] for k in "BE"},
        "contrasts": contrasts,
    }
    c.equal(c.read(output / "result.json"), result, "controller result differs from primary export")
    deltas = [row["e_minus_b_ns"] for row in contrasts]
    return result | {"profiles": profiles, "phase_resources": phase_cpus,
                     "largest_e_minus_b_ns": max(deltas) if deltas else None,
                     "maximum_worsening_ns": max(0, *deltas) if deltas else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    options = parser.parse_args(argv)
    try:
        verified = replay(options.input)
    except (OSError, EOFError, ValueError, zlib.error, KeyError, TypeError) as error:
        print(json.dumps({"outcome": "rejected", "error": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(verified, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

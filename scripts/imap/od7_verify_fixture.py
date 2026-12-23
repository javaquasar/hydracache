"""Independently replay OD-7 fixture evidence before report admission."""

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
import sys

# Isolated Python omits the script directory when xtask launches the checker.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from od7_verify_h32 import verify_plan
from od7_verify_h33 import verify_window


FAMILIES = ("read", "write", "conditional", "bulk_group")
ROUTES = ("owner", "non_owner")
SIZES = (128, 4096)
CELLS = ("inflight_1", "util_50", "util_80")
LEVELS = (1, 2, 4, 8, 16, 32)
HEX = re.compile(r"[0-9a-f]{64}")
CELL_FILE = re.compile(
    r"h32-(read|write|conditional|bulk_group)-(owner|non_owner)-(128|4096)-"
    r"(inflight_1|util_50|util_80|saturation-(?:1|2|4|8|16|32))-plan\.json"
)
BASE = {
    "h34-registration.json", "h34-identity.json", "run.json",
    "h34-idle.json", "h33-background-plan.json", "h33-background-plan-sha256.json",
    "h33-background-admission.json", "h33-background-placement-after.json",
    "h33-background-window.json",
}


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def digest(bytes_):
    return hashlib.sha256(bytes_).hexdigest()


def strict_object(items):
    result = {}
    for key, value in items:
        require(key not in result, f"duplicate JSON key {key}")
        result[key] = value
    return result


def read_json(raw):
    return json.loads(raw, object_pairs_hook=strict_object,
                      parse_constant=lambda value: require(False, f"invalid JSON number {value}"))


def output_json(path, value):
    with path.open("x", encoding="utf-8") as file:
        json.dump(value, file, sort_keys=True, indent=2, allow_nan=False)
        file.write("\n")


def known_files(path):
    names = {p.name for p in path.iterdir() if CELL_FILE.fullmatch(p.name)}
    for file in list(names):
        prefix = file.removesuffix("-plan.json")
        names.update(f"{prefix}-{suffix}.json"
                     for suffix in ("plan-sha256", "admission", "ledger", "placement-after"))
        if "-saturation-" in prefix:
            names.add("h33-" + prefix.removeprefix("h32-") + ".json")
    return names | {name for name in BASE if (path / name).exists()}


def file_bytes(directory, name):
    path = directory / name
    require(path.is_file() and not path.is_symlink(), f"missing or invalid evidence file {name}")
    return path.read_bytes()


def seal(directory):
    files = {name: digest(file_bytes(directory, name)) for name in sorted(known_files(directory))}
    output_json(directory / "manifest.json", {"schema_version": 1, "files": files})


def sources(directory, manifest_sha256):
    raw = file_bytes(directory, "manifest.json")
    require(HEX.fullmatch(manifest_sha256) and digest(raw) == manifest_sha256,
            "manifest SHA-256 mismatch")
    manifest = read_json(raw)
    require(set(manifest) == {"schema_version", "files"} and manifest["schema_version"] == 1,
            "unsupported manifest schema")
    files = manifest["files"]
    require(set(files) == known_files(directory), "manifest does not match the evidence file set")
    for name, sha in files.items():
        require(HEX.fullmatch(sha) and digest(file_bytes(directory, name)) == sha,
                f"{name}: file SHA-256 mismatch")

    read = set()

    def get(name, raw=False):
        require(name in files, f"required evidence missing from manifest: {name}")
        data = file_bytes(directory, name)
        require(digest(data) == files[name], f"{name}: bytes changed after manifest verification")
        read.add(name)
        return data if raw else read_json(data)

    return get, lambda: require(read == set(files), f"extra evidence files: {sorted(set(files) - read)}")


def integer(n):
    return type(n) is int and n >= 0


def rank_us(values, percentile):
    return sorted(values)[(len(values) * percentile + 99) // 100 - 1] / 1000


def agree(actual, expected, label):
    require(type(actual) in (float, int) and math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-9),
            f"{label}: expected {expected}, found {actual}")


def verify_items(slot, epoch, items, label):
    require(isinstance(items, list) and len(items) == 16, f"{label}: expected 16 bulk receipts")
    versions = {}
    first_versions = {}
    for i, item in enumerate(items, 1):
        part = slot["partitions"][(i - 1) // 2]
        at = f"{label}/item {i}"
        require(item["id"] == item["received_id"] == i, f"{at}: wrong receipt ID")
        require(item["expected_partition"] == item["partition"] == part, f"{at}: wrong receipt partition")
        require(item["state"] == "Confirmed" and item["applied"] is True and
                item["issue"] is None and item["sdk_issue"] is None, f"{at}: mutation not confirmed")
        require(item["epoch"] == epoch and item["topology_epoch"] in (0, epoch), f"{at}: wrong epoch")
        version = item["version"]
        require(integer(version) and version > versions.get(part, 0), f"{at}: applied version order")
        first_versions.setdefault(part, version)
        versions[part] = version
    return first_versions, versions


def diagnostic_rtt_summary(report, idle_rows, loaded_rows, samples):
    idle = diagnostic_rtt(idle_rows, samples, "idle")
    loaded = diagnostic_rtt(loaded_rows, samples, "under_load")
    require(report["transport"] == "fixture_to_member_capabilities"
            and report["member_rtt_qualified"] is False
            and report["conditions"] == ["idle", "under_load"], "wrong RTT classification")
    require(report["samples"] == len(idle) and report["under_load_samples"] == len(loaded), "RTT sample counts")
    for field, expected in (("p50_us", rank_us(idle, 50)), ("p99_us", rank_us(idle, 99)),
                            ("under_load_p99_us", rank_us(loaded, 99))):
        agree(report[field], expected, "RTT " + field)


def verify_ledger(plan, phase, mode, limit, label, allow_read_stop=False):
    slots, rows = plan["slots"], phase["attempts"]
    require(phase["planned"] == len(slots), f"{label}: wrong planned count")
    require(integer(phase["elapsed_ns"]) and phase["elapsed_ns"] > 0, f"{label}: invalid phase clock")
    require(0 < phase["peak_active"] <= limit, f"{label}: invalid peak admissions")
    require(len(rows) <= len(slots), f"{label}: extra attempts")
    if mode["kind"] == "paced":
        rate = mode["rate"]
        require(type(rate) in (int, float) and math.isfinite(rate) and rate > 0, f"{label}: invalid rate")
    else:
        require(mode == {"kind": "closed"}, f"{label}: invalid scheduler")
    expected_hash = digest(plan["seed"].to_bytes(8, "big") + bytes(plan["payload_bytes"] - 8))
    epochs = plan["placement"]["leader"]["epoch"]
    outcomes = Counter()
    full_ns, sdk_ns, responses_ns, release_ns = [], [], [], []
    done_by_id = {}
    last_bulk = {}
    restore_calls = 0
    issued = terminal = 0
    failed_ids = set()
    for i, (row, slot) in enumerate(zip(rows, slots)):
        at = f"{label}/slot {i}"
        require(integer(row["id"]) and row["id"] == i, f"{at}: missing, duplicate or foreign attempt ID")
        scheduled, released = row["scheduled_ns"], row["released_ns"]
        require(integer(scheduled) and integer(released) and scheduled <= released, f"{at}: release clock")
        if mode["kind"] == "paced":
            require(abs(scheduled - i * 1e9 / rate) < 1.1, f"{at}: paced slot clock")
        elif limit == 1 and i:
            require(scheduled == done_by_id.get(i - 1), f"{at}: C1 start did not follow settlement")

        primary, restore = row["primary"], row["restore"]
        issue = row["issue"] or primary["issue"] or (restore and restore["issue"])
        admitted, done = row["permit_ns"], row["done_ns"]
        issued += admitted is not None
        terminal += admitted is not None and done is not None
        if issue:
            failed_ids.add(i)
            code = issue.get("code", issue["kind"])
            outcomes[code] += 1
            require(allow_read_stop and plan["family"] == "read" and
                    row["issue"] is None and restore is None and
                    issue.get("peer_refused") is True and issue.get("mutation_outcome_unproven") is False
                    and row["owner_slot"] == slot["owner"] and row["endpoint_slot"] == slot["endpoint"]
                    and row.get("observed_value_sha256") is None,
                    f"{at}: {code}; issued={issued}, terminal={terminal}, planned={len(slots)}")
            failure_clock = [scheduled, released, admitted, row["worker_start_ns"], row["key_ready_ns"],
                             primary["start_ns"], primary["reply_ns"], done]
            require(all(integer(x) for x in failure_clock) and failure_clock == sorted(failure_clock)
                    and done <= phase["elapsed_ns"], f"{at}: invalid refusal clock")
            done_by_id[i] = done
            continue

        require(row["owner_slot"] == slot["owner"] and row["endpoint_slot"] == slot["endpoint"],
                f"{at}: wrong owner or endpoint")
        got_hash = row.get("observed_value_sha256")
        if slot["operation"] == "get":
            require(got_hash == expected_hash, f"{at}: read value hash")
        else:
            require(got_hash is None, f"{at}: unexpected read value")
        require(all(p in done_by_id and done_by_id[p] <= row["key_ready_ns"] for p in slot["predecessors"]),
                f"{at}: predecessor not settled")
        clock = [scheduled, released, admitted, row["worker_start_ns"], row["key_ready_ns"],
                 primary["start_ns"], primary["reply_ns"]]
        need_restore = slot["operation"] == "remove_and_restore"
        require((restore is not None) == need_restore, f"{at}: missing or extra restoring operation")
        if restore:
            restore_calls += 1
            clock.extend((restore["start_ns"], restore["reply_ns"]))
        if slot["operation"] != "get":
            clock.append(row["key_return_ns"])
        else:
            require(row["key_return_ns"] is None, f"{at}: unexpected key return")
        clock.append(done)
        require(all(integer(x) for x in clock) and clock == sorted(clock) and
                clock[-1] <= phase["elapsed_ns"], f"{at}: inconsistent monotonic clock")
        if slot["operation"] == "batch_put":
            first, last = verify_items(slot, epochs, row.get("batch_items"), at)
            for partition, version in first.items():
                key = (partition, epochs)
                previous = last_bulk.get(key)
                if previous is not None:
                    prior_slot, prior_version = previous
                    require(version > prior_version,
                            f"{at}: partition {partition} epoch {epochs} version {version} "
                            f"does not exceed {prior_version} at slot {prior_slot}")
                last_bulk[key] = (i, last[partition])
        else:
            require(row.get("batch_items") is None, f"{at}: unexpected bulk receipts")
        release_ns.append(released - scheduled)
        sdk_ns.append(primary["reply_ns"] - primary["start_ns"])
        responses_ns.append(primary["reply_ns"] - scheduled)
        full_ns.append(done - scheduled)
        done_by_id[i] = done
    require((phase["first_failure_id"] in failed_ids) if failed_ids else phase["first_failure_id"] is None,
            f"{label}: inconsistent first failure ID")
    require((issued == terminal == len(slots)) or (allow_read_stop and failed_ids and issued == terminal),
            f"{label}: planned={len(slots)}, released={len(rows)}, issued={issued}, terminal={terminal}")
    rpc_count = issued + restore_calls
    return {
        "planned": len(slots), "released": len(rows), "issued": issued,
        "unissued": len(slots) - issued, "terminal": terminal, "unfinished": issued - terminal,
        "confirmed": len(responses_ns), "refusals_by_code": dict(outcomes),
        "refusal_denominator": issued, "restore_calls": restore_calls,
        "rpc_count": rpc_count,
        "p99_us": rank_us(responses_ns, 99) if responses_ns else None,
        "sdk_p99_us": rank_us(sdk_ns, 99) if sdk_ns else None,
        "release_lag_p99_us": rank_us(release_ns, 99) if release_ns else None,
        "cycle_p99_us": rank_us(full_ns, 99) if full_ns else None,
    }


def phase_evidence(get, config, run_id, family, route, size, phase, count, allow_read_stop=False):
    prefix = f"h32-{family}-{route}-{size}-{phase}"
    raw = get(prefix + "-plan.json", raw=True)
    independent = verify_plan(raw, count)
    plan = read_json(raw)
    require((plan["family"], plan["route"], plan["payload_bytes"], plan["seed"], plan["phase"])
            == (family, route, size, config["seed"], phase), f"{prefix}: wrong plan identity")
    plan_sha = get(prefix + "-plan-sha256.json")
    require(independent["sha256"] == plan_sha, f"{prefix}: plan SHA-256 mismatch")
    admission = get(prefix + "-admission.json")
    require(plan["placement"] == admission["placement"] == get(prefix + "-placement-after.json"),
            f"{prefix}: placement changed")
    require(admission["plan_sha256"] == plan_sha, f"{prefix}: admission belongs to another plan")
    require(admission["preload_operations"] == (0 if family == "bulk_group" else independent["partitions_used"]),
            f"{prefix}: wrong preload count")
    bound = get(prefix + "-ledger.json")
    require(bound["schema_version"] == 1 and bound["run_id"] == run_id and bound["plan_sha256"] == plan_sha,
            f"{prefix}: ledger belongs to another run or plan")
    if phase.startswith("saturation-"):
        require(bound["mode"] == {"kind": "closed"} and bound["in_flight_limit"] == int(phase[11:]),
                f"{prefix}: wrong saturation mode")
    elif phase == "inflight_1":
        require(bound["mode"] == {"kind": "closed"} and bound["in_flight_limit"] == 1,
                f"{prefix}: wrong C1 mode")
    else:
        require(bound["mode"]["kind"] == "paced" and bound["in_flight_limit"] == 1024,
                f"{prefix}: wrong paced mode")
    ledger = bound["ledger"]
    result = verify_ledger(plan, ledger, bound["mode"], bound["in_flight_limit"], prefix, allow_read_stop)
    return result, ledger, bound["mode"]


def replay_ladder(get, config, run_id, family, route, size):
    best_rate, best_workers = None, None
    reports = []
    for workers in LEVELS:
        phase = f"saturation-{workers}"
        result, ledger, _ = phase_evidence(get, config, run_id, family, route, size,
            phase, max(config["samples"], workers * 8), allow_read_stop=best_rate is not None)
        label = f"h33-{family}-{route}-{size}-{phase}.json"
        sidecar = get(label)
        rate = result["confirmed"] / (ledger["elapsed_ns"] / 1e9)
        agree(sidecar["ops_per_sec"], rate, label + "/rate")
        for field, value in {
            "workers": workers, "service_elapsed_ns": ledger["elapsed_ns"],
            "planned": result["planned"], "released": result["released"],
            "admitted": result["issued"], "completed": result["confirmed"],
            "failures": sum(result["refusals_by_code"].values()), "peak_active": ledger["peak_active"],
        }.items():
            require(sidecar[field] == value, f"{label}: wrong {field}")
        require(integer(sidecar["started_ns"]) and integer(sidecar["ended_ns"])
                and sidecar["ended_ns"] > sidecar["started_ns"] and
                (not reports or sidecar["started_ns"] >= reports[-1]["ended_ns"]),
                f"{label}: invalid phase boundaries")
        if result["refusals_by_code"]:
            decision = "read_refused"
        elif best_rate is not None and rate < best_rate * 1.05:
            decision = "below_gain"
        else:
            best_rate, best_workers = rate, workers
            decision = "last_level" if workers == LEVELS[-1] else "continue"
        require(sidecar["decision"] == decision, f"{label}: wrong ladder decision")
        reports.append(sidecar)
        if decision != "continue":
            break
    return best_rate, best_workers, reports


def diagnostic_rtt(rows, samples, label):
    require(len(rows) == samples, f"{label}: missing samples")
    for i, row in enumerate(rows):
        require(row.get("condition") == label, f"{label}/sample {i}: RTT condition mismatch")
        require(row["id"] == i and row["endpoint"] == i % 3 and row["request_bytes"] == 0
                and row["response_bytes"] == 34 and integer(row["elapsed_ns"]) and row["elapsed_ns"] > 0,
                f"{label}/sample {i}: invalid capabilities evidence")
    return [row["elapsed_ns"] for row in rows]


def replay(directory, manifest_sha256):
    get, verify_consumed = sources(directory, manifest_sha256)
    registered = get("h34-registration.json", raw=True)
    config = read_json(registered)
    run_id = config["run_id"]
    require(config["schema_version"] == 1 and HEX.fullmatch(run_id)
            and re.fullmatch(r"[a-f0-9]{40}", config["source_commit"])
            and integer(config["seed"]) and config["seed"] < 2**64
            and integer(config["samples"]) and 10_000 <= config["samples"] <= 100_000
            and config["evidence_class"] in ("synthetic", "diagnostic")
            and (config["emulated_rtt_us"] is None or
                 (integer(config["emulated_rtt_us"]) and config["emulated_rtt_us"] > 0)),
            "bad run registration")
    require(get("h34-identity.json") == {"schema_version": 1, "run_id": run_id}, "run identity mismatch")
    synthetic = config["evidence_class"] == "synthetic"
    keys = [(family, route, size, point) for family in FAMILIES for route in ROUTES
            for size in SIZES for point in CELLS
            if not synthetic or (route, size, point) == ("owner", 128, "inflight_1")]
    results = {}
    accepted_steps = {}
    for family, route, size, point in keys:
        group = (family, route, size)
        count = (272 if synthetic and family != "read" else config["samples"])
        if not synthetic and group not in accepted_steps:
            accepted_steps[group] = replay_ladder(get, config, run_id, *group)
        result, _, mode = phase_evidence(get, config, run_id, *group, point, count)
        if not synthetic:
            saturation_rate, _, _ = accepted_steps[group]
            if point != "inflight_1":
                agree(mode["rate"], saturation_rate * (0.5 if point == "util_50" else 0.8), f"{group}/{point} rate")
        results[(*group, point)] = result

    # Read the aggregate only after recomputing the per-slot result.
    report_bytes = get("run.json", raw=True)
    report = read_json(report_bytes)
    require(report["run_version"] == 1 and report["fixture_profile"] == "fixture_v2"
            and report["failure"] is None and report["emulated_rtt_us"] == config["emulated_rtt_us"],
            "invalid fixture aggregate or failed run")
    aggregates = {}
    for cell in report["cells"]:
        key = (cell["family"], cell["endpoint"], cell["payload_bytes"], cell["load_point"])
        require(key in results and key not in aggregates, f"{key}: duplicate or extra aggregate")
        p = results[key]
        require(p["confirmed"] == cell["samples"], f"{key}: invalid sample count")
        agree(cell["member_p99_us"], p["p99_us"], f"{key}: member_p99_us")
        if not synthetic:
            rate, workers, _ = accepted_steps[key[:3]]
            require(cell["saturation_concurrency"] == workers, f"{key}: wrong saturation workers")
            agree(cell["saturation_ops_per_sec"], rate, f"{key}: wrong saturation rate")
            price = None if key[3] == "inflight_1" else rate * (0.5 if key[3] == "util_50" else 0.8)
            if price is None:
                require(cell["offered_ops_per_sec"] is None, f"{key}: unexpected offered rate")
            else:
                agree(cell["offered_ops_per_sec"], price, f"{key}: wrong offered rate")
        aggregates[key] = cell
    require(set(aggregates) == set(results), "missing aggregate cells")

    if synthetic:
        require(report["rtt"] is None, "synthetic evidence must omit member RTT")
    else:
        window = get("h33-background-window.json")
        diagnostic_rtt_summary(report["rtt"], get("h34-idle.json"), window["probe"]["result"]["Ok"], config["samples"])
        admission = get("h33-background-admission.json")
        require(admission["probe"] == "fixture_to_member_capabilities"
                and not admission["member_rtt_qualified"]
                and admission["window"] == window["window"], "wrong background probe registration")
        raw = get("h33-background-plan.json", raw=True)
        plan = read_json(raw)
        require(digest(raw) == get("h33-background-plan-sha256.json"), "background plan hash")
        verify_plan(raw, window["background"]["planned"])
        require((plan["family"], plan["route"], plan["payload_bytes"], plan["seed"])
                == ("write", "owner", 128, config["seed"]), "background plan profile")
        require(plan["placement"] == admission["placement"] == get("h33-background-placement-after.json"),
                "background placement")
        rate = accepted_steps[("write", "owner", 128)][0] * 0.5
        agree(window["target_ops_per_sec"], rate, "background rate")
        agree(admission["target_ops_per_sec"], rate, "background registered rate")
        # The background reader counts terminal rows and rechecks the exact
        # probe span. Verify the per-slot identity and completion as well.
        verify_ledger(plan, window["background"], {"kind": "paced", "rate": rate}, 1024, "background")
        verify_window(window, probe_samples=config["samples"])
    verify_consumed()
    return {
        "schema_version": 1, "run_id": run_id, "source_commit": config["source_commit"],
        "manifest_sha256": manifest_sha256, "run_sha256": digest(report_bytes),
        "registration_sha256": digest(registered),
        "evidence_class": config["evidence_class"], "publishable": False,
        "publication_blocker": "synthetic evidence" if synthetic else "member RTT qualification unavailable",
        "cells": {"-".join(map(str, key)): value for key, value in results.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--seal", action="store_true")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if args.seal:
            require(args.manifest_sha256 is None and args.output is None, "sealing cannot also replay")
            seal(args.directory)
            print(digest(file_bytes(args.directory, "manifest.json")))
            return
        require(args.manifest_sha256 and args.output is not None, "replay needs manifest SHA-256 and --output")
        try:
            args.output.resolve().relative_to(args.directory.resolve())
        except ValueError:
            pass
        else:
            raise ValueError("replay output must be outside the input directory")
        output_json(args.output, replay(args.directory, args.manifest_sha256))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"OD-7 evidence: {error}\n")


if __name__ == "__main__":
    main()

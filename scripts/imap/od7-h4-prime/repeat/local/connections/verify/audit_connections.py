"""Audit local fixed-rate one/two connection positions from sealed evidence."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sys

LOCAL = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(LOCAL / "rate" / "audit"))
import audit_rate as rate
from routing import expected_routes, lane_summary

CASES = (
    ("c01-one-forward", 1, rate.ORDERS[0]), ("c02-two-forward", 2, rate.ORDERS[0]),
    ("c03-two-reverse", 2, rate.ORDERS[1]), ("c04-one-reverse", 1, rate.ORDERS[1]),
    ("c05-two-forward", 2, rate.ORDERS[0]), ("c06-one-forward", 1, rate.ORDERS[0]),
    ("c07-one-reverse", 1, rate.ORDERS[1]), ("c08-two-reverse", 2, rate.ORDERS[1]),
)
PINS = ("runner_sha256", "harness_sha256", "server_sha256", "overlay_sha256",
        "controller_sha256", "profiles_sha256")
check = rate.check
document = rate.document


def check_registration(reg):
    check(reg["map_sha256"] == rate.MAP and all(rate.HEX.fullmatch(reg[k]) for k in PINS),
          "registration pins")
    cases = reg["cases"]
    check(tuple((x["tag"], x["connections_per_slot"], x["order"]) for x in cases) == CASES,
          "unexpected full campaign order")
    for spec in cases:
        tag, count = spec["tag"], spec["connections_per_slot"]
        check(type(count) is int and spec["rate_percent"] == 100 and spec["rate"] == rate.RATE
              and spec["profile"] == f"connections-{count}-{tag.rsplit('-', 1)[1]}"
              and rate.HEX.fullmatch(spec["reference_sha256"]), "unregistered connection profile")
    check(len({case["reference_sha256"] for case in cases}) == 4, "reference profile alias")
    for a in cases:
        for b in cases:
            check((a["profile"] == b["profile"]) == (a["reference_sha256"] == b["reference_sha256"]),
                  "reference pin differs within profile")
    return cases


def count_field(obj, wanted, label):
    measured = obj.get("connections_per_slot")
    check(type(measured) is int and measured == wanted, f"{label} connection count")


def normalized_reference(reference, historical, order, count, slots):
    """Check original registered hashes before reusing the §164 evidence reader."""
    count_field(reference, count, "native reference")
    normalized = json.loads(json.dumps(reference))
    rows = [{key: entry[key] for key in rate.SLOT} for entry in historical[1]]
    for raw, projected in zip(reference["blocks"], normalized["blocks"], strict=True):
        check(raw["dispatch"].get("lane_policy") == "per-slot-prefix-round-robin", "native lane policy")
        count_field(raw["dispatch"], count, "native dispatch")
        name, planned = raw["name"], raw["count"]
        original_hash = rate.sha(rate.compact([rate.rust_block(raw), rows[:planned]]))
        check(original_hash == reference["plans"][name]["schedule_sha256"], "native connection schedule hash")
        projected["dispatch"].pop("connections_per_slot")
        projected["dispatch"].pop("lane_policy")
        normalized["plans"][name]["schedule_sha256"] = rate.sha(
            rate.compact([rate.rust_block(projected), rows[:planned]]))
    rate.bind(normalized, historical, order, 100, slots)
    return normalized


def socket_rows(rows, count):
    expected = {(s, lane) for s in range(3) for lane in range(count)}
    sockets = {}
    inodes = set()
    for item in rows:
        slot, lane = item["slot"], item["lane"]
        key = slot,lane
        generation, inode = item["connection_generation"], item["socket_inode"]
        check(type(slot) is int and type(lane) is int and key in expected and key not in sockets,
              "unknown or duplicated physical lane")
        check(type(inode) is int and inode > 0 and inode not in inodes, "physical socket reused")
        check(type(generation) is int and generation == 75001+slot+3*lane, "connection generation mismatch")
        sockets[key] = (generation, inode)
        inodes.add(inode)
    check(sockets.keys() == expected, "missing physical connection")
    return sockets


def lane_counters(counters, observed, routes, sockets):
    rows = {(x["slot"],x["lane"]):x for x in counters}
    check(len(rows) == len(counters) and rows.keys() == sockets.keys(), "missing or duplicated QuickACK lane")
    planned = Counter(routes)
    for result in observed:
        key = result["slot"], result["lane"]
        row = rows[key]
        have = result["successful"]
        check(row["connection_generation"] == sockets[key][0] and row["expected_values"] == planned[key]
              and row["observed_values"] == have and row["passed"] is True, "QuickACK lane does not match route")
        before, after = row["before"]["value"], row["after"]["value"]
        fields = {"attempts", "successes", "skipped", "failures", "unbound"}
        check(fields <= before.keys() and before.keys() == after.keys(), "QuickACK counters missing")
        for field in fields:
            check(after[field]-before[field] == (have if field in {"attempts","successes"} else 0),
                  "QuickACK counter delta differs from observed lane replies")


def physical_binding(record, key, count, label):
    count_field(record, count, label)
    check(record["schema_version"] == 2 and record["reference_sha256"] == key and
          record["map_sha256"] == rate.MAP and record["quickack_variant"] == "E",
          "physical connection receipt scope")


def inspect(data, historical, order, key, count, complete):
    verdict = document(data, "evidence/verdict.json")
    count_field(verdict, count, "native verdict")
    check(verdict["rate_percent"] == 100 and verdict["passed"] is complete and
          verdict["attempted_blocks"] <= 8 and verdict["planned_blocks"] == len(order),
          "native connection verdict")
    reference = document(data, "reference.json")
    run_name = "evidence/run.json"
    slots = document(data, "evidence/plan.json")["slots"] if run_name in data else None
    normalized = normalized_reference(reference, historical, order, count, slots)
    if verdict["reference_sha256"] is None:
        check(not complete and run_name not in data and verdict["attempted_blocks"] == 0
              and not any(rate.BLOCK.fullmatch(n) for n in data), "unbound verdict claimed work")
        return dict(status="startup_stop", windows=[], observed_rate=None, error=verdict["error"])
    check(verdict["reference_sha256"] == key, "native verdict reference hash")
    native = document(data, "evidence/owners-reference.json")
    check(native["sha256"] == key and native["reference"] == reference, "native reference copy")
    stage = dict(data)
    if run_name in data:
        run = document(data, run_name)
        count_field(run, count, "native run")
        check(run["local_experiment"] == 165, "native experiment number")
        # Narrow in-memory projection. No input archive or receipt is reserialized on disk.
        stage[run_name] = rate.compact(dict(run, local_experiment=164))
    stage["reference.json"] = rate.compact(normalized)
    for filename in data:
        if not filename.startswith("evidence/owners-") or filename == "evidence/owners-reference.json":
            continue
        placement = document(data, filename)
        pairs = placement["plans"]
        check(all(value == {"Ok":reference["plans"][name]} for name,value in pairs.items()),
              "original native placement plan hash")
        placement["plans"] = {name: {"Ok":normalized["plans"][name]} for name in pairs}
        stage[filename] = rate.compact(placement)
    output = rate.inspect(stage, 100, order, key, historical, complete)
    if not complete:
        output.setdefault("status", "technical_stop")
    if run_name not in data:
        return output
    baseline = document(data, "evidence/connections.json")
    physical_binding(baseline, key, count, "initial physical receipt")
    check(baseline["passed"] is True, "initial physical receipt refused")
    sockets = socket_rows(baseline["lanes"], count)
    result_routes = expected_routes(slots, count)
    warm_coverage = set()
    for entry, (slot, lane) in zip(slots[:1024], result_routes[:1024], strict=True):
        warm_coverage.update((part, slot, lane) for part in entry["partitions"])
    measured_coverage = {(part, slot, lane) for entry, (slot, lane) in zip(slots, result_routes, strict=True)
                         for part in entry["partitions"]}
    check(warm_coverage == measured_coverage, "a measurement partition and connection pair was left cold")
    output["warmed_partition_routes"] = len(warm_coverage)
    for meta in output["windows"]:
        index, period = meta["block"], meta["phase"]
        row = document(data, f"evidence/connections-block-{index:03}-{period}.json")
        physical_binding(row, key, count, "phase physical receipt")
        check(row["block_index"] == index and row["phase"] == period and row["passed"] is True,
              "phase physical receipt binding")
        check(socket_rows(row["before"], count) == socket_rows(row["after"], count) == sockets,
              "physical connection changed during phase")
        window = document(data, f"evidence/block-{index:03}.json")[period]
        routes = result_routes[:window["phase"]["planned"]]
        observed = lane_summary(window, routes, count, lambda op: op.get("connection_lane"))
        quickack = document(data, f"evidence/quickack-block-{index:03}-{period}.json")
        lane_counters(quickack["lanes"], observed, routes, sockets)
        check(period != "warmup" or not window["passed"] or all(x["successful"] > 0 for x in observed),
              "a registered physical lane was left cold")
        meta["lanes"] = observed
    final = document(data, "evidence/connections-final.json")
    physical_binding(final, key, count, "final physical receipt")
    check(final["passed"] is True and socket_rows(final["lanes"], count) == sockets,
          "physical connection changed before final receipt")
    output["connections"] = [dict(slot=s,lane=l,generation=g,inode=i) for (s,l),(g,i) in sorted(sockets.items())]
    return output


def audit_case(work, historical, spec, registration, reg_pin):
    tag, count = spec["tag"], spec["connections_per_slot"]
    summary = {k: spec[k] for k in ("tag", "connections_per_slot", "rate_percent", "profile", "order")}
    path, side = work / "runs" / (tag + ".tar.gz"), work / "runs" / (tag + ".json")
    if not path.is_file():
        check(not side.exists(), "orphan sidecar")
        return dict(summary, status="unissued")
    data = rate.load(path)
    stamp = document(data, "receipt.json")
    pin = rate.file_sha(path)
    check(json.loads(side.read_bytes()) == dict(receipt=stamp, bytes=path.stat().st_size,
              files=len(data)+1, sha256=pin), "outer archive checksum, byte count or receipt")
    check(all(stamp[k] == spec[k] for k in ("tag", "order", "profile", "rate_percent", "rate"))
          and stamp["build"] == "conn01" and stamp["family"] == "buffer" and stamp["mode"] == "legacy"
          and stamp["shape"] == "full" and stamp["mask"] == "off" and stamp["barrier"] is False
          and stamp["scope"] == "local_loopback" and stamp["qualification"] is False
          and stamp["registration_sha256"] == reg_pin and not stamp["buffer_faults"], "wrong run context")
    count_field(stamp, count, "receipt")
    check(all(stamp[k] == registration[k] for k in PINS)
          and rate.sha(data["runner.py.txt"]) == registration["runner_sha256"], "binary or controller pin")
    check(datetime.fromisoformat(registration["registered"]) <= datetime.fromisoformat(stamp["started"]) <=
          datetime.fromisoformat(stamp["finished"]), "registration timestamp or chronology")
    summary.update(archive_sha256=pin, files=len(data)+1, started=stamp["started"], finished=stamp["finished"])
    complete = stamp["exit_code"] == 0
    if "evidence/verdict.json" not in data:
        check(not complete and not any(rate.BLOCK.fullmatch(n) for n in data), "unsealed native evidence")
        return dict(summary, status="controller_stop", observed_rate=None)
    check((not complete or (stamp["native_exit"] == 0 and stamp["placement_handshakes"] == 2))
          and stamp["registration_exit"] == 0, "controller or native exit")
    env = document(data, "launch.json")["env"]
    check(env["HC_OD7_RATE_PERCENT"] == "100" and env["HC_OD7_CONNECTIONS_PER_SLOT"] == str(count),
          "launch configuration")
    key = rate.sha(data["reference.json"])
    ref = document(data, "reference.json")
    check(key == spec["reference_sha256"] and ref["build"] == {
        "harness_sha256": registration["harness_sha256"], "daemon_sha256": registration["server_sha256"]},
        "wrong native reference or build")
    result = inspect(data, historical, spec["order"], key, count, complete)
    return dict(summary, **result)


def audit(work, historical, registration_path):
    reg_bytes = registration_path.read_bytes()
    registration = json.loads(reg_bytes)
    cases = check_registration(registration)
    check({x.name for x in (work / "runs").iterdir()} <= {s["tag"] + ext for s in cases
          for ext in (".json", ".tar.gz")}, "unexpected primary files")
    references = {order: rate.verified_previous(historical, "off", order, "full") for order in rate.ORDERS}
    reg_pin = rate.sha(reg_bytes)
    rows = [audit_case(work, references[s["order"]], s, registration, reg_pin) for s in cases]
    time_order = [x for x in rows if "started" in x]
    check(all(datetime.fromisoformat(a["finished"]) <= datetime.fromisoformat(b["started"])
              for a,b in zip(time_order,time_order[1:])), "campaign overlap or reordering")
    verdicts = {str(n): dict(Counter(x["status"] for x in rows if x["connections_per_slot"] == n)) for n in (1, 2)}
    return dict(rows=rows, statuses=verdicts, qualification=False, registration_sha256=reg_pin,
                original_control_admitted=verdicts["1"].get("verified",0) == 4)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work", type=Path)
    cli.add_argument("historical", type=Path)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--registration", type=Path)
    args = cli.parse_args()
    result = audit(args.work, args.historical, args.registration or args.work/"registration.json")
    with args.out.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result, out, sort_keys=True, indent=2, ensure_ascii=False)
        out.write("\n")
    for row in result["rows"]:
        print(row["tag"], row["status"], row.get("p99_passed"), row.get("cpu_totals"))


if __name__ == "__main__":
    main()

"""Verify one local S2 C4 block from primary fixture evidence."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys

PRIME = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PRIME / "c4"))
from reader import private_readers, require, verify_four_slots

sys.path.insert(0, str(PRIME / "clean/order176b"))
from sdk_order import check_boundary

COUNTS = {(271, 1024): "calibration", (1024, 12288): "policy_comparison"}
PHASES = ("warmup", "measurement")
ROLES = ("F0", "F1", "L2")
SDK_LIMIT_NS = 1_200_000


def depth(intervals, boundary, elapsed):
    """Integrate observed depth at each level, splitting at the issue window."""
    events = Counter({0: 0, boundary: 0, elapsed: 0})
    for start, finish in intervals:
        require(0 <= start <= finish <= elapsed, "invalid depth interval")
        events[start] += 1
        events[finish] -= 1
    active = previous = 0
    hist = {"window_ns": [0] * 5, "drain_ns": [0] * 5}
    for stamp, change in sorted(events.items()):
        hist["window_ns" if stamp <= boundary else "drain_ns"][active] += stamp - previous
        active += change
        require(0 <= active <= 4, "actual depth exceeded C4")
        previous = stamp
    require(active == 0, "depth did not settle to zero")
    return hist


def latency_metrics(attempts, pair, label):
    scheduled = [row["primary"]["reply_ns"] - row["scheduled_ns"] for row in attempts]
    sdk = [row["primary"]["reply_ns"] - row["primary"]["start_ns"] for row in attempts]
    require(sdk, f"{label}: no GET attempts")
    sdk_p99 = pair.nearest_rank(sdk, 99)
    return dict(count=len(sdk), reply_from_schedule_p99_ns=pair.nearest_rank(scheduled, 99),
                reply_from_sdk_p99_ns=sdk_p99, sdk_p99_ge_1200000=sdk_p99 >= SDK_LIMIT_NS,
                sdk_ge_1200000=sum(value >= SDK_LIMIT_NS for value in sdk))


def check_phase(rows, plan, count, size, label):
    pair, _ = private_readers(size)
    require(rows["schema_version"] == 1, f"{label}: unexpected measurement schema")
    continuous = verify_four_slots(rows, count, size, label)
    ledger = pair.verify_block_ledger(rows, "c4", count, label, plan)
    require(ledger["status"] == "verified", f"{label}: unsuccessful ledger")
    groups = {role: [] for role in ("all", *ROLES)}
    for row in rows["phase"]["attempts"]:
        groups["all"].append(row)
        groups[ROLES[row["owner_slot"]]].append(row)
    metrics = {role: latency_metrics(attempts, pair, f"{label}/{role}") for role, attempts in groups.items()}
    reaped = {reap["id"]: reap["reaped_ns"] for reap in rows["reaps"]}
    boundary, elapsed = rows["window_end_ns"], rows["phase"]["elapsed_ns"]
    depths = {
        "admitted_until_reaped": depth([(row["permit_ns"], reaped[row["id"]])
                                        for row in groups["all"]], boundary, elapsed),
        "worker_until_done": depth([(row["worker_start_ns"], row["done_ns"])
                                     for row in groups["all"]], boundary, elapsed),
        "sdk_until_reply": depth([(row["primary"]["start_ns"], row["primary"]["reply_ns"])
                                   for row in groups["all"]], boundary, elapsed),
    }
    return dict(continuous=continuous, ledger=ledger, metrics=metrics, depths=depths)


def check_s2(admission):
    s2 = admission["Ok"]
    require(s2["profile"] == "clean-s2" and s2["order"] == [2, 0, 1], "wrong S2 profile/order")
    roster = s2["roster"]
    members, nonce, parent = (roster[key] for key in ("members", "id", "parent"))
    require(re.fullmatch(r"[a-f0-9]{32}", nonce) and type(parent) is int and parent > 0
            and [member["slot"] for member in members] == [0, 1, 2], "invalid S2 roster")
    pids = [member["pid"] for member in members]
    require(all(type(pid) is int and pid > 0 for pid in pids)
            and len({parent, *pids}) == 4, "duplicate or invalid S2 process")
    proofs = {}
    for member in members:
        slot = member["slot"]
        require(type(slot) is int and type(member["start"]) is int and member["start"] > 0,
                "invalid S2 incarnation")
        proof = dict(member, id=nonce, parent=parent)
        proofs.update({f"ready-{slot}.json": proof, f"release-tick-{slot}.json": proof})
        if slot == 2:
            proofs["release-campaign-2.json"] = proof
    require(s2["proofs"] == proofs, "missing or wrong S2 process proof")
    processes = [dict(pid=parent, role="generator", slot=None)]
    processes.extend(dict(pid=pid, role="member", slot=slot) for slot, pid in enumerate(pids))
    return processes


def check_contract(entry, plan, name, size, stage, phase, pair, endpoints):
    block, contract = entry["block"], entry["contract"]
    dispatch = block["dispatch"]
    slots = plan["slots"]
    require(block["name"] == name and block["count"] == len(slots)
            and block["phase"] == plan["phase"] == "h4-ax42"
            and block["prefix"] is (phase == "warmup"), f"{name}: wrong phase contract")
    require(dispatch["arm"] == {"generator": "c4", "marked": False}
            and dispatch["kind"] == "owner_get" and dispatch["stage"] == stage
            and dispatch["mode"] == "closed" and dispatch["limit"] == 4
            and dispatch["rate"] is None and dispatch["payload_bytes"] == size
            and dispatch["load_source"] == "closed_replenishment"
            and dispatch["sdk_request_stages_observed"] is False
            and dispatch.get("server_request_events_observed", False) is False
            and dispatch.get("observation_sensors", "off") == "off", f"{name}: wrong C4 dispatch")
    keys, ids = [], ([], [], [])
    for slot in slots:
        require(all(type(slot[key]) is int for key in ("id", "owner", "endpoint", "use_index"))
                and all(type(value) is int for value in slot["partitions"]), f"{name}: noninteger plan ID")
        keys.append(plan["keys"][slot["partitions"][0]][0])
        ids[slot["endpoint"]].append(slot["id"])
    columns = ("id", "owner", "endpoint", "partitions", "operation", "use_index", "predecessors")
    canonical_block = {key: block[key] for key in ("name", "phase", "count", "prefix", "dispatch")}
    canonical_dispatch = dict(sorted(dispatch.items()))
    canonical_block["dispatch"] = canonical_dispatch
    canonical_slots = [{key: slot[key] for key in columns} for slot in slots]
    require(contract["ordered_keys_sha256"] == pair.compact_sha(keys)
            and contract["ordered_endpoints_sha256"] == pair.compact_sha(
                [endpoints[slot["endpoint"]] for slot in slots])
            and contract["schedule_sha256"] == pair.compact_sha([canonical_block, canonical_slots])
            and contract["terminal_ids_by_endpoint"] == [group[-1] for group in ids]
            and contract["k_histogram_by_endpoint"] == [
                Counter(str(b - a) for a, b in zip(group, group[1:])) for group in ids
            ],
            f"{name}: workload contract differs from plan")


def cpu_samples(block, pair, processes, hz, label):
    rows = block["phase"]["attempts"]
    window, elapsed = block["window_end_ns"], block["phase"]["elapsed_ns"]
    counts = dict(combined=len(rows), window=sum(row["done_ns"] <= window for row in rows))
    counts["drain"] = counts["combined"] - counts["window"]
    durations = dict(combined=elapsed, window=window, drain=elapsed - window)
    result = pair.verify_block_cpu(block["resources"], processes, hz, durations, counts, label)
    for part, entries in result.items():
        members = [entry["cpu_ns_per_completion"] for entry in entries[1:]]
        result[part] = dict(processes=entries, cluster_cpu_ns_per_completion=
                            sum(members) if None not in members else None)
    return result


def check_map(roster, owners, placement, map_sha, pair):
    ports, names = roster["ports"], roster["identities"]
    require(len(ports) == len(set(ports)) == 12
            and all(type(port) is int and 0 < port <= 65535 for port in ports)
            and names == [f"member-127-0-0-1-{port}" for port in ports[:3]],
            "invalid fixed owner roster")
    require(min(range(3), key=lambda slot: max(1, pair.fnv1a64(names[slot].encode()))) == 2
            and placement["leader"]["node_id"] == names[2]
            and [member["node_id"] for member in placement["members"]] == names,
            "fixed member identities or leader differ")
    expected = []
    for partition in range(271):
        prefix = f"partition-{partition}".encode() + b"\xff"
        primary, backup, _ = sorted(range(3), reverse=True, key=lambda slot: (
            pair.fnv1a64(prefix + names[slot].encode()), names[slot]))
        expected.append(dict(primary=primary, backup=backup))
    require(owners == expected and map_sha == pair.compact_sha([
        "od7-fixed-owners-v1", dict(ports=ports, identities=names), 2, expected]),
        "fixed rendezvous map differs")
    return [f"127.0.0.1:{port}" for port in ports[9:]]


def check_block(folder, policy, size, warmup, measured, index=0, previous_ack=None):
    require(policy in {"B", "E"} and size in {128, 4096} and (warmup, measured) in COUNTS,
            "unknown C4 block parameters")
    require(type(index) is int and index >= 0, "invalid C4 block index")
    folder = Path(folder)
    pair, _ = private_readers(size)
    hashes = {}

    def raw(name):
        blob = (folder / name).read_bytes()
        hashes[name] = hashlib.sha256(blob).hexdigest()
        return blob

    def read(name):
        return pair.read_json(raw(name))

    local = read("local.json")
    local_sha = hashes["local.json"]
    require(local["local_loopback"] is True and local["diagnostic_only"] is True
            and local["qualification"] is False and local["limit"] == 4
            and local["policy"] == policy and local["payload_bytes"] == size
            and local["rate"] is None and local["network"] == "loopback"
            and local["netem"] is local["grid_verified"] is False
            and local["block_index"] == index, "wrong local diagnostic profile")
    map_sha = local["map_sha256"]
    require(re.fullmatch(r"[a-f0-9]{64}", map_sha), "invalid reference owner digest")
    require(read("preload.json") == {"Ok": 271}, "incomplete preload")
    initial = read("s2-admission.json")
    require(read("s2-final.json") == initial, "S2 proof changed")
    processes = check_s2(initial)
    bounds = [read(f"owners-{boundary}.json") for boundary in
              ("initial", "preload", "before", "before-issue", "after")]
    owners = bounds[0]["Ok"]["observation"]["owners"]
    require(all(type(row[key]) is int and row[key] in range(3) for row in owners
                for key in ("primary", "backup"))
            and all(row["primary"] != row["backup"] for row in owners), "invalid primary/backup slots")
    reference = dict(map_sha256=map_sha, leader_slot=2, owners=owners)
    previous_seq = [0, 0, 0]
    contracts = read("contracts-before.json")
    require(contracts == read("contracts-after.json") and len(contracts) == 2, "changed phase contracts")
    stage = COUNTS[warmup, measured]
    orders = {"calibration": {"ABBA"}, "policy_comparison": {"ABBABAAB", "BAABABBA"}}
    require(local["stage"] == stage and local["order"] in orders[stage]
            and index < len(local["order"]), "wrong fixed phase and block order")
    plans = []
    for phase, count in zip(PHASES, (warmup, measured)):
        file = "warmup-plan.json" if phase == "warmup" else "plan.json"
        plan, _ = pair.verify_shared_get_plan(raw(file), count)
        require(hashes[file] == local[phase], f"{phase}: plan is not bound to the local reference")
        require(plan["placement"]["primary"] == [row["primary"] for row in owners],
                f"{phase}: GET plan differs from owner map")
        plans.append(plan)
    require(plans[0]["placement"] == plans[1]["placement"] and plans[0]["keys"] == plans[1]["keys"]
            and plans[0]["slots"] == plans[1]["slots"][:warmup], "warmup is not original ID prefix")
    endpoints = check_map(local["roster"], owners, plans[1]["placement"], map_sha, pair)
    for boundary in bounds:
        seq = check_boundary(boundary, plans[1], reference)
        require(all(type(n) is int and p <= n for p, n in zip(previous_seq, seq)), "owner sequence regressed")
        previous_seq = seq
    if previous_ack is None:
        previous_ack = {}
    phases = {}
    stamp = dict(schema_version=2, quickack_variant=policy, reference_sha256=local_sha, map_sha256=map_sha)
    for phase, count, plan, contract in zip(PHASES, (warmup, measured), plans, contracts):
        name = f"block-{index:03d}-{phase}"
        check_contract(contract, plan, name, size, stage, phase, pair, endpoints)
        require(contract["block"]["dispatch"]["label"] == local["order"][index],
                f"{phase}: wrong block arm")
        require(read(f"{phase}-issue.json") is None, f"{phase}: fixture reported an issue")
        block = read(f"{phase}.json")
        checked = check_phase(block, plan, count, size, phase)
        ack = read(f"quickack-{name}.json")
        counters = previous_ack.copy()
        checked["quickack"] = pair.fixed_quickack(ack, stamp, plan["slots"], name, counters, phase)
        checked["cpu"] = cpu_samples(block, pair, processes, local["clk_tck"], phase)
        starts = [member["start"] for member in initial["Ok"]["roster"]["members"]]
        cpu_processes = checked["cpu"]["combined"]["processes"]
        require([entry["process_start_ticks"] for entry in cpu_processes[1:]] == starts,
                f"{phase}: CPU member incarnation differs from S2")
        previous_ack.update(counters)
        phases[phase] = checked
    result = read("result.json")
    require(result["passed"] is True and result["qualification"] is False
            and result["diagnostic_only"] is True and result["index"] == index
            and result["position"] == local["position"]
            and result["local_reference_sha256"] == local_sha, "wrong outcome receipt")
    return dict(status="verified", scope="local_loopback", qualification=False,
                policy=policy, payload_bytes=size, index=index,
                phases=phases, evidence_sha256=hashes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("policy", choices=("B", "E"))
    parser.add_argument("size", type=int, choices=(128, 4096))
    parser.add_argument("warmup", type=int, choices=(271, 1024))
    parser.add_argument("measured", type=int, choices=(1024, 12288))
    parser.add_argument("output", type=Path)
    parser.add_argument("--index", type=int, default=0)
    args = parser.parse_args()
    evidence, output = args.evidence.resolve(), args.output.resolve()
    require(evidence != output and evidence not in output.parents, "output would modify source evidence")
    output.mkdir(parents=True, exist_ok=False)
    try:
        result = check_block(evidence, args.policy, args.size, args.warmup, args.measured, index=args.index)
    except (ValueError, KeyError, TypeError, IndexError, OSError) as exc:
        result = dict(status="rejected", reason=str(exc))
    with (output / "check.json").open("x", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(result["status"] + (f": {result['reason']}" if "reason" in result else ""))
    return 0 if result["status"] == "verified" else 1


if __name__ == "__main__":
    sys.exit(main())

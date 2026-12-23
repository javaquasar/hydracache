"""Verify the native §177 plan export against the pinned §175в owner GET inputs."""

import argparse
from collections import Counter
import csv
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
import tarfile

from matrix import MAP, ROOT, SECTION, need, roster, save

sys.path.insert(0, str(ROOT / "scripts/imap"))
from od7_verify_h32 import PARTITIONS, fixture_partition, fnv1a64

REFERENCE = SECTION / "section-175c/s2-175c-be/attempts/comparison-e-linux-1/archive/evidence.tar.gz"
REFERENCE_SHA256 = "0b61f9d21ebaf4eee0213053877e0660ab7c79264544ab1a8023a621f09613a4"
SEED = 75007
PHASE = "h4-ax42"


def compact_sha(value):
    return sha256(json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def read_json(raw, label):
    def object_pairs(pairs):
        result = dict(pairs)
        need(len(result) == len(pairs), f"{label}: duplicate JSON member")
        return result

    def reject_constant(token):
        raise ValueError(f"{label}: invalid JSON constant {token}")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=object_pairs, parse_constant=reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label}: invalid JSON: {error}") from error


def equal(actual, expected, label):
    need(type(actual) is type(expected), f"{label}: wrong JSON type")
    if isinstance(expected, dict):
        need(actual.keys() == expected.keys(), f"{label}: missing {sorted(expected.keys() - actual.keys())}, "
             f"unexpected {sorted(actual.keys() - expected.keys())}")
        for key, value in expected.items():
            equal(actual[key], value, f"{label}.{key}")
    elif isinstance(expected, list):
        need(len(actual) == len(expected), f"{label}: expected {len(expected)} items, got {len(actual)}")
        for index, value in enumerate(expected):
            equal(actual[index], value, f"{label}[{index}]")
    else:
        need(actual == expected, f"{label}: expected {expected!r}, got {actual!r}")


def reference_placement(path):
    raw = Path(path).read_bytes()
    need(sha256(raw).hexdigest() == REFERENCE_SHA256, "historical placement archive SHA-256 differs")
    with tarfile.open(fileobj=BytesIO(raw), mode="r:gz") as archive:
        def read(name):
            with archive.extractfile(name) as file:
                return read_json(file.read(), name)

        reference = read("evidence/owners-reference.json")["reference"]
        plan = read("evidence/plan.json")
    names = reference["roster"]["identities"]
    ports = reference["roster"]["ports"]
    need(len(ports) == len(set(ports)) == 12 and names == [f"member-127-0-0-1-{p}" for p in ports[:3]],
         "historical owner identities differ")
    leader_slot = min(range(3), key=lambda slot: max(1, fnv1a64(names[slot].encode())))
    owners = []
    for partition in range(PARTITIONS):
        prefix = f"partition-{partition}".encode() + b"\xff"
        primary, backup, _ = sorted(range(3), reverse=True, key=lambda slot: (
            fnv1a64(prefix + names[slot].encode()), names[slot]))
        owners.append(dict(primary=primary, backup=backup))
    owner_sha = compact_sha(["od7-fixed-owners-v1", dict(ports=ports, identities=names), leader_slot, owners])
    equal(reference["owners"], owners, "historical rendezvous owners")
    need(owner_sha == reference["map_sha256"] == MAP and leader_slot == reference["leader_slot"] == 2,
         "historical map or leader differs")
    raw_placement = plan["placement"]
    members = [dict(node_id=name, generation=member["generation"]) for name, member in
               zip(names, raw_placement["members"])]
    raw_leader = raw_placement["leader"]
    leader = dict(node_id=names[leader_slot], term=1, epoch=raw_leader["epoch"])
    need(all(type(member["generation"]) is int and member["generation"] > 0 for member in members)
         and type(leader["epoch"]) is int and leader["epoch"] > 0, "invalid historical placement incarnation")
    placement = dict(members=members, leader=leader, primary=[owner["primary"] for owner in owners])
    equal(raw_placement, placement, "historical placement")
    equal([plan[field] for field in ("family", "route", "phase", "seed")],
          ["read", "owner", PHASE, SEED], "historical get workload")
    return placement, ports[9:], leader_slot


def original_workload(placement, endpoint_ports):
    seed_frame = SEED.to_bytes(8, "big")
    order = sorted(range(PARTITIONS), key=lambda part: (fnv1a64(part.to_bytes(4, "big") + seed_frame), part))
    slots = []
    for get_id in range(max(row.operations_per_block for row in roster())):
        part = order[get_id % PARTITIONS]
        owner = placement["primary"][part]
        slots.append(dict(id=get_id, owner=owner, endpoint=owner, partitions=[part], operation="get",
                          use_index=get_id // PARTITIONS, predecessors=[]))
    endpoints = [f"127.0.0.1:{endpoint_ports[slot['endpoint']]}" for slot in slots]
    return slots, endpoints


def keys_for(size):
    keys, missing = [None] * PARTITIONS, PARTITIONS
    prefix = f"od7-h32-{SEED}-read-owner-{size}-{PHASE}"
    for candidate in range(400_000):
        key = f"{prefix}-{candidate}"
        part = fixture_partition(key)
        if keys[part] is None:
            keys[part] = [key]
            missing -= 1
            if not missing:
                return keys
    raise ValueError(f"{size}: incomplete fixture key search")


def plan_for(placement, keys, slots, endpoints, size, count):
    planned = slots[:count]
    ids = [[], [], []]
    for slot in planned:
        ids[slot["endpoint"]].append(slot["id"])
    need(all(ids), "plan omits an endpoint")
    plan = dict(family="read", route="owner", payload_bytes=size, seed=SEED, phase=PHASE,
                placement=placement, keys=keys, slots=planned)
    contract = dict(ordered_keys_sha256=compact_sha([keys[slot["partitions"][0]][0] for slot in planned]),
                    ordered_endpoints_sha256=compact_sha(endpoints[:count]),
                    k_histogram_by_endpoint=[
                        dict(Counter(str(next_id - prev_id) for prev_id, next_id in zip(group, group[1:])))
                        for group in ids],
                    terminal_ids_by_endpoint=[group[-1] for group in ids])
    return compact_sha(plan), contract


def expected_rows(placement, ports):
    slots, endpoints = original_workload(placement, ports)
    keys = {size: keys_for(size) for size in {r.payload_bytes for r in roster()}}
    plans, contracts, documents = {}, {}, {}
    for row in roster():
        counts = dict(warmup=row.warmup_operations, measurement=row.operations_per_block)
        size = row.payload_bytes
        stage = {"cal": "calibration", "full": "policy_comparison"}[row.phase]
        for count in counts.values():
            if (size, count) not in plans:
                plans[size, count] = plan_for(placement, keys[size], slots, endpoints, size, count)
        entries = []
        for index, label in enumerate(row.order):
            for phase, count in counts.items():
                # Rust uses sorted keys in its dispatch Value and struct-field order for Block and Slot.
                dispatch = dict(arm=dict(generator="c4", marked=False), grid_cpus=["1", "2", "3"],
                                kind="owner_get", label=label, limit=4, load_source="closed_replenishment",
                                mode="closed", namespace_isolated=True, observation_sensors="off", pacer_cpu=4,
                                payload_bytes=size, rate=None, sdk_request_stages_observed=False,
                                server_request_events_observed=False, stage=stage)
                block = dict(name=f"block-{index:03}-{phase}", phase=PHASE, count=count, prefix=phase == "warmup",
                             dispatch=dict(sorted(dispatch.items())))
                if (size, stage, index, label, phase) not in contracts:
                    contracts[size, stage, index, label, phase] = plans[size, count][1] | dict(
                        schedule_sha256=compact_sha([block, slots[:count]]))
                entries.append(dict(block=block, contract=contracts[size, stage, index, label, phase]))
        documents[row.attempt_id] = dict(
            position=row.attempt_id, policy=row.policy, payload_bytes=size, map_sha256=MAP, contracts=entries,
            qualification=False, local_plan_only=True, stand_authorized=False,
            warmup=plans[size, row.warmup_operations][0], measurement=plans[size, row.operations_per_block][0],
        )
    return documents


def load_export(folder, expected):
    paths = {path.name: path for path in Path(folder).iterdir()}
    wanted = {name + ".json" for name in expected}
    need(paths.keys() == wanted, f"plan export inventory: missing {sorted(wanted - paths.keys())}, "
         f"unexpected {sorted(paths.keys() - wanted)}")
    loaded, hashes = {}, {}
    for row in roster():
        position = row.attempt_id
        path = paths[position + ".json"]
        need(path.is_file() and not path.is_symlink(), f"{path.name}: expected a regular exported file")
        raw = path.read_bytes()
        document = read_json(raw, path.name)
        equal(document, expected[position], position)
        loaded[position] = document
        hashes[position] = sha256(raw).hexdigest()
    return loaded, hashes


def verify(folder, *, reference=REFERENCE):
    """Rebuild and compare the full native export. Return an offline plan verification record."""
    placement, ports, leader_slot = reference_placement(reference)
    expected = expected_rows(placement, ports)
    loaded, hashes = load_export(folder, expected)
    rows, phases, pairs = [], [], []
    ordered = roster()
    for row in ordered:
        document = loaded[row.attempt_id]
        rows.append(asdict(row) | dict(file_sha256=hashes[row.attempt_id], phase_count=len(document["contracts"]),
                                     warmup_sha256=document["warmup"], measurement_sha256=document["measurement"]))
        for index, entry in enumerate(document["contracts"]):
            block, contract = entry["block"], entry["contract"]
            phases.append(dict(ordinal=row.ordinal, attempt_id=row.attempt_id, policy=row.policy,
                               payload_bytes=row.payload_bytes, replicate=row.replicate, order=row.order,
                               block_index=index // 2, phase="warmup" if block["prefix"] else "measurement",
                               arm=block["dispatch"]["label"], count=block["count"],
                               ordered_keys_sha256=contract["ordered_keys_sha256"],
                               ordered_endpoints_sha256=contract["ordered_endpoints_sha256"],
                               schedule_sha256=contract["schedule_sha256"]))
    for first, second in zip(ordered[::2], ordered[1::2]):
        b, e = (first, second) if first.policy == "B" else (second, first)
        comparable = ("payload_bytes", "map_sha256", "warmup", "measurement", "contracts")
        equal({key: loaded[b.attempt_id][key] for key in comparable},
              {key: loaded[e.attempt_id][key] for key in comparable}, f"{b.attempt_id}/{e.attempt_id}")
        pairs.append(dict(b_attempt=b.attempt_id, e_attempt=e.attempt_id, phase=b.phase, replicate=b.replicate,
                          payload_bytes=b.payload_bytes, order=b.order, phase_count=2 * len(b.order), matched=True))
    return dict(passed=True, local_plan_only=True, stand_authorized=False, runtime_placement_verified=False,
                qualification=False, position_count=len(rows), phase_count=len(phases), pairs=pairs, rows=rows,
                phases=phases, reference_sha256=REFERENCE_SHA256, placement_plan=dict(map_sha256=MAP,
                    leader_slot=leader_slot, leader=placement["leader"], members=placement["members"],
                    primary=placement["primary"], endpoint_ports=ports, grid_cpus=[1, 2, 3], pacer_cpu=4))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export_folder", type=Path)
    parser.add_argument("new_output_dir", type=Path)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    args = parser.parse_args()
    result = verify(args.export_folder, reference=args.reference)
    args.new_output_dir.mkdir()
    save(args.new_output_dir / "verification.json", result)
    with (args.new_output_dir / "phases.csv").open("x", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(result["phases"][0]))
        writer.writeheader()
        writer.writerows(result["phases"])
    print(f"Verified {result['position_count']} positions, {result['phase_count']} phases, and {len(result['pairs'])} B/E pairs")


if __name__ == "__main__":
    main()

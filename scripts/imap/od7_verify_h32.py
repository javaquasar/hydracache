"""Recheck the H3.2 schedule and loopback evidence without a cluster."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path


PARTITIONS = 271
FAMILIES = ("read", "write", "conditional", "bulk_group")
ROUTES = ("owner", "non_owner")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def fnv1a64(frame):
    value = 0xcbf29ce484222325
    for byte in frame:
        value = ((value ^ byte) * 0x100000001b3) & 0xffffffffffffffff
    return value


def fixture_partition(key):
    # Independent encoding of the namespace used by fixture_imap_scope().
    raw = key.encode("utf-8")
    frame = b"HCRK075\0\0\0\0\x04w10i\0\0\0\x03hc2"
    frame += (1).to_bytes(8, "big") + len(raw).to_bytes(4, "big") + raw
    return fnv1a64(frame) % PARTITIONS


def verify_key_assignments(keys, width):
    require(len(keys) == PARTITIONS, "partition roster")
    require(all(len(group) == width for group in keys), "key count")
    require(len({key for group in keys for key in group}) == PARTITIONS * width, "duplicate key")
    mismatches = []
    for partition, group in enumerate(keys):
        for position, key in enumerate(group):
            assigned = fixture_partition(key)
            if assigned != partition:
                mismatches.append(f"set {partition} key {position}: computes partition {assigned}")
    require(not mismatches, "key partition mismatch: " + "; ".join(mismatches))
    return len(keys) * width


def verify_plan(raw, count):
    plan = json.loads(raw)
    owner_by_partition = plan["placement"]["primary"]
    keys, slots = plan["keys"], plan["slots"]
    family, route = plan["family"], plan["route"]
    bulk = family == "bulk_group"
    width = 8 if bulk else 1
    require(len(owner_by_partition) == PARTITIONS, "partition roster")
    require(len(slots) == count, "plan length")
    verify_key_assignments(keys, 2 if bulk else 1)
    seen = [0] * PARTITIONS
    last = {}
    owners = Counter()
    restores = 0
    for i, slot in enumerate(slots):
        partitions = slot["partitions"]
        require(slot["id"] == i, f"slot {i}: ID")
        require(len(partitions) == len(set(partitions)) == width, f"slot {i}: shape")
        require(all(0 <= p < PARTITIONS for p in partitions), f"slot {i}: partition ID")
        owner = slot["owner"]
        require(owner in range(3) and all(owner_by_partition[p] == owner for p in partitions),
                f"slot {i}: partition owner")
        require(slot["endpoint"] == (owner if route == "owner" else (owner + 1) % 3),
                f"slot {i}: endpoint")
        use_index = seen[partitions[0]]
        require(slot["use_index"] == use_index, f"slot {i}: key use")
        if family == "read":
            op = "get"
        elif family == "write":
            op = "delete" if use_index % 2 == 0 else "put"
        elif family == "conditional":
            op = "remove_and_restore" if i % 4 == 3 else "compare_and_set"
            restores += op == "remove_and_restore"
        else:
            op = "batch_put"
        require(slot["operation"] == op, f"slot {i}: operation")
        expected = sorted({last[p] for p in partitions if p in last})
        require(slot["predecessors"] == expected, f"slot {i}: predecessor")
        for p in partitions:
            seen[p] += 1
            if op != "get":
                last[p] = i
        owners[owner] += 1
    quotient, remainder = divmod(count * width, PARTITIONS)
    quotas = Counter(seen)
    require(quotas[quotient] == PARTITIONS - remainder
            and quotas[quotient + 1] == remainder, "partition quotas")
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "slots": count,
        "owner_slots": [owners[i] for i in range(3)],
        "partitions_used": sum(n > 0 for n in seen),
        "per_partition": dict(sorted(Counter(n * (2 if bulk else 1) for n in seen).items())),
        "restore_calls": restores,
    }


def verify_bulk_phase(plan, phase):
    require(phase["planned"] == 1 and phase["first_failure_id"] is None, "bulk phase")
    row, = phase["attempts"]
    require(row["issue"] is None and row["primary"]["issue"] is None, "bulk operation")
    slot, = plan["slots"]
    items = row["batch_items"]
    epoch = plan["placement"]["leader"]["epoch"]
    require(len(items) == 16, "bulk receipts")
    previous = {}
    for i, item in enumerate(items):
        partition = slot["partitions"][i // 2]
        require(item["id"] == item["received_id"] == i + 1, "bulk receipt ID")
        require(item["expected_partition"] == item["partition"] == partition, "bulk partition")
        require(item["applied"] and item["state"] == "Confirmed" and item["epoch"] == epoch
                and item["topology_epoch"] in (0, epoch) and item["issue"] is None,
                "bulk applied evidence")
        require(item["version"] > previous.get(partition, 0), "bulk apply order")
        previous[partition] = item["version"]
    return len(items)


def replay(plans, loopback):
    matrix = {}
    for family in FAMILIES:
        for route in ROUTES:
            for size in (128, 4096):
                name = f"{family}-{route}-{size}"
                raw = (plans / f"{name}.json").read_bytes()
                plan = json.loads(raw)
                require((plan["family"], plan["route"], plan["payload_bytes"], plan["seed"])
                        == (family, route, size, 75007), f"{name}: identity")
                matrix[name] = verify_plan(raw, 10_000)
    receipts = {}
    for route in ROUTES:
        raw = (loopback / f"bulk-{route}-plan.json").read_bytes()
        verify_plan(raw, 1)
        plan = json.loads(raw)
        require(plan["route"] == route and plan["family"] == "bulk_group", "bulk route")
        phase = json.loads((loopback / f"bulk-{route}-phase.json").read_bytes())
        receipts[route] = verify_bulk_phase(plan, phase)
    point_calls = 0
    restores = 0
    for family in FAMILIES[:3]:
        raw = (loopback / f"{family}-plan.json").read_bytes()
        expected = verify_plan(raw, 272)
        plan = json.loads(raw)
        phase = json.loads((loopback / f"{family}-phase.json").read_bytes())
        require(phase["planned"] == len(phase["attempts"]) == 272
                and phase["first_failure_id"] is None, f"{family}: point phase")
        prior_done = {}
        n_restore = 0
        for slot, row in zip(plan["slots"], phase["attempts"]):
            require(row["id"] == slot["id"] and row["owner_slot"] == slot["owner"],
                    f"{family}: execution identity")
            require(row["issue"] is None and row["primary"]["issue"] is None
                    and row["primary"]["reply_ns"] <= row["done_ns"], f"{family}: primary")
            require(all(prior_done[p] <= row["key_ready_ns"] for p in slot["predecessors"]),
                    f"{family}: predecessor time")
            if row["restore"]:
                n_restore += 1
                require(row["restore"]["issue"] is None and
                        row["restore"]["reply_ns"] <= row["key_return_ns"], "restore completion")
            prior_done[slot["id"]] = row["done_ns"]
        require(n_restore == expected["restore_calls"], f"{family}: restore count")
        restores += n_restore
        point_calls += len(phase["attempts"])
    verdict = json.loads((loopback / "loopback-verdict.json").read_bytes())
    require(verdict == {"passed": True, "planned_bulk_calls": 2, "readback_keys": 32,
                        "point_calls": point_calls}, "loopback readback verdict")
    return {"matrix": matrix, "loopback": {"bulk_receipts": receipts, "point_calls": point_calls,
                                            "restore_calls": restores, "readback_keys": 32}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plans", type=Path)
    parser.add_argument("loopback", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(replay(args.plans, args.loopback), indent=2, sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"H3.2 evidence: {error}\n")


if __name__ == "__main__":
    main()

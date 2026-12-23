"""Rebuild P1 routes from the sealed §215 pages and the Rust schedule specification."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import struct


ROOT = Path(__file__).resolve().parents[4]
EMPTY = ROOT / "target/od7-pipeline-075/section-215/attempt-01"
MANIFEST_SHA = "a07d1c6600b7bb03157626a2d2d39cb0d6e9e41d6dec02835c0c473b182a94aa"
SEED = 75_007
PARTITIONS = 271
SIZES = (128, 4096)
CYCLE_EDGES = (270, 271, 541, 542)


def digest(raw):
    return sha256(raw).hexdigest()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate_json_field")
    return result


def read_map(attempt=EMPTY):
    manifest_raw = (attempt / "manifest.json").read_bytes()
    require(digest(manifest_raw) == MANIFEST_SHA, "empty_manifest_pin")
    manifest = json.loads(manifest_raw, object_pairs_hook=unique_fields)
    prefix_raw = (attempt / "P/prefix.json").read_bytes()
    require(digest(prefix_raw) == manifest["P/prefix.json"], "empty_prefix_pin")
    prefix = json.loads(prefix_raw, object_pairs_hook=unique_fields)
    require(prefix["issued_gets"] == prefix["issued_r9"] == 0, "empty_prefix_activity")
    require(len(prefix["snapshots"]) == 2, "empty_snapshot_count")
    snapshots = []
    for snapshot in prefix["snapshots"]:
        require(len(snapshot["pages"]) == 3, "r11_participant_count")
        primary = {}
        backup = {}
        for slot, pages in enumerate(snapshot["pages"]):
            cursor = 0
            for page in pages:
                require(len(page["partitions"]) == min(64, PARTITIONS - cursor),
                        "r11_page_width")
                for row in page["partitions"]:
                    require(row["id"] == cursor and row["state"] == "empty"
                            and row["certified_version"] == 0, "empty_r11_row")
                    for field, role in (("local_primary", primary), ("local_backup", backup)):
                        require(type(row[field]) is bool, "r11_owner_flag")
                        if row[field]:
                            require(cursor not in role, "r11_owner_duplicate")
                            role[cursor] = slot
                    cursor += 1
                require(page["next_after"] == (None if cursor == PARTITIONS else cursor - 1),
                        "r11_page_cursor")
            require(cursor == PARTITIONS, "r11_partition_count")
        require(primary.keys() == backup.keys() == set(range(PARTITIONS))
                and all(primary[p] != backup[p] for p in primary), "r11_owner_coverage")
        snapshots.append((primary, backup))
    require(snapshots[0] == snapshots[1], "empty_r11_changed")
    connections = prefix["connection_open"]["connections"]
    require([row["slot"] for row in connections] == [0, 1, 2], "sdk_slot_order")
    generations = tuple(row["connection_generation"] for row in connections)
    require(generations == (75_001, 75_002, 75_003), "empty_generation_pin")
    return snapshots[0][0], generations


def fnv(raw):
    value = 0xCBF29CE484222325
    for byte in raw:
        value = ((value ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return value


def partition_order():
    return sorted(range(PARTITIONS), key=lambda p: (fnv(struct.pack(">IQ", p, SEED)), p))


def framed(raw):
    return struct.pack(">I", len(raw)) + raw


def keys_for(size):
    prefix = b"HCRK075\0" + framed(b"w10i") + framed(b"hc2") + struct.pack(">Q", 1)
    keys = {}
    for candidate in range(400_000):
        key = f"od7-h32-{SEED}-read-owner-{size}-planned-{candidate}".encode()
        partition = fnv(prefix + framed(key)) % PARTITIONS
        keys.setdefault(partition, key.decode())
        if len(keys) == PARTITIONS:
            return keys
    raise ValueError("key_search_exhausted")


def cycles(primary, generations):
    result = {}
    for size in SIZES:
        keys = keys_for(size)
        value_sha = digest(struct.pack(">QQ", SEED, 0) + bytes(size - 16))
        result[size] = [
            dict(partition=p, slot=primary[p], generation=generations[primary[p]],
                 key_sha256=digest(keys[p].encode()), value_sha256=value_sha)
            for p in partition_order()
        ]
    return result


def audit_handoff(phase, evidence):
    """Reconcile a stopped handoff against the issuer and the actual callback log."""
    require(phase["stop_reason"] == "external_stop" and type(phase["first_stop_ns"]) is int,
            "handoff_stop_missing")
    require(type(evidence) is dict and evidence.keys() == {"rows", "observed_entries"},
            "handoff_sidecar_missing")
    attempts, rows, observed = phase["attempts"], evidence["rows"], evidence["observed_entries"]
    require(len(attempts) == len(rows) == phase["issued"], "handoff_admission_coverage")
    entries = {}
    for entry in observed:
        ident, at = entry["id"], entry["at_ns"]
        require(type(ident) is int and ident not in entries and type(at) is int,
                "handoff_callback_entry")
        entries[ident] = at
    unsettled = []
    for ident, (attempt, row) in enumerate(zip(attempts, rows, strict=True)):
        require(attempt["id"] == row["id"] == ident, "handoff_admission_id")
        marker, reply, done = (attempt[field] for field in ("sdk_start_ns", "reply_ns", "done_ns"))
        cutoff = phase["first_stop_ns"]
        called = entries.get(ident)
        require(attempt["scheduled_ns"] <= attempt["release_ns"] <= attempt["permit_ns"] <= cutoff,
                "handoff_admission_timing")
        require(marker is None or attempt["permit_ns"] <= marker <= cutoff, "handoff_sdk_timing")
        require(row["callback_ns"] == called, "handoff_callback_mismatch")
        require(called is None or (marker is not None and marker <= called <= cutoff),
                "handoff_callback_timing")
        if done is None:
            require(reply is None and attempt["outcome"] is None
                    and phase["windows"]["drain_end_ns"] is None, "handoff_unresolved")
            unsettled.append(ident)
            disposition = "unresolved"
        elif called is None:
            require(reply is None and attempt["outcome"] is None and cutoff <= done,
                    "handoff_cancelled")
            disposition = "cancelled_before_sdk" if marker is None else "cancelled_before_callback"
        else:
            require(reply is not None and called <= reply <= done and attempt["outcome"] == "ok",
                    "handoff_replied")
            disposition = "replied"
        require(row["disposition"] == disposition, "handoff_disposition")
    require(entries.keys() <= set(range(len(attempts))), "handoff_orphan_callback")
    return dict(status="stopped", issued=len(attempts), callbacks=len(entries),
                settled=len(attempts) - len(unsettled), unresolved=unsettled, rank=None)


def main():
    primary, generations = read_map()
    print("Source §215 manifest SHA-256", MANIFEST_SHA)
    print("Seed", SEED, "phase planned, partition count", PARTITIONS)
    print("Primary counts by slot", [Counter(primary.values())[slot] for slot in range(3)])
    print("Generations by slot", generations)
    for size, cycle in cycles(primary, generations).items():
        print("Payload bytes", size)
        for request_id in range(2 * PARTITIONS + 1):
            row = cycle[request_id % PARTITIONS]
            print(request_id, row["partition"], row["slot"], row["generation"],
                  row["key_sha256"], row["value_sha256"])


if __name__ == "__main__":
    main()

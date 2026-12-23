"""Verify native C1 receipt fields independently of the SDK and the exporter."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import statistics

FLOOR = 64 * 1024 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
VOLUMES = ("scratch", "evidence")
NATIVE_VALUE = "3bd2ea1cd7b8b30bc59cc5d988b072f8cf913e4f771b55d241664e8041023bf4"
NATIVE_ENDPOINTS = (
    "ac1c84272c6ec3f2aad2a1cda956f10471e59060ee8b8df7553c5cba3830f283",
    "bba5d9a0c39b5ffba88a77a248337dcb35b34c3bbea3a9ed0e706a4e6a40a134",
    "5899ff6f5dbe42742f184db00baec601f032e8b37da122e7b764478c83c62b4c",
)
OWNER_TABLE = Path(__file__).resolve().parent.parent / "local183/owners.json"
OWNER_TABLE_SHA256 = "c31ff32ce9783a554245eb8314722eb1a290751db764bc7ffc734edaaa124ce8"


def require(ok, label):
    if not ok:
        raise ValueError(label)


def uint(value):
    return type(value) is int and value >= 0


def digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def load(path):
    def pairs(items):
        result = dict(items)
        require(len(result) == len(items), "duplicate JSON key")
        return result

    return json.loads(path.read_bytes(), object_pairs_hook=pairs)


def resources(data, passed):
    require(set(data) == {"before", "after", "sampled_peak"}, "resources")
    require(data["sampled_peak"]["method"] == "max_allocated_bytes_at_two_boundaries",
            "sampled peak method")
    for role in VOLUMES:
        observed = []
        for edge in ("before", "after"):
            sample = data[edge][role]
            require(set(sample) in ({"Ok"}, {"Err"}), "sample outcome")
            if "Err" in sample:
                require(not passed and isinstance(sample["Err"], str) and sample["Err"],
                        "missing resource sample")
                continue
            row = sample["Ok"]
            fields = {"available_bytes", "total_bytes", "directory_allocated_bytes", "device", "inode"}
            require(set(row) == fields and all(uint(value) for value in row.values()),
                    "numerical resource sample")
            require(row["available_bytes"] <= row["total_bytes"] and row["inode"] > 0,
                    "invalid resource sample")
            if passed:
                require(row["available_bytes"] >= FLOOR, "protected reserve")
            observed.append(row)
        same = len(observed) == 2 and all(observed[0][name] == observed[1][name]
                                          for name in ("inode", "device"))
        expected = max(row["directory_allocated_bytes"] for row in observed) if same else None
        require(expected == data["sampled_peak"][role], "resource peak does not match the two samples")
        require(same or not passed, "changed resource identity")


def phase(data, source, enclosing=None):
    require(data["schema"] == 2 and data["source"] == source, "receipt type")
    require(data["sdk_trace"] is False and data["server_trace"] is False, "clean C1 marks")
    known = {"offline_fixture", "native_sdk"}
    require(source in known and (enclosing is not None) == (source == "native_sdk"), "source binding")
    connections = data["connections"]
    require(len(connections) == 3 and len({c["endpoint_sha256"] for c in connections}) == 3,
            "connection roster")
    for slot, link in enumerate(connections):
        require(link["slot"] == slot and link["connection_generation"] == 75001 + slot
                and link["protocol_generation"] == 6 and digest(link["endpoint_sha256"])
                and digest(link["cluster_sha256"]), "observed generation or connection binding")
    require(len({c["cluster_sha256"] for c in connections}) == 1, "negotiated cluster identity")
    value = data["expected_value"]
    require(type(value["hex"]) is str and re.fullmatch(r"[a-f0-9]{8192}", value["hex"]), "full Value")
    require(sha256(bytes.fromhex(value["hex"])).hexdigest() == value["sha256"], "Value digest")
    route = None
    if source == "native_sdk":
        require(value["sha256"] == NATIVE_VALUE, "pinned native 4 KiB Value")
        require(sha256(OWNER_TABLE.read_bytes()).hexdigest() == OWNER_TABLE_SHA256, "registered S2 owners")
        route = load(OWNER_TABLE)
        require(tuple(c["endpoint_sha256"] for c in connections) == NATIVE_ENDPOINTS,
                "S2 C1 submitted endpoint identities")

    initial = data["calls_before"]
    final = data["calls_after"]
    require(initial == [0, 0, 0] and len(final) == 3 and all(uint(c) for c in initial + final),
            "counter roster")
    planned, accepted, rows = (data[key] for key in ("planned", "accepted", "rows"))
    require(uint(planned) and uint(accepted) and planned > 0 and planned >= accepted >= len(rows), "call cardinality")
    counted = [0, 0, 0]
    prior_time = 0
    for i, row in enumerate(rows):
        require(uint(row["id"]) and row["id"] == i and uint(row["partition"]) and row["partition"] < 271
                and uint(row["slot"]) and row["slot"] < 3 and uint(row["use_index"])
                and uint(row["started_ns"]) and row["started_ns"] >= prior_time, "call binding")
        if route is not None:
            use, step = divmod(i, 271)
            require((row["partition"], row["slot"], row["use_index"]) ==
                    (route["partitions"][step], route["owners"][step], use), "S2 ID route")
        prior_time = row["started_ns"]
        counted[row["slot"]] += 1
        eq, sha = row["bytes_equal"], row["value_sha256"]
        require((eq is None and sha is None)
                or (type(eq) is bool and digest(sha) and eq == (sha == value["sha256"])),
                "native byte comparison")
    require(final == counted, "per-slot invocations do not match call observations")

    good = data["complete"]
    require(type(good) is bool, "completion verdict")
    require(good == (data["issue"] is None and planned == accepted == len(rows)
                     and all(r["bytes_equal"] is True for r in rows)), "completion inputs")
    resources(data["resources"], good)
    if enclosing is not None:
        require(enclosing["transport"] is None and enclosing["passed"] is good, "phase verdict")
        attempts = enclosing.get("phase", {}).get("attempts", [])
        require(len(attempts) == accepted, "attempt cardinality")
        for r, a in zip(rows, attempts):
            require(r["id"] == a["id"] and r["slot"] == a["endpoint_slot"]
                    and r["slot"] == a["owner_slot"] and r["started_ns"] == a["primary"]["start_ns"]
                    and r["value_sha256"] == a["observed_value_sha256"], "call/attempt binding")
        if good:
            for name in ("releases", "reaps"):
                rows = enclosing[name]
                require(all(uint(row["id"]) for row in rows)
                        and [r["id"] for r in rows] == list(range(planned)),
                        "release or drain ID order")
    return {"calls": final, "planned": planned, "accepted": accepted,
            "complete": good, "sampled_peak": data["resources"]["sampled_peak"]}


def local(data):
    require(data["schema"] == 2 and data["scope"] == "local_native_no_issue"
            and data["network_gets"] == 0, "offline receipt scope")
    good = phase(data["success"], "offline_fixture")
    failed = phase(data["failed_call"], "offline_fixture")
    require(good["complete"] is True and failed["complete"] is False
            and failed["calls"] == [0, 0, 1], "failed GET must contribute to invocations")
    require(set(data["timing"]) == {"baseline", "counter_read", "before_call", "first_id_stop_check"}, "timing data")
    timing = {}
    for key, sample in data["timing"].items():
        count, batches = sample["iterations_per_batch"], sample["batch_ns"]
        require(uint(count) and count >= 1 and len(batches) == 31
                and all(uint(n) and n >= 1 for n in batches), "timing sample")
        timing[key] = {"median_ns_per_iteration": statistics.median(batches)/count,
                       "min_ns_per_iteration": min(batches)/count,
                       "max_ns_per_iteration": max(batches)/count}
    return {"scope": data["scope"], "network_gets": 0, "success": good,
            "failed_call": failed, "timing": timing}


def partial(data):
    require(data["schema_version"] == 1 and data["passed"] is False
            and data["measurement"] is None and data["stopped_before_measurement"] is True
            and data["issue"] == "test admission refusal", "gate refusal")
    observed = phase(data["warmup"]["c1_primary"], "offline_fixture")
    require(observed["accepted"] == 271 and observed["complete"],
            "preserved warmup")
    return {"warmups_preserved": observed["accepted"], "measurement_preserved": 0,
            "network_gets": 0, "source": "local_native_no_issue"}


def block(data):
    require(data["generator"] == "c1" and data["marked"] is False, "clean C1 block")
    result = {}
    blocked = False
    for stage in ("warmup", "measurement"):
        native = data[stage]
        if native is None:
            result[stage] = None
            blocked = True
        else:
            require(not blocked, "phase after refused or absent phase")
            result[stage] = phase(native["c1_primary"], "native_sdk", native)
            blocked = not result[stage]["complete"]
    require(type(data["passed"]) is bool and (not data["passed"] or not blocked), "block verdict")
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("kind", choices=("local", "block", "partial"))
    cli.add_argument("receipt", type=Path)
    args = cli.parse_args()
    print(json.dumps({"local": local, "block": block, "partial": partial}[args.kind](load(args.receipt)),
                     indent=2, sort_keys=True))


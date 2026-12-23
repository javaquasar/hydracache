"""Replay the synthetic OD-7 §§141–143 fixture exports, without a cluster."""

import argparse
from collections import Counter
import json
from pathlib import Path


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def check_schedule(source):
    counts, known, by_key = {}, {}, {}
    for row in source:
        family, route = row["family"], row["route"]
        require(family in ("read", "write", "conditional", "bulk_group"), "family")
        require(route in ("owner", "non_owner"), "route")
        slot = counts.setdefault(f"{family}/{route}", [Counter(), Counter(), 0])
        owners, parts, _ = slot
        seq, owner = row["id"], row["owner"]
        require(seq == owners.total() and seq < 10_000, "sequence")
        require(owner in range(3) and row["client"] == (owner + (route != "owner")) % 3, "role")
        require(row["restore"] is (family == "conditional" and seq % 4 == 3), "restore")
        slot[2] += row["restore"]
        owners[owner] += 1
        keys, ids = row["keys"], row["partitions"]
        bulk = family == "bulk_group"
        width = 16 if bulk else 1
        require(len(keys) == len(set(keys)) == len(ids) == width, "width")
        if bulk:
            require(len(set(ids)) == 8 and ids[::2] == ids[1::2], "bulk order")
        for key, partition in zip(keys, ids, strict=True):
            require(key.startswith("od7-75007-") and partition in range(271), "scope")
            require(known.setdefault(partition, owner) == owner, "owner changed")
            require(by_key.setdefault(key, partition) == partition, "partition changed")
            parts[partition] += 1
    require(len(counts) == 8 and len(known) == 271, "incomplete schedule")
    result = {}
    for label, (owners, parts, extra) in sorted(counts.items()):
        require(owners.total() == 10_000, "incomplete cell")
        visits = [parts[i] for i in range(271)]
        result[label] = dict(owners=[owners[i] for i in range(3)], partitions=len(parts),
                             visits=[min(visits), max(visits)], restore=extra)
    return result


def check_cell(source, cell):
    expected = dict(family="read", endpoint="owner", load_point="util_50", payload_bytes=128,
                    saturation_ops_per_sec=200, saturation_concurrency=1, offered_ops_per_sec=100,
                    samples=10_000)
    require(all(cell.get(k) == v for k, v in expected.items()), "cell")
    times = []
    for i, row in enumerate(source):
        require(row["id"] == i and row["scheduled_ns"] == i * 10_000_000, "sequence")
        require(row["client"] == row["owner"] == i % 3, "role")
        require(row["confirmed"] is True, "refusal")
        require(row["scheduled_ns"] <= row["released_ns"] <= row["sdk_ns"]
                <= row["completed_ns"], "clock")
        times.append(row["completed_ns"] - row["scheduled_ns"])
    require(len(times) == 10_000, "count")
    p99 = sorted(times)[9899] / 1000
    require(cell["member_p99_us"] == p99, "rank or units")
    return dict(rows=len(times), p99_us=p99)


def replay(directory):
    def read(name):
        return json.loads((directory / name).read_text(encoding="utf-8"))

    partial = read("partial.json")
    require(partial["rtt"] is None and len(partial["cells"]) == 1
            and partial["cells"][0]["member_p99_us"] == 900
            and partial["failure"]["phase"] == "util_80"
            and partial["failure"]["error"] == "fixture refusal", "partial failure")
    return dict(schedule=check_schedule(rows(directory / "schedule.jsonl")),
                synthetic_cell=check_cell(rows(directory / "ledger.jsonl"), read("cell.json")),
                failed_phase=partial["failure"]["phase"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path, help="directory of four local H3 exports")
    print(json.dumps(replay(cli.parse_args().directory), indent=2, sort_keys=True))

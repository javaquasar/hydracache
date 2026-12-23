#!/usr/bin/env python3
"""Bind a replay to its frozen build and check recorded paths against the OFF request."""

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path

from capture import read_trace, require
from replay import read_json, sha256


FROZEN_OBSERVER = "crates/hydracache-cluster-raft/src/od7_h6_trace.rs"


def verify(build, attempt, replay):
    receipt = read_json(build / "build-receipt.json")
    source = read_json(build / "source-lock.json")
    launch = read_json(attempt / "attempt-receipt.json")
    export = read_json(attempt / "export-receipt.json")["files"]
    summary = read_json(replay / "summary.json")
    build_sha = sha256(build / "build-receipt.json")
    source_sha = sha256(build / "source-lock.json")
    require(build_sha == launch["build_receipt_sha256"]
            and source_sha == receipt["source_lock_sha256"]
            and source["archive_sha256"] == receipt["archive_sha256"]
            and receipt["exit_code"] == 0,
            "attempt and frozen build receipts disagree")

    def sealed(path, expected=None):
        file = attempt / path
        entry = export[path]
        require(file.stat().st_size == entry["bytes"] and sha256(file) == entry["sha256"]
                and (expected is None or expected == entry["sha256"]),
                "source export seal disagrees", path=path)
        return file

    sealed("attempt-receipt.json")
    sealed("evidence/run.json", summary["fixture_run_sha256"])
    bounds = {}
    health_gaps, timing = Counter(), {}
    for filename, digest in summary["raw_sha256"].items():
        process = read_trace(sealed(f"diag/{filename}", digest))
        bounds[process.pid] = process.bounds
    for block in summary["blocks"]:
        index, epoch = block["index"], block["on_epoch"]
        gate = read_json(sealed(f"diag/h4-gate-{epoch + 1:03}.json"))
        window = read_json(sealed(f"diag/window-{index:03}-measurement.json"))
        off = gate["request_started_mono_ns"]
        drain = window["drain_completed_observed_mono_ns"]
        require(drain <= off, "OFF requested before fixture drain", block=index, drain=drain, off=off)
        timing[index] = {"on_epoch": epoch, "OFF_request_mono_ns": off, "drain_complete_mono_ns": drain,
                         "paths": 0, "min_ns_to_OFF_request": None, "min_ns_to_drained": None,
                         "witness_ns_to_OFF_request": None}

    compressed = replay / "requests.jsonl.gz"
    ledger = gzip.open(compressed, "rt", encoding="utf-8") if compressed.exists() else (
        replay / "requests.jsonl"
    ).open(encoding="utf-8")
    with ledger:
        for line in ledger:
            row = json.loads(line)
            require("issue" not in row, "unresolved joined path", row=row)
            block = timing[row["block"]]
            epoch = block["on_epoch"]
            last = max(row["causal_path"],
                       key=lambda mark: mark["ns"] + bounds[mark["pid"]][epoch].hi)
            upper = last["ns"] + bounds[last["pid"]][epoch].hi
            slack = block["OFF_request_mono_ns"] - upper
            to_drain = block["drain_complete_mono_ns"] - upper
            require(0 < slack and 0 <= to_drain, "joined H6 path extends to drain or OFF", row=row, slack_ns=slack)
            old_slack = block["min_ns_to_OFF_request"]
            if old_slack is None or slack < old_slack:
                block["min_ns_to_OFF_request"] = slack
                block["witness_ns_to_OFF_request"] = {"id": row["id"], "pid": last["pid"],
                                                      "local_ns": last["ns"], "kind": last["event"]}
            old_drain = block["min_ns_to_drained"]
            block["min_ns_to_drained"] = to_drain if old_drain is None else min(old_drain, to_drain)
            block["paths"] += 1
            overlap = row["health_probe_overlap_with_wait"]
            if any(probe["overlap_ns"] is None for probe in overlap["owner"]):
                health_gaps["owner_probe_end_unobserved"] += 1
            if any(probe["hi_ns"] is None for probe in overlap.get("leader", [])):
                health_gaps["remote_leader_probe_end_unobserved"] += 1
    for row in summary["blocks"]:
        require(timing[row["index"]]["paths"] == sum(row["coverage"].values()),
                "joined paths mismatch with replay receipt", index=row["index"])
    return {
        "schema_version": 1,
        "attempt": launch["attempt"],
        "build_receipt_sha256": build_sha,
        "frozen_source_lock_sha256": source_sha,
        "frozen_source_archive_sha256": source["archive_sha256"],
        "frozen_observer_checkout_raw_sha256": source["checkout_raw_sha256"][FROZEN_OBSERVER],
        "daemon_sha256": receipt["binaries"]["hydracache-server"]["sha256"],
        "blocks": timing, "health_probe_path_gaps": dict(health_gaps),
        "scope": "captured ID paths before OFF on the frozen daemon; no claim about unrelated unfinished events",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", required=True, type=Path)
    parser.add_argument("--attempt", required=True, type=Path)
    parser.add_argument("--replay", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    result = verify(args.build, args.attempt, args.replay)
    with args.out.open("x", encoding="utf-8", newline="\n") as file:
        json.dump(result, file, indent=2)
        file.write("\n")


if __name__ == "__main__":
    main()

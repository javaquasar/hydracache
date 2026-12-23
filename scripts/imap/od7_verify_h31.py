"""Recompute the H3.1 local clock control from the saved per-slot evidence."""

import argparse
import json
from pathlib import Path


def check(condition, message):
    if not condition:
        raise ValueError(message)


def read_phase(name, phase):
    rows = phase["attempts"]
    check([row["id"] for row in rows] == list(range(len(rows))), f"{name}: slot order")
    check(len(rows) <= phase["planned"], f"{name}: plan balance")
    failures = []
    reply_ns = []
    full_ns = []
    rpc_count = 0
    for row in rows:
        primary = row["primary"]
        restore = row["restore"]
        clock = [
            row["scheduled_ns"], row["released_ns"], row["permit_ns"],
            row["worker_start_ns"], row["key_ready_ns"], primary["start_ns"],
            primary["reply_ns"],
        ]
        rpc_count += 1
        issue = row["issue"] or primary["issue"]
        if restore is not None:
            rpc_count += 1
            issue = issue or restore["issue"]
            clock.extend([restore["start_ns"], restore["reply_ns"]])
        if issue:
            failures.append(row["id"])
            check(row["key_return_ns"] is None, f"{name}: failed key reused")
        else:
            clock.append(row["key_return_ns"])
        clock.append(row["done_ns"])
        check(all(isinstance(t, int) for t in clock), f"{name}: clock type")
        check(clock == sorted(clock), f"{name}: clock order")
        check(row["done_ns"] <= phase["elapsed_ns"], f"{name}: completion outside phase")
        reply_ns.append(primary["reply_ns"] - row["scheduled_ns"])
        full_ns.append(row["done_ns"] - row["scheduled_ns"])
    check(failures == ([] if phase["first_failure_id"] is None else [phase["first_failure_id"]]),
          f"{name}: failure marker")
    return phase, reply_ns, full_ns, rpc_count


def replay(root):
    return replay_phases({
        name: json.loads((root / f"h31-{name}.json").read_text(encoding="utf-8"))
        for name in ("closed", "paced", "restore-failure")
    })


def replay_phases(phases):
    result = {}
    for mode in ("closed", "paced"):
        phase, reply, full, rpcs = read_phase(mode, phases[mode])
        check(len(phase["attempts"]) == phase["planned"] == 4, f"{mode}: sample count")
        check(reply == [3_000_000] * 4, f"{mode}: reply clock")
        check(full == [3_000_000] * 3 + [20_000_000], f"{mode}: settlement clock")
        check(rpcs == 5, f"{mode}: restore count")
        check(phase["first_failure_id"] is None, f"{mode}: refusal")
        if mode == "closed":
            check(phase["elapsed_ns"] == 29_000_000, "closed: elapsed")
            check(all(after["scheduled_ns"] == before["done_ns"]
                      for before, after in zip(phase["attempts"], phase["attempts"][1:])),
                  "closed: next slot")
        result[mode] = {"reply_ns": reply, "full_ns": full, "rpc_count": rpcs,
                        "elapsed_ns": phase["elapsed_ns"]}
    phase, reply, _, rpcs = read_phase("restore-failure", phases["restore-failure"])
    row = phase["attempts"][-1]
    check(phase["planned"] == 8 and len(phase["attempts"]) == 4, "restore: plan balance")
    check(phase["first_failure_id"] == 3 and row["primary"]["issue"] is None
          and reply[-1] == 3_000_000 and rpcs == 5, "restore: primary result")
    issue = row["restore"]["issue"]
    check(issue["code"] == "Unavailable" and issue["mutation_outcome_unproven"],
          "restore: failure classification")
    result["restore_failure"] = {"planned": phase["planned"], "released": 4,
                                 "first_failure_id": 3, "rpc_count": rpcs}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(replay(args.directory), indent=2, sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"H3.1 evidence: {error}\n")


if __name__ == "__main__":
    main()

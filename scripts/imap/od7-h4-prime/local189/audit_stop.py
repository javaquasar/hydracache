"""Read the preserved §189 interrupted write windows without contacting any process."""
import argparse
import csv
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path

EDGES = ((0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1))
FIRST = 2_500_000_000
STEP = 2_500_000
RESERVE = 64 * 1024**2


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_bytes())


def audit(root, number):
    command = read(root / "commands/5.json")
    check(command == dict(stage="measurement", run=6, loaded=True,
                          start_ns=command["start_ns"]), "unexpected measurement command")
    start = command["start_ns"]
    members = read(root / "grid.json")["members"]
    rows, stops, blocked = [], {}, []
    for slot, member in enumerate(members):
        receipt = read(root / f"results/5-{slot}.json")
        series = receipt["series"]
        check((receipt["pid"], receipt["slot"], receipt["sequence"], receipt["start_ns"])
              == (member["pid"], slot, 5, start), "unexpected receipt binding")
        check(series["loaded"] and series["stage"] == "measurement" and series["run"] == 6,
              "receipt series changed")
        samples = series["samples"]
        schedule = [i for i in range(10002) if EDGES[i % 6][0] == slot]
        check([s["id"] for s in samples] == schedule[:len(samples)], "probe prefix has a gap")
        check(all((p["from"], p["to"]) == EDGES[p["id"] % 6]
                  and p["planned_ns"] == FIRST + p["id"] * STEP
                  and p["planned_ns"] <= p["sent_ns"] < p["received_ns"]
                  and start+p["received_ns"] <= receipt["finish_ns"] + 1000
                  and p["issue"] is None and len(p["request"]) == 64 and len(p["response"]) == 64
                  for p in samples), "probe without a valid terminal reply")
        check(receipt["bridge_after_ns"] - receipt["bridge_before_ns"] < 1000, "clock uncertainty")
        next_id = schedule[len(samples)]
        stops[slot] = dict(reason=series["stopped"], next_id=next_id, rows=len(samples),
                           finish_offset_ns=receipt["finish_ns"]-start)
        if series["stopped"] == "direction_busy":
            previous = next(p for p in samples if p["id"] == next_id-6)
            due = FIRST + next_id * STEP
            check(previous["received_ns"] > due, "previous reply completed before blocked deadline")
            blocked.append(dict(edge=EDGES[next_id % 6], previous_id=previous["id"],
                                blocked_id=next_id, due_ns=due,
                                send_lag_ns=previous["sent_ns"]-previous["planned_ns"],
                                rtt_ns=previous["received_ns"]-previous["sent_ns"],
                                reply_after_due_ns=previous["received_ns"]-due))
        rows.extend(samples)
    check(blocked and all(s["reason"] in ("direction_busy", "disabled") for s in stops.values()),
          "unexplained stop")
    first = min(p["due_ns"] for p in blocked)
    earliest_publish_bound = min(s["finish_offset_ns"] for s in stops.values()
                                 if s["reason"] == "direction_busy")
    phase = read(root / "write-on/phase.json")
    m = phase["measurement"]
    origin = m["clock"]["start_mono_ns"]
    attempts = m["ledger"]["attempts"]
    check([a["id"] for a in attempts] == list(range(len(attempts)))
          and [a["id"] for a in m["dispatch"]["releases"]] == list(range(len(attempts)))
          and sorted(a["id"] for a in m["dispatch"]["reaps"]) == list(range(len(attempts))),
          "write prefix has missing or unaccounted operations")
    check(all(a["permit_ns"] is not None and a["done_ns"] is not None
              and a["primary"]["reply_ns"] is not None
              and a["issue"] is None and a["primary"]["issue"] is None
              and a["permit_ns"] <= a["primary"]["reply_ns"] <= a["done_ns"]
              and a["owner_slot"] == a["endpoint_slot"] for a in attempts),
          "write prefix contains failed or unresolved operations")
    with (root / "reserve.csv").open(newline="") as stream:
        samples = [(int(t), int(space)) for t, space in csv.reader(stream)]
    least = min(space for _, space in samples)
    check(least >= RESERVE and samples[-1][0] > start and (root / "stop").is_file()
          and int((root / "exit").read_text()) == 101, "unexpected reserve or observed exit")
    check(len(attempts) < m["ledger"]["planned"] and m["timer"]["producer_terminal"] == "receiver_closed",
          "incomplete background missing stopped pacer")
    return dict(attempt=number, probe_rows=len(rows), probe_stops=stops, blocked=blocked,
                probe_ids_sent_after_first_blocked_deadline=sorted(p["id"] for p in rows
                                                                  if p["sent_ns"] > first),
                probe_ids_sent_after_earliest_busy_worker_finish=sorted(
                    p["id"] for p in rows if p["sent_ns"] > earliest_publish_bound + 1000),
                earliest_busy_worker_finish_offset_ns=earliest_publish_bound,
                write={"planned": m["ledger"]["planned"], "confirmed": len(attempts),
                       "by_operation": dict(Counter(a["mutation_method"] for a in attempts)),
                       "before_2s": sum(a["done_ns"] < 2_000_000_000 for a in attempts),
                       "end_after_start_ns": m["ledger"]["elapsed_ns"],
                       "last_dispatch_after_first_blocked_deadline_ns":
                       origin + attempts[-1]["released_ns"] - (start + first),
                       "last_completion_after_first_blocked_deadline_ns":
                       origin + max(a["done_ns"] for a in attempts) - (start + first),
                       "dispatch_after_earliest_busy_worker_finish":
                       sum(origin+a["released_ns"] > start+earliest_publish_bound+1000 for a in attempts),
                       "stop_label_as_recorded": m["stop_reason"]},
                reserve=dict(samples=len(samples), min_free_bytes=least,
                             last_sample_before_stop_bound_ns=start+earliest_publish_bound-samples[-1][0]))


def paired(section):
    fsync_dir = section / "d1/fsync-01"
    receipt = read(fsync_dir / "fsync.json")
    samples_file = fsync_dir / "samples.csv"
    check(hashlib.sha256(samples_file.read_bytes()).hexdigest() == receipt["evidence_sha256"],
          "fsync samples hash mismatch")
    with samples_file.open(newline="") as stream:
        samples = [(int(i),int(ns)) for i,ns in csv.reader(stream)]
    check([i for i, _ in samples] == list(range(10000)) and receipt["samples"] == 10000,
          "fsync indices")
    p99 = sorted(ns for _, ns in samples)[9899]
    check(p99 == receipt["p99_ns"] and receipt["mount"]["fstype"] == "ext4"
          and receipt["probe_file_cleaned"] and receipt["separate_probe_file"], "fsync receipt")
    d1 = read(section / "d1/local-d1-01/plan.json")
    identity_keys = ("machine_id_sha256", "boot_id_sha256")
    identity = [d1[key] for key in identity_keys]
    check(identity == [receipt[key] for key in identity_keys], "D1 and fsync machine or boot mismatch")
    for number in ("02", "03"):
        root = section / "unpacked" / number
        check(identity == [line.split()[0] for line in (root / "machine.txt").read_text().splitlines()],
              "process capture machine or boot mismatch")
        start, end = map(int,(root/"wall.txt").read_text().split())
        check(d1["start_unix_ns"] < start < end <= receipt["start_unix_ns"],
              "unexpected wall-clock ordering")
    d1_checks = read(section/"d1/local-d1-01/verification.json")
    check(len(d1_checks) == 6 and all(not row["aa_passed"] and row["count"] == 150000
                                    for row in d1_checks.values()), "different D1 gate")
    d1_root = section / "d1/local-d1-01"
    for cell, row in d1_checks.items():
        with gzip.open(d1_root / (cell + ".json.gz"), "rt", encoding="utf-8") as file:
            cell_receipt = json.load(file)
        paired_bytes = (d1_root / cell_receipt["evidence"]).read_bytes()
        durations = cell_receipt["durations_ns"]
        check(hashlib.sha256(paired_bytes).hexdigest() == cell_receipt["evidence_sha256"]
              and not cell_receipt["paired_aa_passed"]
              and len(durations) == row["count"]
              and sorted(durations)[148499] == cell_receipt["p99_ns"] == row["p99_ns"],
              f"D1 receipt or rank mismatch for {cell}")
    return dict(separate_post_run_ext4_probe=dict(p99_ns=p99, rows=len(samples),
                                                rank=9900, device=receipt["device_id"]),
                d1=d1_checks, same_machine_and_boot=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("section", type=Path)
    args = parser.parse_args()
    print(json.dumps({"attempts": [audit(args.section/"unpacked"/n,n) for n in ("02","03")],
                      "paired": paired(args.section)}, indent=2))


if __name__ == "__main__":
    main()

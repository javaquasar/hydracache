"""Offline V3 scout audit. Read an extracted, checksum-verified results directory."""
from pathlib import Path
import collections
import json
import sys

import rv7_firstread as first
import rv7_preflight as pre
import rv7_v2_export as v2
import rv7_v3 as v
from read_grid import need


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    with path.open("rb") as stream:
        for line in stream:
            yield json.loads(line)


def cohort(data, plan):
    def duration(row):
        return row["primary"]["reply_ns"] - row["scheduled_ns"]

    def p99_ns(samples):
        samples = sorted(samples)
        return samples[(99 * len(samples) + 99) // 100 - 1] if samples else None

    # Count prior requests still awaiting an SDK reply at each SDK start.
    live = [[] for _ in range(3)]
    depth = {}
    other_partition = {}
    predecessor = {}
    for item in sorted(data, key=lambda row: (row["primary"]["start_ns"], row["id"])):
        slot = item["endpoint_slot"]
        live[slot] = [(end, part) for end, part in live[slot] if end > item["primary"]["start_ns"]]
        depth[item["id"]] = len(live[slot])
        partition = plan[item["id"]]["partitions"][0]
        other_partition[item["id"]] = any(p != partition for _, p in live[slot])
        predecessor[item["id"]] = item["id"] > 0 and plan[item["id"]-1]["owner"] == slot
        live[slot].append((item["primary"]["reply_ns"], partition))
    tail = sorted(data, key=lambda row: (-duration(row), row["id"]))[:100]
    need(len(data) == 10_000, "unexpected size")
    p99 = p99_ns(map(duration, data))
    return dict(n=len(data), overlap=sum(n > 0 for n in depth.values()),
                cross_partition=sum(other_partition.values()),
                pre_sdk_p99_ns=p99_ns(x["primary"]["start_ns"] - x["scheduled_ns"] for x in data),
                with_overlap_p99_ns=p99_ns(duration(x) for x in data if depth[x["id"]]),
                without_overlap_p99_ns=p99_ns(duration(x) for x in data if not depth[x["id"]]),
                slowest_100_other_partition=sum(other_partition[x["id"]] for x in tail),
                slowest_100_same_previous_owner=sum(predecessor[x["id"]] for x in tail),
                slowest_100_by_slot=[sum(x["endpoint_slot"] == slot for x in tail) for slot in range(3)],
                slowest_100_depth=dict(sorted(collections.Counter(depth[x["id"]] for x in tail).items())),
                slowest_100_prior_same_slot=sum(depth[x["id"]] > 0 for x in tail),
                slowest_100_sdk_majority=sum(2 * (x["primary"]["reply_ns"] - x["primary"]["start_ns"])
                                             > duration(x) for x in tail),
                slowest_100_max_before_sdk_ns=max(x["primary"]["start_ns"] - x["scheduled_ns"] for x in tail),
                slowest_100_min_total_ns=min(map(duration, tail)),
                ties_at_p99=sum(duration(x) == p99 for x in data))


def audit(base):
    manifest = read(base / "manifest.json")
    for name, row in manifest.items():
        path = (base / name).resolve(strict=True)
        need(path.is_relative_to(base.resolve()) and path.stat().st_size == row["bytes"] and
             v.digest(path) == row["sha256"], "archive differs from manifest")
    root, owner = base / "export", base / "scout"
    grid = read(root / "grid.json")
    journal = list(rows(owner / "owner.jsonl"))
    need([e["event"] for e in journal] == ["supervisor_started"] + ["member_started"] * 3 +
         ["measurement_launch_authorized", "measurement_started", "measurement_exited",
          "termination_authorized"] + ["member_termination"] * 3 + ["forced_end"], "unexpected V2 sequence")
    pids = tuple(e["pid"] for e in journal[1:4])
    receipt = journal[7]["receipt"]
    need(journal[6]["returncode"] == 0 and all(
        e["pid"] == pids[i] and e["signal_sent"] and e["returncode"] == -9
        for i, e in enumerate(journal[8:11])), "V2 termination")
    stream = first.FirstReadStream(grid["registration_id"], grid["registration_sha256"], pids, grid)
    count = 0
    for event in rows(owner / "events.jsonl"):
        stream.event(event)
        count += 1
    listing = v2.inventory(root)
    need(listing == v2.inventory(owner / "public") == v2.inventory(owner / "run"), "raw/public/copy mismatch")
    obs = stream.observation(root, 4, receipt["reserve_min_bytes"], receipt["foreign_issues"], listing)
    recorded = v2.verify(owner / "public", root, run_id=grid["registration_id"],
                         registration_sha256=grid["registration_sha256"], member_pids=pids, witness=obs)
    need(json.loads(json.dumps(recorded)) == receipt, "V2 receipt mismatch")
    replay = pre.replay(root)
    setup = read(owner / "network-setup.json")
    network = read(owner / "network.json")
    watch = list(rows(owner / "watch.jsonl"))
    samples = [row["network"] for row in watch]
    windows = [v.idle_window(root)]
    cohorts = {}
    for phase in stream.phases:
        m = read(root / f"i5-native/128-{phase.label}/phase.json")["measurement"]
        start = m["clock"]["start_mono_ns"]
        windows.append((start, start + m["ledger"]["elapsed_ns"]))
        if phase.label in replay["cells"]:
            plan = read(root / f"i5-native/128-{phase.label}/plan.json")
            cohorts[phase.label] = cohort(m["ledger"]["attempts"], plan["slots"])
    need(v.netns.verify(setup, samples[:network["samples"]], windows, v.PORTS[:3]) == network, "netem receipt")
    v.netns.verify(setup, samples, windows, v.PORTS[:3])
    need(read(owner / "placement-before.json") == read(owner / "placement.json"), "reactor placement drift")
    need(min(min(row["free"]) for row in watch) >= v2.RESERVE, "storage reserve")
    need(replay["idle"] == read(owner / "idle.json"), "idle mismatch")
    early = read(owner / "idle-network.json")
    need(v.netns.verify(setup, samples[:early["samples"]], windows[:1], v.PORTS[:3]) == early,
         "network check before preload differs")
    need(all(row["free"] and len(row["free"]) == 3 for row in watch), "incomplete disk monitoring")
    return dict(archive_files=len(manifest), public_files=len(listing), events=count, issued=receipt["issued"],
                terminal=receipt["terminal"], active=receipt["active"], foreign=receipt["foreign_issues"],
                verified_windows=len(windows), watch_samples=len(samples), min_sampled_free=min(
                    min(row["free"]) for row in watch), manifest_sha256=receipt["manifest_sha256"],
                reactor_placement_equal=True, termination=journal[-1]["outcome"],
                idle=replay["idle"], ladder=replay["ladder"], cells=replay["cells"], cohorts=cohorts,
                release_eligible=False, L=None, R_release=None, budget=None, margin=None, verdict=None)


if __name__ == "__main__":
    print(json.dumps(audit(Path(sys.argv[1])), indent=2, allow_nan=False))

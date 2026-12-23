"""Replay actual §175c/d evidence offline. This reader cannot issue an attempt."""

import argparse
from collections import Counter
import csv
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from stand_s2 import adapter, freeze_s2
from stand_s2 import witness as prior

require = prior.require
WORK = Path("target/od7-pipeline-075/section-175c")
REGISTER = Path("docs/testing/imap/0.75/od7-local-175d/tables/positions.csv")
REGISTER_SHA = "020baaa07ad12fd3f4726f6eacd1c0cbee5c40a3debdc27e28e198087431fbd4"
NAMES = ("calibration-e-linux", *(f"aa-e-linux-{i}" for i in range(1, 5)),
         "comparison-e-linux-1", "comparison-e-linux-2")
STAGES = ("s2-175c-cal", *("s2-175c-aa",) * 4, "s2-175c-be", "s2-175c-be")
WARMUP, MEASUREMENT = ("warmup", "measurement")
PHASES = (WARMUP, MEASUREMENT)
REQUIRED_TIMES = ("requested_mono_ns", "received_mono_ns",
                  "consensus_requested_mono_ns", "consensus_received_mono_ns")


def directory_reader(directory):
    def get(name):
        path = directory / name
        require(path.is_file() and not path.is_symlink(), f"missing required witness {name}")
        return prior.decode(path.read_bytes())
    return get


def target_scope(get):
    config = get("config.json")
    require(config.get("network", {}).get("kind") == "private_netns",
            "expected native private network configuration")
    native = get("evidence/run.json")
    require(native["network_kind"] == "private_netns", "expected observed private network")
    require(get("evidence/placement-threads-admission.json")["method"] == "executed_async_grid_drive",
            "expected observed reactor placement")
    require(get("evidence/s2-admission.json")["profile"] == "clean-s2",
            "expected observed S2 startup")


def check_readiness(block, epoch):
    docs = block["readiness"]
    require(set(docs) == {"before", "at_window", "after"}, "missing readiness boundary")
    intervals = {}
    for boundary, wrapped in docs.items():
        rows = wrapped["Ok"]
        require([row["slot"] for row in rows] == [0, 1, 2], "readiness roster missing or unordered")
        for row in rows:
            imap, raft = row["imap"], row["consensus"]
            require(row["status"] == 200 and imap["ready"] is True and imap["reason"] == "ready"
                    and raft["quorum_ok"] is True and raft["term"] == 1
                    and raft["epoch"] == imap["epoch"] == epoch, "readiness or quorum differs")
            a, b, c, d = (row[k] for k in REQUIRED_TIMES)
            require(all(prior.valid_int(n, 1) for n in (a, b, c, d)) and a <= b <= c <= d,
                    "readiness observation clock differs")
        intervals[boundary] = (min(r["requested_mono_ns"] for r in rows),
                               max(r["consensus_received_mono_ns"] for r in rows))
    warmup, measured = (block[phase] for phase in PHASES)

    def edges(phase):
        clock = phase["clock"]
        lo = clock["bridge_before_ns"] + clock["start_lead_ns"]
        hi = clock["bridge_after_ns"] + clock["start_lead_ns"]
        return lo, hi + phase["phase"]["elapsed_ns"]

    warm_before, warm_drained = edges(warmup)
    measure_before, measure_drained = edges(measured)
    require(intervals["before"][1] <= warm_before
            and warm_drained <= intervals["at_window"][0] <= intervals["at_window"][1] <= measure_before
            and measure_drained <= intervals["after"][0], "readiness is outside block boundaries")


def boundary_checks(get, spec, owners):
    ref = get("evidence/owners-reference.json")["reference"]
    pairs = ref["owners"]
    roster = ref["roster"]["identities"]
    plan = get("evidence/plan.json")
    epoch = plan["placement"]["leader"]["epoch"]
    require(prior.valid_int(epoch, 1), "invalid reference epoch")
    all_plans = set(ref["plans"])
    chronology = [("initial", set()), ("stable", set()), ("before-preload", all_plans)]
    for i, arm in enumerate(spec["order"]):
        name = f"block-{i:03}"
        phases = {f"{name}-{phase}" for phase in PHASES}
        chronology.extend([(name + "-before", phases), (name + "-before-issue", {name + "-" + MEASUREMENT}),
                           (name + "-after", phases)])
        block = get(f"evidence/{name}.json")
        require(block["index"] == i and block["generator"] == "linux" and block["arm"] == arm
                and block["passed"] is True and block["issue"] is None
                and block["placement_stable"] is True and block["write_counters_unchanged"] is True,
                "completed block identity or status differs")
        check_readiness(block, epoch)
    chronology.append(("final", all_plans))
    require({k for k, _ in chronology} == set(owners), "unexpected owner boundaries")
    pages_seq = [-1, -1, -1]
    for boundary, names in chronology:
        proof = get(f"evidence/owners-{boundary}.json")
        obs = proof["observation"]["Ok"]
        place = obs["placement"]
        require(place["leader"] == plan["placement"]["leader"] and place["leader"]["node_id"] == roster[2]
                and place["leader"]["term"] == 1, "leader term or epoch differs")
        require(proof["boundary"] == boundary and proof["passed"] is True and proof["error"] is None
                and obs["owners"] == pairs and proof["plans"] == {p: {"Ok": ref["plans"][p]} for p in names},
                "observed owner boundary or phase plans differ")
        require(len(obs["pages"]) == 3, "missing owner pages")
        for slot, page in enumerate(obs["pages"]):
            require(page["conflicts"] == 0 and prior.valid_int(page["sequence"], pages_seq[slot]),
                    "owner page conflicts or regressing sequence")
            pages_seq[slot] = page["sequence"]
            for role in ("primary", "backup"):
                require(sorted(page[role]) == [p for p, pair in enumerate(pairs) if pair[role] == slot],
                        "owner pages differ from primary/backup plan")
    return len(chronology)


def replay(work, register):
    require(prior.digest(register.read_bytes()) == REGISTER_SHA, "historical index SHA-256 differs")
    with register.open(newline="", encoding="utf-8") as file:
        published = {row["name"]: row for row in csv.DictReader(file)}
    build, build_sha = freeze_s2.check_build(work)
    build_pins = {name: item["sha256"] for name, item in build["binaries"].items()}
    require(set(build_pins) == {"hc2_daemon_process", "hydracache-server"}, "historical binary pins missing")
    result = []
    for name, stage in zip(NAMES, STAGES, strict=True):
        group = work / stage
        folder = group / "attempts" / name
        get = directory_reader(folder / "archive/data")
        matched = [s for s in directory_reader(group)("registration.json")["attempts"] if s["attempt_id"] == name]
        require(len(matched) == 1, "missing or duplicate registered attempt")
        spec, = matched
        require(spec["build_receipt_sha256"] == build_sha and spec["quickack_variant"] == "E"
                and spec["arm_a"] == spec["arm_b"] == {"generator": "linux", "marked": False},
                "wrong historical scope or build")
        target_scope(get)
        s2 = adapter.check_s2(folder)
        require(s2 == directory_reader(folder)("s2.json"), "saved S2 summary differs")
        raw = adapter.bridge.audit_full(group, spec, build)
        ref = raw["fixed_owners"]["registered_build"]
        observed_build = {kind + "_sha256": build_pins[key] for kind, key in
                          (("harness", "hc2_daemon_process"), ("daemon", "hydracache-server"))}
        require(ref == observed_build and raw["qualification"] is False, "registered executables differ")
        row = published[name]
        require(s2["archive_sha256"] == row["archive_sha256"]
                and s2["export_sha256"] == row["transfer_sha256"]
                and raw["manifest_sha256"] == row["manifest_sha256"], "historical index digest differs")
        blocks = len(spec["order"])
        require(len(raw["cpu_windows"]) == 2 * blocks
                and all(v["thread_count"] == 4 for v in raw["cpu_windows"])
                and len(raw["traffic"]["block_counts"]) == blocks
                and all(n > 0 for n in raw["traffic"]["block_counts"]), "missing observed CPU or traffic")
        boundaries = boundary_checks(get, spec, s2["owners"]["boundaries"])
        result.append(dict(attempt=name, stage=spec["stage"], archive_sha256=s2["archive_sha256"],
                           native_manifest_sha256=raw["manifest_sha256"], gate_receipts=s2["gate_receipts"],
                           observed_grid_members=s2["placement_identity_matches"],
                           reactor_and_timer_windows=len(raw["cpu_windows"]), readiness_boundaries=3 * blocks,
                           owner_boundaries=boundaries, owner_pairs=271, leader_slot=2, term=1,
                           measured_blocks=blocks, traffic_samples_by_block=raw["traffic"]["block_counts"],
                           measured_gets=blocks * spec["operations_per_block"], warmup_gets=blocks * spec["warmup_operations"],
                           relevant_p99_check=raw["status"], historical_verdict=row["status"], technical_evidence="PASS"))
        print(name, "PASS", flush=True)
    total = Counter()
    for rec in result:
        for field in ("gate_receipts", "observed_grid_members", "reactor_and_timer_windows", "readiness_boundaries",
                      "owner_boundaries", "measured_gets", "warmup_gets", "measured_blocks"):
            total[field] += rec[field]
    return dict(result="PASS", issued=False, qualification=False, source_archive_sha256=build["archive_sha256"],
                source_lock_sha256=build["source_lock_sha256"], build_receipt_sha256=build_sha, executables=build_pins,
                historical_attempts=result, totals=dict(total))


if __name__ == "__main__":
    import json
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    cli.add_argument("--work", type=Path, default=WORK)
    cli.add_argument("--historical-index", type=Path, default=REGISTER)
    args = cli.parse_args()
    receipt = replay(args.work.resolve(strict=True), args.historical_index)
    with args.output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(receipt, out, sort_keys=True, indent=2)
        out.write("\n")

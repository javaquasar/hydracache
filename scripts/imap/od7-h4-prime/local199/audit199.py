"""Read-only, offline audit of all eight local §199 idle boundaries."""

import argparse
from collections import defaultdict
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
sys.path[:0] = [str(HERE.parent / "local198"), str(HERE.parent / "local195")]
from import198 import c1, checked_journal, pinned, require, require_key, roster_for
from anchors197 import digest, PIN as BASELINE_PIN, write
from control import manifest
from edges197 import FIELDS, FILES, check_snapshot, positive, signature
from snapshot197 import cpu_list

INDICES = range(1, 9)
TEST = "imap_od7::i5::local189::local194::cpu198::idle199::local199_processes"
LEAD = 20_000_000
IDLE = 1_000_000_000
FENCES = ("connected_ns", "bridge_ns", "start_ns", "drain_ns", "gate_ns", "after_ns")
TICKS = ("user_ticks", "system_ticks")


def verified_transfer(attempt):
    require(attempt.is_dir() and not attempt.is_symlink(), "invalid attempt directory")
    export = c1.read(attempt / "export.json")
    require(export["verified"] is True, "transfer was not verified")
    source = pinned(attempt / "source.json", export["source_sha256"])
    require(set(source["files"]) == {"evidence", "diag"}, "unexpected transfer roots")
    for group, inventory in source["files"].items():
        folder = attempt / group
        if group == "diag" and not inventory and not folder.exists() and not folder.is_symlink():
            continue
        require(folder.is_dir() and not folder.is_symlink(), "missing or linked transfer root")
        require(manifest(folder) == inventory, f"transfer inventory or hash differs: {group}")
    return source, export


def historical_groups():
    folder = REPO / "target/od7-pipeline-075/section-195/attempt-01"
    kit = pinned(REPO / "docs/testing/imap/0.75/od7-local-195/verification.json", BASELINE_PIN)
    source = pinned(folder / "source.json", kit["export"]["source_sha256"])
    files = source["files"]["evidence"]
    placement = pinned(folder / "evidence/placement.json", files["placement.json"][1])
    require(placement["variant"] == "C" and placement["map_sha256"] == c1.R11,
            "historical placement incompatible")
    return {
        f"member-{m['slot']}/grid": sorted(r["after_cpu"] for r in m["grid_group"])
        for m in placement["members"]
    }


def init_binding(initial, grid, roster, summary):
    b = initial["binding"]
    require(b["kind"] == "diagnostic" and b["position"] == "aa"
            and signature([b["index"], b["leader"], b["term"]]) == signature([1, 2, 1])
            and b["registration_sha256"] == grid["registration_sha256"] == summary["registration_sha256"]
            and b["map_sha256"] == c1.R11 == grid["map_sha256"]
            and b["fixture_sha256"] == summary["fixture_sha256"]
            and signature(b["roster"]) == signature(roster), "init binding differs from registration")
    for field in ("fixture_sha256", "plan_sha256", "registration_sha256", "boot_sha256"):
        require_key(b[field])
    require(b["clock"] == "CLOCK_MONOTONIC" and re.fullmatch(r"time:\[[1-9][0-9]*\]", b["time_namespace"]),
            "invalid clock binding")
    pids = [p["pid"] for p in roster.values()]
    require(len(pids) == 4 and len(set(pids)) == 4 and all(map(positive, pids)), "invalid process IDs")
    limits = initial["limits"]
    require(set(limits) == {"max_sweep_ns", "max_extra_ns"} and all(map(positive, limits.values())),
            "invalid observer limits")
    return b, limits


def same_tasks(previous, current):
    require(previous.keys() == current.keys(), "thread appeared or disappeared")
    for tid, (role, group, row) in previous.items():
        next_role, next_group, next_row = current[tid]
        require((role, group) == (next_role, next_group)
                and all(row[k] == next_row[k] for k in ("name", "start_ticks", "allowed_cpus")),
                f"thread identity or affinity changed: {tid}")
        for field in FIELDS:
            a, b = row[field], next_row[field]
            require(a is not None and b is not None, f"counter disappeared or unavailable: {tid}/{field}")
            require(a <= b, f"counter regressed: {tid}/{field}")


def group_deltas(first, last, baseline):
    groups = defaultdict(list)
    for tid, (_, group, task) in first.items():
        end = last[tid][2]
        groups[group].append(dict(tid=tid, name=task["name"], allowed_cpus=task["allowed_cpus"],
                                  delta={field: end[field] - task[field] for field in FIELDS}))
    report = {}
    for group, tasks in sorted(groups.items()):
        masks = sorted(row["allowed_cpus"] for row in tasks)
        historical_masks = baseline.get(group)
        report[group] = dict(
            threads=tasks, current_thread_count=len(tasks), historical_grid_masks=historical_masks,
            matches_historical_grid=(masks == historical_masks if historical_masks is not None else None),
            metrics={
                field: dict(
                    observed_delta=sum(row["delta"][field] for row in tasks),
                    available=len(tasks),
                    stationary=sum(row["delta"][field] == 0 for row in tasks),
                    unavailable=0,
                    disappeared=0,
                )
                for field in FIELDS
            },
        )
    return report


def process_ticks(raw, prior=None):
    observed = raw.get("process_ticks", {})
    if "process_ticks" in raw:
        require(observed.keys() == raw["processes"].keys(), "missing process-wide ticks")
    if prior is not None:
        require(("process_ticks" in prior) == ("process_ticks" in raw), "process tick availability changed")
    for role, row in observed.items():
        p = raw["processes"][role]
        require(set(row) == {"start_ticks", "sampled_ns", *TICKS}
                and row["start_ticks"] == p["start_ticks"]
                and positive(row["sampled_ns"]) and p["finished_ns"] <= row["sampled_ns"] <= raw["finished_ns"]
                and all(c1.number(row[k]) for k in TICKS), f"invalid process-wide ticks: {role}")
        if prior is not None:
            old = prior["process_ticks"][role]
            require(row["sampled_ns"] >= old["sampled_ns"] and all(row[k] >= old[k] for k in TICKS),
                    f"process-wide ticks regressed: {role}")
    return observed


def tick_comparison(x, y):
    results = {}
    for role, a in x.get("process_ticks", {}).items():
        z = y["process_ticks"][role]
        before, after = ({t["tid"]: t for t in s["processes"][role]["tasks"]} for s in (x, y))
        process = {k: z[k] - a[k] for k in TICKS}
        threads = {k: sum(after[tid][k] - row[k] for tid, row in before.items()) for k in TICKS}
        results[role] = dict(process_delta=process, observed_thread_delta=threads,
                             process_minus_threads={k: process[k] - threads[k] for k in TICKS},
                             before_sample_skew_ns=a["sampled_ns"] - x["processes"][role]["finished_ns"],
                             after_sample_skew_ns=z["sampled_ns"] - y["processes"][role]["finished_ns"])
    return results


def check_role(row, grid, lower, upper):
    require(row["leader"] == 2 and row["term"] == 1 and row["epoch"] == grid["epoch"]
            and row["map_sha256"] == c1.R11 and signature(row["value_triggers"]) == signature([0, 0, 0])
            and positive(row["observed_ns"]) and lower <= row["observed_ns"] <= upper,
            "role, value trigger or role timestamp changed")


def disk_reserve(evidence, reserve):
    observed = {}
    for name in ("reserve.csv", "reserve-diag.csv"):
        rows = [tuple(map(int, line.split(","))) for line in (evidence / name).read_text().splitlines()]
        require(rows and all(len(row) == 2 and row[0] > 0 and row[1] >= reserve for row in rows)
                and all(left[0] < right[0] for left, right in zip(rows, rows[1:])), "disk reserve evidence")
        observed[name] = dict(samples=len(rows), minimum_bytes=min(row[1] for row in rows))
    return observed


def checked_context(ctx, binding, limits, index, block, previous, journal, members):
    require(set(ctx) == {*FENCES, *limits, "binding", "scope", "issued"}
            and ctx["scope"] == "idle199" and type(ctx["issued"]) is int and ctx["issued"] == 0
            and signature(ctx["binding"]) == signature(dict(binding, index=index))
            and signature({k: ctx[k] for k in limits}) == signature(limits),
            f"foreign context or GET issue in pair {index}")
    require(all(positive(ctx[k]) for k in FENCES), "invalid fences")
    connected, bridge, start, drain, gate, after_ns = (ctx[k] for k in FENCES)
    require(connected < bridge and bridge + LEAD == start and start + IDLE <= drain < gate <= after_ns,
            "invalid idle fences")
    first, last = block["connections_before"], block["connections_after"]
    c1.verify_sockets(first, last, members, start, drain)
    require(connected == max(row["sampled_mono_ns"] for row in first)
            and after_ns == min(row["sampled_mono_ns"] for row in last), "connection fence differs")
    for row in [*first, *last]:
        r = binding["roster"][f"member-{row['slot']}"]
        client = binding["roster"]["client"]
        thread = row["grid_thread"]
        require(row["controller_pid"] == client["pid"]
                and cpu_list(row["controller_cpu_list"]) == client["main_cpu"]
                and cpu_list(row["process_cpu_list"]) == r["main_cpu"]
                and {"tid": thread["tid"], "start_ticks": thread["start_ticks"]} in r["grid"],
                "connection process or grid thread differs from placement")
    before, after, flush = (entry[2] for entry in journal)
    require(previous <= min(row["sampled_mono_ns"] for row in first) <= connected <= before[0] and before[3] <= bridge
            and drain <= after[0] and after[3] <= gate
            and max(row["sampled_mono_ns"] for row in last) <= flush[0], "journal crosses boundary")


def pair_report(folder, ctx, journal, prior_raw, prior_tasks, baseline):
    before, after, flush = journal
    pair = folder / "pair"
    require(pair.is_dir() and not pair.is_symlink()
            and {p.name for p in pair.iterdir()} == FILES | {"manifest.json"}, "pair inventory")
    pins = pinned(pair / "manifest.json", flush[1]["sha256"])
    require(set(pins) == FILES, "missing pair receipt")
    require(signature(pinned(pair / "context.json", pins["context.json"])) == signature(ctx),
            "stored context differs from journal")
    raw, tasks = [], []
    for side, event in (("before", before), ("after", after)):
        name = f"{side}.json"
        require(pins[name] == event[1]["sha256"], f"{side} pin differs from ACK")
        receipt = pinned(pair / name, pins[name])
        s = receipt["snapshot"]
        require([s["started_ns"], s["finished_ns"]] == event[2][1:3], f"{side} ACK timing")
        require(all(s[k] == prior_raw[k] for k in ("ticks_per_second", "sched_schedstats")),
                "scheduler settings changed")
        process_ticks(s, prior_raw if side == "before" else raw[0])
        raw.append(s)
        tasks.append(check_snapshot(ctx, side, receipt))
    same_tasks(prior_tasks, tasks[0])
    same_tasks(*tasks)
    timing = c1.read(folder / "pair-timing.json")
    require(timing["schema_version"] == 1 and timing["scope"] == "idle199"
            and timing["manifest_sha256"] == flush[1]["sha256"]
            and positive(timing["started_ns"]) and positive(timing["finished_ns"])
            and flush[2][1] <= timing["started_ns"] < timing["finished_ns"] <= flush[2][2],
            "pair write timing differs from flush")
    x, y = raw
    measures = dict(
        before_sweep_ns=before[2][2] - before[2][1],
        after_sweep_ns=after[2][2] - after[2][1],
        before_ack_ns=before[2][3] - before[2][0],
        after_ack_ns=after[2][3] - after[2][0],
        flush_ack_ns=flush[2][3] - flush[2][0],
        pair_write_ns=timing["finished_ns"] - timing["started_ns"],
        pre_start_extra_ns=ctx["start_ns"] - x["started_ns"],
        pre_bridge_extra_ns=ctx["bridge_ns"] - x["started_ns"],
        post_drain_extra_ns=y["finished_ns"] - ctx["drain_ns"],
        observed_idle_ns=ctx["drain_ns"] - ctx["start_ns"],
    )
    return dict(index=ctx["binding"]["index"], timing=measures,
                groups=group_deltas(*tasks, baseline), process_tick_comparison=tick_comparison(x, y)), y, tasks[1]


def audit(attempt):
    source, export = verified_transfer(attempt)
    require(source["series_sha256"] is None and export["series_sha256"] is None, "foreign series pin")
    evidence = attempt / "evidence"
    cpu = evidence / "cpu-198"
    summary, grid, placement, role = (c1.read(evidence / name) for name in
                                       ("idle199.json", "grid.json", "placement.json", "role.json"))
    config = pinned(attempt / "registration.json", summary["input_sha256"])
    require(pinned(evidence / "idle-registration.json", summary["input_sha256"]) == config,
            "exported registration differs")
    require(summary["schema_version"] == 1 and summary["scope"] == "idle199"
            and summary["release_eligible"] is False
            and all(type(summary[k]) is int and summary[k] == 0 for k in ("issued", "warmup", "preload")),
            "invalid idle summary or issue")
    require(config["s2"] is True and config["scope"] == "idle199"
            and config["timeout_ms"] == 5_000 and config["repeats"] == 8
            and config["reserve_mib"] == 64 and config["placement"] == "C"
            and config["leader"] == 2 and config["term"] == 1 and config["clock"] == "CLOCK_MONOTONIC"
            and config["map_sha256"] == c1.R11 and config["order"] == ["before", "idle", "after", "flush"]
            and config["argv"][1:] == [TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
            and config["idle_ms"] == IDLE // 1_000_000 and config["lead_ms"] == LEAD // 1_000_000
            and config["release_eligible"] is False
            and type(config["issued"]) is int and config["issued"] == 0,
            "unexpected experiment settings")
    execution = c1.read(attempt / "exit.json")
    require(execution["fixture"] == execution["placement"] == 0 and positive(execution["pid"]),
            "fixture or placement failed")
    log = (evidence / "fixture.log").read_text(encoding="utf-8")
    require(re.search(r"(?m)^running 1 test\s*$", log) and f"test {TEST} ... ok" in log and re.search(
        r"(?m)^test result: ok\. 1 passed; 0 failed; 0 ignored;", log), "expected fixture test did not run")
    require(not (evidence / "h6-series.json").exists() and not (evidence / "stop").exists()
            and not list(evidence.glob("block-*")) and not (cpu / "index.json").exists()
            and all(not (evidence / name).exists() or
                    ((evidence / name).is_dir() and not any((evidence / name).iterdir()))
                    for name in ("commands", "i5-native")),
            "unexpected workload or stop evidence")
    for field in ("fixture_sha256", "server_sha256", "plan_sha256", "boot_sha256", "helper_sha256"):
        require_key(config[field])
    require(summary["fixture_sha256"] == config["fixture_sha256"]
            and summary["server_sha256"] == config["server_sha256"] == grid["build_sha256"],
            "build identity differs")
    require(role["release_eligible"] is False and role["leader_slot"] == grid["leader_slot"] == 2
            and role["r11_projection_sha256"] == role["diagnostic_role_sha256"]
            == grid["map_sha256"] == c1.role_hash(grid, 2) == c1.R11,
            "role or R11 projection changed")
    members = c1.by_slot(grid["members"], "grid")
    require(grid["quorum_ok"] is True and all(m["hc2_connections"] == 1 for m in members.values()),
            "grid quorum or HC2 connection count")
    roster = roster_for(placement, grid)
    require(roster["client"]["pid"] == execution["pid"], "fixture PID differs from placement")
    for m in placement["members"]:
        require(all(row["after_cpu"] == [m["slot"] + 2] for row in m["grid_group"]),
                "placement grid affinity")
    index = pinned(cpu / "idle-index.json", summary["idle_index_sha256"])
    require(set(index) == {"init.json", *(f"{i:03}/controller.json" for i in INDICES)},
            "journal index inventory")
    initial, response, init = checked_journal(cpu, "init.json", index["init.json"], 0)[0]
    c1.verify_connect(evidence, grid, init[0])
    reserve = disk_reserve(evidence, config["reserve_mib"] * 1024**2)
    binding, limits = init_binding(initial, grid, roster, summary)
    require(signature(config["limits"]) == signature(limits), "limits differ from registration")
    require(all(config[k] == binding[k] for k in ("plan_sha256", "boot_sha256")),
            "plan or boot differs from registration")
    raw = pinned(cpu / "preflight.json", response["sha256"])
    check_role(summary["initial"], grid, 1, init[0])
    process_ticks(raw)
    require([raw["started_ns"], raw["finished_ns"]] == init[1:3], "preflight timing")
    a, z = raw["started_ns"], raw["finished_ns"]
    preflight = dict(schema_version=1, side="before", binding_sha256=signature(binding), snapshot=raw)
    tasks = check_snapshot(dict(binding=binding, connected_ns=a, start_ns=z, bridge_ns=z, **limits),
                           "before", preflight)
    same_tasks(tasks, tasks)
    baseline = historical_groups()
    blocks = summary["blocks"]
    require(type(blocks) is list and [b["index"] for b in blocks] == list(INDICES),
            "idle summary block order or count")
    timeout = config["timeout_ms"] * 1_000_000
    require(init[3] - init[0] <= timeout, "init ACK exceeds timeout")
    previous, reports = init[3], []
    for i, block in zip(INDICES, blocks, strict=True):
        name = f"{i:03}/controller.json"
        journal = checked_journal(cpu, name, index[name], i)
        require(signature(c1.read(cpu / f"{i:03}/sockets.json")) == signature(block),
                f"socket journal differs from summary in pair {i}")
        for event in journal:
            elapsed = event[2][3] - event[2][0]
            require(elapsed <= timeout, f"pair {i} ACK exceeds timeout")
        ctx = journal[-1][0]["context"]
        checked_context(ctx, binding, limits, i, block, previous, journal, members)
        check_role(block["role_before"], grid, previous,
                   min(row["sampled_mono_ns"] for row in block["connections_before"]))
        check_role(block["role_after"], grid,
                   max(row["sampled_mono_ns"] for row in block["connections_after"]), journal[-1][2][0])
        result, raw, tasks = pair_report(cpu / f"{i:03}", ctx, journal, raw, tasks, baseline)
        previous = journal[-1][2][3]
        reports.append(result)
    stop, stopped = summary["helper_stop_started_ns"], summary["helper_stop_finished_ns"]
    require(positive(stop) and positive(stopped) and previous <= stop < stopped
            and stopped - stop == summary["helper_stop_ns"] <= 500_000_000, "helper stop timing")
    return dict(
        schema_version=1, scope="idle199", valid=True, release_eligible=False,
        new_load_admitted=False, aa_passed=None, p99=None, issued=0,
        source_sha256=export["source_sha256"], idle_index_sha256=summary["idle_index_sha256"],
        binding=binding, settings=dict(config, **limits), start_lead_ns=LEAD, planned_idle_ns=IDLE,
        preflight_sweep_ns=init[2] - init[1], preflight_ack_ns=init[3] - init[0],
        helper_stop_ns=stopped - stop, pairs=reports,
        disk_reserve=reserve,
        maximum_ns={k: max(row["timing"][k] for row in reports) for k in reports[0]["timing"]},
        coverage=dict(snapshot_count=17, stable_threads=len(tasks), historical_grid_masks=baseline,
                      process_ticks_present="process_ticks" in raw, history_has_full_thread_inventory=False,
                      load_representativeness_verified=False),
        proposed_limits_ns=None,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        require(not args.output.resolve().is_relative_to(args.attempt.resolve()),
                "output must be outside source attempt")
        args.output.mkdir()
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        result = audit(args.attempt)
    except (ValueError, OSError, TypeError, KeyError, IndexError, AttributeError) as exc:
        result = dict(valid=False, scope="idle199", error=str(exc), release_eligible=False,
                      new_load_admitted=False)
    try:
        write(args.output / "audit.json", result)
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not result["valid"]:
        print(result["error"], file=sys.stderr)
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())

"""Audit one offline §200 C1 OFF calibration export."""

import argparse
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / folder) for folder in ("local199", "local198", "local195")]
from audit199 import (
    c1, checked_journal, disk_reserve, group_deltas, pinned, positive,
    process_ticks, require, require_key, roster_for, signature, tick_comparison,
    verified_transfer, write,
)
from import198 import checked_event
from idle199 import check_available, check_continuity
from anchors197 import digest
from edges197 import FILES, check_snapshot
from snapshot197 import cpu_list
from audit import samples, stats, verify_files

SCOPE = "cpu200"
TEST = "imap_od7::i5::local189::local194::cpu198::loaded200::local200_processes"
MS = 1_000_000
LEAD = 20 * MS
LIMITS = dict(max_sweep_ns=16 * MS, max_extra_ns=40 * MS)
THRESHOLDS = dict(init=1000, prepared=20, before=20, after=20, flush=10,
                  post_gap=16, pre_gap=40, sweep=16)
COUNTS = ("issued", "warm", "scored", "drained")
GROUPS = {"client", *(f"member-{slot}/grid" for slot in c1.SLOTS)}
RESULT = dict(scope=SCOPE, release_eligible=False, new_load_admitted=False,
              aa_passed=None, aa_series_sha256=None)


def registration(attempt, evidence, calibration):
    pin = calibration["input_sha256"]
    config = pinned(attempt / "registration.json", pin)
    require(pinned(evidence / "cpu200-registration.json", pin) == config, "registration copy differs")
    expected = dict(schema_version=1, clock="CLOCK_MONOTONIC", lead_ms=20, warmup_s=2, window_s=30, scope=SCOPE, s2=True, blocks=["OFF"], position=SCOPE, leader=2, term=1,
                    map_sha256=c1.R11, seed=75007, value_bytes=128, placement="C",
                    reserve_mib=64, timeout_ms=5000, limits=LIMITS, thresholds_ms=THRESHOLDS,
                    release_eligible=False)
    require(signature({k: config[k] for k in expected}) == signature(expected),
            "calibration registration differs")
    for field in ("fixture", "server", "helper", "plan", "boot"):
        require_key(config[f"{field}_sha256"])
    started = c1.read(attempt / "started.json")
    require(started["input_sha256"] == pin and positive(started["utc_ns"]), "started registration pin differs")
    environment = config["environment"]
    require(environment["OD7_200_MODE"] == SCOPE
            and not any(k.startswith(("OD7_194_", "OD7_198_", "OD7_199_", "OD7_LOCAL_189_"))
                        for k in environment), "unexpected fixture environment")
    require(config["argv"][1:] == [TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
            and config["sources"]["local200/loaded200.py"] == config["helper_sha256"],
            "registered test or helper source differs")
    return config


def fixture_execution(attempt, evidence):
    execution = c1.read(attempt / "exit.json")
    require(type(execution["fixture"]) is type(execution["placement"]) is int
            and execution["fixture"] == execution["placement"] == 0
            and positive(execution["pid"]), "fixture or placement failed")
    log = (evidence / "fixture.log").read_text(encoding="utf-8")
    require(re.findall(r"(?m)^running (\d+) tests?\s*$", log) == ["1"]
            and re.findall(r"(?m)^test (\S+) \.\.\. ok\s*$", log) == [TEST]
            and re.search(r"(?m)^test result: ok\. 1 passed; 0 failed; 0 ignored;", log),
            "expected fixture test did not run")
    return execution["pid"]


def fixture_block(evidence, diag, calibration, config):
    refs = calibration["blocks"]
    require(type(refs) is list and len(refs) == 1, "one OFF block required")
    ref = refs[0]
    require(type(ref["index"]) is int and ref["index"] == 1 and ref["marked"] is False,
            "one OFF block required")
    block_root = evidence / "block-001"
    require({p.name for p in evidence.glob("block-*")} == {"block-001"}
            and {p.name for p in block_root.iterdir()} == {"c1-off", "result.json"}
            and not (evidence / "h6-series.json").exists(), "unexpected workload inventory")
    require(signature(c1.read(block_root / "result.json")) == signature(ref), "block result differs")
    folder = block_root / "c1-off"
    block = pinned(folder / "h6-block.json", ref["sha256"])
    require(all(signature(block[f"connections_{side}"]) ==
                signature(c1.read(folder / f"connections-{side}.json"))
                for side in ("before", "after")), "connection sidecar differs")
    require(set(block["files"]) == {p.name for p in folder.iterdir()} - {"h6-block.json"},
            "block inventory differs")

    base = calibration["base_files"]
    require({"grid.json", "connect-194.jsonl", "role.json",
             *(f"results/ready-{i}.json" for i in c1.SLOTS)} <= base.keys(), "missing base receipt")
    verify_files(evidence, base)
    required = {"h4-native-seal.json", "local-h6-seal.json", "local-h6-block-001.json",
                "window-001-measurement.json", "h4-gate-001.json", "h4-gate-002.json",
                *(f"h4-member-{i}.tsv" for i in c1.SLOTS)}
    pins = calibration["diag_files"]
    require(required <= pins.keys() == {p.name for p in diag.iterdir()}, "diagnostic inventory differs")
    require(all(p.name in required for p in diag.glob("h4-gate-*.json"))
            and {p.name for p in diag.glob("window-*-measurement.json")} == {"window-001-measurement.json"}
            and {p.name for p in diag.glob("local-h6-block-*.json")} == {"local-h6-block-001.json"},
            "additional diagnostic block")
    c1.verify_files(diag, pins, required)
    grid = c1.read(evidence / "grid.json")
    require_key(calibration["run_id"])
    require(grid["registration_sha256"] == calibration["run_id"]
            and grid["build_sha256"] == calibration["build_sha256"] == config["server_sha256"]
            and calibration["fixture_sha256"] == config["fixture_sha256"]
            and grid["leader_slot"] == 2, "grid registration or build differs")
    role = c1.read(evidence / "role.json")
    require(role["release_eligible"] is False and role["leader_slot"] == 2
            and role["r11_projection_sha256"] == role["diagnostic_role_sha256"]
            == grid["map_sha256"] == c1.role_hash(grid, 2) == c1.R11, "role or R11 projection changed")
    native = c1.verify_native(diag, 2)
    h6 = {}
    for slot, member in c1.by_slot(grid["members"], "grid").items():
        name = f"h6-{member['pid']}.tsv"
        h6[slot] = c1.checked_file(diag, name) if name in pins else b""
    measured, end = c1.read_block(evidence, calibration, ref, grid, diag, native, h6, None)
    c1.verify_final(diag, end, grid, h6, native)

    phase = c1.read(folder / "phase.json")
    rows, counts = samples(phase)
    latency = stats(rows)
    require(all(counts[k] == measured["issue"][k] for k in COUNTS)
            and [slot["count"] for slot in latency["slots"]] == measured["issue"]["by_slot"],
            "GET denominators differ from independent ledger")
    require(latency["all"]["p99_ns"] == measured["metrics"]["all"]["p99_ns"] == ref["p99_ns"]
            and block.get("p99_ns", ref["p99_ns"]) == ref["p99_ns"], "p99 cross-check differs")
    require(measured["plan_sha256"] == config["plan_sha256"], "plan differs from registration")
    return block, grid, measured["issue"], latency, end


def fixture_context(diag, calibration, block, grid, roster, issue, config):
    window = c1.read(diag / "window-001-measurement.json")
    clock, ident = window["clock"], window["clock_identity"]
    gate = c1.read(diag / "h4-gate-002.json")
    boot = digest((ident["boot_id"] + "\n").encode("ascii"))
    require(boot == config["boot_sha256"] and ident["clock"] == "CLOCK_MONOTONIC"
            and re.fullmatch(r"time:\[[1-9][0-9]*\]", ident["time_namespace"]), "boot or clock differs")
    bridge, start = clock["bridge_before_ns"], clock["start_mono_ns"]
    require(clock["start_lead_ns"] == LEAD
            and start == bridge + (clock["bridge_after_ns"] - bridge) // 2 + LEAD, "start lead differs")
    connected = max(row["sampled_mono_ns"] for row in block["connections_before"])
    after = min(row["sampled_mono_ns"] for row in block["connections_after"])
    drain, closed = window["drain_completed_observed_mono_ns"], gate["request_started_mono_ns"]
    require(all(map(positive, (connected, bridge, start, drain, closed, after)))
            and connected < bridge < start <= drain < closed <= after
            and start + 32_000 * MS <= drain, "invalid C1 fence order")
    pids = {r["pid"] for r in roster.values()}
    require(len(pids) == 4 and all(map(positive, pids)), "invalid process IDs")
    binding = dict(kind="diagnostic", position=SCOPE, index=1, leader=2, term=1,
                   registration_sha256=calibration["run_id"], fixture_sha256=config["fixture_sha256"],
                   map_sha256=grid["map_sha256"], plan_sha256=config["plan_sha256"], boot_sha256=boot,
                   time_namespace=ident["time_namespace"], clock=ident["clock"], roster=roster)
    return dict(binding=binding, connected_ns=connected, bridge_ns=bridge, start_ns=start,
                drain_ns=drain, gate_ns=closed, after_ns=after, **LIMITS, **{k: issue[k] for k in COUNTS})


def check_connections(grid, roster, ordered_samples, fences):
    members = c1.by_slot(grid["members"], "grid")
    first = ordered_samples[0]
    prior = 0
    for rows, (lower, upper) in zip(ordered_samples, fences, strict=True):
        stamps = [r["sampled_mono_ns"] for r in rows]
        require(all(map(positive, stamps)) and max(lower, prior) <= min(stamps) <= max(stamps) <= upper,
                "connection crosses observer fence")
        if rows is not first:
            split = max(r["sampled_mono_ns"] for r in first)
            c1.verify_sockets(first, rows, members, split, split)
        for row in rows:
            member = roster[f"member-{row['slot']}"]
            client = roster["client"]
            task = row["grid_thread"]
            require(row["controller_pid"] == client["pid"]
                    and cpu_list(row["controller_cpu_list"]) == client["main_cpu"]
                    and cpu_list(row["process_cpu_list"]) == member["main_cpu"]
                    and {"tid": task["tid"], "start_ticks": task["start_ticks"]} in member["grid"],
                    "connection differs from placement")
        prior = max(stamps)



def sweep(ctx, side, receipt, event, helper_pid, prior=None):
    raw = receipt["snapshot"]
    require([raw["started_ns"], raw["finished_ns"]] == event[2][1:3], f"{side} sweep ACK timing")
    tasks = check_snapshot(ctx, side, receipt)
    helper = raw["helper"]
    mask = helper["allowed_cpus"]
    require(set(helper) == {"pid", "start_ticks", "allowed_cpus"}
            and type(helper["pid"]) is int and helper["pid"] == helper_pid
            and positive(helper["start_ticks"])
            and type(mask) is list and bool(mask) and all(type(n) is int and n >= 0 for n in mask)
            and mask == sorted(set(mask)) and helper_pid not in tasks, "invalid helper identity or mask")
    require("process_ticks" in raw, "missing process-wide ticks")
    check_available(tasks)
    require(type(raw["schema_version"]) is int and type(receipt["schema_version"]) is int
            and (raw["sched_schedstats"] is None or type(raw["sched_schedstats"]) is int)
            and all(isinstance(row["name"], str) and row["name"] for _, _, row in tasks.values()),
            "invalid snapshot or task identity")
    process_ticks(raw, prior[0] if prior is not None else None)
    if prior is not None:
        previous, previous_tasks = prior
        require(signature(helper) == signature(previous["helper"]), "helper identity or mask changed")
        check_continuity(previous, raw, previous_tasks, tasks)
    return raw, tasks


def outside_window(binding, raw):
    a, z = raw["started_ns"], raw["finished_ns"]
    return (dict(binding=binding, connected_ns=a, start_ns=z, bridge_ns=z, **LIMITS),
            dict(schema_version=1, side="before", binding_sha256=signature(binding), snapshot=raw))


def check_limits(ctx, events, timing):
    init, prepared, before, after, flush = events
    observed = {}
    for kind, event in zip(("init", "prepared", "before", "after", "flush"), events, strict=True):
        sent, start, end, ack = event[2]
        observed[f"{kind}_ack_ns"] = ack - sent
        require(ack - sent <= THRESHOLDS[kind] * MS, f"{kind} ACK exceeds calibration limit")
        if kind != "flush":
            observed[f"{kind}_sweep_ns"] = end - start
            require(end - start <= THRESHOLDS["sweep"] * MS, f"{kind} sweep exceeds calibration limit")
    observed["pre_gap_ns"] = ctx["start_ns"] - before[2][1]
    observed["post_gap_ns"] = after[2][2] - ctx["drain_ns"]
    observed["before_bridge_gap_ns"] = ctx["bridge_ns"] - before[2][1]
    observed["pair_write_ns"] = timing["finished_ns"] - timing["started_ns"]
    for gap in ("pre_gap", "post_gap"):
        require(0 < observed[f"{gap}_ns"] <= THRESHOLDS[gap] * MS,
                f"{gap} exceeds calibration limit")
    require(0 < observed["before_bridge_gap_ns"] <= LEAD, "before sweep starts too early for bridge")
    return observed


def cpu_report(evidence, calibration, ctx, block, grid):
    cpu = evidence / "cpu-198"
    folder = cpu / "001"
    require(cpu.is_dir() and not cpu.is_symlink() and folder.is_dir() and not folder.is_symlink()
            and {p.name for p in cpu.iterdir() if p.name.isdecimal()} == {"001"}
            and not (cpu / "index.json").exists(), "unexpected observer block inventory")
    index = pinned(cpu / "calibration-index.json", calibration["cpu200_index_sha256"])
    require(set(index) == {"init.json", "prepared-controller.json", "001/controller.json"},
            "observer index inventory")
    init, = checked_journal(cpu, "init.json", index["init.json"], 0)
    require(signature(init[0]["binding"]) == signature(ctx["binding"])
            and signature(init[0]["limits"]) == signature(LIMITS), "init binding or limits differ")
    journal = pinned(cpu / "prepared-controller.json", index["prepared-controller.json"])
    require(journal["schema_version"] == 1 and journal["error"] is None and len(journal["events"]) == 1,
            "incomplete prepared journal")
    prepared = checked_event(journal["events"][0], "prepared", 1)
    before, after, flush = checked_journal(cpu, "001/controller.json", index["001/controller.json"], 1)
    require(signature(flush[0]["context"]) == signature(ctx), "observer context differs from verified fixture")
    require(init[2][3] <= prepared[2][0] and prepared[2][3] <= before[2][0]
            and before[2][3] <= ctx["bridge_ns"] and ctx["drain_ns"] <= after[2][0]
            and after[2][3] <= ctx["gate_ns"], "controller crosses measurement boundary")
    c1.verify_connect(evidence, grid, init[2][0])
    start_sockets, prepared_sockets = (
        pinned(evidence / f"cpu200-{name}-connections.json", calibration[f"{name}_connections_sha256"])
        for name in ("initial", "prepared")
    )
    check_connections(grid, ctx["binding"]["roster"],
                      (start_sockets, prepared_sockets, block["connections_before"], block["connections_after"]),
                      ((1, init[2][0]), (init[2][3], prepared[2][0]),
                       (prepared[2][3], before[2][0]), (after[2][3], flush[2][0])))

    pair = folder / "pair"
    require(pair.is_dir() and not pair.is_symlink()
            and {p.name for p in pair.iterdir()} == FILES | {"manifest.json"}, "pair inventory differs")
    pins = pinned(pair / "manifest.json", flush[1]["sha256"])
    require(set(pins) == FILES and signature(pinned(pair / "context.json", pins["context.json"])) == signature(ctx),
            "pair context or manifest differs")
    timing = c1.read(folder / "pair-timing.json")
    require(timing["schema_version"] == 1 and timing["scope"] == "loaded200"
            and timing["manifest_sha256"] == flush[1]["sha256"]
            and positive(timing["started_ns"]) and positive(timing["finished_ns"])
            and flush[2][1] <= timing["started_ns"] < timing["finished_ns"] <= flush[2][2],
            "pair write timing differs from flush")
    times = check_limits(ctx, (init, prepared, before, after, flush), timing)
    launch = c1.read(cpu / "init.json")["events"][0]["launch_ns"]
    require(positive(launch) and launch <= init[2][0]
            and init[2][3] - launch <= THRESHOLDS["init"] * MS, "init launch-to-ACK exceeds calibration limit")
    times["init_launch_ack_ns"] = init[2][3] - launch
    state_before = c1.read(evidence / "block-001/c1-off/state-before.json")
    require(prepared[2][3] <= state_before["started_ns"] <= state_before["finish_ns"]
            <= ctx["connected_ns"], "prepared sweep must precede fixture state GET")
    helper_pid = calibration["helper_pid"]
    require(positive(helper_pid) and helper_pid not in {p["pid"] for p in ctx["binding"]["roster"].values()},
            "invalid helper PID")
    prior = None
    census = {}
    for name, event in (("preflight", init), ("prepared", prepared)):
        raw = pinned(cpu / f"{name}.json", event[1]["sha256"])
        check_ctx, receipt = outside_window(ctx["binding"], raw)
        prior = sweep(check_ctx, "before", receipt, event, helper_pid, prior)
        census[name] = len(prior[1])
    boundaries = []
    for side, event in (("before", before), ("after", after)):
        name = f"{side}.json"
        require(pins[name] == event[1]["sha256"], f"{side} receipt differs from ACK")
        prior = sweep(ctx, side, pinned(pair / name, pins[name]), event, helper_pid, prior)
        boundaries.append(prior)
        census[side] = len(prior[1])
    (x, first), (y, last) = boundaries
    groups = group_deltas(first, last, {})
    require(GROUPS <= groups.keys(), "missing required CPU group")
    lower = y["started_ns"] - x["finished_ns"]
    upper = y["finished_ns"] - x["started_ns"]
    require(0 < lower <= upper, "invalid observed interval")
    midpoint = (lower + upper) / 2
    for group, row in groups.items():
        row["mandatory"] = group in GROUPS
        for field, metrics in row["metrics"].items():
            delta = metrics["observed_delta"]
            metrics["per_get"] = delta / ctx["issued"] if delta else None
            metrics["per_second"] = delta * 1e9 / midpoint if delta else None
        if row["mandatory"]:
            for name in ("cpu_ns", "timeslices", "runqueue_wait_ns"):
                require(row["metrics"][name]["observed_delta"] > 0, f"stationary required group: {group}/{name}")
    return dict(timing=times, helper=x["helper"], groups=groups, task_count_by_snapshot=census,
                span_ns=dict(lower=lower, midpoint=midpoint, upper=upper),
                process_tick_comparison=tick_comparison(x, y))


def audit(attempt):
    source, export = verified_transfer(attempt)
    require(source["series_sha256"] is None and export["series_sha256"] is None, "foreign series pin")
    evidence, diag = attempt / "evidence", attempt / "diag"
    pin = source["files"]["evidence"]["calibration200.json"][1]
    calibration = pinned(evidence / "calibration200.json", pin)
    require(calibration["schema_version"] == 1 and calibration["position"] == SCOPE
            and calibration["release_eligible"] is False
            and calibration["aa_passed"] is None and calibration["aa_series_sha256"] is None,
            "unexpected calibration identity")
    config = registration(attempt, evidence, calibration)
    pid = fixture_execution(attempt, evidence)
    require(not (evidence / "stop").exists(), "fixture wrote a stop reason")
    block, grid, issue, latency, end = fixture_block(evidence, diag, calibration, config)
    placement = c1.read(evidence / "placement.json")
    roster = roster_for(placement, grid)
    require(pid == roster["client"]["pid"], "fixture PID differs from placement")
    require(placement["controller_cpu"] == list(range(8)) and placement["observer_cpu"] == [7]
            and all(row["after_cpu"] == [member["slot"] + 2]
                    for member in placement["members"] for row in member["grid_group"]),
            "registered C placement differs")
    require(grid["quorum_ok"] is True and all(m["hc2_connections"] == 1 for m in grid["members"]),
            "grid quorum or HC2 connection count")
    ctx = fixture_context(diag, calibration, block, grid, roster, issue, config)
    cpu = cpu_report(evidence, calibration, ctx, block, grid)
    reserve = disk_reserve(evidence, config["reserve_mib"] * 1024**2)
    return dict(RESULT, schema_version=1, valid=True, blocks=1, source_sha256=export["source_sha256"],
                calibration_sha256=pin, cpu200_index_sha256=calibration["cpu200_index_sha256"],
                binding=ctx["binding"], issue=issue, p99_crosscheck_ns=latency["all"]["p99_ns"],
                off=dict(epoch=end["epoch"], request_started_ns=ctx["gate_ns"]),
                placement_program_cpu=placement["observer_cpu"], reserve=reserve, **cpu)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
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
        result = dict(RESULT, schema_version=1, valid=False, error=str(exc))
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




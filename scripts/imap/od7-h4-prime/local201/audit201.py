"""Verify the §201 block-to-block CPU, ledger, connection and OFF chain offline."""
import re

import control201 as ctrl
import loaded201 as obs
from audit200 import (
    COUNTS, GROUPS, LEAD, LIMITS, MS, THRESHOLDS, c1, checked_event, checked_journal,
    check_connections, check_limits, digest, disk_reserve, group_deltas, outside_window,
    pinned, positive, require, require_key, roster_for, signature, sweep, tick_comparison,
    verified_transfer, verify_files,
)

SCOPE = "cpu201"
TEST = ctrl.TEST
INDICES = range(1, 9)


def registration(attempt, evidence, calibration):
    pin = calibration["input_sha256"]
    config = pinned(attempt / "registration.json", pin)
    require(pinned(evidence / "cpu201-registration.json", pin) == config, "registration copy differs")
    expected = dict(schema_version=1, clock="CLOCK_MONOTONIC", lead_ms=20, warmup_s=2, window_s=30, scope=SCOPE, s2=True, blocks=["OFF"] * 8, deadline_s=600, helper_cpu=list(range(8)), variant="E", connections_per_slot=1, position=SCOPE, leader=2, term=1,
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
    require(environment["OD7_201_MODE"] == SCOPE
            and not any(k.startswith(("OD7_194_", "OD7_198_", "OD7_199_", "OD7_200_", "OD7_LOCAL_189_"))
                        for k in environment), "unexpected fixture environment")
    require(config["argv"][1:] == [TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
            and config["sources"]["local201/loaded201.py"] == config["helper_sha256"],
            "registered test or helper source differs")
    require(config["sources"] == ctrl.identity() and config["server_sha256"] == ctrl.SERVER_PIN
            and config["plan_sha256"] == ctrl.PLAN, "source or input drift")
    return config


def fixture_execution(attempt, evidence):
    execution = c1.read(attempt / "exit.json")
    require(type(execution["fixture"]) is type(execution["placement"]) is int
            and execution["fixture"] == execution["placement"] == 0
            and positive(execution["pid"]), "fixture or placement failed")
    require(not execution["cancelled"] and 0 < execution["duration_s"] <= 600
            and not (attempt / "interrupted.json").exists(), "interrupted fixture")
    log = (evidence / "fixture.log").read_text(encoding="utf-8")
    require(re.findall(r"(?m)^running (\d+) tests?\s*$", log) == ["1"]
            and re.findall(r"(?m)^test (\S+) \.\.\. ok\s*$", log) == [TEST]
            and re.search(r"(?m)^test result: ok\. 1 passed; 0 failed; 0 ignored;", log),
            "expected fixture test did not run")
    return execution["pid"]


def fixture_context(diag, calibration, block, grid, roster, issue, config, i):
    window = c1.read(diag / f"window-{i:03}-measurement.json")
    clock, ident = window["clock"], window["clock_identity"]
    gate = c1.read(diag / f"h4-gate-{2*i:03}.json")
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
    binding = dict(kind="diagnostic", position=SCOPE, index=i, leader=2, term=1,
                   registration_sha256=calibration["run_id"], fixture_sha256=config["fixture_sha256"],
                   map_sha256=grid["map_sha256"], plan_sha256=config["plan_sha256"], boot_sha256=boot,
                   time_namespace=ident["time_namespace"], clock=ident["clock"], roster=roster)
    return dict(binding=binding, connected_ns=connected, bridge_ns=bridge, start_ns=start,
                drain_ns=drain, gate_ns=closed, after_ns=after, **LIMITS, **{k: issue[k] for k in COUNTS})


def validate_observations(ctx, folder, init, prepared, events, previous, helper_pid, reference):
    before, after, flush = events
    require(signature(flush[0]["context"]) == signature(ctx), "cross-block context")
    require(prepared[2][3] <= before[2][0] and before[2][3] <= ctx["bridge_ns"]
            and ctx["drain_ns"] <= after[2][0] and after[2][3] <= ctx["gate_ns"], "boundary crossing")
    _, first_receipt, last_receipt = obs.import_loaded_pair(
        folder / "pair", flush[1]["sha256"], signature(ctx))
    timing = c1.read(folder / "pair-timing.json")
    require(timing["schema_version"] == 1 and timing["scope"] == SCOPE
            and timing["manifest_sha256"] == flush[1]["sha256"] and
            flush[2][1] <= timing["started_ns"] < timing["finished_ns"] <= flush[2][2], "write timing")
    times = check_limits(ctx, (init, prepared, *events), timing)
    raw = pinned(folder / "prepared.json", prepared[1]["sha256"])
    report = obs.compare_reference(reference, raw, "prepared")
    require(report["required_match"] and c1.read(folder / "reference-prepared.json") == report, "profile")
    envelope, receipt = outside_window(ctx["binding"], raw)
    previous = sweep(envelope, "before", receipt, prepared, helper_pid, previous)
    pins = c1.read(folder / "pair/manifest.json")
    boundaries = []
    for side, event, receipt in (("before", before, first_receipt), ("after", after, last_receipt)):
        require(receipt["snapshot"]["ticks_per_second"] == 100, "unexpected clock resolution")
        require(pins[side+".json"] == event[1]["sha256"], "snapshot ACK drift")
        previous = sweep(ctx, side, receipt, event, helper_pid, previous)
        boundaries.append(previous)
    (x, first), (y, last) = boundaries
    groups = group_deltas(first, last, {})
    require(GROUPS <= groups.keys(), "missing required CPU group")
    lower = y["started_ns"] - x["finished_ns"]
    upper = y["finished_ns"] - x["started_ns"]
    require(0 < lower <= upper, "invalid observed interval")
    midpoint = (lower + upper) / 2
    for group, row in groups.items():
        for field, metrics in row["metrics"].items():
            delta = metrics["observed_delta"]
            metrics["per_get"] = delta / ctx["issued"]
            metrics["per_second"] = delta * 1e9 / midpoint
            require(not metrics["unavailable"] and not metrics["disappeared"], "incomplete counters")
            if group in GROUPS and field in ("cpu_ns", "timeslices", "runqueue_wait_ns"):
                require(delta > 0, "stationary group")
    return dict(timing=times, groups=groups, threads=len(first), span_ns=[lower, midpoint, upper],
                ticks=tick_comparison(x, y)), previous


def validate(attempt, ledger):
    source, export = verified_transfer(attempt)
    require(source["series_sha256"] is None and export["series_sha256"] is None, "foreign pin")
    evidence, diag = attempt / "evidence", attempt / "diag"
    ctrl.check_export(evidence, attempt)
    series = pinned(evidence / "series201.json", source["files"]["evidence"]["series201.json"][1])
    cfg = registration(attempt, evidence, series)
    pid = fixture_execution(attempt, evidence)
    require(series["schema_version"] == 1 and series["aa_series_sha256"] is None and
            not (evidence / "h6-series.json").exists() and not (evidence / "h6-failure.json").exists(),
            "foreign series or failure")
    verify_files(evidence, series["base_files"])
    require(set(series["diag_files"]) == {p.name for p in diag.iterdir()}, "diagnostic inventory")
    c1.verify_files(diag, series["diag_files"], {"h4-native-seal.json", "local-h6-seal.json"})
    grid = c1.read(evidence / "grid.json")
    placement = c1.read(evidence / "placement.json")
    roster = roster_for(placement, grid)
    require(grid["registration_sha256"] == series["run_id"] and grid["build_sha256"] ==
            series["build_sha256"] == cfg["server_sha256"] and series["fixture_sha256"] == cfg["fixture_sha256"]
            and grid["term"] == 1 and grid["leader_slot"] == 2 and grid["quorum_ok"] is True
            and all(m["hc2_connections"] == 1 for m in grid["members"]), "grid drift")
    require(placement["controller_cpu"] == list(range(8)) and placement["observer_cpu"] == [7]
            and pid == roster["client"]["pid"] and all(row["after_cpu"] == [m["slot"]+2]
                for m in placement["members"] for row in m["grid_group"]), "placement")
    require({p.name for p in diag.glob("h4-gate-*.json")} == {f"h4-gate-{i:03}.json" for i in range(1, 17)}
            and {p.name for p in diag.glob("window-*-measurement.json")} ==
            {f"window-{i:03}-measurement.json" for i in INDICES} and
            {p.name for p in diag.glob("local-h6-block-*.json")} ==
            {f"local-h6-block-{i:03}.json" for i in INDICES}, "foreign epoch or block")
    helper_pid = series["helper_pid"]
    require(positive(helper_pid) and helper_pid not in {r["pid"] for r in roster.values()}, "helper PID")
    cpu = evidence / "cpu-198"
    index = pinned(cpu / "series-index.json", series["cpu201_index_sha256"])
    require({p.name for p in cpu.iterdir() if p.is_dir()} == {f"{i:03}" for i in INDICES}
            and not list(cpu.rglob("failure.json")), "incomplete CPU series")
    init, = checked_journal(cpu, "init.json", index["init.json"], 0)
    launch = c1.read(cpu / "init.json")["events"][0]["launch_ns"]
    require(positive(launch) and launch <= init[2][0] and init[2][3]-launch <= 1000*MS, "helper launch")
    reference = obs.load_reference(evidence / "reference199.json")
    initial = pinned(evidence / "cpu201-initial-connections.json", series["initial_connections_sha256"])
    native = c1.verify_native(diag, 16)
    h6 = {}
    for slot, member in c1.by_slot(grid["members"], "grid").items():
        name = f"h6-{member['pid']}.tsv"
        h6[slot] = c1.checked_file(diag, name) if name in series["diag_files"] else b""
    result, end, lower, previous = [], None, init[2][3], None
    for i, ref in enumerate(series["blocks"], 1):
        block_dir = evidence / f"block-{i:03}"
        folder = cpu / f"{i:03}"
        data = block_dir / "c1-off"
        block = pinned(data / "h6-block.json", ref["sha256"])
        measurement, end = c1.read_block(evidence, series, ref, grid, diag, native, h6, end)
        require(end["epoch"] == i*2 and measurement["plan_sha256"] == cfg["plan_sha256"]
                and (not result or measurement["commit"] == result[-1]["commit"]+271), "epoch, plan, commit")
        ctx = fixture_context(diag, series, block, grid, roster, measurement["issue"], cfg, i)
        if i == 1:
            raw = pinned(cpu / "preflight.json", init[1]["sha256"])
            report = obs.compare_reference(reference, raw, "init")
            require(report["required_match"] and c1.read(cpu / "reference-init.json") == report
                    and init[0]["binding"] == ctx["binding"] and init[0]["limits"] == LIMITS
                    and raw["helper"]["allowed_cpus"] == cfg["helper_cpu"], "preflight")
            envelope, receipt = outside_window(ctx["binding"], raw)
            previous = sweep(envelope, "before", receipt, init, helper_pid)
            c1.verify_connect(evidence, grid, init[2][0])
        key = f"{i:03}/prepared-controller.json"
        journal = pinned(cpu / key, index[key])
        require(journal["schema_version"] == 1 and journal["error"] is None and len(journal["events"]) == 1,
                "prepared journal")
        prep = checked_event(journal["events"][0], "prepared", i)
        key = f"{i:03}/controller.json"
        events = checked_journal(cpu, key, index[key], i)
        pre = c1.read(data / "state-before.json")
        post = c1.read(data / "state-after.json")
        gate = c1.read(diag / f"h4-gate-{2*i-1:03}.json")
        require(lower <= gate["request_started_mono_ns"] <= prep[2][0] and
                prep[2][3] <= pre["started_ns"] <= pre["finish_ns"] <= ctx["connected_ns"] and
                events[-1][2][3] <= post["started_ns"] <= post["finish_ns"] <= end["after_readback_ns"],
                "state or previous block fence")
        prepared = pinned(block_dir / "prepared-connections.json", series["prepared_connections_sha256"][i-1])
        check_connections(grid, roster, (initial, prepared, block["connections_before"], block["connections_after"]),
                          ((1, init[2][0]), (lower, prep[2][0]), (prep[2][3], events[0][2][0]),
                           (events[1][2][3], events[2][2][0])))
        info, previous = validate_observations(ctx, folder, init, prep, events, previous, helper_pid, reference)
        info.update(index=i, commit=measurement["commit"], p99_ns=ref["p99_ns"], issue=measurement["issue"])
        result.append(info)
        lower = end["after_readback_ns"]
    c1.verify_final(diag, end, grid, h6, native)
    require(not ledger["issue"] and ledger["completed_blocks"] == len(result) == 8
            and ledger["passed"] is series["diagnostic_pairs_passed"], "independent ledger")
    return dict(source_sha256=export["source_sha256"], series_sha256=ctrl.sha(evidence / "series201.json"),
                launch_ns=init[2][3]-launch, blocks=result, reserve=disk_reserve(evidence, 64*1024**2))

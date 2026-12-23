"""Validate a completed local H6 registration without starting any process."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local193"))
from c1_prefix import digest, require, validate_dispatch, verify_plan
from h6_prefix import BlockInputs, check_block, replay

SLOTS = {0, 1, 2}
POSITIONS = {
    "aa": (2, (False,) * 8),
    "c1": (2, (False, True)),
    "d1": (0, (False, True)),
    "d2": (0, (True, False)),
    "c2": (2, (True, False)),
}
R11 = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
WARM, END = 2_000_000_000, 32_000_000_000


def unique_pairs(items):
    values = {}
    for key, value in items:
        require(key not in values, f"duplicate JSON key {key}")
        values[key] = value
    return values


def parse(blob):
    return json.loads(blob, object_pairs_hook=unique_pairs)


def read(path):
    return parse(path.read_bytes())


def hex_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def number(value):
    return type(value) is int and value >= 0


def by_slot(rows, label):
    require(isinstance(rows, list) and len(rows) == 3, f"{label} cardinality")
    result = {row["slot"]: row for row in rows}
    require(set(result) == SLOTS, f"{label} roster")
    return result


def same_identity(row, run_id, slot, member, generation):
    return row["registration_sha256"] == run_id and row["slot"] == slot and (
        row["pid"], row["connection_generation"]
    ) == (member["pid"], generation)


def role_hash(grid, leader):
    roster = grid["roster"]
    material = ["od7-fixed-owners-v1", {"ports":roster["ports"], "identities":roster["identities"]},
                leader, [{"primary":row["primary"], "backup":row["backup"]} for row in grid["owners"]]]
    return digest(json.dumps(material, separators=(",", ":"), ensure_ascii=False).encode())


def verify_connect(root, grid, before_ns):
    run_id = grid["registration_sha256"]
    members = {slot: row for slot, row in enumerate(grid["members"])}
    require(set(members) == SLOTS and len({row["pid"] for row in members.values()}) == 3,
            "grid member PIDs")
    rows = [parse(line) for line in (root / "connect-194.jsonl").read_bytes().splitlines()]
    result = {}
    for slot, member in members.items():
        generation = member["connection_generation"]
        attempts = [row for row in rows if row["slot"] == slot]
        require(attempts and type(generation) is int and generation > 0, "missing SDK connect")
        cursor = 0
        for i, row in enumerate(attempts):
            last = i == len(attempts)-1
            require(same_identity(row, run_id, slot, member, generation) and row["attempt"] == i+1
                    and type(row["accepted"]) is bool and row["accepted"] is last
                    and (row["error_code"] is None if last else isinstance(row["error_code"], str))
                    and cursor <= row["start_mono_ns"] <= row["finish_mono_ns"] <= before_ns,
                    "SDK connect sequence or identity")
            cursor = row["finish_mono_ns"]
        result[slot] = dict(member, slot=slot)
    require(sum(len([row for row in rows if row["slot"] == slot]) for slot in SLOTS) == len(rows),
            "unexpected SDK slot")
    return result


def verify_sockets(before, after, members, start, drain):
    first, last = by_slot(before, "pre-window"), by_slot(after, "post-window")
    controller_pids, server_sockets, client_sockets = set(), set(), set()
    for slot in SLOTS:
        a, b = first[slot], last[slot]
        require(a["pid"] == b["pid"] == members[slot]["pid"]
                and a["sampled_mono_ns"] <= start <= drain <= b["sampled_mono_ns"]
                and a["controller_pid"] == b["controller_pid"], "socket sample identity or timing")
        controller_pids.add(a["controller_pid"])
        for key in ("socket", "client_socket", "process_cpu_list", "controller_cpu_list", "grid_thread"):
            require(a[key] == b[key], f"{key} changed")
        s, c = a["socket"], a["client_socket"]
        witness = a["grid_thread"]
        require(s == members[slot]["connection_socket"] and c == members[slot]["connection_client_socket"]
                and witness["affinity"] == str(slot+2) and witness["tid"] > 0 and witness["start_ticks"] > 0
                and witness["observed_mono_ns"] <= a["sampled_mono_ns"], "witness or registered socket changed")
        require(s["inode"] > 0 and c["inode"] > 0 and s["inode"] != c["inode"]
                and s["local"] == c["remote"] and s["remote"] == c["local"]
                and s["state"] == c["state"] == "01", "paired established socket")
        server_sockets.add(s["inode"])
        client_sockets.add(c["inode"])
    require(len(controller_pids) == 1 and len(server_sockets | client_sockets) == 6,
            "one distinct connection per slot")


def verify_state(files, plan, phase, grid):
    preload = files["preload.json"]
    require(preload["confirmed"] == list(range(271)) and preload["failure"] is None
            and preload["plan_sha256"] == phase["plan_sha256"], "preload")
    placement = plan["placement"]
    leader = placement["leader"]
    status_indexes = set()
    journals = None
    for name in ("before.json", "after.json", "after-readback.json"):
        edge = files[name]
        require(edge["placement"] == placement and len(edge["status"]) == 3,
                "three role snapshots")
        keys = {(row["member"], row["dev"], row["inode"], row["mount"]) for row in edge["journals"]}
        require(len(keys) == 3 and (journals is None or keys == journals), "journal identity")
        journals = keys
        for row in edge["status"]:
            require(row["quorum"] is True and row["leader"] == leader["node_id"]
                    and row["term"] == leader["term"] and row["epoch"] == leader["epoch"]
                    and row["epoch"] == grid["epoch"] and number(row["commit"])
                    and row["commit"] == row["applied"], "leader, epoch or applied index")
            status_indexes.add(row["commit"])
    require(len(status_indexes) == 1, "commit or applied index moved during block")
    pre, post = files["state-before.json"], files["state-after.json"]
    keys = pre["keys"]
    require(len(keys) == 271 and keys == post["keys"], "readback")
    for p, row in enumerate(keys):
        require(row["partition"] == p and row["owner"] == placement["primary"][p]
                and row["has_expiry"] is False and row["key"] == digest(plan["keys"][p][0].encode())
                and hex_digest(row["value"]), "readback key")
    m = phase["measurement"]
    start = m["clock"]["start_mono_ns"]
    require(pre["started_ns"] <= pre["finish_ns"] <= start
            and start + m["ledger"]["elapsed_ns"] <= post["started_ns"] <= post["finish_ns"],
            "readback time")
    for row, slot in zip(m["ledger"]["attempts"], plan["slots"]):
        require(row["observed_value_sha256"] == keys[slot["partitions"][0]]["value"], "value digest")
    return next(iter(status_indexes)), journals, max(r['at_ns'] for r in edge['status'])


def verify_quickack(receipt, grid, attempts):
    require(receipt["schema_version"] == 2 and receipt["window"] == "c1-off"
            and receipt["quickack_variant"] == "E" and receipt["passed"] is True
            and receipt["reference_sha256"] == grid["registration_sha256"]
            and receipt["map_sha256"] == grid["map_sha256"]
            and receipt["planned"] == len(attempts), "QUICKACK registration")
    expected = Counter(row["owner_slot"] for row in attempts)
    for slot, row in by_slot(receipt["slots"], "QUICKACK").items():
        require(row["variant"] == "E" and row["expected_values"] == expected[slot]
                and row["passed"] is True, "QUICKACK count by slot")
        for key in ("value", "window_update"):
            before, after = row["before"][key], row["after"][key]
            for point in (before, after):
                require(point["attempts"] == point["successes"] and point["failures"] == point["unbound"] == 0
                        and number(point["attempts"]) and number(point["skipped"]), "QUICKACK failures")
            require(after["skipped"] >= before["skipped"] and after["attempts"] >= before["attempts"],
                    "QUICKACK counter regressed")
            if key == "value":
                require(after["attempts"] - before["attempts"] == expected[slot]
                        and after["skipped"] == before["skipped"], "QUICKACK value count")


def measure(attempts):
    samples = [(row["id"], row["owner_slot"], row["primary"]["reply_ns"] - row["scheduled_ns"])
               for row in attempts if WARM <= row["done_ns"] < END]
    return statistics_for(samples)


def statistics_for(samples):
    def ranks(values):
        n = len(values)
        if not n:
            return dict(count=0, p50_ns=None, p99_ns=None)
        ordered = sorted(values)
        return dict(count=n, p50_ns=statistics.median(ordered), p99_ns=ordered[(99*n+99)//100-1])
    return dict(all=ranks([value for _, _, value in samples]),
                by_slot=[ranks([value for _, owner, value in samples if owner == slot])
                         for slot in sorted(SLOTS)], samples=samples,
                rate_per_second=len(samples)/30)


def within_five_percent(first, second):
    require(type(first) is int and first > 0 and type(second) is int and second > 0, "missing p99")
    return 100 * abs(second-first) <= 5 * first


def compare(first, second):
    a, b = first["all"]["p99_ns"], second["all"]["p99_ns"]
    overlap = {i: (slot, value) for i, slot, value in first["samples"]}
    common_a, common_b = [], []
    for i, slot, value in second["samples"]:
        if i in overlap:
            a_slot, a_value = overlap[i]
            require(a_slot == slot, "common ID owner changed")
            common_a.append((i, slot, a_value))
            common_b.append((i, slot, value))
    def common(rows):
        info = statistics_for(rows)
        return {key: info[key] for key in ("all", "by_slot")}
    return dict(first_ns=a, second_ns=b, delta_percent=100 * (b-a)/a,
                within_five_percent=within_five_percent(a, b),
                common_ids=len(common_a), common_first=common(common_a), common_second=common(common_b))
def checked_file(root, name):
    require(isinstance(name, str) and name not in ("", ".", "..")
            and Path(name).name == name and "/" not in name and "\\" not in name,
            "unexpected receipt file name")
    path = root / name
    require(path.is_file() and not path.is_symlink(), "receipt file missing")
    return path.read_bytes()


def verify_files(root, files, required):
    require(required <= files.keys(), "missing required file pin")
    for name, expected in files.items():
        require(hex_digest(expected) and digest(checked_file(root, name)) == expected,
                f"file pin mismatch for {name}")


def verify_gate(diag, epoch, enabled, *, quiet=False):
    gate = read(diag / f"h4-gate-{epoch:03}.json")
    require(gate["schema_version"] == 1 and gate["epoch"] == epoch
            and gate["enabled"] is enabled and gate["issue"] is None
            and len(gate["prior_total_file_bytes"]) == len(gate["receipts"]) == 3,
            "three gate receipts and epoch required")
    require(0 <= gate["request_started_mono_ns"] <= gate["ack_observed_mono_ns"]
            <= gate["request_started_mono_ns"] + 3_000_000_000, "gate ack timing")
    for ack, prior in zip(gate["receipts"], gate["prior_total_file_bytes"], strict=True):
        require(isinstance(ack, dict) and ack["dropped"] == 0
                and number(prior) and number(ack["written"])
                and number(ack["total_file_bytes"]) and ack["total_file_bytes"] >= prior,
                "missing or lossy gate ACK")
        if quiet:
            require(ack["written"] == 0 and ack["total_file_bytes"] == prior, "markers while OFF")
    return gate


def verify_h6_files(root, marks, members, previous):
    entries = by_slot(marks["files"], "H6 file")
    current = {}
    for slot, member in members.items():
        row = entries[slot]
        pid = member["pid"]
        name = f"h6-{pid}.tsv"
        before = previous[slot]["bytes"] if previous is not None else 0
        require(row["pid"] == pid and row["file"] == name and row["before_bytes"] == before
                and number(row["bytes"]) and before <= row["bytes"], "H6 file identity or boundary")
        if row["present"] is False:
            require(row["bytes"] == row["rows"] == row["event_rows"] == 0 and row["sha256"] is None
                    and not marks["marked"], "missing H6 log during ON")
        else:
            require(row["present"] is True, "H6 file presence")
            raw = root[slot][:row["bytes"]]
            require(len(raw) == row["bytes"] and digest(raw) == row["sha256"]
                    and (not raw or raw.endswith(b"\n")) and raw.count(b"\n") == row["rows"],
                    "H6 file hash, line count or boundary")
            extra = raw[before:]
            if marks["marked"]:
                require(extra and number(row["event_rows"]) and row["event_rows"] > 0,
                        "missing H6 events in ON")
                lines = [line.split(b"\t") for line in extra.splitlines()]
                if before == 0:
                    require(lines[0][0] == b"od7-h6-v1" and lines[1][1:3] == [b"0", b"clock_origin"],
                            "missing H6 header and origin")
                    lines = lines[2:]
                require(len(lines) == row["event_rows"] + 3
                        and lines[0][2] == b"clock_begin" and lines[-2][2] == b"clock_end"
                        and lines[-1][2] == b"block_end"
                        and all(int(fields[1]) == marks["enabled_epoch"] and fields[2] != b"late_event"
                                for fields in lines), "H6 epoch escaped the observed window")
            else:
                require(not extra and row["event_rows"] == 0, "H6 events while OFF")
        current[slot] = row
    return current


def verify_native(diag, end_epoch):
    seal = read(diag / "h4-native-seal.json")
    require(seal["schema_version"] == 1 and seal["fixture_passed"] is True and not seal["errors"],
            "native trace seal")
    raw = {}
    for slot, row in by_slot(seal["files"], "native file").items():
        name = f"h4-member-{slot}.tsv"
        require(row["file"] == name, "native file identity")
        blob = checked_file(diag, name)
        require(len(blob) == row["bytes"] and digest(blob) == row["sha256"]
                and blob.count(b"\n") == row["rows"] and (not blob or blob.endswith(b"\n"))
                and row["complete_last_row"] is True and row["matches_final_ack"] is True
                and row["last_ack"]["epoch"] == end_epoch and row["last_ack"]["enabled"] is False
                and row["last_ack"]["receipt"]["total_file_bytes"] == len(blob), "native file seal")
        raw[slot] = blob
    return raw


def verify_native_block(raw, off, markers, marked):
    seen = []
    for slot, ack in enumerate(off["receipts"]):
        start = off["prior_total_file_bytes"][slot]
        end = ack["total_file_bytes"]
        rows = raw[slot][start:end]
        require(end <= len(raw[slot]) and rows.count(b"\n") == ack["written"]
                and (not rows or rows.endswith(b"\n")), "native block boundary")
        for line in rows.decode().splitlines():
            ns, event, context, *fields = line.split("\t")
            if event in replay.NATIVE_STAGES:
                seen.append(dict(slot=slot, server_mono_ns=int(ns), event=event,
                                 context=context, fields=fields))
    actual = [row for row in markers["rows"] if row["event"] in replay.NATIVE_STAGES] if marked else []
    require(actual == seen, "native GET witnesses differ from sealed rows")


def verify_clocks(diag, index, marked, clock, pre, off, ledger, dispatch):
    window = read(diag / f"window-{index:03}-measurement.json")
    require(window["block_index"] == index and window["marked"] is marked
            and window["clock"] == clock and window["schema_version"] == 1
            and window["phase"] == "measurement" and window["elapsed_ns"] == ledger["elapsed_ns"]
            and window["window_end_ns"] == dispatch["window_end_ns"], "generator clock receipt")
    start = clock["start_mono_ns"]
    drain = window["drain_completed_observed_mono_ns"]
    identity = window["clock_identity"]
    require(identity["clock"] == "CLOCK_MONOTONIC" and identity["boot_id"]
            and identity["time_namespace"] and clock["bridge_before_ns"] <= clock["bridge_after_ns"]
            and clock["bridge_before_ns"] + clock["start_lead_ns"] <= start
            <= clock["bridge_after_ns"] + clock["start_lead_ns"], "clock identity or bracket")
    earliest = clock["bridge_before_ns"] + clock["start_lead_ns"]
    require(pre["ack_observed_mono_ns"] <= earliest and earliest + window["window_end_ns"]
            <= window["window_end_observed_mono_ns"] <= drain
            and earliest + window["elapsed_ns"] <= drain <= off["request_started_mono_ns"],
            "clock order through drain/OFF")
    return window


def load_processes(diag, roster):
    processes = {}
    for member in roster.values():
        pid = member["pid"]
        process = replay.read_trace(diag / f"h6-{pid}.tsv")
        require(pid == process.pid and process.node == replay.raft_node_id(member["node_id"]),
                "H6 process identity")
        processes[pid] = process
    return processes


def inspect_marked(diag, local, phase, plan, roster, leader, window, off, issued, *, commit, processes=None):
    block = dict(local, measurement={"phase": phase["measurement"]["ledger"],
                                    "transport": local["transport"]})
    if processes is None:
        processes = load_processes(diag, roster)
    epoch = local["server_marks"]["epoch"] - 1
    require(all(process.receipts[epoch]["end_epoch"] == off["epoch"] for process in processes.values()),
            "H6 block close epoch")
    witness_bounds = []

    def joined(row):
        role = plan["placement"]["leader"]
        begin = next(mark for mark in row["causal_path"] if mark["event"] == "raft_read_begin")
        require(row["term"] == role["term"] and int(begin["fields"][3]) == role["epoch"]
                and row["quorum_index"] == commit, "wrong ReadIndex term, role epoch or index")
        upper = max(mark["ns"] + processes[mark["pid"]].bounds[epoch].hi for mark in row["causal_path"])
        require(upper <= window["drain_completed_observed_mono_ns"]
                and upper < off["request_started_mono_ns"], "joined path passes drain or OFF")
        witness_bounds.append(off["request_started_mono_ns"] - upper)

    case = BlockInputs(block, plan, roster, processes, diag, roster[leader]["pid"])
    summary = check_block(case, joined, issued_count=issued)
    return dict(paths=len(witness_bounds), coverage=summary["coverage"],
                min_ns_to_off=min(witness_bounds), later_context_acks=summary["later_context_acks"])
def read_block(root, series, ref, grid, diag, native, h6, previous):
    index, marked = ref["index"], ref["marked"]
    folder = root / f"block-{index:03}" / "c1-off"
    blob = checked_file(folder, "h6-block.json")
    require(digest(blob) == ref["sha256"], "block pin")
    local = parse(blob)
    require(local["schema_version"] == 1 and local["release_eligible"] is False
            and local["run_id"] == series["run_id"] and local["position"] == series["position"]
            and local["index"] == index and local["marked"] is marked
            and local["arm"] == ("B" if marked else "A"), "block identity")
    names = {"phase.json", "plan.json", "preload.json", "before.json", "after.json",
             "after-readback.json", "state-before.json", "state-after.json", "quickack.json",
             "marks.json", "transport.json"}
    verify_files(folder, local["files"], names)
    files = {name: read(folder / name) for name in names}
    phase, plan = files["phase.json"], files["plan.json"]
    require(local["plan_sha256"] == phase["plan_sha256"] == local["files"]["plan.json"], "plan hash")
    verify_plan(plan, phase, grid)
    m = phase["measurement"]
    ledger = m["ledger"]
    issue = validate_dispatch(ledger, m["dispatch"], plan["slots"])
    require(local["issued"] == issue["issued"], "issued count differs from dispatch")
    commit, journals, observed_after_readback = verify_state(files, plan, phase, grid)
    start = m["clock"]["start_mono_ns"]
    members = verify_connect(root, grid, files["state-before.json"]["started_ns"])
    for slot in SLOTS:
        ready = read(root / "results" / f"ready-{slot}.json")
        require(ready["slot"] == slot and ready["pid"] == members[slot]["pid"]
                and ready["registration_sha256"] == series["run_id"], "member ready receipt")
    require(local["quickack"] == files["quickack.json"], "QUICKACK sidecar")
    verify_quickack(local["quickack"], grid, ledger["attempts"])
    trace = read(diag / f"local-h6-block-{index:03}.json")
    require(trace["schema_version"] == 1 and trace["block_index"] == index
            and trace["marked"] is marked and trace["issue"] is None
            and trace["pids"] == [members[slot]["pid"] for slot in sorted(SLOTS)], "H6 block receipt")
    pre, enabled, off = (trace[key] for key in ("preload_off_epoch", "enabled_epoch", "disabled_epoch"))
    require(type(pre) is int and pre > 0 and type(off) is int
            and (previous is None or pre == previous["epoch"] + 1)
            and (type(enabled) is int and enabled == pre+1 and off == enabled+1 if marked
                 else enabled is None and off == pre+1), "H6 epoch chain")
    pre_gate = verify_gate(diag, pre, False, quiet=True)
    ready = verify_gate(diag, enabled, True, quiet=True) if marked else pre_gate
    off_gate = verify_gate(diag, off, False, quiet=not marked)
    require(pre_gate["ack_observed_mono_ns"] <= ready["request_started_mono_ns"] if marked else True,
            "overlapping setup gate")
    require(pre_gate["prior_total_file_bytes"] == ready["prior_total_file_bytes"]
            == off_gate["prior_total_file_bytes"]
            and (previous is not None and off_gate["prior_total_file_bytes"] == previous["h4_end"]
                 or previous is None and off_gate["prior_total_file_bytes"] == [0, 0, 0]),
            "native trace continuity")
    window = verify_clocks(diag, index, marked, m["clock"], ready, off_gate, ledger, m["dispatch"])
    drain = window["drain_completed_observed_mono_ns"]
    require(pre_gate["ack_observed_mono_ns"] <= files["state-before.json"]["started_ns"]
            and off_gate["ack_observed_mono_ns"] <= files["state-after.json"]["started_ns"],
            "readback overlaps diagnostic window")
    verify_sockets(local["connections_before"], local["connections_after"], members, start, drain)
    marks = local["server_marks"]
    require(marks == files["marks.json"] and local["transport"] == files["transport.json"],
            "marks or transport sidecar mismatch")
    require(marks["epoch"] == off and marks["receipts"] == off_gate["receipts"], "marker gate mismatch")
    verify_native_block(native, off_gate, marks, marked)
    receipts = verify_h6_files(h6, trace, members, None if previous is None else previous["h6"])
    if previous is not None:
        require(previous["after_readback_ns"] <= pre_gate["request_started_mono_ns"]
                and previous["clock_identity"] == window["clock_identity"]
                and previous["journals"] == journals, "block timing, clock identity or journals changed")
    if marked:
        observed = inspect_marked(diag, local, phase, plan, members, grid["leader_slot"],
                                  window, off_gate, issue["issued"], commit=commit)
    else:
        require(local["transport"] is None and marks["unchanged"] is True
                and marks["expected_total_file_bytes"] == off_gate["prior_total_file_bytes"], "OFF instrumented")
        observed = dict(paths=0, coverage={})
    metrics = measure(ledger["attempts"])
    require(metrics["all"]["p99_ns"] == ref["p99_ns"], "p99 differs from series receipt")
    info = dict(index=index, marked=marked, issue=issue, commit=commit, metrics=metrics,
                trace=observed, plan_sha256=local["plan_sha256"])
    return info, dict(epoch=off, h6=receipts, journals=journals,
                      after_readback_ns=max(observed_after_readback, files["state-after.json"]["finish_ns"]),
                      clock_identity=window["clock_identity"],
                      h4_end=[ack["total_file_bytes"] for ack in off_gate["receipts"]])


def series_run(root, diag, series_sha, build_sha, fixture_sha, *, admitted_aa=None):
    raw = checked_file(root, "h6-series.json")
    require(hex_digest(series_sha) and digest(raw) == series_sha, "independent series pin")
    series = parse(raw)
    require(series["schema_version"] == 1 and series["release_eligible"] is False
            and hex_digest(build_sha) and series["build_sha256"] == build_sha
            and hex_digest(fixture_sha) and series["fixture_sha256"] == fixture_sha,
            "registered build/fixture identity")
    position = series["position"]
    leader, order = POSITIONS[position]
    refs = series["blocks"]
    require(len(refs) == len(order) and all(ref["index"] == i and ref["marked"] is marked
            for i, (ref, marked) in enumerate(zip(refs, order, strict=True), 1)), "registered block order")
    if position == "aa":
        require(series["aa_series_sha256"] is None, "A/A cannot depend on another series")
    else:
        require(admitted_aa and admitted_aa["position"] == "aa" and admitted_aa["passed"]
                and admitted_aa["series_sha256"] == series["aa_series_sha256"], "A/A admission missing")
    base = series["base_files"]
    ready_names = {f"results/ready-{slot}.json" for slot in SLOTS}
    verify_files(root, {name: h for name, h in base.items() if name not in ready_names},
                 {"grid.json", "connect-194.jsonl", "role.json"})
    for slot in SLOTS:
        name = f"ready-{slot}.json"
        expected = series["base_files"][f"results/{name}"]
        require(digest(checked_file(root/"results", name)) == expected, "ready receipt pin")
    inventory = {file.name for file in diag.iterdir()}
    require(series["diag_files"].keys() == inventory, "diagnostic inventory differs from series")
    verify_files(diag, series["diag_files"], {"h4-native-seal.json", "local-h6-seal.json"})
    grid = read(root / "grid.json")
    require(grid["registration_sha256"] == series["run_id"] and hex_digest(series["run_id"])
            and grid["build_sha256"] == build_sha and grid["leader_slot"] == leader, "grid registration")
    role = read(root / "role.json")
    require(role["release_eligible"] is False and role["leader_slot"] == leader
            and role["r11_projection_sha256"] == grid["map_sha256"] == role_hash(grid, 2) == R11
            and role["diagnostic_role_sha256"] == role_hash(grid, leader), "R11 or diagnostic role digest")
    needed = {"h4-native-seal.json", "local-h6-seal.json",
              *(f"h4-member-{slot}.tsv" for slot in SLOTS)}
    epoch = 0
    for ref in refs:
        index = ref["index"]
        needed.update((f"window-{index:03}-measurement.json", f"local-h6-block-{index:03}.json"))
        for _ in range(3 if ref["marked"] else 2):
            epoch += 1
            needed.add(f"h4-gate-{epoch:03}.json")
    if any(order):
        needed.update(f"h6-{row['pid']}.tsv" for row in grid["members"])
    require(needed <= series["diag_files"].keys(), "missing diagnostic file pin")
    native = verify_native(diag, epoch)
    h6 = {}
    for slot, member in enumerate(grid["members"]):
        name = f"h6-{member['pid']}.tsv"
        h6[slot] = checked_file(diag, name) if name in series["diag_files"] else b""
    measured, previous = [], None
    for ref in refs:
        info, previous = read_block(root, series, ref, grid, diag, native, h6, previous)
        if measured:
            require(info["commit"] == measured[-1]["commit"] + 271, "unexpected index between blocks")
            require(info["plan_sha256"] == measured[0]["plan_sha256"], "plan changed between blocks")
        measured.append(info)
    verify_final(diag, previous, grid, h6, native)
    pairs = [compare(a["metrics"], b["metrics"]) for a, b in zip(measured[::2], measured[1::2], strict=True)]
    if position == "aa":
        outcome = all(pair["within_five_percent"] for pair in pairs)
        require(series["aa_passed"] is outcome, "A/A verdict differs")
    else:
        require(series["aa_passed"] is None, "A/A verdict only belongs to control")
        off, on = sorted(measured, key=lambda block: block["marked"])
        pairs = [compare(off["metrics"], on["metrics"])]
        outcome = True
    for record in measured:
        record["metrics"].pop("samples")
    return dict(schema_version=1, release_eligible=False, position=position, series_sha256=series_sha,
                run_id=series["run_id"], passed=outcome, blocks=measured, pairs=pairs)
def verify_final(diag, previous, grid, h6, native):
    seal = read(diag / "local-h6-seal.json")
    require(seal["schema_version"] == 1 and seal["fixture_passed"] is True and seal["issue"] is None,
            "H6 final seal")
    markers = {f"h6-{row['pid']}.tsv" for row in grid["members"]}
    require(all(file.name in markers for file in diag.glob("h6-*.tsv")), "foreign H6 file")
    for slot, member in enumerate(grid["members"]):
        old = previous["h6"][slot]
        row = by_slot(seal["files"], "H6 final file")[slot]
        keys = ("slot", "pid", "file", "bytes", "rows", "sha256", "present")
        require(all(row[key] == old[key] for key in keys) and row["bytes"] == len(h6[slot])
                and (diag / row["file"]).is_file() is row["present"]
                and previous["h4_end"][slot] == len(native[slot])
                and row["pid"] == member["pid"], "final raw boundaries changed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--diag", type=Path, required=True)
    parser.add_argument("--series-sha256", required=True)
    parser.add_argument("--build-sha256", required=True)
    parser.add_argument("--fixture-sha256", required=True)
    parser.add_argument("--aa-root", type=Path)
    parser.add_argument("--aa-diag", type=Path)
    parser.add_argument("--aa-sha256")
    args = parser.parse_args()
    try:
        aa = None
        if any((args.aa_root, args.aa_diag, args.aa_sha256)):
            require(all((args.aa_root, args.aa_diag, args.aa_sha256)), "incomplete A/A input")
            aa = series_run(args.aa_root, args.aa_diag, args.aa_sha256, args.build_sha256, args.fixture_sha256)
        result = series_run(args.root, args.diag, args.series_sha256, args.build_sha256,
                            args.fixture_sha256, admitted_aa=aa)
        print(json.dumps(result, indent=2))
        return 0 if result["passed"] else 2
    except (OSError, KeyError, TypeError, ValueError, IndexError, OverflowError) as error:
        print(json.dumps({"schema_version": 1, "release_eligible": False, "issue": str(error),
                          "witnesses": getattr(error, "witnesses", {})}, indent=2))
        return 2


if __name__ == "__main__":
    sys.exit(main())

"""Verify §156 resource snapshots, clock identity, and raw H4 trace receipts."""

import hashlib
import re

from od7_verify_fixture import file_bytes, integer, read_json, require
from od7_verify_h4 import phase_clock
from od7_verify_h4_ax42 import resource_counter


def clock_identity(identity):
    require(set(identity) == {"clock", "boot_id", "time_namespace"} and
            identity["clock"] == "CLOCK_MONOTONIC" and
            re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", identity["boot_id"]) and
            re.fullmatch(r"time:\[[1-9][0-9]*\]", identity["time_namespace"]),
            "invalid fixture monotonic clock identity")
    return identity


def thread_snapshot(outer, sample, label):
    require(sample["process"] == outer["process"], f"{label}: wrong process roster")
    threads = sample["threads"]
    require(set(threads) in ({"Ok"}, {"Err"}), f"{label}: invalid TID snapshot")
    if "Err" in threads:
        return {}, None
    rows, seen, errors = {}, set(), []
    for thread in threads["Ok"]:
        tid = thread["tid"]
        require(integer(tid) and tid > 0 and tid not in seen, f"{label}: duplicate or invalid TID")
        seen.add(tid)
        phase_clock([outer["read_end_mono_ns"], thread["read_begin_mono_ns"],
                     thread["read_end_mono_ns"]], f"{label}/{tid}")
        entries = [thread[key] for key in ("counters", "voluntary", "involuntary")]
        require(all(set(entry) in ({"Ok"}, {"Err"}) for entry in entries),
                f"{label}: invalid task counter result")
        if any("Err" in entry for entry in entries):
            errors.append(tid)
            continue
        cpu = resource_counter(entries[0], f"{label}/{tid}")
        switches = [entry["Ok"] for entry in entries[1:]]
        require(all(integer(value) for value in switches), f"{label}: invalid switch count")
        rows[tid, cpu["start_ticks"]] = (
            (cpu["user_ticks"], cpu["system_ticks"], *switches),
            [thread["read_begin_mono_ns"], thread["read_end_mono_ns"]],
        )
    return rows, errors


def resource_interval(first, last, first_threads, last_threads, duration, hz, label):
    a = resource_counter(first["usage"], label)
    b = resource_counter(last["usage"], label)
    require(a["start_ticks"] == b["start_ticks"], f"{label}: changed process incarnation")
    keys = ("user_ticks", "system_ticks", "voluntary", "involuntary")
    process_delta = [b[key] - a[key] for key in keys[:2]]
    require(min(process_delta) >= 0, f"{label}: reversed process counters")
    a_threads, a_errors = thread_snapshot(first, first_threads, label)
    b_threads, b_errors = thread_snapshot(last, last_threads, label)
    matched, totals = [], [0] * len(keys)
    for tid, start in sorted(a_threads.keys() & b_threads.keys()):
        (a_values, a_clock), (b_values, b_clock) = a_threads[tid, start], b_threads[tid, start]
        phase_clock([*a_clock, *b_clock], f"{label}/{tid}")
        delta = [y - x for x, y in zip(a_values, b_values)]
        require(min(delta) >= 0, f"{label}/{tid}: reversed TID counters")
        matched.append({"tid": tid, "start_ticks": start, **dict(zip(keys, delta)),
                        "snapshot_interval_bounds_ns": [b_clock[0] - a_clock[1],
                                                        b_clock[1] - a_clock[0]]})
        totals = [x + y for x, y in zip(totals, delta)]
    return {
        "process": first["process"], "process_start_ticks": a["start_ticks"],
        "duration_ns": duration, "clk_tck": hz, "duration_below_tick_quantum": duration * hz < 10**9,
        **dict(zip(keys[:2], process_delta)),
        "process_snapshot_interval_bounds_ns": [last["read_begin_mono_ns"] - first["read_end_mono_ns"],
                                                last["read_end_mono_ns"] - first["read_begin_mono_ns"]],
        "matched_tids": matched, "matched_tid_totals": dict(zip(keys, totals)) if matched else None,
        "unmatched_before": sorted(a_threads.keys() - b_threads.keys()),
        "unmatched_after": sorted(b_threads.keys() - a_threads.keys()),
        "unreadable_before": a_errors, "unreadable_after": b_errors,
    }


def verify_window(side, phase, index, name, marked, run):
    label = f"block {index}/{name}"
    require(side["schema_version"] == 1 and (side["block_index"], side["phase"], side["marked"])
            == (index, name, marked), f"{label}: wrong sidecar identity")
    clock = phase["clock"]
    window, elapsed = phase["window_end_ns"], phase["phase"]["elapsed_ns"]
    require(side["clock"] == clock and side["window_end_ns"] == window and side["elapsed_ns"] == elapsed,
            f"{label}: sidecar uses a different H4 phase clock")
    lower = clock["bridge_before_ns"] + clock["start_lead_ns"]
    observed_window = side["window_end_observed_mono_ns"]
    observed_end = side["drain_completed_observed_mono_ns"]
    phase_clock([lower + window, observed_window, observed_end], label)
    phase_clock([lower + elapsed, observed_end], label)
    resources = side["resources"]
    require(all(resources[key] == phase["resources"][key] for key in ("before", "window_end", "after"))
            and [row["process"] for row in resources["window_end_threads"]] == run["processes"],
            f"{label}: wrong resource snapshot or TID roster")
    rows = []
    for before, window_end, window_threads, after in zip(
        *(resources[key] for key in ("before", "window_end", "window_end_threads", "after"))
    ):
        phase_clock([before["read_end_mono_ns"], observed_window, window_end["read_begin_mono_ns"],
                     window_end["read_end_mono_ns"], observed_end, after["read_begin_mono_ns"]], label)
        require(all(thread["read_end_mono_ns"] <= observed_end
                    for thread in window_threads["threads"].get("Ok", [])),
                f"{label}: a window-end TID snapshot crosses the drain observation")
        if name == "warmup":
            rows.append({"warmup": resource_interval(before, after, before, after, elapsed,
                                                       run["clk_tck"], label)})
        else:
            rows.append({
                "window": resource_interval(before, window_end, before, window_threads, window,
                                            run["clk_tck"], label),
                "drain": resource_interval(window_end, after, window_threads, after, elapsed - window,
                                           run["clk_tck"], label),
            })
    return {"clock_identity": clock_identity(side["clock_identity"]), "cpu": rows}


def verify_marker_tsv(path, export, gates, slot, complete):
    require(path.is_file() and not path.is_symlink(), f"missing or unsafe raw marker file {path.name}")
    sha, bytes_seen, rows, last = hashlib.sha256(), 0, 0, b"\n"
    with path.open("rb") as stream:
        for gate in gates:
            receipt = gate["receipts"][slot]
            if receipt is None:
                require(not complete, f"missing marker receipt at epoch {gate['epoch']}")
                continue
            previous = gate["prior_total_file_bytes"][slot]
            requested = receipt["total_file_bytes"]
            require(integer(requested) and requested >= bytes_seen,
                    f"{path.name}: reversed byte boundary at epoch {gate['epoch']}")
            if complete:
                require(previous == bytes_seen and receipt["dropped"] == 0,
                        f"{path.name}: changed prior byte boundary or dropped rows")
            added_rows = 0
            while bytes_seen < requested:
                chunk = stream.read(min(requested - bytes_seen, 1024 * 1024))
                require(chunk, f"{path.name}: missing raw bytes at epoch {gate['epoch']}")
                sha.update(chunk)
                bytes_seen += len(chunk)
                added_rows += chunk.count(b"\n")
                last = chunk[-1:]
            rows += added_rows
            if complete:
                require(receipt["written"] == added_rows and last == b"\n" and
                        (not gate["enabled"] or added_rows == 0),
                        f"{path.name}: marker rows, byte seam or ON count mismatch")
        while chunk := stream.read(1024 * 1024):
            sha.update(chunk)
            bytes_seen += len(chunk)
            rows += chunk.count(b"\n")
            last = chunk[-1:]
    require((bytes_seen, rows, last == b"\n", sha.hexdigest())
            == (export["bytes"], export["rows"], export["complete_last_row"], export["sha256"]),
            f"{path.name}: raw marker hash, size or row seal mismatch")
    if complete:
        require(gates and export["matches_final_ack"] is True and export["last_ack"] == {
            "epoch": gates[-1]["epoch"], "enabled": False, "receipt": gates[-1]["receipts"][slot],
        } and export["last_ack"]["receipt"]["total_file_bytes"] == bytes_seen,
                f"{path.name}: missing or mismatched final OFF boundary")


def verify_marker_seal(diag, blocks, complete):
    raw = file_bytes(diag, "h4-native-seal.json")
    seal = read_json(raw)
    require(seal["schema_version"] == 1 and
            (not complete or (seal["fixture_passed"] is True and not seal["errors"])),
            "successful native fixture has incomplete marker export")
    gates = []
    for epoch, path in enumerate(sorted(diag.glob("h4-gate-*.json")), 1):
        require(path.name == f"h4-gate-{epoch:03}.json", "missing or duplicate marker gate receipt")
        value = read_json(file_bytes(diag, path.name))
        require(value["schema_version"] == 1 and value["epoch"] == epoch and
                type(value["enabled"]) is bool and len(value["receipts"]) == 3 and
                len(value["prior_total_file_bytes"]) == 3,
                f"malformed gate receipt {epoch}")
        phase_clock([value["request_started_mono_ns"], value["ack_observed_mono_ns"]], f"gate {epoch}")
        require(not complete or value["issue"] is None, f"gate {epoch} failed")
        gates.append(value)
    if complete:
        expected = [enabled for marked, _ in blocks
                    for enabled in ([True, False] if marked else [False])]
        require([value["enabled"] for value in gates] == expected, "marker gates differ from native block order")
        for _, receipt in blocks:
            require(gates[receipt["epoch"] - 1]["receipts"] == receipt["receipts"],
                    "sidecar marker receipt differs from native block receipt")
        require([entry["slot"] for entry in seal["files"]] == [0, 1, 2], "incomplete member marker export")
    for export in seal["files"]:
        slot = export["slot"]
        require(integer(slot) and slot < 3 and export["file"] == f"h4-member-{slot}.tsv",
                "malformed marker export entry")
        verify_marker_tsv(diag / export["file"], export, gates, slot, complete)
    return seal

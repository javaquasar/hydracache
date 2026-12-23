"""Reconcile the H4′ observer metadata, fixture receipts and saved packet projection."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import sys

from observe_install import HERE, OBSERVER

sys.path.insert(0, str(HERE.parent / "od7-h56/h5"))
import analyze as h5
import delivery
from report import separation


PAUSE_NS = 25_000_000
LONG_REPLY_NS = 40_000_000
MIN_ELIGIBLE_READS = 10
TAIL_START = 48_661
TAIL_SIZE = 491
STRICT_UPPER_LIMIT = 24
MAX_TCP_CLOCK_WIDTH_NS = 10_000  # §156 clock projection ceiling.


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def ordered(first, second):
    return bool(first and second and first[1] < second[0])


def strict_full(detail, successor_request):
    if not detail["strict_ordered_ack_carrier_is_successor"]:
        return False
    prior = detail["first_covering_prior_ack"]["clock_ns"]
    prefix = detail["reply_tx_prefix_completed_ns"]
    successor_prefix = successor_request.get("tx_prefix_completed_ns")
    return (detail["carrier_relation"] == "contains_successor_request_range"
            and bool(successor_prefix) and successor_prefix[1] <= prior[1]
            and ordered(detail.get("prior_tx_prefix_completed_ns"), prior)
            and ordered(prior, prefix)
            and ordered(prefix, [detail["decode_ns"]] * 2))


def ack_relative(first_ack, call):
    if call is None:
        return "no_call"
    if first_ack is None:
        return "indeterminate"
    clock = first_ack["clock_ns"]
    call_clock = [call["lo_ns"], call["hi_ns"]]
    if ordered(clock, call_clock):
        return "before_call"
    if ordered(call_clock, clock):
        return "after_call"
    return "indeterminate"


def pause_attribution(detail, matched):
    if len(matched) != 1 or matched[0]["status"] != "resolved" or detail["status"] != "resolved":
        return "indeterminate"
    prior = detail["first_covering_prior_ack"]
    require(prior == matched[0]["first_covering_ack"], "WINDOW_UPDATE covering ACK witnesses differ")
    tx = detail["reply_tx_prefix_completed_ns"]
    delay = detail["final_write_to_tx_prefix_ns"]
    if delay is None or not (ordered(prior["clock_ns"], tx) or ordered(tx, prior["clock_ns"])):
        return "indeterminate"
    if delay[0] >= PAUSE_NS:
        return "at_least_25ms"
    if delay[1] < PAUSE_NS:
        return "below_25ms"
    return "indeterminate"


def strict_class(detail, successor_request, has_successor):
    if strict_full(detail, successor_request):
        return "strict"
    if not has_successor or detail["outstanding_class"] == "no_outstanding_bytes":
        return "excluded"
    if detail["outstanding_class"] in {"previous_reply_data", "standalone_window_update"}:
        if detail["carrier_relation"] in {"pure_ack", "disjoint_from_successor_request",
                                           "contains_successor_request_terminal_byte",
                                           "overlaps_successor_without_terminal_byte"}:
            return "excluded"
        ack = detail["first_covering_prior_ack"]
        if ack:
            ack_clock = ack["clock_ns"]
            write = detail["reply_final_write_ns"]
            poll = [detail["next_poll"][0]] * 2 if detail["next_poll"] else None
            if (ordered(ack_clock, write) or ordered(ack_clock, poll)
                    or ordered(detail["reply_final_tx_ns"], ack_clock)
                    or ordered(ack_clock, detail["prior_tx_prefix_completed_ns"])):
                return "excluded"
    # Uncertain ordering, a shared record or a range without a witness can still hide a strict link.
    return "potentially_strict"


def rank(timings):
    timings = sorted(timings)
    if not timings:
        return {"n": 0, "over_40ms": 0, "p99_9_ns": None, "p99_99_ns": None}
    size = len(timings)
    return {"n": size, "over_40ms": sum(value > LONG_REPLY_NS for value in timings),
            "p99_9_ns": timings[(999 * size + 999) // 1000 - 1],
            "p99_99_ns": timings[(9999 * size + 9999) // 10000 - 1]}


class Observation:
    def __init__(self):
        self.reads = []
        self.boundaries = []
        self.checkpoints = {}
        self.sockets = defaultdict(dict)

    def read_process(self, path, clock):
        pid, rows, checkpoints = h5_read_process(path, clock)
        self.checkpoints[pid] = checkpoints
        filtered = []
        for row in rows:
            event = row["event"]
            if event == "window_read":
                self.reads.append((pid, row))
                continue
            if event == "window_boundary":
                self.boundaries.append((pid, row))
                continue
            filtered.append(row)
            if event == "socket":
                self.sockets[pid][row["socket"]] = h5.Socket(pid, row)
            elif event in ("frame", "io"):
                self.sockets[pid][row["socket"]].add(row)
        return pid, filtered, checkpoints


h5_read_process = h5.read_process


def frame_index(source):
    source.prepare()
    frames = source.ordered_frames
    ends = [row["plain_hi"] for row in frames]
    previous = 0
    for ordinal, (frame, end) in enumerate(zip(frames, ends), 1):
        require(frame["frame"] == ordinal and end == previous + 9 + frame["length"],
                "server frame plaintext boundaries are incomplete")
        if frame["ty"] == 8 and frame["length"] == 4:
            require(type(frame.get("window_increment_nonzero")) is bool,
                    "WINDOW_UPDATE frame is missing its increment validity bit")
        previous = end
    return ends


def read_shape(source, ends, read):
    lo, hi = read["plain_lo"], read["plain_hi"]
    start = bisect_right(ends, lo)
    stop = bisect_left(ends, hi) + 1
    frames = source.ordered_frames[start:stop]
    require(frames and stop <= len(ends), "marked plaintext read exceeds the retained server frames")
    windows = [row for row in frames if row["ty"] == 8]
    if not windows:
        return "no_window_update", frames
    if (ends[start - 1] if start else 0) != lo or ends[stop - 1] != hi:
        return "partial_frame", frames
    if len(windows) != len(frames):
        return "mixed_frames", frames
    if any(row["length"] != 4 or not row["window_increment_nonzero"] for row in windows):
        return "invalid_window_update", frames
    return "eligible", frames


def window_clock_bounds(window):
    clock = window["clock"]
    before, after, lead, start = (clock[field] for field in (
        "bridge_before_ns", "bridge_after_ns", "start_lead_ns", "start_mono_ns"))
    issued, elapsed, observed_end, observed_drain = (window[field] for field in (
        "window_end_ns", "elapsed_ns", "window_end_observed_mono_ns", "drain_completed_observed_mono_ns"))
    require(all(type(value) is int and value >= 0 for value in
                (before, after, lead, start, issued, elapsed, observed_end, observed_drain))
            and before <= after and before + lead <= start <= after + lead and issued <= elapsed,
            "invalid fixture window clock bridge or durations")
    earliest_end = before + lead + issued
    earliest_drain = before + lead + elapsed
    require(earliest_end <= observed_end <= observed_drain and earliest_drain <= observed_drain,
            "impossible fixture dispatch or drain time")
    return earliest_end, earliest_drain


def verify_native_window(window, block, cpu, index, registration, clock_identity):
    native = block["measurement"]
    require(window["schema_version"] == 1 and window["phase"] == "measurement" and window["marked"] is True
            and window["block_index"] == block["index"] == index and block["marked"] is True
            and window["clock_identity"] == clock_identity and window["clock"] == native["clock"]
            and window["window_end_ns"] == native["window_end_ns"]
            and window["elapsed_ns"] == native["phase"]["elapsed_ns"],
            "marked clock sidecar differs from native H4 measurement")
    require(all(cpu[field] == registration[field]
                for field in ("schema_version", "quickack_variant", "map_sha256", "reference_sha256"))
            and cpu["passed"] is True and cpu["phase"] == "measurement" and cpu["block_index"] == index
            and cpu["generator"] == block["generator"] and cpu["clock"] == window["clock"]
            and cpu["window_end_ns"] == window["window_end_ns"] and cpu["elapsed_ns"] == window["elapsed_ns"],
            "CPU timing receipt differs from native H4 measurement")
    earliest_end, earliest_drain = window_clock_bounds(window)
    samples = cpu["boundaries"]
    before, window_end, after = ((samples[phase]["read_begin_mono_ns"], samples[phase]["read_end_mono_ns"])
                                 for phase in ("before", "window_end", "after"))
    require(all(type(value) is int and value >= 0 for sample in (before, window_end, after) for value in sample)
            and before[0] <= before[1] <= window["clock"]["bridge_before_ns"]
            and earliest_end <= window_end[0] <= window_end[1] <= window["window_end_observed_mono_ns"]
            and window["window_end_observed_mono_ns"] <= after[0]
            and earliest_drain <= after[0] <= after[1] <= window["drain_completed_observed_mono_ns"],
            "marked clock sidecar contradicts native CPU timing brackets")


def verify_read_coverage(observation, generator, client_peers, windows):
    """Reconcile per-socket begin/end snapshots against the full marked read ledger."""
    snapshots = {}
    for pid, row in observation.boundaries:
        index, pair, begin = row["block"], (row["local"], row["peer"]), row["begin"]
        require(pid == generator and index in windows and pair in client_peers and type(begin) is bool,
                "plaintext read snapshot is outside its marked generator block or socket")
        require(all(type(row[name]) is int and row[name] >= 0 for name in ("plain_hi", "reads", "mono_ns")),
                "invalid plaintext read snapshot")
        h5.put_unique(snapshots, (index, pair, begin), row, "plaintext read cursor snapshot")
    keys = {(index, pair) for index in windows for pair in client_peers}
    require(client_peers and len(snapshots) == len(keys) * 2
            and all((index, pair, side) in snapshots for index, pair in keys for side in (True, False)),
            "missing marked plaintext read begin or end snapshot")
    cursors = {}
    previous = {}
    checkpoints = observation.checkpoints[generator]
    for window in windows.values():
        window_clock_bounds(window)
    for index, pair in sorted(keys):
        first, last = (snapshots[index, pair, side] for side in (True, False))
        window = windows[index]
        previous_checkpoint = max((stamp for block, stamp in checkpoints.items() if block < index), default=0)
        require(previous_checkpoint <= first["mono_ns"] <= window["clock"]["bridge_before_ns"]
                and window["drain_completed_observed_mono_ns"] <= last["mono_ns"]
                and last["mono_ns"] <= checkpoints[index]
                and first["mono_ns"] <= last["mono_ns"] and first["plain_hi"] <= last["plain_hi"]
                and first["reads"] <= last["reads"], "marked plaintext snapshots do not enclose the fixture window")
        if older := previous.get(pair):
            require(older["mono_ns"] <= first["mono_ns"] and older["plain_hi"] <= first["plain_hi"]
                    and older["reads"] <= first["reads"], "marked plaintext read windows overlap or regress")
        previous[pair] = last
        cursors[index, pair] = first["plain_hi"], first["reads"], first["mono_ns"]
    for pid, read in observation.reads:
        key = read["block"], (read["local"], read["peer"])
        require(pid == generator and key in cursors, "plaintext read is outside its marked generator block or socket")
        lo, number, earlier = cursors[key]
        last = snapshots[key[0], key[1], False]
        require(read["plain_lo"] == lo < read["plain_hi"] <= last["plain_hi"]
                and read["read_number"] == number + 1 <= last["reads"]
                and earlier <= read["poll_began_ns"] <= read["observed_ns"] <= read["mono_ns"] <= last["mono_ns"],
                "marked plaintext read ledger has a gap, overlap or foreign window")
        cursors[key] = read["plain_hi"], read["read_number"], read["mono_ns"]
    require(all(cursor[:2] == (snapshots[key[0], key[1], False]["plain_hi"], snapshots[key[0], key[1], False]["reads"])
                for key, cursor in cursors.items()), "marked plaintext read ledger does not reach the end snapshot")
    return snapshots


def window_witness(source, frames, trace, read):
    lo, hi = frames[0]["lo"], frames[-1]["hi"]
    write = delivery.io_boundary(source.cover(True, lo, hi))
    result = {"frame_ordinals": [row["frame"] for row in frames], "ciphertext": [lo, hi],
              "write_ns": write, "status": "unresolved", "reason": "shared_or_incomplete_tls_range"}
    overlaps = source.overlaps(lo, hi)
    if overlaps != frames or any(a["hi"] < b["lo"] for a, b in zip(frames, frames[1:])):
        return result
    ack = trace.covering_ack(hi) if trace else None
    terminal = trace.covering_tx(hi) if trace else None
    prefix = trace.covering_tx_prefix(hi) if trace else None
    if not (write and ack and terminal and prefix):
        result["reason"] = "missing_window_update_write_ack_or_tx_prefix"
        return result
    if (prefix[0] > min(ack["clock_ns"][1], read["observed_ns"])
            or write[0] > terminal[1]):
        result["reason"] = "incompatible_window_update_clocks"
        return result
    call = read["call"]
    result.update(status="resolved", reason=None, first_covering_ack=ack, terminal_tx_ns=terminal,
                  tx_prefix_ns=prefix,
                  read_to_ack_ns=separation([read["observed_ns"]] * 2, ack["clock_ns"]),
                  call_to_ack_ns=separation([call["lo_ns"], call["hi_ns"]], ack["clock_ns"]) if call else None,
                  ack_vs_call=ack_relative(ack, call))
    return result


def counter_receipt(path, index, variant, map_hash, reference_hash):
    data = h5.load(path)
    require(data["schema_version"] == 2 and data["window"] == f"block-{index:03}-measurement"
            and data["quickack_variant"] == variant and data["map_sha256"] == map_hash
            and data["reference_sha256"] == reference_hash and data["passed"] is True,
            f"QUICKACK receipt is not bound to the registered measurement {index}")
    slots = {row["slot"]: row for row in data["slots"]}
    require(set(slots) == {0, 1, 2} and len(data["slots"]) == 3, "missing QUICKACK physical slots")
    counts = {}
    for slot, row in slots.items():
        require(row["variant"] == variant and row["passed"] is True, "QUICKACK slot did not pass")
        before, after = (row[point]["window_update"] for point in ("before", "after"))
        keys = {"attempts", "successes", "failures", "unbound", "skipped"}
        require(set(before) == set(after) == keys
                and all(type(before[key]) is type(after[key]) is int and 0 <= before[key] <= after[key] for key in keys)
                and after["failures"] == after["unbound"] == 0
                and before["attempts"] == before["successes"]
                and after["attempts"] == after["successes"], "QUICKACK counters did not settle")
        counts[slot] = {key: after[key] - before[key] for key in keys}
    return counts


def reconcile_windows(observation, primary, directions, windows, evidence, variant, map_hash, reference_hash, output, identity):
    generator, = (p["pid"] for p in primary["processes"] if p["role"] == "generator")
    members = {p["pid"]: p["slot"] for p in primary["processes"] if p["role"] == "member"}
    marked = {int(index) for index, row in primary["blocks"].items() if row.get("measurement") and row["marked"]}
    require(marked, "missing explicitly marked measurements")
    receipts = {index: evidence / f"quickack-block-{index:03}-measurement.json" for index in marked}
    expected = {index: counter_receipt(path, index, variant, map_hash, reference_hash)
                for index, path in receipts.items()}
    observed = defaultdict(Counter)
    connections = {}
    for pid, sockets in observation.sockets.items():
        if pid not in members:
            continue
        for source in sockets.values():
            h5.put_unique(connections, (source.peer, source.local), source, "server window socket pair")
    client_peers = {(s.local, s.peer) for s in observation.sockets[generator].values()}
    require(client_peers <= connections.keys(), "marked reader has no reverse member TLS socket")
    snapshots = verify_read_coverage(observation, generator, client_peers, windows)
    index_by_source = {pair: frame_index(connections[pair]) for pair in client_peers}
    for (_, pair, begin), snapshot in snapshots.items():
        if not begin:
            ends = index_by_source[pair]
            require(snapshot["plain_hi"] <= (ends[-1] if ends else 0),
                    "marked plaintext end snapshot exceeds the retained server frames")
    witnesses = defaultdict(list)
    statuses = defaultdict(Counter)
    for pid, row in observation.reads:
        index, pair = row["block"], (row["local"], row["peer"])
        require(pid == generator and index in marked and pair in client_peers and pair in connections,
                "WINDOW_UPDATE read has no marked generator/physical-member binding")
        source = connections[pair]
        call = row["call"]
        should_call = row["standalone"] and variant in {"D", "E"}
        require(type(row["standalone"]) is bool and type(row["skipped"]) is int and row["skipped"] >= 0,
                "invalid WINDOW_UPDATE classifier observation")
        require((call is not None) == should_call, "missing or unexpected WINDOW_UPDATE option call")
        if call is not None:
            require(call["succeeded"] is True
                    and row["observed_ns"] <= call["lo_ns"] <= call["hi_ns"] <= row["mono_ns"],
                    "failed or unbound WINDOW_UPDATE option call")
        slot = members[source.pid]
        tally = observed[index, slot]
        tally["attempts"] += int(should_call)
        tally["successes"] += int(should_call)
        tally["skipped"] += row["skipped"] + int(row["standalone"] and not should_call)
        shape, frames = read_shape(source, index_by_source[pair], row)
        eligible = shape == "eligible"
        statuses[index]["positive_plaintext_reads"] += 1
        statuses[index][f"independent_{shape}"] += 1
        statuses[index]["classifier_false_negative"] += int(eligible and not row["standalone"])
        statuses[index]["classifier_false_positive"] += int(not eligible and row["standalone"])
        statuses[index]["classifier_skipped_total"] += row["skipped"]
        detail = {"status": "non_standalone_read", "reason": None}
        if eligible:
            detail = window_witness(source, frames, directions.get(source.ports), row)
            key = index, source.ports, tuple(detail["ciphertext"])
            witnesses[key].append(detail)
            statuses[index]["eligible"] += 1
            statuses[index]["successful_calls"] += int(should_call)
            statuses[index][f"ack_{detail.get('ack_vs_call', ack_relative(None, call))}"] += 1
        statuses[index][detail["status"]] += 1
        write_row(output, {**row, **identity, "physical_slot": slot, "independent_read_shape": shape,
                           "consumed_frame_ordinals": [frame["frame"] for frame in frames], "wire": detail})
    for index, slots in expected.items():
        for slot, counts in slots.items():
            require(all(value == observed[index, slot][key] for key, value in counts.items()),
                    f"WINDOW_UPDATE receipts disagree with per-read records in block {index}, slot {slot}")
    return witnesses, statuses, {str(path): h5.digest(path) for path in receipts.values()}


def write_row(output, row):
    output.write(json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")


def classify_get(row, joined, directions, witnesses, marked, native):
    detail = {"block": row["block"], "id": row["id"], "arm": row["arm"],
              "fixture_latency_ns": row["fixture_latency_ns"], "status": "unmarked",
              "strict_class": "unmarked", "window_pause": "not_evaluated"}
    if not marked:
        require(row["generation"] is None, "unmarked measurement acquired SDK submits")
        return detail
    detail.update(delivery.attributable(row, joined, directions))
    detail["final_write_to_tx_prefix_ns"] = separation(detail["reply_final_write_ns"],
                                                       detail["reply_tx_prefix_completed_ns"])
    successor = joined[tuple(row["next_poll"][1])]["request"] if row["next_poll"] else None
    pair = delivery.at_pair(row["reply"])
    prior_range = detail["outstanding_range"]
    prior_prefix = (directions[pair].covering_tx_prefix(prior_range[1])
                    if pair is not None and prior_range and prior_range[0] < prior_range[1] else None)
    detail["prior_tx_prefix_completed_ns"] = prior_prefix
    detail["successor_request_ciphertext"] = successor.get("ciphertext") if successor else None
    detail["successor_request_tx_prefix_completed_ns"] = successor.get("tx_prefix_completed_ns") if successor else None
    detail["strict_class"] = strict_class(detail, successor or {}, native["successor_id"] is not None)
    detail["strict_full_successor_ack"] = detail["strict_class"] == "strict"
    frame_types = detail["outstanding_frame_types"]
    window_candidate = bool(frame_types) and frame_types == [8] and bool(prior_range)
    if window_candidate:
        key = row["block"], pair, tuple(prior_range)
        detail["window_pause"] = pause_attribution(detail, witnesses.get(key, []))
        ack, tx = detail["first_covering_prior_ack"], detail["reply_tx_prefix_completed_ns"]
        if ack and ordered(ack["clock_ns"], tx):
            detail["window_ack_vs_reply_tx"] = "before_tx"
        elif ack and ordered(tx, ack["clock_ns"]):
            detail["window_ack_vs_reply_tx"] = "after_tx"
        else:
            detail["window_ack_vs_reply_tx"] = "indeterminate"
    elif detail["outstanding_class"] in {"unresolved", "mixed_frames"} and (not frame_types or 8 in frame_types):
        detail["window_pause"] = "indeterminate"
    detail["window_link_candidate"] = window_candidate
    return detail


def replay(args):
    observation = Observation()
    output = args.out.resolve()
    require(output != OBSERVER and output.is_relative_to(OBSERVER), "use a fresh observer output subdirectory")
    output.mkdir(parents=True)
    try:
        return reconcile(args, observation, output)
    except (OSError, KeyError, ValueError, TypeError, StopIteration) as error:
        reason = "an observer process log has no start row" if isinstance(error, StopIteration) else str(error)
        failure = {"technical_stop": reason, "scope": args.scope, "attempt": args.attempt}
        if "TCP capture" in reason:
            meta = h5.load(args.tcp_meta)
            failure["capture_loss"] = {"tcp": {name: meta.get(name)
                                               for name in ("valid", "dropped", "unparsed", "clock_rejected")}}
        elif "H5 capture loss" in reason:
            losses = {}
            for path in args.diag.glob("h5-*.jsonl"):
                with path.open(encoding="utf-8") as file:
                    losses[path.name] = max((row["dropped"] for row in map(json.loads, file)
                                             if row["event"] == "checkpoint"), default=None)
            failure["capture_loss"] = {"observer_dropped_by_process": losses, "observer_checkpoint_valid": False}
        with (output / "failure.json").open("x", encoding="utf-8", newline="\n") as out:
            write_row(out, failure)
        raise


def bind_archive(args):
    root = args.evidence.resolve().parent
    seal = root / "export-receipt.json"
    require(h5.digest(seal) == args.export_sha256, "export receipt SHA-256 disagrees with the verified transfer")
    transfer = h5.load(seal)
    require(transfer["schema_version"] == 1 and transfer["area"] == "attempts"
            and transfer["scope"] == args.scope and transfer["key"] == args.attempt,
            "export belongs to another execution scope or attempt")

    def check(path):
        require(path.resolve() == path.absolute() and path.absolute().is_relative_to(root),
                f"observer input is outside the bound export: {path.name}")
        claim = transfer["files"].get(path.absolute().relative_to(root).as_posix())
        require(claim is not None and claim["bytes"] == path.stat().st_size and claim["sha256"] == h5.digest(path),
                f"observer input differs from the bound export: {path.name}")
        return claim["sha256"]

    receipt_path = root / "attempt-receipt.json"
    check(receipt_path)
    receipt = h5.load(receipt_path)
    spec = receipt["attempt"]
    require(receipt["scope"] == spec["scope"] == args.scope and spec["attempt_id"] == args.attempt
            and receipt["status"] == "completed" and receipt["exit_code"] == 0
            and receipt["host_qdisc_unchanged"] is True and spec["profile"] == "instrumented",
            "attempt receipt does not admit the bound observer export")
    return spec, check


def projection_clock(tcp, meta_path):
    meta = h5.load(meta_path)
    require(meta["valid"] is True and meta["dropped"] == meta["unparsed"] == meta["clock_rejected"] == 0,
            "TCP capture has losses, omissions or rejected clock samples")
    count = width = 0
    with tcp.open(encoding="utf-8") as file:
        next(file)
        for line in file:
            low, high, _ = line.split("\t", 2)
            bracket = int(high) - int(low)
            require(0 <= bracket <= MAX_TCP_CLOCK_WIDTH_NS, "TCP capture clock bracket exceeds §156 precision")
            count += 1
            width = max(width, bracket)
    require(count > 0 and count == meta["captured"] == meta["rows"]
            and width == meta["maximum_bridge_width_ns"], "TCP capture counters or clock precision disagree")
    return {"rows": count, "max_width_ns": width, "limit_ns": MAX_TCP_CLOCK_WIDTH_NS}


def validate_run(registration, spec, args):
    fields = ("schema_version", "kind", "quickack_variant", "stage", "order", "operations_per_block",
              "warmup_operations", "arm_a", "arm_b", "map_sha256", "reference_sha256")
    require(all(registration[field] == spec[field] for field in fields)
            and registration["schema_version"] == 2 and registration["kind"] == "owner_get"
            and registration["network_kind"] == "private_netns"
            and registration["quickack_variant"] == args.variant
            and registration["map_sha256"] == args.map_sha256
            and registration["reference_sha256"] == args.reference_sha256,
            "fixture run differs from the registered observer profile")
    stage, order = registration["stage"], registration["order"]
    generator = registration["arm_a"]["generator"]
    require(generator in {"c1", "linux"} and registration["arm_a"] == {"generator": generator, "marked": False}
            and registration["arm_b"] == {"generator": generator, "marked": True},
            "observer arms must share a generator and mark only B")
    shape = (order, registration["operations_per_block"], registration["warmup_operations"])
    require((stage == "calibration" and shape == ("ABBA", 1024, 271))
            or (stage == "observation" and shape in {("ABBABAAB", 12288, 1024), ("BAABABBA", 12288, 1024)}),
            "observer requires the registered short calibration or full observation")
    return stage, generator, order


def load_join(ledger):
    result = {}
    with gzip.open(ledger, "rt", encoding="utf-8") as file:
        for line in file:
            row = json.loads(line)
            for name in ("generation", "correlation", "request", "reply", "stages_ns",
                         "next_poll", "previous_reply"):
                row.setdefault(name, None)
            h5.put_unique(result, (row["block"], row["id"]), row, "planned GET")
    return result


def native_polls(evidence, primary, order, joined, check):
    rows = {}
    artifacts = {}
    require(set(primary["blocks"]) == set(range(len(order))), "partial or extra measured blocks")
    for index, arm in enumerate(order):
        block = primary["blocks"][index]
        require(block["measurement"] and block["passed"] and block["arm"] == arm and block["marked"] == (arm == "B"),
                f"failed or substituted native block {index}")
        if arm != "B":
            continue
        path = evidence / f"owners-block-{index:03}-measurement-poll-successors.json"
        artifacts[str(path)] = check(path)
        native = h5.load(path)
        require(native["schema_version"] == 1 and native["phase"] == "h4-ax42" and native["passed"] is True
                and native["repeated_stages"] == 0 and not native["issues"]
                and len(native["rows"]) == native["planned"] == sum(key[0] == index for key in joined),
                "native H4 poll receipt has missing or repeated observations")
        for poll in native["rows"]:
            key = index, poll["id"]
            require(key in joined and poll["correlation"] > 0
                    and all(type(poll[name]) is int for name in ("submit_ns", "poll_ns", "decoded_ns", "done_ns"))
                    and poll["submit_ns"] <= poll["poll_ns"] <= poll["decoded_ns"] <= poll["done_ns"],
                    "invalid native H4 poll identity or stage order")
            h5.put_unique(rows, key, poll, "native H4 poll")
    require(set(rows) == {key for key, row in joined.items() if order[key[0]] == "B"},
            "native and observed marked IDs differ")
    return rows, artifacts


def native_identity(row, poll, native, observation, generator, members):
    stages = row["stages_ns"] or {}
    slot = row["endpoint_slot"]
    require(slot == row["owner_slot"] == poll["endpoint"] and poll["generation"] == 75001 + slot,
            "native H4 physical slot or generation disagrees")
    if row["generation"] is None:
        return "missing_sdk_submit"
    require(row["generation"] == poll["generation"] and row["correlation"] == poll["correlation"]
            and row["generator_pid"] == generator and row["member_pid"] == members[slot],
            "native H4 correlation or generator/member process disagrees")
    if any(stages.get(name) is None for name in ("client_poll", "client_decode", "server_ready",
                                                "server_dispatch", "server_dispatch_done", "server_reply_poll")):
        return "missing_sdk_or_server_stage"
    follow = row["next_poll"]
    if follow is None and poll["successor_id"] is not None:
        return "missing_or_tied_observed_successor"
    observed_id = follow[1][1] if follow else None
    require(poll["successor_id"] == observed_id, "native and observed H4 poll successors disagree")
    if follow:
        require(follow[1][0] == row["block"], "observed successor crosses a measured block")
        successor = native[row["block"], observed_id]
        require(follow[2] == [successor["generation"], successor["correlation"]]
                and successor["endpoint"] == slot, "observed successor generation/correlation differs from native H4")
    request, reply = row["request"], row["reply"]
    if delivery.at_pair(request) is None or delivery.at_pair(reply) is None:
        return "missing_socket_process_binding"
    require(request["sender_pid"] == generator and reply["sender_pid"] == members[slot]
            and (request["local"], request["peer"]) == (reply["peer"], reply["local"]),
            "request and response sockets/PIDs do not form the native H4 pair")
    for transfer in (request, reply):
        socket = observation.sockets[transfer["sender_pid"]].get(transfer["socket"])
        require(socket is not None and (socket.local, socket.peer) == (transfer["local"], transfer["peer"]),
                "request/response transport does not match the recorded socket")
    return None


def ranked_tail(details):
    ranked = sorted((row for row in details if row["fixture_latency_ns"] is not None),
                    key=lambda row: (row["fixture_latency_ns"]["schedule_to_reply"], row["block"], row["id"]))
    return ranked[TAIL_START:]


def tail_required(stage, generator, variant):
    return stage == "observation" and (variant == "B" or (generator == "linux" and variant in {"C", "E"}))


def arm_gates(stage, generator, variant, details, windows, gaps, tail=None):
    stops = []
    summary = {"eligible_window_reads": windows["eligible"], "successful_window_calls": windows["successful_calls"],
               "ack_before_call": windows["ack_before_call"], "ack_after_call": windows["ack_after_call"],
               "ack_no_call": windows["ack_no_call"],
               "ack_indeterminate": windows["ack_indeterminate"], "window_wire_unresolved": windows["unresolved"],
               "positive_plaintext_reads": windows["positive_plaintext_reads"],
               "classifier_false_negative": windows["classifier_false_negative"],
               "classifier_false_positive": windows["classifier_false_positive"],
               "window_pause_at_least_25ms": sum(row["window_pause"] == "at_least_25ms" for row in details),
               "window_pause_indeterminate": sum(row["window_pause"] == "indeterminate" for row in details),
               "outstanding_classes": Counter(row.get("outstanding_class") for row in details if row.get("outstanding_class")),
               "window_pause_classes": Counter(row["window_pause"] for row in details),
               "strict_tail": None,
               "schedule_to_reply": rank(row["fixture_latency_ns"]["schedule_to_reply"] for row in details
                                         if row.get("fixture_latency_ns") is not None)}
    if gaps:
        stops.append("missing_required_observer_witness")
    if windows["classifier_false_negative"] or windows["classifier_false_positive"]:
        stops.append("window_update_classifier_disagrees_with_all_marked_plaintext_reads")
    if stage == "observation" and generator == "c1" and variant in {"D", "E"}:
        if windows["eligible"] < MIN_ELIGIBLE_READS or windows["successful_calls"] != windows["eligible"]:
            stops.append("c1_requires_ten_eligible_reads_with_one_successful_call_each")
        if windows["ack_indeterminate"] or windows["unresolved"] or summary["window_pause_indeterminate"]:
            stops.append("c1_window_update_evidence_indeterminate")
        if summary["window_pause_at_least_25ms"]:
            stops.append("c1_window_update_linked_write_to_tx_pause_at_least_25ms")
    if tail_required(stage, generator, variant):
        if tail is None:
            tail = ranked_tail(details)
        categories = Counter(row["strict_class"] for row in tail)
        upper = categories["strict"] + categories["potentially_strict"]
        limit = None if variant == "B" else STRICT_UPPER_LIMIT
        summary["strict_tail"] = {"tail_size": len(tail), "rank_boundary": TAIL_START,
                                  "categories": categories, "upper_bound": upper,
                                  "upper_limit": limit, "sensor_gap_incidents": sum(gaps.values()),
                                  "carrier_classes": Counter(row["carrier_relation"] for row in tail if "carrier_relation" in row),
                                  "outstanding_classes": Counter(row["outstanding_class"] for row in tail if "outstanding_class" in row),
                                  "window_pause_classes": Counter(row["window_pause"] for row in tail)}
        if len(details) != TAIL_START + TAIL_SIZE or len(tail) != TAIL_SIZE:
            stops.append("strict_tail_requires_all_491_of_49152_marked_gets")
        elif limit is not None and upper > limit:
            stops.append("linux_strict_ack_upper_bound_exceeds_24_of_491")
    return summary, stops


def reconcile(args, observation, output):
    spec, check = bind_archive(args)
    required = [args.tcp, args.tcp_meta, args.evidence / "run.json", args.evidence / "plan.json",
                *args.diag.glob("h5-*.jsonl"), *args.diag.glob("window-*-measurement.json"),
                *args.evidence.glob("block-*.json"), *args.evidence.glob("quickack-block-*-measurement.json")]
    bound = {str(path): check(path) for path in required}
    clock = projection_clock(args.tcp, args.tcp_meta)
    registration = h5.load(args.evidence / "run.json")
    stage, generator, order = validate_run(registration, spec, args)
    with gzip.open(output / "gets.jsonl.gz", "xt", encoding="utf-8", compresslevel=3) as ledger:
        h5.read_process = observation.read_process
        try:
            primary = h5.analyze(args.diag, args.evidence, args.tcp, args.tcp_meta, ledger)
        finally:
            h5.read_process = h5_read_process
    require(not primary["parser_faults"], "H5 reported a parser fault")
    joined = load_join(output / "gets.jsonl.gz")
    require(len(joined) == primary["expected_gets"] == len(order) * registration["operations_per_block"],
            "planned GET denominator differs from replay")
    require(all(bound.get(path) == digest for path, digest in primary["inputs_sha256"].items()),
            "H5 used inputs outside the bound export")
    native, native_artifacts = native_polls(args.evidence, primary, order, joined, check)
    pairs = {delivery.at_pair(row[name]) for row in joined.values() for name in ("request", "reply")} - {None}
    pairs.update(source.ports for sockets in observation.sockets.values() for source in sockets.values())
    directions = delivery.packet_checks(args.tcp, pairs)
    require(primary["inputs_sha256"][str(args.tcp)] == h5.digest(args.tcp), "TCP projection changed between replays")
    identity = {"scope": args.scope, "attempt": args.attempt}
    marked_windows = {}
    cpu_artifacts = {}
    for index, block in primary["blocks"].items():
        if not (block.get("measurement") and block["marked"]):
            continue
        window = h5.load(args.diag / f"window-{index:03}-measurement.json")
        native_block = h5.load(args.evidence / f"block-{index:03}.json")
        cpu_path = args.evidence / f"cpu-block-{index:03}-measurement.json"
        cpu_artifacts[str(cpu_path)] = check(cpu_path)
        verify_native_window(window, native_block, h5.load(cpu_path), index, registration, primary["clock_identity"])
        marked_windows[index] = window
    with gzip.open(output / "windows.jsonl.gz", "xt", encoding="utf-8", compresslevel=3) as out:
        witnessed, window_status, receipts = reconcile_windows(
            observation, primary, directions, marked_windows, args.evidence, args.variant, args.map_sha256,
            args.reference_sha256, out, identity)
    require(all(bound.get(path) == digest for path, digest in receipts.items()),
            "QUICKACK counter receipt differs from the bound export")
    counts = defaultdict(Counter)
    timings = defaultdict(lambda: defaultdict(list))
    gaps = Counter()
    marked_rows = []
    generator_pid, = (p["pid"] for p in primary["processes"] if p["role"] == "generator")
    members = {p["slot"]: p["pid"] for p in primary["processes"] if p["role"] == "member"}
    require(len(primary["processes"]) == 4 and set(members) == {0, 1, 2}
            and len({generator_pid, *members.values()}) == 4,
            "observer requires one generator and three distinct physical member processes")
    with gzip.open(output / "ack.jsonl.gz", "xt", encoding="utf-8", compresslevel=3) as out:
        for key, row in joined.items():
            block = primary["blocks"][row["block"]]
            poll = native.get(key)
            detail = classify_get(row, joined, directions, witnessed, block["marked"], poll)
            detail.update(**identity, slot=row["endpoint_slot"],
                          generation=row["generation"], correlation=row["correlation"])
            if poll:
                gap = native_identity(row, poll, native, observation, generator_pid, members)
                detail.update(native_successor_id=poll["successor_id"], sensor_gap=gap,
                              generator_pid=row.get("generator_pid"), member_pid=row.get("member_pid"),
                              request_socket=delivery.at_pair(row["request"]), reply_socket=delivery.at_pair(row["reply"]))
                if gap:
                    gaps[gap] += 1
                gaps.update(reason for reason in detail["reasons"]
                            if "_missing_" in reason or "incompatible" in reason)
                marked_rows.append(detail)
            write_row(out, detail)
            tally = counts[row["block"]]
            tally["planned"] += 1
            tally[detail["status"]] += 1
            if block["marked"]:
                tally["strict_full_successor_ack"] += detail["strict_full_successor_ack"]
                tally[f"carrier_{detail['carrier_relation']}"] += 1
                tally[f"window_pause_{detail['window_pause']}"] += 1
            latency = row["fixture_latency_ns"]
            if latency is not None:
                timings[row["block"]]["all"].append(latency["schedule_to_reply"])
                if block["marked"] and detail["window_link_candidate"]:
                    timings[row["block"]]["bound_window_update"].append(latency["schedule_to_reply"])
    rollup = Counter()
    for tally in window_status.values():
        rollup.update(tally)
    tail = None
    if tail_required(stage, generator, args.variant):
        tail = ranked_tail(marked_rows)
        with gzip.open(output / "tail-491.jsonl.gz", "xt", encoding="utf-8", compresslevel=3) as out:
            for position, row in enumerate(tail, TAIL_START + 1):
                write_row(out, {"marked_arm_position": position, **row})
    arm, stops = arm_gates(stage, generator, args.variant, marked_rows, rollup, gaps, tail)
    fixture_misses = Counter(row["outcome"] for row in joined.values() if row["outcome"] != "completed")
    if fixture_misses:
        stops.append("missing_or_failed_fixture_gets")
    summary = {"schema": 2, "scope": args.scope, "attempt": args.attempt, "export_sha256": args.export_sha256,
               "stage": stage, "generator": generator, "variant": args.variant, "map_sha256": args.map_sha256,
               "reference_sha256": args.reference_sha256, "write_to_tx_limit_ns": PAUSE_NS,
               "total_planned": len(joined), "counts": counts, "window_status": window_status,
               "marked_arm": arm, "sensor_gaps": gaps, "fixture_misses": fixture_misses,
               "capture_loss": {"tcp": primary["tcp_dropped"], "observer": 0}, "tcp_clock": clock,
               "technical_reasons": stops, "blocks": primary["blocks"],
               "schedule_to_reply": {block: {name: rank(groups[name]) for name in ("all", "bound_window_update")}
                                     for block, groups in timings.items()},
               "inputs_sha256": {**primary["inputs_sha256"], **receipts, **native_artifacts, **cpu_artifacts}}
    with (output / "summary.json").open("x", encoding="utf-8", newline="\n") as out:
        write_row(out, summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("diag", "evidence", "tcp", "tcp-meta", "out"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument("--variant", choices="BCDE", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--attempt", required=True)
    parser.add_argument("--export-sha256", required=True)
    parser.add_argument("--map-sha256", required=True)
    parser.add_argument("--reference-sha256", required=True)
    args = parser.parse_args()
    require(all(len(value) == 64 and set(value) <= set("0123456789abcdef")
                for value in (args.map_sha256, args.reference_sha256, args.export_sha256)),
            "specify registered SHA-256 values")
    summary = replay(args)
    print(f"Recorded {summary['total_planned']} planned GETs; observer stops: {len(summary['technical_reasons'])}")
    return 2 if summary["technical_reasons"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

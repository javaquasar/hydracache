"""Recompute §189 background windows and paired probe costs from native receipts."""

import math
import sys
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local188"))

from i5_cells import saturation_report
from i5_common import (ACTIVE_LIMIT, LEVELS, LOADS, MIN_SAMPLES, PARTITIONS, SECOND, SEED,
                       SIZES, SLOT_LIMIT, Evidence, digest, need, rank, same_fields, uint)
from i5_native import ORDER, _backend, _clock, _event_depth, _ticket, fnv, keys_for

WARMUP = 2 * SECOND
DURATION = 30 * SECOND
CLOSE = WARMUP + DURATION
FRACTIONS = {"util_50": 0.5, "util_80": 0.8}
CANONICAL = b"HCRK075\0\0\0\x00\x04w10i\0\0\x00\x03hc2" + (1).to_bytes(8, "big")


@dataclass
class Phase:
    origin: int
    elapsed: int
    issue_end: int
    peak: int
    rows: list
    stopped: str | None


def _rate(value, name):
    need(type(value) in (float, int) and math.isfinite(value) and value > 0, name)
    return float(value)


def _same_rate(actual, expected, name):
    need(math.isclose(_rate(actual, name), expected, rel_tol=2e-15, abs_tol=0), name)


def _placement(grid):
    members = [{"node_id": row["node_id"], "generation": row["generation"]} for row in grid["members"]]
    primary = [row["primary"] for row in grid["owners"]]
    need(len(members) == 3 and [row["slot"] for row in grid["members"]] == [0, 1, 2]
         and len(primary) == PARTITIONS and set(primary) == {0, 1, 2}, "background grid roster/map")
    return dict(members=members, primary=primary, leader=dict(
        node_id=members[grid["leader_slot"]]["node_id"], term=grid["term"], epoch=grid["epoch"]))


def _profile(grid, size):
    return dict(run_id=digest(grid["registration_sha256"], "background registration"), seed=SEED,
                payload_bytes=size, placement=_placement(grid))


def _plan(evidence, label, profile, family, planned):
    plan, plan_hash = evidence.read(f"{label}/plan.json", with_hash=True)
    size = profile["payload_bytes"]
    same_fields(plan, {"family": family, "route": "owner", "seed": SEED, "payload_bytes": size,
                       "phase": label, "placement": profile["placement"]}, f"{label} background plan")
    slots, keys = plan["slots"], plan["keys"]
    need(len(slots) == planned and len(keys) == PARTITIONS, f"{label} plan size")
    if family == "read":
        need(keys == keys_for(size, label), f"{label} read key assignment")
    else:
        prefix = f"od7-h32-{SEED}-write-owner-{size}-{label}-"
        for partition, keyset in enumerate(keys):
            need(len(keyset) == 1 and isinstance(keyset[0], str) and keyset[0].startswith(prefix),
                 f"{label} write key assignment")
            key = keyset[0].encode()
            need(fnv(CANONICAL + len(key).to_bytes(4, "big") + key) % PARTITIONS == partition,
                 f"{label} write key partition")
    owners = profile["placement"]["primary"]
    for ident, slot in enumerate(slots):
        partition = ORDER[ident % PARTITIONS]
        use_index = ident // PARTITIONS
        operation = "get" if family == "read" else ("put" if use_index % 2 else "delete")
        predecessors = [ident - PARTITIONS] if family == "write" and use_index else []
        same_fields(slot, dict(id=ident, owner=owners[partition], endpoint=owners[partition],
                               partitions=[partition], operation=operation, use_index=use_index,
                               predecessors=predecessors), f"{label} slot {ident}")
    preloaded = sorted({slot["partitions"][0] for slot in slots})
    same_fields(evidence.read(f"{label}/preload.json"), {
        "plan_sha256": plan_hash, "planned": len(preloaded), "attempted": len(preloaded),
        "confirmed": preloaded, "failure": None, "release_eligible": False,
    }, f"{label} preload")
    return plan, plan_hash


def _planned_count(rate):
    count = math.ceil(rate * (CLOSE / SECOND))
    need(0 < count <= SLOT_LIMIT, "background schedule exceeds fixture slot bounds")

    def offset(index):
        return round(Fraction.from_float(index / rate) * SECOND)

    while count and offset(count - 1) >= CLOSE:
        count -= 1
    while offset(count) < CLOSE:
        count += 1
    need(0 < count <= SLOT_LIMIT, "rounded background schedule exceeds fixture slot bounds")
    return count


def _placement_receipt(evidence, label, edge, profile):
    receipt = evidence.read(f"{label}/{edge}.json")
    placement = profile["placement"]
    same_fields(receipt, {"placement": placement}, f"{label} {edge} placement")
    leader = placement["leader"]
    members = sorted(row["node_id"] for row in placement["members"])
    statuses = receipt["status"]
    need(len(statuses) == 3, f"{label} {edge} quorum count")
    times = []
    for row in statuses:
        same_fields(row, {"leader": leader["node_id"], "term": leader["term"], "epoch": leader["epoch"],
                          "members": members, "quorum": True}, f"{label} {edge} quorum")
        same_fields(row["imap"], {"epoch": leader["epoch"], "ready": True}, f"{label} {edge} IMap ready")
        need(len(row["voters"]) == 3 and len(set(row["voters"])) == 3
             and set(row["voters"]) == {fnv(member.encode()) for member in members}, f"{label} {edge} voter IDs")
        times.append(uint(row["at_ns"], f"{label} {edge} absolute stamp"))
    need(times == sorted(times), f"{label} {edge} quorum order")
    return times


def _observations(evidence, label, profile, family, limit, rate=None, ladder=False, interrupted=False):
    paced = rate is not None
    planned = _planned_count(rate) if paced else (1024 if ladder else SLOT_LIMIT)
    plan, plan_hash = _plan(evidence, label, profile, family, planned)
    phase = evidence.read(f"{label}/phase.json")
    same_fields(phase, {"schema_version": 1, "profile": profile, "plan_sha256": plan_hash,
                        "mode": "linux_absolute" if paced else "closed", "in_flight_limit": limit},
                f"{label} phase binding")
    if paced:
        _same_rate(phase["offered_ops_per_sec"], rate, f"{label} fresh saturation rate")
        rate = float(phase["offered_ops_per_sec"])
    else:
        need(phase["offered_ops_per_sec"] is None, f"{label} unexpected offered rate")

    measurement = phase["measurement"]
    ledger, dispatch = measurement["ledger"], measurement["dispatch"]
    rows, releases, reaps = ledger["attempts"], dispatch["releases"], dispatch["reaps"]
    elapsed = uint(ledger["elapsed_ns"], f"{label} elapsed")
    window_end = uint(dispatch["window_end_ns"], f"{label} dispatch window end")
    need(uint(ledger["planned"], "ledger planned") == planned and 0 < window_end <= elapsed
         and 0 < len(rows) == len(releases) == len(reaps) <= planned, f"{label} incomplete dispatch ledger")
    stopped = measurement["stop_reason"]
    need(ledger["first_failure_id"] is None and (stopped is None or interrupted and stopped == "external_disk_stop"),
         f"{label} unregistered stop or failed dispatch ledger")
    if stopped is not None:
        need(len(rows) < planned, f"{label} stopped ledger claims the full plan")
    elif paced or ladder:
        need(len(rows) == planned, f"{label} missing paced or ladder IDs")
    else:
        need(window_end >= CLOSE and len(rows) < planned, f"{label} uncovered C1 issue window or slot ceiling")

    origin = _clock(measurement)
    need(max(_placement_receipt(evidence, label, "before", profile)) <= origin, f"{label} pre-phase quorum timing")
    if not interrupted:
        need(origin + elapsed <= min(_placement_receipt(evidence, label, "after", profile)),
             f"{label} post-phase quorum timing")
    clock = measurement["clock"]
    bridge_width = clock["bridge_after_ns"] - clock["bridge_before_ns"]
    if paced:
        if stopped is not None:
            timer = measurement["timer"]
            same_fields(timer, {"producer_terminal": "receiver_closed", "error": None}, f"{label} stopped pacer")
            # Only the pacer's terminal reason differs for an identified, drained interruption.
            measurement = {**measurement, "timer": {**timer, "producer_terminal": "completed"}}
        thread = _backend(measurement, True, False)
    else:
        need(measurement["timer"] is None and clock["start_lead_ns"] == (0 if ladder else 20_000_000),
             f"{label} invalid closed-loop clock or timer")
    observed_wake = False
    key_digests = [sha256(keys[0].encode()).hexdigest() for keys in plan["keys"]]
    value_digest = sha256(SEED.to_bytes(8, "big") + bytes(profile["payload_bytes"] - 8)).hexdigest()
    for ident, (slot, row, release) in enumerate(zip(plan["slots"], rows, releases)):
        same_fields(row, {"id": ident, "owner_slot": slot["owner"], "endpoint_slot": slot["endpoint"],
                          "issue": None, "restore": None}, f"{label} observed ID/route")
        same_fields(release, {"id": ident}, f"{label} release ID")
        need(row["primary"]["issue"] is None and row.get("batch_items") is None,
             f"{label} unexpected RPC outcome")
        scheduled, released, permit, done = (uint(row[k], f"{label} {k}") for k in
            ("scheduled_ns", "released_ns", "permit_ns", "done_ns"))
        sdk, reply = (uint(row["primary"][k], f"{label} RPC {k}") for k in ("start_ns", "reply_ns"))
        need(scheduled <= released <= permit <= sdk <= reply <= done <= elapsed and released <= window_end,
             f"{label} attempt timestamp order")
        if family == "write":
            same_fields(row, {"mutation_method": slot["operation"],
                              "mutation_key_sha256": key_digests[slot["partitions"][0]]},
                        f"{label} write witness")
        else:
            need(row.get("mutation_method") is None and row.get("mutation_key_sha256") is None,
                 f"{label} GET came with a mutation")
            same_fields(row, {"observed_value_sha256": value_digest}, f"{label} checked GET value")
        if paced:
            observed_wake |= _ticket(release, row, origin, thread, rate, bridge_width)
        else:
            if not ladder and ident == 0 and release["wake_kind"] == "slept":
                need(uint(release["wake_ns"], "C1 start wake") <= released, f"{label} C1 wake after release")
            else:
                same_fields(release, {"wake_kind": "closed", "wake_ns": None}, f"{label} closed dispatch")
            need(not any(k in release for k in ("deadline_mono_ns", "ticket_receive_ns"))
                 and uint(release["decision_ns"], "closed decision") <= released,
                 f"{label} unexpected closed-loop timer ticket")
            if limit == 1:
                need(scheduled == (rows[ident - 1]["done_ns"] if ident else 0), f"{label} C1 overlap")
    need(not paced or observed_wake, f"{label} missing absolute wake")
    peak = _event_depth(dispatch, rows, elapsed, window_end, limit)
    same_fields(ledger, {"peak_active": peak}, f"{label} peak")
    return Phase(origin, elapsed, window_end, peak, rows, stopped)


def _write_saturation(evidence, grid):
    best = None
    previous_end = 0
    for workers in LEVELS:
        label = f"write-saturation-{workers}"
        phase = _observations(evidence, label, _profile(grid, 128), "write", workers, ladder=True)
        rung = evidence.read(f"{label}/level.json")
        begin, end = (uint(rung[k], f"{label} {k}") for k in ("started_ns", "ended_ns"))
        need(previous_end <= begin <= phase.origin < phase.origin + phase.elapsed <= end, f"{label} ladder clock")
        previous_end = end
        count = len(phase.rows)
        rate = count / (phase.elapsed / SECOND)
        _same_rate(rung["ops_per_sec"], rate, f"{label} ladder rate")
        if best is not None and rate < best * 1.05:
            decision = "below_gain"
        else:
            best = rate
            decision = "last_level" if workers == LEVELS[-1] else "continue"
        same_fields(rung, dict(workers=workers, service_elapsed_ns=phase.elapsed, planned=count,
                               released=count, admitted=count, completed=count,
                               failures=0, peak_active=phase.peak, decision=decision), f"{label} write ladder rung")
        if decision != "continue":
            return best
    raise ValueError("missing terminal write ladder rung")


def _slice(rows, begin, end, rate, minimum):
    duration = end - begin
    need(duration > 0, "empty background interval")
    released = [row for row in rows if begin <= row["released_ns"] < end]
    done = [row for row in rows if begin <= row["done_ns"] < end]
    admitted = sum(begin <= row["permit_ns"] < end for row in rows)
    start_active = sum(row["permit_ns"] < begin <= row["done_ns"] for row in rows)
    end_active = sum(row["permit_ns"] < end <= row["done_ns"] for row in rows)
    completed = len(done)
    actual = completed * SECOND / duration
    problems = []
    if completed < minimum:
        problems.append("too_few_completions")
    if rate is not None and abs(Fraction(completed * SECOND, duration) - Fraction(rate)) * 10 > Fraction(rate):
        problems.append("completion_rate_outside_tolerance")
    if start_active + admitted != completed + end_active:
        problems.append("inflight_balance")
    if begin >= WARMUP and end_active - start_active > 4:
        problems.append("growing_backlog")
    return dict(begin_ns=begin, end_ns=end, scheduled=sum(begin <= row["scheduled_ns"] < end for row in rows),
                released=len(released), admitted=admitted, terminal=completed, completed=completed,
                sdk_replies=sum(begin <= row["primary"]["reply_ns"] < end for row in rows),
                start_active=start_active, end_active=end_active, growth=end_active-start_active,
                actual_ops_per_sec=actual,
                p99_ns=rank([row["primary"]["reply_ns"] - row["scheduled_ns"] for row in done])[1] if done else None,
                release_lag_p99_ns=rank([row["released_ns"] - row["scheduled_ns"] for row in released])[1] if released else None,
                problems=problems)


def _window(rows, rate, span=None, *, closed=False):
    warm = _slice(rows, 0, WARMUP, None, 4)
    full = _slice(rows, WARMUP, CLOSE, rate, 20)
    drain = sum(row["done_ns"] >= CLOSE for row in rows)
    problems = [f"warmup:{p}" for p in warm["problems"]] + [f"full:{p}" for p in full["problems"]]
    if closed and rows[-1]["done_ns"] < CLOSE:
        problems.append("C1_ended_before_close")
    if any(row["released_ns"] >= CLOSE for row in rows):
        problems.append("release_after_close")
    if any(row["permit_ns"] >= CLOSE for row in rows):
        problems.append("admission_after_close")
    if drain != full["end_active"]:
        problems.append("drain_balance")
    result = dict(warmup=warm, full=full, drain=drain, target_ops_per_sec=rate, problems=problems)
    if span is not None:
        begin, end = span
        need(WARMUP <= begin < end <= CLOSE and end-begin >= 15 * SECOND, "background/R9 overlap")
        whole = _slice(rows, begin, end, rate, 1)
        edges = [begin + (end-begin)*part // 5 for part in range(6)]
        fifths = [_slice(rows, a, b, rate, 1) for a, b in zip(edges, edges[1:])]
        problems.extend(f"span:{p}" for p in whole["problems"])
        for i, fifth in enumerate(fifths, 1):
            problems.extend(f"fifth_{i}:{p}" for p in fifth["problems"])
        if any(sum(fifth[key] for fifth in fifths) != whole[key] for key in (
            "admitted", "completed", "terminal", "released", "scheduled", "sdk_replies"
        )):
            problems.append("fifths_balance")
        result.update(span=whole, fifths=fifths)
    return result


def _accounting(evidence, label, rows, report):
    full, warm = report["full"], report["warmup"]
    expected = {key: full[key] for key in ("scheduled", "released", "admitted", "sdk_replies", "terminal", "completed")}
    problems = []
    if any(row["released_ns"] >= CLOSE for row in rows):
        problems.append("incomplete_or_failed_background_plan")
    if "inflight_balance" in full["problems"]:
        problems.append("inflight_balance")
    if warm["completed"] < 4:
        problems.append("warmup_not_completed")
    if full["completed"] < 20:
        problems.append("too_few_window_completions")
    # Match the native floating-point computation for its published problem list.
    if abs(full["actual_ops_per_sec"] / report["target_ops_per_sec"] - 1.0) > 0.10:
        problems.append("completion_rate_outside_tolerance")
    if full["growth"] > 4:
        problems.append("growing_backlog")
    actual = evidence.read(f"{label}/accounting.json")
    lag = full["release_lag_p99_ns"]
    expected.update(warmup_completed=warm["completed"], inflight_start=full["start_active"],
                    inflight_end=full["end_active"], issue_rows=0, problems=problems,
                    release_lag_p99_us=None if lag is None else lag / 1000)
    same_fields(actual, expected, f"{label} published accounting")
    need(type(actual["actual_ops_per_sec"]) in (int, float) and math.isclose(
        actual["actual_ops_per_sec"], full["actual_ops_per_sec"], rel_tol=2e-15, abs_tol=0),
        f"{label} published completion rate")
    return problems


def _r9_span(windows, label, origin):
    window = windows[label]
    first = uint(window["first_ns"], f"{label} first R9 probe")
    last = uint(window["last_ns"], f"{label} last R9 probe")
    p99 = uint(window["p99_ns"], f"{label} R9 p99")
    need(0 < p99 <= 100_000_000 and window.get("loaded", True) is True,
         f"{label} missing or unloaded R9 latency")
    first_earliest, first_latest = (uint(t, "first R9 clock bound") for t in window.get("first_bounds_ns", (first, first)))
    last_earliest, last_latest = (uint(t, "last R9 clock bound") for t in window.get("last_bounds_ns", (last, last)))
    need(first_earliest <= first <= first_latest < last_earliest <= last <= last_latest
         and origin + WARMUP <= first_earliest and last_latest <= origin + CLOSE, f"{label} background/R9 clock bounds")
    return (first_latest-origin, last_earliest-origin), p99


def _paired(off, on):
    before, after = off["full"]["p99_ns"], on["full"]["p99_ns"]
    comparable = not off["problems"] and not on["problems"] and before is not None and before > 0 and after is not None
    within = comparable and abs(after - before) * 100 <= before * 5
    return dict(off_p99_ns=before, on_p99_ns=after, comparable=comparable, within_five_percent=within,
                delta_pct=100 * (after-before) / before if before and after is not None else None)


def _interrupted_label(evidence, windows):
    from read_grid import read_grid

    checked = read_grid(evidence.root, partial=True)
    need(checked["windows"] == windows, "partial archive windows differ from the R9 receipts")
    if checked["complete"]:
        return None
    sequences = [int(path.stem) for path in (evidence.root / "commands").glob("*.json")]
    sequence = max(sequences)
    command = evidence.read(f"commands/{sequence}.json")
    label = evidence.read(f"index-{sequence}.json")["label"]
    need(command["stage"] == "measurement" and command["loaded"] is True and label not in windows
         and (evidence.root / "stop").is_file(), "partial load requires a final stopped loaded measurement")
    return label


def _partial_window(label, phase, rate):
    through = min(phase.issue_end, CLOSE)
    warm = _slice(phase.rows, 0, min(through, WARMUP), None, 4)
    observed = _slice(phase.rows, WARMUP, through, rate, 20) if through > WARMUP else None
    return dict(label=label, warmup=warm, measured_prefix=observed, coverage_end_ns=through,
                terminal_after_coverage=sum(row["done_ns"] >= through for row in phase.rows),
                observed_rows=len(phase.rows), drain_end_ns=phase.elapsed,
                expected_duration_ns=DURATION, stop_reason=phase.stopped, acceptable=False,
                r9_p99_ns=None, target_ops_per_sec=rate, problems=["interrupted_R9_measurement"])


def _result(evidence, write, pairs, incomplete=None, *, sizes=SIZES):
    all_pairs = len(pairs) == len(sizes) * len(LOADS)
    complete = sizes == SIZES and all_pairs and incomplete is None and write is not None
    return dict(write=write, pairs=pairs, sources=evidence.files, sizes=list(sizes),
                complete=complete, incomplete=incomplete,
                background_acceptable=complete and write["acceptable"] and all(
                    not pair[arm]["problems"] for pair in pairs.values() for arm in ("off", "on")),
                paired_p99_acceptable=all_pairs and all(
                    pair["comparison"]["within_five_percent"] for pair in pairs.values()))


def read_load(root: Path, windows: dict, *, partial=False, sizes=SIZES) -> dict:
    """Join validated R9 windows to live IMap rows and paired OFF controls."""
    need(sizes == SIZES or (partial and sizes == (4096,)), "4096-only background scope requires partial mode")
    evidence = Evidence(root)
    grid = evidence.read("grid.json")
    interrupted = _interrupted_label(evidence, windows) if partial else None
    write = None
    has_write = ("write-on" in windows or interrupted == "write-on"
                 or (root / "write-on").exists() or any(root.glob("write-saturation-*")))
    if not partial or has_write:
        write_rate = _write_saturation(evidence, grid) * 0.5
        phase = _observations(
            evidence, "write-on", _profile(grid, 128), "write", ACTIVE_LIMIT, write_rate,
            interrupted=interrupted == "write-on")
        if interrupted == "write-on":
            write = _partial_window(interrupted, phase, write_rate)
            return _result(evidence, write, {}, write, sizes=sizes)
        write_span, write_rtt = _r9_span(windows, "write-on", phase.origin)
        write = _window(phase.rows, write_rate, write_span)
        _accounting(evidence, "write-on", phase.rows, write)
        write.update(r9_p99_ns=write_rtt, target_ops_per_sec=write_rate, acceptable=not write["problems"])
    pairs = {}
    labels = [f"read-{size}-{load}" for size in sizes for load in LOADS]
    for size in sizes:
        profile = _profile(grid, size)
        saturation, ladder = saturation_report(evidence, profile, MIN_SAMPLES)
        fresh_rate = float(saturation)
        for load in LOADS:
            rate = fresh_rate * FRACTIONS[load] if load in FRACTIONS else None
            limit = ACTIVE_LIMIT if rate is not None else 1
            label = f"read-{size}-{load}"
            off_label = f"{label}-off"
            on_label = f"{label}-on"
            off_phase = _observations(evidence, off_label, profile, "read", limit, rate)
            need(ladder["absolute_end_ns"] <= off_phase.origin, f"{label} control precedes its saturation ladder")
            off_full = _window(off_phase.rows, rate, closed=limit == 1)
            if rate is not None:
                off_full["native_accounting_problems"] = _accounting(evidence, off_label, off_phase.rows, off_full)
            if partial and interrupted is None and on_label not in windows and not (root / on_label).exists():
                later = labels[labels.index(label)+1:]
                need(off_full.get("native_accounting_problems") and not any(
                    f"{other}-on" in windows or (root / f"{other}-off").exists() or (root / f"{other}-on").exists()
                    for other in later), f"{label} missing ON without a verified terminal OFF accounting refusal")
                return _result(evidence, write, pairs, dict(label=off_label, off=off_full, on=None,
                                                            reason="off_accounting_refused"), sizes=sizes)
            on_phase = _observations(
                evidence, on_label, profile, "read", limit, rate, interrupted=interrupted == on_label)
            need(off_phase.origin + off_phase.elapsed <= on_phase.origin,
                 f"{label} paired controls overlap or are out of order")
            if interrupted == on_label:
                target = rate if rate is not None else off_full["full"]["actual_ops_per_sec"] or None
                on = _partial_window(on_label, on_phase, target)
                return _result(evidence, write, pairs, dict(label=on_label, off=off_full, on=on), sizes=sizes)
            span, rtt = _r9_span(windows, on_label, on_phase.origin)
            # C1 has no offered rate. Compare ON to the successful completion rate of its measured OFF control.
            off = _window(off_phase.rows, rate, span, closed=limit == 1)
            off_rate = off["full"]["actual_ops_per_sec"]
            if rate is None and off_rate > 0:
                off = _window(off_phase.rows, off_rate, span, closed=True)
            on = _window(on_phase.rows, rate if rate is not None else off_rate or None, span, closed=limit == 1)
            if rate is not None:
                off["native_accounting_problems"] = off_full["native_accounting_problems"]
                on["native_accounting_problems"] = _accounting(evidence, on_label, on_phase.rows, on)
            pairs[label] = dict(off=off, on=on, r9_p99_ns=rtt, target_ops_per_sec=rate,
                                comparison=_paired(off, on))
    need(interrupted is None, "unexpected stopped R9 label")
    return _result(evidence, write, pairs, sizes=sizes)

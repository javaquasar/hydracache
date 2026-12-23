"""Independent raw §177a audit of IDs, QUICKACK and edge-phase CPU."""

import argparse
from collections import Counter
import hashlib
from pathlib import Path

from c4_177 import matrix
from c4_177a.witness import natural, read

need = matrix.need
BOUNDARIES = ("before", "window_end", "after")
FIELDS = ("attempts", "successes", "failures", "unbound", "skipped")
PHASES = ("warmup", "measurement")


def cpu(raw, processes, members, hz, label, strict):
    snapshots = raw["resources"]
    expected_start = {m["pid"]: m["start"] for m in members}
    counter_rows = []
    for key in BOUNDARIES:
        entries = snapshots[key]
        need([entry["process"] for entry in entries] == processes, f"{label}: {key} process roster")
        counters = []
        for entry in entries:
            a, b = entry["read_begin_mono_ns"], entry["read_end_mono_ns"]
            pid = entry["process"]["pid"]
            counters_here = entry["usage"]["Ok"]
            start, user, system = (counters_here[k] for k in ("start_ticks", "user_ticks", "system_ticks"))
            need(natural(a, 1) and natural(b, a) and natural(start, 1) and natural(user) and natural(system)
                 and expected_start.setdefault(pid, start) == start, f"{label}: invalid CPU incarnation or sample")
            counters.append((user, system))
        counter_rows.append(counters)
    clock = raw["clock"]
    lo, hi, lead = (clock[k] for k in ("bridge_before_ns", "bridge_after_ns", "start_lead_ns"))
    boundary, elapsed = raw["window_end_ns"], raw["phase"]["elapsed_ns"]
    first_drain = raw["reaps"][-4]["reaped_ns"]
    need(natural(lo, 1) and natural(hi, lo) and natural(lead)
         and lo + lead <= clock["start_mono_ns"] <= hi + lead
         and natural(boundary, 1) and natural(first_drain, boundary) and natural(elapsed, first_drain),
         f"{label}: invalid bridge clock or drain")
    lower, upper = lo + lead, hi + lead
    margins = dict(
        before=lower - max(r["read_end_mono_ns"] for r in snapshots["before"]),
        window_start=min(r["read_begin_mono_ns"] for r in snapshots["window_end"]) - (upper + boundary),
        window_stop=lower + first_drain - max(r["read_end_mono_ns"] for r in snapshots["window_end"]),
        after=min(r["read_begin_mono_ns"] for r in snapshots["after"]) - (upper + elapsed),
    )
    if strict:
        need(min(margins.values()) >= 0, f"{label}: CPU boundary outside observed phase, margins_ns={margins}")
    n = len(raw["phase"]["attempts"])
    completed_in_window = sum(row["done_ns"] <= boundary for row in raw["phase"]["attempts"])
    output = []
    for proc, begin, middle, end in zip(processes, *counter_rows):
        need(all(a <= b <= c for a, b, c in zip(begin, middle, end)), f"{label}: CPU tick regression")
        window_ticks = sum(middle) - sum(begin)
        drain_ticks = sum(end) - sum(middle)
        output.append(dict(process=proc, window_ticks=window_ticks, drain_ticks=drain_ticks,
                           window_cpu_ns_per_all_gets_numerator=window_ticks * 10**9,
                           window_cpu_ns_per_all_gets_denominator=hz * n))
    return dict(boundary_checked=strict, boundary_margins_ns=margins, first_drain_reap_ns=first_drain,
                window_ns=boundary, elapsed_ns=elapsed, drain_ns=elapsed-boundary,
                completed_total=n, completed_in_window=completed_in_window,
                completed_in_drain=n - completed_in_window, processes=output,
                cluster_window_ticks=sum(p["window_ticks"] for p in output[1:]),
                cluster_drain_ticks=sum(p["drain_ticks"] for p in output[1:]))


def get_ids(row, raw, plan, n, label):
    attempts, slots = raw["phase"]["attempts"], plan["slots"]
    reaps, releases = raw["reaps"], raw["releases"]
    need(len(attempts) == len(slots) == len(reaps) == len(releases) == raw["phase"]["planned"] == n
         and raw["passed"] is True and raw["phase"]["first_failure_id"] is None
         and raw["stop_reason"] is raw["timer"] is raw["transport"] is None
         and raw["active_at_window_end"] == raw["phase"]["peak_active"] == 4,
         f"{label}: incomplete or failed GET phase")
    value = hashlib.sha256((75007).to_bytes(8, "big") + bytes(row.payload_bytes - 8)).hexdigest()
    counts = Counter()
    active = set()
    elapsed = raw["phase"]["elapsed_ns"]
    for i, (item, slot, release) in enumerate(zip(attempts, slots, releases)):
        primary = item["primary"]
        stamps = [item["scheduled_ns"], release["decision_ns"], item["released_ns"], item["permit_ns"],
                  item["worker_start_ns"], item["key_ready_ns"], primary["start_ns"],
                  primary["reply_ns"], item["done_ns"], elapsed]
        need(all(natural(t) for t in stamps) and stamps == sorted(stamps)
             and all(type(r["id"]) is int and r["id"] == i for r in (item, slot, release))
             and slot["operation"] == "get" and type(slot["endpoint"]) is int and slot["endpoint"] in range(3)
             and item["owner_slot"] == slot["owner"] == slot["endpoint"] == item["endpoint_slot"]
             and item["observed_value_bytes"] == row.payload_bytes and item["observed_value_sha256"] == value
             and item["issue"] is primary["issue"] is item["restore"] is None
             and release["wake_kind"] == "closed" and release["wake_ns"] is None, f"{label}: invalid GET ID {i}")
        if i < 4:
            need(item["scheduled_ns"] == 0 and release["sequence"] == i, f"{label}: invalid initial GET")
        else:
            reap = reaps[i - 4]
            old = reap["id"]
            need(type(old) is int and old in active and release["sequence"] == 2*i - 3
                 and reap["sequence"] == release["sequence"] - 1
                 and item["scheduled_ns"] == attempts[old]["done_ns"]
                 and item["scheduled_ns"] <= reap["reaped_ns"] <= release["decision_ns"],
                 f"{label}: GET {i} has no matching replacement")
            active.remove(old)
        active.add(i)
        counts[item["endpoint_slot"]] += 1
    drain = reaps[-4:]
    need({r["id"] for r in drain} == active and
         all(type(r["id"]) is int and r["sequence"] == 2*n - 4 + j
             and max(raw["window_end_ns"], attempts[r["id"]]["done_ns"]) <= r["reaped_ns"] <= elapsed
             for j, r in enumerate(drain)) and
         [r["reaped_ns"] for r in reaps] == sorted(r["reaped_ns"] for r in reaps),
         f"{label}: incomplete or out-of-order drain")
    return counts


def quickack(row, receipt, counts, previous, local_sha, label):
    need(receipt["reference_sha256"] == local_sha and receipt["map_sha256"] == matrix.MAP
         and receipt["quickack_variant"] == row.policy and receipt["window"] == label
         and receipt["schema_version"] == 2 and receipt["planned"] == sum(counts.values())
         and receipt["passed"] is True and [s["slot"] for s in receipt["slots"]] == [0, 1, 2],
         f"{label}: wrong QUICKACK receipt")
    deltas = []
    for slot, s in enumerate(receipt["slots"]):
        need(s["variant"] == row.policy and s["expected_values"] == counts[slot] and s["passed"] is True,
             f"{label}: QUICKACK slot receipt mismatch")
        slot_delta = {}
        for tag in ("value", "window_update"):
            before, after = s["before"][tag], s["after"][tag]
            prev = previous.get((slot, tag))
            need(set(before) == set(after) == set(FIELDS) and
                 all(natural(before[k]) and natural(after[k], before[k]) for k in FIELDS)
                 and all(v["attempts"] == v["successes"] and v["unbound"] == v["failures"] == 0
                         for v in (before, after)) and
                 (prev is None or (prev == before if tag == "value" else
                                   all(prev[k] <= before[k] for k in FIELDS))),
                 f"{label}: QUICKACK discontinuity, unbound call, or failure")
            delta = {k: after[k] - before[k] for k in FIELDS}
            if tag == "value":
                wanted = (0, counts[slot]) if row.policy == "B" else (counts[slot], 0)
                need((delta["successes"], delta["skipped"]) == wanted, f"{label}: incorrect QUICKACK count")
            if row.policy == "B":
                need(after["attempts"] == 0, f"{label}: QUICKACK called on B")
            previous[(slot, tag)] = after
            slot_delta[tag] = delta
        deltas.append(slot_delta)
    return deltas


def verify(row, source: Path):
    try:
        return verify_raw(row, Path(source))
    except (OSError, KeyError, TypeError, IndexError) as error:
        raise ValueError(f"{row.attempt_id}: incomplete raw evidence: {error}") from error


def verify_raw(row, source):
    need(row in matrix.roster(), "unknown C4 position")
    archive, phases, previous = source / "evidence", [], {}
    clk_tck = None
    original = None
    measured = {arm: Counter() for arm in "AB"}
    identity = {}
    for i, arm in enumerate(row.order):
        folder = archive / f"block-{i:03d}"
        local, local_sha = read(folder / "local.json")
        need(local["local_loopback"] is True and local["network"] == "loopback"
             and local["qualification"] is False
             and (local["position"], local["block_index"], local["order"], local["policy"],
                  local["payload_bytes"], local["map_sha256"]) ==
             (row.attempt_id, i, row.order, row.policy, row.payload_bytes, matrix.MAP),
             "position or local profile mismatch")
        hz = local["clk_tck"]
        if clk_tck is None:
            clk_tck = hz
        need(natural(hz, 1) and hz == clk_tck, "CLK_TCK missing or changed")
        startup, _ = read(folder / "s2-admission.json")
        final, _ = read(folder / "s2-final.json")
        if original is None:
            original = startup
        need(startup == final == original, "S2 identity changed")
        roster = startup["Ok"]["roster"]
        members = roster["members"]
        need([m["slot"] for m in members] == [0, 1, 2], "wrong S2 member slots")
        processes = [dict(pid=roster["parent"], role="generator", slot=None)]
        processes.extend(dict(pid=m["pid"], role="member", slot=m["slot"]) for m in members)
        for phase in PHASES:
            label = f"block-{i:03d}-{phase}"
            raw, raw_sha = read(folder / f"{phase}.json")
            plan, plan_sha = read(folder / ("warmup-plan.json" if phase == "warmup" else "plan.json"))
            need(plan_sha == local[phase] and plan["payload_bytes"] == row.payload_bytes and plan["seed"] == 75007,
                 f"{label}: wrong plan identity")
            if phase in identity:
                need(identity[phase] == plan_sha, f"{label}: plan changed between blocks")
            identity[phase] = plan_sha
            n = row.warmup_operations if phase == "warmup" else row.operations_per_block
            counts = get_ids(row, raw, plan, n, label)
            ack, ack_sha = read(folder / f"quickack-{label}.json")
            deltas = quickack(row, ack, counts, previous, local_sha, label)
            strict = (i == 0 and phase == "warmup") or (i == len(row.order) - 1 and phase == "measurement")
            timing = cpu(raw, processes, members, hz, label, strict)
            phases.append(dict(block=i, arm=arm, phase=phase, source_sha256=raw_sha, plan_sha256=plan_sha,
                               ack_sha256=ack_sha, quickack=deltas, cpu=timing))
            if phase == "measurement":
                totals = measured[arm]
                totals.update(window_ticks=timing["cluster_window_ticks"], drain_ticks=timing["cluster_drain_ticks"],
                              completed_all=timing["completed_total"], completed_in_drain=timing["completed_in_drain"])
    for totals in measured.values():
        totals["cpu_ns_per_all_gets_numerator"] = 10**9 * totals["window_ticks"]
        totals["cpu_ns_per_all_gets_denominator"] = clk_tck * totals["completed_all"]
    return dict(passed=True, scope="local_loopback", qualification=False, attempt_id=row.attempt_id,
                clk_tck=clk_tck, strict_cpu_phases=2, phases=phases, measured_arms=measured)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("result", type=Path)
    args = parser.parse_args()
    source, result = args.source.resolve(), args.result.resolve()
    need(result != source and source not in result.parents, "output overlaps source evidence")
    results = []
    for row in matrix.roster():
        try:
            results.append(verify(row, source / row.attempt_id))
        except ValueError as error:
            results.append(dict(passed=False, attempt_id=row.attempt_id, reason=str(error)))
    matrix.save(result, results)
    print(f"{sum(r['passed'] for r in results)} / {len(results)} positions passed")
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Reproduce D1 lag on integer virtual clocks and link rates to archived data."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local192"))
from d1_backlog import (WINDOWS, SECOND, duration_rows, episodes, need, order_stat,
                        quantiles, reconstruct)

BASE = Path("target/od7-pipeline-075")
MANIFEST = BASE / "section-191/d1/D1-CONTENTS.sha256"
MANIFEST_SHA = "a752bf30d0dd8224d50cf17f8679e2efb9d6251d4d726d4e4c802baefe05e5d1"
ARCHIVE = MANIFEST.parent / "attempt-03/local-d1-repeat/primary"
PROTOCOL = BASE / "section-193/d1/protocol-01.md"
CELLS = {
    "128-inflight_1": 0, "128-util_50": 905350, "128-util_80": 1448560,
    "4096-inflight_1": 0, "4096-util_50": 629081, "4096-util_80": 1006529,
}
COUNT = 8192
ONE = ((200, 350000),)
REPEATED = tuple((index, 70000) for index in range(200, 601, 100))


def archive_paths():
    return [MANIFEST, *(ARCHIVE / cell / "aa/06/b" / name
                        for cell in CELLS for name in ("receipt.json", "rows.json"))]


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def read_archive(workspace):
    manifest = workspace / MANIFEST
    need(sha(manifest) == MANIFEST_SHA, "wrong §191 D1 manifest")
    paths = archive_paths()
    expected = {name.as_posix() for name in paths[1:]}
    indexed = {}
    for entry in manifest.read_text(encoding="utf-8").splitlines():
        digest, name = entry.split("  ", 1)
        if name in expected:
            need(name not in indexed and sha(workspace / name) == digest, "archive input checksum")
            indexed[name] = digest
    need(expected == indexed.keys(), "missing archived evidence")
    out = {}
    for cell, rate in CELLS.items():
        directory = workspace / ARCHIVE / cell / "aa/06/b"
        receipt = json.loads((directory / "receipt.json").read_bytes())
        raw = json.loads((directory / "rows.json").read_bytes())
        payload = int(cell.split("-")[0])
        need(receipt["offered_ops_per_sec"] == rate and raw["pid"] == receipt["pid"] and
             receipt["payload_bytes"] == payload and sha(directory / "rows.json") == receipt["rows_sha256"],
             "archive receipt does not bind rows, rate and payload")
        spans = duration_rows(raw, payload, rate, receipt["samples"], receipt["warmup"])
        stats = summarize(raw["rows"], rate, spans)
        need(stats["reader_192" if rate else "c1"]["p99_ns"] == receipt["p99_ns"], "wrong archived p99")
        out[cell] = stats
    measured = out["4096-util_80"]["thresholds"]["4"]
    need(measured["first"] == 10178 and measured["peak"] == 12942 and measured["recovery_rows"] == 10323,
         "unexpected peak trajectory in §191 06 B")
    return out, {MANIFEST.as_posix(): MANIFEST_SHA, **indexed}


def rows_on_clock(rate, count, pauses, reply_ns, terminal_ns, *, pause_in_dispatch=False):
    for value in (rate, count, reply_ns, terminal_ns):
        need(type(value) is int, "virtual clock must use integer nanoseconds")
    need(0 <= rate <= SECOND and count > 0 and 0 < reply_ns <= terminal_ns, "invalid scenario")
    pause_by_id = {}
    for index, pause in pauses:
        need(type(index) is int and 0 <= index < count and index not in pause_by_id and
             type(pause) is int and pause > 0, "invalid or repeated pause")
        pause_by_id[index] = pause
    terminal = 0
    rows = []
    for index in range(count):
        deadline = (index * SECOND + rate - 1) // rate if rate else terminal
        stall = pause_by_id.get(index, 0)
        start = max(deadline, terminal) + (0 if pause_in_dispatch else stall)
        reply = start + reply_ns + (stall if pause_in_dispatch else 0)
        terminal = reply + terminal_ns - reply_ns
        rows.append((deadline if rate else start, start, reply, terminal))
    return rows


def read_virtual(rows, rate, count):
    # The historical parser retains schedule, start, response and terminal checks.
    need(count > 0 and len(rows) == count, "virtual ledger cardinality")
    raw = dict(rows=rows, payload_bytes=128, rate=rate, samples=count, warmup=0,
               seed=75007, keys=271, mutations=271, wall_ns=rows[-1][-1])
    spans = duration_rows(raw, 128, rate, count, 0)
    return summarize(rows, rate, spans)


def c1_stats(rows, spans):
    tail_start = (99 * len(rows) + 99) // 100 - 1
    tail = set(sorted(range(len(rows)), key=spans.__getitem__)[tail_start:])
    peak = min(tail, key=lambda index: (-spans[index], index))
    ranked = [int(index in tail) for index in range(len(rows))]
    clusters = episodes(rows, ranked, [0] * len(rows), [0] * len(rows), tail, 1)
    peak_cluster = next(cluster for cluster in clusters if cluster["first"] <= peak <= cluster["last"])
    next_index = peak_cluster["last"] + 1
    gaps = [rows[index][1] - rows[index - 1][3] for index in range(1, len(rows))]
    stats = dict(count=len(rows), tail=len(tail), dispatch_ns=quantiles(spans),
                 between_calls_ns=quantiles(gaps), p99_ns=order_stat(spans, 99))
    stats["gap_context"] = {
        str(k): dict(gap_over=k, gaps=sum(gap >= k for gap in gaps),
                     ranked_tail_preceded_by_gap=sum(i in tail and gap >= k for i, gap in enumerate(gaps, 1)),
                     non_tail_preceded_by_gap=sum(i not in tail and gap >= k for i, gap in enumerate(gaps, 1)))
        for k in (5000, 10000, 50000)
    }
    stats["dispatch_clusters"] = dict(
        adjacent_tail=sum(i - 1 in tail for i in tail),
        singleton=sum(i - 1 not in tail and i + 1 not in tail for i in tail),
        count=len(clusters), maximum_rows=max(cluster["length"] for cluster in clusters),
        peak_index=peak, peak_episode_rows=peak_cluster["length"], peak_ns=spans[peak],
        following_rows=next_index - peak if next_index < len(rows) else None,
        following_start_delta_ns=rows[next_index][1] - rows[peak][1] if next_index < len(rows) else None,
        after_peak_completion_gap_ns=gaps[peak] if peak < len(gaps) else None,
    )
    # §192 selects the first occurrence of max over all rows. It may fall
    # outside the exact rank suffix when the largest value is tied.
    old_peak_in_tail = spans.index(max(spans)) in tail
    if old_peak_in_tail:
        need(stats == reconstruct(rows, 0, spans), "reader C1 disagreement")
    return dict(c1=stats, schedule_inheritance=None, reference_192_compared=old_peak_in_tail)


def summarize(rows, rate, spans):
    if not rate:
        return c1_stats(rows, spans)
    stats = reconstruct(rows, rate, spans)
    previous_terminal = 0
    full_start_lag = []
    full_debt = []
    tails = sorted(range(len(rows)), key=lambda index: (spans[index], index))
    tails = tails[(99 * len(rows) + 99) // 100 - 1:]
    for row, span in zip(rows, spans, strict=True):
        deadline, start, reply, terminal = row
        inherited = max(0, previous_terminal - deadline)
        fresh = start - max(previous_terminal, deadline)
        need(fresh >= 0 and inherited + fresh + (reply - start) == span, "failed latency identity")
        full_start_lag.append(start - deadline)
        full_debt.append(inherited)
        previous_terminal = terminal
    total_inherited_majority = sum(2 * debt > span for debt, span in zip(full_debt, spans))
    tail_inherited_majority = sum(2 * full_debt[index] > spans[index] for index in tails)
    need(tail_inherited_majority == stats["ranked_tail_inherited_majority"], "reader debt disagreement")
    outcomes = {}
    for multiplier in WINDOWS:
        bound = stats["step_ns"] * multiplier
        reading = stats["sensitivity"][str(multiplier)]
        episode = reading["peak_episode"]
        outcome = dict(episodes=reading["episodes"], censored=reading["censored"], threshold_ns=bound,
                       inherited_at_or_above_threshold=sum(value >= bound for value in full_debt))
        if episode:
            first, peak = episode["first"], episode["peak"]
            recovery = next((index for index in range(peak + 1, len(rows))
                             if full_start_lag[index] < bound), None)
            recovery_ns = rows[recovery][1] - rows[peak][1] if recovery is not None else None
            need(episode["observed_recovery"] == (recovery is not None) and
                 episode["recovery_ns"] == recovery_ns and
                 episode["recovery_rows"] == (recovery - peak if recovery is not None else None),
                 "reader recovery disagreement")
            outcome.update(first=first, peak=peak, peak_ns=full_start_lag[peak], recovery=recovery,
                           rise_rows=peak - first, rise_ns=rows[peak][1] - rows[first][1],
                           recovery_rows=episode["recovery_rows"], recovery_ns=recovery_ns,
                           later_threshold_residuals=episode["trailing_threshold_residuals"],
                           threshold_terminal_spans=episode["above_threshold_terminal_spans"])
            if recovery is not None:
                drop = full_start_lag[peak] - full_start_lag[recovery]
                outcome["mean_drop_ns_per_get"] = drop / (recovery - peak)
                outcome["mean_drop_ns_per_us"] = 1000 * drop / recovery_ns
        outcomes[str(multiplier)] = outcome
    peak = full_start_lag.index(max(full_start_lag)) if any(full_start_lag) else None
    zero = (next((index for index in range(peak + 1, len(rows)) if full_start_lag[index] == 0), None)
            if peak is not None else None)
    return dict(reader_192=stats, thresholds=outcomes, count_with_debt=sum(value > 0 for value in full_debt),
                count_with_debt_majority=total_inherited_majority,
                tail_with_debt_majority=tail_inherited_majority, global_peak=peak, first_zero_after_peak=zero)


def one_cell(rate):
    step = (SECOND + rate - 1) // rate if rate else 0
    reply_ns = step * 3 // 4 if rate else 800
    terminal_ns = step * 4 // 5 if rate else 900
    cases = {"baseline": ((), False, COUNT), "one": (ONE, False, COUNT),
             "repeated": (REPEATED, False, COUNT)}
    if rate:
        cases["repeated_censored"] = (REPEATED, False, 621)
    else:
        cases.update(one_in_dispatch=(ONE, True, COUNT),
                     repeated_in_dispatch=(REPEATED, True, COUNT))
    profiles = {}
    for name, (pauses, in_dispatch, count) in cases.items():
        rows = rows_on_clock(rate, count, pauses, reply_ns, terminal_ns, pause_in_dispatch=in_dispatch)
        stats = read_virtual(rows, rate, count)
        profiles[name] = dict(pause_ns=sum(duration for _, duration in pauses), pauses=pauses,
                              count=count, rate=rate, reply_ns=reply_ns, terminal_ns=terminal_ns,
                              in_dispatch=in_dispatch, stats=stats)
    return profiles


def run(workspace):
    measured, sources = read_archive(workspace)
    virtual = {cell: one_cell(rate) for cell, rate in CELLS.items()}
    for cell, rate in CELLS.items():
        results = virtual[cell]
        one = results["one"]
        repeated = results["repeated"]
        need(one["pause_ns"] == repeated["pause_ns"] == 350000, "unequal pause totals")
        if rate:
            single = one["stats"]["thresholds"]["4"]
            multiple = repeated["stats"]["thresholds"]["4"]
            censored = results["repeated_censored"]["stats"]["thresholds"]["4"]
            need(single["peak"] == 200 and single["later_threshold_residuals"] == 0 and
                 multiple["peak"] == 600 and multiple["peak_ns"] < single["peak_ns"] and
                 multiple["later_threshold_residuals"] == 4 and censored["censored"] == 1 and
                 censored["recovery_rows"] is None, "virtual paced prediction failed")
        else:
            need(one["stats"]["c1"]["dispatch_ns"]["maximum"] == 800 and
                 repeated["stats"]["c1"]["dispatch_ns"]["maximum"] == 800 and
                 results["one_in_dispatch"]["stats"]["c1"]["dispatch_ns"]["maximum"] == 350800 and
                 results["repeated_in_dispatch"]["stats"]["c1"]["dispatch_ns"]["maximum"] == 70800,
                 "virtual C1 prediction failed")
    return dict(section=193, scope="virtual clocks and immutable archive", release_eligible=False,
                protocol_sha256=sha(workspace / PROTOCOL), source_sha256=sources,
                measured_191_06b=measured, virtual=virtual)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path("."))
    args = parser.parse_args()
    print(json.dumps(run(args.workspace.resolve()), indent=2, allow_nan=False))

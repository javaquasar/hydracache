"""Reproduce the §205 clock-only measurements and comparisons between series."""
from pathlib import Path
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local204"))
from analysis204 import METRICS, SIZES, SNAPS, records, summaries, table
from verify204 import schedule


MODES = "ABBABAAB"
WORK_SIZES = SIZES[1:]


def describe(sample):
    return dict(count=len(sample), minimum=min(sample), median=median(sample), maximum=max(sample))


def export(rows_by_series, dest):
    """Write valid complete series to a pre-existing, empty output directory."""
    plan = schedule()
    if len(rows_by_series) != len(MODES):
        raise ValueError("expected eight complete series in ABBA BAAB order")

    positions, gaps, medians, ratios, shifts, series = [], [], [], [], [], []
    shift_by_key = {}
    for number, (mode, raw) in enumerate(zip(MODES, rows_by_series, strict=True), 1):
        if len(raw) != len(plan) or any(
            any(row[key] != value for key, value in ref.items())
            for row, ref in zip(raw, plan, strict=True)
        ):
            raise ValueError(f"invalid position order in series {number}")
        prefix = dict(series=number, mode=mode)
        pos = records(raw)
        metrics, comparisons = summaries(pos)
        positions.extend(dict(prefix, **p) for p in pos)
        medians.extend(dict(prefix, **m) for m in metrics)
        ratios.extend(dict(prefix, **r) for r in comparisons)

        measured_ns = sum(p["outer_wall"] for p in pos)
        gap_values = [p["gap_before_outer_ns"] for p in pos[1:]]
        gap_total_ns = sum(gap_values)
        outer_span_ns = raw[-1]["outer_finish_ns"] - raw[0]["outer_start_ns"]
        if min(gap_values) < 0 or outer_span_ns != measured_ns + gap_total_ns:
            raise ValueError(f"invalid outer timeline in series {number}")
        for before, after in zip(pos[:-1], pos[1:], strict=True):
            gaps.append(dict(prefix, before_index=before["index"], after_index=after["index"],
                             gap_ns=after["gap_before_outer_ns"]))

        counters = {key: sum(p[key] for p in pos) for key in SNAPS}
        series.append(dict(prefix, positions=len(pos), iterations=sum(p["iterations"] for p in pos),
                           outer_span_ns=outer_span_ns, outer_measured_ns=measured_ns,
                           outer_wall_share_pct=100 * measured_ns / outer_span_ns,
                           gap_count=len(gap_values), gap_total_ns=gap_total_ns,
                           gap_median_ns=median(gap_values),
                           gap_min_ns=min(gap_values), gap_max_ns=max(gap_values),
                           **counters))

        half_medians = {(m["half"], m["clock"], m["iterations"]): m["median_ns"] for m in metrics}
        for clock in METRICS:
            for n in WORK_SIZES:
                first, second = (half_medians[(half, clock, n)] for half in (1, 2))
                late_change_pct = 100 * (second / first - 1)
                shift_by_key[(number, clock, n)] = late_change_pct
                shifts.append(dict(prefix, clock=clock, iterations=n, first_median_ns=first,
                                   second_median_ns=second, late_change_pct=late_change_pct))

    pairs = []
    for number, first in enumerate(range(1, len(MODES), 2), 1):
        order = MODES[first - 1:first + 1]
        a = first + order.index("A")
        b = first + order.index("B")
        a_gap = series[a - 1]["gap_median_ns"]
        b_gap = series[b - 1]["gap_median_ns"]
        a_total = series[a - 1]["gap_total_ns"]
        b_total = series[b - 1]["gap_total_ns"]
        for clock in METRICS:
            for n in WORK_SIZES:
                a_shift, b_shift = (shift_by_key[(s, clock, n)] for s in (a, b))
                pairs.append(dict(pair=number, order=order, a_series=a, b_series=b, clock=clock,
                                  iterations=n, a_change_pct=a_shift, b_change_pct=b_shift,
                                  a_minus_b_pp=a_shift - b_shift,
                                  a_gap_median_ns=a_gap, b_gap_median_ns=b_gap,
                                  a_minus_b_gap_median_ns=a_gap - b_gap,
                                  a_gap_total_ns=a_total, b_gap_total_ns=b_total,
                                  a_minus_b_gap_total_ns=a_total - b_total))

    spread, pair_spread = [], []
    for clock in METRICS:
        for n in WORK_SIZES:
            for mode in "AB":
                sample = [r["late_change_pct"] for r in shifts
                          if (r["mode"], r["clock"], r["iterations"]) == (mode, clock, n)]
                spread.append(dict(mode=mode, clock=clock, iterations=n,
                                   positive=sum(x > 0 for x in sample), **describe(sample)))
            sample = [r["a_minus_b_pp"] for r in pairs if (r["clock"], r["iterations"]) == (clock, n)]
            pair_spread.append(dict(clock=clock, iterations=n,
                                    positive=sum(x > 0 for x in sample), **describe(sample)))

    for name, items in (("positions", positions), ("gaps", gaps), ("medians", medians),
                        ("ratios", ratios), ("shifts", shifts), ("series", series),
                        ("pairs", pairs), ("spread", spread), ("pair_spread", pair_spread)):
        table(dest / (name + ".csv"), items)

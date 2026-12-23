"""Offline C1 time-window analysis of the eight §195 OFF blocks."""
import argparse
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local192"))
from c1_timeline import NSEC, collect, coincidence, p99, pooled, read, require, stats

SLOTS = range(3)
DURATION = 30 * NSEC
GRIDS = {
    "half_second": (NSEC // 2, 0),
    "second": (NSEC, 0),
    "second_shifted": (NSEC, NSEC // 2),
    "two_seconds": (2 * NSEC, 0),
}
RANKS = {
    "sdk_p50": ("sdk", "p50"),
    "sdk_p99": ("sdk", "p99"),
    "total_p50": ("total", "p50"),
    "total_p99": ("total", "p99"),
    "before_sdk_p50": ("before_sdk", "p50"),
    "before_sdk_p99": ("before_sdk", "p99"),
}
LONG_NS = 5_000_000


def windows(rows, width, offset):
    """Use complete equal-width windows so edge counts cannot bias rank selection."""
    require(0 < width <= DURATION and 0 <= offset < width, "invalid window grid")
    groups = [[] for _ in range((DURATION - offset) // width)]
    end = offset + len(groups) * width
    for row in rows:
        require(0 <= row[0] < DURATION, "row outside scoring window")
        if offset <= row[0] < end:
            groups[(row[0] - offset) // width].append(row)
    return groups


def bin_stats(rows, start, width):
    by_slot = [[row for row in rows if row[4] == slot] for slot in SLOTS]
    common_count = min(map(len, by_slot))
    require(common_count > 0, "missing owner in window")
    original = [stats(slot_rows) for slot_rows in by_slot]
    balanced = []
    for slot_rows in by_slot:
        sample = [slot_rows[i * len(slot_rows) // common_count] for i in range(common_count)]
        balanced.append(stats(sample)["sdk"]["p50"])
    return {
        "start_ns": start,
        "end_ns": start + width,
        "rate_per_second": len(rows) * NSEC / width,
        "longer_than_5ms": sum(row[1] > LONG_NS for row in rows),
        "all": stats(rows),
        "by_slot": original,
        "by_slot_share": [slot["count"] / len(rows) for slot in original],
        "balanced_sdk_p50_ns": balanced,
        "balanced_count_per_slot": common_count,
    }


def compare_common_bins(bins, indices):
    common = set(indices)
    if not common or len(common) == len(bins):
        return None
    summary = {}
    for key in ("common", "other"):
        subset = [row for i, row in enumerate(bins) if (i in common) == (key == "common")]
        summary[key] = {
            "windows": len(subset),
            "median_rate_per_second": statistics.median(row["rate_per_second"] for row in subset),
            "median_sdk_p50_ns": [
                statistics.median(row["by_slot"][slot]["sdk"]["p50"] for row in subset) for slot in SLOTS
            ],
            "median_before_sdk_p50_ns": [
                statistics.median(row["by_slot"][slot]["before_sdk"]["p50"] for row in subset) for slot in SLOTS
            ],
            "median_slot_share": [
                statistics.median(row["by_slot_share"][slot] for row in subset) for slot in SLOTS
            ],
        }
    return summary


def summarize_grid(rows, width, offset, leader):
    bins = [
        bin_stats(group, offset + i * width, width)
        for i, group in enumerate(windows(rows, width, offset))
    ]
    coincident = {
        label: coincidence([[slot[component][kind] for slot in row["by_slot"]] for row in bins], leader)
        for label, (component, kind) in RANKS.items()
    }
    coincident["balanced_sdk_p50"] = coincidence([row["balanced_sdk_p50_ns"] for row in bins], leader)
    return {
        "width_ns": width,
        "offset_ns": offset,
        "outside_grid_scored": len(rows) - sum(row["all"]["count"] for row in bins),
        "bins": bins,
        "coincidence": coincident,
        "sdk_p50_common_vs_other": compare_common_bins(bins, coincident["sdk_p50"]["bins"]),
    }


def change_pct(before, after):
    require(before > 0, "nonpositive reference latency")
    return 100 * (after - before) / before


def without_window(rows, start, end):
    return p99([r[1] for r in rows if r[0] < start or r[0] >= end])


def is_outside(before, after):
    return 100 * abs(after - before) > 5 * before


def paired_grid(first_rows, second_rows, first_grid, second_grid, whole_delta):
    before_bins, after_bins = first_grid["bins"], second_grid["bins"]
    deltas = []
    for before, after in zip(before_bins, after_bins, strict=True):
        start, end = before["start_ns"], before["end_ns"]
        require((start, end) == (after["start_ns"], after["end_ns"]), "window grids differ")
        omitted_before = without_window(first_rows, start, end)
        omitted_after = without_window(second_rows, start, end)
        deltas.append({
            "start_ns": start,
            "end_ns": end,
            "same_direction_components": {
                name: (after["all"][name]["p99"] - before["all"][name]["p99"]) * whole_delta > 0
                for name in ("total", "sdk", "before_sdk")
            },
            "total_p99_delta_pct_without_window": change_pct(omitted_before, omitted_after),
            "outside_five_pct_without_window": is_outside(omitted_before, omitted_after),
        })
    return {
        "windows": deltas,
        "windows_with_same_direction": {
            name: sum(row["same_direction_components"][name] for row in deltas)
            for name in ("total", "sdk", "before_sdk")
        },
        "outside_five_pct_count": sum(row["outside_five_pct_without_window"] for row in deltas),
    }


def latency_delta(first_rows, second_rows, reason):
    before = p99([r[1] for r in first_rows])
    after = p99([r[1] for r in second_rows])
    return {
        "selection": reason,
        "scored": [len(first_rows), len(second_rows)],
        "p99_ns": [before, after],
        "delta_pct": change_pct(before, after),
        "outside_five_pct": is_outside(before, after),
    }


def pair(first, second, first_rows, second_rows):
    result = latency_delta(first_rows, second_rows, "whole_window")
    result["blocks"] = [first["index"], second["index"]]
    result["grids"] = {
        key: paired_grid(first_rows, second_rows, first["grids"][key], second["grids"][key],
                         result["delta_pct"])
        for key in GRIDS
    }
    result["exclude_longer_than_5ms"] = latency_delta(
        [row for row in first_rows if row[1] <= LONG_NS],
        [row for row in second_rows if row[1] <= LONG_NS],
        "total_le_5ms",
    )
    first_ids = {row[5]: row for row in first_rows}
    second_ids = {row[5]: row for row in second_rows}
    common = sorted(first_ids.keys() & second_ids.keys())
    require(all(first_ids[i][4] == second_ids[i][4] for i in common), "common owner drift")
    result["common_ids"] = latency_delta([first_ids[i] for i in common],
                                         [second_ids[i] for i in common], "common_scored_IDS")
    return result


def analyze(root):
    grid = read(root / "grid.json")
    series = read(root / "h6-series.json")
    require(grid["leader_slot"] == 2 and grid["term"] == 1 and grid["quorum_ok"] is True,
            "expected stable C registration")
    require(series["release_eligible"] is False and series["position"] == "aa"
            and series["run_id"] == grid["registration_sha256"] and len(series["blocks"]) == 8,
            "expected eight OFF blocks in C")
    blocks, samples = [], []
    for index, receipt in enumerate(series["blocks"], 1):
        block = root / f"block-{index:03}/c1-off"
        phase, plan = read(block / "phase.json"), read(block / "plan.json")
        require(receipt["index"] == index and receipt["marked"] is False, "wrong OFF sequence")
        require(phase["profile"]["run_id"] == series["run_id"], "phase registration drift")
        rows, last, elapsed, issued = collect(phase, plan)
        require(last >= 32 * NSEC and elapsed >= last, "incomplete score interval")
        overall = stats(rows)
        require(overall["total"]["p99"] == receipt["p99_ns"], "whole-window p99 drift")
        blocks.append(dict(index=index, issued=issued, overall=overall,
                           grids={k: summarize_grid(rows, *config, grid["leader_slot"])
                                  for k, config in GRIDS.items()}))
        samples.append(rows)
    cases = [pair(blocks[i], blocks[i + 1], samples[i], samples[i + 1]) for i in range(0, 8, 2)]
    return dict(
        schema_version=1,
        release_eligible=False,
        descriptive_only=True,
        run_id=series["run_id"],
        procedure=(
            "top ceil(20% of complete windows), latency desc then elapsed index asc; "
            "all independent circular phases of two followers relative to leader; "
            "pooled distributions assume phase exchangeability"
        ),
        blocks=blocks,
        pairs=cases,
        pooled={key: {
            metric: pooled([block["grids"][key]["coincidence"][metric] for block in blocks])
            for metric in (*RANKS, "balanced_sdk_p50")
        } for key in GRIDS},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = analyze(args.evidence)
    payload = json.dumps(result, indent=2, allow_nan=False)
    with args.out.open("x", encoding="utf-8", newline="\n") as out:
        out.write(payload + "\n")


if __name__ == "__main__":
    main()


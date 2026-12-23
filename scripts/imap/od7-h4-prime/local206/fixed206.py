"""Replay fixed-work archives and compare within-series and position-matched timing."""

import argparse
from pathlib import Path
from statistics import median
import sys
from uuid import UUID

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS / "local204"), str(SCRIPTS / "local205")]
from analysis204 import METRICS, records, table
import control204
import control205

THRESHOLDS = (5, 10, 20)
MATCHED_CLOCKS = ("inner_cpu", "inner_wall")


def load_series():
    require = control204.require
    root = control204.BASE / "attempt-01"
    single = control204.replay()
    boot204 = control204.get(root / "environment.json")["boot_id"]
    result = control204.get(root / "result.json")
    require(result["status"] == "complete" and len(single) == 24, "§204 incomplete")
    yield 204, 1, "C", boot204, None, single

    reg = control205.registration()
    campaign = control205.get(control205.OUT / "campaign.json")
    env_path = control205.OUT / "environment.json"
    env = control205.get(env_path)
    require(reg == control205.get(control205.LOCK)
            and campaign["registration"] == env["registration"] == control205.sha(control205.LOCK),
            "§205 registration")
    require(campaign["environment_sha256"] == control205.sha(env_path)
            and env["local_device"] != env["export_device"]
            and 2 in env["affinity"] and min(env["free"], env["linux_free"]) >= 64 * 1024**2,
            "§205 environment")
    require(campaign["status"] == "complete" and campaign["release_eligible"] is False
            and len(campaign["exports"]) == len(control205.ORDER)
            and sorted(p.name for p in control205.OUT.iterdir() if p.is_dir())
            == sorted(campaign["exports"]), "§205 incomplete campaign")
    earliest = None
    tids = set()
    for number, mode in enumerate(control205.ORDER, 1):
        folder = control205.OUT / f"series-{number:02}"
        require(campaign["exports"][folder.name] == control205.digests(folder),
                f"§205 export integrity for series {number}")
        rows, _, start = control205.validate_one(folder, number, reg, env, earliest)
        require(start["tid"] not in tids, "§205 repeated worker identity")
        tids.add(start["tid"])
        earliest = start["exit_ns"] + control205.BREAK_NS
        yield 205, number, mode, env["boot_id"], start["spawn_ns"], rows


def position_records(section, series, mode, boot, spawn_ns, raw):
    """Project validated receipts to position measurements without absolute time origins."""
    boot = str(UUID(boot))
    require = control204.require
    require(all(row["boot_id"] == boot for row in raw), "worker boot mismatch")
    projected = records(raw)
    origin = raw[0]["outer_start_ns"]
    require(spawn_ns is None or spawn_ns <= origin, "spawn after first position")
    output = []
    for index, data in enumerate(projected):
        if not data["iterations"]:
            continue
        require(index > 0 and data["gap_before_outer_ns"] >= 0, "missing preceding position")
        start, stop = (raw[index][key] for key in ("outer_start_ns", "outer_finish_ns"))
        output.append(dict(
            section=section, series=series, mode=mode, boot_id=boot,
            **data,
            start_from_first_ns=start - origin, finish_from_first_ns=stop - origin,
            start_from_spawn_ns=None if spawn_ns is None else start - spawn_ns,
            previous_iterations=projected[index - 1]["iterations"],
        ))
    require(len(output) == 16, "incomplete nonempty positions")
    return output


def series_fields(row):
    return {key: row[key] for key in ("section", "series", "mode", "boot_id")}


def compare_first(positions):
    """Compare the first N and first 2N within each series, including historical §204."""
    summary = []
    for length in (10_000_000, 20_000_000):
        sample = [p for p in positions if p["iterations"] == length]
        first, *others = sample
        control204.require(len(others) == 7 and first["index"] == length // 10_000_000 + 1,
                           "unbalanced start comparison")
        out = dict(**series_fields(first), index=first["index"], iterations=length,
                   rest_count=len(others), gap_before_outer_ns=first["gap_before_outer_ns"],
                   start_from_spawn_ns=first["start_from_spawn_ns"],
                   start_from_first_ns=first["start_from_first_ns"])
        for clock in METRICS:
            rest = [p[clock] for p in others]
            midpoint = median(rest)
            out.update({
                clock + "_first_ns": first[clock],
                clock + "_rest_min_ns": min(rest),
                clock + "_rest_median_ns": midpoint,
                clock + "_rest_max_ns": max(rest),
                clock + "_ratio": first[clock] / midpoint,
            })
        summary.append(out)
    return summary


def attach_matched_baseline(campaign):
    """Compare each §205 position with the same position in the other seven series."""
    require = control204.require
    require(len(campaign) == 8
            and len({p[0]["boot_id"] for p in campaign}) == 1
            and all(len(p) == 16 and p[0]["section"] == 205 and p[0]["series"] == i
                    for i, p in enumerate(campaign, 1)), "incomplete position baseline")
    for peers in zip(*campaign, strict=True):
        require(len({(p["index"], p["iterations"]) for p in peers}) == 1, "mismatched positions")
        for index, row in enumerate(peers):
            for clock in MATCHED_CLOCKS:
                baseline = median([p[clock] for i, p in enumerate(peers) if i != index])
                require(baseline > 0, "nonpositive baseline")
                row[clock + "_peer_median_ns"] = baseline
                row[clock + "_peer_ratio"] = row[clock] / baseline


def episodes_at(positions, clock, pct):
    """Collect consecutive qualifying nonempty positions. An empty control does not end a run."""
    episodes = []
    active = None
    for p in positions:
        if p[clock] * 100 < p[clock + "_peer_median_ns"] * (100 + pct):
            active = None
            continue
        if active is None:
            active = []
            episodes.append(active)
        active.append(p)
    return episodes


def coverage(positions):
    totals, episodes = [], []
    for clock in MATCHED_CLOCKS:
        for pct in THRESHOLDS:
            name = dict(**series_fields(positions[0]), clock=clock, threshold_pct=pct)
            chains = episodes_at(positions, clock, pct)
            detail = [dict(
                **name, episode=number, count=len(chain),
                first_index=chain[0]["index"], last_index=chain[-1]["index"],
                start_from_first_ns=chain[0]["start_from_first_ns"],
                finish_from_first_ns=chain[-1]["finish_from_first_ns"],
                outer_span_ns=chain[-1]["finish_from_first_ns"] - chain[0]["start_from_first_ns"],
                work_sum_ns=sum(p[clock] for p in chain),
            ) for number, chain in enumerate(chains, 1)]
            episodes.extend(detail)
            # If counts tie, the earliest chain is the reported longest one.
            longest = max(detail, key=lambda e: e["count"], default=None)
            totals.append(dict(
                **name, total_nonempty=len(positions),
                exceeding_count=sum(e["count"] for e in detail), episode_count=len(detail),
                all_exceeding_work_sum_ns=sum(e["work_sum_ns"] for e in detail),
                longest_count=longest["count"] if longest else 0,
                longest_first_index=longest["first_index"] if longest else None,
                longest_last_index=longest["last_index"] if longest else None,
                longest_outer_span_ns=longest["outer_span_ns"] if longest else None,
                longest_work_sum_ns=longest["work_sum_ns"] if longest else None,
            ))
    return totals, episodes


def export(dest):
    historical, *campaign = [position_records(*item) for item in load_series()]
    attach_matched_baseline(campaign)
    for position in historical:
        for clock in MATCHED_CLOCKS:
            position[clock + "_peer_median_ns"] = None
            position[clock + "_peer_ratio"] = None
    first = []
    for positions in (historical, *campaign):
        first.extend(compare_first(positions))
    totals, episodes = [], []
    for positions in campaign:
        counts, intervals = coverage(positions)
        totals.extend(counts)
        episodes.extend(intervals)
    table(dest / "fixed-positions.csv", historical + [p for series in campaign for p in series])
    table(dest / "fixed-first.csv", first)
    table(dest / "fixed-coverage.csv", totals)
    table(dest / "fixed-episodes.csv", episodes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dest", type=Path, help="existing output directory")
    args = parser.parse_args()
    export(args.dest)

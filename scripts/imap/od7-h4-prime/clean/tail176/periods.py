"""Exploratory phase comparison using scheduled release, retaining gaps between measured blocks."""
import argparse
import hashlib
import json
from pathlib import Path
import tarfile

import numpy as np
import pandas as pd

from timeline import need, csv_out, gzip_out, read, sha

MS = 1_000_000
FIXED = 1_200_000
PERIOD = 750 * MS


def signed_distance(times, center, period):
    return (times - center + period // 2) % period - period // 2


def fit(times, period):
    """Greedy circular modes. Rank by population, distinct cycles, then earliest phase."""
    phases = np.unique(times % period)
    modes = []
    for _ in range(3):
        best = None
        for anchor in phases:
            diff = signed_distance(times, anchor, period)
            within = np.abs(diff) <= 2 * MS
            cycles = len(np.unique((times[within] - anchor + period // 2) // period))
            if cycles < 3:
                continue
            center = int((anchor + int(np.median(diff[within]))) % period)
            if any(abs(signed_distance(center, c, period)) <= 4 * MS for c in modes):
                continue
            rank = (int(within.sum()), cycles, -center)
            if best is None or rank > best[0]:
                best = (rank, center)
        if best is None:
            break
        modes.append(best[1])
        phases = phases[np.abs(signed_distance(phases, best[1], period)) > 4 * MS]
    return sorted(modes)


def distance(times, modes, period):
    if not modes:
        return np.full_like(times, period)
    return np.minimum.reduce([np.abs(signed_distance(times, c, period)) for c in modes])


def block_times(root, name):
    """Read block clocks and warmups from the original verified export."""
    scope = "s2-175c-aa" if name.startswith("aa-") else "s2-175c-be"
    archive = root / scope / "attempts" / name / "archive"
    stamp = read(archive / "verified-transfer.json")
    path = archive / "evidence.tar.gz"
    need(sha(path) == stamp["archive_sha256"], "archive changed")
    bases, warm, lower, errors = [], [], [], []
    with tarfile.open(path, "r:gz") as raw:
        exported = raw.extractfile("export-receipt.json").read()
        need(hashlib.sha256(exported).hexdigest() == stamp["manifest_sha256"], "export mismatch")
        index = json.loads(exported)["files"]
        for i in range(8):
            key = f"evidence/block-{i:03}.json"
            data = raw.extractfile(key).read()
            need(hashlib.sha256(data).hexdigest() == index[key]["sha256"], key)
            block = json.loads(data)
            w, m = block["warmup"], block["measurement"]
            for phase in (w, m):
                c = phase["clock"]
                a, b = c["bridge_before_ns"], c["bridge_after_ns"]
                need(a <= b and c["start_mono_ns"] == (a + b) // 2 + c["start_lead_ns"], "wrong bridge")
                errors.append(b - a)
            t = m["clock"]["start_mono_ns"]
            bases.append(t)
            lower.append(w["clock"]["start_mono_ns"] + w["phase"]["elapsed_ns"])
            # Handle simultaneous starts as a single cohort, as in timeline.py.
            last = [-1] * 3
            pending = []
            at = None
            for row in sorted(w["phase"]["attempts"], key=lambda a: a["primary"]["start_ns"]):
                s, r = (row["primary"][field] for field in ("start_ns", "reply_ns"))
                slot = row["owner_slot"]
                if at != s:
                    for j, reply in pending:
                        last[j] = max(last[j], reply)
                    pending, at = [], s
                if s >= last[slot] and r - s >= FIXED:
                    warm.append(w["clock"]["start_mono_ns"] + s)
                pending.append((slot, r))
    need(min(np.diff(bases)) > 0 and min(np.array(bases) - lower) > 0, "phase order")
    return np.array(bases) - bases[0], np.array(warm, dtype=np.int64) - bases[0], max(errors)


def examine(root, path, details, scores, summaries):
    frame = pd.read_csv(path)
    name, = frame.name.unique()
    base, warm, error = block_times(root, name)
    block = frame.block.to_numpy()
    planned = base[block] + frame.scheduled_ns.to_numpy()
    starts = base[block] + frame.start_ns.to_numpy()
    eligible = frame.same.to_numpy() == 0
    fixed = frame.sdk_ns.to_numpy() >= FIXED
    tail = frame.sdk_tail.to_numpy() == 1
    schedule = frame.schedule_tail.to_numpy() == 1
    empty = frame.other.to_numpy() == 0
    group = dict(phase=frame.phase.iloc[0], name=name, order=frame.order.iloc[0])
    result = frame[["name", "block", "id"]].copy()
    result["elapsed_plan_ns"] = planned
    result["phase_ns"] = planned % PERIOD
    for approach in ("held_block", "forward", "warmup"):
        periods = (750,) if approach != "forward" else (50, 250, 749, 750, 751)
        for period_ms in periods:
            period = period_ms * MS
            chunks = range(8) if approach == "held_block" else [-1]
            for held in chunks:
                if held >= 0:
                    test = block == held
                    train = block != held
                elif approach == "forward":
                    train, test = block < 2, block >= 2
                else:
                    train, test = np.zeros(len(block), bool), np.ones(len(block), bool)
                need(not np.any(test & train), "training/test overlap")
                learned = warm if approach == "warmup" else starts[train & eligible & fixed]
                centers = fit(learned, period)
                case = dict(**group, method=approach, held=held, period_ms=period_ms)
                details.append(dict(**case, fit_events=len(learned), centers=len(centers),
                                    centers_ns=" ".join(map(str, centers)), bridge_width_ns=error))
                shifts = (0, 250, 375, 500) if period_ms == 750 else (0,)
                for shift in shifts:
                    gaps = distance(planned[test] - shift * MS, centers, period)
                    sdk_gaps = distance(starts[test] - shift * MS, centers, period)
                    if period_ms == 750 and not shift:
                        result.loc[test, approach + "_distance_ns"] = gaps
                    for width in ((1, 2, 4) if period_ms == 750 and not shift else (2,)):
                        hit = gaps <= width * MS
                        alt = sdk_gaps <= width * MS
                        for mask, label in ((eligible, "no_same"), (eligible & empty, "empty"),
                                            (~eligible, "same"), (np.ones(len(test), bool), "all")):
                            use = mask[test]
                            t = use & tail[test]
                            h = use & hit
                            scores.append(dict(**case, shift_ms=shift, radius_ms=width, state=label,
                                n=int(use.sum()), inside=int(h.sum()), sdk_tail=int(t.sum()),
                                sdk_inside=int((t & hit).sum()), fixed=int((use & fixed[test]).sum()),
                                fixed_inside=int((h & fixed[test]).sum()),
                                schedule_tail=int((use & schedule[test]).sum()),
                                schedule_inside=int((h & schedule[test]).sum()),
                                sdk_start_inside=int((use & alt).sum()), sdk_tail_at_start=int((t & alt).sum())))
    for key in ("held_block", "forward", "warmup"):
        col = key + "_distance_ns"
        result[col] = result[col].fillna(-1).astype("int64")
    need((result.held_block_distance_ns >= 0).all(), "incomplete assignment")
    gzip_out(result, summaries / path.name)
    print("phase check", name, "warmup events", len(warm), flush=True)


def run(root, timelines, target):
    target.mkdir()
    details, scores = [], []
    paths = sorted(timelines.glob("*-e-linux-*.csv.gz"))
    need(len(paths) == 6, "six E archives required")
    for path in paths:
        examine(root, path, details, scores, target)
    data = pd.DataFrame(scores)
    csv_out(pd.DataFrame(details), target / "centers.csv")
    csv_out(data, target / "windows.csv")
    keys = ["phase", "method", "period_ms", "shift_ms", "radius_ms", "state"]
    totals = data.groupby(keys, as_index=False)[list(data.columns[data.columns.get_loc("n"):])].sum()
    csv_out(totals, target / "periods.csv")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for key in ("root", "timelines", "target"):
        cli.add_argument(key, type=Path)
    opt = cli.parse_args()
    run(opt.root, opt.timelines, opt.target)

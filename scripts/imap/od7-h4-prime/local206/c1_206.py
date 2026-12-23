"""Replay archived §201 operations. Fixed boundaries from METHOD.md, no fixture execution."""
import csv
from itertools import groupby
from pathlib import Path
from statistics import median
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent/"local202"))
from pace202 import DOC, SECOND, episodes, input_rows, metrics, need, pct, rank, sha, table

PINS = {201: "cff8d39f19d69db4ec512f7654564a5ff70b1faf3dcbc6786a78c3e43058a3b1",
        202: "d0b3ddcff19fbe0e84f52784f9a2532919bf4eaf4b7d92378bb16dee57372522"}
SLOTS = ("all", 0, 1, 2)
CUTS = (0, 300, 1000, 3000, 5000, 10000)


def published(section, name):
    folder = DOC/f"od7-local-{section}"
    manifest = folder/"SHA256SUMS"
    need(sha(manifest) == PINS[section], "manifest drift")
    hashes = {s[66:]: s[:64] for s in manifest.read_text().splitlines()}
    need(sha(folder/name) == hashes[name], "published input drift "+name)
    return folder/name


def read(section, name):
    with published(section, name).open(encoding="utf-8") as file:
        return [r for r in csv.DictReader(file) if r.get("section", "201") == "201"]


def check_seconds(blocks):
    old = read(201, "seconds.csv")
    windows = read(202, "windows.csv")
    need(len(old) == 960 and len(windows) == 240, "seconds inventory")
    counts = {}
    for i, block in blocks.items():
        seconds = [[] for _ in range(30)]
        for idx, (_, _, done, _) in block.items():
            need(0 <= done < 30*SECOND, "unscored row")
            seconds[done//SECOND].append(idx)
        counts[i] = [len(seq) for seq in seconds]
        for j, ids in enumerate(seconds):
            offset = 30*(i-1)+j
            all_fields = dict(block=i, second=j+1, **metrics(block, ids))
            need(all(float(windows[offset][k]) == v for k, v in all_fields.items()), "§202 window")
            for h, slot in enumerate(SLOTS):
                sample = [block[idx] for idx in ids if slot == "all" or block[idx][0] == slot]
                ns = [r[1] for r in sample]
                ref = old[offset*4+h]
                check = dict(block=i, second=j+1, count=len(ns), p50_ns=median(ns), p99_ns=rank(ns),
                             sdk_p99_ns=rank(v[3] for v in sample), over2=sum(x > 2_000_000 for x in ns),
                             over5=sum(x > 5_000_000 for x in ns), over5_ns=sum(x for x in ns if x > 5_000_000))
                need(ref["slot"] == str(slot) and all(float(ref[k]) == v for k, v in check.items()),
                     "§201 second or slot")
    return counts


def segment(rows, start, end, slot):
    sample = [v for v in rows.values() if start*10**6 <= v[2] < end*10**6 and (slot == "all" or v[0] == slot)]
    need(end > start and len(sample) > 0, "empty selection")
    ns = [v[1] for v in sample]
    return dict(n=len(ns), rate=len(ns)*1000/(end-start), p99_ns=rank(ns),
                over5=sum(x > 5_000_000 for x in ns))


def contrast(pair, slow, slot, label, start, end, left, right):
    fast, late = (left, right) if slow == pair[1] else (right, left)
    return dict(pair=f"{pair[0]}-{pair[1]}", slow=slow, slot=slot, part=label, start_ms=start, end_ms=end,
                **{"left_"+k: v for k, v in left.items()}, **{"right_"+k: v for k, v in right.items()},
                slow_deficit_pct=-pct(fast["n"], late["n"]), right_p99_change_pct=pct(left["p99_ns"], right["p99_ns"]),
                same_p99_direction=late["p99_ns"] > fast["p99_ns"])


def remaining(fast, slow, removed, cutoff):
    need(len(fast) == len(slow) == 30 and 0 <= removed < 30 and min(*fast, *slow) > 0, "window sizes")
    marked = [100*b <= (100-cutoff)*a for a, b in zip(fast, slow)]
    # Truncate at the new start, then relabel even when a run crosses the boundary.
    runs = []
    for state, group in groupby(range(removed, 30), key=marked.__getitem__):
        if state:
            indices = list(group)
            runs.append((indices[0]+1, indices[-1]+1, len(indices)))
    if not removed:
        need(runs == episodes(fast, slow, cutoff), "episode method drift")
    return dict(removed_s=removed, cutoff_pct=cutoff, seconds=30-removed,
                lower_seconds=sum(slow[i] < fast[i] for i in range(removed, 30)),
                sustained_seconds=sum(n for x, y, n in runs if n >= 3),
                sustained=" ".join(f"{x}-{y}" for x, y, n in runs if n >= 3),
                short_seconds=sum(n for x, y, n in runs if n < 3))


def export(dest):
    published(201, "verification.json")
    blocks = {i: input_rows(201, i) for i in range(1, 9)}
    counts = check_seconds(blocks)
    history = read(202, "episodes.csv")
    need(len(history) == 12, "episode inventory")
    pairs, runs = [], []
    for l in (1, 3, 5, 7):
        r = l+1
        pair = (l, r)
        slow = max(pair, key=lambda x: rank(v[1] for v in blocks[x].values()))
        fast = r if slow == l else l
        for slot in SLOTS:
            full = [segment(blocks[b], 0, 30000, slot) for b in pair]
            pairs.append(contrast(pair, slow, slot, "full", 0, 30000, *full))
            for cut in CUTS[1:]:
                pre = [segment(blocks[b], 0, cut, slot) for b in pair]
                post = [segment(blocks[b], cut, 30000, slot) for b in pair]
                for i in (0, 1):
                    need(all(pre[i][k]+post[i][k] == full[i][k] for k in ("n", "over5")), "lost operation")
                pairs.append(contrast(pair, slow, slot, "start", 0, cut, *pre))
                pairs.append(contrast(pair, slow, slot, "rest", cut, 30000, *post))
        for cut in (0, 1, 3, 5, 10):
            for threshold in (5, 10, 15):
                record = dict(pair=f"{l}-{r}", slower=slow,
                              **remaining(counts[fast], counts[slow], cut, threshold))
                if cut == 0:
                    ref = next(x for x in history if x["pair"] == record["pair"]
                               and int(x["cutoff_pct"]) == threshold)
                    need(all(str(v) == ref[k] for k, v in record.items() if k in ref), "§202 episode")
                runs.append(record)
    table(dest, "c1-cuts.csv", pairs)
    table(dest, "c1-runs.csv", runs)
    summary = []
    for cut in CUTS:
        selected = [p for p in pairs if p["start_ms"] == cut and p["part"] in ("rest", "full")]
        combined = [p for p in selected if p["slot"] == "all"]
        slots = [p for p in selected if p["slot"] != "all"]
        summary.append(dict(removed_ms=cut, scored=sum(p["left_n"]+p["right_n"] for p in combined),
                            min_slow_deficit_pct=min(p["slow_deficit_pct"] for p in combined),
                            max_slow_deficit_pct=max(p["slow_deficit_pct"] for p in combined),
                            slower_slots=sum(p["slow_deficit_pct"] > 0 for p in slots),
                            higher_p99_slots=sum(p["same_p99_direction"] for p in slots),
                            higher_p99_pairs=sum(p["same_p99_direction"] for p in combined),
                            over5=sum(p["left_over5"]+p["right_over5"] for p in combined)))
    table(dest, "c1-summary.csv", summary)
    print("C1: matched 960 second/slot rows, 240 windows and 12 baseline episode rows.")


if __name__ == "__main__":
    export(Path(sys.argv[1]))
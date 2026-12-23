"""Offline temporal comparison of C1 completion bins for OD-7 §192."""
import argparse
from collections import Counter
import hashlib
from itertools import product
import json
from pathlib import Path
import re
import statistics

NSEC = 1_000_000_000
METRICS = ("total", "sdk", "before_sdk")
WIDTHS = (500_000_000, NSEC, 2*NSEC, 6*NSEC)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest(root, path):
    entries = {}
    for line in path.read_text().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  \./(.+)", line)
        require(match, "manifest syntax")
        digest, name = match.groups()
        rel = Path(name)
        require(not rel.is_absolute() and ".." not in rel.parts and name not in entries, "manifest path")
        entries[name] = digest
    files = {f.relative_to(root).as_posix(): f for f in root.rglob("*") if f.is_file()}
    require(set(entries) == set(files), "manifest inventory")
    for name in sorted(files):
        require(not files[name].is_symlink() and sha(files[name]) == entries[name], "file SHA " + name)
    return len(entries)


def p99(values):
    return sorted(values)[(len(values)*99+99)//100 - 1]


def rank(values):
    return {"p50": statistics.median(values), "p99": p99(values)}


def stats(rows):
    n = len(rows)
    require(n > 0, "missing slot")
    return {"count": n, **{key: rank([r[i+1] for r in rows]) for i, key in enumerate(METRICS)}}


def collect(phase, plan):
    m = phase["measurement"]
    ledger = m["ledger"]
    require(ledger["first_failure_id"] is None and ledger["peak_active"] == 1
            and ledger["elapsed_ns"] >= 32*NSEC and ledger["planned"] == 100000, "C1 ledger")
    attempts = ledger["attempts"]
    previous_end = 0
    rows = []
    for i, raw in enumerate(attempts):
        primary = raw["primary"]
        done, start, rep, due = (raw["done_ns"],primary["start_ns"],primary["reply_ns"],raw["scheduled_ns"])
        require(raw["id"] == i and previous_end <= due <= start <= rep <= done
                and raw["issue"] is None and primary["issue"] is None, "C1 ordering/result")
        slot = raw["owner_slot"]
        expected = plan["slots"][i]
        require(expected["id"] == i and slot in range(3) and raw["endpoint_slot"] == slot == expected["owner"]
                and slot == expected["endpoint"], "C1 owner/plan")
        previous_end = done
        if 2*NSEC <= done < 32*NSEC:
            rows.append((done - 2*NSEC, rep-due, rep-start, start-due, slot, i))
    require(rows, "empty window")
    return rows, previous_end, ledger["elapsed_ns"], len(attempts)


def top_indices(sequence):
    k = (len(sequence)*20+99)//100
    return set(sorted(range(len(sequence)), key=lambda i:(-sequence[i],i))[:k])


def coincidence(values, leader):
    n = len(values)
    hot = [top_indices([b[s] for b in values]) for s in range(3)]
    rotated = []
    for slot in range(3):
        rotated.append([sum(1 << ((i+shift)%n) for i in hot[slot]) for shift in range(n)])
    lead = rotated[leader][0]
    followers = [rotated[i] for i in range(3) if i != leader]
    hist = Counter((lead & a & b).bit_count() for a,b in product(*followers))
    common = sorted(set.intersection(*hot))
    observations = len(common)
    count = n*n
    return dict(observed=observations,bins=common,histogram=dict(sorted(hist.items())),
                mean=sum(k*v for k,v in hist.items()) / count,
                p_shift=sum(v for k,v in hist.items() if k>=observations) / count)


def analyze_bins(rows, width, leader, rotated):
    count = 30*NSEC//width
    buckets = [[[] for _ in range(3)] for _ in range(count)]
    for row in rows:
        buckets[row[0]//width][row[4]].append(row)
    bins = []
    balanced = []
    for per_slot in buckets:
        equal_count = min(map(len,per_slot))
        require(equal_count > 0, "empty slot bin")
        metric = [stats(seq) for seq in per_slot]
        for s in metric:
            s["share"] = s["count"] / sum(v["count"] for v in metric)
            s["per_second"] = s["count"] * NSEC / width
        bins.append(metric)
        # Even positions from each actual completion sequence retain its range.
        balanced.append([stats([seq[i*len(seq)//equal_count] for i in range(equal_count)])
                         for seq in per_slot])
    out = {"width_ns":width, "bins":bins,
           "balance_counts":[min(s["count"] for s in b) for b in bins]}
    if rotated:
        for component in METRICS:
            for ranks in ("p50","p99"):
                out[component + "_" + ranks] = coincidence(
                    [[s[component][ranks] for s in b] for b in bins],leader)
        out["balanced_total_p50"] = coincidence([[s["total"]["p50"] for s in b] for b in balanced],leader)
        out["balanced_sdk_p50"] = coincidence([[s["sdk"]["p50"] for s in b] for b in balanced],leader)
        indices = set(out["sdk_p50"]["bins"])
        if indices and len(indices) < count:
            out["sdk_p50_common_vs_other"] = {
                name:dict(intervals=len(group), total_get_s=statistics.median(sum(s["per_second"] for s in b) for b in group),
                          shares=[statistics.median(b[s]["share"] for b in group) for s in range(3)],
                          before_sdk_p50_ns=[statistics.median(b[s]["before_sdk"]["p50"] for b in group) for s in range(3)])
                for name,group in [("common",[b for i,b in enumerate(bins) if i in indices]),
                                   ("other",[b for i,b in enumerate(bins) if i not in indices])]}
    return out


def inspect(root, grid, label, status):
    directory = root / "c1-off"
    phase, plan = (read(directory / file) for file in ("phase.json","plan.json"))
    leader = grid["leader_slot"]
    expected = grid["members"][leader]["node_id"]
    require(phase["plan_sha256"] == sha(directory/"plan.json"), "plan hash")
    require(plan["placement"]["leader"]["node_id"] == expected and plan["placement"]["leader"]["term"] == 1
            and plan["placement"]["primary"] == [o["primary"] for o in grid["owners"]], "leader or owners")
    for edge in ("before","after","after-readback"):
        facts = read(directory/(edge+".json"))["status"]
        require(len(facts)==3 and all(r["leader"]==expected and r["term"]==1 and r["quorum"] is True
                                      for r in facts), "role snapshots")
    rows, last, elapsed, issued = collect(phase,plan)
    require((last < 32*NSEC) == (status == "close_failed"), "closing control")
    whole = [stats([r for r in rows if r[4]==s]) for s in range(3)]
    return dict(attempt=label, status=status, phase_origin_ns=phase["measurement"]["clock"]["start_mono_ns"],
                leader=leader, members_roles=["leader" if i==leader else "follower" for i in range(3)],
                scored=len(rows), issued=issued, last_completion_ns=last, elapsed_ns=elapsed,
                overall=stats(rows), by_slot=whole,
                widths=[analyze_bins(rows,width,leader,width!=6*NSEC) for width in WIDTHS])


def pooled(observations):
    total = Counter({0:1})
    observed = 0
    for data in observations:
        observed += data["observed"]
        next_total = Counter()
        for k,v in total.items():
            for shifts,count in data["histogram"].items():
                next_total[k+int(shifts)] += v*count
        total = next_total
    weight = sum(total.values())
    return dict(windows=len(observations), observed=observed, expected=sum(k*v for k,v in total.items())/weight,
                p_shift=sum(v for k,v in total.items() if k>=observed)/weight)


def aggregate(attempts):
    out = []
    for width in WIDTHS[:-1]:
        subset = [next(b for b in r["widths"] if b["width_ns"]==width) for r in attempts]
        out.append(dict(width_ns=width, **{
           key:pooled([b[key] for b in subset])
           for key in ("total_p50","total_p99","sdk_p50","sdk_p99","before_sdk_p50",
                       "balanced_total_p50","balanced_sdk_p50")}))
    return out


def analyze(p191, p190):
    attempts = []
    inputs = []
    window_sets = [("historical",[]),("repeat",[]),("supplement",[]),("previous_190",[])]
    collection = dict(window_sets)
    for position in range(1,19):
        if position == 16:
            require(not (p191/"unpacked/16").exists(),"16 unexpectedly present")
            continue
        name = f"{position:02}"
        root = p191/"unpacked"/name
        m = p191/f"attempt-{name}.sha256"
        n = manifest(root,m)
        status = ("partial_thread_coverage" if position <= 8 else "close_failed" if position == 15
                  else "supplement" if position >= 17 else "repeat_position")
        require(int((root/"exit").read_text()) == int(position==15), "process exit")
        row = inspect(root,read(root/"grid.json"),name,status)
        inputs.append({"manifest":m.name,"sha256":sha(m),"count":n})
        attempts.append(row)
        if position != 15:
            collection["historical" if position <= 8 else "supplement" if position >= 17 else "repeat"].append(row)
    old = p190/"unpacked/07"
    mo = p190/"attempt-07.sha256"
    inputs.append(dict(manifest="section-190/"+mo.name,sha256=sha(mo),count=manifest(old,mo)))
    for i in range(1,5):
        for limb in ("a","b"):
            name=f"pair-{i}-{limb}"
            collection["previous_190"].append(inspect(old/name,read(old/"grid.json"),name,"previous_190"))
    return dict(inputs=inputs, attempts=attempts, previous_190=collection["previous_190"],
                pooled={name:aggregate(group) for name,group in window_sets},
                phase_exchangeability_assumed=True, release_eligible=False)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section191",type=Path)
    cli.add_argument("section190",type=Path)
    args = cli.parse_args()
    print(json.dumps(analyze(args.section191,args.section190),allow_nan=False))


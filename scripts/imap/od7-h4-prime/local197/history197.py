"""Replay §191 scheduler observations from pinned archives without using /proc."""
import argparse
from bisect import bisect_left
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local193"))
import c1_prefix as prefix
from c1_prefix import require

NSEC = 1_000_000_000
COLUMNS = "slot tid comm cpu mask runtime_ns wait_ns turns voluntary involuntary".split()
COUNTERS = COLUMNS[5:]
AUX = ("placement.json", "threads.json", "machine.txt", "controller.pid")
REFERENCE_C = {"03", "06", "11", "14"}


def parse_tasks(snap):
    require(type(snap["begin"]) is type(snap["end"]) is int and
            0 < snap["begin"] <= snap["end"], "invalid sweep clock")
    rows = {}
    for row in snap["tasks"]:
        require(isinstance(row, list) and len(row) == len(COLUMNS), "invalid observation row")
        slot, tid, name, cpu, mask, *counters = row
        require(type(slot) is int and 0 <= slot <= 3 and type(tid) is int and tid > 0
                and isinstance(name, str) and name and type(cpu) is int and cpu >= 0
                and isinstance(mask, list) and mask == sorted(set(mask)) and mask
                and all(type(v) is int and v >= 0 for v in mask + counters), "invalid task fields")
        require(tid not in rows, "duplicate TID")
        rows[tid] = row
    return rows


def compare(first, last):
    require(first[:3] == last[:3] and first[4] == last[4], "task or affinity changed")
    deltas = [v - u for u, v in zip(first[5:], last[5:], strict=True)]
    require(all(v >= 0 for v in deltas), "counter went backwards")
    return deltas


def read_aux(index):
    path = prefix.ROOT / "section-191" / index["manifest"]
    raw = path.read_bytes()
    require(prefix.digest(raw) == index["sha256"], "aux manifest pin")
    pins = dict(line.split("  ", 1)[::-1] for line in raw.decode().splitlines())
    records = {}
    with tarfile.open(path.with_suffix(".tar.gz"), "r:gz") as archive:
        for name in AUX:
            member = archive.getmember("./" + name)
            require(member.isfile(), "aux record type")
            blob = archive.extractfile(member).read()
            require(prefix.digest(blob) == pins["./" + name], "aux archive digest")
            records[name] = blob
    return records


def group_tasks(rows):
    groups = {"client": set()}
    for slot in range(3):
        groups.update({f"slot{slot}_grid": set(), f"slot{slot}_other": set()})
    for tid, row in rows.items():
        slot = row[0]
        if slot == 3:
            label = "client"
        else:
            label = f"slot{slot}_" + ("grid" if row[2] == "hydracache-grid" else "other")
        groups[label].add(tid)
    return groups


def count_between(times, start, end):
    return bisect_left(times, end) - bisect_left(times, start)


def summarize(snapshots, done_ns):
    """Use only the interior score slice entirely bracketed by observed sweeps."""
    require(len(snapshots) >= 2, "need two observations")
    parsed = [parse_tasks(snap) for snap in snapshots]
    require(all(a["end"] <= b["begin"] for a, b in zip(snapshots, snapshots[1:])), "sweeps overlap")
    first, last = snapshots[0], snapshots[-1]
    wall = last["end"] - first["end"]
    wall_bounds = [last["begin"] - first["end"], last["end"] - first["begin"]]
    require(0 < wall_bounds[0] <= wall <= wall_bounds[1], "snapshot duration")
    require(done_ns == sorted(done_ns), "GET completion order")
    counts = [count_between(done_ns, a, b) for a,b in (
        (first["end"],last["end"]), (first["end"],last["begin"]), (first["begin"],last["end"]))]
    require(0 < counts[1] <= counts[0] <= counts[2], "GET coverage")
    maximum_scan_ns = max(s["end"]-s["begin"] for s in snapshots)
    maximum_gap_ns = max(b["end"]-a["end"] for a,b in zip(snapshots,snapshots[1:]))
    grouped = [group_tasks(t) for t in parsed]
    results = {}
    for name in grouped[0]:
        sets = [g[name] for g in grouped]
        stable, seen = set.intersection(*sets), set.union(*sets)
        complete = stable == seen and bool(stable)
        result = dict(stable_tids=len(stable), seen_tids=len(seen), same_observed_roster=complete)
        if complete:
            for a,b in zip(parsed,parsed[1:]):
                for tid in stable:
                    compare(a[tid],b[tid])
            per_task = [compare(parsed[0][tid],parsed[-1][tid]) for tid in sorted(stable)]
            deltas = [sum(v) for v in zip(*per_task)]
            running = deltas[0]
            result.update(delta=dict(zip(COUNTERS,deltas)),
                          tasks_with_increase={field:sum(row[i]>0 for row in per_task)
                                               for i,field in enumerate(COUNTERS)},
                          cpu_ms_per_second=1000*running/wall,
                          cpu_ms_per_second_bounds=[1000*running/wall_bounds[1],
                                                    1000*running/wall_bounds[0]],
                          cpu_us_per_completed_get=running/1000/counts[0],
                          cpu_us_per_completed_get_bounds=[running/1000/counts[2],
                                                          running/1000/counts[1]])
        results[name] = result
    return dict(observed_scans=len(snapshots), max_scan_ns=maximum_scan_ns,
                max_gap_ns=maximum_gap_ns, duration_ns=wall, duration_bounds_ns=wall_bounds,
                completed_gets=counts[0], completed_gets_bounds=counts[1:], groups=results)


def analyze():
    root = prefix.ROOT
    timeline_path = root / "section-192/c1/timeline-01.json"
    timeline_bytes = timeline_path.read_bytes()
    require(prefix.digest(timeline_bytes) == prefix.TIMELINE, "timeline pin")
    timeline = json.loads(timeline_bytes)
    refs = {r["manifest"]:r for r in timeline["inputs"]}
    results = {}
    for ref in timeline["attempts"]:
        n = ref["attempt"]
        require(n not in results, "duplicate attempt")
        pin = refs[f"attempt-{n}.sha256"]
        evidence = prefix.read_attempt(pin)
        receipt = prefix.inspect(evidence, ref)
        aux = read_aux(pin)
        placement = json.loads(aux["placement.json"])
        snapshots = json.loads(aux["threads.json"])
        boot = aux["machine.txt"].decode().splitlines()[1].split()[0]
        phase = json.loads(evidence["c1-off/phase.json"])
        grid = json.loads(evidence["grid.json"])
        leader = grid["leader_slot"]
        mode = placement["variant"]
        require(placement["columns"] == COLUMNS and placement["leader"] == leader
                and placement["pids"] == [m["pid"] for m in grid["members"]]
                + [int(aux["controller.pid"])], "archive task ownership")
        require(len(set(placement["pids"])) == 4 and len(boot) == 64, "archive identity")
        require(phase["profile"]["run_id"] == grid["registration_sha256"], "archive registration")
        origin = phase["measurement"]["clock"]["start_mono_ns"]
        score_begin, score_end = origin+2*NSEC, origin+32*NSEC
        inside = [s for s in snapshots if score_begin <= s["begin"] <= s["end"] < score_end]
        r = dict(variant=mode, leader_slot=leader, sched_schedstats=placement["schedstats"],
                 plan_sha256=receipt["plan_sha256"], boot_sha256=boot,
                 registration_sha256=grid["registration_sha256"], closed=receipt["closed"],
                 snapshot_count=len(snapshots), score_origin_ns=origin,
                 before_scan_ns=(snapshots[0]["begin"]-origin if snapshots else None),
                 final_scan_minus_score_end_ns=(snapshots[-1]["end"]-score_end if snapshots else None),
                 interior_scans=len(inside), comparison="no comparable C interior")
        if not receipt["closed"]:
            r.update(comparison="early close control", short_ns=receipt["short_ns"])
        elif mode == "C":
            require(n in REFERENCE_C and leader == 2 and placement["pin"] is True, "C configuration")
            require(all(row[4] == [row[0]+2] for s in inside for row in s["tasks"]
                        if row[0] < 3 and row[2] == "hydracache-grid"), "C affinity")
            done = [origin+r["done_ns"] for r in phase["measurement"]["ledger"]["attempts"]
                    if 2*NSEC <= r["done_ns"] < 32*NSEC]
            require(len(done) == ref["scored"], "scored count")
            report = summarize(inside, done)
            r.update(interior_first_minus_score_begin_ns=inside[0]["begin"]-score_begin,
                     interior_last_minus_score_end_ns=inside[-1]["end"]-score_end,
                     comparison="descriptive score interior" if n in {"11","14"}
                     else "partial thread coverage control", interior=report)
        results[n] = r
    require(set(results) == {f"{i:02}" for i in range(1,19) if i!=16}, "attempt set")
    require({n for n, r in results.items() if r["variant"] == "C"} == REFERENCE_C, "C cohort")
    return dict(section=197, scope="archived Linux observations", release_eligible=False,
                new_run_admitted=False, timeline_sha256=prefix.TIMELINE,
                units=dict(runtime_ns="observed CPU time in ns",
                           wait_ns="reported runnable wait in ns", turns="timeslices",
                           voluntary="voluntary context switches",
                           involuntary="nonvoluntary context switches"),
                limitations=[
                    "Task rows lack start_ticks and per-read timestamps.",
                    "Listed sweep bounds are not hardware counter precision.",
                    "The interior slice excludes score edges, warmup and drain.",
                    "CPU per GET uses all GETs in the same nominal slice and includes background work.",
                    "The historical boot and observer differ from the current environment.",
                    "No archive can establish current schedstat sensitivity or locate an individual stall."],
                attempts=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    result = analyze()
    with args.out.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result, out, indent=2)
        out.write("\n")


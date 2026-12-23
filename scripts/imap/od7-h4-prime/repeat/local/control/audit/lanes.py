"""Replay dispatch occupancy in the last T12 block at two coordinator cutoffs."""
import argparse
from bisect import bisect_right
from collections import Counter
import json
from pathlib import Path
import tarfile

from queue_bound import DISPATCH, POLL, intervals, offset_bounds, reconcile, check


DONE = "hc2_dispatch_done"


def spans(rows, slot):
    keys = intervals(rows, slot)
    finish = {}
    for row in rows:
        if row["event"] != DONE:
            continue
        key = tuple(map(int,row["fields"][:2]))
        t = row["server_mono_ns"]
        check(row["slot"] == slot and key in keys and key not in finish and
              keys[key][0] <= t <= keys[key][1], "invalid dispatch_done")
        finish[key] = t
    check(keys.keys() == finish.keys(), "missing dispatch_done")
    return [(g, start, finish[g,c]) for (g,c),(start,_) in sorted(keys.items())]


def merge(intervals):
    union = []
    for a,b in sorted(intervals):
        if b <= a:
            continue
        if union and a <= union[-1][1]:
            union[-1][1] = max(union[-1][1], b)
        else:
            union.append([a,b])
    return union


def overlap(intervals):
    active = peak = pairs = 0
    events = [(t,d) for _,a,b in intervals if a<b for t,d in ((a,1),(b,-1))]
    for _,direction in sorted(events):
        if direction == 1:
            pairs += active
        active += direction
        peak = max(peak,active)
    check(active == 0, "dispatch interval accounting")
    return dict(concurrent_peak=peak, overlapping_pairs=pairs)


def window(intervals, begin, end):
    selected = [(g,max(a,begin),min(b,end)) for g,a,b in intervals if a < end and b > begin]
    union = merge([(a,b) for _,a,b in selected])
    total = sum(b-a for _,a,b in selected)
    busy = sum(b-a for a,b in union)
    gaps = [b[0]-a[1] for a,b in zip(union,union[1:])]
    if union:
        gaps.extend((union[0][0]-begin,end-union[-1][1]))
    else:
        gaps.append(end-begin)
    completed = sum(begin < b <= end for _,a,b in intervals)
    started = sum(begin < a <= end for _,a,b in intervals)
    return dict(started=started,completed=completed, busy_union_ns=busy,
                duration_sum_ns=total,longest_idle_ns=max(gaps),
                idle_ns=end-begin-busy,**overlap(selected))


def envelope(intervals, begin, end, lower, upper):
    check(begin < end and lower <= upper, "invalid observation window")
    roots = {lower,upper}
    for _,a,b in intervals:
        for edge in (begin,end):
            for point in (a-edge,b-edge):
                roots.update(x for x in (point-1,point,point+1) if lower <= x <= upper)
    # Sums/union and longest gap are piecewise linear. Counts and overlap
    # only change at a boundary. Longest gap needs one additional minimum
    # candidate where the growing leading gap meets the shrinking trailing gap.
    union = merge([(a,b) for _,a,b in intervals])
    breakpoints = sorted(roots)
    for left,right in zip(breakpoints,breakpoints[1:]):
        if right-left <= 1:
            continue
        mid = (right+left)//2
        clipped = [(max(a,begin+mid),min(b,end+mid))
                   for a,b in union if a < end+mid and b > begin+mid]
        if clipped:
            a = next(a for a,b in union if a < end+mid and b > begin+mid)
            b = next(b for a,b in reversed(union) if a < end+mid and b > begin+mid)
            half = (a+b-begin-end)//2
            roots.update(x for x in (half,half+1) if left < x < right)
    accum = {}
    for shift in sorted(roots):
        for name,value in window(intervals,begin+shift,end+shift).items():
            low,high = accum.get(name,(value,value))
            accum[name] = [min(low,value), max(high,value)]
    accum["window_ns"] = end-begin
    return accum


def report(path):
    reference = reconcile(path)
    with tarfile.open(path,"r:gz") as pkg:
        read = lambda name:json.load(pkg.extractfile(name))
        block = read("evidence/block-006.json")
        run = read("evidence/run.json")
        schedule = read("evidence/plan.json")["slots"]
    native = block["measurement"]
    terminal = next(x for x in native["releases"] if x["id"] == reference["first_refused_id"])
    both = {"ticket_received":terminal["ticket_receive_ns"],"operation_released":native["phase"]["attempts"][-1]["released_ns"]}
    check(both == dict(ticket_received=2326520762,operation_released=2326521167)
          and native["phase"]["attempts"][-1]["id"] == reference["first_refused_id"],"wrong two cutoffs")
    reaps = {row["id"]: row for row in native["reaps"]}
    releases = {row["id"]: row for row in native["releases"]}
    end = max(row["reaped_ns"] for row in reaps.values())
    native_rate = run["rate"]
    results = []
    for slot in range(3):
        ops = [op for op in native["phase"]["attempts"] if op["issue"] is None and op["owner_slot"] == slot]
        client = [(op["primary"]["start_ns"],op["primary"]["reply_ns"]) for op in ops]
        rows = [r for r in block["server_marks"]["rows"] if r["slot"]==slot]
        handler = list(intervals(rows,slot).values())
        calls = spans(rows,slot)
        registered_count = sum(r["endpoint"] == slot for r in schedule[:12288])
        lane_ids = sorted({g for g,_,_ in calls})
        assigned = {}
        for edge,cutoff in both.items():
            condition = offset_bounds(client,handler,cutoff)
            lo,hi = condition["offset_server_minus_client_ns"]
            pending = sum(releases[op["id"]]["sequence"] < terminal["sequence"] < reaps[op["id"]]["sequence"]
                          and op["primary"]["start_ns"] <= cutoff < op["primary"]["reply_ns"] for op in ops)
            groups = {"issued":[0,cutoff],"final_500ms":[cutoff-500_000_000,cutoff],"drain":[cutoff,end]}
            metrics = {name:envelope(calls,*value,lo,hi) for name,value in groups.items()}
            for name,(a,b) in groups.items():
                admitted = sum(a < op["permit_ns"] <= b for op in ops)
                replies = sum(a < op["primary"]["reply_ns"] <= b for op in ops)
                metrics[name].update(client_admitted=admitted,client_replied=replies,
                                     client_admitted_per_second=admitted*1e9/(b-a),
                                     dispatch_busy_percent=[100*t/(b-a) for t in metrics[name]["busy_union_ns"]])
            assigned[edge] = dict(cutoff_ns=cutoff, sdk_waiting=pending, condition=condition,
                outside_dispatch_to_poll_min=pending-condition["dispatch_to_poll"][1],
                time_slices=metrics,
                completed_before_stop_per_second=[n*1e9/cutoff for n in metrics["issued"]["completed"]],
                completed_final_500ms_per_second=[2*n for n in metrics["final_500ms"]["completed"]],
                completed_drain_per_second=[n*1e9/(end-cutoff) for n in metrics["drain"]["completed"]])
        per_generation = []
        for g in lane_ids:
            lane = [r for r in calls if r[0] == g]
            per_generation.append(dict(generation=g,calls=len(lane),**overlap(lane),
                                       duration_sum_ns=sum(b-a for _,a,b in lane)))
        work = sum(b-a for _,a,b in calls)
        spent = len(calls)/max(1,work)*1e9
        results.append(dict(slot=slot,successful=len(calls),generations=per_generation,**overlap(calls),
                            duration_sum_ns=work,registered_offered_per_second=native_rate*registered_count/12288,
                            serial_service_time_rate_per_second=spent,cutoffs=assigned))
    return dict(scope="local_loopback",qualification=False,input_sha256=reference["archive_sha256"],
                first_refused_id=reference["first_refused_id"],drain_end_ns=end,slots=results,
                clock_model="Common monotonic clock rate and complete per-slot bijection without assigning pairs.",
                dispatch_span="Server timestamps from hc2_dispatch to hc2_dispatch_done, within each slot.",
                caution="Serial rate assumes the observed mean dispatch duration persists and omits work outside the span. It cannot establish saturation or transport capacity by itself.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive",type=Path)
    cli.add_argument("--out",type=Path,required=True)
    args = cli.parse_args()
    result = report(args.archive)
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(result,file,indent=2,sort_keys=True,ensure_ascii=False)
        file.write("\n")
    for slot in result["slots"]:
        print(slot["slot"],slot["generations"],slot["registered_offered_per_second"],
              slot["serial_service_time_rate_per_second"],slot["cutoffs"]["ticket_received"]["time_slices"])

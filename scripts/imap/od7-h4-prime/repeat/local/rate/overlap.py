"""Within-slot overlap measured on the client clock, separate from the admission tests."""
from collections import defaultdict
from itertools import groupby

from profiles import check


def annotate(rows):
    by_slot = defaultdict(list)
    for row in rows:
        by_slot[row["block"],row["slot"]].append(row)
    for calls in by_slot.values():
        last = 0
        by_start = lambda x:x["sdk_start_ns"]
        for start, bundle in groupby(sorted(calls,key=by_start), by_start):
            tied = list(bundle)
            for x in tied:
                end = x["sdk_reply_ns"]
                overlap = max(0, min(end,last)-start)
                check(end > start and (overlap>0) == (x["older_unanswered"]>0), "outstanding census")
                check(len(tied)-1 == x["coincident_starts"], "start ties")
                x.update(overlap_ns=overlap, remaining_ns=end-start-overlap,
                         earlier_outlasted=last>end, earlier_last_ns=last if last>start else None)
                check(x["pre_sdk_ns"]+overlap+x["remaining_ns"] == x["reply_from_schedule"], "GET split")
            last = max(last,max(x["sdk_reply_ns"] for x in tied))


def value(rows, prop):
    if not rows:
        return None
    return sorted(x[prop] for x in rows)[(99*len(rows)-1)//100]


def describe(rows):
    if not rows:
        return dict(n=0)
    ordered = sorted(rows,key=lambda x:(x["reply_from_schedule"],x["block"],x["id"]))
    rank = (99*len(rows)-1)//100
    tail = ordered[rank+1:]
    selected = ordered[rank]
    empty = [x for x in rows if x["older_unanswered"] == x["coincident_starts"] == 0]
    growing = [x for x in rows if x["older_unanswered"] and (x["slice_slot_surplus"] or 0)>0]
    return dict(n=len(rows), rank=selected, empty_count=len(empty), growing_count=len(growing),
                empty_p99_ns=value(empty,"reply_from_schedule"), growing_p99_ns=value(growing,"reply_from_schedule"),
                older_count=sum(x["older_unanswered"]>0 for x in rows),
                pre_p99_ns=value(rows,"pre_sdk_ns"), sdk_p99_ns=value(rows,"reply_from_sdk"),
                producer_p99_ns=value(rows,"producer_lag_ns"), tail=len(tail),
                earlier=sum(x["older_unanswered"]>0 for x in tail),
                ties=sum(x["coincident_starts"]>0 for x in tail),
                earlier_outlasted=sum(x["earlier_outlasted"] for x in tail),
                pre_dominant=sum(2*x["pre_sdk_ns"]>x["reply_from_schedule"] for x in tail),
                sdk_dominant=sum(2*x["reply_from_sdk"]>x["reply_from_schedule"] for x in tail),
                overlap_dominant=sum(2*x["overlap_ns"]>x["reply_from_schedule"] for x in tail),
                residual_dominant=sum(2*x["remaining_ns"]>x["reply_from_schedule"] for x in tail),
                by_slot=[sum(x["slot"]==i for x in tail) for i in range(3)])


def summarize(result):
    arms = {"A":[], "B":[]}
    blocks = []
    for b in result["blocks"]:
        p = b["measurement"]
        if not p:
            continue
        rows = p["observations"]
        annotate(rows)
        arms[b["arm"]].extend(rows)
        line = dict(block=b["index"],arm=b["arm"],complete=p["native_passed"],peak=p["peak_joinset"],
                    descriptive=describe(rows))
        if rows:
            check(line["descriptive"]["rank"]["reply_from_schedule"] ==
                  p["summary"]["all"]["reply_from_schedule"]["p99"]["reply_from_schedule"], "flow p99 mismatch")
        blocks.append(line)
    out = dict(tag=result["tag"],rate_percent=result["rate_percent"],blocks=blocks)
    if result["complete"]:
        out["arms"] = {arm:describe(group) for arm,group in arms.items()}
    return out


def paired(first, second, comparison):
    result = []
    for entry in comparison["blocks"]:
        i = entry["index"]
        prefix = entry["id_prefix"]
        if not prefix:
            continue
        n = prefix["count"]
        common_time = entry["time"]
        group = dict(block=i,arm=entry["arm"],n=n,
                     end_ns=common_time["end_ns"] if common_time else None)
        for label, series in (("full",first),("half",second)):
            b = series["blocks"][i]["measurement"]
            rows = b["observations"][:n]
            check([x["id"] for x in rows]==list(range(n)), "noncontiguous prefix")
            p = describe(rows)
            check(p["rank"]["reply_from_schedule"] ==
                  prefix[label]["schedule_p99"]["all"]["reply_from_schedule"]["p99"]["reply_from_schedule"],
                  "matched p99 mismatch")
            group[label] = dict(issue_end_ns=b["issue_end_ns"], full_window=b["native_passed"],
                                p99_ns=p["rank"]["reply_from_schedule"], earlier=p["rank"]["older_unanswered"],
                                pre_ns=p["rank"]["pre_sdk_ns"], overlap_ns=p["rank"]["overlap_ns"],
                                remainder_ns=p["rank"]["remaining_ns"], tail=p["tail"],
                                overlap_dominant=p["overlap_dominant"], empty_p99_ns=p["empty_p99_ns"],
                                older_count=p["older_count"])
            if common_time:
                slots = common_time[label]
                for r in slots:
                    check(r["pending_end"]-r["pending_start"] == r["starts"]-r["replies"], "slot balance")
                group[label]["slots"] = slots
                # A peak at one instant across slots cannot be obtained by summing independent maxima.
                group[label]["max_single_slot"] = max(x["peak_pending"] for x in slots)
                group[label]["max_half_second_deficit"] = max(sum(s["starts"]-s["replies"] for s in x[label])
                                                              for x in common_time["intervals"])
        result.append(group)
    return dict(full=first["tag"],half=second["tag"],full_pair=bool(first["complete"] and second["complete"]),
                blocks=result)

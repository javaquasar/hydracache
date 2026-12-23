"""Descriptive within-round comparisons on two distinct cuts: ID prefixes and clock horizons."""
from statistics import median

import lanes
from design import check

STEP = 500_000_000


def compact(data):
    if isinstance(data, dict):
        return {key:compact(value) for key,value in data.items() if key != "witnesses"}
    if isinstance(data, list):
        return [compact(x) for x in data]
    return data


def complete_windows(phase):
    return [w for w in phase["intervals"] if w["end_ns"]-w["begin_ns"]==STEP and w["end_ns"]<=7_000_000_000]


def pressure(slices):
    # A rise at a single slot and the largest aggregate rise can be in different windows.
    if not slices:
        return None
    line = [r["all"] for r in slices]
    return dict(peak=max(w["peak_pending"] for w in line),
                peak_slot=max(x["peak_pending"] for w in slices for x in w["slots"]),
                peak_lane=max(x["peak_pending"] for w in slices for x in w["lanes"]),
                starts=sum(w["starts"] for w in line), replies=sum(w["replies"] for w in line),
                end=line[-1]["pending_end"], sum_pending=sum(w["pending_end"] for w in line),
                age_ns=max(w["max_pending_age_ns"] or 0 for w in line),
                rise=max(w["surplus"] for w in line), fall=min(w["surplus"] for w in line),
                all_slots=sum(w["all_slots_deficit"] for w in slices),
                all_lanes=sum(w["all_lanes_deficit"] for w in slices),
                recovery=sum(w["surplus"]<0 and w["starts"]>0 for w in line))


def match(left, right):
    case, first = left
    other, second = right
    check((case["width"],other["width"])==(1,2) and first["order"]==second["order"], "wrong pair")
    comparisons = []
    for a,b in zip(first["blocks"],second["blocks"]):
        i=a["index"]
        check(i==b["index"] and a["arm"]==b["arm"], "block order")
        if not a["measurement"] or not b["measurement"]:
            continue
        pa,pb=a["measurement"],b["measurement"]
        n=min(pa["successes"],pb["successes"])
        if not n:
            continue
        ra,rb=pa["observations"],pb["observations"]
        check(all((x["id"],x["slot"],x["scheduled_ns"]) == (y["id"],y["slot"],y["scheduled_ns"])
                  for x,y in zip(ra[:n],rb[:n],strict=True)), "schedule drift")
        aw,bw=complete_windows(case["phases"][i]),complete_windows(other["phases"][i])
        count=min(len(aw),len(bw))
        matched=[]
        for j,(aa,bb) in enumerate(zip(aw[:count],bw[:count],strict=True)):
            check(aa["begin_ns"]==bb["begin_ns"]==j*STEP, "time axis")
            for slot in range(3):
                x,y=aa["slots"][slot],bb["slots"][slot]
                check(x["slot"]==y["slot"]==slot, "slot identity")
                def values(t):
                    return [t[k] for k in ("pending_start","starts","replies","pending_end")]
                matched.append(dict(edge=j,slot=slot,one=values(x),two=values(y)))
        item=dict(block=i,arm=a["arm"],n=n,slices=count,complete=bool(pa["native_passed"] and pb["native_passed"]),
                  intervals=matched)
        for width,name,rows,series in ((1,"one",ra,aw),(2,"two",rb,bw)):
            prefix=lanes.describe(rows[:n],width,0,check_slot_census=False)
            witness=prefix["all"]["p99"]["reply_from_schedule"]
            last_start=max(z["sdk_start_ns"] for z in rows[:n])
            item[name]=dict(rank=witness, p99_ns=witness["reply_from_schedule"],
                            sdk_p99_ns=prefix["all"]["p99"]["reply_from_sdk"]["reply_from_sdk"],
                            slot_p99_ns=[g["p99"]["reply_from_schedule"]["reply_from_schedule"] if g["n"] else None
                                         for g in prefix["slots"]],
                            tail=compact(prefix["all"]["tail"]), flow=pressure(series[:count]),
                            outside_starts_before_last=sum(r["sdk_start_ns"]<last_start
                                                           for r in rows[n:]))
        comparisons.append(item)
    return dict(one=first["tag"],two=second["tag"],complete=bool(first["complete"] and second["complete"]),
                blocks=comparisons)


def completions(blocks, cut, slot=None):
    rows = [r for b in blocks for r in b["intervals"] if (slot is None or r["slot"]==slot)
            and min(r["one"][0],r["two"][0])>=cut]
    result=dict(n=len(rows),more_at_two=sum(r["two"][2]>r["one"][2] for r in rows),
                fewer_at_two=sum(r["two"][2]<r["one"][2] for r in rows))
    for k in ("one","two"):
        started,entered,replied,ended=[sum(r[k][i] for r in rows) for i in range(4)]
        check(started+entered-replied==ended, "queue conservation")
        result[k]=dict(pending_start_sum=started,starts=entered,replies=replied,pending_end_sum=ended,
                       replies_per_slot_second=round(2*replied/len(rows),6) if rows else None)
    return result


def compare(series):
    a,b=zip(*series)
    return dict(n=len(a),one=median(a),two=median(b),lower_at_two=sum(y<x for x,y in series),
                higher_at_two=sum(y>x for x,y in series),equal=sum(y==x for x,y in series))


def summarize(blocks):
    if not blocks:
        return dict(n=0)
    out=dict(n=len(blocks),ids=sum(b["n"] for b in blocks),slices=sum(b["slices"] for b in blocks))
    for prop in ("p99_ns","sdk_p99_ns"):
        out[prop]=compare([(b["one"][prop],b["two"][prop]) for b in blocks])
    out["slot_p99"]=[]
    for slot in range(3):
        pairs=[(b["one"]["slot_p99_ns"][slot],b["two"]["slot_p99_ns"][slot]) for b in blocks]
        active=[p for p in pairs if None not in p]
        out["slot_p99"].append(compare(active) if active else None)
    timed=[b for b in blocks if b["slices"]]
    if timed:
        for prop in ("peak","peak_slot","peak_lane","age_ns","rise","sum_pending","end"):
            out[prop]=compare([(b["one"]["flow"][prop],b["two"]["flow"][prop]) for b in timed])
    out["deficits"]={k:{field:sum(b[k]["flow"][field] for b in timed)
                       for field in ("all_slots","all_lanes","recovery","sum_pending")} for k in ("one","two")}
    out["service"]={str(cut):dict(all=completions(blocks,cut),
                                slots=[completions(blocks,cut,n) for n in range(3)]) for cut in (0,1,8)}
    return out


def summary(rounds):
    blocks=[b for r in rounds for b in r["blocks"]]
    return dict(common=summarize(blocks),
                full_blocks=summarize([b for b in blocks if b["complete"]]),
                whole_rounds=summarize([b for r in rounds if r["complete"] for b in r["blocks"]]),
                by_round=[summarize(r["blocks"]) for r in rounds])

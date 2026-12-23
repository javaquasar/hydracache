"""Evaluate role-by-role progress on the native relative phase clock."""

from bisect import bisect_right
from inputs import need, ROLES
from busy_intervals.gaps import Timeline
from busy_intervals.flow import HALF, NS, evaluate

PREFIXES = (250_000_000, 500_000_000, 900_000_000)
EDGE_FIELDS = ("admit", "worker", "start", "reply", "done", "reap")
REMAINING = ("before_worker", "before_sdk", "waiting_sdk", "before_done", "before_reap")


def rate(numerator, ns):
    return round(numerator * NS / ns, 6) if ns else None


class Slot:
    def __init__(self, calls):
        self.edges = {name: sorted(getattr(c,name) for c in calls) for name in EDGE_FIELDS}
        self.sdk = Timeline([(c.ident,c.start,c.reply) for c in calls])

    def evaluate(self,a,b):
        left = [bisect_right(self.edges[f],a) if a else 0 for f in EDGE_FIELDS]
        right = [bisect_right(self.edges[f],b) for f in EDGE_FIELDS]
        count = dict(zip(EDGE_FIELDS,(r-l for l,r in zip(left,right))))
        groups = {f+"_left":left[i]-left[i+1] for i,f in enumerate(REMAINING)}
        groups.update({f+"_right":right[i]-right[i+1] for i,f in enumerate(REMAINING)})
        value = evaluate(self.sdk.window(a,b),b-a)
        need(count["start"]==value["starts"] and count["reply"]==value["replies"] and
             groups["waiting_sdk_left"]==value["pending_L"] and
             groups["waiting_sdk_right"]==value["pending_R"] and min(groups.values())>=0,
             "SDK/permit ownership reconciliation")
        maxgap = value["top5"][0] if value["top5"] else {}
        return dict(**{n+"_count": v for n,v in count.items()}, **groups,
                    pending_left=left[0]-left[-1], pending_right=right[0]-right[-1],
                    busy_ns=value["busy_ns"], busy_multi_ns=value["multi_ns"],
                    busy_area_ns=value["area_ns"], peak_sdk=value["peak"],
                    longest_gap_ns=value["top1_ns"], longest_gap_left_ns=maxgap.get("left_ns"),
                    longest_gap_right_ns=maxgap.get("right_ns"),
                    longest_gap_left_censored=maxgap.get("left_censored"),
                    longest_gap_right_censored=maxgap.get("right_censored"),
                    adjusted_busy_ns=value["adjusted_busy_ns"],
                    admission_hz=rate(count["admit"],b-a), start_hz=rate(count["start"],b-a),
                    reply_hz=rate(count["reply"],b-a), busy_reply_hz=rate(count["reply"],value["busy_ns"]),
                    gap_removed_upper_hz=rate(count["reply"],value["adjusted_busy_ns"]),
                    growth_sdk=value["growth"], raw_deficit=value["raw_deficit"],
                    gap_resistant=value["robust1"], classification=value["mode"])


def grids(end,elapsed):
    """Overlapping descriptive prefixes, two issue grids, a single drain interval."""
    for p in PREFIXES:
        if p <= end:
            yield f"prefix_{p//1_000_000}ms",0,p,True
    for name, shift in (("regular",0),("shifted",HALF//2)):
        if name == "shifted":
            # 250 ms alignment prefix lives in prefix_250ms and is excluded here.
            if end <= shift:
                continue
        for a in range(shift,end,HALF):
            b = min(a+HALF,end)
            yield name,a,b,b-a==HALF
    if elapsed > end:
        yield "drain",end,elapsed,True


def episodes(windows, mode, condition, minimum=2):
    """Adjacent complete windows only, without bridging short tails or holes."""
    current=[]

    def outcome(seq):
        a,b = seq[0],seq[-1]
        return dict(grid=mode, criterion=condition, begin_ns=a["begin_ns"],end_ns=b["end_ns"],
                    duration_ns=b["end_ns"]-a["begin_ns"], windows=len(seq),
                    starts=sum(x["start_count"] for x in seq), replies=sum(x["reply_count"] for x in seq),
                    growth_sdk=sum(x["growth_sdk"] for x in seq))

    for v in [w for w in windows if w["grid"]==mode]+[None]:
        match = v is not None and v["complete_window"] and (
            v["growth_sdk"]>0 if condition=="positive_sdk_growth" else v["gap_resistant"])
        if match and (not current or current[-1]["end_ns"]==v["begin_ns"]):
            current.append(v)
        else:
            if len(current)>=minimum:
                yield outcome(current)
            current = [v] if match else []


def reconstruct(calls, phase, case, block, unit, end, elapsed, fail, observation):
    by_slot = [[c for c in calls if c.slot==s] for s in range(3)]
    result, windows, growth = [],[],[]
    edges=list(grids(end,elapsed))
    for index,name in enumerate(ROLES):
        base=dict(tag=case["tag"], section=case["section"], profile=case["profile"], block=block["index"],
                  arm=block["arm"], observation=observation, phase=phase, slot=index, role=name,
                  phase_complete=bool(unit["passed"]), issue_end_ns=end, elapsed_ns=elapsed)
        slot = Slot(by_slot[index])
        issued, whole = slot.evaluate(0,end),slot.evaluate(0,elapsed)
        kept = []
        for grid,a,b,complete in edges:
            kept.append(dict(**base, grid=grid,begin_ns=a,end_ns=b,duration_ns=b-a,complete_window=complete,
                             **slot.evaluate(a,b)))
        windows.extend(kept)
        for grid in ("regular","shifted"):
            for name in ("positive_sdk_growth","gap_resistant"):
                growth.extend(dict(**base, **x) for x in episodes(kept,grid,name))
        regular=[x for x in kept if x["grid"]=="regular"]
        drains=[x for x in kept if x["grid"]=="drain"]
        need(all(sum(x[n] for x in regular)==issued[n] for n in
                 ("admit_count","start_count","reply_count","reap_count","busy_ns","busy_area_ns")) and
             all(sum(x[n] for x in regular+drains)==whole[n] for n in
                 ("admit_count","start_count","reply_count","reap_count","busy_ns","busy_area_ns")) and
             all(whole[n]==len(by_slot[index]) for n in ("admit_count","start_count","reply_count","reap_count")) and
             whole["pending_right"]==0, "missing or double counted operations / exposure")
        result.append(dict(**base, refusal_id=fail, attempts_accepted_phase=len(calls),
                           peak_all_slots=unit["phase"]["peak_active"],
                           planned_all_slots=unit["phase"]["planned"],
                           sdk_starts_draining=whole["start_count"]-issued["start_count"],
                           sdk_replies_draining=whole["reply_count"]-issued["reply_count"],
                           sdk_drain_share=(round(1-issued["reply_count"]/whole["reply_count"],9)
                                            if whole["reply_count"] else None),
                           active_at_end_issue=issued["pending_right"], **issued))
    return result,windows,growth


def limits(values, name):
    sample=[x[name] for x in values if x[name] is not None]
    return (min(sample),max(sample)) if sample else (None,None)


def summarize(mode, phase, grid, slot, windows, growth, positions, excluded=None):
    rows=[r for r in windows if r["grid"]==grid and r["complete_window"] and r["tag"]!=excluded]
    busy=[r for r in rows if r["waiting_sdk_left"]>0]
    backlogged=[r for r in busy if r["busy_ns"]==r["duration_ns"]]
    relevant=[r for r in growth if r["grid"]==grid and r["tag"]!=excluded]
    markers=[r for r in relevant if r["criterion"]=="gap_resistant"]
    observed_blocks={(r["tag"],r["block"]) for r in rows}
    certified_blocks={(r["tag"],r["block"]) for r in markers}
    growth_blocks={(r["tag"],r["block"]) for r in relevant if r["criterion"]=="positive_sdk_growth"}
    registered=[r for r in positions if r["tag"]!=excluded]
    seen={r["tag"] for r in rows}
    observed_phases={r["tag"] for r in windows if r["tag"]!=excluded}
    left=min((r["duration_ns"] for r in rows),default=None)
    right=max((r["duration_ns"] for r in rows),default=None)
    values=dict(profile=mode,phase=phase,grid=grid,slot=slot,role=ROLES[slot],
                eligible_positions=len(registered), phase_positions=len(observed_phases), positions_sampled=len(seen),
                blocks_sampled=len(observed_blocks), complete_blocks_sampled=len({(r["tag"],r["block"]) for r in rows
                                                                               if r["phase_complete"]}),
                windows=len(rows), initial_sdk_backlog_windows=len(busy), continuous_sdk_backlog_windows=len(backlogged),
                relative_duration_min_ns=left,relative_duration_max_ns=right,
                gap_resistant_windows=sum(r["gap_resistant"] for r in rows),
                growth_with_initial_backlog=sum(r["growth_sdk"]>0 for r in busy),
                gap_resistant_with_initial_backlog=sum(r["gap_resistant"] for r in busy),
                sustained_deficit_episodes=len(markers), sustained_deficit_blocks=len(certified_blocks),
                sustained_deficit_positions=len({tag for tag,_ in certified_blocks}),
                consecutive_growth_blocks=len(growth_blocks),
                max_deficit_duration_ns=max((x["duration_ns"] for x in markers),default=None),
                max_growth_duration_ns=max((x["duration_ns"] for x in relevant if
                                           x["criterion"]=="positive_sdk_growth"),default=None))
    for label, selection, key in (("arrival",rows,"start_hz"),("completion",rows,"reply_hz"),
                                   ("initial_backlog_completion",busy,"reply_hz"),
                                   ("continuous_backlog_completion",backlogged,"reply_hz"),
                                   ("worst_gap_removed_upper",[r for r in busy if
                                                                r["adjusted_busy_ns"]*2>=r["duration_ns"]],
                                    "gap_removed_upper_hz")):
        values[label+"_min_hz"],values[label+"_max_hz"]=limits(selection,key)
    return values


def summaries(positions, windows, growth, case_rows):
    """Profile summaries and sensitivity to exclusion of each reached position."""
    modes=sorted({x["profile"] for x in positions})
    profiles, exclusions = [],[]
    for mode in modes:
        for phase in ("warmup","measurement"):
            # Readiness refusals are retained in the cohort count.
            cases=[r for r in case_rows if r["profile"]==mode]
            for slot in range(3):
                subset=[r for r in windows if (r["profile"],r["phase"],r["slot"])==(mode,phase,slot)]
                runs=[r for r in growth if (r["profile"],r["phase"],r["slot"])==(mode,phase,slot)]
                for grid in ("prefix_250ms","prefix_500ms","prefix_900ms","regular","shifted","drain"):
                    value=summarize(mode,phase,grid,slot,subset,runs,cases)
                    profiles.append(value)
                    for case in cases:
                        if case["status"]=="unissued":
                            continue
                        tag=case["tag"]
                        adjusted=summarize(mode,phase,grid,slot,subset,runs,cases,excluded=tag)
                        state=("comparable" if adjusted["positions_sampled"] and
                               value["positions_sampled"]>=2 else "insufficient_positions")
                        exclusions.append(dict(excluded_tag=tag, status=state, **adjusted))
    return profiles,exclusions

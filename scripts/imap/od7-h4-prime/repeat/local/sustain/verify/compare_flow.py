"""Cross-check every comparable value in the primary role-by-role analysis."""
from collections import defaultdict
import argparse
import csv
import json
from pathlib import Path
from itertools import groupby

from metrics import require

CASE = ("tag", "block", "phase", "slot")
COMMON = ("tag","profile","block","phase","arm","slot")
MODE = ("profile","phase","grid","slot")
EDGES = ("before_worker","before_sdk","waiting_sdk","before_done","before_reap")
FIELDS = {**{k:k for k in ("busy_ns","busy_multi_ns","busy_area_ns","peak_sdk","longest_gap_left_ns",
                         "longest_gap_right_ns","longest_gap_left_censored","longest_gap_right_censored",
                         "adjusted_busy_ns","classification")},
          **{f"{stage}_{bound}":f"{stage}_{bound}" for stage in EDGES for bound in ("left","right")},
          "admit_count":"admits","worker_count":"workers","start_count":"starts","reply_count":"replies",
          "done_count":"dones","reap_count":"reaps","pending_left":"held_left","pending_right":"held_right",
          "longest_gap_ns":"max_gap_ns","gap_resistant":"robust_deficit","raw_deficit":"raw_deficit"}


def parse(value):
    if value=="":
        return None
    if value in ("True","False"):
        return value=="True"
    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return value


def rows(folder, name):
    with (folder/(name+".csv")).open(encoding="utf-8",newline="") as f:
        return [{k:parse(v) for k,v in row.items()} for row in csv.DictReader(f)]


def values(row, key):
    return tuple(row[k] for k in key)


def indexed(seq, key):
    result={values(row,key):row for row in seq}
    require(len(result)==len(seq),"duplicate comparison key")
    return result


def fields(raw, lo, hi):
    width=hi-lo
    def rate(n,d):
        return round(n*1_000_000_000/d,6) if d else None
    return dict({x:raw[y] for x,y in FIELDS.items()}, growth_sdk=raw["starts"]-raw["replies"],
                admission_hz=rate(raw["admits"],width),start_hz=rate(raw["starts"],width),
                reply_hz=rate(raw["replies"],width),busy_reply_hz=rate(raw["replies"],raw["busy_ns"]),
                gap_removed_upper_hz=rate(raw["replies"],raw["adjusted_busy_ns"]))


def series_for(independent):
    comparison=[]
    for folder in ("prefix","intervals"):
        for row in rows(independent,folder):
            a,b = values(row,("left_ns","right_ns"))
            grid = (f"prefix_{b//1_000_000}ms" if folder=="prefix" else
                    {0:"regular",250_000_000:"shifted",-1:"drain"}[row["offset_ns"]])
            comparison.append(dict({k:row[k] for k in COMMON},grid=grid,
                                   begin_ns=a,end_ns=b,duration_ns=b-a,complete_window=row.get("full",1),
                                   **fields(row,a,b)))
    return comparison


def episodes(windows):
    sequence = defaultdict(list)
    for r in windows:
        if r["grid"] in ("regular","shifted"):
            sequence[values(r,(*CASE,"grid"))].append(r)
    result=[]
    keys = ("grid","criterion","begin_ns","end_ns","duration_ns","windows","starts","replies","growth_sdk")
    for phases in sequence.values():
        phases.sort(key=lambda r:r["begin_ns"])
        require(all(p["end_ns"]==q["begin_ns"] for p,q in zip(phases,phases[1:])), "issue grid gap")
        for cond,lambda_field in (("positive_sdk_growth","growth_sdk"),("gap_resistant","gap_resistant")):
            for is_episode, piece in groupby(phases, lambda r:r["complete_window"] and r[lambda_field]>0):
                batch=list(piece)
                if is_episode and len(batch)>=2:
                    first,last=batch[0],batch[-1]
                    data=(first["grid"],cond,first["begin_ns"],last["end_ns"],last["end_ns"]-first["begin_ns"],
                          len(batch),sum(r["start_count"] for r in batch),sum(r["reply_count"] for r in batch),
                          sum(r["growth_sdk"] for r in batch))
                    result.append(dict({k:first[k] for k in COMMON},**dict(zip(keys,data))))
    return result


def collect(mode, case_records, windows, growth, all_phases, omit=None):
    if omit:
        case_records = [r for r in case_records if r["tag"]!=omit]
        windows = [r for r in windows if r["tag"]!=omit]
        growth = [r for r in growth if r["tag"]!=omit]
    supported=[r for r in windows if r["complete_window"]]
    already_pending=[r for r in supported if r["waiting_sdk_left"]]
    continuously_busy=[r for r in already_pending if r["busy_ns"]==r["duration_ns"]]
    markers=[r for r in growth if r["criterion"]=="gap_resistant"]
    grows=[r for r in growth if r["criterion"]=="positive_sdk_growth"]
    tag_block=lambda v:(v["tag"],v["block"])
    measured_blocks={tag_block(r) for r in supported}
    certified_blocks={tag_block(r) for r in markers}
    result=dict(zip(MODE,mode))
    result.update(role=("follower_0","follower_1","leader_2")[mode[-1]],
                  eligible_positions=len(case_records),phase_positions=len(all_phases-{omit}),
                  positions_sampled=len({tag for tag,_ in measured_blocks}),blocks_sampled=len(measured_blocks),
                  complete_blocks_sampled=len({tag_block(r) for r in supported if r["phase_complete"]}),
                  windows=len(supported), initial_sdk_backlog_windows=len(already_pending),
                  continuous_sdk_backlog_windows=len(continuously_busy),
                  relative_duration_min_ns=min((r["duration_ns"] for r in supported),default=None),
                  relative_duration_max_ns=max((r["duration_ns"] for r in supported),default=None),
                  gap_resistant_windows=sum(r["gap_resistant"] for r in supported),
                  growth_with_initial_backlog=sum(r["growth_sdk"]>0 for r in already_pending),
                  gap_resistant_with_initial_backlog=sum(r["gap_resistant"] for r in already_pending),
                  sustained_deficit_episodes=len(markers),sustained_deficit_blocks=len(certified_blocks),
                  sustained_deficit_positions=len({tag for tag,_ in certified_blocks}),
                  consecutive_growth_blocks=len({tag_block(r) for r in grows}),
                  max_deficit_duration_ns=max((r["duration_ns"] for r in markers),default=None),
                  max_growth_duration_ns=max((r["duration_ns"] for r in grows),default=None))
    for label,selection,metric in (
        ("arrival",supported,"start_hz"),("completion",supported,"reply_hz"),
        ("initial_backlog_completion",already_pending,"reply_hz"),
        ("continuous_backlog_completion",continuously_busy,"reply_hz"),
        ("worst_gap_removed_upper",[r for r in already_pending if r["adjusted_busy_ns"]*2>=r["duration_ns"]],
         "gap_removed_upper_hz")
    ):
        q=[r[metric] for r in selection if r[metric] is not None]
        result[label+"_min_hz"] = min(q,default=None)
        result[label+"_max_hz"] = max(q,default=None)
    return result


def compare(flow, independent, output):
    verdict=dict(sets={},differences=[])
    def check(name, actual_rows, expected_rows, key):
        actual, expected = indexed(actual_rows,key),indexed(expected_rows,key)
        errors=[]
        missing=set(expected)-set(actual)
        extra=set(actual)-set(expected)
        errors.extend({"key":list(r),"field":None,"issue":"missing"} for r in sorted(missing))
        errors.extend({"key":list(r),"field":None,"issue":"extra"} for r in sorted(extra))
        compared=0
        for index,row in expected.items():
            if index not in actual:
                continue
            for k,v in row.items():
                compared+=1
                u=actual[index].get(k)
                if u!=v:
                    errors.append(dict(key=list(index),field=k,primary=u,independent=v))
        verdict["sets"][name]=dict(primary_rows=len(actual),independent_rows=len(expected),compared_fields=compared,
                                    differences=len(errors))
        verdict["differences"].extend(dict(dataset=name,**x) for x in errors[:40])

    with (independent/"cases.json").open() as f:
        cases=json.load(f)
    phase= indexed(rows(independent,"phases"),("tag","block","phase"))
    expected_windows=series_for(independent)
    pos = []
    for row in rows(independent,"slot_phases"):
        p=phase[values(row,("tag","block","phase"))]
        count=row["replies"]+row["sdk_replies_draining"]
        role=("follower_0","follower_1","leader_2")[row["slot"]]
        info=dict({k:row[k] for k in COMMON},phase_complete=p["complete"],issue_end_ns=p["issue_ns"],
                  elapsed_ns=row["elapsed_ns"],refusal_id=p["stop_id"],attempts_accepted_phase=p["admitted"],
                  peak_all_slots=p["peak"],planned_all_slots=p["planned"],sdk_starts_draining=row["sdk_starts_draining"],
                  sdk_replies_draining=row["sdk_replies_draining"],sdk_drain_share=round(1-row["replies"]/count,9)
                  if count else None,role=role,active_at_end_issue=row["held_right"],
                  **fields(row,0,p["issue_ns"]))
        pos.append(info)
    positions=indexed(pos,CASE)
    for r in expected_windows:
        r.update({k:positions[values(r,CASE)][k] for k in ("elapsed_ns","issue_end_ns","phase_complete","role")})
    episodes_expected=episodes(expected_windows)
    check("positions",rows(flow,"positions"),pos,CASE)
    check("windows",rows(flow,"windows"),expected_windows,(*CASE,"grid","begin_ns","end_ns"))
    check("growth",rows(flow,"growth"),episodes_expected,(*CASE,"grid","criterion","begin_ns","end_ns"))

    primary_profiles=rows(flow,"profiles")
    expected_groups=[]
    expected_exclusions=[]
    profiles=sorted({r["profile"] for r in pos})
    for label in profiles:
        relevant=[c for c in cases if c["profile"]==label]
        for stage in ("warmup","measurement"):
            all_phases={r["tag"] for r in pos if r["profile"]==label and r["phase"]==stage}
            for grid in ("prefix_250ms","prefix_500ms","prefix_900ms","regular","shifted","drain"):
                for slot in (0,1,2):
                    mode=(label,stage,grid,slot)
                    windows=[r for r in expected_windows if values(r,MODE)==mode]
                    growth=[r for r in episodes_expected if values(r,MODE)==mode]
                    summary=collect(mode,relevant,windows,growth,all_phases)
                    expected_groups.append(summary)
                    for c in relevant:
                        if c["status"]=="unissued":
                            continue
                        x=collect(mode,relevant,windows,growth,all_phases,c["tag"])
                        expected_exclusions.append(dict(x,excluded_tag=c["tag"],
                            status="comparable" if x["positions_sampled"] and summary["positions_sampled"]>=2
                            else "insufficient_positions"))
    check("profiles",primary_profiles,expected_groups,MODE)
    check("leave-one-out",rows(flow,"leave-one-out"),expected_exclusions,(*MODE,"excluded_tag"))
    total=sum(x["differences"] for x in verdict["sets"].values())
    verdict["total_differences"]=total
    with output.open("x", encoding="utf-8",newline="\n") as f:
        json.dump(verdict,f,indent=2,sort_keys=True)
        f.write("\n")
    for name,x in verdict["sets"].items():
        print(name,x)
    return int(bool(total))


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("flow",type=Path)
    cli.add_argument("independent",type=Path)
    cli.add_argument("output",type=Path)
    opt=cli.parse_args()
    raise SystemExit(compare(opt.flow,opt.independent,opt.output))

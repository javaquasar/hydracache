"""Reconstruct local issue and drain from actual permits, replies and coordinator reaps."""
import argparse
from bisect import bisect_right
import csv
import json
from pathlib import Path
from summary import load_blocks, require

PERIOD=50_000_000


def count_at(clocks,at):
    admitted,started,replied,reaped = [bisect_right(v,at) for v in clocks]
    require(admitted >= started >= replied >= reaped,"out-of-order counters")
    return dict(admitted=admitted,before_sdk=admitted-started,waiting=started-replied,
                replies=replied,before_reap=replied-reaped,active=admitted-reaped)


def curve(tag, unit, w):
    by_slot = [[[],[],[],[]] for _ in range(3)]
    stop = unit["window_end_ns"]
    reaps = {r["id"]:r["reaped_ns"] for r in unit["reaps"]}
    for op in unit["phase"]["attempts"]:
        if op["permit_ns"] is None:
            continue
        sdk = op["primary"]
        stamps = [op["permit_ns"],sdk["start_ns"],sdk["reply_ns"],reaps[op["id"]]]
        require(sorted(stamps)==stamps and not op["issue"] and not sdk["issue"], "unsuccessful operation")
        for a,b in zip(by_slot[op["owner_slot"]],stamps):
            a.append(b)
    for slot in by_slot:
        for clocks in slot:
            clocks.sort()
    end=max(reaps.values())
    grid = sorted(set(range(0,end+1,PERIOD))|{stop,end})
    samples=[]
    for t in grid:
        for slot,clocks in enumerate(by_slot):
            point = count_at(clocks,t)
            samples.append(dict(tag=tag,phase=w["phase"],slot=slot,ns=t,
                                end_issue=int(t==stop),draining=int(t>stop),**point))
    release = [v for v in samples if v["end_issue"]]
    require(sum(v["active"] for v in release)==w["active_at_end"] and
            sum(v["replies"] for v in release)==sum(w["replies_during_issue"].values()) and
            sum(v["active"] for v in samples[-3:])==0,"drain census")
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs",type=Path,required=True)
    parser.add_argument("--controls",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    opt = parser.parse_args()
    control = json.loads(opt.controls.read_bytes())
    all_rows = []
    summary = {}
    for case in control["rows"]:
        if not case.get("windows"):
            continue
        tag = case["tag"]
        blocks = load_blocks(opt.runs/(tag+".tar.gz"),case)
        require(len(blocks)==1,"one observed block per case expected")
        for w in case["windows"]:
            require(w["block"]==0 and w["phase"] in ("warmup","measurement"),"unexpected phase")
            items = curve(tag,blocks[0][w["phase"]],w)
            all_rows.extend(items)
            if w["phase"]=="measurement":
                require(w["issue_ns"]>=900_000_000,"common horizon")
                summary[tag] = {}
                for t in (300_000_000,600_000_000,900_000_000):
                    chosen = [p for p in items if p["ns"]==t]
                    require(len(chosen)==3 and not any(p["draining"] for p in chosen),"shared cut")
                    summary[tag][str(t)] = {k:[p[k] for p in chosen] for k in
                                            ("admitted","replies","before_sdk","waiting","before_reap","active")}
                print(tag,summary[tag]["900000000"])
    opt.out.mkdir(exist_ok=False)
    with (opt.out/"queue.csv").open("x",encoding="utf-8",newline="") as f:
        writer=csv.DictWriter(f, fieldnames=all_rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(all_rows)
    with (opt.out/"common.json").open("x",encoding="utf-8",newline="\n") as f:
        json.dump(summary,f,indent=2,sort_keys=True)
        f.write("\n")
    template=Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    fields=["ns","active","waiting","replies","admitted","end_issue"]
    rows = {tag:{phase:[[[r[k] for k in fields] for r in all_rows if
                (r["tag"],r["phase"],r["slot"])==(tag,phase,s)] for s in range(3)]
                for phase in ["measurement","warmup"]} for tag in summary}
    require(template.count("/*ROWS*/null")==1 and set(rows)=={
        "p00-baseline","p01-off-off","p02-off-off","p03-off-off"},"different cases")
    html=template.replace("/*ROWS*/null",json.dumps(rows,sort_keys=True,separators=(",",":")))
    with (opt.out/"overview.html").open("x",encoding="utf-8",newline="\n") as f:
        f.write(html)


if __name__=="__main__":
    main()

"""Reproduce OD-7 §171 role-specific flow directly from the sealed run archives."""

import argparse
import csv
import json
from pathlib import Path
from inputs import archive, catalog, need, PHASES, phase_calls
from metrics import reconstruct, summaries


def emit_csv(p, rows):
    need(bool(rows), "empty result " + p.name)
    fields=list(rows[0])
    with p.open("x", encoding="utf-8", newline="") as out:
        writer=csv.DictWriter(out,fieldnames=fields,lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def replay(root,out):
    need(not out.exists(), "choose a new output directory")
    phases,windows,growth,case_rows=[],[],[],[]
    for case, folder in catalog(root):
        try:
            records,plan,status = archive(case,folder)
            outcome=dict(case, status=status, observed_blocks=len(records),
                         complete_blocks=sum(bool(b["passed"]) for b in records),
                         observed_phases=0, measured_get=0, warmup_get=0)
            case_rows.append(outcome)
            for block in records:
                capture = ("on" if block["arm"]=="B" else "off") if case["profile"]=="CAL" else (
                    "scheduler_probe" if case["probe"] else "legacy_disabled" if
                    case["profile"]=="P-base" else "off")
                for phase in PHASES:
                    unit=block.get(phase)
                    if not unit:
                        need(not block["passed"], "complete block missing phase")
                        continue
                    planned=(271 if case["profile"]=="CAL" else 1024) if phase=="warmup" else len(plan)
                    accepted,end,elapsed,fail=phase_calls(unit,plan,planned,case)
                    outcome["observed_phases"]+=1
                    outcome["measured_get" if phase=="measurement" else "warmup_get"]+=len(accepted)
                    a,b,c = reconstruct(accepted,phase,case,block,unit,end,elapsed,fail,capture)
                    phases.extend(a)
                    windows.extend(b)
                    growth.extend(c)
            print(case["tag"],status,outcome["observed_blocks"],outcome["measured_get"],flush=True)
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{case['tag']}: {exc}") from exc
    profiles,exclusions=summaries(phases,windows,growth,case_rows)
    out.mkdir(parents=True)
    for name,value in (("positions.csv",phases),("windows.csv",windows),("growth.csv",growth),
                       ("profiles.csv",profiles),("leave-one-out.csv",exclusions)):
        emit_csv(out/name,value)
    with (out/"summary.json").open("x",encoding="utf-8",newline="\n") as dest:
        json.dump(dict(schema_version=1, archives=case_rows, profiles=profiles,
                       census=dict(positions=len(case_rows), phases=len(phases)//3,
                                   blocks=sum(x["observed_blocks"] for x in case_rows),
                                   windows=len(windows), growth_episodes=len(growth))),
                  dest,indent=2,ensure_ascii=False,sort_keys=True,allow_nan=False)
        dest.write("\n")


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root",type=Path,default=Path("."))
    cli.add_argument("--out",type=Path,required=True)
    args=cli.parse_args()
    replay(args.root,args.out)

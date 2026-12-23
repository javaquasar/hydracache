"""Cross-check the primary timing, capacity, process and rank tables against independent reconstruction."""
import argparse
from collections import Counter
import csv
from pathlib import Path
from receipts import read, emit, check


def rows(base,name):
    with (base/(name+".csv")).open(encoding="utf-8",newline="") as f:
        return list(csv.DictReader(f))


def indexed(seq,fields):
    cells={tuple(row[k] for k in fields):row for row in seq}
    check(len(cells)==len(seq),"repeated row")
    return cells


def compare(primary,verification):
    counts=Counter()
    def eq(label,a,b):
        check(a==b,f"{label} mismatch {a!r} vs {b!r}")
        counts[label]+=1
    for name in ("ticks","phases"):
        keys=["tag","block","phase"]+(["process"] if name=="ticks" else [])
        ours=indexed(rows(primary,name),keys)
        theirs=indexed(rows(verification,name),keys)
        check(set(ours)==set(theirs),name+" roster")
        for key,y in theirs.items():
            for col in y:
                if col not in keys:
                    field="admitted" if col=="sdk_started" else col
                    eq(name,ours[key][field],y[col])
    theirs=indexed(read(verification/"cases.json"),["tag"])
    ours=indexed([r for r in read(primary/"cases.json") if not r["profile"].startswith("Z-")],["tag"])
    check(set(ours)==set(theirs) and len(ours)==34,"campaign roster")
    for key,row in ours.items():
        ref=theirs[key]
        for field in ("profile","section"):
            eq("roster",row[field],ref[field])
        category={"complete":"full","calibration":"full","leader_mismatch":"startup_stop"}.get(row["status"],row["status"])
        eq("roster",category,ref["status"])
        if category=="unissued":
            check("archive_sha256" not in row and "archive_sha256" not in ref,"unissued archive")
            continue
        for field in ("order","registration_sha256","archive_sha256"):
            eq("roster",row[field],ref[field])
        eq("roster",row["observed_leader"],ref["leader_observed"])
        eq("roster",row.get("blocks",0),ref["blocks"])
        eq("roster",row.get("complete_blocks",0),len(ref["complete_blocks"]))
        if category=="full":
            eq("diagnostic_with_drain",row["aggregate_with_drain"],ref["legacy_cpu_including_drain"]["admits_observed"])
    cells=rows(primary,"arms")
    check(len(indexed(cells,["tag","arm"]))==58,"arms")
    for row in cells:
        obj=theirs[row["tag"],]["arms"][row["arm"]]
        for name in ("blocks","complete_blocks","min_headroom","issue_ns"):
            eq("arms",row[name],"" if obj[name] is None else str(obj[name]))
        for i,count in enumerate(obj["counts"]):
            eq("arms",int(row["slot"+str(i)]),count)
        for process in obj["cpu"]:
            for clock in ("issue","drain"):
                eq("arms",int(row[clock+"_"+process]),obj["cpu"][process][clock])
    for name,index,col,fields,number in (
            ("cpu","cpu_pair","process",["a","b","admits_equal","admits_observed"],50),
            ("ranks","ranks","cell",["n","a_ns","b_ns","passed"],60)):
        table=rows(primary,name)
        check(len(indexed(table,["tag",col]))==number,"gate roster")
        for row in table:
            independent=theirs[row["tag"],][index][row[col]]
            for field in fields:
                eq(name,row[field],str(independent[field]))
            if name=="cpu":
                eq(name,int(row["numerator_slack"]),independent["margin_ticks"])
    return dict(compared=counts,total=sum(counts.values()),differences=0)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("primary",type=Path)
    cli.add_argument("independent",type=Path)
    cli.add_argument("output",type=Path)
    args=cli.parse_args()
    result=compare(args.primary,args.independent)
    emit(args.output,result)
    print(result)

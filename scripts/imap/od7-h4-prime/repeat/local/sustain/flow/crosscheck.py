"""Cross-check the §167 overlap without using its results to generate any §171 window."""

import argparse
from collections import Counter
import csv
import json
from pathlib import Path

from inputs import need, sha


FIELDS = {"start_count":"starts", "reply_count":"replies", "waiting_sdk_left":"pending_L",
          "waiting_sdk_right":"pending_R", "busy_ns":"busy_ns", "busy_multi_ns":"multi_ns",
          "busy_area_ns":"area_ns", "longest_gap_ns":"top1_ns", "adjusted_busy_ns":"adjusted_busy_ns",
          "growth_sdk":"growth", "raw_deficit":"raw_deficit", "gap_resistant":"robust1",
          "peak_sdk":"peak", "classification":"mode"}
HISTORY_PIN="38d98334db26b0c10501ebfd23e04037896b08625c45ace9e5524fd274d260b5"


def key(tag,r,grid,a,b):
    return tag.split("-")[0].upper(),int(r["block"]),r["phase"],int(r["slot"]),grid,int(a),int(b)


def compare(current, previous):
    need(sha(previous)==HISTORY_PIN,"historical window pin")
    with current.open(encoding="utf-8",newline="") as stream:
        index={}
        for r in csv.DictReader(stream):
            grid=r["grid"]
            if grid not in ("regular","drain"):
                continue
            k=key(r["tag"],r,grid,r["begin_ns"],r["end_ns"])
            need(k not in index, "duplicate current window")
            index[k]=r
    coverage=Counter()
    n=0
    with previous.open(encoding="utf-8",newline="") as stream:
        for old in csv.DictReader(stream):
            if old["kind"] not in ("regular","drain"):
                continue
            k=key(old["label"],old,old["kind"],old["a_ns"],old["b_ns"])
            want=index.pop(k)
            for new, prior in FIELDS.items():
                need(want[new]==old[prior],f"{k} differs in {new}")
            n+=1
            coverage[(old["series"],old["phase"])]+=1
    need(n>0,"empty overlap")
    return dict(matching_windows=n,fields=len(FIELDS),matching_values=n*len(FIELDS),
                coverage={f"{series}.{phase}":n for (series,phase),n in sorted(coverage.items())})


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("windows",type=Path)
    cli.add_argument("output",type=Path)
    cli.add_argument("--historical",type=Path,default=Path("docs/testing/imap/0.75/od7-local-167/slot-windows.csv"))
    a=cli.parse_args()
    verdict=compare(a.windows,a.historical)
    with a.output.open("x",encoding="utf-8",newline="\n") as f:
        json.dump(verdict,f,indent=2,sort_keys=True)
        f.write("\n")
    print(verdict)

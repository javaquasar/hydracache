"""Repeat offline checks from the root of the §196 bundle. Never starts a cluster."""
import json
import subprocess as sp
import sys
from pathlib import Path

HERE=Path("scripts/imap/od7-h4-prime/local196")
BASE=Path("target/od7-pipeline-075")
RUN=BASE/"section-195/attempt-01"
OLD=BASE/"section-196"


def run(*args):
    sp.run([sys.executable,"-B",*args],check=True)


def repeat(out):
    out.mkdir()
    run("-m","unittest","discover","-v","-s",HERE)
    run(HERE/"episodes196.py",out/"episodes-02")
    for group in ("windows","owners"):
        (out/group).mkdir()
    run(HERE/"windows196.py",RUN/"evidence","--out",out/"windows/analysis.json")
    run(HERE/"owners196.py",RUN/"evidence",out/"owners/owners.json")
    run(OLD/"owners/verify.py",out/"owners/owners.json",BASE/"section-195/replay-01/audit.json",RUN/"source.json")
    run(HERE/"joint196.py",out,out/"joint.json")
    run(OLD/"windows/independent.py")
    for name in ("episodes-02/historical.json","episodes-02/episodes.json",
                 "windows/analysis.json","owners/owners.json","joint.json"):
        if (out/name).read_bytes() != (OLD/name).read_bytes():
            raise ValueError(f"Different output: {name}")
        print("matched",name)
    pauses={(b["block"],p["id"]) for b in json.loads((out/"episodes-02/episodes.json").read_bytes())["blocks"]
            for p in b["pauses"]}
    gaps={(r["block"],r["id"]) for r in json.loads((OLD/"windows/gaps.json").read_bytes())["gaps"]}
    if len(pauses)!=19 or pauses!=gaps:
        raise ValueError("ID mismatch between latency and inter-completion gaps")
    print("19/19 long GET IDs also have inter-completion gaps above 5 ms")


if __name__=="__main__":
    repeat(Path(sys.argv[1]))

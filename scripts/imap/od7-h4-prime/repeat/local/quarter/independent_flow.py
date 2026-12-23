"""Reproduce the separate window implementation for registered controls Q00–Q04."""
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile

stage = Path("target/od7-pipeline-075/section-172")
if len(sys.argv)!=2 or not __debug__:
    raise SystemExit("usage: python independent_flow.py NEW_DIRECTORY (assertions required)")
folder = Path(sys.argv[1])
folder.mkdir(exist_ok=False)
sys.path.insert(0,"scripts/imap/od7-h4-prime/repeat/local/sustain/verify")
from metrics import Slot, calls, HALF

archives = {}
phases = []
windows = []
episodes = []
for tar in sorted((stage/"runs").glob("q0[0-4]-*.tar.gz")):
    tag = tar.name.removesuffix(".tar.gz")
    envelope = json.loads(tar.with_name(tag+".json").read_bytes())
    with tar.open("rb") as stream:
        sha = hashlib.file_digest(stream,"sha256").hexdigest()
    assert sha == envelope["sha256"]
    archives[tag] = sha
    with tarfile.open(tar,"r|gz") as pkg:
        for member in pkg:
            match = re.fullmatch(r"evidence/block-(\d{3})\.json", member.name)
            if not match:
                continue
            block = json.load(pkg.extractfile(member))
            index = int(match[1])
            assert block["index"] == index
            for period in ("warmup","measurement"):
                window = block.get(period)
                if not window or window.get("phase") is None:
                    continue
                groups,census = calls(window)
                cutoff = window["window_end_ns"]
                phases.append(dict(tag=tag,block=index,arm=block["arm"],phase=period,
                  issue_ns=cutoff,passed=window["passed"],**census))
                for slot,group in enumerate(groups):
                    timeline = Slot(group)
                    for grid,offset in (("regular",0),("shifted",HALF//2)):
                        current = []
                        def end_episode():
                            if len(current) >= 2:
                                episodes.append(dict(tag=tag,block=index,phase=period,slot=slot,grid=grid,
                                   start_ns=current[0]["start_ns"],end_ns=current[-1]["end_ns"],
                                   duration_ns=len(current)*HALF,starts=sum(r["starts"] for r in current),
                                   replies=sum(r["replies"] for r in current),windows=len(current)))
                            current.clear()
                        for left in range(offset,cutoff-HALF+1,HALF):
                            counters = timeline.window(left,left+HALF)
                            row=dict(tag=tag,block=index,phase=period,slot=slot,grid=grid,
                                     start_ns=left,end_ns=left+HALF,**counters)
                            windows.append(row)
                            if row["robust_deficit"]:
                                current.append(row)
                            else:
                                end_episode()
                        end_episode()
assert len(archives) == 5
groups={}
for t in archives:
    report = {}
    groups[t] = report
    for phase in ("warmup","measurement"):
        report[phase] = {}
        for grid in ("regular","shifted"):
            records = {}
            report[phase][grid] = records
            for slot in range(3):
                w = [r for r in windows if (r["tag"],r["phase"],r["grid"],r["slot"])==(t,phase,grid,slot)]
                e = [r for r in episodes if (r["tag"],r["phase"],r["grid"],r["slot"])==(t,phase,grid,slot)]
                busy = [r for r in w if r["pending_sdk_left"]>0 and r["busy_ns"]==HALF]
                records[str(slot)] = dict(full_windows=len(w), robust_windows=sum(r["robust_deficit"] for r in w),
                    positive_growth_windows=sum(r["starts"]>r["replies"] for r in w),
                    longest_robust_duration_ns=max((r["duration_ns"] for r in e),default=0),
                    robust_episodes=len(e), robust_seconds=sum(r["duration_ns"] for r in e)/1e9,
                    episode_sdk_deficit=sum(r["starts"]-r["replies"] for r in e),
                    busy_with_carry=len(busy), min_busy_reply_hz=min((2*r["replies"] for r in busy),default=None),
                    max_busy_reply_hz=max((2*r["replies"] for r in busy),default=None))
for name,rows in (("flow-windows-01.csv",windows),("flow-episodes-01.csv",episodes),("flow-phases-01.csv",phases)):
    with (folder/name).open("x",encoding="utf-8",newline="") as stream:
        if rows:
            writer=csv.DictWriter(stream,fieldnames=rows[0].keys());writer.writeheader();writer.writerows(rows)
        else:
            stream.write("empty\n")
out = dict(archives=archives,grouped=groups,full_windows=len(windows),phases=len(phases),episodes=len(episodes))
with (folder/"flow-summary-01.json").open("x",encoding="utf-8",newline="\r\n") as file:
    json.dump(out,file,indent=2,sort_keys=True)
print("archives",len(archives),"phases",len(phases),"full slot windows",len(windows),"episodes",len(episodes))
for tag,phases in groups.items():
    print(tag,[[g["robust_episodes"] for g in slots.values()] for slots in phases["measurement"].values()])

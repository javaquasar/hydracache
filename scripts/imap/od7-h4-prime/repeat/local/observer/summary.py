"""Cross-check §170 sampled IDs and produce shareable tables from the sealed run archives."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import tarfile


def require(ok, label):
    if not ok:
        raise ValueError(label)


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def rank(data):
    return sorted(data)[len(data)-(len(data)//100)-1] if data else None


def load_blocks(archive, tag):
    require(digest(archive)==tag["archive_sha256"],"different archive")
    blocks = {}
    with tarfile.open(archive, "r|gz") as tar:
        for record in tar:
            m = re.fullmatch(r"evidence/block-(\d{3})\.json",record.name)
            if m:
                block = int(m[1])
                require(record.isfile() and block not in blocks,"repeated block")
                blocks[block] = json.load(tar.extractfile(record))
    return blocks


def window_data(archive, row):
    blocks = load_blocks(archive,row)
    arms = {"A":[],"B":[]}
    phases = []
    cuts = []
    for w in row["windows"]:
        b, phase, arm = w["block"],w["phase"],w["arm"]
        unit = blocks[b][phase]
        records = unit["phase"]["attempts"]
        require(blocks[b]["arm"]==arm and unit["window_end_ns"]==w["issue_ns"],"arm or clock")
        ops = [e for e in records if e["issue"] is None and e["primary"]["issue"] is None]
        require(len(ops)==w["successes"] and len(records)==w["issued"] and
                len(unit["reaps"])==w["reaped"] and len(records)+w["unissued"]==w["planned"],"census")
        durations = [(e["owner_slot"],e["primary"]["reply_ns"]-e["scheduled_ns"],
                      e["primary"]["reply_ns"]-e["primary"]["start_ns"]) for e in ops]
        sample = w["descriptive_window_ranks"]["all"]
        require([rank([t[j] for t in durations]) for j in (1,2)] ==
                [sample["scheduled_reply_p99_ns"],sample["sdk_reply_p99_ns"]],"per-window p99")
        if phase=="measurement":
            arms[arm].extend(durations)
        cadence = sum(e["primary"]["reply_ns"]<=unit["window_end_ns"] for e in ops)
        require(cadence==sum(w["replies_during_issue"].values()),"reply count")
        horizon = min(unit["window_end_ns"],1_000_000_000)
        attempts = Counter(e["owner_slot"] for e in ops if e["permit_ns"]<=horizon)
        replies = Counter(e["owner_slot"] for e in ops if e["primary"]["reply_ns"]<=horizon)
        frame = dict(tag=row["tag"],block=b,phase=phase,arm=arm,complete=w["passed"],
                     scheduled=w["planned"],attempts=len(records),admitted=len(unit["reaps"]),ok=len(ops),
                     replies_in_window=cadence,later_replies=len(ops)-cadence,
                     reaped_at_end=len(unit["reaps"])-w["active_at_end"],
                     peak=w["peak"],pending_at_end=w["active_at_end"],unissued=w["unissued"],
                     first_failure=w["first_failure"],issue_ns=w["issue_ns"],drain_ns=w["drain_ns"],
                     seen_schedule_p99_ns=sample["scheduled_reply_p99_ns"],
                     seen_sdk_p99_ns=sample["sdk_reply_p99_ns"],release_p99_ns=w["release_lag_p99_ns"],
                     cpu_ticks=sum(w["issue_ticks"].values()),drain_ticks=sum(w["drain_ticks"].values()),
                     first_interval_ns=horizon,**{"awaiting_reply_"+str(s):attempts[s]-replies[s] for s in range(3)})
        phases.append(frame)
        if not w["passed"]:
            cuts.append(dict(**frame,stopped=w["reason"],pending=w["refused_at_limit"],errors=w["failures"]))
    passes = None
    if row.get("ranks"):
        require(all(len(sample)==49152 for sample in arms.values()),"complete arm count")
        passes = 0
        for label,s in (("all",None),("follower_slot_0",0),("follower_slot_1",1)):
            for idx,cat in enumerate(("reply_from_schedule","reply_from_sdk"),1):
                a,b = [rank([e[idx] for e in arm if s is None or s==e[0]]) for arm in arms.values()]
                gate = row["ranks"][label][cat]
                ok = 95*a<=100*b<=105*a
                require((a,b,ok)==(gate["a_ns"],gate["b_ns"],gate["passed"]),"different ranks")
                passes += ok
        require(passes==row["p99_passed"],"p99 pass count")
        for proc,obj in row["cpu"]["by_process"].items():
            a,b = [sum(w["issue_ticks"][proc] for w in row["windows"]
                       if w["arm"]==arm and w["phase"]=="measurement") for arm in ("A","B")]
            require((a,b,a>32 and 5*b<=6*a-352)==(obj["issue_a_ticks"],obj["issue_b_ticks"],obj["passed"]),
                    "CPU aggregation")
    measured = [w for w in phases if w["phase"]=="measurement"]
    obs = row.get("observer",{})
    receipts = [q for win in obs.get("windows",[]) for q in win["members"]]
    result = dict(tag=row["tag"],status=row["status"],order=row["order"],phase_count=len(phases),
                  measurement=dict(windows=len(measured),**{n:sum(w[n] for w in measured) for n in
                  ("attempts","ok","admitted","replies_in_window","later_replies","unissued")},
                  not_started_slots=(8-len(measured))*12288,peak=max([w["peak"] for w in measured] or [0])),
                  cut=cuts,ranks=row.get("ranks"),p99_passed=passes,cpu=row.get("cpu"),
                  observer_receipts=len(receipts),events=sum(q["written"] for q in receipts),
                  losses=sum(q["dropped"] for q in receipts),archive_sha256=row["archive_sha256"])
    return result, phases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs",type=Path,required=True)
    parser.add_argument("--controls",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    opt = parser.parse_args()
    control = json.loads(opt.controls.read_bytes())
    all_rows, windows = [],[]
    for row in control["rows"]:
        if row["status"]=="unissued":
            entry = dict(row)
        else:
            entry,block = window_data(opt.runs/(row["tag"]+".tar.gz"),row)
            windows.extend(block)
        all_rows.append(entry)
        print(entry["tag"],entry["status"],entry.get("p99_passed"),entry.get("measurement",""))
    result = dict(rows=all_rows,controls_sha256=digest(opt.controls),
                  registration_sha256=control["registration_sha256"],
                  off_off_passed=control["off_off_passed"],off_on_started=control["off_on_started"],
                  off_on_passed=control["off_on_passed"],baseline_disabled=control["baseline_disabled"])
    opt.out.mkdir(exist_ok=False)
    with (opt.out/"windows.csv").open("x",encoding="utf-8",newline="") as f:
        writer=csv.DictWriter(f, fieldnames=windows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(windows)
    with (opt.out/"positions.json").open("x",encoding="utf-8",newline="\n") as f:
        json.dump(result,f,indent=2,sort_keys=True)
        f.write("\n")


if __name__=="__main__":
    main()

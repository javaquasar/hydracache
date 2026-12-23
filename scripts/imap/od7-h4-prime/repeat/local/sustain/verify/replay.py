"""Recompute the evidence in §§163–165 and §170 directly from run archives."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import tarfile

from metrics import CPU_KEYS, HALF, PERIODS, PREFIXES, Slot, calls, cpu_pair, p99, require, tick_fields

DATA = Path("target/od7-pipeline-075")
REGISTRATIONS = (
    (163, "registration-primary.json", "runs"),
    (163, "registration-supplement.json", "runs"),
    (164, "registration.json", "runs"),
    (165, "registration.json", "runs"),
    (170, "registration.json", "runs"),
    (170, "registration-cal-01.json", "calibration"),
)


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(p):
    return json.loads(p.read_bytes())


def tables_blank():
    return {name: [] for name in ("prefix", "intervals", "sustained", "phases", "slot_phases", "ticks")}


def group_for(sec, tag, spec):
    if sec == 163:
        return "U" if tag.startswith("u") else "V-probe" if spec["probe"] else "V-plain"
    if sec == 164:
        return f"R{spec['rate_percent']}"
    if sec == 165:
        return f"C{spec['connections_per_slot']}"
    if tag == "cal-01":
        return "CAL"
    return "P-base" if spec["mode"] == "baseline" else "P-off" if spec["mode"] == "off_off" else "P-on"


def windows_for(sets, key, slot, timeline, end, stop):
    key = dict(key,slot=slot)
    for b in PREFIXES:
        if b <= end:
            values = timeline.window(0,b)
            sets["prefix"].append(dict(key,offset_ns=0,left_ns=0,right_ns=b,**values))
    for offset in (0,HALF//2):
        full, growing, robust, pairs, started_busy, grows_when_busy = 0,0,0,0,0,0
        prev_robust = False
        for a in range(offset,end,HALF):
            b = min(a+HALF,end)
            values = timeline.window(a,b)
            complete = b-a == HALF
            if complete:
                full += 1
                grew = values["starts"]>values["replies"]
                growing += grew
                started_busy += values["pending_sdk_left"] > 0
                grows_when_busy += values["pending_sdk_left"] > 0 and grew
                robust += values["robust_deficit"]
                pairs += prev_robust and values["robust_deficit"]
                prev_robust = values["robust_deficit"]
            sets["intervals"].append(dict(key,offset_ns=offset,left_ns=a,right_ns=b,full=int(complete),**values))
        sets["sustained"].append(dict(key,offset_ns=offset,full_windows=full,growing_windows=growing,
                                      starts_backlogged_windows=started_busy,grows_backlogged_windows=grows_when_busy,
                                      robust_windows=robust,adjacent_robust_pairs=pairs))
    if stop > end:
        sets["intervals"].append(dict(key,offset_ns=-1,left_ns=end,right_ns=stop,full=1,**timeline.window(end,stop)))


def phase_metrics(sets, meta, window, cpu_identity, arms):
    role_phase, arm = meta["phase"],meta["arm"]
    by_slot, raw = calls(window)
    ticks = tick_fields(window,cpu_identity)
    sets["phases"].append(dict(meta,complete=int(window["passed"]),issue_ns=window["window_end_ns"],**raw))
    for proc,v in ticks.items():
        sets["ticks"].append(dict(meta,process=proc,**v))
    end = window["window_end_ns"]
    elapsed = window["phase"]["elapsed_ns"]
    require(elapsed >= max(end,raw["drain_end_ns"]), "elapsed phase boundary")
    for s,rows in enumerate(by_slot):
        timeline = Slot(rows)
        issued = timeline.window(0,end)
        sets["slot_phases"].append(dict(meta,slot=s,elapsed_ns=elapsed,sdk_starts_draining=len(rows)-issued["starts"],
                                        sdk_replies_draining=len(rows)-issued["replies"],**issued))
        windows_for(sets,meta,s,timeline,end,elapsed)
    if role_phase == "measurement":
        for ticks_key,proc in ticks.items():
            arms[arm]["issue"][ticks_key] += proc["issue_ticks"]
            arms[arm]["drain"][ticks_key] += proc["drain_ticks"]
        arms[arm]["blocks"] += 1
        arms[arm]["complete_blocks"] += int(window["passed"])
        arms[arm]["issue_ns"] += end
        for slot,records in enumerate(by_slot):
            arms[arm]["data"][slot].extend((r[2]-r[4],r[2]-r[1]) for r in records)
        arms[arm]["min_headroom"] = min(arms[arm]["min_headroom"],raw["headroom"])
    return raw


def sealed_read(archive):
    entries = [m.name for m in archive]
    require(len(entries)==len(set(entries)), "duplicate archive name")
    members = entries
    checks = {name: sha for sha,name in (r.split("  ",1) for r in archive.extractfile("SHA256SUMS").read().decode().splitlines())}

    def item(name):
        data = archive.extractfile(name).read()
        require(hashlib.sha256(data).hexdigest()==checks[name],"member SHA")
        return json.loads(data)
    blocks = sorted(name for name in members if re.fullmatch(r"evidence/block-\d{3}\.json",name))
    return item, blocks


def arm_summary(arm):
    require(set(arm["issue"]) <= set(CPU_KEYS) and set(arm["drain"]) <= set(CPU_KEYS), "CPU assembly")
    cpu = {k:dict(issue=arm["issue"][k],drain=arm["drain"][k]) for k in CPU_KEYS}
    cpu["sum"] = {key:sum(row[key] for row in cpu.values()) for key in ("issue","drain")}
    return dict(blocks=arm["blocks"], complete_blocks=arm["complete_blocks"], issue_ns=arm["issue_ns"],
                counts=list(map(len,arm["data"])),cpu=cpu,min_headroom=arm["min_headroom"] if arm["blocks"] else None)


def arm_pairs(arms):
    ret = {}
    for population,slots in (("all",[0,1,2]),("F0",[0]),("F1",[1])):
        for index,begin in enumerate(("schedule","sdk")):
            x,y = ([pair[index] for slot in slots for pair in arms[arm]["data"][slot]] for arm in "AB")
            require(len(x)==len(y) and x, "p99 paired population")
            a,b = p99(x),p99(y)
            ret[population+"_"+begin] = dict(a_ns=a,b_ns=b,n=len(x),passed=20*abs(b-a)<=a)
    return ret


def read_case(sets, sec, folder, tag, spec, registration, reg_hash):
    profile = group_for(sec,tag,spec)
    if not (folder/(tag+".tar.gz")).is_file():
        require(profile == "P-on" and not (folder/(tag+".json")).exists(), "unexpected missing case")
        return dict(tag=tag,section=sec,profile=profile,status="unissued")
    source = folder/(tag+".tar.gz")
    side=read(folder/(tag+".json"))
    pin=digest(source)
    require(source.stat().st_size==side["bytes"] and pin==side["sha256"], "archive SHA or size")
    expected = registration["leader"]
    arms = {a:dict(data=[[],[],[]],issue=Counter(),drain=Counter(),blocks=0,complete_blocks=0,
                   min_headroom=1024,issue_ns=0) for a in "AB"}
    identity = {}
    with tarfile.open(source) as archive:
        item,blocks=sealed_read(archive)
        receipt=item("receipt.json")
        reference=item("reference.json")
        require(receipt == side["receipt"] and receipt["tag"]==tag and
                receipt["order"]==spec["order"] and reference["leader_slot"]==expected, "registration identity")
        for key in ("harness_sha256","server_sha256","overlay_sha256"):
            require(receipt[key] == (spec[key] if key in spec else registration[key]), "registered build identity")
        if "registration_sha256" in receipt:
            require(receipt["registration_sha256"]==reg_hash,"registered input SHA")
        owners=item("evidence/owners-initial.json")
        if blocks:
            require(owners["passed"], "workload without owner placement")
        else:
            report=owners.get("error","")
            match=re.search(r"different leader slot: expected (\d+), observed (\d+)",report)
            require(not owners["passed"] and match and int(match[1])==expected and int(match[2])!=expected,
                    "startup refusal must identify placement")
        completed = []
        last_stop = None
        for b,name in enumerate(blocks):
            block=item(name)
            a = block["arm"]
            require(block["index"]==b and a==spec["order"][b], "block order")
            for phase in PERIODS:
                window=block.get(phase)
                if not window or not window.get("phase"):
                    require(b==len(blocks)-1 and not block["passed"], "missing phase")
                    continue
                count=phase_metrics(sets,dict(tag=tag,profile=profile,block=b,phase=phase,arm=a),window,identity,arms)
                if count["stop_id"] is not None:
                    last_stop = dict(block=b,phase=phase,id=count["stop_id"])
            if block["passed"]:
                completed.append(b)
        full = len(completed)==len(blocks)==len(spec["order"]) and receipt["exit_code"]==0
        require(not full or all(arms[a]["complete_blocks"]==spec["order"].count(a) for a in "AB"), "missing completed arm")
        case = dict(tag=tag,section=sec,profile=profile,archive_sha256=pin,registration_sha256=reg_hash,
                    native_exit=receipt["exit_code"],order=spec["order"],leader_expected=expected,
                    leader_observed=expected if blocks else int(match[2]),blocks=len(blocks),complete_blocks=completed,
                    full=full,stop=last_stop,arms={a:arm_summary(v) for a,v in arms.items()},
                    status="full" if full else "capacity_stop" if last_stop else "startup_stop" if not blocks else "partial")
        if full:
            summaries = case["arms"]
            case["cpu_pair"] = {key:cpu_pair(*(summaries[a]["cpu"][key]["issue"] for a in "AB"))
                                for key in (*CPU_KEYS,"sum")}
            case["legacy_cpu_including_drain"] = cpu_pair(*(sum(summaries[a]["cpu"]["sum"].values()) for a in "AB"))
            case["ranks"] = arm_pairs(arms)
            expected_count = 2048 if profile=="CAL" else 49152
            require(case["ranks"]["all_sdk"]["n"]==expected_count,"wrong measured p99 population")
    return case


def output_csv(path, rows):
    with path.open("x", encoding="utf-8", newline="") as out:
        writer=csv.DictWriter(out,fieldnames=rows[0].keys(),lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",required=True,type=Path)
    opt=parser.parse_args()
    require(not opt.out.exists(),"output already exists")
    cases=[]
    sets=tables_blank()
    for sec,registration,subfolder in REGISTRATIONS:
        root=DATA/f"section-{sec}"
        registry=root/registration
        record=read(registry)
        pin=digest(registry)
        for spec in record["cases"]:
            tag=spec["tag"]
            try:
                case=read_case(sets,sec,root/subfolder,tag,spec,record,pin)
            except (ValueError,TypeError,KeyError) as err:
                raise ValueError(f"{tag}: {err}") from err
            print(tag,case["status"],case.get("blocks",0),flush=True)
            cases.append(case)
    require(len(cases)==34 and len({c["tag"] for c in cases})==34, "case roster")
    opt.out.mkdir(exist_ok=False)
    for n,table in sets.items():
        output_csv(opt.out/(n+".csv"),table)
    with (opt.out/"cases.json").open("x",encoding="utf-8",newline="\n") as out:
        json.dump(cases,out,indent=2,sort_keys=True)
        out.write("\n")


if __name__=="__main__":
    main()

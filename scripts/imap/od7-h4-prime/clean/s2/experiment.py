"""Sealed local H4' startup matrix and portable replay. No load or remote command."""
import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
WORK = REPO / "target/od7-pipeline-075/section-175b"
PROTOCOL = REPO / "docs/testing/imap/0.75/od7-local-175b/PROTOCOL.md"
LEGACY = HERE.parents[1] / "repeat/local"
PIN = "8adf903113f634e8c47f8cc9ad3028f8bb01becdcec4b593a245e8b79e6f8eb5"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
FLOOR = 64 * 1024**2
UTC = lambda: datetime.now(timezone.utc).isoformat()


def need(ok, problem):
    if not ok:
        raise ValueError(problem)


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file,"sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    with path.open("x",encoding="utf8",newline="\n") as f:
        json.dump(data,f,sort_keys=True,indent=2,allow_nan=False)
        f.write("\n")


def cases(data):
    refs = data.parent/"section-175/clean-175-aa/references"
    entries = [("B","linux"),("E","linux"),("B","c1"),("E","c1")]
    result = []
    for i,(policy,mode) in enumerate(entries+entries[::-1],1):
        order = "ABBABAAB" if i<=4 else "BAABABBA"
        ref = refs/f"aa-{policy.lower()}-{mode}-{1 if i<=4 else 2}.json"
        old = read(ref)
        need(old["quickack_variant"]==policy and old["map_sha256"]==MAP and old["leader_slot"]==2
             and len(old["owners"])==271 and len(old["blocks"])==16, "wrong upstream layout")
        for j,block in enumerate(old["blocks"]):
            control = block["dispatch"]
            need(control["label"]==order[j//2] and control["arm"]==dict(generator=mode,marked=False)
                 and control["observation_sensors"]=="off" and control["namespace_isolated"] is True
                 and not control["sdk_request_stages_observed"] and not control["server_request_events_observed"]
                 and (control["limit"],control["mode"],control["rate"])==
                 ((1,"closed",None) if mode=="c1" else (1024,"paced",1745.185762579507)), "upstream dispatch")
        result.append(dict(tag=f"b{i:02}-{policy.lower()}-{mode}",mode=mode,variant=policy,order=order,
                           reference=ref.name,reference_sha256=sha(ref)))
    return result


def pins(data, variant):
    need(sha(PROTOCOL)==PIN, "changed protocol")
    need(re.fullmatch(r"clean[0-9]{2}",variant),"build label")
    base = data.parent/"section-175/source-plain-175"
    paths = [base/"source.tar.gz",base/"source-lock.json",PROTOCOL,LEGACY/"run.py",LEGACY/"owner_controls.py",
             *[HERE/n for n in ("runner.py","experiment.py","install.py","server.py","gate.rs","harness.rs")],
             *[data/(variant+"-"+s) for s in ("changes.patch","build.json","overlay.tar.gz","overlay.json",
                                               "receipt.json","binaries.tar.gz")],
             *[data/"coordinator"/n for n in ["readiness-01.log","build-"+variant+".log","gate-"+variant+".log"]]]
    for mode in ("c1","linux"):
        paths.extend(data/"schedules"/(mode+suffix) for suffix in (".json","-source.json"))
    paths.extend(data.parent/"section-175/clean-175-aa/references"/r["reference"] for r in cases(data))
    return {p.relative_to(REPO).as_posix():sha(p) for p in paths}


def live_build(data, scratch, name):
    receipts = read(data/(name+"-receipt.json"))
    build = read(data/(name+"-build.json"))
    folder = scratch/name
    need(build["build"]==name and receipts["profile"]=="clean-s2" and receipts["inputs"]==1038,
         "unexpected profile")
    need(all(sha((LEGACY if n=="owner_controls.py" else HERE)/n)==h for n,h in receipts["tools"].items()),
         "build scripts differ")
    need(all(sha(folder/file)==h for file,h in read(data/(name+"-overlay.json")).items()),"Rust overlay changed")
    for step in ("gate-","build-"):
        check = data/"coordinator"/(step+name)
        need(check.with_suffix(".exit").read_text().strip()=="0", "incomplete build checks")
    need("8 passed; 0 failed" in (data/"coordinator"/("gate-"+name+".log")).read_text(), "gate checks missing")
    need("3 passed; 0 failed" in (data/"coordinator"/("build-"+name+".log")).read_text(), "fixture tests missing")
    need(sha(Path((folder/"test-path").read_text().strip()))==build["harness_sha256"] and
         sha(folder/"target/release/hydracache-server")==build["server_sha256"] and
         sha(data/(name+"-overlay.tar.gz"))==build["overlay_sha256"],"binaries changed")
    return build


def register(data, scratch, name):
    need(not (data/"runs").exists() and not (scratch/"work").exists(), "no resume")
    reg = dict(schema=1,profile="clean-s2",registered=UTC(),qualification=False,workload=False,
               replacement=False,owner_map=MAP,expected_term=1,expected_leader=2,floor=FLOOR,
               protocol_sha256=PIN,runner_sha256=sha(HERE/"runner.py"),build=live_build(data,scratch,name),
               cases=cases(data),pins=pins(data,name))
    save(data/"registration.json",reg)
    save(data/"seal.json",dict(registration_sha256=sha(data/"registration.json")))
    print("sealed",len(reg["cases"]),"local starts",sha(data/"registration.json"))


def sealed(data):
    reg = read(data/"registration.json")
    digest = sha(data/"registration.json")
    name = reg["build"]["build"]
    need(read(data/"seal.json")==dict(registration_sha256=digest) and
         reg["cases"]==cases(data) and reg["pins"]==pins(data,name) and reg["profile"]=="clean-s2"
         and reg["schema"]==1 and reg["owner_map"]==MAP and reg["expected_term"]==1
         and reg["expected_leader"]==2 and reg["floor"]==FLOOR and reg["protocol_sha256"]==PIN
         and not reg["qualification"] and not reg["replacement"] and not reg["workload"]
         and reg["build"]==read(data/(name+"-build.json")) and reg["runner_sha256"]==sha(HERE/"runner.py"),
         "registration mismatched")
    return digest,reg


def unpack(data, tag):
    archive = data/"runs"/(tag+".tar.gz")
    side = read(data/"runs"/(tag+".json"))
    need(side["sha256"]==sha(archive) and side["bytes"]==archive.stat().st_size,"archive bytes")
    with tarfile.open(archive) as tar:
        entries=tar.getmembers()
        need(len(entries)==len({m.name for m in entries})==side["files"] and
             all(m.isfile() and m.size<16*1024**2 and not PurePosixPath(m.name).is_absolute()
                 and ".." not in PurePosixPath(m.name).parts for m in entries), "archive entries")
        raw={m.name:tar.extractfile(m).read() for m in entries}
    manifest=raw.pop("SHA256SUMS").decode().splitlines()
    need(len(manifest)==len(raw) and {n[66:]:n[:64] for n in manifest}==
         {n:hashlib.sha256(v).hexdigest() for n,v in raw.items()},"manifest")
    need(json.loads(raw["receipt.json"])==side["receipt"],"side receipt")
    return raw,side


def inspect(data, case, reg, seal):
    tag=case["tag"]
    raw,side=unpack(data,tag)
    get=lambda n:json.loads(raw[n])
    receipt=side["receipt"]
    need(all(receipt[n]==h for n,h in reg["build"].items()) and receipt["tag"]==tag and
         all(receipt[n]==case[n] for n in ("mode","variant","order")) and
         receipt["registration_sha256"]==seal and not receipt["qualification"] and not receipt["workload"]
         and receipt["min_space"]>=FLOOR and
         receipt["runner_sha256"]==reg["runner_sha256"]==hashlib.sha256(raw["runner.py.txt"]).hexdigest(),
         "wrong identity")
    need(not any("preload" in n or n.startswith(("evidence/block-","startup/")) or
                 n in ("evidence/run.json","evidence/plan.json") or n.endswith(".jsonl") or
                 (n.endswith(".tsv") and raw[n]) for n in raw), "workload or recording artifact")
    if receipt["exit_code"]!=0:
        raise ValueError("first refusal retained: "+str(receipt.get("issue")))
    need(receipt["native_exit"]==receipt["registration_exit"]==0 and receipt["placement_handshakes"]==1,
         "startup not admitted")
    native=get("evidence/manifest.json")["files"]
    need(native=={n.removeprefix("evidence/"):hashlib.sha256(v).hexdigest() for n,v in raw.items()
                  if n.startswith("evidence/") and n!="evidence/manifest.json"}, "native manifest")
    verdict=get("evidence/verdict.json")
    only=get("evidence/startup-only.json")
    need(verdict["passed"] and verdict["attempted_blocks"]==0 and verdict["map_sha256"]==MAP and
         only["preload_operations"]==only["warmup_gets"]==only["planned_gets"]==0 and
         only["variant"]==case["variant"] and only["generator"]==case["mode"] and
         only["observation_sensors"]=="off" and not only["qualification"], "unexpected work")
    proof=get("evidence/s2-admission.json")
    group=get("s2/roster.json")
    members=group["members"]
    need(group==proof["roster"] and proof["order"]==[2,0,1] and [m["slot"] for m in members]==[0,1,2]
         and len({m["pid"] for m in members})==3 and re.fullmatch("[0-9a-f]{32}",group["id"]),
         "group identity")
    want={}
    for m in members:
        slot=m["slot"]
        for prefix in ("ready","release-tick")+(("release-campaign",) if slot==2 else ()):
            key=f"{prefix}-{slot}.json"
            want[key]=dict(m,id=group["id"],parent=group["parent"])
            need(get("s2/"+key)==want[key],key)
    need(proof["proofs"]==want and {n for n in raw if n.startswith("s2/")}==
         {"s2/roster.json",*("s2/"+k for k in want)}, "barrier evidence")
    ref=get("reference.json")
    for boundary in ("initial","stable"):
        snap=get("evidence/owners-"+boundary+".json")
        obs=snap["observation"]["Ok"]
        need(snap["passed"] and snap["member_pids"]==[m["pid"] for m in members] and
             snap["harness_pid"]==group["parent"] and snap["adapter_variants"]==[case["variant"]]*3
             and snap["map_sha256"]==ref["map_sha256"]==MAP and obs["owners"]==ref["owners"]
             and len(obs["owners"])==271 and obs["leader_slot"]==2 and obs["placement"]["leader"]["term"]==1,
             "placement at "+boundary)
    tests=get("evidence/owner-controls.json")
    need(tests["role_swaps_rejected"]==list(range(271)) and tests["alternate_leaders_rejected"]==[0,1]
         and tests["changed_term_rejected"] and tests["initial_term_rejected"] and tests["restored_accepted"],
         "negative owner checks")
    return dict(tag=tag,sha256=side["sha256"],id=group["id"],started=receipt["started"],finished=receipt["finished"],
                variant=case["variant"],mode=case["mode"],order=case["order"],leader=2,term=1,
                initial_pairs=271,stable_pairs=271,listeners=3,timer_releases=3,campaign_releases=1,
                attempted_blocks=verdict["attempted_blocks"],native_exit=receipt["native_exit"])


def run(data,scratch,expected):
    import runner
    seal,reg=sealed(data)
    need(seal==expected and live_build(data,scratch,reg["build"]["build"])==reg["build"], "wrong seal")
    need(not (scratch/"work").exists(),"no retries")
    (data/"runs").mkdir()
    (data/"dispatch").mkdir()
    record=dict(registration_sha256=seal,starts=[],qualification=False,workload=False)
    try:
        for case in reg["cases"]:
            need(sha(data/"registration.json")==seal, "registration changed")
            runner.execute(scratch,data,case,reg["build"])
            row=inspect(data,case,reg,seal)
            need(all(v["id"]!=row["id"] for v in record["starts"]), "reused group")
            save(data/"dispatch"/(case["tag"]+".json"),row)
            record["starts"].append(row)
    except Exception as e:
        record.update(first_failure=case["tag"],issue=str(e))
        raise
    finally:
        record["unissued"]=[v["tag"] for v in reg["cases"] if not (data/"runs"/(v["tag"]+".tar.gz")).is_file()]
        save(data/"complete.json",record)


def replay(data,out):
    seal,reg=sealed(data)
    complete=read(data/"complete.json")
    rows=[inspect(data,case,reg,seal) for case in reg["cases"]]
    need(complete==dict(registration_sha256=seal,starts=rows,unissued=[],qualification=False,workload=False)
         and all(read(data/"dispatch"/(r["tag"]+".json"))==r for r in rows) and
         len(rows)==len({r["id"] for r in rows})==8, "wrong dispatch")
    last=datetime.fromisoformat(reg["registered"])
    for row in rows:
        start,finish=[datetime.fromisoformat(row[k]) for k in ("started","finished")]
        need(last<=start<finish,"overlapping starts")
        last=finish
    out.mkdir(parents=True,exist_ok=False)
    save(out/"summary.json",dict(rows=rows,registration_sha256=seal,build=reg["build"],qualification=False))
    with (out/"starts.csv").open("x",encoding="utf8",newline="") as file:
        writer=csv.DictWriter(file,fieldnames=list(rows[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print("verified",len(rows),"independent starts with no workload")


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action",choices=("register","run","replay"))
    cli.add_argument("value",help="build label, sealed SHA-256 or fresh replay destination")
    args=cli.parse_args()
    if args.action=="replay":
        replay(WORK,Path(args.value))
    else:
        scratch=Path("/var/tmp/hydracache-od7-175b-20261217")
        need(sys.platform=="linux" and os.environ.get("W")==str(scratch) and
             Path(os.environ["D"]).resolve()==WORK and scratch.resolve()==scratch and
             (scratch/"owned-175b").read_text().strip()=="hc175b-20261217" and
             scratch.stat().st_uid==os.getuid()!=0,"wrong scratch or platform")
        os.umask(0o077)
        if args.action=="register":
            register(WORK,scratch,args.value)
        else:
            run(WORK,scratch,args.value)

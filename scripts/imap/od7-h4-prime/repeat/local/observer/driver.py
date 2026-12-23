"""Run one predeclared local §170 case and seal every attempt, including early stops."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import sys
import tarfile
import time
import traceback

HERE = Path(__file__).resolve().parent
LAB = HERE.parent
sys.path.insert(0, str(LAB))
from connections.writers import adopt_children, join_group, require_sealed
from run import FLOOR, MAP, PORTS, check, check_registration, config, place, put, read, sha, utc

PROTOCOL = Path("docs/testing/imap/0.75/od7-local-170/PROTOCOL.md")
ORDER = ["ABBABAAB", "BAABABBA"]*2
MODES = ["baseline"]+["off_off"]*4+["off_on"]*4


def layout():
    base, d = (Path(os.environ[name]).resolve(strict=True) for name in ("W", "D"))
    check(base == Path("/var/tmp/hydracache-od7-170-20261217") and
          (base/"owned-170").read_text().strip() == "hc170-20261217" and
          d == Path("target/od7-pipeline-075/section-170").resolve(), "wrong workspace")
    check(set(range(8)) <= os.sched_getaffinity(0) and os.sysconf("SC_CLK_TCK") == 100, "CPU profile")
    check(min(shutil.disk_usage(p).free for p in (base,d)) > 2**31+FLOOR, "disk floor")
    return base, d


def stamp(base, d, variant):
    check(variant in ("obs01", "obs02"), "wrong build")
    build = base/variant
    binary = Path((build/"test-path").read_text().strip()).resolve(strict=True)
    server = (build/"target/release/hydracache-server").resolve(strict=True)
    check(binary.parent == build/"target/release/deps" and binary.name.startswith("hc2_daemon_process-")
          and server.parent == build/"target/release", "binary location")
    return build, binary, server, dict(build=variant, harness_sha256=sha(binary),
        server_sha256=sha(server), overlay_sha256=sha(d/(variant+"-overlay.tar.gz")))


def profile(spec):
    full = spec["order"] in ORDER
    check(full or spec["order"] == "ABBA", "shape")
    return argparse.Namespace(family="buffer", shape="full" if full else "short", mode="legacy",
                              mask="off", build=spec["build"], tag=spec["tag"],
                              reverse=spec["order"]=="BAABABBA", barrier=False,
                              delays="0,0,0",omit_tick=False,omit_member=False)


def prepare(base, d, spec, work):
    build,binary,server,pins = stamp(base,d,spec["build"])
    check(all(spec[k]==v for k,v in pins.items()), "build changed")
    args = profile(spec)
    work.mkdir(parents=True)
    for sub in ("control", "evidence", "private", "tmp"):
        (work/sub).mkdir()
    cfg = config(work,args)
    put(work/"config.json",cfg)
    name = str(work/"config.json")
    argv = ["taskset","--cpu-list","0,5-7",str(binary),"--ignored","--nocapture","--test-threads=1","--exact"]
    env = dict(PATH="/usr/bin:/bin",LANG="C.UTF-8",HOME=str(work/"tmp"),TMPDIR=str(work/"tmp"),
               HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1",HC_OD7_LOCAL_162="local_loopback",
               HC_OD7_REPEAT_OBSERVATION="off",HYDRACACHE_OD7_QUICKACK_VARIANT="E",
               HYDRACACHE_OD7_FIXED_OWNERS="1",HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str,PORTS)),
               HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(work/"reference.json"))
    with (work/"registration.log").open("xb") as log:
        proc = subprocess.run(argv+["od7_fixed_owners_register"],cwd=build/"src",
                              env=dict(env,HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG=name),
                              timeout=75,stdout=log,stderr=subprocess.STDOUT)
    check(proc.returncode==0, "offline owner registration failed")
    check_registration(work,d,args,cfg)
    ref = read(work/"reference.json")
    check(ref["build"] == dict(daemon_sha256=pins["server_sha256"],harness_sha256=pins["harness_sha256"]),
          "unexpected compiled daemon path")
    env.update(HYDRACACHE_OD7_H4_AX42_CONFIG=name,HYDRACACHE_OD7_LOCAL_TRACE_BUFFER="0")
    if spec["mode"] != "baseline":
        (work/"observer").mkdir()
        env.update(HYDRACACHE_OD7_LOCAL_PROGRESS_ROOT=str(work/"observer"),
                   HYDRACACHE_OD7_LOCAL_PROGRESS=str(int(spec["mode"] in ("off_on","smoke_on"))))
    return args,build,binary,server,argv+["od7_local_162"],env


def register(smoke):
    base,d=layout()
    file=d/("registration-"+smoke+".json" if smoke else "registration.json")
    check(not file.exists(), "registration already exists")
    cases=[]
    schedule = [("smoke_on","ABBA")] if smoke else list(zip(MODES,[ORDER[0]]+ORDER+ORDER[::-1]))
    for idx,(mode,order) in enumerate(schedule):
        variant="obs01" if mode=="baseline" else "obs02"
        _,_,_,pins=stamp(base,d,variant)
        tag = smoke or (f"p{idx:02d}-"+mode.replace("_","-"))
        obj = dict(tag=tag,mode=mode,order=order,**pins)
        cases.append(obj)
    deps = [LAB/"run.py",LAB/"connections/writers.py",LAB/"audit/historical_schedule.py",LAB/"audit/local_audit.py"]
    doc=dict(section=170,scope="local_loopback",qualification=False,registered=utc(),runner_sha256=sha(Path(__file__)),
             protocol_sha256=sha(PROTOCOL),dependencies={p.relative_to(LAB).as_posix():sha(p) for p in deps},
             cases=cases,mask="off",map_sha256=MAP,leader=2,cpu=[1,2,3],pacer=4,
             cap=1024,generator="linux",hz=100,value_bytes=128,rate=1745.185762579507,
             rule="four full OFF/OFF before OFF/ON, no substitutions, both CPU tests")
    put(file,doc)
    print(file.name,sha(file),flush=True)


def seal(work, dest, out):
    paths={}
    for p in work.rglob("*"):
        rel=p.relative_to(work)
        if rel.parts[0] in ("private","tmp") or not p.is_file():
            continue
        check(not p.is_symlink() and p.resolve()==p and
              (p.suffix in (".json",".jsonl",".tsv",".log",".txt",".incoming",".writing","") or
               (rel.parts[0]=="observer" and p.suffix in (".bin",".receipt",".ack",".tmp",".error"))),
              "unexpected evidence "+str(rel))
        key = rel.as_posix()
        if rel.parts[0].startswith("od7-h4-private-marks-"):
            key = "raw/"+"/".join(rel.parts[1:])
        check(key not in paths, "duplicate evidence")
        paths[key]=p
    with (work/"SHA256SUMS").open("x") as f:
        f.writelines(sha(paths[n])+"  "+n+"\n" for n in sorted(paths))
    paths["SHA256SUMS"]=work/"SHA256SUMS"
    part=dest.with_suffix(".partial")
    with tarfile.open(part,"x:gz",compresslevel=1) as tar:
        for name in sorted(paths):
            tar.add(paths[name],arcname=name,recursive=False)
    check(not dest.exists(),"already sealed")
    part.rename(dest)
    put(dest.parent/(out["tag"]+".json"),dict(receipt=out,bytes=dest.stat().st_size,
                                              sha256=sha(dest),files=len(paths)))
    print(out["tag"],out["exit_code"],out.get("issue",""),dest.stat().st_size,flush=True)

def run_case(base,d,spec,file,reg,smoke):
    tag=spec["tag"]
    check(re.fullmatch(r"[a-z0-9-]+",tag) and not (base/"work"/tag).exists(), "unexpected reuse")
    dest=d/("calibration" if smoke else "runs")/(tag+".tar.gz")
    dest.parent.mkdir(exist_ok=True)
    check(not dest.exists() and not dest.with_suffix(".partial").exists(), "results already exist")
    work=base/"work"/tag
    out=dict(vars(profile(spec)),scope="local_loopback",qualification=False,order=spec["order"],
             started=utc(),runner_sha256=sha(Path(__file__)),registration_sha256=sha(file),
             observer=spec["mode"],exit_code=1,buffer_faults=[],
             **{k:spec[k] for k in ("server_sha256","harness_sha256","overlay_sha256")})
    try:
        args,build,binary,server,argv,env=prepare(base,d,spec,work)
        out["registration_exit"]=0
        put(work/"launch.json",dict(argv=argv, env=env))
        ctl=work/"control"
        stop=ctl/"stop_file.json"
        n,before=0,None
        with (work/"process.log").open("xb") as log:
            usage=resource.getrusage(resource.RUSAGE_CHILDREN)
            proc=subprocess.Popen(argv,cwd=build/"src",env=env,stdout=log,stderr=subprocess.STDOUT,
                                  start_new_session=True)
            out["native_started"]=utc()
            start=next_disk=time.monotonic()
            try:
                while proc.poll() is None:
                    if n < 2:
                        stem = "placement_post_" if n else "placement_"
                        req = ctl/(stem+"request.json")
                        if req.is_file():
                            before=place(req,ctl/(stem+"ready.json"),proc.pid,binary,server,before,"0")
                            n+=1
                    now=time.monotonic()
                    if now>=next_disk:
                        next_disk=now+1
                        low=min(shutil.disk_usage(k).free for k in (base,d))
                        out["min_space"]=min(low,out.get("min_space",low))
                        check(low>=FLOOR+512*1024**2,"insufficient space to drain")
                    check(now-start<240, "diagnostic timeout")
                    time.sleep(0.02 if not n else 0.1)
            finally:
                def request_stop():
                    if not stop.exists():
                        put(stop, {"reason":"local diagnostic stop"})
                out["writers"]=join_group(proc,request_stop)
                require_sealed(out["writers"])
                used=resource.getrusage(resource.RUSAGE_CHILDREN)
                out.update(native_exit=proc.returncode,placement_handshakes=n,
                           cpu_with_drain=dict(user_s=used.ru_utime-usage.ru_utime,
                                               system_s=used.ru_stime-usage.ru_stime))
        check(not out["writers"]["requested"] and not out["writers"]["sent"],"forced termination")
        verdict=read(work/"evidence/verdict.json")
        check(n==2,"placement incomplete")
        check(proc.returncode==0 and verdict["passed"], "fixture refused")
        out["exit_code"]=0
    except Exception as exc:
        out["issue"]=str(exc)
        (work/"controller.log").write_text(traceback.format_exc())
    if "native_started" in out:
        require_sealed(out["writers"])
    out["buffer_faults"]=[p.parent.name for p in work.glob("od7-h4-private-marks-*/member-*/od7-local-buffer-fault")]
    if out["buffer_faults"]:
        out.update(exit_code=1,issue="buffer fault")
    out["finished"]=utc()
    shutil.copyfile(__file__,work/"runner.py.txt")
    put(work/"receipt.json",out)
    seal(work,dest,out)
    if out["exit_code"]:
        # A registered capacity stop belongs to this position. Do not retry it.
        if out.get("issue")=="fixture refused" and not smoke:
            verdict=read(work/"evidence/verdict.json")
            n=verdict.get("attempted_blocks",0)
            if n:
                terminal=read(work/f"evidence/block-{n-1:03}.json")
                phase=(terminal.get("measurement") or terminal["warmup"])["phase"]
                if phase["first_failure_id"] is not None and phase["peak_active"]==1024 and (
                        phase["attempts"][-1]["issue"]["kind"]=="in_flight_limit"):
                    return "capacity_stop"
        return "technical_stop"
    return "completed"


def decision(doc, pin, controls, archives):
    """Match the independent verdict to each exact registered result, including zero-record OFF."""
    check(controls["registration_sha256"] == pin, "different registration")
    specs = doc["cases"]
    rows = controls["rows"]
    check(len(specs)==len(rows)==9 and [s["mode"] for s in specs]==MODES, "registration roster")
    check(all((r["tag"],r["mode"],r["order"]) == (s["tag"],s["mode"],s["order"])
              for r,s in zip(rows,specs)), "reordered controls")
    check(all(r["status"]=="unissued" for r in rows[5:]), "ON already attempted")
    check(set(archives)=={r["tag"] for r in rows[:5]}, "missing OFF evidence")
    failures=[]
    complete=0
    for i,r in enumerate(rows[:5]):
        tag=r["tag"]
        check(archives[tag] == r.get("archive_sha256"), "wrong archive")
        obs=r.get("observer",{})
        if obs.get("sha256") != archives[tag] or obs.get("tag")!=tag or obs.get("mode")!=r["mode"]:
            failures.append(tag+": unbound receipts")
            continue
        if not i:
            if not (obs.get("verified_baseline_absence") and r["status"] in ("verified","not_admitted")
                    and len(r["windows"])==16 and not r["owner_map"]["problems"]):
                failures.append(tag+": baseline incomplete or changed")
            continue
        windows=obs.get("windows",[])
        if not (r["status"]=="verified" and r["p99_passed"]==6 and r["cpu"]["every_process_passed"]
                and r["cpu"]["aggregate_passed"] and not r["owner_map"]["problems"]
                and obs.get("status")=="complete" and len(windows)==8 and
                all(x["index"]==n and x["arm"]==r["order"][n] and not x["on"] and x["measurement_present"]
                    and sorted(m["slot"] for m in x["members"])==[0,1,2]
                    and all(m["written"]==m["attempted"]==m["dropped"]==0 for m in x["members"])
                    for n,x in enumerate(windows))):
            failures.append(tag+": "+r["status"])
            continue
        complete+=1
    return dict(registered=pin,complete_passes=complete,accepted=not failures and complete==4
                and controls["off_off_passed"]==4,issues=failures,archives=archives)


def admit(d, reg, pin):
    report=d/"independent-controls.json"
    runs=d/"runs"
    entries={}
    for spec in reg["cases"][:5]:
        tag=spec["tag"]
        record=read(runs/(tag+".json"))
        stamped=record["receipt"]
        entries[tag]=sha(runs/(tag+".tar.gz"))
        check(entries[tag]==record["sha256"] and stamped["registration_sha256"]==pin and
              stamped["runner_sha256"]==reg["runner_sha256"] and
              stamped["server_sha256"]==spec["server_sha256"] and
              stamped["harness_sha256"]==spec["harness_sha256"],"run changed")
    result=decision(reg,pin,read(report),entries)
    result["controls"]=sha(report)
    return result


def execute(smoke, mode, pin):
    base,d=layout()
    file=d/("registration-"+smoke+".json" if smoke else "registration.json")
    reg=read(file)
    check(sha(file)==pin and reg["protocol_sha256"]==sha(PROTOCOL)
          and reg["runner_sha256"]==sha(Path(__file__)) and
          all(sha(LAB/k)==v for k,v in reg["dependencies"].items()),"registration mismatch")
    if smoke:
        check(mode=="smoke_on" and len(reg["cases"])==1,"unexpected calibration")
    else:
        check([r["mode"]for r in reg["cases"]]==MODES and
              [r["order"]for r in reg["cases"]]==[ORDER[0]]+ORDER+ORDER[::-1],"changed matrix")
        if mode=="off_on":
            admission=read(d/"off-off-admission.json")
            check(admission==admit(d,reg,pin) and admission["accepted"] is True, "OFF/OFF not admitted")
    adopt_children()
    for spec in reg["cases"]:
        if spec["mode"]!=mode:
            continue
        layout()
        print("starting",spec["tag"],utc(),flush=True)
        status=run_case(base,d,spec,file,reg,smoke)
        print(status,flush=True)
        if status=="technical_stop":
            return 1
        time.sleep(2)
    return 0


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action",choices=("register","admit","baseline","off_off","off_on","smoke_on"))
    cli.add_argument("--smoke",default="")
    cli.add_argument("--pin")
    opt=cli.parse_args()
    check(not opt.smoke or re.fullmatch(r"cal-[0-9]{2}",opt.smoke),"calibration label")
    os.umask(0o077)
    if opt.action=="register":
        register(opt.smoke)
    elif opt.action=="admit":
        _,folder=layout()
        registration=folder/"registration.json"
        check(sha(registration)==opt.pin, "different registration")
        result=admit(folder,read(registration),opt.pin)
        put(folder/"off-off-admission.json",result)
        print(result)
    else:
        sys.exit(execute(opt.smoke,opt.action,opt.pin))

"""Only the four predeclared local registrations and eight §164 off/off cases."""
import argparse
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import traceback
import resource

from profiles import LAB, TAGS, BUILD, MAP, settings, binding, check, digest, read

sys.path.insert(0, str(LAB))
from run import FLOOR, PORTS, place, pack, put, utc, config


def case_args(spec):
    return argparse.Namespace(family="buffer", shape="full", mode="legacy", mask="off",
                              build=BUILD, tag=spec["tag"], reverse=spec["order"]=="BAABABBA",
                              barrier=False, delays="0,0,0", omit_tick=False, omit_member=False)


def gates(d, work):
    check(min(shutil.disk_usage(p).free for p in (work,d)) > 2**31+FLOOR, "low disk")
    check(set(range(8)) <= os.sched_getaffinity(0) and os.sysconf("SC_CLK_TCK") == 100, "CPU choices")


def identity(build, d):
    binary = Path((build/"test-path").read_text().strip()).resolve(strict=True)
    server = (build/"target/release/hydracache-server").resolve(strict=True)
    check(binary.parent == build/"target/release/deps" and binary.name.startswith("hc2_daemon_process-")
          and server.parent == build/"target/release", "binary path")
    stamps = dict(build=BUILD, harness_sha256=digest(binary), server_sha256=digest(server),
                  overlay_sha256=digest(d/(BUILD+"-overlay.tar.gz")), runner_sha256=digest(Path(__file__)),
                  controller_sha256=digest(LAB/"run.py"), profiles_sha256=digest(Path(__file__).with_name("profiles.py")))
    return binary, server, stamps


def create(work, spec):
    work.mkdir(parents=True)
    for folder in ("control","tmp","private","evidence"):
        (work/folder).mkdir()
    cfg = config(work,case_args(spec))
    put(work/"config.json",cfg)


def command(work, spec, binary, dry):
    env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME=str(work/"tmp"), TMPDIR=str(work/"tmp"),
               HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1", HC_OD7_LOCAL_162="local_loopback",
               HC_OD7_REPEAT_OBSERVATION="off", HYDRACACHE_OD7_QUICKACK_VARIANT="E",
               HYDRACACHE_OD7_FIXED_OWNERS="1", HC_OD7_RATE_PERCENT=str(spec["rate_percent"]),
               HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str,PORTS)),
               HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(work/"reference.json"))
    if dry:
        env["HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG"] = str(work/"config.json")
    else:
        env.update(HYDRACACHE_OD7_LOCAL_TRACE_BUFFER="0", HYDRACACHE_OD7_H4_AX42_CONFIG=str(work/"config.json"))
    argv = ["taskset","--cpu-list","0,5-7",str(binary),"--ignored","--nocapture","--test-threads=1","--exact",
            "od7_fixed_owners_register" if dry else "od7_local_162"]
    return argv, env


def register(base, d, build, folder, protocol):
    work = base/"registration"/folder
    dest = d/folder
    dest.mkdir()
    binary, server, stamps = identity(build, d)
    pins = {}
    for spec in map(settings,TAGS):
        key = spec["profile"]
        if key in pins:
            continue
        instance, target = work/key, dest/key
        target.mkdir()
        create(instance,spec)
        argv, env = command(instance,spec,binary,True)
        put(target/"launch.json",dict(argv=argv, env=env))
        shutil.copyfile(instance/"config.json",target/"config.json")
        with (target/"register.log").open("xb") as f:
            p = subprocess.run(argv,env=env,cwd=build/"src",stdout=f,stderr=subprocess.STDOUT,timeout=60)
        put(target/"exit.json",dict(code=p.returncode))
        check(p.returncode == 0, "offline Rust registration failed")
        ref = target/"reference.json"
        shutil.copyfile(instance/"reference.json",ref)
        prime = read(ref)
        check(prime["build"] == dict(harness_sha256=stamps["harness_sha256"],daemon_sha256=stamps["server_sha256"]),
              "reference differs from binary pair")
        evidence = binding(prime, d.parent/"section-161", spec)
        put(target/"schedule.json", evidence)
        pins[key] = digest(ref)
        print(key,pins[key],flush=True)
    check(len(set(pins.values())) == 4, "repeated rate plan")
    for option in (None, "51"):
        tag = "negative-missing" if option is None else "negative-51"
        instance, target = work/tag,dest/tag
        target.mkdir()
        spec = settings(TAGS[0])
        create(instance,spec)
        argv, env = command(instance,spec,binary,True)
        if option is None:
            del env["HC_OD7_RATE_PERCENT"]
        else:
            env["HC_OD7_RATE_PERCENT"] = option
        put(target/"launch.json",dict(argv=argv,env=env))
        shutil.copyfile(instance/"config.json",target/"config.json")
        with (target/"register.log").open("xb") as f:
            p = subprocess.run(argv,env=env,cwd=build/"src",stdout=f,stderr=subprocess.STDOUT,timeout=60)
        put(target/"exit.json",dict(code=p.returncode))
        check(p.returncode == 101 and b"HC_OD7_RATE_PERCENT must be 100 or 50" in (target/"register.log").read_bytes()
              and not (instance/"reference.json").exists(), "unexpected negative control")
        print(tag,p.returncode,flush=True)
    cases = [dict(v,reference_sha256=pins[v["profile"]]) for v in map(settings,TAGS)]
    put(d/"registration.json",dict(registered=utc(), folder=folder, cases=cases, **stamps, qualification=False,
                                    map_sha256=MAP, protocol_sha256=digest(protocol), floor=FLOOR,
                                    native_timeout=240, register_timeout=60, drain_timeout=40, replacement=False,
                                    issuer_cpu=4, grid_cpus=[1,2,3], background=[0,5,6,7], leader=2, term=1,
                                    warmup=1024, measured=12288, capacity=1024, value_bytes=128, mask="off",
                                    mode="legacy", s2=False, p99="20*abs(B-A)<=A", cpu="A>32 and 5*(B+32)<=6*(A-32)"))


def exercise(work,d,build,binary,server,spec,out):
    argv,env = command(work,spec,binary,False)
    put(work/"launch.json", dict(argv=argv,env=env))
    control = work/"control"
    stop = control/"stop_file.json"
    n = 0
    before = None
    with (work/"process.log").open("xb") as f:
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        proc = subprocess.Popen(argv,cwd=build/"src",env=env,start_new_session=True,stdout=f,stderr=subprocess.STDOUT)
        start = time.monotonic()
        next_disk = start
        try:
            while proc.poll() is None:
                if n < 2:
                    prefix = "placement_post_" if n else "placement_"
                    req = control/(prefix+"request.json")
                    if req.is_file():
                        before = place(req,control/(prefix+"ready.json"),proc.pid,binary,server,before,"0")
                        n += 1
                now = time.monotonic()
                if now >= next_disk:
                    next_disk = now+1
                    low = min(shutil.disk_usage(x).free for x in (work,d))
                    out["min_space"] = min(out.get("min_space",low),low)
                    check(low >= FLOOR+512*1024**2, "insufficient space for drain")
                check(now-start < 240, "diagnostic timeout")
                time.sleep(0.02 if not n else 0.1)
        finally:
            if proc.poll() is None:
                if not stop.exists():
                    put(stop, {"reason":"local rate controller stopped"})
                try:
                    proc.wait(40)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid,signal.SIGTERM)
                    proc.wait(10)
            used = resource.getrusage(resource.RUSAGE_CHILDREN)
            out.update(native_exit=proc.returncode, placement_handshakes=n,
                       cpu_with_drain=dict(user_s=used.ru_utime-usage.ru_utime,system_s=used.ru_stime-usage.ru_stime))
    verdict = read(work/"evidence/verdict.json")
    check(verdict["rate_percent"] == spec["rate_percent"], "native profile")
    check(proc.returncode == 0 and verdict["passed"], "fixture refused")
    check(n == 2, "placement incomplete")


def execute(base,d,build,protocol):
    registration = d/"registration.json"
    pin = digest(registration)
    reg = read(registration)
    check(reg["protocol_sha256"] == digest(protocol) and not reg["qualification"] and
          [c["tag"] for c in reg["cases"]] == list(TAGS), "case sequence")
    dest = d/"runs"
    dest.mkdir(exist_ok=True)
    for spec in reg["cases"]:
        tag = spec["tag"]
        path = dest/(tag+".tar.gz")
        check(not path.exists() and not path.with_suffix(".partial").exists() and
              not (dest/(tag+".json")).exists() and digest(registration) == pin, "case occupied or changed")
        binary, server, stamps = identity(build,d)
        check(all(reg[k] == v for k,v in stamps.items()), "runner or build changed")
        gates(d,base)
        ref = d/reg["folder"]/spec["profile"]/"reference.json"
        check(digest(ref) == spec["reference_sha256"] and spec == dict(settings(tag),reference_sha256=digest(ref)),
              "case binding")
        work = base/"work"/tag
        create(work,spec)
        shutil.copyfile(ref,work/"reference.json")
        shutil.copyfile(Path(__file__),work/"runner.py.txt")
        shutil.copyfile(d/reg["folder"]/spec["profile"]/"schedule.json",work/"bound-windows.json")
        out = {**vars(case_args(spec)), **stamps, **spec, "registration_sha256":pin,
               "registration_exit":0,"started":utc(),"scope":"local_loopback","qualification":False,
               "exit_code":1}
        print("started",tag,out["started"],flush=True)
        try:
            exercise(work,d,build,binary,server,spec,out)
            out["exit_code"] = 0
        except Exception as exc:
            out["issue"] = str(exc)
            (work/"controller.log").write_text(traceback.format_exc())
        out["buffer_faults"] = [p.parent.name for p in work.glob("od7-h4-private-marks-*/member-*/od7-local-buffer-fault")]
        if out["buffer_faults"]:
            out.update(exit_code=1,issue="buffer sticky fault")
        out["finished"] = utc()
        put(work/"receipt.json",out)
        pack(work,path,out)
        check(not out["exit_code"] or (out.get("issue")=="fixture refused" and out.get("native_exit")==101),
              "controller or infrastructure stopped")
        print("saved",tag,out["finished"],digest(path),flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["register","execute"])
    cli.add_argument("--folder", choices=["refs-01","refs-02","refs-03"],default="refs-01")
    args = cli.parse_args()
    base, d = (Path(os.environ[key]).resolve(strict=True) for key in ("W","D"))
    check(base == Path("/var/tmp/hydracache-od7-164-20261217") and
          (base/"owned-164").read_text().strip()=="hc164-20261217" and
          d.name=="section-164" and d.parent.name=="od7-pipeline-075", "unregistered workspace")
    os.umask(0o077)
    gates(d,base)
    protocol = d.parents[2]/"docs/testing/imap/0.75/od7-local-164/PROTOCOL.md"
    if args.action == "register":
        register(base,d,base/BUILD,args.folder,protocol)
    else:
        execute(base,d,base/BUILD,protocol)

"""Single local S2 startup. Only offline registration and the hard-stopped Rust entry are reachable."""
import importlib.util
import json
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
import traceback

HERE = Path(__file__).resolve().parent
LEGACY = HERE.parents[1] / "repeat/local/run.py"
spec = importlib.util.spec_from_file_location("od7_placement", LEGACY)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
check, read, sha, put = helper.check, helper.read, helper.sha, helper.put
check(sha(LEGACY) == "ee723eb25c864af2bb8d0e80147cf20c78a77953d5a0763d11652c7185132b69",
      "changed affinity or archive helper")
FLOOR = 64 * 1024**2
RESERVE = 512 * 1024**2


def config(work, case):
    generator = case["mode"]
    check(generator in ("linux","c1") and case["variant"] in ("B","E")
          and case["order"] in ("ABBABAAB","BAABABBA"), "unregistered input")
    controls = {key: str(work/"control"/(key+".json")) for key in
                ("stop_file","placement_request","placement_ready","placement_post_request","placement_post_ready")}
    return dict(schema_version=2, quickack_variant=case["variant"], observation_sensors="off",
                kind="owner_get", stage="aa", order=case["order"],
                operations_per_block=12288 if generator=="linux" else 16384, warmup_operations=1024,
                arm_a=dict(generator=generator,marked=False), arm_b=dict(generator=generator,marked=False),
                evidence_dir=str(work/"evidence"), private_root=str(work/"private"),
                network=dict(kind="local_loopback"), control=dict(pacer_cpu=4,**controls))


def checked_schedules(data,old,mode):
    # The Rust Plan digest covers the complete block including namespace_isolated.
    # Prove both digests using one ordered slot sequence from the historical archive.
    path=data/"schedules"/(mode+".json")
    provenance=read(path.with_name(mode+"-source.json"))
    check(sha(path)==provenance["slots_sha256"],"wrong schedule input")
    slots=read(path)
    check(len(slots)==(16384 if mode=="c1" else 12288), "wrong schedule size")
    slot_fields=("id","owner","endpoint","partitions","operation","use_index","predecessors")
    ordered=[{key:row[key] for key in slot_fields} for row in slots]
    check(ordered==slots and all(r["id"]==idx and r["operation"]=="get" and not r["predecessors"]
          and len(r["partitions"])==1 and r["endpoint"]==r["owner"]==
          old["owners"][r["partitions"][0]]["primary"] for idx,r in enumerate(ordered)), "slot sequence")
    compact=lambda x: json.dumps(x,separators=(",",":"),allow_nan=False).encode()
    seq={n:compact(ordered[:n]) for n in (1024,len(ordered))}
    result=[]
    for row in old["blocks"]:
        dispatch=row["dispatch"]
        check(dispatch["namespace_isolated"] is True and dispatch["observation_sensors"]=="off"
              and not dispatch["sdk_request_stages_observed"] and not dispatch["server_request_events_observed"]
              and dispatch["arm"]==dict(generator=mode,marked=False), "wrong generator or sensors")
        value={k:row[k] for k in ("name","phase","count","prefix","dispatch")}
        value["dispatch"]=dict(sorted(dispatch.items()))
        value["dispatch"]["arm"]=dict(sorted(dispatch["arm"].items()))
        def digest(isolated):
            value["dispatch"]["namespace_isolated"]=isolated
            return hashlib.sha256(b"["+compact(value)+b","+seq[row["count"]]+b"]").hexdigest()
        plan=old["plans"][row["name"]]
        before,after=digest(True),digest(False)
        check(before==plan["schedule_sha256"], "historical schedule hash "+row["name"])
        plan["schedule_sha256"]=after
        dispatch["namespace_isolated"]=False
        result.append(dict(block=row["name"],historical=before,loopback=after))
    return result


def reference(work, data, case, build):
    source = data.parent/"section-175/clean-175-aa/references"/case["reference"]
    check(sha(source)==case["reference_sha256"], "reference replaced")
    old, new = read(source), read(work/"reference.json")
    check(old["map_sha256"]==helper.MAP and old["leader_slot"]==2 and len(old["owners"])==271
          and old["quickack_variant"]==case["variant"] and old["roster"]["ports"]==helper.PORTS,
          "unexpected map")
    old["build"] = dict(harness_sha256=build["harness_sha256"],daemon_sha256=build["server_sha256"])
    schedules = checked_schedules(data,old,case["mode"])
    check(new==old, "native registration differs beyond loopback and new binaries")
    put(work/"inputs.json", dict(**case, schedules=schedules, reference_local_sha256=sha(work/"reference.json")))


def limits(work, data, out):
    free = min(shutil.disk_usage(path).free for path in (work,data))
    out["min_space"] = min(out.get("min_space",free), free)
    check(free >= FLOOR+RESERVE, "insufficient space to drain")


def prepare(work, data, root, case, build, out):
    exe = Path((root/"test-path").read_text().strip()).resolve(strict=True)
    server = (root/"target/release/hydracache-server").resolve(strict=True)
    check(exe.parent==root/"target/release/deps" and exe.name.startswith("hc2_daemon_process-")
          and server.is_relative_to(root) and sha(server)==build["server_sha256"]
          and sha(exe)==build["harness_sha256"], "live binaries changed")
    common = ["taskset","--cpu-list","0,5-7",str(exe),"--ignored","--nocapture","--test-threads=1","--exact"]
    env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME=str(work/"tmp"), TMPDIR=str(work/"tmp"),
               HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1", HC_OD7_S2_LOCAL="startup-only",
               HC_OD7_REPEAT_OBSERVATION="off", HYDRACACHE_OD7_QUICKACK_VARIANT=case["variant"],
               HYDRACACHE_OD7_FIXED_OWNERS="1",
               HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str,helper.PORTS)),
               HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(work/"reference.json"))
    name = str(work/"config.json")
    with (work/"registration.log").open("xb") as log:
        proc = subprocess.run(common+["od7_fixed_owners_register"],cwd=root/"src",
                              env=dict(env,HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG=name),
                              timeout=75,stdout=log,stderr=subprocess.STDOUT)
        out["registration_exit"] = proc.returncode
    check(proc.returncode==0, "offline registration failed")
    reference(work,data,case,build)
    env["HYDRACACHE_OD7_H4_AX42_CONFIG"] = name
    return exe,server,common,env


def capture_logs(work, logs):
    for member in (work/"private").glob("od7-h4-ax42-*/members/member-[012].log"):
        if member.name not in logs:
            check(member.resolve()==member and member.is_file(), "wrong diagnostic log")
            logs[member.name] = member.open("rb")


def finish_logs(work, logs):
    for name, stream in logs.items():
        with stream, (work/name).open("xb") as target:
            shutil.copyfileobj(stream,target)


def start(work, data, root, case, build, out):
    exe,server,common,env = prepare(work,data,root,case,build,out)
    argv = common+["od7_s2_local"]
    put(work/"launch.json", dict(argv=argv, env=env))
    control = work/"control"
    stop = control/"stop_file.json"
    n = 0
    logs = {}
    with (work/"process.log").open("xb") as log:
        proc = subprocess.Popen(argv,cwd=root/"src",start_new_session=True,
                                env=env,stdout=log,stderr=subprocess.STDOUT)
        deadline = time.monotonic()+75
        try:
            while proc.poll() is None:
                if len(logs) < 3:
                    capture_logs(work,logs)
                check(not (control/"placement_post_request.json").exists(), "unexpected workload phase")
                req = control/"placement_request.json"
                if not n and req.exists():
                    helper.place(req,control/"placement_ready.json",proc.pid,exe,server,None,None)
                    n += 1
                limits(work,data,out)
                check(time.monotonic()<deadline, "startup timeout")
                time.sleep(0.02)
        finally:
            if proc.poll() is None:
                if not stop.exists():
                    put(stop,dict(reason="local start interrupted"))
                try:
                    proc.wait(40)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid,signal.SIGTERM)
                    proc.wait(10)
            out.update(native_exit=proc.returncode,placement_handshakes=n)
            # The Rust harness drops its private temporary tree on exit.
            # Keep only daemon logs, never the PKI, stores or member configuration.
            finish_logs(work,logs)
            out["member_logs"] = sorted(logs)
    check(len(logs)==3, "missing member logs")
    verdict = read(work/"evidence/verdict.json")
    check(proc.returncode==0 and verdict["passed"] and verdict["attempted_blocks"]==0 and n==1,
          "native startup refused")
    receipt = read(work/"evidence/startup-only.json")
    check(receipt["preload_operations"]==receipt["warmup_gets"]==receipt["planned_gets"]==0
          and receipt["variant"]==case["variant"] and receipt["generator"]==case["mode"]
          and receipt["observation_sensors"]=="off" and not receipt["qualification"],
          "missing stop before workload")


def execute(scratch, data, case, build):
    tag = case["tag"]
    work, dest = scratch/"work"/tag, data/"runs"/(tag+".tar.gz")
    check(not dest.exists() and not dest.with_suffix(".partial").exists(), "position occupied")
    work.mkdir(parents=True,exist_ok=False)
    for sub in ("control","evidence","private","tmp"):
        (work/sub).mkdir()
    out = dict(**build,tag=tag,scope="local_loopback",profile="clean-s2",qualification=False,workload=False,
               mode=case["mode"],variant=case["variant"],order=case["order"],started=helper.utc(),
               runner_sha256=sha(HERE/"runner.py"),registration_sha256=sha(data/"registration.json"))
    shutil.copyfile(HERE/"runner.py",work/"runner.py.txt")
    try:
        limits(work,data,out)
        put(work/"config.json",config(work,case))
        start(work,data,scratch/build["build"],case,build,out)
        out["exit_code"] = 0
    except Exception as error:
        out.update(exit_code=1,issue=str(error))
        (work/"controller.log").write_text(traceback.format_exc(),encoding="utf8")
    out.update(finished=helper.utc())
    put(work/"receipt.json",out)
    helper.pack(work,dest,out)
    return out

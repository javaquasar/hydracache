"""Run one recorded OD-7 §162 local experiment in an owned WSL workspace."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import traceback


PORTS = [18525, 26211, 24747, *range(24611, 24620)]
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
BG = [0, 5, 6, 7]
FLOOR = 64 * 1024**2


def check(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def put(path, data):
    tmp = path.with_suffix(".writing")
    with tmp.open("x", encoding="utf8") as file:
        json.dump(data, file, sort_keys=True, indent=2)
        file.write("\n")
    check(not path.exists(), "refuse to overwrite")
    tmp.rename(path)


def config(work, args):
    full = args.shape == "full"
    names = ("stop_file", "placement_request", "placement_ready",
             "placement_post_request", "placement_post_ready")
    ctl = {name: str(work / "control" / (name + ".json")) for name in names}
    return dict(schema_version=2, quickack_variant="E", kind="owner_get",
                observation_sensors=args.mask, arm_a=dict(generator="linux", marked=False),
                arm_b=dict(generator="linux", marked=args.mask != "off"),
                order=(("ABBABAAB", "BAABABBA") if full else ("ABBA", "BAAB"))[args.reverse],
                stage=("aa" if args.mask == "off" else "observation") if full else "calibration",
                operations_per_block=12288 if full else 1024, warmup_operations=1024 if full else 271,
                evidence_dir=str(work / "evidence"), private_root=str(work / "private"),
                network=dict(kind="local_loopback"), control=dict(pacer_cpu=4, **ctl))


def check_registration(work, d, args, cfg):
    other = d.parent / "section-161/rplain-01-p/references" / (
        "plain-e-linux-both-%d-p.json" % (2 if args.reverse else 1))
    ref, prior = read(work / "reference.json"), read(other)
    check(ref["leader_slot"] == prior["leader_slot"] == 2 and
          ref["map_sha256"] == prior["map_sha256"] == MAP and
          ref["owners"] == prior["owners"] and len(ref["owners"]) == 271 and
          ref["roster"] == prior["roster"] and ref["roster"]["ports"] == PORTS and
          ref["cpu"] == prior["cpu"] and ref["quickack_variant"] == "E", "registration: map or CPU")
    check(len(ref["blocks"]) == 2 * len(cfg["order"]), "wrong blocks")
    for index, row in enumerate(ref["blocks"]):
        arm = row["dispatch"]
        check(arm["namespace_isolated"] is False and arm["label"] == cfg["order"][index // 2]
              and arm["rate"] == 1745.185762579507 and arm["pacer_cpu"] == 4 and
              arm["grid_cpus"] == ["1", "2", "3"], "wrong dispatch")
    if args.shape == "full":
        from audit.historical_schedule import check_reference
        binding = check_reference(ref, d.parent / "section-161", args.mask, cfg["order"], args.shape)
        put(work / "bound-windows.json", binding)
    put(work / "inputs.json", dict(prior=other.name, prior_sha256=sha(other),
                                    matched_full_plans=args.shape == "full", matched_map=True))


def identity(pid, tid, binary, parent):
    check(type(pid) is int and type(tid) is int and min(pid, tid) > 1, "invalid IDs")
    proc = Path("/proc") / str(pid)
    th = proc / "task" / str(tid)
    status = (th / "stat").read_text().rsplit(")", 1)[1].split()
    check(int(status[1]) == parent and th.stat().st_uid == os.getuid()
          and (proc / "exe").resolve(strict=True) == binary
          and (th / "ns/net").stat().st_ino == Path("/proc/self/ns/net").stat().st_ino
          and (tid == pid or (th / "comm").read_text().strip() == "hydracache-grid"), "unexpected task")
    return dict(pid=pid, tid=tid, start_ticks=int(status[19]), processor=int(status[36]),
                mask=sorted(os.sched_getaffinity(tid)))


def place(request, ready, pid, binary, server, earlier, expected):
    raw = request.read_bytes()
    roster = json.loads(raw)
    identity(pid, pid, binary, os.getpid())
    rows = roster["members"]
    check(roster["schema_version"] == 1 and roster["harness_pid"] == pid
          and [row["slot"] for row in rows] == [0, 1, 2]
          and len({row["grid_tid"] for row in rows}) == len({row["pid"] for row in rows}) == 3
          and all(row["grid_tid"] != row["pid"] for row in rows), "invalid roster")
    before = [identity(row["pid"], row["grid_tid"], server, pid) for row in rows]
    now = time.monotonic_ns()
    for i, (row, old) in enumerate(zip(rows, before, strict=True)):
        check(row["grid_start_ticks"] == old["start_ticks"] and 0 < row["grid_attested_mono_ns"] <= now,
              "unattested worker")
        if earlier is None:
            check(old["mask"] == BG, "incorrect inherited mask")
        else:
            check(all(old[key] == earlier[i][key] for key in ("pid", "tid", "start_ticks", "mask")),
                  "worker changed")
    if earlier is None:
        for i, old in enumerate(before):
            os.sched_setaffinity(old["tid"], {i+1})
    after = [identity(row["pid"], row["grid_tid"], server, pid) for row in rows]
    check(all(new["start_ticks"] == before[i]["start_ticks"] and new["mask"] == [i+1]
              for i, new in enumerate(after)), "placement readback")
    modes = []
    if expected is not None:
        for member in rows:
            key = b"HYDRACACHE_OD7_LOCAL_TRACE_BUFFER="
            raw_env = (Path("/proc") / str(member["pid"]) / "environ").read_bytes()
            picked = [value[len(key):].decode() for value in raw_env.split(b"\0") if value.startswith(key)]
            check(picked == [expected], "member mode differs")
            modes.extend(picked)
    put(ready, dict(buffer_mode_by_slot=modes, schema_version=1, ok=True, request_sha256=hashlib.sha256(raw).hexdigest(),
                    request_read_monotonic_ns=now, monotonic_ns=time.monotonic_ns(), before=before, after=after))
    return after


def exercise(work, d, build, args, cfg, out):
    binary = Path((build / "test-path").read_text().strip()).resolve(strict=True)
    server = (build / "target/release/hydracache-server").resolve(strict=True)
    check(binary.parent == build / "target/release/deps" and binary.name.startswith("hc2_daemon_process-")
          and server.is_relative_to(build), "wrong local binaries")
    out.update(harness_sha256=sha(binary), server_sha256=sha(server),
               overlay_sha256=sha(d / (args.build + "-overlay.tar.gz")))
    command = ["taskset", "--cpu-list", "0,5-7", str(binary), "--ignored", "--nocapture",
               "--test-threads=1", "--exact"]
    env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME=str(work / "tmp"), TMPDIR=str(work / "tmp"),
               HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1", HC_OD7_LOCAL_162="local_loopback",
               HC_OD7_REPEAT_OBSERVATION=args.mask, HYDRACACHE_OD7_QUICKACK_VARIANT="E",
               HYDRACACHE_OD7_FIXED_OWNERS="1",
               HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str, PORTS)),
               HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(work / "reference.json"))
    name = str(work / "config.json")
    with (work / "registration.log").open("xb") as log:
        proc = subprocess.run(command + ["od7_fixed_owners_register"], cwd=build / "src",
                              env=dict(env, HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG=name),
                              timeout=60, stdout=log, stderr=subprocess.STDOUT)
        out["registration_exit"] = proc.returncode
    check(proc.returncode == 0, "offline registration failed")
    check_registration(work, d, args, cfg)
    env.update(HYDRACACHE_OD7_H4_AX42_CONFIG=name)
    if args.family in ("buffer", "joint"):
        env["HYDRACACHE_OD7_LOCAL_TRACE_BUFFER"] = str(int(args.mode == "buffered"))
    if args.family in ("startup", "joint"):
        (work / "startup").mkdir()
        env.update(HC_OD7_LOCAL_STARTUP_DIR=str(work / "startup"),
                   HC_OD7_LOCAL_STARTUP_DELAYS_MS=args.delays)
        if args.shape == "startup":
            env["HC_OD7_LOCAL_STARTUP_ONLY"] = "1"
        if args.barrier:
            env["HC_OD7_LOCAL_STARTUP_BARRIER"] = "1"
        if args.omit_tick:
            env["HC_OD7_LOCAL_STARTUP_OMIT_TICK"] = "1"
        if args.omit_member:
            env["HC_OD7_LOCAL_STARTUP_OMIT_MEMBER"] = "0"
    put(work / "launch.json", dict(argv=command+["od7_local_162"], env=env))
    control = work / "control"
    stop = control / "stop_file.json"
    n = 0
    before = None
    with (work / "process.log").open("xb") as log:
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        proc = subprocess.Popen(command + ["od7_local_162"], cwd=build / "src", start_new_session=True,
                                env=env, stdout=log, stderr=subprocess.STDOUT)
        start = time.monotonic()
        next_disk = start
        try:
            while proc.poll() is None:
                if n < 2:
                    prefix = "placement_post_" if n else "placement_"
                    req = control / (prefix + "request.json")
                    if req.is_file():
                        before = place(req, control / (prefix + "ready.json"), proc.pid, binary, server, before,
                                       env.get("HYDRACACHE_OD7_LOCAL_TRACE_BUFFER"))
                        n += 1
                now = time.monotonic()
                if now >= next_disk:
                    next_disk = now + 1
                    low = min(shutil.disk_usage(x).free for x in (work, d))
                    out["min_space"] = min(out.get("min_space", low), low)
                    check(low >= FLOOR + 512 * 1024**2, "insufficient space to drain")
                check(now-start < 240, "diagnostic timeout")
                time.sleep(0.02 if n == 0 else 0.1)
        finally:
            if proc.poll() is None:
                if not stop.exists():
                    put(stop, {"reason": "local controller stopped"})
                try:
                    proc.wait(40)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(10)
            used = resource.getrusage(resource.RUSAGE_CHILDREN)
            out["cpu_with_drain"] = dict(user_s=used.ru_utime-usage.ru_utime, system_s=used.ru_stime-usage.ru_stime)
            out.update(native_exit=proc.returncode, placement_handshakes=n)
    verdict = work / "evidence/verdict.json"
    check(proc.returncode == 0 and verdict.exists() and read(verdict)["passed"], "fixture refused")
    check(n == 2 or (args.shape == "startup" and n == 1), "placement incomplete")


def pack(work, dest, out):
    paths = {}
    for p in work.rglob("*"):
        rel = p.relative_to(work)
        if rel.parts[0] in ("private", "tmp") or not p.is_file():
            continue
        check(not p.is_symlink() and p.resolve() == p and p.suffix in
              (".json", ".jsonl", ".tsv", ".log", ".txt", ".incoming", ".writing", ""),
              "unregistered evidence " + str(rel))
        key = rel.as_posix()
        if rel.parts[0].startswith("od7-h4-private-marks-"):
            key = "raw/" + "/".join(rel.parts[1:])
        check(key not in paths, "duplicate evidence")
        paths[key] = p
    entries = "".join(sha(paths[name])+"  "+name+"\n" for name in sorted(paths))
    with (work / "SHA256SUMS").open("x") as file:
        file.write(entries)
    paths["SHA256SUMS"] = work / "SHA256SUMS"
    part = dest.with_suffix(".partial")
    with tarfile.open(part, "x:gz", compresslevel=1) as tar:
        for name in sorted(paths):
            tar.add(paths[name], arcname=name, recursive=False)
    check(not dest.exists(), "archive exists")
    part.rename(dest)
    put(dest.parent / (out["tag"]+".json"), dict(receipt=out, bytes=dest.stat().st_size,
                                                 sha256=sha(dest), files=len(paths)))
    print(out["tag"], out["exit_code"], dest.stat().st_size, out.get("issue", ""), flush=True)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--build", required=True)
    cli.add_argument("--tag", required=True)
    cli.add_argument("--family", choices=["baseline", "buffer", "startup", "joint"], required=True)
    cli.add_argument("--shape", choices=["full", "short", "startup"], default="short")
    cli.add_argument("--mask", choices=["off", "sdk", "server", "both"], default="both")
    cli.add_argument("--mode", choices=["legacy", "buffered"], default="legacy")
    cli.add_argument("--reverse", action="store_true")
    cli.add_argument("--delays", choices=["0,0,0", "400,0,0", "0,400,0", "0,0,400"], default="0,0,0")
    for option in ("barrier", "omit-tick", "omit-member"):
        cli.add_argument("--"+option, action="store_true")
    args = cli.parse_args()
    base, d = (Path(os.environ[name]).resolve(strict=True) for name in ("W", "D"))
    check((base / "owned-162").read_text().strip() == "hc162-20261217" and
          re.fullmatch("[a-z0-9-]+", args.tag) and re.fullmatch("[a-z0-9]+", args.build), "invalid workspace")
    check(args.mode == "legacy" or args.family in ("buffer", "joint"), "no buffer in this build")
    check(args.shape != "startup" or args.family == "startup", "wrong startup build")
    check(not (args.omit_member or args.omit_tick) or (args.shape == "startup" and args.barrier),
          "negative test outside barrier control")
    check(args.family in ("startup", "joint") or (args.delays == "0,0,0" and not args.barrier),
          "unexpected startup option")
    os.umask(0o077)
    work = base / "work" / args.tag
    dest = d / "runs" / (args.tag+".tar.gz")
    dest.parent.mkdir(exist_ok=True)
    check(not dest.exists() and not dest.with_suffix(".partial").exists(), "position occupied")
    work.mkdir(parents=True)
    for sub in ("control", "evidence", "private", "tmp"):
        (work / sub).mkdir()
    cfg = config(work, args)
    put(work / "config.json", cfg)
    out = dict(vars(args), scope="local_loopback", qualification=False, order=cfg["order"],
               started=utc(), runner_sha256=sha(Path(__file__)), exit_code=1)
    shutil.copyfile(__file__, work / "runner.py.txt")
    try:
        check(min(shutil.disk_usage(p).free for p in (work, d)) > 2**31+FLOOR, "low space")
        exercise(work, d, base / args.build, args, cfg, out)
        out["exit_code"] = 0
    except Exception as exc:
        out["issue"] = str(exc)
        (work / "controller.log").write_text(traceback.format_exc())
    out["buffer_faults"] = [p.parent.name for p in work.glob("od7-h4-private-marks-*/member-*/od7-local-buffer-fault")]
    if out["buffer_faults"]:
        out.update(exit_code=1, issue="buffer sticky fault")
    out.update(finished=utc())
    put(work / "receipt.json", out)
    pack(work, dest, out)
    return out["exit_code"]


if __name__ == "__main__":
    sys.exit(main())

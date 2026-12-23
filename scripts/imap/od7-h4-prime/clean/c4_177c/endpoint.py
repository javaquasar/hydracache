"""One-shot diagnostic endpoint. No service, external listeners or persistent configuration."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import traceback
import zipfile

ORDER = ["full-c4-b-128-1", "full-c4-e-128-1", "full-c4-e-4096-1", "full-c4-b-4096-1",
         "full-c4-b-4096-2", "full-c4-e-4096-2", "full-c4-e-128-2", "full-c4-b-128-2"]
PORTS = [18525, 26211, 24747]
MIB = 1 << 20
MIN_RUN = 2592 * MIB
ENTRY = "imap_od7::h4_ax42::c4_local::c4_177c_full"


def require(ok, why):
    if not ok:
        raise ValueError(why)


def canonical(obj):
    return (json.dumps(obj, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write(path, data):
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def read(path):
    return json.loads(path.read_bytes())


def inventory(root):
    result = {}
    for p in sorted(root.rglob("*")):
        require(p.resolve() == p and not p.is_symlink(), "redirected data")
        if not p.is_dir():
            require(p.is_file() and p.stat().st_nlink == 1, "invalid file")
            result[p.relative_to(root).as_posix()] = [p.stat().st_size, sha(p)]
    return result


def room(exe, raw, install=False):
    first, second = shutil.disk_usage(exe).free, shutil.disk_usage(raw).free
    shared = exe.stat().st_dev == raw.stat().st_dev
    need_exe = (256 if install else 64) * MIB
    require(first >= need_exe and second >= MIN_RUN + (need_exe if shared and install else 0),
            "protected space for binaries, raw files, export and drain")
    memory = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                      if line.startswith("MemAvailable:"))) * 1024
    require(memory >= MIN_RUN, "insufficient available memory")
    return dict(binary_free=first, raw_free=second, shared=shared, required=MIN_RUN, available_memory=memory)


def run(args, **kw):
    return subprocess.run(list(map(str, args)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)


def validate_bundle(base, control):
    require(base.resolve() == base and base.stat().st_uid == os.getuid(), "wrong executable area")
    manifest = base / "files.json"
    files = read(manifest)
    actual = inventory(base)
    require(sha(manifest) == control["files"] and actual.pop("files.json") and actual == files,
            "changed runtime inputs")
    deps = list((base / "release/deps").iterdir())
    require(len(deps) == 1 and re.fullmatch("hc2_daemon_process-[0-9a-f]{16}", deps[0].name),
            "ambiguous test executable")
    return deps[0]


def setup(bundle, base, control):
    require(len(bundle) < 96*MIB and digest(bundle) == control["payload"], "transport digest")
    base.mkdir(mode=0o700)
    with zipfile.ZipFile(io.BytesIO(bundle)) as z:
        require(0 < len(z.filelist) < 48 and sum(p.file_size for p in z.filelist) < 192*MIB, "package size")
        for item in z.filelist:
            name = item.filename
            require(re.fullmatch(r"[a-z0-9_./-]+", name) and not name.startswith("/")
                    and all(c not in ("", ".", "..") for c in name.split("/")), "package path")
            target = base / name
            target.parent.mkdir(exist_ok=True, parents=True)
            write(target, z.read(item))
            if name.startswith("release/"):
                target.chmod(0o700)
    exe = validate_bundle(base, control)
    listing = run([exe, "--list"], cwd=base, timeout=20)
    require(listing.returncode == 0 and listing.stdout.splitlines().count((ENTRY + ": test").encode()) == 1,
            "full entry not runnable: " + listing.stderr.decode(errors="replace")[-600:])
    return digest(listing.stdout)


def match_scope(auth, session, lane):
    require(auth["campaign"] == session and auth["scope"] == "full-comparison"
            and auth["full"] is True and auth["qualification"] is False
            and len(auth["calibrations"]) == len(set(auth["calibrations"])) == 4
            and all(re.fullmatch("[0-9a-f]{64}", s) for s in auth["calibrations"])
            and auth["order"] == ORDER and auth["lane"] == lane, "authorization scope")


def register(base, data, payload, control, lane):
    require(digest(payload) == control["registration"], "registration SHA")
    doc = json.loads(payload)
    auth = doc["authorization"]
    match_scope(auth, control["session"], lane)
    require(auth["files_sha256"] == control["files"] and auth["protocol"] and auth["approval"],
            "registration does not cover this runtime")
    requests = doc["requests"]
    require([r["attempt_id"] for r in requests] == ORDER and len({r["key"] for r in requests}) == 8,
            "registration has to contain the eight full positions")
    for n, r in enumerate(requests):
        require(r["key"] == digest(canonical({k:v for k,v in r.items() if k != "key"}))
                and r["campaign"] == control["session"] and r["inputs"]["authorization"] == digest(canonical(auth))
                and r["native_sha256"] == sha(base / "export" / (ORDER[n]+".json"))
                and r["row"]["ordinal"] == n+4 and r["row"]["phase"] == "full"
                and r["runtime"] == "s2-c4-full" and r["network_evidence"] == "private_lo_tc"
                and r["stand_authorized"] is True and r["local_only"] is r["qualification"] is False
                and (r["stop_at"] == "never" or lane == "local" and r["stop_at"] in ("warmup", "measurement")),
                "invalid registered request")
    require(canonical(doc) == payload and not (data / "registration.json").exists(), "registration reused")
    write(data / "authorization.json", canonical(auth))
    write(data / "registration.json", payload)
    return dict(registered=8, registration=digest(payload), full=True)


def check_plan(data, ctrl):
    plan = data / "registration.json"
    require(sha(plan) == ctrl["registration"], "unregistered attempt")
    doc = read(plan)
    match_scope(doc["authorization"], ctrl["session"], ctrl["lane"])
    require((data/"authorization.json").read_bytes() == canonical(doc["authorization"]), "authorization changed")
    return doc


def isolated(base, data, ctrl, index, mode):
    # The privilege boundary covers private loopback setup only. The worker runs as the invoking user.
    parent = os.stat("/proc/self/ns/net").st_ino
    uid, gid = os.getuid(), os.getgid()
    local = ctrl["lane"] == "local"
    prefix = (["unshare", "--user", "--map-root-user", "--net", "--"] if local else
              ["sudo", "-n", "unshare", "--net", "--"])
    executable = ["/usr/bin/python3", "-I", "-B", "-u"]
    if not local:
        require(uid != 0, "stand worker requires an ordinary user")
    # Only the fixed network setup module is loaded before the privilege drop.
    program = """
import os,sys,hashlib,subprocess,json
source=sys.stdin.buffer.read()
if hashlib.sha256(source).hexdigest()!=sys.argv[1]: raise ValueError("network source changed")
network={}
exec(compile(source,'netns.py','exec'),network)
setup=network['setup'](int(sys.argv[2]),[18525,26211,24747])
if sys.argv[5]=='stand':
 os.setgroups([])
 os.setresgid(*([int(sys.argv[4])]*3))
 os.setresuid(*([int(sys.argv[3])]*3))
 if not os.getuid() or os.getuid()!=int(sys.argv[3]): raise ValueError("wrong worker uid")
result=subprocess.run(sys.argv[6:],input=json.dumps(setup).encode(),env=dict(PATH='/usr/bin:/bin',LANG='C.UTF-8'))
sys.exit(result.returncode)
"""
    command = [*prefix, *executable, "-c", program, sha(base/"netns.py"), parent, uid, gid, ctrl["lane"],
               *executable, base/"worker.py", data, index, mode, ctrl["files"]]
    return run(command, input=(base/"netns.py").read_bytes(), timeout=470, cwd=base)


def preflight(base, data, exe, ctrl):
    current = room(base, data)
    probe = isolated(base, data, ctrl, -1, "probe")
    require(probe.returncode == 0, "private network: "+probe.stderr.decode(errors="replace")[-1500:])
    result = json.loads(probe.stdout)
    require(result["passed"] and result["ids"] == ORDER, "preflight validation")
    return dict(check=result, space=current, binary=sha(exe), server=sha(exe.parent.parent/"hydracache-server"),
                python=sys.version, hz=os.sysconf("SC_CLK_TCK"), allowed=sorted(os.sched_getaffinity(0)),
                available=os.cpu_count(), libc=os.confstr("CS_GNU_LIBC_VERSION"), uid=os.getuid(),
                checked_at_ns=time.time_ns())


def position(base, data, ctrl, reservation):
    doc = check_plan(data, ctrl)
    i = ctrl["index"]
    require(type(i) is int and 0 <= i < 8, "full ordinal")
    order = doc["requests"]
    request = order[i]
    ticket = json.loads(reservation)
    require(canonical(ticket) == reservation and ticket["ordinal"] == i and ticket["attempt_id"] == ORDER[i]
            and ticket["key"] == request["key"] and ticket["request_sha256"] == digest(canonical(request))
            and ticket["registry_sha256"] == doc["registry_sha256"], "reservation mismatch")
    history = [j for j, name in enumerate(ORDER) if (data/name).exists()]
    require(history == list(range(i)) or (i >= 6 and history == [0,1,2,3] + list(range(6, i))),
            "unexpected physical prefix")
    if i == 0:
        require(ticket["previous_confirmation_sha256"] is None, "first reservation")
    else:
        require(re.fullmatch("[a-f0-9]{64}", ticket["previous_confirmation_sha256"]) and
                read(data / ORDER[history[-1]] / "result.json")["exit"] == 0, "predecessor not ready")
    folder = data / ORDER[i]
    before = room(base, data)
    if ctrl["lane"] == "stand":
        # Exit space is guaranteed for each remaining retained result and one live worker.
        budget = MIN_RUN + (7 - len(history)) * 1792 * MIB
        require(min(before["raw_free"], before["available_memory"]) >= budget, "remaining stand reserve")
    folder.mkdir()
    write(folder/"reservation.json", reservation)
    start = time.monotonic_ns()
    status = -1
    try:
        job = isolated(base, data, ctrl, i, "run")
        write(folder/"stdout.log", job.stdout)
        write(folder/"stderr.log", job.stderr)
        status = job.returncode
    except Exception:
        write(folder/"exception.log", traceback.format_exc().encode())
    finally:
        stat = dict(exit=status, start=start, end=time.monotonic_ns(), before=before, index=i,
                    key=request["key"], request=ticket["request_sha256"], reservation=digest(reservation),
                    registration=ctrl["registration"], files=ctrl["files"], lane=ctrl["lane"])
        write(folder/"result.json", canonical(stat))
    # Do not export the process scratch tree. The fixture whitelist contains logs, JSON and status only.
    names = [p for p in folder.iterdir() if p.is_file()]
    raw = folder / "raw"
    if raw.exists():
        names += [p for p in raw.rglob("*") if p.is_file()]
    target = data/(ORDER[i]+".zip")
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=2) as z:
        sums = {}
        for p in sorted(names):
            name = p.relative_to(folder).as_posix()
            require(p.resolve() == p and p.stat().st_nlink == 1, "invalid output")
            blob = p.read_bytes()
            require(b"PRIVATE KEY-----" not in blob and b"BEGIN CERTIFICATE" not in blob, "sensitive output")
            z.writestr(name, blob)
            sums[name] = [len(blob),digest(blob)]
        z.writestr("CONTENTS.json", canonical(sums))
    return disposition(base, data, status, target, len(sums), folder, request)


def disposition(base, data, status, target, count, folder, request):
    try:
        remaining = room(base, data)
    except (OSError,ValueError) as error:
        remaining = dict(error=str(error))
        status = -2
    return dict(exit=status, bytes=target.stat().st_size, sha256=sha(target), files=count,
                result_sha256=sha(folder/"result.json"), key=request["key"], space=remaining)


def main():
    os.umask(0o077)
    require(__debug__ and sys.platform == "linux" and sys.version_info >= (3,11), "Linux with Python 3.11+ required")
    ctrl = json.loads(sys.stdin.buffer.readline())
    lane, session, operation = ctrl["lane"], ctrl["session"], ctrl["operation"]
    require(re.fullmatch(r"c4-full-[0-9a-f]{24}", session) and lane in ("stand","local"), "unknown session")
    require((lane == "local") == ("microsoft" in os.uname().release.lower()), "wrong execution environment")
    base = Path("/var/tmp") / session
    data = (Path("/dev/shm") if lane == "stand" else Path("/var/tmp")) / (session+"-raw")
    require(base.resolve() == base and data.resolve() == data, "workspace redirect")
    payload = sys.stdin.buffer.read()
    if operation == "install":
        space = room(base.parent, data.parent, install=True)
        require(not data.exists() and not base.exists(), "used session")
        listing = setup(payload, base, ctrl)
        data.mkdir(mode=0o700)
        result = dict(installed=True, listing=listing, space=space, files=ctrl["files"])
    else:
        exe = validate_bundle(base, ctrl)
        require(data.is_dir() and data.stat().st_uid == os.getuid(), "unexpected data folder")
        if operation == "probe":
            result = preflight(base, data, exe, ctrl)
        elif operation == "register":
            result = register(base, data, payload, ctrl, lane)
        elif operation == "issue":
            result = position(base, data, ctrl, payload)
        elif operation == "fetch":
            check_plan(data, ctrl)
            require(type(ctrl["index"]) is int and 0 <= ctrl["index"] < 8, "bad fetch index")
            path = data/(ORDER[ctrl["index"]]+".zip")
            require(path.resolve() == path and path.is_file() and path.stat().st_size < 512*MIB,
                    "bad archive path")
            with path.open("rb") as f:
                shutil.copyfileobj(f, sys.stdout.buffer)
            return
        else:
            raise ValueError("unknown comparison operation")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()

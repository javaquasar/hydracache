"""C4 full-series transport with a local replayable copy of every exchange."""
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
import zipfile

HERE = Path(__file__).resolve().parent
from c4_177c.endpoint import ORDER, MIB, read, require, digest, sha, canonical, write


def exchange(root, operation, payload=b"", index=None, label=None):
    control = read(root / "session.json")
    lane = control["lane"]
    payload_hash = digest(payload)
    control.update(operation=operation, index=index, payload=payload_hash)
    if operation in ("register", "issue", "fetch"):
        control["registration"] = sha(root/"plan.json")
    if operation == "issue":
        require(type(index) is int and 0 <= index < 8 and read(root/"plan.json")["requests"][index]["attempt_id"] == ORDER[index],
                "only full C4 requests can be issued")
    remaining = 7 - (index or 0) if lane == "stand" and operation in ("issue", "register") else 0
    require(shutil.disk_usage(root).free >= (2592 + 1792 * remaining)*MIB, "receiver reserve")
    tag = label or (operation if index is None else f"{index+1}-{operation}")
    folder = root / "io" / tag
    folder.mkdir(parents=True)
    source = (HERE / "endpoint.py").read_bytes()
    require(digest(source) == control["endpoint"], "endpoint changed")
    # Binary stdin is independent of host quoting, codepage and CRLF conversion.
    boot = ("import hashlib,sys; b=sys.stdin.buffer.read(%d); "
            "assert hashlib.sha256(b).hexdigest()=='%s'; exec(compile(b,'endpoint.py','exec'))"
            % (len(source), digest(source)))
    args = ["/usr/bin/python3", "-I", "-B", "-u", "-c", boot]
    if lane == "local":
        command = ["wsl.exe", "-d", "Ubuntu", "--exec", *args]
    else:
        require(lane == "stand", "unknown transport lane")
        sys.path.insert(0, str(HERE.parents[2]))
        import od7_h4_ax42 as hx
        require(sha(Path(hx.__file__)) == "f57c92e5fd37b91f84599d0ffd58d49867c2b1afa2087d6ba437a67e780b7fd3",
                "unreviewed transport settings")
        command = [*hx.SSH, shlex.join(args)]
    line = json.dumps(control, sort_keys=True).encode()+b"\n"
    write(folder/"request.json", line)
    output = folder / ("evidence.zip" if operation == "fetch" else "stdout.json")
    start = time.monotonic_ns()
    with output.open("xb") as out, (folder/"stderr.log").open("xb") as err:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=out, stderr=err)
        # Native timeout, drain and transfer remain separate.
        try:
            proc.communicate(source + line + payload, timeout=520 if operation=="issue" else 180)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            write(folder/"timeout", b"unresolved, no repeat\n")
            raise
    end = time.monotonic_ns()
    write(folder/"receipt.json", canonical(dict(exit=proc.returncode, elapsed_ns=end-start, stdout=sha(output),
            stderr=sha(folder/"stderr.log"), request=digest(line), before_bytes=len(payload),
            received_bytes=output.stat().st_size, receiver_free=shutil.disk_usage(folder).free)))
    require(proc.returncode == 0, f"{tag} failed, see private stderr.log")
    return output if operation=="fetch" else read(output)


def incoming(path, returned, raw, extra):
    require(path.stat().st_size == returned["bytes"] < 512*MIB and sha(path) == returned["sha256"],
            "bad transport digest")
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        require(len(names) <= 1024 and len(set(names)) == len(names) == returned["files"]+1
                and sum(info.file_size for info in z.filelist) < 1024*MIB, "invalid response size")
        index = json.loads(z.read("CONTENTS.json"))
        require(set(names) == set(index) | {"CONTENTS.json"} and len(index) == returned["files"],
                "unindexed response member")
        for name, pair in index.items():
            import re
            require(re.fullmatch(r"[a-zA-Z0-9_./-]+",name) and all(q not in ("",".","..") for q in name.split("/")),
                    "illegal response path")
            if name.startswith("raw/"):
                p = raw / name[4:]
            else:
                require(name in ("stdout.log","stderr.log","reservation.json","exception.log","result.json"),
                        "unexpected external receipt")
                p = extra/name
            blob = z.read(name)
            require([len(blob),digest(blob)] == pair, "transport checksum mismatch")
            p.parent.mkdir(parents=True,exist_ok=True)
            write(p, blob)


def check_return(root, request, folder, raw):
    i = request["row"]["ordinal"] - 4
    remote = root / "returned" / request["attempt_id"]
    io = root / "io"
    report = read(io / f"{i+1}-issue/stdout.json")
    path = io / f"{i+1}-fetch/evidence.zip"
    session = read(root/"session.json")
    reservation = folder/"reservation.json"
    for op, output in (("issue", "stdout.json"), ("fetch","evidence.zip")):
        place = io/f"{i+1}-{op}"
        log = read(place/"receipt.json")
        ctrl = read(place/"request.json")
        require(log["exit"] == 0 and log["stdout"] == sha(place/output) and log["stderr"] == sha(place/"stderr.log")
                and log["request"] == sha(place/"request.json") and log["receiver_free"] >= 64*MIB
                and ctrl == dict(**session, operation=op, index=i, registration=sha(root/"plan.json"),
                                 payload=sha(reservation) if op=="issue" else digest(b"")),
                "unbound controller exchange")
    require(path.stat().st_size == report["bytes"] and sha(path) == report["sha256"]
            and sha(remote/"reservation.json") == sha(reservation) and report["exit"] == 0
            and report["key"] == request["key"] and sha(remote/"result.json") == report["result_sha256"],
            "unconfirmed or incomplete transport")
    result = read(remote/"result.json")
    require(result["exit"] == 0 and result["request"] == digest(canonical(request))
            and result["index"] == i and result["lane"] == session["lane"] and result["reservation"] == sha(reservation)
            and result["registration"] == sha(root/"plan.json") and result["files"] == session["files"]
            and result["key"] == request["key"] and result["start"] < result["end"], "wrong endpoint result")
    # No raw file is trusted only because its local SHA-256 envelope matches.
    with zipfile.ZipFile(path) as z:
        refs = json.loads(z.read("CONTENTS.json"))
        actual = {}
        for prefix, directory in (("raw/",raw),("",remote)):
            for p in directory.rglob("*"):
                if not p.is_file() or p == raw/"confirmed.json":
                    continue
                require(p.resolve() == p and p.stat().st_nlink == 1, "redirected data")
                name = prefix+p.relative_to(directory).as_posix()
                actual[name] = [p.stat().st_size,sha(p)]
                require(z.read(name) == p.read_bytes(), "not the same bytes as received")
        require(actual == refs and len(refs)==report["files"]==len(z.filelist)-1, "changed transfer membership")
    return report


def send(root, request, folder):
    i = request["row"]["ordinal"] - 4
    raw = root/"raw"/request["attempt_id"]
    extra = root/"returned"/request["attempt_id"]
    ticket = folder/"reservation.json"
    require(not raw.exists() and not extra.exists() and read(ticket)["key"] == request["key"],
            "not a fresh reservation")
    print("reserved",request["attempt_id"],sha(ticket),flush=True)
    returned = exchange(root, "issue", ticket.read_bytes(), i)
    require(returned["key"] == request["key"], "mismatched disposition")
    path = exchange(root, "fetch", index=i)
    incoming(path, returned, raw, extra)
    print("retained",request["attempt_id"],returned["exit"],sha(path),flush=True)
    check_return(root, request, folder, raw)
    return raw
